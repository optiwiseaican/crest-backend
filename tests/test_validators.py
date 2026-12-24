"""Input validators and small pure helpers."""
import asyncio
import json

import pytest

from app.domain.real_adc import (
    format_adc_address, hardware_port_name, parse_adc_address, parse_hardware_port,
)
from app.infrastructure.json_store import JsonStore
from app.services.alert_service import normalise_sensor_id, validate_setting
from app.utils.csv_export import build_csv, safe_cell


# -- ADC wiring ---------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [("0x48", 0x48), ("0X4b", 0x4B), (" 0x49 ", 0x49)])
def test_parse_adc_address_valid(text, expected):
    assert parse_adc_address(text) == expected


@pytest.mark.parametrize("text", ["0x30", "0x4C", "", None, "zz", "0x"])
def test_parse_adc_address_invalid(text):
    assert parse_adc_address(text) is None


def test_hardware_port_round_trip():
    assert format_adc_address(0x4A) == "0x4A"
    assert hardware_port_name(0x48, 2) == "I2C-0x48-A2"
    assert parse_hardware_port("I2C-0x48-A2") == (0x48, 2)
    assert parse_hardware_port("i2c-0x4b-a0") == (0x4B, 0)


@pytest.mark.parametrize("port", ["I2C-0x48-A4", "I2C-0x30-A0", "USB-1", "", None, "I2C-0x48"])
def test_parse_hardware_port_invalid(port):
    assert parse_hardware_port(port) is None


# -- alert settings -----------------------------------------------------------

GOOD = {"mode": "Both", "min_value": 6.0, "max_value": 8.0, "enabled": True, "severity": "Warning"}


def test_validate_setting_accepts_good_config():
    cleaned = validate_setting("ph", dict(GOOD), None)
    assert cleaned["min_value"] == 6.0 and cleaned["max_value"] == 8.0


@pytest.mark.parametrize("change", [
    {"min_value": 9.0},                    # min above max
    {"min_value": -1.0},                   # pH below 0
    {"max_value": 15.0},                   # pH above 14
    {"mode": "Sometimes"},
    {"severity": "Fatal"},
])
def test_validate_setting_rejects_bad_ph_config(change):
    with pytest.raises(ValueError):
        validate_setting("ph", {**GOOD, **change}, None)


def test_validate_setting_rejects_unknown_type_and_sensor():
    with pytest.raises(ValueError):
        validate_setting("humidity", dict(GOOD), None)
    with pytest.raises(ValueError):
        validate_setting("ph", dict(GOOD), "PH-999")


def test_normalise_sensor_id():
    assert normalise_sensor_id("PH-1") == "PH-001"
    assert normalise_sensor_id("PH-001") == "PH-001"
    assert normalise_sensor_id(None) is None


# -- CSV ----------------------------------------------------------------------

@pytest.mark.parametrize("value", ["=1+1", "+cmd", "-2+3", "@SUM(A1)", "\tx", "\rx"])
def test_formula_cells_are_neutralised(value):
    assert safe_cell(value) == "'" + value


def test_plain_cells_are_unchanged():
    assert safe_cell("Batch 7") == "Batch 7"
    assert safe_cell(-3.5) == -3.5          # a real negative number stays a number
    assert safe_cell(None) == ""


def test_build_csv_quotes_and_escapes():
    text = build_csv(["a", "b"], [["x,y", '=HYPERLINK("http://evil")'], [1, None]])
    lines = text.splitlines()
    assert lines[0] == "a,b"
    assert lines[1].startswith('"x,y","\'=HYPERLINK(')
    assert lines[2] == "1,"


# -- JSON store ---------------------------------------------------------------

def test_store_persists_config_but_not_live_readings(tmp_path):
    path = tmp_path / "store.json"

    async def scenario():
        store = JsonStore(path)
        await store.set_many({"deviceID": "DEV-1"})
        await store.update_sensor_data("PH-001", {"pH": "7.01", "voltage_mv": 1650.0})
        await store.flush()
        assert (await store.get_sensor_data("PH-001"))["pH"] == "7.01"
        await store.close()

    asyncio.run(scenario())
    saved = json.loads(path.read_text())
    assert saved["deviceID"] == "DEV-1"
    assert "sensors" not in saved and "pH" not in saved and "voltage_mv" not in saved
    assert [p.name for p in tmp_path.iterdir()] == ["store.json"]   # no temp files left


def test_store_survives_corrupt_file(tmp_path):
    path = tmp_path / "store.json"
    path.write_text("{ this is not json")

    async def scenario():
        store = JsonStore(path)
        await store.set_many({"deviceID": "DEV-2"}, immediate=True)
        await store.close()

    asyncio.run(scenario())
    assert json.loads(path.read_text())["deviceID"] == "DEV-2"
    assert any(".corrupt-" in p.name for p in tmp_path.iterdir())   # the bad file was kept aside

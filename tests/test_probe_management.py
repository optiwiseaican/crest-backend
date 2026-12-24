"""Probe management: expiry, trends, editing, selection, usage, overrides, photo and report."""
import asyncio
import base64
import io
import sqlite3
from datetime import date, timedelta

import pytest
from PIL import Image

from app.services import probe_lifecycle as lifecycle
from app.services.probe_lifecycle import TrendPoint
from tests.test_probes_and_measurements import REASON, SENSOR, _calibrate, _register, client  # noqa: F401


def _activate(client, probe_id):
    return client.put(f"/api/probes/{probe_id}/status", json={"status": "Active", **REASON})


def _sql(client, statement, params=()):
    db = sqlite3.connect(client.db_path)
    rows = db.execute(statement, params).fetchall()
    db.commit()
    db.close()
    return rows


def _expire(client, probe_id):
    _sql(client, "UPDATE probes SET manufacturer_expiry_date = ? WHERE probe_id = ?",
         ((date.today() - timedelta(days=1)).isoformat(), probe_id))


def _measure(client):
    return client.post(f"/api/logs?sensor_id={SENSOR}", json={"field1": "Batch 7"})


# -- rules ------------------------------------------------------------------
def test_expiry_is_the_earlier_date_and_its_last_day_is_usable():
    probe = {"probe_id": "P", "status": "Active", "activation_date": "2024-01-31",
             "operational_life_months": 1, "manufacturer_expiry_date": "2025-01-01"}
    assert lifecycle.expiry(probe, date(2024, 2, 1)).effective == date(2024, 2, 28)
    assert lifecycle.use_decision(probe, date(2024, 2, 28)).allowed
    late = lifecycle.use_decision(probe, date(2024, 2, 29))
    assert not late.allowed and late.overridable
    assert lifecycle.condition(probe, date(2024, 2, 1)) == "Expiring soon"
    assert not lifecycle.use_decision({**probe, "status": "Restricted"}, date(2024, 2, 29)).overridable
    assert lifecycle.expiry({"activation_date": None, "operational_life_months": 12}, date.today()).effective is None


@pytest.mark.parametrize("slopes, expected", [
    ([], "NO_DATA"), ([99], "GOOD"), ([99, 98.5], "GOOD"), ([99, 98.5, 98], "MONITOR"),
    ([99, 95.5], "MONITOR"), ([99, 93], "WARNING"), ([99, 84], "ACTION_REQUIRED"),
    ([99, None, None], "INVESTIGATION_REQUIRED"), ([99, None], "GOOD")])
def test_slope_trend(slopes, expected):
    points = [TrendPoint(s, s is not None, "3_point") for s in slopes]
    assert lifecycle.slope_trend(points, 85, 105)["status"] == expected


def test_trend_compares_the_same_method_only():
    trend = lifecycle.slope_trend([TrendPoint(105, True, "5_point"), TrendPoint(98, True, "3_point")])
    assert trend["baseline_slope"] == 98 and trend["status"] == "GOOD"


# -- registry ---------------------------------------------------------------
def test_register_generates_ids_and_validates(client):
    first = _register(client, None, "S-1").json()["probe"]
    assert first["probe_id"] == "PRB-0001" and first["measurement_type"] == "PH"
    assert _register(client, "", "S-2").json()["probe"]["probe_id"] == "PRB-0002"
    for status, probe_id, serial, details in (
            (409, "prb-0001", "S-3", {}), (409, "X", "s-1", {}), (400, "a/b", "S-3", {}),
            (400, "X", "S-3", {"name": " "}), (400, "X", "S-3", {"purchase_date": "2026-02-30"}),
            (400, "X", "S-3", {"operational_life_months": 601}), (400, "X", "S-3", {"measurement_type": "XX"}),
            (409, "X", "S-3", {"measurement_type": "EC"})):
        assert _register(client, probe_id, serial, **details).status_code == status, (probe_id, details)
    assert len(client.get("/api/probes").json()["probes"]) == 2


def test_edit_audits_only_what_changed(client):
    _register(client, "P1", "S-1")
    edit = lambda **body: client.put("/api/probes/P1", json={**REASON, **body})  # noqa: E731
    assert edit(name="Bench probe").status_code == 400
    assert edit(name="").status_code == 400
    assert client.put("/api/probes/P1", json={"name": "New", "reason": "short"}).status_code == 400
    probe = edit(name="Line 2 probe", calibration_interval_days=7).json()["probe"]
    assert probe["name"] == "Line 2 probe" and probe["manufacturer"] == "Acme"
    page = client.get("/api/probes/P1/audit?page_size=1").json()
    assert page["total"] == 2 and page["rows"][0]["action"] == "probe_updated"
    assert page["rows"][0]["new_value"] == "name=Line 2 probe; calibration_interval_days=7"
    assert client.get("/api/probes/P1/audit?page_size=1&page=9").json()["page"] == 1
    client.put("/api/probes/P1/status", json={"status": "Retired", **REASON})
    assert edit(name="Again").status_code == 409


def test_activation_date_can_be_corrected_but_not_cleared(client):
    _register(client, "P1", "S-1", operational_life_months=12)
    _activate(client, "P1")
    assert client.put("/api/probes/P1", json={"activation_date": None, **REASON}).status_code == 400
    corrected = client.put("/api/probes/P1", json={"activation_date": "2020-01-01", **REASON}).json()["probe"]
    assert corrected["expiry"]["expiry_date"] == "2020-12-31" and corrected["condition"] == "Expired"


def test_retiring_needs_its_own_permission(client):
    _register(client, "P1", "S-1")
    _sql(client, "DELETE FROM role_permissions WHERE permission_key = 'retire_probes'")
    refused = client.put("/api/probes/P1/status", json={"status": "Retired", **REASON})
    assert refused.status_code == 403
    assert _activate(client, "P1").status_code == 200


def test_expired_probe_cannot_be_activated(client):
    _register(client, "P1", "S-1", manufacturer_expiry_date="2020-01-01")
    assert "expired" in _activate(client, "P1").json()["detail"]
    row = client.get("/api/probes").json()["probes"][0]
    assert row["condition"] == "Expired" and row["activation_date"] is None


# -- selection and history --------------------------------------------------
def test_switching_the_probe_at_calibration(client):
    _register(client, "P1", "S-1")
    _register(client, "P2", "S-2", sensor_id=None)
    _register(client, "P3", "S-3", sensor_id=None)
    _activate(client, "P1"), _activate(client, "P2")
    _calibrate(client.db_path, "P1")
    offered = client.get(f"/api/probes/selectable?sensor_id={SENSOR}").json()["probes"]
    assert [(p["probe_id"], p["is_current"]) for p in offered] == [("P1", True), ("P2", False)]

    select = lambda probe: client.post("/api/probes/select", json={  # noqa: E731
        "sensor_id": SENSOR, "probe_id": probe, "for_calibration": True})
    assert select("P1").json()["switched"] is False
    assert select("P3").status_code == 409
    switched = select("P2").json()
    assert switched["switched"] and switched["probe"]["fitted_sensor_id"] == SENSOR
    assert "not been calibrated" in _measure(client).json()["detail"]

    old = client.get("/api/probes/P1").json()
    assert old["probe"]["status"] == "Active" and old["probe"]["fitted_sensor_id"] is None
    assert old["assignments"][0]["unassigned_at"] and old["totals"]["calibrations"] == 1
    actions = [r[0] for r in _sql(client, "SELECT action FROM audit_logs WHERE entity_type = 'probe' ORDER BY id")]
    assert actions[-4:] == ["calibration_probe_selected", "probe_removed", "probe_replaced",
                            "calibration_probe_selected"]
    db = sqlite3.connect(client.db_path)
    for sql in ("DELETE FROM probe_assignments", "UPDATE probe_assignments SET sensor_id = 'X'"):
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(sql)
    db.close()


def test_usage_session_and_override_of_an_expired_probe(client):
    start = lambda: client.post("/api/probes/usage", json={"sensor_id": SENSOR}).json()  # noqa: E731
    assert start()["session_id"] is None
    _register(client, "P1", "S-1")
    _activate(client, "P1")
    _calibrate(client.db_path, "P1")
    _expire(client, "P1")
    override = lambda: client.post("/api/probes/override", json={"sensor_id": SENSOR, **REASON})  # noqa: E731
    assert "expired" in _measure(client).json()["detail"]
    assert override().status_code == 409            # the page is not open
    session = start()["session_id"]
    assert client.put(f"/api/probes/usage/{session}").json()["open"] is True
    offered = lambda: client.get(  # noqa: E731
        f"/api/probes/selectable?sensor_id={SENSOR}").json()["probes"][0]["use"]["allowed"]
    assert offered() is False
    assert override().status_code == 200
    assert offered() is True
    assert _measure(client).status_code == 200

    assert client.put(f"/api/probes/usage/{session}?end=true").json()["open"] is False
    assert client.put(f"/api/probes/usage/{session}").json()["open"] is False
    assert "expired" in _measure(client).json()["detail"]
    usage = client.get("/api/probes/P1").json()["probe"]["usage"]
    assert usage["sessions"] == 1 and usage["readings"] == 1 and usage["last_used_by"] == "admin"

    client.put("/api/probes/P1/status", json={"status": "Restricted", **REASON})
    start()
    assert override().status_code == 409


# -- photo and report -------------------------------------------------------
def test_photo_and_report(client):
    _register(client, "P1", "S-1", notes="<b>5 < 6 & 7", name="Näme")
    _activate(client, "P1")
    _calibrate(client.db_path, "P1")
    assert client.get("/api/probes/P1/photo").status_code == 404
    save = lambda data: client.put("/api/probes/P1/photo", json={  # noqa: E731
        "image_base64": base64.b64encode(data).decode()})
    assert save(b"not a picture").status_code == 400
    picture = io.BytesIO()
    Image.new("RGBA", (3000, 1500), "red").save(picture, "PNG")
    assert save(picture.getvalue()).json()["probe"]["has_photo"] is True
    stored = client.get("/api/probes/P1/photo")
    assert Image.open(io.BytesIO(stored.content)).size == (1024, 512)

    report = client.get("/api/probes/P1/report")
    assert report.status_code == 200, report.text
    assert report.content.startswith(b"%PDF") and report.headers["x-file-id"]
    assert client.get("/api/probes/P1/audit").json()["rows"][0]["action"] == "probe_report_generated"

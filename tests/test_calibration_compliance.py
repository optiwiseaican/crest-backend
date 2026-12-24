"""Calibration acceptance, due status, permanent records and invalidation."""
import asyncio
import sqlite3
from datetime import datetime, timedelta

import aiosqlite
import pytest

from app.infrastructure.calibration_history_store_db import CalibrationHistoryStore
from app.infrastructure.database import Database
from app.services import calibration_compliance as compliance
from app.services.calibration_compliance import AcceptanceError, AcceptanceProfile

SLOPE = -59.16


def run(coro):
    return asyncio.run(coro)


def points(errors=(0.0, 0.0, 0.0), slope=SLOPE):
    return [{"step": i, "buffer_ph": ph, "buffer_name": f"pH {ph}", "datetime": "2026-01-01T10:00:00",
             "captured_voltage": (ph + err - 7.0) * slope}
            for i, (ph, err) in enumerate(zip((4.01, 7.0, 10.01), errors))]


def judge(profile=AcceptanceProfile(), slope_pct=100.0, offset=None, errors=(0.0, 0.0, 0.0)):
    return compliance.evaluate(profile, slope_pct=slope_pct, slope_mv_per_ph=SLOPE, ph7_voltage_mv=0.0,
                               offset_mv=offset, points=points(errors))


def test_acceptance_pass_and_each_failure():
    good = judge()
    assert good.passed and good.failure_reasons == [] and good.max_deviation_ph == 0
    assert not good.offset_evaluated
    assert "Slope 88.0 %" in judge(slope_pct=88.0).failure_reasons[0]
    assert "Slope 106.0 %" in judge(slope_pct=106.0).failure_reasons[0]
    assert judge(slope_pct=90.0).passed and judge(slope_pct=105.0).passed
    assert "Offset +31.0 mV" in judge(offset=31.0).failure_reasons[0]
    assert judge(offset=-30.0).passed
    bad = judge(errors=(0.0, 0.08, 0.0))
    assert not bad.passed and bad.max_deviation_ph == 0.08 and "Buffer pH 7.00" in bad.failure_reasons[0]
    assert judge(errors=(0.05, 0.0, 0.0)).passed
    assert judge(AcceptanceProfile(max_deviation_ph=0.1), errors=(0.0, 0.08, 0.0)).passed


def test_sensor_status_over_time():
    profile = AcceptanceProfile()
    made = datetime(2026, 3, 1, 9, 0)
    cal = {"status": "completed", "timestamp": "2026-03-01 09:00:00.000", "calibration_id": "CAL-1",
           "next_due_at": compliance.next_due(made, profile)}

    def at(days, attempt=cal, in_use=cal, p=profile):
        return compliance.sensor_status(attempt, in_use, p, now=made + timedelta(days=days))

    assert at(0, None, None)["status"] == "NOT_CALIBRATED" and at(0, None, None)["block_reason"]
    assert (at(1)["status"], at(1)["usable"], at(1)["days_until_due"]) == ("VALID", True, 29)
    assert at(24)["status"] == "DUE_SOON" and at(24)["block_reason"] is None
    overdue = at(31)
    assert overdue["status"] == "OVERDUE" and "Recalibrate" in overdue["block_reason"]
    failed = at(1, attempt={"status": "failed"})
    assert failed["status"] == "FAILED" and not failed["usable"]
    lenient = AcceptanceProfile(block_measurement_when_invalid=False)
    assert at(31, p=lenient)["status"] == "OVERDUE" and at(31, p=lenient)["block_reason"] is None


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "cal.db"
    run(Database(db_path=path).init_database())
    return path


async def _connect(path):
    db = await aiosqlite.connect(path)
    db.row_factory = aiosqlite.Row
    return db


async def _add(db, cid, status="completed", sensor="PH-001"):
    row_id = await CalibrationHistoryStore.insert_calibration(
        db, calibration_id=cid, device_id="EPT", mode="3_point", temperature=25.0, slope_average=99.0,
        slope_total=99.0, status=status, user_id=1, sensor_id=sensor, coefficients_json=None,
        points=points(), extra={"result": "PASS" if status == "completed" else "FAIL",
                                "next_due_at": compliance.next_due(datetime.now(), AcceptanceProfile()),
                                "not_a_column": "ignored"})
    await db.commit()
    return row_id


def test_profile_storage_and_validation(db_path):
    async def scenario():
        db = await _connect(db_path)
        try:
            assert await compliance.load_profile(db) == AcceptanceProfile()
            changed = await compliance.update_profile(
                db, {"frequency_days": "14", "slope_min_pct": 92, "slope_max_pct": 105}, 1)
            assert changed == {"frequency_days": (30, 14), "slope_min_pct": (90.0, 92.0)}
            assert (await compliance.load_profile(db)).frequency_days == 14
            for bad in ({"slope_min_pct": 10}, {"unknown": 1}, {"frequency_days": 5, "due_warning_days": 7},
                        {"block_measurement_when_invalid": "perhaps"}, {"max_deviation_ph": "nan"}):
                with pytest.raises(AcceptanceError):
                    await compliance.update_profile(db, bad, 1)
        finally:
            await db.close()
    run(scenario())


def test_records_are_permanent_and_invalidation_falls_back(db_path):
    async def scenario():
        db = await _connect(db_path)
        try:
            sensor = "PH-T1"
            await db.execute("INSERT INTO sensors (sensor_id, device_id) VALUES (?, 'EPT')", (sensor,))
            first = await _add(db, "CAL-A", sensor=sensor)
            second = await _add(db, "CAL-B", sensor=sensor)
            for sql in ("UPDATE calibrations SET slope_average = 100", "DELETE FROM calibrations",
                        "UPDATE calibration_points SET captured_voltage = 0",
                        "DELETE FROM calibration_points"):
                with pytest.raises(sqlite3.IntegrityError, match="permanent"):
                    await db.execute(sql)
                await db.rollback()

            assert (await compliance.sensor_statuses(db, [sensor]))[sensor]["calibration_id"] == "CAL-B"
            await compliance.invalidate(db, second, "Wrong buffer lot was used", {"id": 1, "username": "admin"})
            assert await CalibrationHistoryStore.repoint_sensor(db, sensor) == first
            await db.commit()
            assert (await compliance.sensor_statuses(db, [sensor]))[sensor]["calibration_id"] == "CAL-A"
            record = await CalibrationHistoryStore.get_calibration(db, calibration_id="CAL-B")
            assert record["invalidation_reason"] == "Wrong buffer lot was used"
            assert record["points"][0]["deviation_ph"] is None and len(record["points"]) == 3
            with pytest.raises(sqlite3.IntegrityError):
                await compliance.invalidate(db, second, "A second invalidation", {"id": 1})
            await db.rollback()

            await _add(db, "CAL-C", status="failed", sensor=sensor)
            status = (await compliance.sensor_statuses(db, [sensor]))[sensor]
            assert status["status"] == "FAILED" and status["calibration_id"] == "CAL-A"
            assert await compliance.measurement_block_reason(db, sensor)
        finally:
            await db.close()
    run(scenario())

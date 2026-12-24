"""Probe lifecycle, the fit-for-use gate and permanent measurement records (over HTTP)."""
import asyncio
import sqlite3

import aiosqlite
import pytest
from fastapi import FastAPI
from tests.asgi_client import AsgiClient

from app import deps
from app.api.routes import log_routes, probe_routes
from app.infrastructure import database as database_module
from app.infrastructure.calibration_history_store_db import CalibrationHistoryStore
from app.infrastructure.database import Database
from app.services import calibration_compliance as compliance

SENSOR = "PH-001"
REASON = {"reason": "Routine probe change per SOP"}


class FakeStore:
    reading = {"status": "RUN", "pH": "7.02", "temp": "25.1", "temp_is_fallback": False, "voltage_mv": -1.234}

    async def get_sensor_data(self, sensor_id):
        return dict(self.reading)


@pytest.fixture
def client(tmp_path, monkeypatch):
    path = tmp_path / "probe.db"
    asyncio.run(Database(db_path=path).init_database())
    seed = sqlite3.connect(path)
    seed.execute("INSERT OR IGNORE INTO sensors (sensor_id, device_id) VALUES (?, 'EPT')", (SENSOR,))
    seed.commit()
    seed.close()

    async def get_db():
        db = await aiosqlite.connect(path)
        db.row_factory = aiosqlite.Row
        try:
            yield db
        finally:
            await db.close()

    async def current_user():
        return {"id": 1, "username": "admin", "full_name": "Admin", "role": "admin"}

    monkeypatch.setattr(log_routes, "get_store", lambda: FakeStore())
    app = FastAPI()
    app.include_router(probe_routes.get_router())
    app.include_router(log_routes.get_router())
    app.dependency_overrides[database_module.get_db] = get_db
    app.dependency_overrides[deps.get_current_user] = current_user
    test_client = AsgiClient(app)
    test_client.db_path = path
    return test_client


def _calibrate(path, probe_id):
    async def go():
        db = await aiosqlite.connect(path)
        from datetime import datetime
        await CalibrationHistoryStore.insert_calibration(
            db, calibration_id=f"CAL-{probe_id}", device_id="EPT", mode="3_point", temperature=25.0,
            slope_average=99.0, slope_total=99.0, status="completed", user_id=1, sensor_id=SENSOR,
            coefficients_json=None, points=[],
            extra={"probe_id": probe_id, "result": "PASS",
                   "next_due_at": compliance.next_due(datetime.now(), compliance.AcceptanceProfile())})
        await db.commit()
        await db.close()
    asyncio.run(go())


def _register(client, probe_id, serial, **details):
    return client.post("/api/probes", json={
        "probe_id": probe_id, "serial_number": serial, "name": "Bench probe", "probe_type": "Glass",
        "manufacturer": "Acme", "sensor_id": SENSOR, **details})


def test_probe_lifecycle_rules(client):
    assert _register(client, "PRB-1", "SN-1").json()["probe"]["status"] == "Registered"
    assert _register(client, "PRB-1", "SN-9").status_code == 409
    assert client.put("/api/probes/PRB-1/status", json={"status": "Active", "reason": "short"}).status_code == 400
    assert client.put("/api/probes/PRB-1/status", json={"status": "Inactive", **REASON}).status_code == 409
    assert client.put("/api/probes/PRB-1/status", json={"status": "active", **REASON}).json()["probe"]["status"] == "Active"

    _register(client, "PRB-2", "SN-2")
    clash = client.put("/api/probes/PRB-2/status", json={"status": "Active", **REASON})
    assert clash.status_code == 409 and "PRB-1" in clash.json()["detail"]
    # An active probe may be taken off its sensor and stays active as a spare.
    assert client.put("/api/probes/PRB-1/assignment", json={"sensor_id": None, **REASON}).status_code == 200
    assert client.put("/api/probes/PRB-1/assignment", json={"sensor_id": SENSOR, **REASON}).status_code == 200

    for status in ("Restricted", "Active", "Inactive", "Retired"):
        assert client.put("/api/probes/PRB-1/status", json={"status": status, **REASON}).status_code == 200
    assert client.put("/api/probes/PRB-1/status", json={"status": "Active", **REASON}).status_code == 409
    detail = client.get("/api/probes/PRB-1").json()
    assert detail["probe"]["allowed_transitions"] == [] and detail["probe"]["retired_at"]
    assert [e["new_status"] for e in reversed(detail["events"])
            if e["event"] != "ASSIGNED"] == [
        "Registered", "Active", "Restricted", "Active", "Inactive", "Retired"]

    db = sqlite3.connect(client.db_path)
    with pytest.raises(sqlite3.IntegrityError, match="permanent"):
        db.execute("DELETE FROM probe_events")
    actions = [r[0] for r in db.execute("SELECT action FROM audit_logs WHERE module = 'PROBE_MANAGEMENT' ORDER BY id")]
    assert actions.count("probe_status_changed") == 5 and actions.count("probe_registered") == 2
    db.close()


def test_measurement_gate_and_permanent_record(client):
    def measure():
        return client.post(f"/api/logs?sensor_id={SENSOR}", json={"field1": "Batch 7", "ph": 1.0})

    blocked = measure()
    assert blocked.status_code == 409 and "No probe is in service" in blocked.json()["detail"]

    _register(client, "PRB-1", "SN-1")
    client.put("/api/probes/PRB-1/status", json={"status": "Active", **REASON})
    blocked = measure()
    assert blocked.status_code == 409 and "not been calibrated" in blocked.json()["detail"]

    _calibrate(client.db_path, "PRB-1")
    created = measure()
    assert created.status_code == 200, created.text
    log = created.json()["log"]
    assert log["ph"] == 7.02 and log["probe_id"] == "PRB-1" and log["calibration_id"] == "CAL-PRB-1"
    assert log["record_id"].startswith("MEAS-") and log["voltage_mv"] == -1.23 and len(log["record_hash"]) == 64

    client.put("/api/probes/PRB-1/status", json={"status": "Restricted", **REASON})
    blocked = measure()
    assert blocked.status_code == 409 and "Restricted" in blocked.json()["detail"]

    # A different probe on the same sensor does not inherit the calibration.
    client.put("/api/probes/PRB-1/status", json={"status": "Inactive", **REASON})
    _register(client, "PRB-2", "SN-2")
    client.put("/api/probes/PRB-2/status", json={"status": "Active", **REASON})
    assert "not been calibrated" in measure().json()["detail"]

    listed = client.get("/api/logs/all").json()
    assert listed["total"] == 1 and listed["logs"][0]["record_id"] == log["record_id"]
    assert client.get("/api/logs/verify").json() == {
        "valid": True, "verified_records": 1, "failed_record_ids": [], "legacy_records_without_hash": 0}

    db = sqlite3.connect(client.db_path)
    for sql in ("UPDATE all_logs SET ph = 6.5", "DELETE FROM all_logs"):
        with pytest.raises(sqlite3.IntegrityError, match="permanent"):
            db.execute(sql)
    rows = db.execute("SELECT action, result FROM audit_logs WHERE action LIKE 'measurement%' "
                      "OR action = 'log_create' ORDER BY id").fetchall()
    assert rows == [("measurement_blocked", "BLOCKED"), ("measurement_blocked", "BLOCKED"),
                    ("log_create", "SUCCESS"), ("measurement_blocked", "BLOCKED"),
                    ("measurement_blocked", "BLOCKED"), ("measurement_integrity_verified", "SUCCESS")]
    # Tampering behind the triggers is still caught by the hash.
    db.execute("DROP TRIGGER prevent_all_logs_update")
    db.execute("UPDATE all_logs SET ph = 6.5")
    db.commit()
    db.close()
    verdict = client.get("/api/logs/verify").json()
    assert not verdict["valid"] and verdict["failed_record_ids"] == [log["record_id"]]

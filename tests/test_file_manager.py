"""Managed files: registration, versions, integrity, status changes (over HTTP)."""
import asyncio
import sqlite3

import aiosqlite
import pytest
from fastapi import FastAPI

from app import deps
from app.api.routes import calibration_history_routes_db, file_routes
from app.infrastructure import database as database_module
from app.infrastructure.calibration_history_store_db import CalibrationHistoryStore
from app.infrastructure.database import Database
from tests.asgi_client import AsgiClient

REASON = {"reason": "Needed for the quarterly audit"}


@pytest.fixture
def client(tmp_path):
    path = tmp_path / "db" / "files.db"
    asyncio.run(Database(db_path=path).init_database())

    async def seed():
        db = await aiosqlite.connect(path)
        await CalibrationHistoryStore.insert_calibration(
            db, calibration_id="CAL-X", device_id="EPT", mode="3_point", temperature=25.0,
            slope_average=99.0, slope_total=99.0, status="completed", user_id=1, sensor_id=None,
            coefficients_json=None,
            points=[{"step": 0, "buffer_ph": 7.0, "buffer_name": "pH 7", "captured_voltage": 0.1,
                     "datetime": "2026-01-01T10:00:00", "deviation_ph": 0.002, "back_calculated_ph": 7.002}],
            extra={"result": "PASS", "failure_reasons": "[]"})
        await db.commit()
        await db.close()
    asyncio.run(seed())

    async def get_db():
        db = await aiosqlite.connect(path)
        db.row_factory = aiosqlite.Row
        try:
            yield db
        finally:
            await db.close()

    async def current_user():
        return {"id": 1, "username": "admin", "full_name": "Admin", "role": "admin"}

    app = FastAPI()
    app.include_router(file_routes.get_router())
    app.include_router(calibration_history_routes_db.get_router())
    app.dependency_overrides[database_module.get_db] = get_db
    app.dependency_overrides[deps.get_current_user] = current_user
    test_client = AsgiClient(app, headers={"authorization": "Bearer test"})
    test_client.db_path = path
    return test_client


def _confirm_password(path):
    """Stand in for POST /api/auth/reauthenticate: a session confirmed just now."""
    from app.services.auth_service import hash_token, local_now_str
    db = sqlite3.connect(path)
    db.execute("DELETE FROM sessions")
    db.execute("INSERT INTO sessions (user_id, token, is_active, reauthenticated_at) VALUES (1, ?, 1, ?)",
               (hash_token("test"), local_now_str()))
    db.commit()
    db.close()


def test_reports_are_versioned_verified_and_never_erased(client):
    first = client.get("/api/calibration/history/CAL-X/report")
    assert first.status_code == 200 and first.content.startswith(b"%PDF")
    assert first.headers["x-report-id"] == "CAL-X-V1"
    second = client.get("/api/calibration/history/CAL-X/report")
    assert second.headers["x-report-id"] == "CAL-X-V2"
    csv = client.get("/api/calibration/history/export?format=csv")
    assert csv.status_code == 200

    listed = client.get("/api/files").json()
    assert listed["total"] == 3
    by_id = {f["file_id"]: f for f in listed["files"]}
    v1, v2 = by_id[first.headers["x-file-id"]], by_id[second.headers["x-file-id"]]
    assert (v1["file_status"], v1["version"], v2["file_status"], v2["version"]) == ("SUPERSEDED", 1, "ACTIVE", 2)
    assert "storage_path" not in v1 and len(v1["checksum"]) == 64
    detail = client.get(f"/api/files/{v2['file_id']}").json()
    assert [v["version"] for v in detail["versions"]] == [2, 1] and detail["review_stage"] == "PENDING"

    url = f"/api/files/{v2['file_id']}/download?reason=Needed+for+the+quarterly+audit"
    refused = client.get(url)
    assert refused.status_code == 403 and refused.headers["x-reason"] == "REAUTHENTICATION_REQUIRED"
    _confirm_password(client.db_path)
    assert client.get(f"/api/files/{v2['file_id']}/download?reason=short").status_code == 400
    download = client.get(url)
    assert download.status_code == 200 and download.content == second.content
    assert download.headers["x-checksum-sha256"] == v2["checksum"]

    assert client.post(f"/api/files/{v2['file_id']}/restore", json=REASON).status_code == 409
    assert client.post(f"/api/files/{v2['file_id']}/archive", json=REASON).json()["file"]["file_status"] == "ARCHIVED"
    assert client.post(f"/api/files/{v2['file_id']}/delete", json=REASON).json()["file"]["file_status"] == "DELETED"
    assert client.get(url).status_code == 409
    assert client.get("/api/files").json()["total"] == 2
    assert client.get("/api/files?include_deleted=true").json()["total"] == 3
    assert client.post(f"/api/files/{v2['file_id']}/restore", json=REASON).json()["file"]["file_status"] == "ACTIVE"
    # Restoring an old version keeps it superseded.
    client.post(f"/api/files/{v1['file_id']}/archive", json=REASON)
    assert client.post(f"/api/files/{v1['file_id']}/restore", json=REASON).json()["file"]["file_status"] == "SUPERSEDED"

    db = sqlite3.connect(client.db_path)
    for sql in ("UPDATE managed_files SET checksum = 'x'", "DELETE FROM managed_files"):
        with pytest.raises(sqlite3.IntegrityError, match="permanent"):
            db.execute(sql)
    stored = db.execute("SELECT storage_path FROM managed_files WHERE file_id = ?", (v2["file_id"],)).fetchone()[0]
    db.close()

    assert client.get("/api/files/verify").json()["valid"]
    target = client.db_path.parent / "managed_files" / stored
    target.chmod(0o640)
    target.write_bytes(b"tampered")
    verdict = client.get("/api/files/verify").json()
    assert not verdict["valid"] and verdict["failed_file_ids"] == [v2["file_id"]]
    blocked = client.get(url)
    assert blocked.status_code == 409 and "Integrity check failed" in blocked.json()["detail"]

    db = sqlite3.connect(client.db_path)
    actions = [r[0] for r in db.execute("SELECT action FROM audit_logs WHERE module = 'FILE_MANAGER' ORDER BY id")]
    db.close()
    for expected in ("file_registered", "file_version_registered", "file_downloaded", "file_archived",
                     "file_soft_deleted", "file_restored", "file_integrity_failed",
                     "file_download_integrity_failed", "file_restored_blocked"):
        assert expected in actions, expected

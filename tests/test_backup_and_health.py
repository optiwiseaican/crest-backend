"""Backup, verification, retention, restore with rollback, and system health."""
import asyncio
import sqlite3
import zipfile
from datetime import datetime

import aiosqlite
import pytest

from app.infrastructure.database import Database
from app.services import backup_service as backups
from app.services import health_service as health
from app.services.audit_service import AuditService
from app.services.backup_service import BackupError

ADMIN = {"id": 1, "username": "admin", "full_name": "Admin", "role": "admin"}
REASON = "Recovering from a corrupted import"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "data" / "app.db"
    run(Database(db_path=path).init_database())
    files = path.parent / "managed_files" / "audit_export"
    files.mkdir(parents=True)
    (files / "one.csv").write_text("a,b\n1,2\n")
    return path


async def _connect(path):
    db = await aiosqlite.connect(path)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA foreign_keys = ON")
    return db


async def _note(db, text):
    await AuditService.log_action(db=db, user_id=1, action="test_marker", new_value=text)


def test_backup_is_complete_verified_and_tamper_evident(db_path):
    async def scenario():
        db = await _connect(db_path)
        try:
            item = await backups.create_backup(db, backup_type=backups.MANUAL, user=ADMIN)
            assert item["status"] == "SUCCESS_VALIDATED" and item["backup_type"] == "FULL_MANUAL"
            assert item["created_by"] == "admin" and len(item["checksum"]) == 64
            assert item["record_counts"]["users"] == 1 and item["record_counts"]["sessions"] == 0
            package = await backups.package_path(db, item["backup_id"])
            with zipfile.ZipFile(package) as archive:
                assert {"manifest.json", backups.DB_ENTRY, "managed_files/audit_export/one.csv"} <= set(
                    archive.namelist())
            assert (await backups.verify_backup(db, item["backup_id"]))["valid"]
            assert [b["backup_id"] for b in await backups.list_backups(db)] == [item["backup_id"]]

            package.chmod(0o640)
            with open(package, "ab") as handle:
                handle.write(b"x")
            verdict = await backups.verify_backup(db, item["backup_id"])
            assert not verdict["valid"] and "SHA-256" in verdict["problems"][0]
            with pytest.raises(BackupError, match="cannot be restored"):
                await backups.restore_backup(db, item["backup_id"], reason=REASON, user=ADMIN)
            with pytest.raises(BackupError) as info:
                await backups.verify_backup(db, "../../etc/passwd")
            assert info.value.status_code == 404
            actions = [r[0] for r in await (await db.execute(
                "SELECT action FROM audit_logs WHERE module = 'BACKUP_RESTORE' ORDER BY id")).fetchall()]
            assert actions == ["backup_completed", "restore_blocked"]
        finally:
            await db.close()
    run(scenario())


def test_retention_keeps_the_newest(db_path):
    async def scenario():
        db = await _connect(db_path)
        try:
            await backups.update_schedule(db, {"keep_count": 2}, 1)
            await db.commit()
            made = []
            for _ in range(3):
                made.append((await backups.create_backup(db, backup_type=backups.MANUAL, user=ADMIN))["backup_id"])
                await asyncio.sleep(1.05)
            left = [b["backup_id"] for b in await backups.list_backups(db)]
            assert left == [made[2], made[1]]
            row = await (await db.execute(
                "SELECT entity_id FROM audit_logs WHERE action = 'backup_retention_deleted'")).fetchone()
            assert row[0] == made[0]
        finally:
            await db.close()
    run(scenario())


def test_schedule_settings_and_next_run(db_path, tmp_path):
    async def scenario():
        db = await _connect(db_path)
        try:
            target = tmp_path / "usb" / "backups"
            changed = await backups.update_schedule(
                db, {"enabled": "true", "frequency": "weekly", "start_time": "3:05", "directory": str(target)}, 1)
            assert changed["start_time"] == ("02:00", "03:05") and target.is_dir()
            assert await backups.backup_directory(db) == target
            for bad in ({"frequency": "HOURLY"}, {"start_time": "25:00"}, {"keep_count": 0},
                        {"directory": "relative/path"}, {"nonsense": 1}):
                with pytest.raises(BackupError):
                    await backups.update_schedule(db, bad, 1)
        finally:
            await db.close()
    run(scenario())
    daily = {"enabled": True, "frequency": "DAILY", "start_time": "02:00"}
    now = datetime(2026, 5, 10, 9, 0)
    assert backups.next_run({**daily, "enabled": False}, None, now) is None
    assert backups.next_run(daily, None, now) == datetime(2026, 5, 10, 2, 0)          # overdue: run now
    assert backups.next_run(daily, datetime(2026, 5, 10, 2, 1), now) == datetime(2026, 5, 11, 2, 0)
    assert backups.next_run({**daily, "frequency": "WEEKLY"}, datetime(2026, 5, 10, 2, 1), now) == datetime(2026, 5, 17, 2, 0)
    assert backups.next_run({**daily, "frequency": "MONTHLY"}, datetime(2026, 12, 31, 2, 1), now) == datetime(2027, 1, 28, 2, 0)


def test_restore_brings_back_the_backup_and_keeps_a_safety_copy(db_path):
    async def scenario():
        db = await _connect(db_path)
        other = await _connect(db_path)          # a second open connection, like the sensor loop's
        try:
            await _note(db, "before backup")
            backup = await backups.create_backup(db, backup_type=backups.MANUAL, user=ADMIN)
            await _note(db, "after backup")
            await db.execute("INSERT INTO sessions (user_id, token, is_active) VALUES (1, 'tok', 1)")
            await db.commit()
            (db_path.parent / "managed_files" / "audit_export" / "one.csv").unlink()

            result = await backups.restore_backup(db, backup["backup_id"], reason=REASON, user=ADMIN)
            assert result["managed_files_restored"] == 1
            assert (db_path.parent / "managed_files" / "audit_export" / "one.csv").exists()

            for conn in (db, other):             # both connections see the restored data
                markers = [r[0] for r in await (await conn.execute(
                    "SELECT new_value FROM audit_logs WHERE action = 'test_marker'")).fetchall()]
                assert markers == ["before backup"]
                assert (await (await conn.execute("SELECT COUNT(*) FROM sessions")).fetchone())[0] == 0
            assert (await AuditService.verify_integrity(db)).valid
            last = await (await db.execute(
                "SELECT action, reason, new_value FROM audit_logs ORDER BY id DESC LIMIT 1")).fetchone()
            assert last["action"] == "restore_completed" and last["reason"] == REASON
            assert result["safety_backup_id"] in last["new_value"]

            # The safety copy holds what was there just before the restore, and is listed.
            listed = {b["backup_id"]: b for b in await backups.list_backups(db)}
            assert listed[result["safety_backup_id"]]["safety_copy"]
            safety = await backups.package_path(db, result["safety_backup_id"])
            with zipfile.ZipFile(safety) as archive:
                archive.extract(backups.DB_ENTRY, db_path.parent / "peek")
            peek = sqlite3.connect(db_path.parent / "peek" / backups.DB_ENTRY)
            assert peek.execute("SELECT COUNT(*) FROM audit_logs WHERE new_value = 'after backup'").fetchone()[0] == 1
            peek.close()
            # Triggers still protect the restored records.
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                await db.execute("DELETE FROM audit_logs")
        finally:
            await db.close()
            await other.close()
    run(scenario())


def test_failed_restore_puts_the_previous_data_back(db_path, monkeypatch):
    async def scenario():
        db = await _connect(db_path)
        try:
            backup = await backups.create_backup(db, backup_type=backups.MANUAL, user=ADMIN)
            await _note(db, "must survive")

            async def broken(live):
                return "Audit trail verification failed: simulated"
            monkeypatch.setattr(backups, "_check_live", broken)
            with pytest.raises(BackupError, match="previous data was put back"):
                await backups.restore_backup(db, backup["backup_id"], reason=REASON, user=ADMIN)
            assert not backups.restore_active()
            rows = [tuple(r) for r in await (await db.execute(
                "SELECT action FROM audit_logs WHERE action IN ('test_marker', 'restore_failed_rolled_back') "
                "ORDER BY id")).fetchall()]
            assert rows == [("test_marker",), ("restore_failed_rolled_back",)]
            assert (await AuditService.verify_integrity(db)).valid
        finally:
            await db.close()
    run(scenario())


class Store:
    def __init__(self, readings):
        self.readings = readings

    async def get_all_sensors(self):
        return self.readings


def test_health_rules_and_change_alerts(db_path):
    gib = 1024 ** 3
    assert health.storage_status(100 * gib, 50 * gib) == "Healthy"
    assert health.storage_status(100 * gib, 9 * gib) == "Warning"
    assert health.storage_status(4 * gib, int(0.9 * gib)) == "Warning"
    assert health.storage_status(100 * gib, 4 * gib) == "Critical"
    assert health.storage_status(2 * gib, 400 * 1024 ** 2) == "Critical"
    part = lambda status: {"status": status}                                  # noqa: E731
    assert health.overall_status([part("Healthy"), part("Warning")]) == "Warning"
    assert health.overall_status([part("Critical"), part("Offline"), part("Warning")]) == "Offline"

    async def scenario():
        db = await _connect(db_path)
        try:
            await db.execute("INSERT OR IGNORE INTO sensors (sensor_id, device_id) VALUES ('PH-001', 'EPT')")
            await db.commit()
            report = await health.run_checks(db, Store({}))
            by_key = {c["key"]: c for c in report["components"]}
            assert set(by_key) == {"application", "database", "storage", "audit_trail", "backup",
                                   "backup_storage", "sensors", "time"}
            assert by_key["database"]["status"] == "Healthy" and by_key["audit_trail"]["status"] == "Healthy"
            assert by_key["sensors"]["status"] == "Offline" and by_key["backup"]["status"] == "Warning"
            assert report["overall"] == "Offline" and "Sensors" in report["affected"]

            async def alerts():
                return [r[0] for r in await (await db.execute(
                    "SELECT action FROM audit_logs WHERE module = 'SYSTEM_HEALTH' ORDER BY id")).fetchall()]
            first = await alerts()
            assert "system_health_sensors_offline" in first and "system_health_backup_warning" in first
            await health.run_checks(db, Store({}))
            assert await alerts() == first                     # unchanged status: no repeated alert

            await backups.create_backup(db, backup_type=backups.MANUAL, user=ADMIN)
            report = await health.run_checks(db, Store({"PH-001": {"status": "RUN"}}))
            by_key = {c["key"]: c for c in report["components"]}
            assert by_key["sensors"]["status"] == "Warning"    # online but no probe / calibration
            assert by_key["backup"]["message"] == "Scheduled backups are switched off."
            assert by_key["backup_storage"]["status"] == "Healthy"
            assert "system_health_backup_storage_normal" in await alerts()
        finally:
            await db.close()
    run(scenario())

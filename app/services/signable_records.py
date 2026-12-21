"""What can be electronically signed. Imported once at startup to register each type."""
from typing import Any, Dict, Optional

import aiosqlite

from .esignature_service import APPROVED_BY, RecordType, register_record_type


async def _load_calibration(db: aiosqlite.Connection, record_id: str) -> Optional[Dict[str, Any]]:
    row = await (await db.execute(
        "SELECT * FROM calibrations WHERE calibration_id = ?", (record_id,))).fetchone()
    return dict(row) if row else None


def _check_calibration(record: Dict[str, Any], meaning: str) -> Optional[str]:
    if meaning == APPROVED_BY and str(record.get("status") or "").lower() != "completed":
        return "Only completed passing calibration records can be approved."
    return None


register_record_type(RecordType(
    key="calibration", label="Calibration record",
    load=_load_calibration, check=_check_calibration))


async def _load_measurement(db: aiosqlite.Connection, record_id: str) -> Optional[Dict[str, Any]]:
    row = await (await db.execute(
        "SELECT * FROM all_logs WHERE record_id = ?", (record_id,))).fetchone()
    return dict(row) if row else None


register_record_type(RecordType(
    key="measurement", label="Measurement record", load=_load_measurement))


async def _load_file(db: aiosqlite.Connection, record_id: str) -> Optional[Dict[str, Any]]:
    row = await (await db.execute(
        "SELECT * FROM managed_files WHERE file_id = ?", (record_id,))).fetchone()
    return dict(row) if row else None


def _check_file(record: Dict[str, Any], meaning: str) -> Optional[str]:
    if record.get("file_status") != "ACTIVE":
        return f"Only active files can be signed; this file is {record.get('file_status')}."
    return None


register_record_type(RecordType(key="file", label="Report or export file",
                                load=_load_file, check=_check_file))

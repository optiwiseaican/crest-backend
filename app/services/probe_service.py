"""Probe (electrode) registry and lifecycle.

A probe is registered once, assigned to a sensor channel and moved through

    Registered -> Active <-> Restricted
                    |  \\        |
                    v   v       v
                 Inactive -> Retired            (Retired is final)

Every change is written to `probe_events` (append-only) and the audit trail. A sensor's
calibration belongs to the probe it was made with: fit a different probe and the sensor
must be calibrated again.
"""
from typing import Any, Dict, List, Optional

import aiosqlite

from .auth_service import local_now_str

REGISTERED, ACTIVE, RESTRICTED, INACTIVE, RETIRED = (
    "Registered", "Active", "Restricted", "Inactive", "Retired")
STATUSES = (REGISTERED, ACTIVE, RESTRICTED, INACTIVE, RETIRED)
# Statuses in which the probe occupies its sensor channel.
IN_SERVICE = (ACTIVE, RESTRICTED)

TRANSITIONS = {
    REGISTERED: (ACTIVE, RETIRED),
    ACTIVE: (RESTRICTED, INACTIVE, RETIRED),
    RESTRICTED: (ACTIVE, INACTIVE, RETIRED),
    INACTIVE: (ACTIVE, RETIRED),
    RETIRED: (),
}
STATUS_MEANING = {
    REGISTERED: "Recorded but not yet in service.",
    ACTIVE: "In service. Measurements may be recorded.",
    RESTRICTED: "In service for calibration and checks only. Measurements are blocked.",
    INACTIVE: "Taken out of service. Can be activated again.",
    RETIRED: "Permanently out of service.",
}


class ProbeError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


_SELECT = """
    SELECT p.*, u.username AS registered_by_username
    FROM probes p LEFT JOIN users u ON u.id = p.registered_by
"""


def _public(row: Any) -> Dict[str, Any]:
    probe = dict(row)
    probe["allowed_transitions"] = list(TRANSITIONS.get(probe["status"], ()))
    probe["status_meaning"] = STATUS_MEANING.get(probe["status"])
    return probe


async def list_probes(db: aiosqlite.Connection, sensor_id: Optional[str] = None,
                      status: Optional[str] = None) -> List[Dict[str, Any]]:
    clauses, params = [], []
    for column, value in (("p.sensor_id", sensor_id), ("p.status", status)):
        if value:
            clauses.append(f"{column} = ?")
            params.append(value)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    cursor = await db.execute(_SELECT + where + " ORDER BY p.id DESC", params)
    return [_public(row) for row in await cursor.fetchall()]


async def get_probe(db: aiosqlite.Connection, probe_id: str) -> Dict[str, Any]:
    row = await (await db.execute(_SELECT + " WHERE p.probe_id = ?", (probe_id,))).fetchone()
    if row is None:
        raise ProbeError("Probe not found", 404)
    return _public(row)


async def in_service_probe(db: aiosqlite.Connection, sensor_id: str) -> Optional[Dict[str, Any]]:
    """The Active or Restricted probe fitted to a sensor, if any."""
    row = await (await db.execute(
        "SELECT * FROM probes WHERE sensor_id = ? AND status IN (?, ?)",
        (sensor_id, *IN_SERVICE))).fetchone()
    return dict(row) if row else None


async def _event(db: aiosqlite.Connection, probe: Dict[str, Any], event: str, old_status: Optional[str],
                 new_status: Optional[str], reason: Optional[str], user: Dict[str, Any],
                 detail: Optional[str] = None) -> None:
    await db.execute(
        "INSERT INTO probe_events (probe_id, event, old_status, new_status, sensor_id, detail, reason, "
        "performed_by, performed_by_username, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (probe["probe_id"], event, old_status, new_status, probe.get("sensor_id"), detail, reason,
         user["id"], user.get("username"), local_now_str()))


async def register(db: aiosqlite.Connection, *, probe_id: str, serial_number: str,
                   manufacturer: Optional[str], model: Optional[str], sensor_id: Optional[str],
                   notes: Optional[str], user: Dict[str, Any]) -> Dict[str, Any]:
    """Add a probe in status Registered (no commit)."""
    probe_id, serial_number = probe_id.strip(), serial_number.strip()
    if not probe_id or not serial_number:
        raise ProbeError("Probe ID and serial number are required")
    clash = await (await db.execute(
        "SELECT probe_id FROM probes WHERE probe_id = ? OR serial_number = ?",
        (probe_id, serial_number))).fetchone()
    if clash:
        raise ProbeError("A probe with this ID or serial number is already registered", 409)
    await db.execute(
        "INSERT INTO probes (probe_id, serial_number, manufacturer, model, sensor_id, status, notes, "
        "registered_at, registered_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (probe_id, serial_number, manufacturer, model, sensor_id, REGISTERED, notes,
         local_now_str(), user["id"]))
    probe = await get_probe(db, probe_id)
    await _event(db, probe, "REGISTERED", None, REGISTERED, None, user)
    return probe


async def change_status(db: aiosqlite.Connection, probe_id: str, new_status: str, reason: str,
                        user: Dict[str, Any]) -> Dict[str, Any]:
    """Move a probe to another lifecycle status (no commit). Returns the probe as it was."""
    probe = await get_probe(db, probe_id)
    old = probe["status"]
    if new_status not in STATUSES:
        raise ProbeError(f"Status must be one of: {', '.join(STATUSES)}")
    if new_status == old:
        raise ProbeError(f"The probe is already {old}", 409)
    if new_status not in TRANSITIONS[old]:
        allowed = ", ".join(TRANSITIONS[old]) or "nothing (it is final)"
        raise ProbeError(f"A {old} probe cannot become {new_status}. Allowed: {allowed}.", 409)
    if new_status in IN_SERVICE:
        if not probe["sensor_id"]:
            raise ProbeError("Assign the probe to a sensor before putting it in service", 409)
        other = await in_service_probe(db, probe["sensor_id"])
        if other and other["probe_id"] != probe_id:
            raise ProbeError(
                f"Sensor {probe['sensor_id']} already has probe {other['probe_id']} in service. "
                "Take that probe out of service first.", 409)
    stamp = {ACTIVE: "activated_at", RETIRED: "retired_at"}.get(new_status)
    await db.execute(
        f"UPDATE probes SET status = ?{f', {stamp} = ?' if stamp else ''} WHERE probe_id = ?",
        (new_status, local_now_str(), probe_id) if stamp else (new_status, probe_id))
    await _event(db, probe, "STATUS_CHANGED", old, new_status, reason, user)
    return probe


async def assign(db: aiosqlite.Connection, probe_id: str, sensor_id: Optional[str], reason: str,
                 user: Dict[str, Any]) -> Dict[str, Any]:
    """Assign a probe to a sensor channel, or to none (no commit). Only while out of service."""
    probe = await get_probe(db, probe_id)
    if probe["status"] in IN_SERVICE:
        raise ProbeError("Take the probe out of service (Inactive) before moving it", 409)
    if probe["status"] == RETIRED:
        raise ProbeError("A retired probe cannot be assigned", 409)
    if (probe["sensor_id"] or None) == (sensor_id or None):
        raise ProbeError("The probe is already assigned there", 409)
    await db.execute("UPDATE probes SET sensor_id = ? WHERE probe_id = ?", (sensor_id, probe_id))
    await _event(db, {**probe, "sensor_id": sensor_id}, "ASSIGNED", probe["status"], probe["status"],
                 reason, user, detail=f"{probe['sensor_id'] or 'none'} -> {sensor_id or 'none'}")
    return probe


async def events(db: aiosqlite.Connection, probe_id: str) -> List[Dict[str, Any]]:
    await get_probe(db, probe_id)
    cursor = await db.execute(
        "SELECT * FROM probe_events WHERE probe_id = ? ORDER BY id DESC LIMIT 500", (probe_id,))
    return [dict(row) for row in await cursor.fetchall()]

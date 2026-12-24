"""Probe (electrode) registry, lifecycle, history and use.

A probe is registered once with its master data, fitted to a sensor channel and moved through

    Registered -> Active <-> Restricted
                    |  \\        |
                    v   v       v
                 Inactive -> Retired            (Retired is final)

* Only an Active, unexpired probe may be used (see `probe_lifecycle`).
* An Active or Restricted probe with a sensor is *in service* there; one at most per sensor.
  An Active probe without a sensor is a spare, ready to be selected for a calibration.
* `probe_assignments` keeps every period a probe was in service on a sensor,
  `probe_usage_sessions` every period its sensor page was open.
* Every change is written to `probe_events` (append-only) and the audit trail. A sensor's
  calibration belongs to the probe it was made with: fit a different probe and the sensor
  must be calibrated again.

Nothing here commits, except where a docstring says so: the caller's audit entry does.
"""
import asyncio
import hashlib
import io
import json
import re
from datetime import date, datetime
from typing import Any, Dict, List, Mapping, Optional, Tuple

import aiosqlite

from . import calibration_compliance as compliance
from . import probe_lifecycle as lifecycle
from .auth_service import local_now_str
from .probe_lifecycle import ACTIVE, INACTIVE, REGISTERED, RESTRICTED, RETIRED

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
    REGISTERED: "Recorded but not activated. Cannot be used yet.",
    ACTIVE: "Available for calibration and measurement.",
    RESTRICTED: "Blocked: no calibration or measurement until it is activated again.",
    INACTIVE: "Taken out of use for now. Can be activated again.",
    RETIRED: "Permanently out of service. Its history stays available.",
}
MEASUREMENT_PH, MEASUREMENT_EC = "PH", "EC"
GENERATED_ID = re.compile(r"PRB-(\d+)", re.IGNORECASE)
# The ID is part of web addresses and file names.
VALID_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

# Editable master data: column -> label.
TEXT_FIELDS = {
    "name": "Probe name", "serial_number": "Serial number", "probe_type": "Probe type",
    "manufacturer": "Make", "model": "Model", "technology": "Technology",
    "measurement_type": "Measurement type", "measurement_range": "Measurement range",
    "temperature_range": "Temperature range", "notes": "Remarks",
}
DATE_FIELDS = {
    "manufacturing_date": "Manufacturing date", "purchase_date": "Purchase date",
    "activation_date": "Activation date", "manufacturer_expiry_date": "Manufacturer expiry date",
}
NUMBER_FIELDS = {
    "operational_life_months": ("Operational life", 600, "months"),
    "calibration_interval_days": ("Calibration interval", 3650, "days"),
}
MASTER_FIELDS = (*TEXT_FIELDS, *DATE_FIELDS, *NUMBER_FIELDS)
REQUIRED_FIELDS = ("name", "serial_number", "probe_type", "manufacturer")


class ProbeError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


_SELECT = """
    SELECT p.*, u.username AS registered_by_username, f.updated_at AS photo_updated_at
    FROM probes p LEFT JOIN users u ON u.id = p.registered_by
    LEFT JOIN probe_photos f ON f.probe_id = p.probe_id
"""


def fitted_sensor(probe: Mapping[str, Any]) -> Optional[str]:
    """The sensor the probe is in service on, or None."""
    return probe["sensor_id"] if probe["status"] in IN_SERVICE and probe["sensor_id"] else None


def _public(row: Any) -> Dict[str, Any]:
    probe = dict(row)
    today = date.today()
    decision = lifecycle.use_decision(probe, today)
    probe.update(
        allowed_transitions=list(TRANSITIONS.get(probe["status"], ())),
        status_meaning=STATUS_MEANING.get(probe["status"]),
        fitted_sensor_id=fitted_sensor(probe),
        condition=lifecycle.condition(probe, today),
        expiry=lifecycle.expiry(probe, today).as_dict(),
        use={"allowed": decision.allowed, "overridable": decision.overridable,
             "message": decision.message},
        has_photo=probe["photo_updated_at"] is not None)
    return probe


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------
async def get_probe(db: aiosqlite.Connection, probe_id: str) -> Dict[str, Any]:
    row = await (await db.execute(
        _SELECT + " WHERE p.probe_id = ? COLLATE NOCASE", (probe_id.strip(),))).fetchone()
    if row is None:
        raise ProbeError("Probe not found", 404)
    return _public(row)


async def in_service_probe(db: aiosqlite.Connection, sensor_id: str) -> Optional[Dict[str, Any]]:
    """The Active or Restricted probe fitted to a sensor, if any."""
    row = await (await db.execute(
        "SELECT * FROM probes WHERE sensor_id = ? AND status IN (?, ?)",
        (sensor_id, *IN_SERVICE))).fetchone()
    return dict(row) if row else None


async def _calibrations(db: aiosqlite.Connection, probe_id: Optional[str]) -> Dict[str, List[Dict[str, Any]]]:
    """Calibrations made with each probe, oldest first, keyed by probe ID."""
    where, params = ("= ?", [probe_id]) if probe_id else ("IS NOT NULL", [])
    cursor = await db.execute(f"""
        SELECT c.id, c.calibration_id, c.probe_id, c.sensor_id, c.timestamp, c.mode, c.status, c.result,
               c.slope_average, c.offset_mv, c.max_deviation_ph, c.failure_reasons, c.acceptance_profile,
               c.next_due_at, COALESCE(c.operator_name, c.operator_username, u.full_name) AS performed_by,
               i.reason AS invalidation_reason
        FROM calibrations c LEFT JOIN users u ON u.id = c.performed_by
        LEFT JOIN calibration_invalidations i ON i.calibration_row_id = c.id
        WHERE c.probe_id {where} AND c.status IN ('completed', 'failed') ORDER BY c.id""", params)
    found: Dict[str, List[Dict[str, Any]]] = {}
    for row in await cursor.fetchall():
        item = dict(row)
        item["invalidated"] = item["invalidation_reason"] is not None
        item["accepted"] = item["status"] == "completed" and not item["invalidated"]
        for key, empty in (("failure_reasons", []), ("acceptance_profile", {})):
            try:
                item[key] = json.loads(item[key]) if item[key] else empty
            except ValueError:
                item[key] = empty
        found.setdefault(item["probe_id"], []).append(item)
    return found


async def _usage(db: aiosqlite.Connection, probe_id: Optional[str]) -> Dict[str, Dict[str, Any]]:
    where, params = (" WHERE probe_id = ?", [probe_id]) if probe_id else ("", [])
    usage: Dict[str, Dict[str, Any]] = {}
    # With MAX as the only min/max, SQLite takes `username` from the row that holds it.
    cursor = await db.execute(f"""
        SELECT probe_id, COUNT(*) AS sessions, MAX(started_at) AS last_used_at, username AS last_used_by
        FROM probe_usage_sessions{where} GROUP BY probe_id""", params)
    for row in await cursor.fetchall():
        usage[row["probe_id"]] = {k: row[k] for k in row.keys() if k != "probe_id"}
    cursor = await db.execute(f"""
        SELECT probe_id, SUM(MAX(0, (julianday(COALESCE(ended_at, last_seen_at)) - julianday(started_at)) * 86400)),
               MIN(started_at)
        FROM probe_usage_sessions{where} GROUP BY probe_id""", params)
    for row in await cursor.fetchall():
        usage[row[0]].update(duration_seconds=round(row[1] or 0), first_used_at=row[2])
    cursor = await db.execute(
        "SELECT probe_id, COUNT(*) FROM all_logs WHERE "
        + ("probe_id = ?" if probe_id else "probe_id IS NOT NULL") + " GROUP BY probe_id", params)
    for row in await cursor.fetchall():
        usage.setdefault(row[0], {})["readings"] = row[1]
    empty = {"sessions": 0, "first_used_at": None, "last_used_at": None, "last_used_by": None,
             "duration_seconds": 0, "readings": 0}
    return {key: {**empty, **value} for key, value in usage.items()} | {"": empty}


def _with_history(probe: Dict[str, Any], calibrations: List[Dict[str, Any]], usage: Dict[str, Any],
                  profile: compliance.AcceptanceProfile) -> Dict[str, Any]:
    """`probe` with its calibration state, slope trend and usage totals."""
    current = [c for c in calibrations if not c["invalidated"]]
    # In service, only calibrations on that sensor count: the same rule as the use gate.
    sensor = probe["fitted_sensor_id"]
    relevant = [c for c in current if sensor is None or c["sensor_id"] == sensor]
    accepted = [c for c in relevant if c["accepted"]]
    interval = int(probe.get("calibration_interval_days") or 0)
    due = compliance.sensor_status(relevant[-1] if relevant else None, accepted[-1] if accepted else None,
                                   profile, probe_interval_days=interval)
    all_accepted = [c for c in current if c["accepted"]]
    limits = all_accepted[-1]["acceptance_profile"] if all_accepted else {}
    trend = lifecycle.slope_trend(
        [lifecycle.TrendPoint(c["slope_average"], c["accepted"], c["mode"] or "") for c in current],
        limits.get("slope_min_pct"), limits.get("slope_max_pct"))
    last = calibrations[-1] if calibrations else None
    return {**probe, "trend": trend, "usage": usage, "calibration": {
        "count": len(calibrations),
        "failed_count": sum(1 for c in calibrations if not c["accepted"]),
        "last_at": last["timestamp"] if last else None,
        "last_result": _result_label(last) if last else None,
        "status": due["status"], "label": due["label"], "due_at": due["due_at"],
        "days_until_due": due["days_until_due"],
        "latest_offset_mv": all_accepted[-1]["offset_mv"] if all_accepted else None,
        "interval_days": interval or profile.frequency_days,
    }}


def _result_label(calibration: Mapping[str, Any]) -> str:
    return "INVALIDATED" if calibration["invalidated"] else calibration["result"] or "Not evaluated"


async def list_probes(db: aiosqlite.Connection, sensor_id: Optional[str] = None,
                      status: Optional[str] = None) -> List[Dict[str, Any]]:
    """Every probe with its expiry, calibration state, slope trend and usage, newest first."""
    clauses, params = [], []
    for column, value in (("p.sensor_id", sensor_id), ("p.status", status)):
        if value:
            clauses.append(f"{column} = ?")
            params.append(value)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = await (await db.execute(_SELECT + where + " ORDER BY p.id DESC", params)).fetchall()
    calibrations, usage = await _calibrations(db, None), await _usage(db, None)
    profile = await compliance.load_profile(db)
    return [_with_history(probe, calibrations.get(probe["probe_id"], []),
                          usage.get(probe["probe_id"], usage[""]), profile)
            for probe in map(_public, rows)]


async def profile(db: aiosqlite.Connection, probe_id: str, limit: int = 100) -> Dict[str, Any]:
    """One probe with its complete state and its latest history, newest first.
    `limit` caps each list (-1 = everything); `totals` holds the full counts."""
    probe = await get_probe(db, probe_id)
    key = probe["probe_id"]
    calibrations = (await _calibrations(db, key)).get(key, [])
    usage = await _usage(db, key)
    for item in calibrations:
        item["result_label"] = _result_label(item)

    async def newest(table: str) -> List[Dict[str, Any]]:
        cursor = await db.execute(
            f"SELECT * FROM {table} WHERE probe_id = ? ORDER BY id DESC LIMIT ?", (key, limit))
        return [dict(row) for row in await cursor.fetchall()]

    sessions = await newest("probe_usage_sessions")
    cutoff = compliance.usage_session_cutoff()
    for session in sessions:
        session["in_progress"] = session["ended_at"] is None and session["last_seen_at"] >= cutoff
        end = session["ended_at"] or session["last_seen_at"]
        session["ended_at"] = None if session["in_progress"] else end
        session["duration_seconds"] = max(0, round(
            (datetime.fromisoformat(end) - datetime.fromisoformat(session["started_at"])).total_seconds()))
    newest_first = calibrations[::-1]
    return {
        "probe": _with_history(probe, calibrations, usage.get(key, usage[""]),
                               await compliance.load_profile(db)),
        "calibrations": newest_first if limit < 0 else newest_first[:limit],
        "assignments": await newest("probe_assignments"),
        "sessions": sessions,
        "events": await newest("probe_events"),
        "totals": {"calibrations": len(calibrations), "sessions": usage.get(key, usage[""])["sessions"]},
    }


async def audit_page(db: aiosqlite.Connection, probe_id: str, page: int = 0,
                     page_size: int = 20) -> Dict[str, Any]:
    """A page of the probe's own audit entries, newest first. Calibrations and measurements of
    the sensor it was fitted to stay in the main audit trail. `page_size` -1 = everything."""
    probe = await get_probe(db, probe_id)
    where, params = "WHERE entity_type = 'probe' AND entity_id = ?", (probe["probe_id"],)
    total = (await (await db.execute(f"SELECT COUNT(*) FROM audit_logs {where}", params)).fetchone())[0]
    page = min(max(page, 0), max(total - 1, 0) // page_size) if page_size > 0 else 0
    cursor = await db.execute(
        "SELECT id, timestamp, action, performed_by_username, performed_by_name, old_value, new_value, "
        f"COALESCE(reason, error_message) AS reason, result FROM audit_logs {where} "
        "ORDER BY id DESC LIMIT ? OFFSET ?", (*params, page_size, max(page * page_size, 0)))
    return {"rows": [dict(row) for row in await cursor.fetchall()], "page": page,
            "page_size": page_size, "total": total}


# ---------------------------------------------------------------------------
# Changing
# ---------------------------------------------------------------------------
async def _event(db: aiosqlite.Connection, probe: Dict[str, Any], event: str, old_status: Optional[str],
                 new_status: Optional[str], reason: Optional[str], user: Dict[str, Any],
                 detail: Optional[str] = None) -> None:
    await db.execute(
        "INSERT INTO probe_events (probe_id, event, old_status, new_status, sensor_id, detail, reason, "
        "performed_by, performed_by_username, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (probe["probe_id"], event, old_status, new_status, probe.get("sensor_id"), detail, reason,
         user["id"], user.get("username"), local_now_str()))


async def _track_assignment(db: aiosqlite.Connection, before: Dict[str, Any], after: Dict[str, Any],
                            reason: Optional[str], user: Dict[str, Any]) -> None:
    """Keep the assignment history in step with where the probe is in service."""
    old, new = fitted_sensor(before), fitted_sensor(after)
    if old == new:
        return
    now = local_now_str()
    if old:
        await db.execute(
            "UPDATE probe_assignments SET unassigned_at = ?, unassigned_by_username = ?, end_reason = ? "
            "WHERE probe_id = ? AND unassigned_at IS NULL",
            (now, user.get("username"), reason, before["probe_id"]))
        await db.execute("UPDATE probe_usage_sessions SET ended_at = ? WHERE probe_id = ? AND ended_at IS NULL",
                         (now, before["probe_id"]))
    if new:
        await db.execute(
            "INSERT INTO probe_assignments (probe_id, sensor_id, assigned_at, assigned_by_username, reason) "
            "VALUES (?, ?, ?, ?, ?)", (after["probe_id"], new, now, user.get("username"), reason))


def clean_details(details: Mapping[str, Any]) -> Dict[str, Any]:
    """Validated master data, ready to store. Blank text and dates become None."""
    clean: Dict[str, Any] = {key: str(details.get(key) or "").strip() or None
                             for key in (*TEXT_FIELDS, *DATE_FIELDS)}
    for key in REQUIRED_FIELDS:
        if not clean[key]:
            raise ProbeError(f"{TEXT_FIELDS[key]} is required")
    clean["measurement_type"] = (clean["measurement_type"] or MEASUREMENT_PH).upper()
    if clean["measurement_type"] not in (MEASUREMENT_PH, MEASUREMENT_EC):
        raise ProbeError("Measurement type must be PH or EC")
    for key, label in DATE_FIELDS.items():
        if clean[key] and not lifecycle.parse_day(clean[key]):
            raise ProbeError(f"{label} must be a valid date (yyyy-MM-dd)")
    for key, (label, highest, unit) in NUMBER_FIELDS.items():
        clean[key] = int(details.get(key) or 0)
        if not 0 <= clean[key] <= highest:
            raise ProbeError(f"{label} must be between 0 and {highest} {unit}")
    return clean


async def _require_unique_serial(db: aiosqlite.Connection, serial_number: str, exclude: str = "") -> None:
    clash = await (await db.execute(
        "SELECT probe_id FROM probes WHERE serial_number = ? COLLATE NOCASE AND probe_id != ?",
        (serial_number, exclude))).fetchone()
    if clash:
        raise ProbeError(f"Serial number {serial_number} is already registered as probe {clash[0]}", 409)


async def _next_id(db: aiosqlite.Connection) -> str:
    rows = await (await db.execute("SELECT probe_id FROM probes")).fetchall()
    numbers = [int(match.group(1)) for row in rows if (match := GENERATED_ID.fullmatch(row[0]))]
    return f"PRB-{max(numbers, default=0) + 1:04d}"


async def register(db: aiosqlite.Connection, *, probe_id: Optional[str], sensor_id: Optional[str],
                   details: Mapping[str, Any], user: Dict[str, Any]) -> Dict[str, Any]:
    """Add a probe in status Registered. Without an ID it gets the next free `PRB-0001`."""
    clean = clean_details(details)
    clean["activation_date"] = None     # set when the probe is activated
    if sensor_id and clean["measurement_type"] != MEASUREMENT_PH:
        raise ProbeError("Only a pH probe can be fitted to a sensor", 409)
    if not db.in_transaction:
        await db.execute("BEGIN IMMEDIATE")     # two registrations never get the same ID
    probe_id = (probe_id or "").strip() or await _next_id(db)
    if not VALID_ID.fullmatch(probe_id):
        raise ProbeError("A probe ID may contain letters, numbers, dots, hyphens and underscores only")
    if await (await db.execute("SELECT 1 FROM probes WHERE probe_id = ? COLLATE NOCASE",
                               (probe_id,))).fetchone():
        raise ProbeError(f"Probe ID {probe_id} is already registered", 409)
    await _require_unique_serial(db, clean["serial_number"])
    now = local_now_str()
    row = {"probe_id": probe_id, "sensor_id": sensor_id, "status": REGISTERED, "registered_at": now,
           "registered_by": user["id"], "updated_at": now, **clean}
    await db.execute(f"INSERT INTO probes ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                     list(row.values()))
    probe = await get_probe(db, probe_id)
    await _event(db, probe, "REGISTERED", None, REGISTERED, None, user)
    return probe


async def update(db: aiosqlite.Connection, probe_id: str, details: Mapping[str, Any], reason: str,
                 user: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Tuple[Any, Any]]]:
    """Change master data. Returns the probe and `{field: (old, new)}` for what changed."""
    old = await get_probe(db, probe_id)
    if old["status"] == RETIRED:
        raise ProbeError("A retired probe cannot be edited", 409)
    clean = clean_details({**{key: old.get(key) for key in MASTER_FIELDS}, **details})
    if old["activation_date"] and not clean["activation_date"]:
        # Its operational life counts from this date.
        raise ProbeError("The activation date of an activated probe can be corrected, not cleared")
    await _require_unique_serial(db, clean["serial_number"], exclude=old["probe_id"])
    changes = {key: (old.get(key), clean[key]) for key in MASTER_FIELDS
               if (old.get(key) or None) != (clean[key] or None)}
    if not changes:
        raise ProbeError("Nothing was changed")
    if "measurement_type" in changes and old["sensor_id"]:
        raise ProbeError("Remove the probe from its sensor before changing what it measures", 409)
    await db.execute(
        f"UPDATE probes SET {', '.join(f'{key} = ?' for key in changes)}, updated_at = ? WHERE probe_id = ?",
        [*(new for _, new in changes.values()), local_now_str(), old["probe_id"]])
    await _event(db, old, "UPDATED", old["status"], old["status"], reason, user,
                 detail="; ".join(f"{key}: {before or '--'} -> {after or '--'}"
                                  for key, (before, after) in changes.items()))
    return await get_probe(db, old["probe_id"]), changes


async def change_status(db: aiosqlite.Connection, probe_id: str, new_status: str, reason: str,
                        user: Dict[str, Any]) -> Dict[str, Any]:
    """Move a probe to another lifecycle status. Returns the probe as it was. The first
    activation records today as its activation date, which starts its operational life."""
    probe = await get_probe(db, probe_id)
    old, probe_id = probe["status"], probe["probe_id"]
    if new_status not in STATUSES:
        raise ProbeError(f"Status must be one of: {', '.join(STATUSES)}")
    if new_status == old:
        raise ProbeError(f"The probe is already {old}", 409)
    if new_status not in TRANSITIONS[old]:
        allowed = ", ".join(TRANSITIONS[old]) or "nothing (it is final)"
        raise ProbeError(f"A {old} probe cannot become {new_status}. Allowed: {allowed}.", 409)
    now = local_now_str()
    values: Dict[str, Any] = {"status": new_status, "lifecycle_reason": reason, "updated_at": now}
    if new_status == ACTIVE:
        today = date.today()
        values.update(activated_at=now, activation_date=probe["activation_date"] or today.isoformat())
        ends = lifecycle.expiry({**probe, **values}, today)
        if ends.expired:
            raise ProbeError(f"The probe expired on {ends.effective} and cannot be activated", 409)
        other = await in_service_probe(db, probe["sensor_id"]) if probe["sensor_id"] else None
        if other and other["probe_id"] != probe_id:
            raise ProbeError(
                f"Sensor {probe['sensor_id']} already has probe {other['probe_id']} in service. "
                "Take that probe off first, or assign this one to no sensor.", 409)
    if new_status == RETIRED:
        values["retired_at"] = now
    await db.execute(f"UPDATE probes SET {', '.join(f'{key} = ?' for key in values)} WHERE probe_id = ?",
                     [*values.values(), probe_id])
    await _track_assignment(db, probe, {**probe, **values}, reason, user)
    await _event(db, probe, "STATUS_CHANGED", old, new_status, reason, user)
    return probe


async def assign(db: aiosqlite.Connection, probe_id: str, sensor_id: Optional[str], reason: str,
                 user: Dict[str, Any]) -> Dict[str, Any]:
    """Fit a probe to a sensor channel, or to none. Returns the probe as it was."""
    probe = await get_probe(db, probe_id)
    if probe["status"] == RETIRED:
        raise ProbeError("A retired probe cannot be assigned", 409)
    if (probe["sensor_id"] or None) == (sensor_id or None):
        raise ProbeError("The probe is already assigned there", 409)
    if sensor_id:
        if probe["measurement_type"] != MEASUREMENT_PH:
            raise ProbeError(f"Probe {probe['probe_id']} is not a pH probe", 409)
        other = await in_service_probe(db, sensor_id) if probe["status"] in IN_SERVICE else None
        if other:
            raise ProbeError(f"Sensor {sensor_id} already has probe {other['probe_id']} in service. "
                             "Take that probe off first.", 409)
    await db.execute("UPDATE probes SET sensor_id = ?, updated_at = ? WHERE probe_id = ?",
                     (sensor_id, local_now_str(), probe["probe_id"]))
    after = {**probe, "sensor_id": sensor_id}
    await _track_assignment(db, probe, after, reason, user)
    await _event(db, after, "ASSIGNED", probe["status"], probe["status"],
                 reason, user, detail=f"{probe['sensor_id'] or 'none'} -> {sensor_id or 'none'}")
    return probe


# ---------------------------------------------------------------------------
# Choosing the probe for a calibration
# ---------------------------------------------------------------------------
async def selectable(db: aiosqlite.Connection, sensor_id: str, user_id: int) -> List[Dict[str, Any]]:
    """The probes an operator may name for a calibration of the sensor: usable pH probes not
    in service on another sensor, plus the fitted one even when it is blocked. The fitted one
    counts as usable while the user's override of it lasts."""
    current = await in_service_probe(db, sensor_id)
    current_id = current["probe_id"] if current else None
    rows = await (await db.execute(_SELECT + " WHERE p.status != ? ORDER BY p.probe_id", (RETIRED,))).fetchall()
    overridden = await compliance.overridden_sensors(db, [sensor_id], user_id)
    choices = []
    for probe in map(_public, rows):
        is_current = probe["probe_id"] == current_id
        if is_current and (sensor_id, probe["probe_id"]) in overridden and probe["use"]["overridable"]:
            probe["use"] = {"allowed": True, "overridable": False, "message": ""}
        elsewhere = probe["fitted_sensor_id"] not in (None, sensor_id)
        if is_current or (probe["use"]["allowed"] and not elsewhere
                          and probe["measurement_type"] == MEASUREMENT_PH):
            choices.append({**probe, "is_current": is_current})
    return sorted(choices, key=lambda p: not p["is_current"])


async def select_for_sensor(db: aiosqlite.Connection, sensor_id: str, probe_id: str, reason: str,
                            user: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[str], bool]:
    """Fit the named probe to the sensor in place of the current one, which becomes a spare.
    Returns `(probe, previous probe ID, switched)`."""
    probe = await get_probe(db, probe_id)
    current = await in_service_probe(db, sensor_id)
    previous = current["probe_id"] if current else None
    if previous == probe["probe_id"]:
        return probe, previous, False
    if probe["measurement_type"] != MEASUREMENT_PH:
        raise ProbeError(f"Probe {probe['probe_id']} is not a pH probe", 409)
    if not probe["use"]["allowed"]:
        raise ProbeError(probe["use"]["message"], 409)
    if probe["fitted_sensor_id"]:
        raise ProbeError(f"Probe {probe['probe_id']} is in service on sensor {probe['fitted_sensor_id']}. "
                         "Remove it there first.", 409)
    if current:
        await assign(db, previous, None, reason, user)
    if probe["sensor_id"] != sensor_id:
        await assign(db, probe["probe_id"], sensor_id, reason, user)
    return await get_probe(db, probe["probe_id"]), previous, True


def describe(probe: Mapping[str, Any]) -> str:
    """One line identifying a probe on audit records."""
    make = " ".join(probe[key] for key in ("manufacturer", "model") if probe.get(key))
    return "; ".join(f"{key}={value}" for key, value in (
        ("probe_id", probe["probe_id"]), ("name", probe.get("name")), ("type", probe.get("probe_type")),
        ("serial_number", probe["serial_number"]), ("make_model", make)) if value)


# ---------------------------------------------------------------------------
# Usage sessions and overrides
# ---------------------------------------------------------------------------
async def start_usage(db: aiosqlite.Connection, sensor_id: str, user: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The user opened the sensor's page. Commits. None when no probe is in service there."""
    now = local_now_str()
    await db.execute("UPDATE probe_usage_sessions SET ended_at = last_seen_at "
                     "WHERE ended_at IS NULL AND last_seen_at < ?", (compliance.usage_session_cutoff(),))
    await db.execute("UPDATE probe_usage_sessions SET ended_at = ? "
                     "WHERE ended_at IS NULL AND user_id = ? AND sensor_id = ?", (now, user["id"], sensor_id))
    probe = await in_service_probe(db, sensor_id)
    session = None
    if probe:
        cursor = await db.execute(
            "INSERT INTO probe_usage_sessions (probe_id, sensor_id, user_id, username, started_at, last_seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (probe["probe_id"], sensor_id, user["id"], user.get("username"), now, now))
        session = {"session_id": cursor.lastrowid, "probe_id": probe["probe_id"]}
    await db.commit()
    return session


async def touch_usage(db: aiosqlite.Connection, session_id: int, user: Dict[str, Any], end: bool = False) -> bool:
    """Keep a session alive, or end it. Commits. False when it is already over."""
    now = local_now_str()
    cursor = await db.execute(
        f"UPDATE probe_usage_sessions SET last_seen_at = ?{', ended_at = ?' if end else ''} "
        "WHERE id = ? AND user_id = ? AND ended_at IS NULL AND last_seen_at >= ?",
        (*([now, now] if end else [now]), session_id, user["id"], compliance.usage_session_cutoff()))
    await db.commit()
    return cursor.rowcount == 1


async def override_use(db: aiosqlite.Connection, sensor_id: str, reason: str,
                       user: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    """Let the user go on with the sensor's expired probe while its page stays open.
    Returns the probe and why it was blocked."""
    probe = await in_service_probe(db, sensor_id)
    if probe is None:
        raise ProbeError(f"No probe is in service on {sensor_id}", 409)
    decision = lifecycle.use_decision(probe, date.today())
    if decision.allowed:
        raise ProbeError("The probe is not blocked", 409)
    if not decision.overridable:
        raise ProbeError(decision.message, 409)
    session = await (await db.execute(
        "SELECT id FROM probe_usage_sessions WHERE sensor_id = ? AND probe_id = ? AND user_id = ? "
        "AND ended_at IS NULL AND last_seen_at >= ? ORDER BY id DESC LIMIT 1",
        (sensor_id, probe["probe_id"], user["id"], compliance.usage_session_cutoff()))).fetchone()
    if session is None:
        raise ProbeError("Open the sensor's page before overriding its probe", 409)
    await db.execute(
        "INSERT INTO probe_use_overrides (probe_id, sensor_id, usage_session_id, user_id, blocked_because, "
        "reason, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (probe["probe_id"], sensor_id, session[0], user["id"], decision.message, reason, local_now_str()))
    await _event(db, probe, "USE_OVERRIDDEN", probe["status"], probe["status"], reason, user,
                 detail=decision.message)
    return probe, decision.message


# ---------------------------------------------------------------------------
# Photo
# ---------------------------------------------------------------------------
MAX_PHOTO_BYTES = 15 * 1024 * 1024
MAX_PHOTO_PIXELS = 60_000_000
PHOTO_EDGE_PX = 1024


def _normalise_photo(content: bytes) -> bytes:
    """The picture upright, at most 1024 px across, as a JPEG without its metadata."""
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(content), formats=("JPEG", "PNG", "WEBP", "BMP")) as image:
            if image.width * image.height > MAX_PHOTO_PIXELS:
                raise ProbeError("The picture has too many pixels")
            image.draft("RGB", (PHOTO_EDGE_PX * 2, PHOTO_EDGE_PX * 2))
            upright = ImageOps.exif_transpose(image).convert("RGB")
            upright.thumbnail((PHOTO_EDGE_PX, PHOTO_EDGE_PX))
            output = io.BytesIO()
            upright.save(output, "JPEG", quality=85)
            return output.getvalue()
    except ProbeError:
        raise
    except Exception:
        raise ProbeError("That picture could not be read. Use a JPEG or PNG file.")


async def save_photo(db: aiosqlite.Connection, probe_id: str, content: bytes,
                     user: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    """Store the probe's photo. Returns the probe and whether one was replaced."""
    before = await get_probe(db, probe_id)
    if before["status"] == RETIRED:
        raise ProbeError("A retired probe cannot be edited", 409)
    if not 0 < len(content) <= MAX_PHOTO_BYTES:
        raise ProbeError("The picture must be smaller than 15 MB")
    image = await asyncio.to_thread(_normalise_photo, content)
    await db.execute(
        "INSERT INTO probe_photos (probe_id, image, sha256, updated_at, updated_by) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(probe_id) DO UPDATE SET image = excluded.image, sha256 = excluded.sha256, "
        "updated_at = excluded.updated_at, updated_by = excluded.updated_by",
        (before["probe_id"], image, hashlib.sha256(image).hexdigest(), local_now_str(), user["id"]))
    await _event(db, before, "PHOTO_SAVED", before["status"], before["status"], None, user,
                 detail="Photo replaced" if before["has_photo"] else "Photo added")
    return await get_probe(db, before["probe_id"]), before["has_photo"]


async def photo(db: aiosqlite.Connection, probe_id: str) -> Optional[bytes]:
    row = await (await db.execute("SELECT image FROM probe_photos WHERE probe_id = ? COLLATE NOCASE",
                                  (probe_id,))).fetchone()
    return bytes(row[0]) if row else None

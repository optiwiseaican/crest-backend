"""Calibration acceptance, due dates and the "may this sensor be used" decision.

* Acceptance profile: slope window, offset limit, largest allowed buffer deviation and
  how often a sensor must be recalibrated. Stored in `system_settings`; every
  calibration keeps a copy of the profile it was judged against.
* A calibration that fails acceptance is stored (status 'failed') but never used to
  convert pH.
* Calibration records are permanent. A wrong one is invalidated (with a reason), not
  deleted; the sensor then falls back to its previous accepted calibration.
"""
import json
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

import aiosqlite

from .auth_service import local_now_str
from .probe_lifecycle import use_decision

RESULT_PASS = "PASS"
RESULT_FAIL = "FAIL"

NOT_CALIBRATED = "NOT_CALIBRATED"
VALID = "VALID"
DUE_SOON = "DUE_SOON"
OVERDUE = "OVERDUE"
FAILED = "FAILED"

STATUS_LABELS = {
    NOT_CALIBRATED: "Not calibrated",
    VALID: "Calibrated",
    DUE_SOON: "Calibration due soon",
    OVERDUE: "Calibration overdue",
    FAILED: "Calibration failed",
}

_PREFIX = "calibration_"
# key -> (default, minimum, maximum); booleans have no range.
ACCEPTANCE_LIMITS: Dict[str, Tuple[Any, Any, Any]] = {
    "slope_min_pct": (90.0, 50.0, 100.0),
    "slope_max_pct": (105.0, 100.0, 150.0),
    "offset_limit_mv": (30.0, 0.0, 200.0),
    "max_deviation_ph": (0.05, 0.01, 1.0),
    "frequency_days": (30, 1, 3650),
    "due_warning_days": (7, 0, 90),
    "block_measurement_when_invalid": (True, None, None),
    "require_active_probe": (True, None, None),
}


class AcceptanceError(ValueError):
    """A profile value that cannot be accepted. The message is safe to show."""


@dataclass(frozen=True)
class AcceptanceProfile:
    slope_min_pct: float = 90.0
    slope_max_pct: float = 105.0
    offset_limit_mv: float = 30.0
    max_deviation_ph: float = 0.05
    frequency_days: int = 30
    due_warning_days: int = 7
    block_measurement_when_invalid: bool = True
    # Measuring and calibrating need a registered probe in service on the sensor.
    require_active_probe: bool = True

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _coerce(key: str, raw: Any) -> Any:
    default, low, high = ACCEPTANCE_LIMITS[key]
    if isinstance(default, bool):
        if isinstance(raw, bool):
            return raw
        text = str(raw).strip().lower()
        if text in ("true", "1"):
            return True
        if text in ("false", "0"):
            return False
        raise AcceptanceError(f"{key} must be true or false")
    try:
        if isinstance(raw, bool):
            raise ValueError
        value = int(str(raw).strip()) if isinstance(default, int) else float(raw)
    except (TypeError, ValueError):
        raise AcceptanceError(f"{key} must be a number")
    if value != value or not low <= value <= high:      # NaN or out of range
        raise AcceptanceError(f"{key} must be between {low} and {high}")
    return value


async def load_profile(db: aiosqlite.Connection) -> AcceptanceProfile:
    keys = [_PREFIX + key for key in ACCEPTANCE_LIMITS]
    cursor = await db.execute(
        f"SELECT key, value FROM system_settings WHERE key IN ({', '.join('?' for _ in keys)})", keys)
    values = {}
    for row in await cursor.fetchall():
        key = row[0][len(_PREFIX):]
        try:
            values[key] = _coerce(key, row[1])
        except AcceptanceError:
            continue        # a bad stored value falls back to the default
    return AcceptanceProfile(**values)


async def update_profile(db: aiosqlite.Connection, changes: Dict[str, Any],
                         updated_by: Optional[int]) -> Dict[str, Tuple[Any, Any]]:
    """Store new profile values (no commit). Returns `{key: (old, new)}` for real changes."""
    current = (await load_profile(db)).as_dict()
    proposed = dict(current)
    for key, raw in changes.items():
        if key not in ACCEPTANCE_LIMITS:
            raise AcceptanceError(f"Unknown calibration setting: {key}")
        proposed[key] = _coerce(key, raw)
    if proposed["due_warning_days"] >= proposed["frequency_days"]:
        raise AcceptanceError("The due warning must be shorter than the calibration frequency")
    changed = {k: (current[k], v) for k, v in proposed.items() if v != current[k]}
    for key, (_, new) in changed.items():
        stored = ("true" if new else "false") if isinstance(new, bool) else str(new)
        await db.execute(
            "INSERT INTO system_settings (key, value, updated_at, updated_by) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at, updated_by = excluded.updated_by",
            (_PREFIX + key, stored, local_now_str(), updated_by))
    return changed


# ---------------------------------------------------------------------------
# Acceptance
# ---------------------------------------------------------------------------
@dataclass
class Evaluation:
    result: str                         # PASS / FAIL
    failure_reasons: List[str]
    max_deviation_ph: float
    point_deviations: List[Dict[str, float]]    # per point: back_calculated_ph, deviation_ph
    offset_evaluated: bool
    profile: AcceptanceProfile

    @property
    def passed(self) -> bool:
        return self.result == RESULT_PASS

    def profile_json(self) -> str:
        return json.dumps(self.profile.as_dict(), sort_keys=True)


def evaluate(profile: AcceptanceProfile, *, slope_pct: float, slope_mv_per_ph: float,
             ph7_voltage_mv: float, offset_mv: Optional[float],
             points: Sequence[Dict[str, Any]]) -> Evaluation:
    """Judge a computed calibration against the profile.

    Deviation is how far each buffer sits from the straight line fitted through all of
    them, expressed in pH: a bad buffer or a non-linear electrode shows up here even
    when the overall slope looks fine.
    """
    reasons: List[str] = []
    if not profile.slope_min_pct <= slope_pct <= profile.slope_max_pct:
        reasons.append(f"Slope {slope_pct:.1f} % is outside {profile.slope_min_pct:g}"
                       f"-{profile.slope_max_pct:g} %.")
    if offset_mv is not None and abs(offset_mv) > profile.offset_limit_mv:
        reasons.append(f"Offset {offset_mv:+.1f} mV is beyond ±{profile.offset_limit_mv:g} mV.")

    deviations: List[Dict[str, float]] = []
    worst = 0.0
    for point in points:
        back = 7.0 + (float(point["captured_voltage"]) - ph7_voltage_mv) / slope_mv_per_ph
        deviation = abs(back - float(point["buffer_ph"]))
        worst = max(worst, deviation)
        deviations.append({"back_calculated_ph": round(back, 3), "deviation_ph": round(deviation, 3)})
        # Compare what is stored, so a record never contradicts its own verdict.
        if round(deviation, 3) > profile.max_deviation_ph:
            reasons.append(f"Buffer pH {float(point['buffer_ph']):.2f} reads {back:.2f} "
                           f"(deviation {deviation:.3f} pH, limit {profile.max_deviation_ph:g}).")
    return Evaluation(
        result=RESULT_FAIL if reasons else RESULT_PASS, failure_reasons=reasons,
        max_deviation_ph=round(worst, 3), point_deviations=deviations,
        offset_evaluated=offset_mv is not None, profile=profile)


def next_due(performed_at: datetime, profile: AcceptanceProfile, probe_interval_days: int = 0) -> str:
    """`probe_interval_days` is the probe's own calibration interval; 0 = the profile's."""
    due = performed_at + timedelta(days=probe_interval_days or profile.frequency_days)
    return due.isoformat(sep=" ", timespec="milliseconds")


# ---------------------------------------------------------------------------
# Is the sensor fit for use?
# ---------------------------------------------------------------------------
def _parse(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def sensor_status(latest_attempt: Optional[Dict[str, Any]], in_use: Optional[Dict[str, Any]],
                  profile: AcceptanceProfile, now: Optional[datetime] = None,
                  probe_interval_days: int = 0) -> Dict[str, Any]:
    """Status of one sensor. A probe's own calibration interval applies as soon as it is set.

    `latest_attempt` is its newest calibration made on this instrument (passed or failed,
    not invalidated); `in_use` is the newest accepted one, the one pH is converted with.
    """
    now = now or datetime.now()
    status, due_at, days_left = NOT_CALIBRATED, None, None
    message = "This sensor has not been calibrated."
    if latest_attempt is not None and latest_attempt.get("status") == "failed":
        status = FAILED
        message = "The last calibration failed acceptance. Recalibrate before measuring."
    elif in_use is not None:
        performed = _parse(in_use.get("timestamp"))
        if probe_interval_days and performed:
            due = performed + timedelta(days=probe_interval_days)
        else:
            due = _parse(in_use.get("next_due_at")) or (
                performed + timedelta(days=profile.frequency_days) if performed else None)
        if due is None:
            status, message = VALID, "Calibrated."
        else:
            due_at = due.isoformat(sep=" ", timespec="milliseconds")
            seconds = (due - now).total_seconds()
            days_left = int(seconds // 86400)
            if seconds <= 0:
                status = OVERDUE
                message = f"Calibration was due on {due:%Y-%m-%d %H:%M}. Recalibrate before measuring."
            elif seconds <= profile.due_warning_days * 86400:
                status = DUE_SOON
                message = f"Calibration is due on {due:%Y-%m-%d %H:%M}."
            else:
                status, message = VALID, f"Calibrated. Next calibration due {due:%Y-%m-%d}."
    usable = status in (VALID, DUE_SOON)
    return {
        "status": status,
        "label": STATUS_LABELS[status],
        "message": message,
        "due_at": due_at,
        "days_until_due": days_left,
        "usable": usable,
        # Why a measurement may not be recorded, or None when it may.
        "block_reason": None if usable or not profile.block_measurement_when_invalid else message,
        "calibration_id": in_use.get("calibration_id") if in_use else None,
        "calibrated_at": in_use.get("timestamp") if in_use else None,
    }


# A calibration counts for a sensor while it is not invalidated and was made with the
# probe that is in service on that sensor now (or with none, when none is in service).
IN_USE_FILTER = """c.id NOT IN (SELECT calibration_row_id FROM calibration_invalidations)
    AND COALESCE(c.probe_id, '') = COALESCE(
        (SELECT p.probe_id FROM probes p
         WHERE p.sensor_id = c.sensor_id AND p.status IN ('Active', 'Restricted') LIMIT 1), '')"""
_NOT_INVALIDATED = IN_USE_FILTER


# A usage session that has not been heard from for this long is over (the page or the
# application was closed without saying so), and so is any override made in it.
USAGE_SESSION_STALE_SEC = 150


def usage_session_cutoff(now: Optional[datetime] = None) -> str:
    moment = (now or datetime.now()) - timedelta(seconds=USAGE_SESSION_STALE_SEC)
    return moment.isoformat(sep=" ", timespec="milliseconds")


def apply_probe_gate(status: Dict[str, Any], sensor_id: str, probe: Optional[Dict[str, Any]],
                     profile: AcceptanceProfile, today: Optional[date] = None,
                     overridden: bool = False) -> Dict[str, Any]:
    """Add the sensor's probe to its status and block use when the probe rules say so."""
    status["probe_id"] = probe["probe_id"] if probe else None
    status["probe_status"] = probe["status"] if probe else None
    status["calibration_allowed"] = True
    status["probe_block_reason"] = None
    status["probe_overridable"] = False
    status["probe_overridden"] = False
    if not profile.require_active_probe:
        return status
    if probe is None:
        reason = (f"No probe is in service on {sensor_id}. Register and activate a probe "
                  "before calibrating or measuring.")
    else:
        decision = use_decision(probe, today or date.today())
        if decision.allowed:
            return status
        if decision.overridable and overridden:
            status["probe_overridden"] = True
            return status
        reason = decision.message
        status["probe_overridable"] = decision.overridable
    status["calibration_allowed"] = False
    status["probe_block_reason"] = reason
    status["usable"] = False
    status["block_reason"] = reason
    return status


async def overridden_sensors(db: aiosqlite.Connection, sensor_ids: Sequence[str],
                             user_id: Optional[int] = None) -> set:
    """`(sensor_id, probe_id)` pairs with an override in a session that is still open."""
    query = (f"SELECT o.sensor_id, o.probe_id FROM probe_use_overrides o "
             f"JOIN probe_usage_sessions s ON s.id = o.usage_session_id "
             f"WHERE s.ended_at IS NULL AND s.last_seen_at >= ? "
             f"AND o.sensor_id IN ({','.join('?' * len(sensor_ids))})")
    params: List[Any] = [usage_session_cutoff(), *sensor_ids]
    if user_id is not None:
        query += " AND o.user_id = ?"
        params.append(user_id)
    return {(row[0], row[1]) for row in await (await db.execute(query, params)).fetchall()}


async def sensor_statuses(db: aiosqlite.Connection, sensor_ids: Sequence[str],
                          profile: Optional[AcceptanceProfile] = None,
                          user_id: Optional[int] = None) -> Dict[str, Dict[str, Any]]:
    """Status of each sensor, keyed by sensor id. With `user_id`, only that person's probe
    overrides count: pass it wherever something is about to be recorded."""
    if not sensor_ids:
        return {}
    profile = profile or await load_profile(db)
    marks = ",".join("?" * len(sensor_ids))
    columns = "c.id, c.calibration_id, c.sensor_id, c.status, c.timestamp, c.next_due_at"

    async def newest(statuses: Tuple[str, ...]) -> Dict[str, Dict[str, Any]]:
        cursor = await db.execute(f"""
            SELECT {columns} FROM calibrations c
            JOIN (SELECT c.sensor_id AS sid, MAX(c.id) AS id FROM calibrations c
                  WHERE c.status IN ({",".join("?" * len(statuses))}) AND c.sensor_id IN ({marks})
                    AND {_NOT_INVALIDATED}
                  GROUP BY c.sensor_id) latest ON latest.id = c.id
        """, (*statuses, *sensor_ids))
        return {row["sensor_id"]: dict(row) for row in await cursor.fetchall()}

    attempts = await newest(("completed", "failed"))
    accepted = await newest(("completed",))
    cursor = await db.execute(
        f"SELECT * FROM probes WHERE status IN ('Active', 'Restricted') AND sensor_id IN ({marks})",
        list(sensor_ids))
    fitted = {row["sensor_id"]: dict(row) for row in await cursor.fetchall()}
    overrides = await overridden_sensors(db, sensor_ids, user_id)
    result = {}
    for sid in sensor_ids:
        probe = fitted.get(sid)
        interval = int(probe.get("calibration_interval_days") or 0) if probe else 0
        result[sid] = apply_probe_gate(
            sensor_status(attempts.get(sid), accepted.get(sid), profile, probe_interval_days=interval),
            sid, probe, profile, overridden=bool(probe) and (sid, probe["probe_id"]) in overrides)
    return result


async def measurement_block_reason(db: aiosqlite.Connection, sensor_id: str) -> Optional[str]:
    """Why this sensor may not record a measurement right now, or None."""
    return (await sensor_statuses(db, [sensor_id]))[sensor_id]["block_reason"]


async def invalidate(db: aiosqlite.Connection, row_id: int, reason: str, user: Dict[str, Any]) -> None:
    """Mark a calibration as not to be used (no commit). The record itself is untouched."""
    await db.execute(
        "INSERT INTO calibration_invalidations (calibration_row_id, reason, invalidated_by, "
        "invalidated_by_username, invalidated_at) VALUES (?, ?, ?, ?, ?)",
        (row_id, reason, user["id"], user.get("username"), local_now_str()))

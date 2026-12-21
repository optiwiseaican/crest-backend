"""Pure rules for the audit trail: no database, no I/O, so each can be tested on its own.

- reason for change      (`validate_reason`, `ReasonError`)
- secret redaction       (`redact`)
- module / result names  (`module_for`, `category_for`, `normalize_result`)
- field-level change set (`build_change_set`)
- hash chain             (`record_hash`, `verify_chain`, `HASHED_FIELDS`)
- clock integrity        (`TrustedClock`)
- sequence label         (`sequence_label`)
"""
import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

# ---------------------------------------------------------------------------
# Reason for change
# ---------------------------------------------------------------------------
REASON_MIN_LENGTH = 10
REASON_MAX_LENGTH = 500


class ReasonError(ValueError):
    """The reason for change is missing or outside the allowed length."""


def validate_reason(reason: Optional[str]) -> str:
    """The trimmed reason, or `ReasonError` if it is not 10-500 characters long."""
    text = (reason or "").strip()
    if not text:
        raise ReasonError("Reason is required")
    if len(text) < REASON_MIN_LENGTH:
        raise ReasonError(f"Reason must contain at least {REASON_MIN_LENGTH} characters")
    if len(text) > REASON_MAX_LENGTH:
        raise ReasonError(f"Reason cannot exceed {REASON_MAX_LENGTH} characters")
    return text


# ---------------------------------------------------------------------------
# Secret redaction
# ---------------------------------------------------------------------------
REDACTED = "[REDACTED]"
_SECRET_KEYS = (
    "password", "passcode", "pin", "token", "temporary_password", "temporarypassword",
    "temporary_credential", "temporarycredential", "credential", "security_answer",
    "securityanswer", "secret", "api_key", "apikey", "reset_link", "resetlink",
    "password_hash", "access_token", "refresh_token", "reset_token", "resettoken",
)
_KEY_PATTERN = "|".join(sorted((re.escape(k) for k in _SECRET_KEYS), key=len, reverse=True))
# JSON:  "password": "value"
_JSON_SECRET = re.compile(rf'("(?:{_KEY_PATTERN})"\s*:\s*)"(?:[^"\\]|\\.)*"', re.IGNORECASE)
# key=value / key: value, up to the next separator
_PAIR_SECRET = re.compile(rf"\b((?:{_KEY_PATTERN})\s*[=:]\s*)([^\s;,&|\"']+)", re.IGNORECASE)
_BEARER = re.compile(r"\b(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE)


def redact(text: Optional[str]) -> Optional[str]:
    """`text` with passwords, tokens and similar secrets replaced by [REDACTED]."""
    if not text:
        return text
    text = _JSON_SECRET.sub(rf'\1"{REDACTED}"', text)
    text = _PAIR_SECRET.sub(rf"\1{REDACTED}", text)
    return _BEARER.sub(rf"\1{REDACTED}", text)


# ---------------------------------------------------------------------------
# Module, category and result
# ---------------------------------------------------------------------------
_MODULE_BY_ENTITY = {
    "user": "USER_MANAGEMENT",
    "role": "USER_MANAGEMENT",
    "session": "AUTHENTICATION",
    "auth": "AUTHENTICATION",
    "calibration": "CALIBRATION",
    "log": "MEASUREMENT",
    "measurement": "MEASUREMENT",
    "alert": "ALARM",
    "alarm": "ALARM",
    "sensor": "DEVICE_MANAGEMENT",
    "device": "DEVICE_MANAGEMENT",
    "probe": "PROBE_MANAGEMENT",
    "audit": "AUDIT_TRAIL",
    "signature": "ELECTRONIC_SIGNATURE",
    "report": "REPORTS",
    "file": "FILE_MANAGER",
    "backup": "BACKUP_RESTORE",
    "restore": "BACKUP_RESTORE",
    "settings": "SYSTEM_SETTINGS",
    "system": "SYSTEM",
    "security": "SECURITY",
}
_AUTH_ACTION_PREFIXES = ("login", "logout", "session_", "password_", "reauthentication", "account_")

_CATEGORY_BY_MODULE = {
    "AUTHENTICATION": "USER",
    "USER_MANAGEMENT": "USER",
    "SECURITY": "USER",
    "CALIBRATION": "CALIBRATION",
    "MEASUREMENT": "MEASUREMENT",
    "ALARM": "ALARM",
    "DEVICE_MANAGEMENT": "DEVICE",
    "DEVICE_CONNECTION": "DEVICE",
    "PROBE_MANAGEMENT": "PROBE",
    "AUDIT_TRAIL": "ADMIN_SUPPORT",
    "ELECTRONIC_SIGNATURE": "E_SIGNATURE",
    "REPORTS": "REPORT_PRINT_EXPORT",
    "FILE_MANAGER": "REPORT_PRINT_EXPORT",
    "BACKUP_RESTORE": "BACKUP_RESTORE",
    "SYSTEM_SETTINGS": "SYSTEM",
    "SYSTEM_HEALTH": "SYSTEM",
    "SYSTEM": "SYSTEM",
}

CATEGORIES = (
    "USER", "DEVICE", "PROBE", "CALIBRATION", "MEASUREMENT", "SYSTEM", "REPORT_PRINT_EXPORT",
    "BACKUP_RESTORE", "E_SIGNATURE", "ADMIN_SUPPORT", "ALARM", "GENERAL",
)
RESULTS = ("SUCCESS", "FAILED", "DENIED", "REJECTED", "CANCELLED", "WARNING", "BLOCKED", "SKIPPED")


def module_for(action: Optional[str], entity_type: Optional[str], module: Optional[str] = None) -> str:
    """The module an event belongs to. An explicit `module` always wins."""
    if module and module.strip():
        return module.strip().upper()
    act = (action or "").lower()
    if act.startswith(_AUTH_ACTION_PREFIXES):
        return "AUTHENTICATION"
    return _MODULE_BY_ENTITY.get((entity_type or "").strip().lower(), "GENERAL")


def category_for(module: str, action: Optional[str] = None) -> str:
    act = (action or "").lower()
    if any(word in act for word in ("export", "print", "report")):
        return "REPORT_PRINT_EXPORT"
    return _CATEGORY_BY_MODULE.get(module, "GENERAL")


def normalize_result(status: Optional[str], action: Optional[str] = None,
                     result: Optional[str] = None) -> str:
    """One of `RESULTS`. The action name wins, so a denial can never be stored as a success."""
    act = (action or "").lower()
    if "cancel" in act:
        return "CANCELLED"
    if "rejected" in act:
        return "REJECTED"
    if "denied" in act or "unauthorized" in act or "unauthorised" in act:
        return "DENIED"
    if "blocked" in act:
        return "BLOCKED"
    value = (result or status or "").strip().upper()
    if value in ("", "OK", "PASSED"):
        return "SUCCESS"
    if value in ("FAILURE", "ERROR", "FAIL"):
        return "FAILED"
    return value


# ---------------------------------------------------------------------------
# Field-level change set
# ---------------------------------------------------------------------------
def _pairs(text: Optional[str]) -> Optional[Dict[str, str]]:
    """`a=1; b=2` as a dict, or None when the text is not in that form."""
    if not text or "=" not in text:
        return None
    pairs: Dict[str, str] = {}
    for part in text.split(";"):
        part = part.strip()
        if not part:
            continue
        key, sep, value = part.partition("=")
        key = key.strip()
        if not sep or not key or " " in key:
            return None
        pairs[key] = value.strip()
    return pairs or None


def build_change_set(old_value: Optional[str], new_value: Optional[str],
                     changes: Optional[Mapping[str, Tuple[Any, Any]]] = None,
                     unit: Optional[str] = None) -> List[Dict[str, str]]:
    """One entry per field whose value changed: `{field, old, new[, unit]}`.

    `changes` is `{field: (old, new)}`. Without it the old/new strings are read as
    `field=value; field=value`; anything else becomes a single field named `value`.
    """
    if changes is not None:
        fields = {str(k): ("" if o is None else str(o), "" if n is None else str(n))
                  for k, (o, n) in changes.items()}
    else:
        old_pairs, new_pairs = _pairs(old_value), _pairs(new_value)
        if old_pairs is not None or new_pairs is not None:
            old_pairs, new_pairs = old_pairs or {}, new_pairs or {}
            if (old_value and not old_pairs) or (new_value and not new_pairs):
                fields = {"value": (old_value or "", new_value or "")}
            else:
                fields = {k: (old_pairs.get(k, ""), new_pairs.get(k, ""))
                          for k in sorted(set(old_pairs) | set(new_pairs))}
        elif old_value or new_value:
            fields = {"value": (old_value or "", new_value or "")}
        else:
            fields = {}

    result = []
    for field in sorted(fields):
        old, new = fields[field]
        if old == new:
            continue
        entry = {"field": field, "old": redact(old) or "", "new": redact(new) or ""}
        if unit:
            entry["unit"] = unit
        result.append(entry)
    return result


def encode_change_set(change_set: List[Dict[str, str]]) -> str:
    return json.dumps(change_set, ensure_ascii=False, separators=(",", ":"), sort_keys=True) \
        if change_set else ""


# ---------------------------------------------------------------------------
# Hash chain
# ---------------------------------------------------------------------------
GENESIS = "GENESIS"

# Order matters and must never change: it defines the hash of every stored row.
HASHED_FIELDS = (
    "previous_hash", "timestamp_utc", "timestamp", "user_id", "performed_by_username",
    "performed_by_name", "performed_by_role", "module", "category", "action", "entity_type",
    "entity_id", "old_value", "new_value", "reason", "result", "status", "error_message",
    "ip_address", "user_agent", "session_id", "sensor_id", "event_id", "change_set",
    "time_source", "clock_integrity",
)


def record_hash(row: Mapping[str, Any]) -> str:
    """SHA-256 of the row's hashed fields, each written as `<length>:<value>`.

    The length prefix means no two different rows can produce the same input text.
    The row id is not hashed (it is assigned by the database on insert).
    """
    parts = []
    for field in HASHED_FIELDS:
        value = row.get(field) if hasattr(row, "get") else row[field]
        text = "" if value is None else str(value)
        parts.append(f"{len(text)}:{text}")
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


@dataclass
class ChainVerification:
    valid: bool
    verified_records: int
    first_id: Optional[int] = None
    last_id: Optional[int] = None
    failed_record_id: Optional[int] = None
    reason: Optional[str] = None

    def as_dict(self) -> dict:
        return {
            "valid": self.valid,
            "verified_records": self.verified_records,
            "first_id": self.first_id,
            "last_id": self.last_id,
            "failed_record_id": self.failed_record_id,
            "reason": self.reason,
        }


def verify_chain(rows: Iterable[Mapping[str, Any]], expected_previous: str = GENESIS) -> ChainVerification:
    """Check rows (in id order) link to each other and still match their stored hash."""
    previous = expected_previous
    verified = 0
    first_id = last_id = None
    for row in rows:
        row_id = row["id"]
        if first_id is None:
            first_id = row_id
        if last_id is not None and row_id <= last_id:
            return ChainVerification(False, verified, first_id, last_id, row_id, "Records are out of sequence")
        if not row["record_hash"]:
            return ChainVerification(False, verified, first_id, last_id, row_id, "Record hash is missing")
        if (row["previous_hash"] or "") != previous:
            return ChainVerification(False, verified, first_id, last_id, row_id,
                                     "Previous hash mismatch (a record was removed, inserted or reordered)")
        if record_hash(row) != row["record_hash"]:
            return ChainVerification(False, verified, first_id, last_id, row_id,
                                     "Record hash mismatch (the record was modified)")
        previous = row["record_hash"]
        last_id = row_id
        verified += 1
    return ChainVerification(True, verified, first_id, last_id)


# ---------------------------------------------------------------------------
# Clock integrity
# ---------------------------------------------------------------------------
UTC_FORMAT = "%Y-%m-%d %H:%M:%S.%f"
DRIFT_WARNING_SEC = 5 * 60
DRIFT_CRITICAL_SEC = 15 * 60


@dataclass
class ClockReading:
    utc: datetime            # the time to record
    time_source: str         # SYSTEM_UTC | MONOTONIC_UTC | SYSTEM_UTC_REANCHORED
    integrity: str           # OK | WARNING | CRITICAL
    drift_seconds: float


class TrustedClock:
    """Detects the system clock being moved while the server is running.

    The first reading anchors the wall clock to the monotonic clock, which cannot be
    set. Later readings compare the wall clock with `anchor + elapsed`:
    - drift below 5 minutes: OK
    - 5 to 15 minutes: WARNING (the monotonic time is recorded)
    - 15 minutes or more: CRITICAL, and the anchor moves to the new wall clock
      (a deliberate clock change or a large NTP correction).
    """

    def __init__(self, wall=None, monotonic=None):
        self._wall = wall or (lambda: datetime.now(timezone.utc))
        self._monotonic = monotonic or time.monotonic
        self._lock = threading.Lock()
        self._anchor_wall: Optional[datetime] = None
        self._anchor_mono: float = 0.0

    def now(self) -> ClockReading:
        with self._lock:
            wall, mono = self._wall(), self._monotonic()
            if self._anchor_wall is None:
                self._anchor_wall, self._anchor_mono = wall, mono
                return ClockReading(wall, "SYSTEM_UTC", "OK", 0.0)
            trusted = self._anchor_wall + timedelta(seconds=mono - self._anchor_mono)
            drift = abs((wall - trusted).total_seconds())
            if drift >= DRIFT_CRITICAL_SEC:
                self._anchor_wall, self._anchor_mono = wall, mono
                return ClockReading(wall, "SYSTEM_UTC_REANCHORED", "CRITICAL", drift)
            integrity = "WARNING" if drift >= DRIFT_WARNING_SEC else "OK"
            return ClockReading(trusted, "MONOTONIC_UTC", integrity, drift)


def format_utc(moment: datetime) -> str:
    """`2026-01-31 09:15:02.123` in UTC."""
    return moment.astimezone(timezone.utc).strftime(UTC_FORMAT)[:-3]


def format_local(moment: datetime) -> str:
    """The same instant in the instrument's local time, as the rest of the database stores it."""
    return moment.astimezone().strftime(UTC_FORMAT)[:-3]


def sequence_label(row_id: Optional[int]) -> str:
    """`AUID-07`: the audit sequence number as shown to users. Values are never reused."""
    return f"AUID-{int(row_id):02d}" if row_id and int(row_id) > 0 else "AUID-??"

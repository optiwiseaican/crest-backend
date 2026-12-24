"""Electronic signatures and the Prepare -> Review -> Approve workflow.

A signature is the signer typing their own user name and password again, bound to one
record and one meaning. Every attempt, successful or not, is stored (the table refuses
UPDATE and DELETE) and written to the audit trail in the same transaction.

Workflow of a record (per version):

    PENDING -> PREPARED -> REVIEWED -> APPROVED          (APPROVED is final)
                  \\           \\
                   +-----------+--> REJECTED -> back to the stage it was rejected from

Other modules register what they sign with `register_record_type`.
"""
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

import aiosqlite

from . import account_security as security
from .audit_policies import format_local, format_utc
from .audit_service import AuditService, request_context
from .auth_service import AuthService

logger = logging.getLogger(__name__)

PREPARED_BY = "PREPARED_BY"
REVIEWED_BY = "REVIEWED_BY"
APPROVED_BY = "APPROVED_BY"
REJECTED_BY = "REJECTED_BY"

MEANING_LABELS = {
    PREPARED_BY: "Prepared By",
    REVIEWED_BY: "Checked/Reviewed By",
    APPROVED_BY: "Approved By",
    REJECTED_BY: "Rejected By",
}
# What a successful signature turns the record into.
STAGE_AFTER = {PREPARED_BY: "PREPARED", REVIEWED_BY: "REVIEWED", APPROVED_BY: "APPROVED",
               REJECTED_BY: "REJECTED"}
# The stage a record must be in for each meaning.
REQUIRED_STAGE = {PREPARED_BY: ("PENDING",), REVIEWED_BY: ("PREPARED",),
                  APPROVED_BY: ("REVIEWED",), REJECTED_BY: ("PREPARED", "REVIEWED")}
PERMISSION_FOR = {PREPARED_BY: "esign_prepare", REVIEWED_BY: "esign_review",
                  APPROVED_BY: "esign_approve", REJECTED_BY: "esign_reject"}
STAGE_LABELS = {"PENDING": "Pending", "PREPARED": "Prepared", "REVIEWED": "Reviewed",
                "APPROVED": "Approved", "REJECTED": "Rejected"}

ALLOW_SAME_USER_SETTING = "esign_allow_same_user_multi_stage"
REMARKS_MAX_LENGTH = 500


class SignatureError(Exception):
    """A signature that was refused. `message` is safe to show to the user."""

    def __init__(self, message: str, *, status_code: int = 400, unauthorized: bool = False):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.unauthorized = unauthorized


@dataclass
class RecordType:
    key: str
    label: str
    # (db, record_id) -> dict describing the record, or None if it does not exist.
    load: Callable[[aiosqlite.Connection, str], Awaitable[Optional[Dict[str, Any]]]]
    # (record, meaning) -> a message when this record may not get this signature, else None.
    check: Optional[Callable[[Dict[str, Any], str], Optional[str]]] = None
    # Called inside the signing transaction after the signature row is written.
    on_signed: Optional[Callable[[aiosqlite.Connection, Dict[str, Any], str, int], Awaitable[None]]] = None


_record_types: Dict[str, RecordType] = {}


def register_record_type(record_type: RecordType) -> None:
    _record_types[record_type.key] = record_type


def record_types() -> List[Dict[str, str]]:
    return [{"key": rt.key, "label": rt.label} for rt in _record_types.values()]


def _normalize_version(version_id: Optional[str]) -> str:
    text = (version_id or "").strip().upper()
    return text if text else "V1"


class ESignatureService:
    @staticmethod
    async def history(db: aiosqlite.Connection, record_type: str, record_id: str,
                      version_id: Optional[str] = None, include_failed: bool = False) -> List[dict]:
        clauses = ["record_type = ?", "record_id = ?"]
        params: list = [record_type, record_id]
        if version_id:
            clauses.append("version_id = ?")
            params.append(_normalize_version(version_id))
        if not include_failed:
            clauses.append("authentication_result = 'SUCCESS' AND outcome_status NOT LIKE 'FAILED%'")
        cursor = await db.execute(
            f"SELECT * FROM electronic_signatures WHERE {' AND '.join(clauses)} ORDER BY id", params)
        rows = []
        for row in await cursor.fetchall():
            item = dict(row)
            item["meaning_label"] = MEANING_LABELS.get(item["meaning"], item["meaning"])
            rows.append(item)
        return rows

    @staticmethod
    def stage_of(signatures: List[dict]) -> Dict[str, Any]:
        """The workflow state given a record version's successful signatures, oldest first."""
        stage, return_stage = "PENDING", None
        for sig in signatures:
            if sig["outcome_status"] == "REJECTED":
                stage, return_stage = "REJECTED", sig["return_stage"]
            elif sig["outcome_status"] in ("PREPARED", "REVIEWED", "APPROVED"):
                stage, return_stage = sig["outcome_status"], None
        # A rejected record goes back to the step before the one it was rejected at.
        effective = stage
        if stage == "REJECTED":
            effective = "PENDING" if return_stage == "PREPARED" else "PREPARED"
        return {"stage": stage, "stage_label": STAGE_LABELS[stage], "return_stage": return_stage,
                "effective_stage": effective, "locked": stage == "APPROVED"}

    @staticmethod
    async def status(db: aiosqlite.Connection, record_type: str, record_id: str,
                     version_id: Optional[str] = None, user: Optional[dict] = None) -> Dict[str, Any]:
        """History, current stage and what the given user may sign next."""
        version = _normalize_version(version_id)
        signatures = await ESignatureService.history(db, record_type, record_id, version)
        state = ESignatureService.stage_of(signatures)
        allowed: List[str] = []
        blocked: Dict[str, str] = {}
        if user is not None:
            record = None
            rt = _record_types.get(record_type)
            if rt:
                record = await rt.load(db, record_id)
            permissions = set(await AuthService.get_user_permissions(db, user["id"]))
            allow_same = await _allow_same_user(db)
            for meaning in (PREPARED_BY, REVIEWED_BY, APPROVED_BY, REJECTED_BY):
                problem = _workflow_problem(meaning, state, signatures, user["id"], allow_same)
                if problem is None and PERMISSION_FOR[meaning] not in permissions:
                    problem = "You are not authorised to apply this signature."
                if problem is None and rt and rt.check and record is not None:
                    problem = rt.check(record, meaning)
                if problem is None and rt and record is None:
                    problem = "Record not found."
                if problem is None:
                    allowed.append(meaning)
                else:
                    blocked[meaning] = problem
        return {
            "record_type": record_type, "record_id": record_id, "version_id": version,
            **state, "signatures": signatures, "allowed_meanings": allowed,
            "blocked_meanings": blocked,
        }

    @staticmethod
    async def sign(db: aiosqlite.Connection, *, current_user: dict, identifier: str, password: str,
                   meaning: str, record_type: str, record_id: str,
                   version_id: Optional[str] = None, remarks: Optional[str] = None) -> Dict[str, Any]:
        """Apply one electronic signature. Commits. Raises `SignatureError` when refused."""
        version = _normalize_version(version_id)
        remarks = (remarks or "").strip()[:REMARKS_MAX_LENGTH] or None
        context = request_context()
        meaning = (meaning or "").strip().upper()
        record_id = (record_id or "").strip()
        signer = await (await db.execute(
            "SELECT * FROM users WHERE id = ?", (current_user["id"],))).fetchone()

        async def fail(error: SignatureError, authentication: str = "SUCCESS") -> None:
            """Store the refused attempt and its audit row, then raise."""
            await db.rollback()
            outcome = "FAILED_" + STAGE_AFTER[meaning] if meaning in STAGE_AFTER else "FAILED"
            await _insert(db, signer, meaning or "UNKNOWN", record_type, record_id, version,
                          outcome, authentication, error.message, None, None, context)
            await AuditService.log_action(
                db=db, user_id=current_user["id"], module="ELECTRONIC_SIGNATURE",
                action="e_sign_unauthorized_attempt" if error.unauthorized else "e_sign_failed",
                entity_type="signature", entity_id=f"{record_type}:{record_id}:{version}",
                new_value=f"meaning={meaning}; authentication={authentication}",
                error_message=error.message, status="failed", best_effort=True)
            raise error

        if meaning not in MEANING_LABELS:
            await fail(SignatureError("Select a signature meaning."))
        rt = _record_types.get(record_type)
        if rt is None or not record_id:
            await fail(SignatureError("This record cannot be signed.", status_code=404))

        # 1. The signer is the person logged in: nobody signs for somebody else.
        typed = (identifier or "").strip().lower()
        if typed not in {str(signer["username"]).lower(), str(signer["email"]).lower()}:
            await fail(SignatureError("Users cannot sign on behalf of another account.",
                                      status_code=403, unauthorized=True), "FAILED")

        # 2. The account is in good standing.
        policy = await security.load_policy(db)
        if not signer["is_active"]:
            await fail(SignatureError("This account is inactive.", status_code=403, unauthorized=True),
                       "FAILED")
        if security.is_locked(signer, policy):
            await fail(SignatureError("This account is locked.", status_code=403, unauthorized=True),
                       "FAILED")

        # 3. The password, typed again. Wrong passwords count towards the lockout.
        if not await AuthService.verify_password_async(password or "", signer["password_hash"]):
            await security.register_failed_login(db, signer, policy)
            await db.commit()
            # 400, not 401: the session is still valid, only this signature is refused.
            await fail(SignatureError("Incorrect password. The record was not signed."), "FAILED")

        # 4. The role may apply this meaning.
        if PERMISSION_FOR[meaning] not in await AuthService.get_user_permissions(db, signer["id"]):
            await fail(SignatureError("You are not authorised to apply this signature.",
                                      status_code=403, unauthorized=True))

        # 5. The record exists and the workflow allows it.
        record = await rt.load(db, record_id)
        if record is None:
            await fail(SignatureError("Record not found.", status_code=404))
        signatures = await ESignatureService.history(db, record_type, record_id, version)
        state = ESignatureService.stage_of(signatures)
        problem = _workflow_problem(meaning, state, signatures, signer["id"], await _allow_same_user(db))
        if problem:
            await fail(SignatureError(
                problem, status_code=409,
                unauthorized="same person" in problem or "already signed" in problem))
        if rt.check:
            problem = rt.check(record, meaning)
            if problem:
                await fail(SignatureError(problem, status_code=409))
        if meaning == REJECTED_BY and not remarks:
            await fail(SignatureError("Rejection reason is mandatory."))

        rejected_from = state["stage"] if meaning == REJECTED_BY else None
        outcome = STAGE_AFTER[meaning]
        signature_id = await _insert(db, signer, meaning, record_type, record_id, version, outcome,
                                     "SUCCESS", remarks, rejected_from, rejected_from, context,
                                     commit=False)
        if rt.on_signed:
            await rt.on_signed(db, record, outcome, signature_id)
        await AuditService.log_action(
            db=db, user_id=signer["id"], module="ELECTRONIC_SIGNATURE", action="e_sign_applied",
            entity_type="signature", entity_id=f"{record_type}:{record_id}:{version}",
            old_value=f"stage={state['stage']}",
            new_value=(f"stage={outcome}; signature_id={signature_id}; "
                       f"meaning={MEANING_LABELS[meaning]}"
                       + (f"; return_stage={rejected_from}" if rejected_from else "")),
            reason=remarks, event_id=f"e-sign:{signature_id}", status="success")
        return await ESignatureService.status(db, record_type, record_id, version, current_user)


def _workflow_problem(meaning: str, state: Dict[str, Any], signatures: List[dict], user_id: int,
                      allow_same_user: bool) -> Optional[str]:
    """Why this meaning cannot be applied now, or None."""
    if state["locked"]:
        return "Approved records are locked for further signing changes."
    stage = state["effective_stage"]
    if stage not in REQUIRED_STAGE[meaning]:
        needs = " or ".join(STAGE_LABELS[s] for s in REQUIRED_STAGE[meaning])
        return (f"This record is {STAGE_LABELS[state['stage']]}"
                + (f" (returned to {STAGE_LABELS[stage]})" if state["stage"] == "REJECTED" else "")
                + f"; '{MEANING_LABELS[meaning]}' needs it to be {needs}.")
    if not allow_same_user and meaning != REJECTED_BY:
        # Signatures since the record last (re)started its current pass count.
        current_pass = _current_pass(signatures)
        for sig in current_pass:
            if sig["user_id"] == user_id and sig["meaning"] != meaning:
                return ("The same person cannot sign more than one stage of a record: you already "
                        f"signed it as '{MEANING_LABELS[sig['meaning']]}'.")
    return None


def _current_pass(signatures: List[dict]) -> List[dict]:
    """Signatures that still stand: everything a rejection sent back is discarded."""
    standing: List[dict] = []
    for sig in signatures:
        if sig["outcome_status"] == "REJECTED":
            # Rejected from REVIEWED: the preparation still stands. From PREPARED: nothing does.
            standing = [s for s in standing if s["meaning"] == PREPARED_BY] \
                if sig["return_stage"] == "REVIEWED" else []
        else:
            standing.append(sig)
    return standing


async def _allow_same_user(db: aiosqlite.Connection) -> bool:
    row = await (await db.execute(
        "SELECT value FROM system_settings WHERE key = ?", (ALLOW_SAME_USER_SETTING,))).fetchone()
    return bool(row and str(row[0]).strip().lower() in ("true", "1"))


async def _insert(db: aiosqlite.Connection, signer: Any, meaning: str, record_type: str,
                  record_id: str, version: str, outcome: str, authentication: str,
                  remarks: Optional[str], rejected_from: Optional[str], return_stage: Optional[str],
                  context: Dict[str, Any], commit: bool = True) -> int:
    now = datetime.now(timezone.utc)
    cursor = await db.execute(
        "INSERT INTO electronic_signatures (user_id, username, full_name, role, meaning, record_type, "
        "record_id, version_id, outcome_status, authentication_result, remarks, rejected_from_stage, "
        "return_stage, created_at, created_at_utc, ip_address, session_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (signer["id"], signer["username"], signer["full_name"], signer["role"], meaning, record_type,
         record_id, version, outcome, authentication, remarks, rejected_from, return_stage,
         format_local(now), format_utc(now), context.get("ip_address"), context.get("session_id")))
    if commit:
        await db.commit()
    return cursor.lastrowid

"""Forgotten administrator password (no login needed). See services/password_recovery.py."""
import time

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ...deps import client_info
from ...infrastructure.database import get_db
from ...services import account_security as security
from ...services import password_recovery as recovery


class RecoveryStartRequest(BaseModel):
    email: str = Field(min_length=3, max_length=150)
    replace: bool = False


class RecoveryCompleteRequest(BaseModel):
    request_code: str = Field(min_length=1, max_length=40)
    response_code: str = Field(min_length=1, max_length=60)
    new_password: str = Field(min_length=1, max_length=200)


class RecoveryCancelRequest(BaseModel):
    request_code: str = Field(min_length=1, max_length=40)


def _http(exc: recovery.RecoveryError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=str(exc))


def get_router() -> APIRouter:
    router = APIRouter(prefix="/api/auth/recovery", tags=["authentication"])

    @router.get("/status")
    async def recovery_status(db: aiosqlite.Connection = Depends(get_db)):
        """Whether Support recovery is set up, and what the screen shows before a request.

        Says nothing about accounts or pending requests."""
        return {
            "available": recovery.shared_secret() is not None,
            "instrument_id": await recovery.instrument_id(db),
            "password_rules": security.describe_policy(await security.load_policy(db)),
        }

    @router.post("/request")
    async def start_recovery(payload: RecoveryStartRequest, request: Request,
                             db: aiosqlite.Connection = Depends(get_db)):
        """A Request Code for this administrator (the pending one, unless `replace`)."""
        try:
            pending = await recovery.start(db, payload.email, client_info(request),
                                           replace=payload.replace)
        except recovery.RecoveryError as exc:
            raise _http(exc)
        return {
            "request_code": pending.code,
            "email": pending.email,
            "instrument_id": pending.instrument_id,
            "expires_in_seconds": max(0, pending.expires_at - int(time.time())),
            "attempts_left": pending.attempts_left,
            "resumed": pending.resumed,
        }

    @router.post("/complete")
    async def complete_recovery(payload: RecoveryCompleteRequest, request: Request,
                                db: aiosqlite.Connection = Depends(get_db)):
        """Check the Response Code and set the new password. 410: start a new request."""
        try:
            username = await recovery.complete(db, payload.request_code, payload.response_code,
                                               payload.new_password, client_info(request))
        except recovery.RecoveryError as exc:
            raise _http(exc)
        return {"message": "Password changed. Log in with your new password.", "username": username}

    @router.post("/cancel")
    async def cancel_recovery(payload: RecoveryCancelRequest, request: Request,
                              db: aiosqlite.Connection = Depends(get_db)):
        try:
            await recovery.cancel(db, payload.request_code, client_info(request))
        except recovery.RecoveryError as exc:
            raise _http(exc)
        return {"message": "Recovery request cancelled"}

    return router

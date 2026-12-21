"""Electronic signatures: sign a record, and read a record's signature history."""
from typing import Optional

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ...deps import get_current_user
from ...infrastructure.database import get_db
from ...services import esignature_service as esign
from ...services.esignature_service import ESignatureService, SignatureError


class SignRequest(BaseModel):
    record_type: str = Field(min_length=1, max_length=60)
    record_id: str = Field(min_length=1, max_length=120)
    version_id: Optional[str] = Field(default=None, max_length=20)
    meaning: str = Field(min_length=1, max_length=30)
    # Typed again by the signer every time; never prefilled by the client.
    username: str = Field(min_length=1, max_length=150)
    password: str = Field(min_length=1, max_length=200)
    remarks: Optional[str] = Field(default=None, max_length=esign.REMARKS_MAX_LENGTH)


def get_router() -> APIRouter:
    router = APIRouter(prefix="/api/signatures", tags=["electronic-signatures"])

    @router.get("/meanings")
    async def get_meanings(current_user: dict = Depends(get_current_user)):
        """The signature meanings, the permission each needs, and what can be signed."""
        return {
            "meanings": [{"key": key, "label": label, "permission": esign.PERMISSION_FOR[key],
                          "remarks_required": key == esign.REJECTED_BY}
                         for key, label in esign.MEANING_LABELS.items()],
            "record_types": esign.record_types(),
        }

    @router.get("")
    async def get_record_signatures(
            record_type: str = Query(..., max_length=60),
            record_id: str = Query(..., max_length=120),
            version_id: Optional[str] = Query(None, max_length=20),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user),
    ):
        """A record's workflow stage, its signatures and what the caller may sign next."""
        return await ESignatureService.status(db, record_type, record_id, version_id, current_user)

    @router.post("")
    async def sign_record(
            payload: SignRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user),
    ):
        """Apply an electronic signature. The signer re-enters their own user name and password."""
        try:
            return await ESignatureService.sign(
                db, current_user=current_user, identifier=payload.username,
                password=payload.password, meaning=payload.meaning,
                record_type=payload.record_type, record_id=payload.record_id,
                version_id=payload.version_id, remarks=payload.remarks)
        except SignatureError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message)

    return router

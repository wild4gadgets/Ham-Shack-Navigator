import asyncio
import logging
import os
import signal

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies import get_db, require_admin
from models import User
from services import backup_service as bk
from services.monitoring_service import log_event

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/backup", tags=["backup"])

RESTART_DELAY_SEC = 1.5


class ExportRequest(BaseModel):
    password: str


async def _read_upload(file: UploadFile) -> bytes:
    data = await file.read(bk.MAX_FILE_BYTES + 1)
    if len(data) > bk.MAX_FILE_BYTES:
        raise HTTPException(status_code=413, detail="Backup file is too large")
    return data


async def _decrypt(file: UploadFile, password: str) -> dict:
    blob = await _read_upload(file)
    try:
        return await asyncio.to_thread(bk.decrypt, blob, password)
    except bk.BackupError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _restart_process():
    # Docker's restart policy (unless-stopped) brings the container back up,
    # so every service reloads its configuration from the restored database.
    logger.warning("Restarting after configuration restore")
    os.kill(os.getpid(), signal.SIGTERM)


@router.post("/export")
async def export_backup(
    body: ExportRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    try:
        blob = await asyncio.to_thread(bk.create_backup, body.password)
    except bk.BackupError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await log_event(db, "backup", "info", f"Configuration backup created by {user.email}")
    return Response(content=blob, media_type="application/octet-stream")


@router.post("/inspect")
async def inspect_backup(
    file: UploadFile = File(...),
    password: str = Form(...),
    _: User = Depends(require_admin),
):
    payload = await _decrypt(file, password)
    return bk.summarize(payload)


@router.post("/restore")
async def restore_backup(
    file: UploadFile = File(...),
    password: str = Form(...),
    confirm: bool = Form(False),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    if not confirm:
        raise HTTPException(status_code=400, detail="Restore must be explicitly confirmed")
    payload = await _decrypt(file, password)
    try:
        restored = await asyncio.to_thread(bk.restore_payload, payload)
    except bk.BackupError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await log_event(
        db, "backup", "warning",
        f"Configuration restored from backup ({payload.get('created_at')}) by {user.email}",
        {"restored": restored},
    )
    asyncio.get_running_loop().call_later(RESTART_DELAY_SEC, _restart_process)
    return {"restored": restored, "restarting": True}

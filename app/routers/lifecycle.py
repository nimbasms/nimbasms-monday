from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from app import storage
from app.security import verify_lifecycle_token

router = APIRouter(prefix="/monday", tags=["lifecycle"])

UNINSTALL_EVENTS = ("uninstall", "app_uninstalled")


@router.post("/lifecycle")
async def lifecycle(
    request: Request, token_account: int = Depends(verify_lifecycle_token)
) -> dict[str, str]:
    try:
        body: Any = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Corps JSON invalide.") from None

    body = body if isinstance(body, dict) else {}
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    account_id = data.get("account_id") or data.get("accountId")

    if account_id and str(account_id) != str(token_account):
        raise HTTPException(status_code=403, detail="Compte different de celui du jeton.")

    if body.get("type") in UNINSTALL_EVENTS and account_id:
        await storage.purge_account(token_account)
        return {"status": "purged"}

    return {"status": "ok"}

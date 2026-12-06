"""编年审计 API：预填留痕查询（需登录）。"""
from __future__ import annotations

from fastapi import APIRouter, Header

from backend.audit import list_events
from backend.identity.routes import _require_session

router = APIRouter(prefix="/audit", tags=["audit"])


@router.get("/chronicle")
def chronicle(
    lot_id: int | None = None,
    event_type: str | None = None,
    authorization: str | None = Header(default=None),
) -> dict:
    _require_session(authorization)
    return {"items": list_events(lot_id=lot_id, event_type=event_type)}

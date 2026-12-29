"""Browser notifications: the key, the subscriptions, and a test button."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session as OrmSession

from . import push
from .auth import get_current_user
from .db import get_session
from .models import User

log = logging.getLogger("mh_ai.push_api")

router = APIRouter(prefix="/api/push", tags=["push"])


class KeysIn(BaseModel):
    p256dh: str
    auth: str


class SubscribeIn(BaseModel):
    endpoint: str
    keys: KeysIn


class UnsubscribeIn(BaseModel):
    endpoint: str


@router.get("/public-key")
def get_public_key(db: OrmSession = Depends(get_session)):
    """What the browser needs to subscribe. Empty key = push is off here."""
    return {"key": push.public_key(db) or "", "available": push.available()}


@router.post("/subscribe")
def subscribe(
    payload: SubscribeIn,
    user: User = Depends(get_current_user),
    db: OrmSession = Depends(get_session),
):
    try:
        push.subscribe(db, user.id, payload.endpoint, payload.keys.p256dh, payload.keys.auth)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="الاشتراك ده مش صالح.") from exc
    return {"ok": True}


@router.post("/unsubscribe")
def unsubscribe(
    payload: UnsubscribeIn,
    user: User = Depends(get_current_user),
    db: OrmSession = Depends(get_session),
):
    removed = push.unsubscribe(db, user.id, payload.endpoint)
    return {"ok": True, "removed": removed}


@router.post("/test")
def test_notification(
    user: User = Depends(get_current_user),
    db: OrmSession = Depends(get_session),
):
    """One notification, right now: so the user can see it works before trusting it."""
    if not push.available():
        raise HTTPException(status_code=503, detail="الإشعارات مش متاحة على السيرفر ده.")
    sent = push.send_to_user(
        db,
        user.id,
        {
            "title": "إشعار تجريبي من MH AI",
            "body": "لو وصلتك الرسالة دي، يبقى هتعرف أول ما أي مهمة تخلص.",
            "task_id": None,
            "status": "test",
            "url": "/",
        },
    )
    return {"ok": True, "sent": sent}

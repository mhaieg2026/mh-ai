"""إشعارات المتصفح: the task tells the phone when it is done.

Free, no account, no key to buy. The server holds one VAPID key pair (generated
once and kept in `app_settings`), each browser leaves its push endpoint, and a
finished task sends one message to every endpoint of its owner. When the push
library or the keys are unavailable the app keeps working: the answer still
lands in the conversation, and the browser shows it on the next look.
"""

from __future__ import annotations

import base64
import json
import logging

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as OrmSession

from .config import settings
from .db import new_id, utc_ms
from .models import AppSetting, PushSubscription

log = logging.getLogger("mh_ai.push")

PRIVATE_KEY = "vapid_private_pem"
PUBLIC_KEY = "vapid_public_b64"


def available() -> bool:
    """True when this server can actually send a notification."""
    try:
        import pywebpush  # noqa: F401
    except Exception:  # noqa: BLE001 - optional dependency
        return False
    return True


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _get_or_make_keys(db: OrmSession) -> tuple[str, str]:
    """The key pair for this install, made once and reused for ever."""
    private = db.get(AppSetting, PRIVATE_KEY)
    public = db.get(AppSetting, PUBLIC_KEY)
    if private and public:
        return private.value, public.value

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    raw = key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    stamp = utc_ms()
    db.add(AppSetting(key=PRIVATE_KEY, value=pem, updated_at=stamp))
    db.add(AppSetting(key=PUBLIC_KEY, value=_b64url(raw), updated_at=stamp))
    try:
        db.commit()
    except IntegrityError:
        # Another process won the race; its keys are just as good.
        db.rollback()
        private = db.get(AppSetting, PRIVATE_KEY)
        public = db.get(AppSetting, PUBLIC_KEY)
        if private and public:
            return private.value, public.value
        raise
    return pem, _b64url(raw)


def public_key(db: OrmSession) -> str | None:
    """What the browser needs to subscribe, or None when push is off here."""
    if not available():
        return None
    try:
        return _get_or_make_keys(db)[1]
    except Exception:  # noqa: BLE001 - no keys is not a crash
        log.exception("could not prepare the push keys")
        return None


def subscribe(db: OrmSession, user_id: str, endpoint: str, p256dh: str, auth: str) -> PushSubscription:
    """Remember one browser. The same endpoint subscribed twice stays one row."""
    endpoint = (endpoint or "").strip()
    if not endpoint.startswith("https://"):
        raise ValueError("endpoint")
    row = db.scalar(select(PushSubscription).where(PushSubscription.endpoint == endpoint))
    stamp = utc_ms()
    if row is None:
        row = PushSubscription(
            id=new_id("psh"),
            user_id=user_id,
            endpoint=endpoint,
            p256dh=p256dh or "",
            auth=auth or "",
            created_at=stamp,
        )
        db.add(row)
    else:
        row.user_id = user_id
        row.p256dh = p256dh or row.p256dh
        row.auth = auth or row.auth
    db.commit()
    return row


def unsubscribe(db: OrmSession, user_id: str, endpoint: str) -> int:
    result = db.execute(
        delete(PushSubscription).where(
            PushSubscription.user_id == user_id, PushSubscription.endpoint == endpoint
        )
    )
    db.commit()
    return int(result.rowcount or 0)


def _send_one(db: OrmSession, row: PushSubscription, payload: dict) -> bool:
    """One push. A dead endpoint is forgotten instead of retried for ever."""
    from pywebpush import WebPushException, webpush

    private_pem, _ = _get_or_make_keys(db)
    try:
        webpush(
            subscription_info={
                "endpoint": row.endpoint,
                "keys": {"p256dh": row.p256dh, "auth": row.auth},
            },
            data=json.dumps(payload, ensure_ascii=False),
            vapid_private_key=private_pem,
            vapid_claims={"sub": settings.push_contact},
            ttl=3600,
            timeout=10,
        )
    except WebPushException as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in (404, 410):
            db.execute(delete(PushSubscription).where(PushSubscription.id == row.id))
            db.commit()
            log.info("push endpoint gone, removed: %s", row.id)
        else:
            log.warning("push failed (%s): %s", status, exc)
        return False
    except Exception:  # noqa: BLE001 - a bad subscription is not an outage
        log.exception("push crashed for %s", row.id)
        return False
    db.execute(
        update(PushSubscription).where(PushSubscription.id == row.id).values(last_ok_at=utc_ms())
    )
    db.commit()
    return True


def send_to_user(db: OrmSession, user_id: str, payload: dict) -> int:
    if not available():
        return 0
    rows = db.scalars(select(PushSubscription).where(PushSubscription.user_id == user_id)).all()
    sent = 0
    for row in rows:
        if _send_one(db, row, payload):
            sent += 1
    return sent


def notify_finished(task: dict) -> int:
    """Tell the owner a task ended, even if the app is closed."""
    if not available():
        return 0
    goal = " ".join((task.get("goal") or "").split())[:70]
    done = task.get("status") == "done"
    body = (task.get("result") if done else task.get("error")) or ""
    body = " ".join(body.split())[:120]
    payload = {
        "title": ("خلصت: " if done else "وقفت: ") + goal,
        "body": body or ("المهمة خلصت." if done else "المهمة وقفت."),
        "task_id": task.get("task_id"),
        "status": task.get("status"),
        "url": "/",
    }
    db = None
    try:
        from .queue import session as make_session

        db = make_session()
        return send_to_user(db, task["user_id"], payload)
    except Exception:  # noqa: BLE001
        log.exception("could not notify about %s", task.get("task_id"))
        return 0
    finally:
        if db is not None:
            db.close()

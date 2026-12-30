"""واتساب: الرسالة داخلة من الجسر، والرد بيرجع من نفس الرقم.

الجسر (`bridge/index.js`) بيمسك اتصال واتساب حقيقي، وبيبعت كل رسالة جاية هنا.
الملف ده بيحوّلها لمحادثة عادية في MH AI — نفس المحادثات ونفس الشخصية ونفس
البرومبت — وبيرجّع الرد للجسر يبعته.

ثلاث حقائق لازم تكون واضحة:
* ده مسار **غير رسمي** لواتساب. مخالف لشروط واتساب، والرقم ممكن يتقفل. صاحب
  الرقم عارف ووافق.
* الجسر هو اللي بيمسك الجلسة؛ السيرفر ده مش بيعمل QR ولا بيدخل على حساب بنفسه.
* مفيش إرسال من غير طلب: `/send` للمشرف بس، والـinbound بيرد على رسالة وصلت.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session as OrmSession

from . import conversations, personas
from .auth import user_for_token
from .ai import AIError, generate_reply
from .config import settings
from .db import get_engine, get_session, new_id
from .models import Conversation, User

log = logging.getLogger("mh_ai.whatsapp")

router = APIRouter(prefix="/api/whatsapp", tags=["whatsapp"])

def _caller(
    x_bridge_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> str:
    """Either the deployment's own bridge key, or a signed-in admin.

    The key lives only in the server's environment: it lets the owner's agent
    fetch the QR and send the one test message without a browser session, and it
    is never handed to anyone else.
    """
    key = settings.whatsapp_bridge_key or ""
    if key and x_bridge_key and x_bridge_key == key:
        return "bridge"
    if authorization and authorization.lower().startswith("bearer "):
        db = OrmSession(get_engine(), expire_on_commit=False)
        try:
            user = user_for_token(db, authorization.split(" ", 1)[1].strip())
        finally:
            db.close()
        if user is not None and (user.role or "user") == "admin":
            return "admin"
    raise HTTPException(status_code=401, detail="مش مسموح.")


BRIDGE_TIMEOUT = 25


class InboundIn(BaseModel):
    from_: str = Field(alias="from", min_length=4, max_length=32)
    text: str = Field(min_length=1, max_length=4000)
    name: str | None = Field(default=None, max_length=80)


class SendIn(BaseModel):
    to: str = Field(min_length=4, max_length=32)
    text: str = Field(min_length=1, max_length=4000)


def _bridge() -> str:
    return (settings.whatsapp_bridge_url or "http://127.0.0.1:8099").rstrip("/")


def _headers() -> dict[str, str]:
    return {"X-Bridge-Key": settings.whatsapp_bridge_key or ""}


def _now_ms() -> int:
    return int(time.time() * 1000)


def _user_for(db: OrmSession, phone: str, name: str | None) -> User:
    """A WhatsApp number is a person: one user row per number, made on first use."""
    digits = "".join(ch for ch in phone if ch.isdigit())
    user = db.scalar(select(User).where(User.phone == digits))
    if user is not None:
        if name and not user.name:
            user.name = name[:80]
            user.updated_at = _now_ms()
            db.commit()
        return user
    user = User(
        id=new_id("usr"),
        email=None,
        phone=digits,
        name=(name or "")[:80] or None,
        locale="ar-EG",
        plan="free",
        status="active",
        role="user",
        created_at=_now_ms(),
        updated_at=_now_ms(),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _conversation_for(db: OrmSession, user: User) -> Conversation:
    """One ongoing WhatsApp thread per person, so context survives across days.

    A WhatsApp person has no other conversations: the row is theirs alone.
    """
    conv = db.scalar(
        select(Conversation)
        .where(Conversation.user_id == user.id)
        .order_by(Conversation.created_at.desc())
    )
    if conv is not None:
        return conv
    return conversations.create(db, user.id, "واتساب", None)


@router.post("/inbound")
async def inbound(
    payload: InboundIn,
    x_bridge_key: str | None = Header(default=None),
    db: OrmSession = Depends(get_session),
) -> dict[str, Any]:
    """A message that arrived on WhatsApp: answer it like any other turn."""
    expected = settings.whatsapp_bridge_key or ""
    if not expected or x_bridge_key != expected:
        raise HTTPException(status_code=401, detail="الجسر مش متظبط.")
    user = _user_for(db, payload.from_, payload.name)
    conv = _conversation_for(db, user)
    history = conversations.context(db, conv.id)
    conversations.add_message(db, conv.id, "user", payload.text)
    chosen = conversations.choose_persona(db, conv, None)
    try:
        reply, provider = await generate_reply(
            payload.text, history, system=personas.system_prompt(chosen)
        )
    except AIError as error:
        log.error("whatsapp reply failed: %s", error)
        raise HTTPException(status_code=502, detail="AI provider unavailable") from error
    conversations.add_message(db, conv.id, "assistant", reply, provider=provider)
    return {"reply": reply, "conversation_id": conv.id, "provider": provider}


@router.get("/status")
def status(_who: str = Depends(_caller)) -> dict[str, Any]:
    """Whether the phone is paired, and whether a QR is waiting to be scanned."""
    if not settings.whatsapp_bridge_key:
        return {"enabled": False, "status": "off"}
    try:
        response = httpx.get(_bridge() + "/status", headers=_headers(), timeout=10)
        body = response.json()
    except Exception as error:  # noqa: BLE001 - the bridge is a sidecar, not a dependency
        return {"enabled": True, "status": "unreachable", "error": type(error).__name__}
    return {"enabled": True, **body}


@router.get("/qr")
def qr(_who: str = Depends(_caller)) -> Response:
    """The pairing QR as a picture, for the owner to scan from their phone."""
    if not settings.whatsapp_bridge_key:
        raise HTTPException(status_code=409, detail="الجسر مش متظبط على السيرفر.")
    try:
        response = httpx.get(_bridge() + "/qr", headers=_headers(), timeout=BRIDGE_TIMEOUT)
    except Exception as error:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="الجسر مش راد.") from error
    if response.status_code != 200:
        raise HTTPException(
            status_code=404,
            detail="مفيش QR دلوقتي: يا إما الرقم متوصل خلاص، يا إما الجسر لسه بيقوم.",
        )
    return Response(content=response.content, media_type="image/png")


@router.post("/reset")
def reset(_who: str = Depends(_caller)) -> dict[str, Any]:
    """Throw the stored session away and start a clean pairing.

    A rejected pairing leaves credentials that can never work again, so this is
    the only way back to a scannable QR.
    """
    if not settings.whatsapp_bridge_key:
        raise HTTPException(status_code=409, detail="الجسر مش متظبط على السيرفر.")
    try:
        response = httpx.post(_bridge() + "/reset", headers=_headers(), timeout=BRIDGE_TIMEOUT)
    except Exception as error:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="الجسر مش راد.") from error
    if response.status_code != 200:
        raise HTTPException(status_code=502, detail="إعادة الضبط فشلت.")
    return {"reset": True}


@router.post("/pair")
def pair(
    _who: str = Depends(_caller),
    phone: str | None = None,
) -> dict[str, Any]:
    """An eight-digit pairing code for the owner's number, instead of a QR picture."""
    if not settings.whatsapp_bridge_key:
        raise HTTPException(status_code=409, detail="الجسر مش متظبط على السيرفر.")
    phone = (phone or settings.whatsapp_pair_phone or "").replace("+", "").replace(" ", "")
    if not phone:
        raise HTTPException(status_code=409, detail="رقم الربط مش متظبط.")
    try:
        response = httpx.post(
            _bridge() + "/pair", headers=_headers(), json={"phone": phone}, timeout=BRIDGE_TIMEOUT
        )
    except Exception as error:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="الجسر مش راد.") from error
    body = response.json() if response.content else {}
    if response.status_code != 200:
        raise HTTPException(status_code=502, detail=body.get("error", "واتساب رفض الكود."))
    return {"phone": phone, **body}


@router.post("/send")
def send(payload: SendIn, _who: str = Depends(_caller)) -> dict[str, Any]:
    """Send a message from the paired number. The owner asks for each one."""
    if not settings.whatsapp_bridge_key:
        raise HTTPException(status_code=409, detail="الجسر مش متظبط على السيرفر.")
    try:
        response = httpx.post(
            _bridge() + "/send",
            headers=_headers(),
            json={"to": payload.to, "text": payload.text},
            timeout=BRIDGE_TIMEOUT,
        )
    except Exception as error:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="الجسر مش راد.") from error
    if response.status_code != 200:
        raise HTTPException(status_code=502, detail="واتساب رفض الإرسال.")
    return {"sent": True, **response.json()}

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

import hashlib
import html
import logging
import time
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import HTMLResponse, Response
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


# --------------------------------------------------------------- pairing page
# صفحة واحدة بيدخلها صاحب الرقم من موبايله: بتطلّع كود ربط جديد وتفضل تعرضه،
# ومعاه QR بيتجدد لوحده كخطة بديلة. الهدف إن محدش يستنى حد: الكود صالح ٩٠
# ثانية، فأي وسيط بين اللي بيطلبه واللي بيكتبه بيضيّع الوقت.
PAIR_PAGE = """<!doctype html>
<html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ربط واتساب - MH AI</title>
<style>
:root{--bg:#0e0f12;--card:#17191f;--gold:#c9a227;--ink:#f2f2f4;--muted:#9aa0ab}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font-family:system-ui,-apple-system,"Segoe UI",Tahoma,sans-serif;padding:20px}
.wrap{max-width:420px;margin:0 auto}
h1{font-size:20px;margin:6px 0 4px}
p.sub{color:var(--muted);font-size:14px;margin:0 0 18px;line-height:1.7}
.card{background:var(--card);border:1px solid #262a33;border-radius:16px;padding:18px;margin-bottom:14px}
.code{font-size:34px;letter-spacing:6px;font-weight:700;color:var(--gold);text-align:center;font-family:ui-monospace,Menlo,monospace;direction:ltr;padding:14px 0}
.state{text-align:center;color:var(--muted);font-size:13px;min-height:20px}
button{width:100%;padding:14px;border-radius:12px;border:0;background:var(--gold);color:#161616;font-size:16px;font-weight:700}
button:disabled{opacity:.5}
ol{color:var(--muted);font-size:14px;line-height:1.9;padding-inline-start:20px;margin:10px 0 0}
img.qr{display:block;width:100%;max-width:240px;margin:10px auto;background:#fff;padding:8px;border-radius:12px}
.ok{color:#4ade80}
</style></head><body><div class="wrap">
<h1>ربط واتساب بـ MH AI</h1>
<p class="sub">اضغط "كود جديد"، وبعدين من واتساب على نفس الموبايل: الإعدادات &gt; الأجهزة المرتبطة &gt; ربط جهاز &gt; الربط برقم الهاتف، واكتب الكود اللي ظاهر هنا.</p>
<div class="card">
  <div class="code" id="code">------</div>
  <div class="state" id="state">بيحمّل...</div>
  <button id="go">كود جديد</button>
  <ol><li>الكود صالح ٩٠ ثانية بس، فاكتبه على طول.</li><li>لو خلص، اضغط "كود جديد" تاني.</li><li>لو الكود مش راضي يشتغل، امسح الـQR اللي تحت.</li></ol>
</div>
<div class="card">
  <div class="state">أو امسح الكود ده من واتساب &gt; الأجهزة المرتبطة &gt; ربط جهاز</div>
  <img class="qr" id="qr" alt="QR" src="">
</div>
</div>
<script>
const TOKEN="__TOKEN__", PHONE=((new URLSearchParams(location.search).get("phone")||"__PHONE__").replace(/[^0-9]/g,""));
const codeEl=document.getElementById("code"), stateEl=document.getElementById("state"),
      goEl=document.getElementById("go"), qrEl=document.getElementById("qr");
let startedAt=0;
function tick(){
  if(!startedAt){return}
  const left=90-Math.floor((Date.now()-startedAt)/1000);
  if(left>0){stateEl.textContent="صالح لمدة "+left+" ثانية";stateEl.className="state"}
  else{stateEl.textContent="الكود خلص. اضغط كود جديد.";stateEl.className="state"}
}
setInterval(tick,1000);
async function refresh(){
  try{
    const r=await fetch("/wa/"+TOKEN+"/status",{cache:"no-store"});
    const d=await r.json();
    if(d.status==="connected"){stateEl.textContent="متوصل ✅ "+(d.me||"");stateEl.className="state ok";return}
    if(d.pair_code){codeEl.textContent=d.pair_code;startedAt=d.pair_at||0}
    else if(d.status!=="pairing"){stateEl.textContent="الحالة: "+(d.status||"؟")}
    if(d.has_qr){qrEl.src="/wa/"+TOKEN+"/qr?t="+Date.now();qrEl.style.display="block"}
    else{qrEl.style.display="none"}
  }catch(e){}
}
goEl.onclick=async()=>{
  goEl.disabled=true;stateEl.textContent="بيطلب كود...";
  try{
    const r=await fetch("/wa/"+TOKEN+"/pair?phone="+PHONE,{method:"POST"});
    const d=await r.json();
    if(d.code){codeEl.textContent=d.code;startedAt=d.at||Date.now();stateEl.textContent="صالح لمدة ٩٠ ثانية"}
    else{stateEl.textContent="مش عارف أطلب كود: "+(d.error||d.detail||"?")}
  }catch(e){stateEl.textContent="مش عارف أطلب كود."}
  goEl.disabled=false;refresh();
};
refresh();setInterval(refresh,3000);
</script></body></html>"""


def _pair_token() -> str:
    key = settings.whatsapp_bridge_key or ""
    return hashlib.sha256(("pair:" + key).encode()).hexdigest()[:12]


def _pair_ok(token: str) -> None:
    if not settings.whatsapp_bridge_key or token != _pair_token():
        raise HTTPException(status_code=404, detail="مش موجود.")


pair_page_router = APIRouter(tags=["whatsapp"])


@pair_page_router.get("/wa/{token}", response_class=HTMLResponse)
def pair_page(token: str) -> HTMLResponse:
    """The one page the owner opens on the phone that has the number."""
    _pair_ok(token)
    phone = "".join(ch for ch in (settings.whatsapp_pair_phone or "") if ch.isdigit())
    return HTMLResponse(PAIR_PAGE.replace("__TOKEN__", token).replace("__PHONE__", html.escape(phone)))


@pair_page_router.get("/wa/{token}/status")
def pair_page_status(token: str) -> dict[str, Any]:
    _pair_ok(token)
    if not settings.whatsapp_bridge_key:
        return {"enabled": False, "status": "off"}
    try:
        body = httpx.get(_bridge() + "/status", headers=_headers(), timeout=10).json()
    except Exception as error:  # noqa: BLE001
        return {"enabled": True, "status": "unreachable", "error": type(error).__name__}
    return {"enabled": True, **body}


@pair_page_router.get("/wa/{token}/qr")
def pair_page_qr(token: str) -> Response:
    _pair_ok(token)
    if not settings.whatsapp_bridge_key:
        raise HTTPException(status_code=409, detail="الجسر مش متظبط.")
    try:
        response = httpx.get(_bridge() + "/qr", headers=_headers(), timeout=BRIDGE_TIMEOUT)
    except Exception as error:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="الجسر مش راد.") from error
    if response.status_code != 200:
        raise HTTPException(status_code=404, detail="مفيش QR دلوقتي.")
    return Response(content=response.content, media_type="image/png")


@pair_page_router.post("/wa/{token}/pair")
def pair_page_pair(token: str, phone: str = "") -> dict[str, Any]:
    """A fresh pairing code, asked for from the page itself."""
    _pair_ok(token)
    number = "".join(ch for ch in (phone or settings.whatsapp_pair_phone or "") if ch.isdigit())
    if len(number) < 8:
        return {"error": "الرقم مش متظبط."}
    if not settings.whatsapp_bridge_key:
        return {"error": "الجسر مش متظبط."}
    try:
        response = httpx.post(
            _bridge() + "/pair",
            headers=_headers(),
            json={"phone": number},
            timeout=BRIDGE_TIMEOUT + 20,
        )
        return response.json()
    except Exception as error:  # noqa: BLE001
        return {"error": type(error).__name__}

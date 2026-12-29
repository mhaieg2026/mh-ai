import base64
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

from .ai import AIError, active_provider, generate_reply, provider_chain, stream_reply
from .auth import require_quota
from .auth import router as auth_router
from .db import get_engine, get_session, init_db
from sqlalchemy.orm import Session as OrmSession
from .config import settings
from . import conversations
from .files import router as files_router
from .images import router as images_router
from .search import router as search_router
from .tasks_api import router as tasks_router
from .conversations import router as conversations_router
from .accounts import router as accounts_router
from .study import router as study_router
from .schedules import router as schedules_router
from .video import router as video_router
from .voice import NoSpeechError, VoiceError, synthesize, transcribe, tts_available
from .whatsapp import extract_text_messages, send_text_message, verify_signature

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("mh_ai")

APP_VERSION = "0.4.0"
COMMIT = (
    os.getenv("RENDER_GIT_COMMIT") or os.getenv("GITHUB_SHA") or os.getenv("COMMIT_SHA") or "dev"
)

_db_ready = False


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Create missing tables on boot. A database problem must not take the API
    down: /health keeps answering and says the database is not ready."""
    global _db_ready
    try:
        init_db()
        _db_ready = True
        log.info("database ready")
    except Exception:
        log.exception("database init failed; data endpoints will fail")
    if settings.app_env == "production" and not settings.whatsapp_app_secret:
        log.warning(
            "APP_ENV=production with no WHATSAPP_APP_SECRET: every WhatsApp "
            "webhook will be rejected with 401. Set the secret before going live."
        )
    yield


app = FastAPI(title="MH AI API", version=APP_VERSION, lifespan=lifespan)

@app.middleware("http")
async def _security_headers(request: Request, call_next):
    """Browser hardening on every response: no framing, no MIME sniffing."""
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "img-src 'self' blob: data: https:; "
        "media-src 'self' blob: data:; "
        "connect-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "font-src 'self' data:; "
        "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
    )
    return response


STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# Images (free AI generation + real photos) and web search.
app.include_router(images_router)
app.include_router(search_router)

# Files: read a PDF/Word/picture, summarise it, translate it.
app.include_router(files_router)
# Shorts: script + narration + photos, rendered by GitHub Actions.
app.include_router(video_router)

# Accounts, sessions and daily quotas.
app.include_router(auth_router)

# Tasks: start a task, watch it, answer its approvals.
app.include_router(tasks_router)
app.include_router(conversations_router)
app.include_router(accounts_router)
app.include_router(study_router)
app.include_router(schedules_router)

GREETING = "أهلًا بك في MH AI Assistant ✨"

# Ceilings that keep one request from eating the free tier's memory or quota.
MAX_MESSAGE_CHARS = 8000        # a long question, not a pasted book
MAX_TTS_CHARS = 4000            # the speech layer trims to 1200 anyway
MAX_AUDIO_B64_CHARS = 12 * 1024 * 1024   # ~9 MB of audio once decoded


@app.exception_handler(RequestValidationError)
async def _bad_request(_request: Request, exc: RequestValidationError):
    """A malformed body is the caller's mistake: 400 in Arabic, not raw 422."""
    log.info("validation error: %s", exc.errors()[:2])
    return JSONResponse(
        status_code=400,
        content={"detail": "الطلب ناقص أو مش مظبوط. راجع البيانات وجرّب تاني."},
    )


@app.exception_handler(SQLAlchemyError)
async def _database_unavailable(_request: Request, exc: SQLAlchemyError):
    """A database outage is a 503 with an Arabic message, not a bare 500."""
    log.error("database error: %s", exc.__class__.__name__, exc_info=exc)
    return JSONResponse(
        status_code=503,
        content={"detail": "معلش، قاعدة البيانات مش متاحة دلوقتي. جرّب بعد شوية."},
    )


def _db_status() -> dict:
    """Which engine is configured and whether tables were created on boot."""
    try:
        return {"engine": get_engine().url.get_backend_name(), "ready": _db_ready}
    except Exception:
        log.exception("database engine unavailable")
        return {"engine": "unknown", "ready": False}


@app.get("/health")
async def health():
    """حالة الخدمة وقدراتها — من غير أي مفتاح ولا سرّ، بوليان بس.

    voice_tts is checked against the provider's live model list, so it says
    False when the server cannot actually speak instead of claiming it can.
    """
    chain = provider_chain()
    voice_tts = await tts_available()
    return {
        "status": "ok",
        "service": "MH AI API",
        "version": APP_VERSION,
        "commit": COMMIT[:7],
        "env": settings.app_env,
        "ai": {
            "provider": chain[0] if chain else "none",
            "fallbacks": chain[1:],
            "key_set": bool(settings.gemini_api_key),
        },
        "capabilities": {
            "chat": bool(settings.gemini_api_key),
            "voice_stt": bool(settings.gemini_api_key),
            "voice_tts": voice_tts,
            "files": bool(settings.gemini_api_key),
            "images": True,
            "search": True,
            "video": bool(settings.github_token),
            "whatsapp": bool(
                settings.whatsapp_access_token and settings.whatsapp_phone_number_id
            ),
        },
        "database": _db_status(),
    }


@app.get("/webhooks/whatsapp", response_class=PlainTextResponse)
def verify_whatsapp_webhook(
    hub_mode: str | None = Query(default=None, alias="hub.mode"),
    hub_verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    hub_challenge: str | None = Query(default=None, alias="hub.challenge"),
):
    if hub_mode == "subscribe" and hub_verify_token == settings.whatsapp_verify_token:
        return hub_challenge or ""
    raise HTTPException(status_code=403, detail="Webhook verification failed")


@app.post("/webhooks/whatsapp")
async def receive_whatsapp_webhook(request: Request):
    raw_body = await request.body()
    signature = request.headers.get("X-Hub-Signature-256")
    if not verify_signature(raw_body, signature):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

    messages = extract_text_messages(payload)
    results = []
    for sender, text in messages:
        try:
            reply, provider = await generate_reply(text)
        except AIError as exc:
            log.error("AI reply failed: %s", exc)
            reply, provider = "معلش، حصلت مشكلة مؤقتة في المساعد. جرّب تاني بعد شوية.", "error"

        delivered = False
        if settings.whatsapp_access_token and settings.whatsapp_phone_number_id:
            try:
                await send_text_message(sender, f"{GREETING}\n\n{reply}")
                delivered = True
            except Exception:
                # Do not expose provider errors or secrets to the WhatsApp user.
                log.exception("WhatsApp send failed")
        results.append({"to": sender, "provider": provider, "reply": reply, "sent_to_whatsapp": delivered})

    # In development the replies are echoed back so the flow can be tested without Meta.
    body = {"received": True, "text_messages": len(messages)}
    if settings.app_env != "production":
        body["results"] = results
    return body


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC_DIR / "index.html")


class ChatIn(BaseModel):
    message: str
    history: list[dict[str, str]] | None = None
    conversation_id: str | None = None


@app.post("/api/chat")
async def chat(
    payload: ChatIn,
    user=Depends(require_quota("chat")),
    db: OrmSession = Depends(get_session),
):
    """One chat turn, stored in its conversation.

    The context comes from this conversation's own messages only: a new thread
    never sees another thread's words.
    """
    text = payload.message.strip()
    if not text:
        raise HTTPException(status_code=400, detail="اكتب رسالتك الأول.")
    if len(text) > MAX_MESSAGE_CHARS:
        raise HTTPException(
            status_code=400,
            detail="الرسالة طويلة أوي. قسّمها على رسالتين وأنا أرد عليهم.",
        )
    conversation = None
    if payload.conversation_id:
        conversation = conversations.owned(db, payload.conversation_id, user.id)
    history = conversations.context(db, conversation.id) if conversation else []
    if not history:
        # A thread with no messages yet (or an older client): the browser may
        # still hand over its own tail for this one turn.
        history = _clean_history(payload.history)
    if conversation is None:
        conversation = conversations.create(db, user.id, conversations.make_title(text))
    conversations.add_message(db, conversation.id, "user", text)
    try:
        reply, provider = await generate_reply(text, history)
    except AIError as exc:
        log.error("AI reply failed: %s", exc)
        raise HTTPException(status_code=502, detail="AI provider unavailable") from exc
    conversations.add_message(db, conversation.id, "assistant", reply, provider=provider)
    return {
        "provider": provider,
        "reply": reply,
        "conversation_id": conversation.id,
        "title": conversation.title or conversations.make_title(text),
    }


class ChatStreamIn(BaseModel):
    message: str
    conversation_id: str | None = None


@app.post("/api/chat/stream")
async def chat_stream(payload: ChatStreamIn, user=Depends(require_quota("chat"))):
    """The same turn as /api/chat, written out as it is produced.

    Each event carries a piece of the reply; the last one carries the
    conversation it was stored in. A failure mid-stream ends with an error event
    instead of a broken connection.
    """
    text = (payload.message or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="اكتب رسالتك الأول.")
    if len(text) > MAX_MESSAGE_CHARS:
        raise HTTPException(
            status_code=400, detail="الرسالة طويلة أوي. قسّمها على رسالتين وأنا أرد عليهم."
        )

    from sqlalchemy.orm import Session as OrmSession

    db = OrmSession(get_engine())
    try:
        conversation = None
        if payload.conversation_id:
            conversation = conversations.owned(db, payload.conversation_id, user.id)
        history = conversations.context(db, conversation.id) if conversation else []
        if conversation is None:
            conversation = conversations.create(db, user.id, conversations.make_title(text))
        conversations.add_message(db, conversation.id, "user", text)
        conv_id = conversation.id
        title = conversation.title or conversations.make_title(text)
    finally:
        db.close()

    async def events():
        pieces: list[str] = []
        try:
            async for piece in stream_reply(text, history):
                pieces.append(piece)
                yield "data: " + json.dumps({"delta": piece}, ensure_ascii=False) + "\n\n"
        except Exception as exc:
            log.error("chat stream failed: %s", exc)
            yield "data: " + json.dumps(
                {"error": "الموديل مشغول دلوقتي. جرّب تاني."}, ensure_ascii=False
            ) + "\n\n"
        reply = "".join(pieces).strip()
        if reply:
            store = OrmSession(get_engine())
            try:
                conversations.add_message(store, conv_id, "assistant", reply, provider="gemini")
            except Exception:
                log.exception("could not store the streamed reply")
            finally:
                store.close()
        yield "data: " + json.dumps(
            {"done": True, "conversation_id": conv_id, "title": title}, ensure_ascii=False
        ) + "\n\n"

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _clean_history(history: list[dict[str, str]] | None) -> list[dict[str, str]]:
    return [
        {"role": m["role"], "content": m["content"]}
        for m in (history or [])
        if m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str)
    ][-10:]


class VoiceIn(BaseModel):
    audio_b64: str
    mime: str = "audio/wav"
    history: list[dict[str, str]] | None = None
    speak: bool = True
    voice: str | None = None


@app.post("/api/voice")
async def voice_turn(payload: VoiceIn, _user=Depends(require_quota("chat"))):
    """One round trip: user's recording -> transcript -> reply -> spoken reply."""
    if len(payload.audio_b64) > MAX_AUDIO_B64_CHARS:
        raise HTTPException(
            status_code=413,
            detail="التسجيل طويل أوي. سجّل ٣٠ ثانية بالكتير.",
        )
    try:
        audio = base64.b64decode(payload.audio_b64, validate=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="audio_b64 is not valid base64") from exc
    if len(audio) < 2000:
        raise HTTPException(status_code=400, detail="معلش، التسجيل قصير أوي. دوس على المايك واتكلم تاني.")

    try:
        transcript = (await transcribe(audio, payload.mime or "audio/wav")).strip()
    except NoSpeechError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except VoiceError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if not transcript or transcript.replace(".", "").strip() in ("غير واضح", "مش واضح"):
        raise HTTPException(status_code=422, detail="معلش، مش سامعك كويس. جرّب تسجّل تاني بصوت أوضح.")

    try:
        reply, provider = await generate_reply(transcript, _clean_history(payload.history))
    except AIError as exc:
        log.error("AI reply failed (voice): %s", exc)
        raise HTTPException(status_code=502, detail="AI provider unavailable") from exc

    audio_out = None
    voice_name = None
    if payload.speak:
        try:
            audio_bytes, voice_name, audio_mime = await synthesize(reply, payload.voice)
            audio_out = base64.b64encode(audio_bytes).decode()
        except VoiceError as exc:
            # Text still goes back, so the app shows the reply without sound.
            log.warning("TTS failed for /api/voice: %s", exc)

    return {
        "transcript": transcript,
        "reply": reply,
        "provider": provider,
        "audio_b64": audio_out,
        "audio_mime": audio_mime if audio_out else None,
        "voice": voice_name,
    }


class TTSIn(BaseModel):
    text: str
    voice: str | None = None


@app.post("/api/tts")
async def text_to_speech(payload: TTSIn, _user=Depends(require_quota("tts"))):
    """Read any text aloud (used by the speaker button on a reply)."""
    if not payload.text.strip():
        raise HTTPException(status_code=400, detail="اكتب النص اللي عايز أقراه الأول.")
    if len(payload.text) > MAX_TTS_CHARS:
        raise HTTPException(
            status_code=400,
            detail="النص طويل أوي على الصوت. قسّمه على أجزاء.",
        )
    try:
        audio_bytes, _, audio_mime = await synthesize(payload.text, payload.voice)
    except VoiceError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return Response(
        content=audio_bytes,
        media_type=audio_mime,
        headers={"Cache-Control": "no-store", "Content-Length": str(len(audio_bytes))},
    )

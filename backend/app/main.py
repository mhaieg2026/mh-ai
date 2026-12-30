import asyncio
import base64
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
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
from .auth import QuotaExceeded, require_quota, spend_quota_for, user_for_token
from .auth import router as auth_router
from .db import get_engine, get_session, init_db
from sqlalchemy.orm import Session as OrmSession
from .config import settings
from . import conversations, personas
from . import charts, documents, media
from .artifacts import public as artifact_public, save as save_artifact
from .artifacts import router as artifacts_router
from . import worker as task_worker
from .files import router as files_router
from .transcripts import router as transcripts_router
from .images import router as images_router
from .search import router as search_router
from .tasks_api import router as tasks_router
from .push_api import router as push_router
from .whatsapp_bridge import pair_page_router, router as whatsapp_bridge_router
from .conversations import router as conversations_router
from .personas import router as personas_router
from .accounts import router as accounts_router
from .study import router as study_router
from .grading import router as grading_router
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
    down: /health keeps answering and says the database is not ready.

    The task worker starts here too: from that moment a queued task runs even
    with no page open, and a task left behind by a previous process is picked
    up on its first pass.
    """
    global _db_ready
    try:
        init_db()
        _db_ready = True
        log.info("database ready")
        task_worker.start()
    except Exception:
        log.exception("database init failed; data endpoints will fail")
    if settings.app_env == "production" and not settings.whatsapp_app_secret:
        log.warning(
            "APP_ENV=production with no WHATSAPP_APP_SECRET: every WhatsApp "
            "webhook will be rejected with 401. Set the secret before going live."
        )
    try:
        yield
    finally:
        task_worker.stop()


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
# A recording uploaded from the app: transcript, summary and key points, kept
# in the conversation as an artifact.
app.include_router(transcripts_router)
# Every file the chat makes (picture, voice, video): kept with the conversation
# and downloadable from /api/artifacts/{id}/file.
app.include_router(artifacts_router)
# Shorts: script + narration + photos, rendered by GitHub Actions.
app.include_router(video_router)

# Accounts, sessions and daily quotas.
app.include_router(auth_router)

# Tasks: start a task, watch it, answer its approvals.
app.include_router(tasks_router)
# Notifications: the push key, subscriptions, and a test send.
app.include_router(push_router)
app.include_router(whatsapp_bridge_router)
app.include_router(pair_page_router)
app.include_router(conversations_router)
# الشخصيات: القايمة اللي المستخدم بيختار منها نبرة الرد.
app.include_router(personas_router)
app.include_router(accounts_router)
app.include_router(study_router)
# تصحيح الإجابات: صورة ورقة الإجابة أو إجابات مكتوبة -> تقرير بالدرجة والأخطاء.
app.include_router(grading_router)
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


def _push_available() -> bool:
    """True only when this server can really send a browser notification."""
    try:
        from . import push

        return push.available()
    except Exception:
        return False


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
            # Word and PowerPoint are built on the server itself: free wheels,
            # no key, nothing to configure.
            "documents": True,
            "whatsapp": bool(
                settings.whatsapp_access_token and settings.whatsapp_phone_number_id
            ),
            # A task keeps running after the page is closed: the worker thread
            # inside this service is what does it.
            "background_tasks": bool(settings.worker_enabled),
            "push": _push_available(),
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
    persona: str | None = None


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
    chosen = conversations.choose_persona(db, conversation, payload.persona)
    if conversation is None:
        conversation = conversations.create(
            db, user.id, conversations.make_title(text), chosen
        )
    conversations.add_message(db, conversation.id, "user", text)
    # A picture, a voice, a short video, a Word document or a deck asked for in
    # words: made here, saved with this conversation, and drawn by the app from
    # the artifact it gets back. Anything else is ordinary talk and goes to the
    # model. The document check comes first: "اعمل مستند فيه صورة" is a file,
    # not a picture.
    document_request = documents.detect(text)
    media_request = None if document_request else media.detect(text)
    if document_request is not None or media_request is not None:
        if document_request is not None:
            reply, artifact = await documents.handle(
                user.id, conversation.id, document_request, history
            )
            provider = "document"
        else:
            reply, artifact = await media.handle(
                user.id, conversation.id, media_request, history
            )
            provider = "media"
        conversations.add_message(
            db,
            conversation.id,
            "assistant",
            reply,
            provider=provider,
            meta={"artifact": artifact} if artifact else None,
        )
        return {
            "provider": provider,
            "reply": reply,
            "artifact": artifact,
            "conversation_id": conversation.id,
            "persona": conversations.persona_of(conversation),
            "title": conversation.title or conversations.make_title(text),
        }
    try:
        reply, provider = await generate_reply(
            text, history, system=personas.system_prompt(chosen)
        )
    except AIError as exc:
        log.error("AI reply failed: %s", exc)
        raise HTTPException(status_code=502, detail="AI provider unavailable") from exc
    conversations.add_message(db, conversation.id, "assistant", reply, provider=provider)
    return {
        "provider": provider,
        "reply": reply,
        "conversation_id": conversation.id,
        "persona": conversations.persona_of(conversation),
        "title": conversation.title or conversations.make_title(text),
    }


class ChatStreamIn(BaseModel):
    message: str
    conversation_id: str | None = None
    persona: str | None = None
    # The browser sends its own tail so the model can start before the database
    # has answered anything. The server still owns the stored thread: this only
    # decides what the model reads.
    history: list[dict[str, str]] | None = None


class _TurnRefused(Exception):
    """A turn the server will not run: no session, no quota, no such thread."""

    def __init__(self, status: int, detail: str):
        self.status = status
        self.detail = detail
        super().__init__(detail)


def _sse(payload: dict) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def _authenticate(token: str) -> str:
    """The user id behind a bearer token, or _TurnRefused. One small query."""
    db = OrmSession(get_engine())
    try:
        user = user_for_token(db, token)
        if user is None:
            raise _TurnRefused(401, "الجلسة مش صالحة. سجّل الدخول تاني.")
        if (user.status or "active") != "active":
            raise _TurnRefused(403, "الحساب ده موقوف دلوقتي. كلم الإدارة.")
        return user.id
    finally:
        db.close()


def _begin_turn(
    user_id: str,
    text: str,
    conversation_id: str | None,
    need_history: bool = True,
    persona: str | None = None,
) -> dict:
    """Quota, the conversation, and the user's message. Runs beside the model.

    Every statement here is a round trip to a database that answers in hundreds
    of milliseconds, so none of it is allowed to hold up the first token.
    """
    db = OrmSession(get_engine())
    try:
        try:
            spend_quota_for(db, user_id, "chat")
        except QuotaExceeded as exc:
            busy = "مشغولة" in str(exc)
            raise _TurnRefused(503 if busy else 429, str(exc)) from exc
        conversation = None
        if conversation_id:
            try:
                conversation = conversations.owned(db, conversation_id, user_id)
            except HTTPException as exc:
                raise _TurnRefused(exc.status_code, str(exc.detail)) from exc
        # When the browser sent its own tail there is nothing to read back.
        history = (
            conversations.context(db, conversation.id)
            if conversation is not None and need_history
            else []
        )
        chosen = conversations.choose_persona(db, conversation, persona)
        if conversation is None:
            conversation = conversations.create(
                db, user_id, conversations.make_title(text), chosen
            )
        conversations.add_message(db, conversation.id, "user", text)
        return {
            "conversation_id": conversation.id,
            "title": conversation.title or conversations.make_title(text),
            "history": history,
            "persona": conversations.persona_of(conversation),
        }
    finally:
        db.close()


def _store_reply(conversation_id: str, reply: str, meta: dict | None = None,
                 provider: str | None = None) -> None:
    """Save the finished answer in its thread. A failure here must not lose it."""
    db = OrmSession(get_engine())
    try:
        conversations.add_message(
            db,
            conversation_id,
            "assistant",
            reply,
            provider=provider or active_provider(),
            meta=meta,
        )
    except Exception:
        log.exception("could not store the streamed reply")
    finally:
        db.close()


@app.post("/api/chat/stream")
async def chat_stream(payload: ChatStreamIn, authorization: str | None = Header(default=None)):
    """The same turn as /api/chat, written out as it is produced.

    The stream opens before any work happens, the session is checked in one
    small query, and from then on the model and the bookkeeping run at the same
    time: the first word no longer waits for the conversation to be written.
    """
    text = (payload.message or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="اكتب رسالتك الأول.")
    if len(text) > MAX_MESSAGE_CHARS:
        raise HTTPException(
            status_code=400, detail="الرسالة طويلة أوي. قسّمها على رسالتين وأنا أرد عليهم."
        )
    token = ""
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(
            status_code=401,
            detail="الجلسة مش صالحة. سجّل الدخول تاني.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    browser_history = _clean_history(payload.history)

    async def events():
        # The first byte leaves now: the browser paints its typing row on it, and
        # no proxy can sit on a response that has already started.
        yield ": open\n\n"
        # The persona decides the voice before the model starts: the first token
        # should not wait for the bookkeeping to say which one it is.
        persona_id = personas.get(payload.persona).id
        try:
            user_id = await asyncio.to_thread(_authenticate, token)
        except _TurnRefused as exc:
            yield _sse({"error": exc.detail, "status": exc.status})
            return
        except Exception:
            log.exception("chat stream: session check failed")
            yield _sse({"error": "مش قادر أقرا الجلسة دلوقتي. جرّب تاني.", "status": 503})
            return

        turn_task = asyncio.create_task(
            asyncio.to_thread(
                _begin_turn,
                user_id,
                text,
                payload.conversation_id,
                not browser_history,
                payload.persona,
            )
        )
        # A picture, a voice, a short video, a Word document or a deck: made
        # here and sent back in one piece, then kept with the thread like any
        # other answer.
        document_request = documents.detect(text)
        media_request = None if document_request else media.detect(text)
        if document_request is not None or media_request is not None:
            try:
                turn = await turn_task
            except _TurnRefused as exc:
                yield _sse({"error": exc.detail, "status": exc.status})
                return
            except Exception:
                log.exception("chat stream: the media turn could not start")
                yield _sse({"error": "مش قادر أجهّز الطلب دلوقتي. جرّب تاني."})
                return
            try:
                if document_request is not None:
                    reply, artifact = await documents.handle(
                        user_id,
                        turn["conversation_id"],
                        document_request,
                        browser_history or turn["history"],
                    )
                else:
                    reply, artifact = await media.handle(
                        user_id,
                        turn["conversation_id"],
                        media_request,
                        browser_history or turn["history"],
                    )
            except Exception as exc:
                log.error("media turn failed: %s", exc)
                yield _sse({"error": "معلش، مش قادر أطلع ده دلوقتي. جرّب تاني."})
                return
            await asyncio.to_thread(
                _store_reply,
                turn["conversation_id"],
                reply,
                {"artifact": artifact} if artifact else None,
                "document" if document_request is not None else "media",
            )
            yield _sse({"delta": reply})
            if artifact:
                yield _sse({"artifact": artifact})
            yield _sse({
                "done": True,
                "conversation_id": turn["conversation_id"],
                "title": turn["title"],
                "persona": turn.get("persona") or persona_id,
            })
            return
        turn: dict | None = None
        pieces: list[str] = []
        try:
            if browser_history or not payload.conversation_id:
                # A new thread has no history to wait for, and a thread the
                # browser already has in memory does not need the server's copy:
                # either way the model starts now, beside the bookkeeping.
                source = stream_reply(
                    text, browser_history, system=personas.system_prompt(persona_id)
                )
            else:
                turn = await turn_task
                persona_id = turn.get("persona") or persona_id
                source = stream_reply(
                    text, turn["history"], system=personas.system_prompt(persona_id)
                )
            async for piece in source:
                if turn is None and turn_task.done():
                    if turn_task.exception() is not None:
                        break  # the ceiling was reached: stop before spending more
                pieces.append(piece)
                yield _sse({"delta": piece})
        except _TurnRefused as exc:
            yield _sse({"error": exc.detail, "status": exc.status})
            return
        except Exception as exc:
            log.error("chat stream failed: %s", exc)
            yield _sse({"error": "الموديل مشغول دلوقتي. جرّب تاني."})
            return

        if turn is None:
            try:
                turn = await turn_task
            except _TurnRefused as exc:
                yield _sse({"error": exc.detail, "status": exc.status})
                return
            except Exception:
                log.exception("chat stream: could not record the turn")
                yield _sse({"error": "مش قادر أحفظ الرسالة دلوقتي. جرّب تاني."})
                return

        reply = "".join(pieces).strip()
        if reply:
            await asyncio.to_thread(_store_reply, turn["conversation_id"], reply)
        yield _sse(
            {
                "done": True,
                "conversation_id": turn["conversation_id"],
                "title": turn["title"],
                "persona": turn.get("persona") or persona_id,
            }
        )

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/chart")
async def chart_turn(
    file: UploadFile | None = File(None),
    text: str | None = Form(None),
    title: str | None = Form(None),
    conversation_id: str | None = Form(None),
    user=Depends(require_quota("file")),
    db: OrmSession = Depends(get_session),
):
    """A CSV/Excel upload (or numbers in the request) -> the analysis and a chart.

    The drawing happens on this machine with matplotlib, so no provider is
    called and nothing is paid. The upload is read and dropped: only the
    picture is kept, as an artifact the app draws like any other.
    """
    data = await file.read() if file is not None else None
    data = data or None
    if data is None and not (text or "").strip():
        raise HTTPException(
            status_code=400,
            detail="ارفع ملف CSV أو Excel، أو ابعت الأرقام في الطلب.",
        )
    if data is not None and len(data) > charts.MAX_BYTES:
        raise HTTPException(status_code=413, detail="الملف كبير أوي. خليه أقل من 6 ميجا.")
    if conversation_id:
        conversations.owned(db, conversation_id, user.id)
    try:
        table, analysis, png = await asyncio.to_thread(
            charts.build,
            text=text or "",
            data=data,
            filename=(file.filename if file is not None else "") or "",
            title=(title or "").strip(),
        )
    except charts.ChartError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    width, height = charts.png_size(png)
    name = table.title or "تحليل الأرقام"
    row = save_artifact(
        db,
        user_id=user.id,
        conversation_id=conversation_id or None,
        kind="image",
        mime="image/png",
        data=png,
        provider="matplotlib",
        meta={
            "prompt": f"رسم بياني — {name}",
            "title": name,
            "chart": analysis["chart"],
            "points": analysis["count"],
            "width": width,
            "height": height,
        },
    )
    return {
        "reply": charts.summary(table, analysis),
        "artifact": artifact_public(row),
        "analysis": analysis,
    }


def _clean_history(history: list[dict[str, str]] | None) -> list[dict[str, str]]:
    return [
        {"role": m["role"], "content": m["content"]}
        for m in (history or [])
        if m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str)
    ][-10:]


class VoiceIn(BaseModel):
    persona: str | None = None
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
        reply, provider = await generate_reply(
            transcript,
            _clean_history(payload.history),
            system=personas.system_prompt(payload.persona),
        )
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
        "persona": personas.get(payload.persona).id,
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

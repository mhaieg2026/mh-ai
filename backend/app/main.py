import base64
import logging
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .ai import AIError, active_provider, generate_reply
from .config import settings
from .files import router as files_router
from .images import router as images_router
from .search import router as search_router
from .video import router as video_router
from .voice import VoiceError, synthesize, transcribe
from .whatsapp import extract_text_messages, send_text_message, verify_signature

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("mh_ai")

app = FastAPI(title="MH AI API", version="0.3.0")

STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# Images (free AI generation + real photos) and web search.
app.include_router(images_router)
app.include_router(search_router)

# Files: read a PDF/Word/picture, summarise it, translate it.
app.include_router(files_router)
# Shorts: script + narration + photos, rendered by GitHub Actions.
app.include_router(video_router)

GREETING = "أهلًا بك في MH AI Assistant ✨"


@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": "MH AI API",
        "version": "0.3.0",
        "ai_provider": active_provider(),
        "voice": {"stt": True, "tts": True},
        "video": {"enabled": bool(settings.github_token), "voice": settings.video_voice},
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


@app.post("/api/chat")
async def chat(payload: ChatIn):
    """Chat endpoint used by the app (and by local tests). No Meta needed."""
    text = payload.message.strip()
    if not text:
        raise HTTPException(status_code=400, detail="message is required")
    history = [
        {"role": m["role"], "content": m["content"]}
        for m in (payload.history or [])
        if m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str)
    ][-10:]
    try:
        reply, provider = await generate_reply(text, history)
    except AIError as exc:
        log.error("AI reply failed: %s", exc)
        raise HTTPException(status_code=502, detail="AI provider unavailable") from exc
    return {"provider": provider, "reply": reply}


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
async def voice_turn(payload: VoiceIn):
    """One round trip: user's recording -> transcript -> reply -> spoken reply."""
    try:
        audio = base64.b64decode(payload.audio_b64, validate=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="audio_b64 is not valid base64") from exc
    if len(audio) < 2000:
        raise HTTPException(status_code=400, detail="معلش، التسجيل قصير أوي. دوس على المايك واتكلم تاني.")

    try:
        transcript = (await transcribe(audio, payload.mime or "audio/wav")).strip()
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
async def text_to_speech(payload: TTSIn):
    """Read any text aloud (used by the speaker button on a reply)."""
    if not payload.text.strip():
        raise HTTPException(status_code=400, detail="text is required")
    try:
        audio_bytes, _, audio_mime = await synthesize(payload.text, payload.voice)
    except VoiceError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return Response(
        content=audio_bytes,
        media_type=audio_mime,
        headers={"Cache-Control": "no-store", "Content-Length": str(len(audio_bytes))},
    )

import logging
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .ai import AIError, active_provider, generate_reply
from .config import settings
from .whatsapp import extract_text_messages, send_text_message, verify_signature

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("mh_ai")

app = FastAPI(title="MH AI API", version="0.2.0")

STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

GREETING = "أهلًا بك في MH AI Assistant ✨"


@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": "MH AI API",
        "version": "0.2.0",
        "ai_provider": active_provider(),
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

"""Voice layer for MH AI: Egyptian-Arabic text-to-speech and speech-to-text.

Both directions use the same free Gemini API key as the chat (app/ai.py), so
there is no extra account, card or subscription. The browser never talks to
Google directly; audio is produced and consumed on the server.

TTS  gemini-2.5-flash-preview-tts -> raw PCM 24 kHz 16-bit mono, wrapped here
     into a WAV container the app can play directly.
STT  the same Gemini models used for chat, with the audio as an inline part.

Everything degrades to a clear error instead of hanging: VoiceError carries a
short Egyptian-Arabic message the app can show as-is.
"""

from __future__ import annotations

import base64
import io
import logging
import re
import wave

import httpx

from .ai import PROVIDERS
from .config import settings

log = logging.getLogger("mh_ai.voice")

# Model names drift and preview models get retired, so the list is discovered
# from the API at runtime; these are the ones preferred when they exist.
TTS_MODEL_HINTS = (
    "gemini-3.8-flash-tts",
    "gemini-3.8-flash-lite-tts",
    "gemini-3.1-flash-tts-preview",
    "gemini-2.5-flash-preview-tts",
    "gemini-2.5-pro-preview-tts",
)
TTS_MODELS = TTS_MODEL_HINTS
TTS_VOICES = ("Achird", "Kore", "Puck", "Charon", "Aoede", "Fenrir", "Leda", "Orus", "Zephyr")
DEFAULT_VOICE = "Achird"   # picked by Mohamed from samples (Dec 28, 2026)
# Fallback only, used when Gemini TTS fails: Microsoft's Egyptian voices.
EDGE_FALLBACK_VOICE = "ar-EG-ShakirNeural"

# Style hint: the model otherwise drifts into MSA even when the text is Egyptian.
TTS_STYLE = (
    "اتكلم بالعامية المصرية، بنبرة طبيعية ودافية زي حد بيتكلم مع صاحبه، "
    "من غير فصحى ولا نبرة روبوت. اقرأ النص ده بالظبط: "
)

STT_PROMPT = (
    "فرّغ الكلام اللي في الملف الصوتي ده بالحرف، بالعربي المصري، من غير أي تعليق "
    "أو شرح. لو الكلام مش مسموع قول: غير واضح. اكتب النص بس."
)

MAX_TTS_CHARS = 1200
MAX_AUDIO_BYTES = 8 * 1024 * 1024


class VoiceError(RuntimeError):
    """Raised with a message that is safe to show to the app user."""


def clean_for_speech(text: str) -> str:
    """Drop markdown and emoji so the model reads words, not symbols."""
    t = re.sub(r"```.*?```", " ", text, flags=re.S)
    t = re.sub(r"[*_#>`~|]", " ", t)
    t = re.sub(r"\[(.*?)\]\((.*?)\)", r"\1", t)
    t = re.sub(r"https?://\S+", " ", t)
    t = re.sub(
        "[" "\U0001F300-\U0001FAFF" "\U00002600-\U000027BF" "\U0001F1E6-\U0001F1FF" "\uFE0F\u200d" "]",
        " ",
        t,
    )
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n{2,}", "\n", t)
    return t.strip()[:MAX_TTS_CHARS]


def _pcm_to_wav(pcm: bytes, rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def _gemini_models() -> list[str]:
    gem = PROVIDERS["gemini"]
    models = [gem.default_model, *gem.fallback_models]
    if settings.ai_model:
        models.insert(0, settings.ai_model)
    out: list[str] = []
    for m in models:
        if m and m not in out:
            out.append(m)
    return out


_tts_models_cache: list[str] | None = None


async def _tts_models(client: httpx.AsyncClient) -> list[str]:
    """TTS model ids this key can actually use, best first (cached)."""
    global _tts_models_cache
    if _tts_models_cache:
        return _tts_models_cache
    found: list[str] = []
    try:
        r = await client.get(
            f"{PROVIDERS['gemini'].base_url}/models",
            params={"pageSize": 200},
            headers={"x-goog-api-key": settings.gemini_api_key},
        )
        if r.status_code == 200:
            for item in r.json().get("models", []):
                mid = str(item.get("name", "")).split("/")[-1]
                if "tts" in mid.lower():
                    found.append(mid)
    except Exception as exc:  # network hiccup: fall back to the hints
        log.info("TTS model discovery failed: %s", exc)
    ordered = [m for m in TTS_MODEL_HINTS if m in found]
    ordered += [m for m in found if m not in ordered]
    ordered += [m for m in TTS_MODEL_HINTS if m not in ordered]
    _tts_models_cache = ordered
    log.info("TTS models: %s", ", ".join(ordered))
    return ordered


async def _edge_tts(text: str) -> bytes | None:
    """Free fallback: Microsoft's ar-EG neural voice, no key needed."""
    try:
        import edge_tts  # optional dependency
    except ImportError:
        return None
    try:
        comm = edge_tts.Communicate(text, EDGE_FALLBACK_VOICE)
        buf = io.BytesIO()
        async for chunk in comm.stream():
            if chunk.get("type") == "audio":
                buf.write(chunk["data"])
        data = buf.getvalue()
        return data if len(data) > 2000 else None
    except Exception as exc:
        log.warning("edge-tts fallback failed: %s", exc)
        return None


async def synthesize(text: str, voice: str | None = None) -> tuple[bytes, str, str]:
    """Return (audio_bytes, voice_name, mime_type)."""
    key = settings.gemini_api_key
    spoken = clean_for_speech(text)
    if not spoken:
        raise VoiceError("مفيش كلام أقدر أقراه.")

    if not key:
        mp3 = await _edge_tts(spoken)
        if mp3:
            return mp3, f"edge:{EDGE_FALLBACK_VOICE}", "audio/mpeg"
        raise VoiceError("الصوت مش متاح دلوقتي: مفتاح Gemini مش مضبوط على السيرفر.")
    name = voice if voice in TTS_VOICES else DEFAULT_VOICE
    body = {
        "contents": [{"parts": [{"text": TTS_STYLE + spoken}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": name}}},
        },
    }
    headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
    errors: list[str] = []
    async with httpx.AsyncClient(timeout=max(settings.ai_timeout_seconds, 60)) as client:
        for model in await _tts_models(client):
            try:
                r = await client.post(
                    f"{PROVIDERS['gemini'].base_url}/models/{model}:generateContent",
                    headers=headers,
                    json=body,
                )
            except Exception as exc:  # network / timeout
                errors.append(f"{model}: {exc}")
                continue
            if r.status_code == 200:
                data = r.json()
                try:
                    parts = data["candidates"][0]["content"]["parts"]
                    inline = next(p["inlineData"]["data"] for p in parts if "inlineData" in p)
                except (KeyError, IndexError, StopIteration):
                    errors.append(f"{model}: no audio in response")
                    continue
                pcm = base64.b64decode(inline)
                if not pcm:
                    errors.append(f"{model}: empty audio")
                    continue
                return _pcm_to_wav(pcm), name, "audio/wav"
            if r.status_code in (401, 403):
                raise VoiceError("الصوت مش متاح دلوقتي: مفتاح Gemini مرفوض.")
            errors.append(f"{model}: {r.status_code} {r.text[:120]}")
    log.warning("Gemini TTS failed: %s", " | ".join(errors))
    mp3 = await _edge_tts(spoken)
    if mp3:
        return mp3, f"edge:{EDGE_FALLBACK_VOICE}", "audio/mpeg"
    raise VoiceError("معلش، الصوت مش راضي يتولد دلوقتي. جرّب تاني بعد شوية.")


async def transcribe(audio: bytes, mime: str = "audio/wav") -> str:
    """Return the transcript of a short recording (Egyptian Arabic)."""
    key = settings.gemini_api_key
    if not key:
        raise VoiceError("التفريغ مش متاح دلوقتي: مفتاح Gemini مش مضبوط على السيرفر.")
    if not audio:
        raise VoiceError("مفيش صوت وصلني.")
    if len(audio) > MAX_AUDIO_BYTES:
        raise VoiceError("التسجيل طويل أوي. سجّل ٣٠ ثانية بالكتير.")

    body = {
        "contents": [
            {
                "parts": [
                    {"text": STT_PROMPT},
                    {"inline_data": {"mime_type": mime, "data": base64.b64encode(audio).decode()}},
                ]
            }
        ],
        "generationConfig": {"temperature": 0, "maxOutputTokens": 400},
    }
    headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
    errors: list[str] = []
    async with httpx.AsyncClient(timeout=max(settings.ai_timeout_seconds, 60)) as client:
        for model in _gemini_models():
            try:
                r = await client.post(
                    f"{PROVIDERS['gemini'].base_url}/models/{model}:generateContent",
                    headers=headers,
                    json=body,
                )
            except Exception as exc:
                errors.append(f"{model}: {exc}")
                continue
            if r.status_code == 200:
                data = r.json()
                try:
                    text = "".join(
                        p.get("text", "") for p in data["candidates"][0]["content"]["parts"]
                    ).strip()
                except (KeyError, IndexError):
                    errors.append(f"{model}: unexpected response")
                    continue
                if text:
                    return text
                errors.append(f"{model}: empty transcript")
                continue
            if r.status_code in (401, 403):
                raise VoiceError("التفريغ مش متاح دلوقتي: مفتاح Gemini مرفوض.")
            errors.append(f"{model}: {r.status_code} {r.text[:120]}")
    log.warning("STT failed: %s", " | ".join(errors))
    raise VoiceError("معلش، مش قادر أسمع التسجيل ده. جرّب تسجّل تاني.")

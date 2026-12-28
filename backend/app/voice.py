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
import json
import logging
import re
import time
import wave

import httpx

from .ai import PROVIDERS
from .config import settings

log = logging.getLogger("mh_ai.voice")

TTS_MODELS = ("gemini-2.5-flash-preview-tts", "gemini-2.5-pro-preview-tts")
TTS_VOICES = ("Achird", "Kore", "Puck", "Charon", "Aoede", "Fenrir", "Leda", "Orus", "Zephyr")
DEFAULT_VOICE = "Achird"   # picked by Mohamed from samples (Dec 28, 2026)

# Style hint: the model otherwise drifts into MSA even when the text is Egyptian.
TTS_STYLE = (
    "اتكلم بالعامية المصرية، بنبرة طبيعية ودافية زي حد بيتكلم مع صاحبه، "
    "من غير فصحى ولا نبرة روبوت. اقرأ النص ده بالظبط: "
)

STT_PROMPT = (
    "فرّغ الكلام اللي في الملف الصوتي ده بالحرف، بالعربي المصري. "
    "لو الملف فيه سكوت أو ضوضاء أو مفيش كلام مفهوم، متخترعش أي جملة. "
    "رد بـJSON بس بالشكل ده: {\"speech\": true, \"transcript\": \"النص هنا\"} "
    "أو {\"speech\": false, \"transcript\": \"\"} لو مفيش كلام."
)

# جمل بيعملها الموديل من دماغه على السكوت أو الضوضاء، ومش كلام المستخدم.
HALLUCINATIONS = (
    "يرجى رفع الملف",
    "رفع الملف الصوتي",
    "الملف الصوتي",
    "شكرا لاستماعك",
    "شكرًا لاستماعك",
    "لا يوجد صوت",
    "لم يتم تقديم",
    "من فضلك قدم",
    "اتفضل",
    "أهلاً بك. يرجى",
    "مرحبا بك",
    "الرجاء تقديم",
    "transcript",
    "subtitle",
    "caption",
)

# A recording quieter than this is silence, not speech: 16-bit PCM peak.
SILENCE_PEAK = 350
SILENCE_RMS = 60

MAX_TTS_CHARS = 1200
MAX_AUDIO_BYTES = 8 * 1024 * 1024


class VoiceError(RuntimeError):
    """Raised with a message that is safe to show to the app user."""


class NoSpeechError(VoiceError):
    """The recording was silence, noise, or a made-up transcript: nothing to answer."""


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


def wav_levels(audio: bytes) -> tuple[float, int] | None:
    """(seconds, peak) for a WAV recording, or None when it is not WAV.

    The app sends 16 kHz mono WAV, so the levels are read straight from the
    samples: a recording with almost no signal is silence, and silence must never
    become a transcript.
    """
    try:
        with wave.open(io.BytesIO(audio), "rb") as w:
            frames = w.getnframes()
            rate = w.getframerate() or 1
            width = w.getsampwidth()
            channels = w.getnchannels() or 1
            raw = w.readframes(frames)
    except Exception:
        return None
    if not raw or width != 2:
        return None
    samples = memoryview(raw).cast("h")
    peak = max((abs(x) for x in samples), default=0)
    seconds = frames / rate
    return seconds, int(peak)


def looks_invented(text: str) -> bool:
    """A transcript that talks about the file instead of the user's speech."""
    low = text.strip().lower()
    if len(low) < 2:
        return True
    return any(bad in low for bad in HALLUCINATIONS)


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


_tts_models_cache: tuple[float, list[str]] | None = None
TTS_MODEL_CACHE_SECONDS = 3600


async def available_tts_models(force: bool = False) -> list[str]:
    """Model ids that can actually speak, read from the live model list.

    Gemini retires model names without notice; hard-coding them is how /health
    ends up claiming a voice that no longer exists. The list is cached for an
    hour, and an empty answer means this key cannot speak at all.
    """
    global _tts_models_cache
    now = time.monotonic()
    if not force and _tts_models_cache and now - _tts_models_cache[0] < TTS_MODEL_CACHE_SECONDS:
        return _tts_models_cache[1]
    key = settings.gemini_api_key
    if not key:
        return []
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            res = await client.get(
                f"{PROVIDERS['gemini'].base_url}/models",
                params={"key": key, "pageSize": 200},
            )
    except httpx.HTTPError as exc:
        log.warning("model list failed: %s", exc)
        return _tts_models_cache[1] if _tts_models_cache else []
    if res.status_code != 200:
        log.warning("model list HTTP %s: %s", res.status_code, res.text[:160])
        return _tts_models_cache[1] if _tts_models_cache else []
    found: list[str] = []
    for model in res.json().get("models", []) or []:
        name = str(model.get("name", "")).split("/")[-1]
        methods = model.get("supportedGenerationMethods") or []
        if "tts" in name.lower() and "generateContent" in methods:
            found.append(name)
    _tts_models_cache = (now, found)
    log.info("TTS models available: %s", found or "none")
    return found


async def tts_available() -> bool:
    """True only when this server can really speak right now."""
    if not settings.gemini_api_key:
        return False
    return bool(await available_tts_models())


async def synthesize(text: str, voice: str | None = None) -> tuple[bytes, str, str]:
    """Return (audio_bytes, voice_name, mime_type)."""
    key = settings.gemini_api_key
    spoken = clean_for_speech(text)
    if not spoken:
        raise VoiceError("مفيش كلام أقدر أقراه.")

    if not key:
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
    live = await available_tts_models()
    models = [*live, *[m for m in TTS_MODELS if m not in live]]
    async with httpx.AsyncClient(timeout=max(settings.ai_timeout_seconds, 60)) as client:
        for model in models:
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
    # No Microsoft fallback: Mohamed rejected that voice. The app shows the text
    # reply and says quietly that voice is unavailable for now.
    if not live:
        raise VoiceError("الصوت مش متاح دلوقتي على السيرفر — الرد مكتوب قدامك.")
    raise VoiceError("الصوت مش متاح دلوقتي — الرد مكتوب قدامك.")


def _parse_transcript(raw: str) -> tuple[bool, str]:
    """Read the model's JSON answer; a plain-text answer still counts."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(text[start : end + 1])
        except Exception:
            data = None
        if isinstance(data, dict) and "speech" in data:
            transcript = str(data.get("transcript") or "").strip()
            return bool(data.get("speech")) and bool(transcript), transcript
    return bool(text), text


async def transcribe(audio: bytes, mime: str = "audio/wav") -> str:
    """Return the transcript of a short recording (Egyptian Arabic).

    Raises NoSpeechError when there is nothing to transcribe. Silence is caught
    twice: from the WAV levels before any model is asked, and from the answer
    itself, so a model that "hears" words in silence cannot get through.
    """
    if not audio:
        raise VoiceError("مفيش صوت وصلني.")
    if len(audio) > MAX_AUDIO_BYTES:
        raise VoiceError("التسجيل طويل أوي. سجّل ٣٠ ثانية بالكتير.")

    # Silence is decided from the samples, before any key or model is involved.
    levels = wav_levels(audio)
    if levels is not None:
        seconds, peak = levels
        log.info("recording %.1fs, peak %s", seconds, peak)
        if seconds < 0.35 or peak < SILENCE_PEAK:
            raise NoSpeechError("مش سامعك كويس. قرّب من المايك واتكلم تاني.")

    key = settings.gemini_api_key
    if not key:
        raise VoiceError("التفريغ مش متاح دلوقتي: مفتاح Gemini مش مضبوط على السيرفر.")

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
                    speech, transcript = _parse_transcript(text)
                    if not speech or looks_invented(transcript):
                        log.info("transcript rejected as no-speech: %r", text[:120])
                        raise NoSpeechError("مش سامعك كويس. جرّب تسجّل تاني بصوت أوضح.")
                    return transcript
                errors.append(f"{model}: empty transcript")
                continue
            if r.status_code in (401, 403):
                raise VoiceError("التفريغ مش متاح دلوقتي: مفتاح Gemini مرفوض.")
            errors.append(f"{model}: {r.status_code} {r.text[:120]}")
    log.warning("STT failed: %s", " | ".join(errors))
    raise VoiceError("معلش، مش قادر أسمع التسجيل ده. جرّب تسجّل تاني.")

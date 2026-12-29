"""A recording the user uploads: the transcript, a summary and the key points.

The chat already hears a short voice note (/api/voice) and speaks (/api/tts).
This is the other job: a whole file — a lecture, a meeting, a voice note saved
from WhatsApp — uploaded from the app, turned into text, then into a short
summary and a list of points, and kept in the conversation as an artifact so it
survives a reload and downloads from the same row.

Everything runs on the same free Gemini key as the chat (app/ai.py): no extra
account, no card, no identity check. A recording that one request cannot carry
is cut into pieces first. WAV is split right here with the `wave` module, and a
compressed file that is still too big goes up through Gemini's Files API — so a
long file works without ffmpeg, which the free server does not have.

The model is told to keep the Egyptian dialect exactly as it was spoken, and to
answer "no speech" instead of inventing a sentence: a silent or noisy file must
never come back as a made-up paragraph.

Every failure is a short Egyptian-Arabic sentence the app can print as-is
(AudioError), never an exception that ends the request with an English trace.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import re
import wave
from dataclasses import dataclass, field
from typing import Any

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy.orm import Session as OrmSession

from . import artifacts, conversations
from .ai import PROVIDERS
from .auth import require_quota
from .config import settings
from .db import get_session
from .models import User
from .voice import looks_invented, wav_levels

log = logging.getLogger("mh_ai.transcripts")

router = APIRouter(tags=["transcripts"])

# A phone upload, not a podcast archive. 25 MB is ~25 minutes of 128 kbps mp3.
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
# Above this, the audio goes up through the Files API instead of inline: the
# request body is the base64 of the file, which is a third bigger again, and
# Gemini refuses a request over 20 MB.
INLINE_LIMIT = 12 * 1024 * 1024
# Pieces of a WAV: five minutes of speech is a comfortable answer for one call,
# and keeps each request well under both limits.
CHUNK_SECONDS = 300
CHUNK_MAX_BYTES = 8 * 1024 * 1024
# The summary call sees the whole transcript when it fits; a two-hour lecture is
# still inside one Gemini context, so this only guards the very long tail.
SUMMARY_MAX_CHARS = 150_000
# The artifact row keeps the transcript; 8 MB of text is many hours of speech.
MAX_STORED_CHARS = 400_000

# Extension -> the type Gemini is told the audio is. WhatsApp voice notes arrive
# as .ogg/.opus, an iPhone recording as .m4a, an Android one as .3gp or .amr.
AUDIO_TYPES: dict[str, str] = {
    "mp3": "audio/mpeg",
    "mpga": "audio/mpeg",
    "m4a": "audio/mp4",
    "m4b": "audio/mp4",
    "mp4": "audio/mp4",
    "wav": "audio/wav",
    "wave": "audio/wav",
    "ogg": "audio/ogg",
    "oga": "audio/ogg",
    "opus": "audio/ogg",
    "webm": "audio/webm",
    "aac": "audio/aac",
    "flac": "audio/flac",
    "amr": "audio/amr",
    "3gp": "audio/3gpp",
    "aiff": "audio/aiff",
    "aif": "audio/aiff",
}
# A content type the browser sent, when the name has no useful extension.
AUDIO_MIMES: dict[str, str] = {
    "audio/mpeg": "audio/mpeg",
    "audio/mp3": "audio/mpeg",
    "audio/mp4": "audio/mp4",
    "audio/x-m4a": "audio/mp4",
    "audio/m4a": "audio/mp4",
    "audio/wav": "audio/wav",
    "audio/x-wav": "audio/wav",
    "audio/wave": "audio/wav",
    "audio/ogg": "audio/ogg",
    "audio/opus": "audio/ogg",
    "audio/webm": "audio/webm",
    "audio/aac": "audio/aac",
    "audio/flac": "audio/flac",
    "audio/x-flac": "audio/flac",
    "audio/amr": "audio/amr",
    "audio/3gpp": "audio/3gpp",
    "audio/aiff": "audio/aiff",
    "audio/x-aiff": "audio/aiff",
}

STT_PROMPT = (
    "فرّغ الكلام اللي في التسجيل ده بالحرف، بالعربي المصري (العامية) زي ما اتقال. "
    "مختصرش ومتلخصش ومتترجمش، ومتصلحش الأخطاء اللغوية. "
    "لو فيه كلام إنجليزي أو أسماء أو أرقام، اكتبها زي ما سمعتها. "
    "حط سطر جديد لما المتكلم يسكت أو يتغير. "
    "لو التسجيل فيه سكوت أو ضوضاء أو مفيش كلام مفهوم، متخترعش أي جملة. "
    'رد بـJSON بس بالشكل ده: {"speech": true, "transcript": "النص هنا"} '
    'أو {"speech": false, "transcript": ""} لو مفيش كلام.'
)

SUMMARY_PROMPT = (
    "ده تفريغ تسجيل صوتي بالعامية المصرية. لخصه بالعامية المصرية. "
    "رد بـJSON بس، من غير أي كلام حواليه، بالشكل ده بالظبط:\n"
    '{"title": "عنوان قصير للتسجيل في ٥ كلمات", '
    '"summary": "فقرة من ٣ لـ٥ جمل تقول الموضوع ببساطة", '
    '"points": ["أهم نقطة", "النقطة اللي بعدها"]}\n'
    "خلي النقاط من ٥ لـ٨، الأهم الأول، وكل نقطة سطر واحد قصير. "
    "سيب الأسماء والأرقام والمواعيد والقرارات زي ما هي في التفريغ. "
    "متضيفش أي حاجة مش موجودة في التفريغ، ولو حتة منه مش واضحة قول إنها مش واضحة."
)


class AudioError(RuntimeError):
    """A message that is safe to show to the app user."""

    status = 400


class UnsupportedAudio(AudioError):
    status = 415


class TooLargeAudio(AudioError):
    status = 413


class NoSpeech(AudioError):
    """Nothing intelligible in the recording: no transcript to make."""

    status = 422


class ProviderDown(AudioError):
    status = 503


@dataclass
class Transcript:
    text: str
    segments: int = 1
    duration_s: float | None = None
    mime: str = ""


@dataclass
class Summary:
    title: str
    text: str
    points: list[str] = field(default_factory=list)


# ------------------------------------------------------------- the audio ---
def _extension(filename: str) -> str:
    return filename.rsplit(".", 1)[-1].lower().strip() if "." in filename else ""


def audio_mime(filename: str, content_type: str = "") -> str:
    """The type to hand Gemini, from the name first and the header second."""
    ext = _extension(filename)
    if ext in AUDIO_TYPES:
        return AUDIO_TYPES[ext]
    clean = (content_type or "").split(";")[0].strip().lower()
    if clean in AUDIO_MIMES:
        return AUDIO_MIMES[clean]
    raise UnsupportedAudio(
        "النوع ده مش مدعوم. ابعت تسجيل بصيغة mp3 أو m4a أو wav أو ogg، وأنا أفرّغه."
    )


def split_wav(
    data: bytes,
    seconds: int | None = None,
    max_bytes: int | None = None,
) -> list[bytes] | None:
    """Cut a WAV into playable WAV pieces, or None when this is not a WAV.

    Every piece keeps the original rate, channels and sample width, so each one
    is a real WAV file the model can hear on its own. `max_bytes` caps a piece
    by size as well as by time: a 48 kHz stereo file reaches 8 MB in well under
    five minutes.
    """
    seconds = seconds or CHUNK_SECONDS
    max_bytes = max_bytes or CHUNK_MAX_BYTES
    try:
        with wave.open(io.BytesIO(data), "rb") as src:
            channels = src.getnchannels()
            width = src.getsampwidth()
            rate = src.getframerate()
            frame_bytes = max(1, width * channels)
            per_piece = max(1, min(int(rate * seconds), max_bytes // frame_bytes))
            pieces: list[bytes] = []
            while True:
                frames = src.readframes(per_piece)
                if not frames:
                    break
                buf = io.BytesIO()
                with wave.open(buf, "wb") as dst:
                    dst.setnchannels(channels)
                    dst.setsampwidth(width)
                    dst.setframerate(rate)
                    dst.writeframes(frames)
                pieces.append(buf.getvalue())
            return pieces or None
    except Exception:
        return None


def _text_of(payload: dict) -> str:
    """The words in one Gemini answer, or "" when it carried none."""
    try:
        parts = payload["candidates"][0]["content"]["parts"]
    except (KeyError, IndexError, TypeError):
        return ""
    return "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()


def _json_object(raw: str) -> dict | None:
    """The JSON object inside a model answer, fences and chatter removed."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _parse_speech(raw: str) -> tuple[bool, str]:
    """(has speech, transcript) from the model's JSON, or from plain text."""
    data = _json_object(raw)
    if data is not None and "speech" in data:
        transcript = str(data.get("transcript") or "").strip()
        return bool(data.get("speech")) and bool(transcript), transcript
    text = (raw or "").strip()
    return bool(text), text


def _models() -> list[str]:
    """The Gemini models to try, in order: the chat's own list."""
    gem = PROVIDERS["gemini"]
    out: list[str] = []
    for model in [
        settings.ai_model if settings.ai_provider == "gemini" else "",
        gem.default_model,
        *gem.fallback_models,
    ]:
        if model and model not in out:
            out.append(model)
    return out


async def _ask_gemini(
    parts: list[dict], *, temperature: float = 0, max_tokens: int = 8192
) -> str:
    """One generateContent call on the free key, trying each model in turn."""
    key = settings.gemini_api_key
    if not key:
        raise ProviderDown("التفريغ مش متاح دلوقتي: مفتاح Gemini مش مضبوط على السيرفر.")

    body = {
        "contents": [{"parts": parts}],
        "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens},
    }
    headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
    errors: list[str] = []
    async with httpx.AsyncClient(timeout=max(settings.ai_timeout_seconds, 180)) as client:
        for model in _models():
            try:
                res = await client.post(
                    f"{PROVIDERS['gemini'].base_url}/models/{model}:generateContent",
                    headers=headers,
                    json=body,
                )
            except Exception as exc:  # network, timeout
                errors.append(f"{model}: {exc.__class__.__name__}")
                continue
            if res.status_code == 200:
                text = _text_of(res.json())
                if text:
                    return text
                errors.append(f"{model}: empty answer")
                continue
            if res.status_code in (401, 403):
                raise ProviderDown("التفريغ مش متاح دلوقتي: مفتاح Gemini مرفوض.")
            errors.append(f"{model}: {res.status_code} {res.text[:160]}")
            # A model that does not exist on this key is worth skipping quietly.
    log.warning("Gemini transcription call failed: %s", " | ".join(errors))
    raise ProviderDown("معلش، مش قادر أسمع التسجيل ده دلوقتي. جرّب تاني بعد شوية.")


async def _upload_to_files(audio: bytes, mime: str) -> str:
    """Send a big recording through the Files API and return its uri.

    Inline audio is capped by the size of one request; a file upload is not, so
    an hour-long mp3 still fits. The upload answers as soon as the bytes land,
    and the file is only usable once it reads ACTIVE, which is polled here.
    """
    key = settings.gemini_api_key
    if not key:
        raise ProviderDown("التفريغ مش متاح دلوقتي: مفتاح Gemini مش مضبوط على السيرفر.")
    base = PROVIDERS["gemini"].base_url
    headers = {
        "x-goog-api-key": key,
        "X-Goog-Upload-Protocol": "raw",
        "X-Goog-Upload-Command": "upload, finalize",
        "X-Goog-Upload-Offset": "0",
        "Content-Type": mime,
    }
    async with httpx.AsyncClient(timeout=300) as client:
        try:
            res = await client.post(
                "https://generativelanguage.googleapis.com/upload/v1beta/files",
                headers=headers,
                content=audio,
            )
        except httpx.HTTPError as exc:
            log.warning("file upload failed: %s", exc)
            raise ProviderDown("التسجيل كبير والرفع وقع في النص. جرّب تاني.") from exc
        if res.status_code not in (200, 201):
            log.warning("file upload HTTP %s: %s", res.status_code, res.text[:200])
            raise ProviderDown("التسجيل كبير أوي ومقدرتش أرفعه. قسّمه لجزئين وجرّب.")
        try:
            info = res.json().get("file", {})
            name, uri = info.get("name", ""), info.get("uri", "")
        except Exception as exc:
            raise ProviderDown("الرفع رجع رد مش مفهوم. جرّب تاني.") from exc
        if not uri or not name:
            raise ProviderDown("الرفع رجع رد مش مفهوم. جرّب تاني.")

        for _ in range(30):
            try:
                state = (
                    await client.get(f"{base}/{name}", headers={"x-goog-api-key": key})
                ).json().get("state")
            except httpx.HTTPError:
                state = None
            if state == "ACTIVE":
                return uri
            if state == "FAILED":
                raise ProviderDown("جوجل مقدرتش تقرا التسجيل ده. جرّب ملف تاني.")
            await asyncio.sleep(2)
    raise ProviderDown("التسجيل واخد وقت طويل في الرفع. جرّب تاني بعد شوية.")


async def _transcribe_piece(
    audio: bytes | None, mime: str, file_uri: str | None = None
) -> str:
    """The words in one piece of the recording, or "" when it holds no speech."""
    if file_uri:
        part: dict[str, Any] = {"file_data": {"mime_type": mime, "file_uri": file_uri}}
    else:
        part = {
            "inline_data": {
                "mime_type": mime,
                "data": base64.b64encode(audio or b"").decode(),
            }
        }
    raw = await _ask_gemini(
        [{"text": STT_PROMPT}, part], temperature=0, max_tokens=8192
    )
    speech, transcript = _parse_speech(raw)
    if not speech or looks_invented(transcript):
        log.info("piece rejected as no-speech: %r", raw[:120])
        return ""
    return transcript


async def transcribe_file(
    data: bytes, filename: str, content_type: str = ""
) -> Transcript:
    """The transcript of a whole uploaded recording (Egyptian Arabic)."""
    if not data:
        raise AudioError("الملف وصل فاضي. جرّب ترفعه تاني.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise TooLargeAudio(
            f"التسجيل أكبر من {MAX_UPLOAD_BYTES // (1024 * 1024)} ميجا. "
            "قسّمه لجزئين وابعت كل جزء لوحده."
        )
    mime = audio_mime(filename, content_type)

    pieces: list[str] = []
    segments = 1
    chunks = split_wav(data)
    if chunks:
        segments = len(chunks)
        for index, chunk in enumerate(chunks, start=1):
            text = await _transcribe_piece(chunk, "audio/wav")
            if text:
                pieces.append(text)
            else:
                log.info("chunk %s/%s held no speech", index, segments)
    elif len(data) <= INLINE_LIMIT:
        text = await _transcribe_piece(data, mime)
        if text:
            pieces.append(text)
    else:
        uri = await _upload_to_files(data, mime)
        text = await _transcribe_piece(None, mime, file_uri=uri)
        if text:
            pieces.append(text)

    text = "\n\n".join(pieces).strip()
    if not text:
        raise NoSpeech(
            "مفيش كلام مفهوم في التسجيل ده. اتأكد إن الصوت مسموع وجرّب تاني."
        )
    levels = wav_levels(data)
    return Transcript(
        text=text,
        segments=segments,
        duration_s=round(levels[0], 1) if levels else None,
        mime=mime,
    )


# ------------------------------------------------------------- the summary ---
def summarise_text(transcript: str, fallback_title: str = "تسجيل صوتي") -> Summary:
    """The model's JSON answer as a Summary, and a plain answer as a summary.

    Kept separate from the call so the parse is testable on its own: a model
    that ignores the JSON shape still leaves a usable summary behind.
    """
    data = _json_object(transcript)
    if data is None:
        return Summary(title=fallback_title, text=transcript.strip(), points=[])
    title = str(data.get("title") or "").strip() or fallback_title
    summary = str(data.get("summary") or "").strip()
    raw_points = data.get("points")
    points: list[str] = []
    if isinstance(raw_points, list):
        for item in raw_points:
            text = str(item or "").strip().lstrip("-•* ").strip()
            if text:
                points.append(text)
    elif isinstance(raw_points, str):
        points = [line.strip(" -•*") for line in raw_points.splitlines() if line.strip()]
    if not summary and not points:
        return Summary(title=title, text=transcript.strip(), points=[])
    return Summary(title=title[:120], text=summary, points=points[:10])


async def summarise(transcript: str, fallback_title: str = "تسجيل صوتي") -> Summary:
    """A short summary and the key points, in Egyptian Arabic."""
    body = transcript[:SUMMARY_MAX_CHARS]
    raw = await _ask_gemini(
        [{"text": f"{SUMMARY_PROMPT}\n\nالتفريغ:\n{body}"}],
        temperature=0.3,
        max_tokens=2048,
    )
    return summarise_text(raw, fallback_title)


def language_of(text: str) -> str:
    """ar or en, from which alphabet carries the words."""
    arabic = len(re.findall(r"[\u0600-\u06FF]", text))
    latin = len(re.findall(r"[A-Za-z]", text))
    return "ar" if arabic >= latin else "en"


def reply_text(summary: Summary) -> str:
    """What the chat shows: the title, the summary, then the points."""
    lines = [f"**{summary.title}**", "", summary.text.strip()]
    if summary.points:
        lines += ["", "**أهم النقاط:**"]
        lines += [f"- {point}" for point in summary.points]
    return "\n".join(line for line in lines if line is not None).strip()


def _safe_stem(filename: str) -> str:
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    stem = re.sub(r"[\\/:*?\"<>|\r\n\t]+", " ", stem).strip()
    return (stem or "تسجيل")[:40]


# ------------------------------------------------------------- the endpoint ---
@router.post("/api/audio/transcribe")
async def audio_transcribe(
    file: UploadFile = File(...),
    conversation_id: str | None = Form(None),
    user: User = Depends(require_quota("file")),
    db: OrmSession = Depends(get_session),
):
    """Upload a recording: transcript, summary, key points, and an artifact.

    The three answers are made here, in this order, because each one needs the
    one before it. They are stored together: the transcript as a file in the
    conversation, and the summary as the reply that belongs to it, so reopening
    the thread shows the same thing the upload answered with.
    """
    data = await file.read()
    name = file.filename or "تسجيل"
    # The thread is checked before the expensive part: a conversation that is
    # not this user's must not cost them a transcription.
    conversation = (
        conversations.owned(db, conversation_id, user.id) if conversation_id else None
    )

    try:
        result = await transcribe_file(data, name, file.content_type or "")
    except AudioError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    summary_failed = False
    try:
        summary = await summarise(result.text, fallback_title=_safe_stem(name))
    except AudioError as exc:
        # The transcript is the expensive part and it is already in hand: a
        # summary that did not come back must not throw it away.
        log.warning("summary failed after a transcript: %s", exc)
        summary_failed = True
        summary = Summary(title=_safe_stem(name), text="", points=[])

    stored = result.text[:MAX_STORED_CHARS]
    if conversation is None:
        conversation = conversations.create(
            db, user.id, f"تفريغ: {summary.title}"[:90]
        )

    row = artifacts.save(
        db,
        user_id=user.id,
        conversation_id=conversation.id,
        kind="transcript",
        mime="text/plain; charset=utf-8",
        data=stored.encode("utf-8"),
        filename=f"تفريغ {_safe_stem(name)}.txt",
        provider="gemini",
        meta={
            "title": summary.title,
            "summary": summary.text,
            "points": summary.points,
            "chars": len(result.text),
            "segments": result.segments,
            "duration_s": result.duration_s,
            "language": language_of(result.text),
            "source_filename": name,
            "truncated": len(result.text) > MAX_STORED_CHARS,
        },
    )

    answer = (
        "التفريغ جاهز ومحفوظ تحت 👇 بس الملخص مش راح دلوقتي. جرّب تاني بعد شوية."
        if summary_failed
        else reply_text(summary)
    )
    minutes = f"{max(1, round(result.duration_s / 60))} دقيقة" if result.duration_s else ""
    conversations.add_message(
        db,
        conversation.id,
        "user",
        f"تسجيل صوتي: {name}" + (f" ({minutes})" if minutes else ""),
        meta={"kind": "audio_upload"},
    )
    conversations.add_message(
        db,
        conversation.id,
        "assistant",
        answer,
        provider="gemini",
        meta={"kind": "transcript", "artifact": artifacts.public(row)},
    )

    return {
        "filename": name,
        "conversation_id": conversation.id,
        "title": summary.title,
        "summary": summary.text,
        "points": summary.points,
        "reply": answer,
        "chars": len(result.text),
        "segments": result.segments,
        "duration_s": result.duration_s,
        "language": language_of(result.text),
        "mime": result.mime,
        "provider": "gemini",
        "summary_failed": summary_failed,
        "artifact": artifacts.public(row),
    }

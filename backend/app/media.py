"""A picture, a voice, a short video, a chart — asked for in words, delivered in the chat.

The chat model is never asked to decide: a free Gemini project answers about 20
requests a day, and spending one of them to hear "yes, that is an image request"
is a request the user never gets back. A small Egyptian-Arabic matcher decides
instead, and everything it does not recognise goes to the model as ordinary
talk, exactly as before.

Each result is stored as an artifact (app/artifacts.py), so it stays in the
conversation after a reload and downloads from the same row. Nothing here is
paid: Gemini's free image and TTS tiers, Pollinations when the key cannot draw,
and GitHub Actions for the video render. A chart is drawn on this machine with
matplotlib (app/charts.py), so it costs no provider request at all.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Literal

from sqlalchemy.orm import Session as OrmSession

from . import artifacts, charts
from .auth import QuotaExceeded, spend_quota
from .db import get_engine
from .images import ImageError, image_size, make_image
from .models import User
from .video import VideoError, produce_video
from .voice import VoiceError, synthesize, wav_levels

log = logging.getLogger("mh_ai.media")

Kind = Literal["image", "audio", "video", "chart"]

MAX_IMAGE_PROMPT = 400
MAX_CHART_CHARS = 20000
MAX_VIDEO_TOPIC = 200
MAX_AUDIO_CHARS = 1200
# Below this, the "text to read" is really "read that reply back to me".
AUDIO_FALLBACK_UNDER = 12
# "الرد اللي فات" / "الكلام ده" point at the previous answer, not at words to read.
_REFERENCE = re.compile(r"\b(الرد|فات|فاتت|الرساله|الكلام|ده)\b")


@dataclass(frozen=True)
class MediaRequest:
    kind: Kind
    payload: str


# ------------------------------------------------------------- the matcher ---
_DIACRITICS = re.compile("[\u0617-\u061A\u064B-\u0652\u0670\u0640]")
_ARABIC_INDIC = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")

_MAKE = {
    "اعمل", "اعملي", "اعمللي", "اعمللى", "اعمليلي", "ارسم", "ارسملي", "ارسملى",
    "ارسمي", "ولد", "ولدلي", "صمم", "صممي", "صمملي", "حضر", "حضري", "حضرلي",
    "اصنع", "سوي", "سويلي", "اعمله", "اعمليها",
}
_IMAGE_NOUNS = {
    "صوره", "صور", "رسمه", "رسم", "لوجو", "لوغو", "بوستر", "بوسترات", "خلفيه",
    "ايقونه", "ايموجي", "ستيكر", "كوميك",
}
_AUDIO_MARKERS = {"صوت", "صوتك", "بصوت", "بصوتك", "لصوت", "mp3", "تسجيل", "فويس", "نطق"}
_AUDIO_VERBS = {
    "اقرا", "اقرالي", "اقرالى", "اقراها", "اقراه", "اقراهولي", "اقراليها",
    "قول", "قولي", "قوليها", "قولها", "حول", "حولي", "تحول", "انطق", "اتكلم",
}
_AUDIO_TARGETS = {"النص", "نص", "الرد", "رد", "الكلام", "كلام", "الرساله", "ده", "دي", "اللي", "الملف"}
_VIDEO_NOUNS = {"فيديو", "فديو", "شورت", "شورتس", "ريل", "ريلز", "reel", "reels", "clip", "كليب"}
# A chart is asked for by its own name ("رسم بياني", "جراف", "شارت") or by what
# to do with the numbers ("حلل الأرقام دي"). Either way numbers must be in the
# message, or the answer is a sentence asking for them, never a chart of nothing.
_CHART_NOUNS = {
    "بياني", "بيانيه", "بيانى", "جراف", "شارت", "chart", "plot", "مخطط",
    "احصائيه", "احصائيات", "انفوجرافيك",
}
_ANALYSIS_WORDS = {
    "حلل", "حللي", "حللها", "حللهم", "تحليل", "متوسط", "متوسطات", "نسبه", "نسب",
    "اتجاه", "احصائيات", "احصائيه", "احسب", "احسبلي", "احسبهالي",
}
_DATA_WORDS = {
    "الارقام", "أرقام", "ارقام", "البيانات", "بيانات", "الجدول", "جدول", "دي",
    "دول", "المبيعات", "الحسابات", "النتايج", "النتائج",
}
_NUMBER = re.compile(r"[-+]?\d[\d.,٬٫]*|[-+]?[٠-٩][٠-٩.,٬٫]*")
_WANT = {"عايز", "عاوز", "محتاج", "ممكن", "محتاجه", "عايزه"}
_QUESTION = {"ازاي", "ليه", "لماذا", "هل", "بتعملوا", "بتعمل", "بتعملي"}
_LEAD = (
    _MAKE
    | _IMAGE_NOUNS
    | _VIDEO_NOUNS
    | {"لي", "لى", "ل", "عن", "الموضوع", "موضوع", "ده", "دي", "قصير", "قصيره",
       "بس", "ممكن", "لو", "سمحت", "من", "فضلك", "عايز", "عاوز", "محتاج", "ليا",
       "اللي", "هقوله", "هكتبه"}
    | _AUDIO_MARKERS
    | _AUDIO_VERBS
    | _AUDIO_TARGETS
)
# Instruction words that are never part of what should be read out loud.
_STOPWORDS_ANYWHERE = {"لو", "سمحت", "بس", "كده", "بصوت", "بصوتك", "صوتك", "لصوت", "mp3"}


def normalise(text: str) -> str:
    """Lower-case, no diacritics, one spelling for alef/ya/ta-marbuta.

    Only used to recognise words; the payload keeps the user's own spelling.
    """
    out = _DIACRITICS.sub("", text or "").lower().translate(_ARABIC_INDIC)
    for source, target in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ى", "ي"), ("ة", "ه"), ("ؤ", "و"), ("ئ", "ي")):
        out = out.replace(source, target)
    out = re.sub(r"[^\w\u0600-\u06FF]+", " ", out)
    return re.sub(r"\s+", " ", out).strip()


def _payload(words: list[str], stop_leading: bool = True) -> str:
    """What is left of the sentence once the request itself is removed."""
    out = list(words)
    if stop_leading:
        while out and normalise(out[0]) in _LEAD:
            out.pop(0)
    out = [word for word in out if normalise(word) and normalise(word) not in _STOPWORDS_ANYWHERE]
    if out:
        # "صورة لكلب" -> "كلب": a glued ل on the first content word.
        for _ in range(2):
            first = out[0]
            if len(first) > 3 and first[0] in ("ل", "ب") and normalise(first[1:]) not in _LEAD:
                out[0] = first[1:]
            else:
                break
    text = " ".join(out).strip(" .,،:؛-—")
    return re.sub(r"\s+", " ", text)


def _seconds(text: str) -> int | None:
    found = re.search(r"(\d{1,2})\s*(?:ثانيه|ثانيه|ثواني|ثوانى|ث|s\b|sec)", normalise(text))
    if not found:
        return None
    value = int(found.group(1))
    return value if 5 <= value <= 60 else None


# Words that ask for the chart, not part of the data: they must not end up as a
# label on the axis ("حلل الأرقام دي: يناير 120" is a series that starts at يناير).
_CHART_LEAD = (
    _CHART_NOUNS
    | _ANALYSIS_WORDS
    | _DATA_WORDS
    | _MAKE
    | _WANT
    | {"لي", "لى", "ل", "عن", "ده", "دي", "دول", "اللي", "بس", "من", "فضلك",
       "لو", "سمحت", "كده", "البيانات", "رسم", "رسمه", "رسمة", "ارسملي"}
)


def _chart_payload(raw: str) -> str:
    """The data part of the message, without the words that asked for the chart."""
    text = (raw or "").strip()
    head, sep, tail = text.partition(":")
    if sep and tail.strip() and len(head) <= 60:
        if {normalise(word) for word in head.split()} & (_CHART_NOUNS | _ANALYSIS_WORDS):
            text = tail.strip()
    # Only the first line is cleaned: a pasted table keeps its line breaks.
    lines = text.splitlines()
    first = lines[0].split()
    while first and normalise(first[0]) in _CHART_LEAD:
        first.pop(0)
    lines[0] = " ".join(first)
    cleaned = "\n".join(lines).strip()
    return cleaned[:MAX_CHART_CHARS] or text[:MAX_CHART_CHARS]


def _wants_chart(wordset: set[str], make: bool, raw: str) -> bool:
    """A chart request: named, or asked for with enough numbers to draw."""
    count = len(_NUMBER.findall(raw))
    if wordset & _CHART_NOUNS and (make or count >= 2 or "عن" in wordset):
        return True
    asked = bool(wordset & (_ANALYSIS_WORDS | _CHART_NOUNS))
    # A pasted table with "حللهم" after it is a chart request even when the
    # instruction carries no numbers of its own.
    if asked and charts.looks_like_table(raw):
        return True
    return bool(wordset & _ANALYSIS_WORDS) and count >= 3 and (
        bool(wordset & _DATA_WORDS) or count >= 5
    )


def detect(text: str) -> MediaRequest | None:
    """A media request, or None when this is ordinary talk.

    Video is checked first ("فيديو فيه صور"), then a picture, then a voice.
    """
    raw = (text or "").strip()
    if not raw:
        return None
    words = raw.split()
    norm = [normalise(word) for word in words]
    wordset = set(norm)
    if wordset & _QUESTION:
        return None

    make = bool(wordset & _MAKE) or bool(wordset & _WANT)

    if _wants_chart(wordset, make, raw):
        # The data part of the message: the numbers, and whatever the user
        # called them — never the words that asked for the chart.
        return MediaRequest("chart", _chart_payload(raw))

    if wordset & _VIDEO_NOUNS and (make or "عن" in wordset):
        payload = _payload(words, stop_leading=True)[:MAX_VIDEO_TOPIC]
        return MediaRequest("video", payload) if payload else None

    if (wordset & _IMAGE_NOUNS and make) or "ارسم" in wordset:
        payload = _payload(words, stop_leading=True)[:MAX_IMAGE_PROMPT]
        return MediaRequest("image", payload) if payload else None

    if wordset & _AUDIO_MARKERS and (make or bool(wordset & _AUDIO_VERBS)):
        payload = _payload(words, stop_leading=True)[:MAX_AUDIO_CHARS]
        return MediaRequest("audio", payload)
    if wordset & _AUDIO_VERBS and (wordset & _AUDIO_TARGETS):
        payload = _payload(words, stop_leading=True)[:MAX_AUDIO_CHARS]
        return MediaRequest("audio", payload)

    return None


def _audio_text(payload: str, history: list[dict] | None) -> str:
    """The words to read: the payload itself, or the answer before it."""
    text = payload.strip()
    if text and (len(text) < AUDIO_FALLBACK_UNDER or (len(text) < 60 and _REFERENCE.search(normalise(text)))):
        return _last_assistant(history).strip() or text
    return text


def _last_assistant(history: list[dict] | None) -> str:
    for message in reversed(history or []):
        if message.get("role") == "assistant" and str(message.get("content") or "").strip():
            return str(message["content"])
    return ""


# ---------------------------------------------------------------- the work ---
async def handle(
    user_id: str,
    conversation_id: str | None,
    request: MediaRequest,
    history: list[dict] | None = None,
) -> tuple[str, dict | None]:
    """Make the thing, keep it, and answer with what the app should draw.

    Returns (reply_text, artifact_public_dict_or_None). Every failure comes back
    as a sentence the app can print, never as a raised exception: this runs
    inside a chat turn that has to end with an answer.
    """
    db = OrmSession(get_engine())
    try:
        user = db.get(User, user_id)
        if user is None:
            return "مش لاقي حسابك، جرّب تدخل تاني.", None
        # A chart is drawn here on the server with matplotlib, so it spends no
        # provider quota and works even when every provider is down.
        if request.kind == "chart":
            return await _chart(db, user_id, conversation_id, request.payload)
        try:
            spend_quota(db, user, request.kind)
        except QuotaExceeded as exc:
            return str(exc), None

        if request.kind == "image":
            return await _image(db, user_id, conversation_id, request.payload)
        if request.kind == "video":
            return await _video(db, user_id, conversation_id, request.payload)
        return await _audio(db, user_id, conversation_id, request.payload, history)
    finally:
        db.close()


async def _chart(
    db: OrmSession, user_id: str, conversation_id: str | None, payload: str
) -> tuple[str, dict | None]:
    """The numbers in the message -> a short analysis and one PNG."""
    try:
        table, analysis, png = await asyncio.to_thread(charts.build, text=payload)
    except charts.ChartError as exc:
        return str(exc), None
    except Exception:  # noqa: BLE001 - a chart that cannot draw is a sentence
        log.exception("chart render failed")
        return "معلش، مش قادر أطلع الرسم ده دلوقتي. جرّب بيانات أبسط أو أقل.", None
    width, height = charts.png_size(png)
    title = table.title or "تحليل الأرقام"
    row = artifacts.save(
        db,
        user_id=user_id,
        conversation_id=conversation_id,
        # The app already draws an "image" artifact; a chart is a picture of
        # numbers, so it lands in the same bubble on every client.
        kind="image",
        mime="image/png",
        data=png,
        provider="matplotlib",
        meta={
            "prompt": f"رسم بياني — {title}",
            "title": title,
            "chart": analysis["chart"],
            "points": analysis["count"],
            "width": width,
            "height": height,
        },
    )
    reply = charts.summary(table, analysis) + "\n\nأهو الرسم البياني 👇"
    return reply, artifacts.public(row)


async def _image(db: OrmSession, user_id: str, conversation_id: str | None, prompt: str) -> tuple[str, dict | None]:
    if not prompt.strip():
        return "اكتبلي الصورة عايزة تبان إزاي وأنا أعملها.", None
    try:
        data, mime, provider, source = await make_image(prompt)
    except ImageError as exc:
        return str(exc), None
    size = image_size(data) or (0, 0)
    row = artifacts.save(
        db,
        user_id=user_id,
        conversation_id=conversation_id,
        kind="image",
        mime=mime,
        data=data,
        provider=provider,
        meta={
            "prompt": prompt,
            "width": size[0],
            "height": size[1],
            "source_url": source or None,
        },
    )
    reply = "أهي الصورة 👇 تقدر تحمّلها من تحت لو عايز تحتفظ بيها."
    return reply, artifacts.public(row)


async def _audio(
    db: OrmSession,
    user_id: str,
    conversation_id: str | None,
    payload: str,
    history: list[dict] | None,
) -> tuple[str, dict | None]:
    # "اقرا الرد اللي فات" reads the previous answer; a pasted text is read as is.
    text = _audio_text(payload, history)
    if not text:
        return "قولي النص اللي عايز أقراه وأنا أعمله بصوت.", None
    try:
        audio, voice_name, mime = await synthesize(text)
    except VoiceError as exc:
        return str(exc), None
    levels = wav_levels(audio)
    row = artifacts.save(
        db,
        user_id=user_id,
        conversation_id=conversation_id,
        kind="audio",
        mime=mime,
        data=audio,
        provider="gemini",
        meta={
            "prompt": text[:200],
            "voice": voice_name,
            "duration_s": round(levels[0], 1) if levels else None,
        },
    )
    reply = "الصوت جاهز — اسمعه من هنا أو حمّله."
    return reply, artifacts.public(row)


async def _video(db: OrmSession, user_id: str, conversation_id: str | None, topic: str) -> tuple[str, dict | None]:
    if not topic.strip():
        return "قولي الفيديو عن إيه وأنا أعمله.", None
    seconds = _seconds(topic)
    try:
        result = await produce_video(topic, seconds=seconds)
    except VideoError as exc:
        message = str(exc)
        if "توكن" in message or "رندر" in message:
            # The render runs on GitHub Actions and needs its token on the server.
            message = "الفيديو مش متفعّل على السيرفر دلوقتي. الصور والصوت شغالين عادي."
        return message, None
    row = artifacts.save(
        db,
        user_id=user_id,
        conversation_id=conversation_id,
        kind="video",
        mime="video/mp4",
        status="rendering",
        source_url=result.get("video_url"),
        provider="github",
        meta={
            "prompt": topic,
            "title": result.get("title") or topic,
            "job_id": result.get("job_id"),
            "duration_s": result.get("estimated_duration"),
        },
    )
    reply = f"بدأت أجهّز فيديو عن «{topic}». بياخد كام دقيقة، وهيظهر هنا لوحده أول ما يخلص."
    return reply, artifacts.public(row)

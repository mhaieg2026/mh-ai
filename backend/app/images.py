"""Images for MH AI: free AI generation, plus real photos when asked.

Three providers, none of them paid, in this order:

* Gemini image - the same free API key the chat already uses, when it can make
                 pictures (best quality and it works from the server).
* Pollinations - key-less, but its free tier allows one image every 45 seconds
                 per network, and a shared server IP often has none left.
* Real photos  - Wikipedia / Wikimedia Commons: the lead picture of the best
                 matching article, or the best matching Commons file.

The app asks for an image with `GET /api/image?...` and gets the bytes back
straight away, or posts to `POST /api/image` and gets a link it can show.
Every failure comes back as a short Egyptian-Arabic message the app can print.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import time
import re
import urllib.parse
from collections import OrderedDict

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel

from .auth import require_quota
from .config import settings

log = logging.getLogger("mh_ai.images")

# Quota is taken on the two endpoints that actually draw a picture; re-opening a
# stored image (or a reload of the chat) must not spend the daily image budget.
router = APIRouter()

POLLINATIONS_URL = "https://image.pollinations.ai/prompt/{prompt}"
POLLINATIONS_MODEL = "flux"
POLLINATIONS_MIN_GAP = 45          # free tier: one image every 45s per network

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GEMINI_MODELS = (
    "gemini-2.5-flash-image",
    "gemini-2.5-flash-image-preview",
    "gemini-3.1-flash-image",
)
UA = "MHAI/1.0 (+https://github.com/mhaieg2026/mh-ai)"

MIN_SIDE = 256
MAX_SIDE = 1280
DEFAULT_SIDE = 1024

ARABIC = re.compile(r"[\u0600-\u06FF]")

# A handful of recently generated images, so a reload or a second request for
# the same prompt is instant instead of hitting the provider again.
_CACHE: "OrderedDict[tuple, tuple[bytes, str, str, str | None]]" = OrderedDict()
_CACHE_MAX = 24

# id -> (bytes, mime, provider, source). The id goes in the link the app keeps,
# so opening that link later returns this exact picture instead of drawing a
# different one from the same prompt.
_STORE: "OrderedDict[str, tuple[bytes, str, str, str | None]]" = OrderedDict()
_STORE_MAX = 32

# Pollinations is rate-limited per network, so remember when it last answered
# and skip it when the next free slot is still far away.
_pollinations_last = 0.0
_gemini_model: str | None = None
_gemini_off_until = 0.0          # set when the key cannot draw, to stop retrying


class ImageError(Exception):
    """Carries a short Egyptian-Arabic message the app can show as-is."""


class ImageInputError(ImageError):
    """The request itself is wrong (empty prompt, bad style): a 400, not a 502."""


def image_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) read from the file header: PNG, JPEG, WebP or GIF.

    The real size matters: the app draws the bubble from these numbers, and a
    hard-coded 1024 next to a 768-pixel picture makes the layout jump.
    """
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        if data[:6] in (b"GIF87a", b"GIF89a"):
            return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            kind = data[12:16]
            if kind == b"VP8 ":
                w = int.from_bytes(data[26:28], "little") & 0x3FFF
                h = int.from_bytes(data[28:30], "little") & 0x3FFF
                return w, h
            if kind == b"VP8L":
                bits = int.from_bytes(data[21:25], "little")
                return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
            if kind == b"VP8X":
                w = int.from_bytes(data[24:27], "little") + 1
                h = int.from_bytes(data[27:30], "little") + 1
                return w, h
            return None
        if data[:2] == b"\xff\xd8":
            i = 2
            while i < len(data) - 9:
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    h = int.from_bytes(data[i + 5 : i + 7], "big")
                    w = int.from_bytes(data[i + 7 : i + 9], "big")
                    return w, h
                length = int.from_bytes(data[i + 2 : i + 4], "big")
                i += 2 + (length if length >= 2 else 2)
            return None
    except Exception:
        return None
    return None


def _side(value: int | None) -> int:
    if not value:
        return DEFAULT_SIDE
    return max(MIN_SIDE, min(MAX_SIDE, int(value)))


def _remember(key: tuple, value: tuple[bytes, str, str, str | None]) -> None:
    _CACHE[key] = value
    _CACHE.move_to_end(key)
    while len(_CACHE) > _CACHE_MAX:
        _CACHE.popitem(last=False)


def _store_image(data: bytes, ctype: str, provider: str, source: str | None) -> str:
    image_id = hashlib.sha256(data).hexdigest()[:20]
    _STORE[image_id] = (data, ctype, provider, source)
    _STORE.move_to_end(image_id)
    while len(_STORE) > _STORE_MAX:
        _STORE.popitem(last=False)
    return image_id


def _wiki_lang(query: str) -> str:
    return "ar" if ARABIC.search(query) else "en"


async def _wiki_lead_image(query: str, lang: str, client: httpx.AsyncClient) -> tuple[str, str] | None:
    """The picture at the top of the best matching Wikipedia article."""
    api = f"https://{lang}.wikipedia.org/w/api.php"
    search = {
        "action": "query",
        "list": "search",
        "srsearch": query,
        "srlimit": 3,
        "format": "json",
        "utf8": 1,
    }
    res = await client.get(api, params=search, headers={"User-Agent": UA})
    if res.status_code != 200:
        return None
    hits = (res.json().get("query", {}) or {}).get("search", []) or []
    titles = [hit.get("title", "") for hit in hits if hit.get("title")]
    if not titles:
        return None

    info = {
        "action": "query",
        "titles": "|".join(titles),
        "prop": "pageimages",
        "piprop": "thumbnail|original",
        "pithumbsize": MAX_SIDE,
        "redirects": 1,
        "format": "json",
    }
    res = await client.get(api, params=info, headers={"User-Agent": UA})
    if res.status_code != 200:
        return None
    pages = ((res.json().get("query", {}) or {}).get("pages", {}) or {}).values()
    for page in pages:
        thumb = (page.get("thumbnail") or {}).get("source")
        if thumb:
            return thumb, f"https://{lang}.wikipedia.org/wiki/{urllib.parse.quote(page.get('title', '').replace(' ', '_'))}"
    return None


async def _commons_image(query: str, client: httpx.AsyncClient) -> tuple[str, str] | None:
    """Best matching picture file on Wikimedia Commons (retries when search is busy)."""
    api = "https://commons.wikimedia.org/w/api.php"
    params = {
        "action": "query",
        "generator": "search",
        "gsrsearch": f"filetype:bitmap {query}",
        "gsrnamespace": 6,
        "gsrlimit": 3,
        "prop": "imageinfo",
        "iiprop": "url",
        "iiurlwidth": MAX_SIDE,
        "format": "json",
    }
    for attempt in range(2):
        res = await client.get(api, params=params, headers={"User-Agent": UA})
        if res.status_code == 200:
            pages = ((res.json().get("query", {}) or {}).get("pages", {}) or {}).values()
            for page in pages:
                image = (page.get("imageinfo") or [{}])[0]
                url = image.get("thumburl") or image.get("url")
                if url:
                    return url, f"https://commons.wikimedia.org/wiki/{urllib.parse.quote(page.get('title', ''))}"
            return None
        log.warning("commons search busy (HTTP %s), attempt %s", res.status_code, attempt + 1)
    return None


async def _real_photo(prompt: str) -> tuple[bytes, str, str, str | None]:
    """A real photograph instead of a generated one."""
    async with httpx.AsyncClient(timeout=45, follow_redirects=True) as client:
        found = await _wiki_lead_image(prompt, _wiki_lang(prompt), client)
        if not found:
            found = await _commons_image(prompt, client)
        if not found:
            raise ImageError("معلش، مفيش صورة حقيقية واضحة للموضوع ده. جرّب كلمات تانية.")

        url, source = found
        try:
            res = await client.get(url, headers={"User-Agent": UA})
        except httpx.HTTPError as exc:
            raise ImageError("معلش، مش قادر أجيب الصورة دلوقتي. جرّب تاني.") from exc
    ctype = res.headers.get("content-type", "")
    if res.status_code != 200 or not ctype.startswith("image/") or len(res.content) < 2000:
        raise ImageError("معلش، مش قادر أجيب الصورة دلوقتي. جرّب تاني.")
    return res.content, ctype, "wikimedia", source


async def _english_prompt(text: str) -> str:
    """Pollinations renders Arabic badly, so the description goes in English.

    The chat model already configured for the app does the translation; if it is
    unavailable the original text is used and the picture still comes back.
    """
    if not ARABIC.search(text):
        return text
    try:
        from .ai import generate_reply

        reply, _ = await generate_reply(
            "Translate this picture description into one short English image prompt. "
            "Reply with the English prompt only: no quotes, no notes, one line.\n\n" + text
        )
        line = (reply or "").strip().strip('"').splitlines()[0].strip()[:300]
        if line and not ARABIC.search(line):
            return line
    except Exception as exc:  # translation is a nicety, never a blocker
        log.warning("prompt translation failed: %s", exc)
    return text


async def _gemini_image(prompt: str) -> tuple[bytes, str, str, str]:
    """A picture from the same free Gemini key the chat uses."""
    global _gemini_model, _gemini_off_until
    if not settings.gemini_api_key:
        raise ImageError("مفيش مفتاح صور متاح.")
    if time.monotonic() < _gemini_off_until:
        raise ImageError("صور Gemini متوقفة مؤقتًا.")

    models = (_gemini_model,) if _gemini_model else GEMINI_MODELS
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]},
    }
    headers = {"x-goog-api-key": settings.gemini_api_key, "Content-Type": "application/json"}

    last_error = ""
    async with httpx.AsyncClient(timeout=60) as client:
        for model in models:
            try:
                res = await client.post(GEMINI_URL.format(model=model), json=payload, headers=headers)
            except httpx.HTTPError as exc:
                last_error = f"{model}: {exc.__class__.__name__}"
                continue
            if res.status_code != 200:
                last_error = f"{model}: HTTP {res.status_code} {res.text[:160]}"
                log.warning("gemini image failed: %s", last_error)
                continue
            for candidate in res.json().get("candidates", []) or []:
                for part in (candidate.get("content", {}) or {}).get("parts", []) or []:
                    inline = part.get("inlineData") or part.get("inline_data")
                    if inline and inline.get("data"):
                        try:
                            data = base64.b64decode(inline["data"])
                        except Exception:
                            continue
                        if len(data) < 2000:
                            continue
                        _gemini_model = model
                        return data, inline.get("mimeType") or "image/png", "gemini", ""
            last_error = f"{model}: no image in the answer"
            log.warning("gemini image: %s", last_error)

    # Nothing worked: stop paying the latency on every request for a while.
    _gemini_off_until = time.monotonic() + 600
    raise ImageError(f"gemini image unavailable ({last_error})")


async def _pollinations(prompt: str, width: int, height: int, seed: int) -> tuple[bytes, str, str, str]:
    """Text -> picture. Pollinations renders the prompt and returns JPEG bytes."""
    global _pollinations_last
    url = POLLINATIONS_URL.format(prompt=urllib.parse.quote(prompt, safe=""))
    params = {
        "width": width,
        "height": height,
        "model": POLLINATIONS_MODEL,
        "nologo": "true",
        "seed": seed,
    }
    for attempt in range(2):
        try:
            async with httpx.AsyncClient(timeout=90, follow_redirects=True) as client:
                res = await client.get(url, params=params, headers={"User-Agent": UA})
        except httpx.HTTPError as exc:
            raise ImageError("معلش، مولد الصور مش رادّ دلوقتي. جرّب تاني بعد شوية.") from exc

        if res.status_code == 402:
            # Free tier: one image every 45s per network. A short wait is worth
            # taking; a long one is not, so the app falls back instead.
            _pollinations_last = time.monotonic()
            found = re.search(r"[Rr]etry after (\d+)", res.text or "")
            wait = int(found.group(1)) if found else POLLINATIONS_MIN_GAP
            log.info("pollinations free window closed, %ss left", wait)
            if attempt == 0 and wait <= 10:
                await asyncio.sleep(wait + 1)
                continue
            raise ImageError(f"مولد الصور المجاني بيسمح بصورة كل ٤٥ ثانية. جرّب تاني بعد {wait} ثانية.")

        ctype = res.headers.get("content-type", "")
        if res.status_code != 200 or not ctype.startswith("image/") or len(res.content) < 2000:
            log.warning("pollinations failed: HTTP %s %s", res.status_code, ctype)
            raise ImageError("معلش، مقدرتش أولّد الصورة دلوقتي. جرّب تاني.")
        _pollinations_last = time.monotonic()
        return res.content, ctype, "pollinations", url
    raise ImageError("معلش، مولد الصور مش فاضي دلوقتي. جرّب تاني بعد شوية.")


async def make_image(
    prompt: str,
    style: str = "ai",
    width: int | None = None,
    height: int | None = None,
    seed: int | None = None,
) -> tuple[bytes, str, str, str | None]:
    """Returns (bytes, content_type, provider, source_page_url)."""
    text = (prompt or "").strip()
    if len(text) < 2:
        raise ImageInputError("اكتب وصف الصورة الأول.")
    if style not in ("ai", "real"):
        raise ImageInputError("نوع الصورة لازم يكون ai أو real.")

    width, height = _side(width), _side(height)
    if seed is None:
        seed = int(hashlib.sha1(text.encode("utf-8")).hexdigest()[:6], 16)
    key = (text.lower(), style, width, height, seed)

    cached = _CACHE.get(key)
    if cached:
        _CACHE.move_to_end(key)
        return cached

    if style == "real":
        result = await _real_photo(text)
    else:
        result = None
        notes: list[str] = []

        # 1) Gemini, when the chat key can also draw.
        try:
            result = await _gemini_image(text)
        except ImageError as exc:
            notes.append(str(exc))
            log.info("gemini image skipped: %s", exc)

        # 2) Pollinations, but only when its 45-second window is free again.
        if result is None:
            gap = time.monotonic() - _pollinations_last
            if _pollinations_last and gap < POLLINATIONS_MIN_GAP:
                notes.append(f"pollinations busy for {int(POLLINATIONS_MIN_GAP - gap)}s more")
                log.info("pollinations skipped: %.0fs left in the free window", POLLINATIONS_MIN_GAP - gap)
            else:
                render_prompt = await _english_prompt(text)
                try:
                    result = await _pollinations(render_prompt, width, height, seed)
                except ImageError as exc:
                    notes.append(str(exc))
                    log.warning("pollinations failed: %s", exc)

        # No photo fallback on the generated path: a random Wikipedia picture
        # of something else is worse than saying the picture could not be made.
        if result is None:
            log.info("image generation failed (%s)", " | ".join(notes))
            busy = next((note for note in notes if "٤٥" in note), "")
            raise ImageError(busy or "مش قادر أولّد الصورة دلوقتي. جرّب تاني بعد شوية.")

    _remember(key, result)
    return result


class ImageIn(BaseModel):
    prompt: str
    style: str = "ai"          # ai | real
    width: int | None = None
    height: int | None = None
    seed: int | None = None


def _image_headers(provider: str, source: str | None, size: int) -> dict[str, str]:
    headers = {
        "Cache-Control": "private, max-age=86400",
        "X-Image-Provider": provider,
        "Content-Length": str(size),
    }
    if source:
        headers["X-Image-Source"] = source
    return headers


@router.get("/api/image")
async def image_bytes(
    _user=Depends(require_quota("image")),
    prompt: str = Query("", description="What the picture should show"),
    style: str = Query("ai", description="ai = generated, real = a real photo"),
    width: int | None = Query(None),
    height: int | None = Query(None),
    seed: int | None = Query(None),
):
    """The picture itself, drawn now (or taken from the cache)."""
    try:
        data, ctype, provider, source = await make_image(prompt, style, width, height, seed)
    except ImageInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ImageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return Response(content=data, media_type=ctype, headers=_image_headers(provider, source, len(data)))


@router.get("/api/image/{image_id}")
async def image_by_id(image_id: str):
    """The exact picture an earlier request produced, byte for byte."""
    found = _STORE.get(image_id)
    if not found:
        raise HTTPException(
            status_code=404,
            detail="الصورة دي مش متخزنة عندي خلاص. اطلبها تاني وأنا أعملها.",
        )
    data, ctype, provider, source = found
    return Response(content=data, media_type=ctype, headers=_image_headers(provider, source, len(data)))


@router.post("/api/image")
async def image_json(payload: ImageIn, _user=Depends(require_quota("image"))):
    """Generate a picture and hand back a link to that exact picture."""
    try:
        data, ctype, provider, source = await make_image(
            payload.prompt, payload.style, payload.width, payload.height, payload.seed
        )
    except ImageInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ImageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    image_id = _store_image(data, ctype, provider, source)
    width, height = image_size(data) or (_side(payload.width), _side(payload.height))
    return {
        "prompt": payload.prompt.strip(),
        "provider": provider,               # gemini | pollinations | wikimedia
        "image_url": f"/api/image/{image_id}",
        "image_id": image_id,
        "source_url": source,               # the article/file page, for real photos
        "mime": ctype,
        "bytes": len(data),
        "width": width,
        "height": height,
    }

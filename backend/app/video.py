"""Video pipeline for MH AI: topic -> script -> voice -> images -> rendered short.

The Render free instance (0.1 CPU, 512 MB) cannot encode video, so the heavy
lifting happens on GitHub Actions: this module writes the script with Gemini,
records the narration with Gemini TTS (voice: Achird, falling back to the
Egyptian edge voice the app already uses), finds one real photo per scene
(Pexels -> Unsplash -> Wikimedia Commons, whichever key is configured), then
dispatches .github/workflows/video.yml with a small JSON job spec.

The narration has to reach the runner somehow, so each scene's clip is attached
to a per-job GitHub release (public repo -> public download URL). The workflow
renders the short and uploads video.mp4 to the same release, which is the link
the app shows. Nothing is paid, and no key lives in the code: they come from
Render's environment.

Why one TTS call per video: Gemini's free tier allows only 10 TTS requests a
day per model, so a scene-per-call design would burn a whole day's budget on one
short. The narration goes out as a single take (scene breaks are sentence
breaks, which the voice pauses at anyway) and the runner splits it into scenes
on the real silences it finds, so captions still land on the words.
"""

from __future__ import annotations

import base64
import hmac
import json
import logging
import re
import secrets
import time

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from .ai import PROVIDERS
from .auth import require_quota
from .config import settings
from .voice import VoiceError, synthesize, tts_available

log = logging.getLogger("mh_ai.video")

GH_API = "https://api.github.com"
GH_UPLOAD = "https://uploads.github.com"
WIKIMEDIA_API = "https://commons.wikimedia.org/w/api.php"
PEXELS_API = "https://api.pexels.com/v1/search"
UNSPLASH_API = "https://api.unsplash.com/search/photos"

UA = "MH-AI/1.0 (video pipeline; +https://github.com/mhaieg2026/mh-ai)"
DEFAULT_SCENES = 6
ESTIMATED_CHARS_PER_SECOND = 13.5   # Egyptian Arabic speech, rough on purpose


router = APIRouter(dependencies=[Depends(require_quota("video"))])


class VideoError(RuntimeError):
    """Message is safe to show in the app."""


# ---------------------------------------------------------------- script ----

SCRIPT_PROMPT = """انت كاتب سكريبت لشورت يوتيوب بالعامية المصرية، مدته حوالي {seconds} ثانية.

الموضوع: {topic}

اكتب {scenes} مشاهد بالظبط. كل مشهد فيه تلات حقول:
- "narration": الجملة اللي هتتقال بصوت عالي. ٨ لـ ١٤ كلمة، عامية مصرية طبيعية زي حد بيحكي لصاحبه، من غير فصحى ومن غير كلام مكتوب.
- "caption": نص قصير يظهر على الشاشة، ٢ لـ ٥ كلمات، ممكن يكون أهم معلومة أو رقم.
- "image_query": اسم الموضوع بالإنجليزي زي ما بيتكتب في عنوان مقال (٣ لـ ٦ كلمات، أسماء محددة مش كلام عام زي "history" أو "facts"). ده اللي هنجيب بيه صورة فوتوغرافية حقيقية.

قواعد:
- أول مشهد يبدأ بهوك قوي يخلي الواحد يكمّل.
- آخر مشهد ينتهي بجملة تشجّع على المتابعة، من غير مبالغة.
- مفيش معلومة غلط أو تخمين: لو الرقم مش متأكد منه قول المعلومة من غير رقم.
- الكابشن مش تكرار حرفي للكلام.

رد بـ JSON بس بالشكل ده:
{{"title": "عنوان قصير للفيديو", "image_topic": "الموضوع بالإنجليزي في ٢-٤ كلمات (اسم المكان/الشيء بالظبط)", "scenes": [{{"narration": "...", "caption": "...", "image_query": "..."}}]}}"""


async def _gemini_json(prompt: str, timeout: int = 90) -> dict:
    key = settings.gemini_api_key
    if not key:
        raise VideoError("مفتاح Gemini مش مضبوط على السيرفر، فمش قادر أكتب السكريبت.")
    gem = PROVIDERS["gemini"]
    models = [gem.default_model, *gem.fallback_models]
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.9,
            "maxOutputTokens": 1600,
            "responseMimeType": "application/json",
        },
    }
    headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
    errors: list[str] = []
    async with httpx.AsyncClient(timeout=timeout) as client:
        for model in models:
            try:
                r = await client.post(f"{gem.base_url}/models/{model}:generateContent",
                                      headers=headers, json=body)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{model}: {exc}")
                continue
            if r.status_code == 200:
                try:
                    parts = r.json()["candidates"][0]["content"]["parts"]
                    text = "".join(p.get("text", "") for p in parts).strip()
                except (KeyError, IndexError):
                    errors.append(f"{model}: unexpected response")
                    continue
                data = _parse_json(text)
                if data:
                    return data
                errors.append(f"{model}: not JSON")
                continue
            if r.status_code in (401, 403):
                raise VideoError("مفتاح Gemini مرفوض، فمش قادر أكتب السكريبت.")
            errors.append(f"{model}: {r.status_code} {r.text[:120]}")
    log.warning("script generation failed: %s", " | ".join(errors))
    raise VideoError("معلش، مش قادر أكتب سكريبت دلوقتي. جرّب تاني بعد شوية.")


def _parse_json(text: str) -> dict | None:
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    for candidate in (text, text[text.find("{"): text.rfind("}") + 1]):
        try:
            data = json.loads(candidate)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(data, dict) and isinstance(data.get("scenes"), list) and data["scenes"]:
            return data
    return None


async def write_script(topic: str, seconds: int, scenes: int) -> dict:
    prompt = SCRIPT_PROMPT.format(topic=topic, seconds=seconds, scenes=scenes)
    data = await _gemini_json(prompt)
    clean: list[dict] = []
    for item in data["scenes"][:scenes]:
        narration = str(item.get("narration", "")).strip()
        if not narration:
            continue
        clean.append({
            "narration": narration,
            "caption": str(item.get("caption", "")).strip() or narration[:60],
            "image_query": str(item.get("image_query", "")).strip() or topic,
        })
    if not clean:
        raise VideoError("السكريبت طلع فاضي. جرّب موضوع تاني.")
    return {
        "title": str(data.get("title", topic)).strip()[:120],
        "image_topic": str(data.get("image_topic") or "").strip(),
        "scenes": clean,
    }


# ----------------------------------------------------------------- voice ----

async def narrate(scenes: list[dict]) -> dict:
    """The whole narration in one take - see the module docstring for why."""
    text = "\n".join(scene["narration"] for scene in scenes)
    try:
        audio, voice_name, mime = await synthesize(text, settings.video_voice)
    except VoiceError as exc:
        raise VideoError(
            "الفيديو مش متاح دلوقتي: الصوت (التعليق) مش شغال على السيرفر، "
            "ومن غيره مفيش فيديو. جرّب تاني بعد شوية."
        ) from exc
    return {"audio": audio, "mime": mime, "voice": voice_name}


# ---------------------------------------------------------------- images ----

async def _pexels(client: httpx.AsyncClient, query: str) -> list[tuple[str, str]]:
    if not settings.pexels_api_key:
        return []
    r = await client.get(PEXELS_API, params={"query": query, "orientation": "portrait",
                                             "per_page": 8},
                         headers={"Authorization": settings.pexels_api_key})
    if r.status_code != 200:
        return []
    out = []
    for photo in r.json().get("photos", []):
        url = photo.get("src", {}).get("portrait") or photo.get("src", {}).get("large2x")
        if url:
            out.append((str(photo.get("id")), url))
    return out


async def _unsplash(client: httpx.AsyncClient, query: str) -> list[tuple[str, str]]:
    if not settings.unsplash_access_key:
        return []
    r = await client.get(UNSPLASH_API, params={"query": query, "orientation": "portrait",
                                               "per_page": 8},
                         headers={"Authorization": f"Client-ID {settings.unsplash_access_key}"})
    if r.status_code != 200:
        return []
    return [(str(p.get("id")), p["urls"]["regular"])
            for p in r.json().get("results", []) if p.get("urls", {}).get("regular")]


def _usable(title: str, info: dict, min_width: int) -> bool:
    return (info.get("mime") in ("image/jpeg", "image/png")
            and (info.get("width") or 0) >= min_width)


async def _wikipedia(client: httpx.AsyncClient, query: str) -> list[tuple[str, str]]:
    """The lead photo of the matching article - usually a good modern picture."""
    params = {"action": "query", "format": "json", "generator": "search",
              "gsrsearch": query, "gsrlimit": 1, "prop": "pageimages",
              "piprop": "thumbnail", "pithumbsize": 1280}
    r = await client.get("https://en.wikipedia.org/w/api.php", params=params,
                         headers={"User-Agent": UA})
    if r.status_code != 200:
        return []
    out = []
    for page in ((r.json().get("query") or {}).get("pages") or {}).values():
        thumb = (page.get("thumbnail") or {}).get("source")
        if thumb:
            out.append((str(page.get("title", thumb)), thumb))
    return out


async def _wikimedia(client: httpx.AsyncClient, query: str) -> list[tuple[str, str]]:
    """Keyless: Commons search for bitmaps, best first (title, 1280px thumb)."""
    for attempt in range(2):
        params = {
            "action": "query", "format": "json", "generator": "search",
            "gsrsearch": f"filetype:bitmap photo {query}", "gsrnamespace": 6,
            "gsrlimit": 12, "prop": "imageinfo", "iiprop": "url|size|mime",
            "iiurlwidth": 1280,
        }
        r = await client.get(WIKIMEDIA_API, params=params, headers={"User-Agent": UA})
        if r.status_code == 200:
            pages = sorted(((r.json().get("query") or {}).get("pages") or {}).values(),
                           key=lambda p: p.get("index", 99))
            out = []
            for page in pages:
                info = (page.get("imageinfo") or [{}])[0]
                url = info.get("thumburl") or info.get("url")
                if url and _usable(page.get("title", ""), info, 1200):
                    out.append((str(page.get("title", url)), url))
            return out
        await asyncio.sleep(1.5 * (attempt + 1))   # the search backend is often busy
    return []


def _tokens(text: str) -> list[str]:
    return [w.lower() for w in re.findall(r"[A-Za-z]{4,}", text.replace("_", " "))]


async def find_images(queries: list[str], topic_hint: str = "") -> list[str | None]:
    """One *different* photo per scene, kept on the topic.

    Every scene must get its own picture: candidates are taken in order and any
    file already used is skipped. A candidate is preferred when its title shares
    a word with the topic ("Egypt", "Giza"), which is what keeps a Mexican
    pyramid out of a video about the Egyptian one; when nothing on-topic is left
    the search widens (scene query, scene + topic, topic alone) before falling
    back to the best unused picture.
    """
    must = _tokens(topic_hint)
    used: set[str] = set()
    picks: list[str | None] = []

    def key(title: str, url: str) -> str:
        name = title.split(":")[-1] if ":" in title else url.rsplit("/", 1)[-1]
        return re.sub(r"[^a-z0-9]", "", name.lower())[:60]

    async with httpx.AsyncClient(timeout=30, follow_redirects=True,
                                 headers={"User-Agent": UA}) as client:
        for query in queries:
            attempts = [query]
            if topic_hint and topic_hint.lower() not in query.lower():
                attempts.append(f"{query} {topic_hint}")
                attempts.append(topic_hint)
            choice: tuple[str, str] | None = None
            relaxed: tuple[str, str] | None = None
            for attempt_query in attempts:
                for finder in (_pexels, _unsplash, _wikipedia, _wikimedia):
                    try:
                        candidates = await finder(client, attempt_query)
                    except Exception as exc:  # noqa: BLE001
                        log.info("%s failed for %r: %s", finder.__name__, attempt_query, exc)
                        continue
                    for title, url in candidates:
                        k = key(title, url)
                        if k in used:
                            continue
                        on_topic = bool(must) and any(t in _tokens(title) for t in must)
                        if on_topic:
                            choice = (k, url)
                            break
                        if relaxed is None:
                            relaxed = (k, url)
                    if choice:
                        break
                if choice:
                    break
            pick = choice or relaxed
            if pick:
                used.add(pick[0])
                picks.append(pick[1])
            else:
                picks.append(None)
    return picks


# ---------------------------------------------------------------- github ----

def _gh_headers() -> dict[str, str]:
    if not settings.github_token:
        raise VideoError("توكن GitHub مش مضبوط على السيرفر، فمش قادر أشغّل الرندر.")
    return {
        "Authorization": f"Bearer {settings.github_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": UA,
    }


async def _create_release(client: httpx.AsyncClient, tag: str, job_id: str) -> int:
    r = await client.post(
        f"{GH_API}/repos/{settings.github_repo}/releases",
        headers=_gh_headers(),
        json={"tag_name": tag, "name": f"Video {job_id}", "prerelease": True,
              "body": "Auto-generated by MH AI (/api/video). Assets: scene audio + video.mp4."},
    )
    if r.status_code not in (200, 201):
        raise VideoError(f"مش قادر أعمل release على GitHub ({r.status_code}).")
    return int(r.json()["id"])


async def _upload_asset(client: httpx.AsyncClient, release_id: int, name: str,
                        content: bytes, mime: str) -> str:
    r = await client.post(
        f"{GH_UPLOAD}/repos/{settings.github_repo}/releases/{release_id}/assets",
        params={"name": name},
        headers={**_gh_headers(), "Content-Type": mime},
        content=content,
    )
    if r.status_code not in (200, 201):
        raise VideoError(f"مش قادر أرفع الملف على GitHub ({r.status_code}).")
    return r.json().get("browser_download_url", "")


async def _dispatch(client: httpx.AsyncClient, spec: dict) -> None:
    payload = base64.b64encode(json.dumps(spec, ensure_ascii=False).encode()).decode()
    r = await client.post(
        f"{GH_API}/repos/{settings.github_repo}/actions/workflows/"
        f"{settings.video_workflow}/dispatches",
        headers=_gh_headers(),
        json={"ref": settings.github_branch, "inputs": {"spec": payload}},
    )
    if r.status_code not in (200, 204):
        raise VideoError(f"مش قادر أشغّل الـworkflow ({r.status_code}: {r.text[:120]}).")


def video_url(tag: str) -> str:
    return f"https://github.com/{settings.github_repo}/releases/download/{tag}/video.mp4"


# ------------------------------------------------------------------ flow ----

JOBS: dict[str, dict] = {}
JOBS_MAX = 50      # keep the newest jobs only: this dict lives in RAM on a 512 MB box


async def produce_video(topic: str, seconds: int | None = None,
                        scenes: int | None = None) -> dict:
    topic = topic.strip()
    if not topic:
        raise VideoError("اكتب الموضوع الأول.")
    seconds = seconds or settings.video_seconds
    scenes = scenes or DEFAULT_SCENES
    job_id = f"{int(time.time())}-{secrets.token_hex(3)}"
    tag = f"video-{job_id}"
    started = time.time()

    script = await write_script(topic, seconds, scenes)
    log.info("job %s: %d scenes", job_id, len(script["scenes"]))

    clip = await narrate(script["scenes"])
    images = await find_images([s["image_query"] for s in script["scenes"]],
                               script.get("image_topic") or "")

    estimated = sum(len(s["narration"]) / ESTIMATED_CHARS_PER_SECOND for s in script["scenes"])

    spec = {
        "job_id": job_id,
        "release_tag": tag,
        "title": script["title"],
        "topic": topic,
        "width": 1080,
        "height": 1920,
        "fps": 30,
        "audio_clips": [],
        "scenes": [
            {
                "index": i,
                "caption": scene["caption"],
                "narration": scene["narration"],
                "image_url": image,
                "weight": len(scene["narration"]),
            }
            for i, (scene, image) in enumerate(zip(script["scenes"], images))
        ],
    }

    async with httpx.AsyncClient(timeout=120, follow_redirects=True) as client:
        release_id = await _create_release(client, tag, job_id)
        ext = "wav" if clip["mime"] == "audio/wav" else "mp3"
        spec["audio_clips"].append(
            await _upload_asset(client, release_id, f"narration.{ext}",
                                clip["audio"], clip["mime"])
        )
        await _dispatch(client, spec)

    result = {
        "job_id": job_id,
        "title": script["title"],
        "status": "rendering",
        "estimated_duration": round(estimated, 1),
        "voice": clip["voice"],
        "scenes": [
            {"caption": s["caption"], "image": s["image_url"]}
            for s in spec["scenes"]
        ],
        "video_url": video_url(tag),
        "release_url": f"https://github.com/{settings.github_repo}/releases/tag/{tag}",
        "run_url": f"https://github.com/{settings.github_repo}/actions/workflows/{settings.video_workflow}",
        "took_seconds": round(time.time() - started, 1),
    }
    JOBS[job_id] = result
    while len(JOBS) > JOBS_MAX:
        JOBS.pop(next(iter(JOBS)))
    log.info("job %s dispatched in %.1fs", job_id, result["took_seconds"])
    return result


async def job_status(job_id: str) -> dict:
    if not re.fullmatch(r"[0-9]{6,}-[0-9a-f]{4,}", job_id):
        raise VideoError("رقم الشغلانة مش صحيح.")
    tag = f"video-{job_id}"
    url = video_url(tag)
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
        r = await client.head(url, headers={"User-Agent": UA})
    ready = r.status_code == 200
    known = JOBS.get(job_id, {})
    return {
        "job_id": job_id,
        "status": "ready" if ready else "rendering",
        "video_url": url,
        "size_bytes": int(r.headers.get("content-length", 0)) if ready else None,
        **({"title": known.get("title")} if known else {}),
    }


# ------------------------------------------------------------------ routes ---


class VideoIn(BaseModel):
    topic: str
    seconds: int | None = None      # target length, default 30
    scenes: int | None = None       # default 6


def _check_key(request: Request) -> None:
    """Optional shared secret: only enforced when VIDEO_API_KEY is set."""
    if not settings.video_api_key:
        return
    sent = request.headers.get("x-api-key", "")
    try:
        ok = hmac.compare_digest(sent, settings.video_api_key)
    except TypeError:      # compare_digest needs two ASCII-only strings
        ok = False
    if not ok:
        raise HTTPException(status_code=401, detail="مفتاح الـAPI غلط.")


@router.post("/api/video")
async def make_video(payload: VideoIn, request: Request):
    """Topic in, rendered short out.

    Gemini writes the script and records the narration (voice: Achird), one real
    photo per scene, then the GitHub Actions render is dispatched. The download
    link comes back immediately; the file shows up when the run finishes
    (2-4 minutes) - poll GET /api/video/{job_id} for that.
    """
    _check_key(request)
    if not settings.github_token:
        raise HTTPException(
            status_code=503,
            detail="الفيديو مش متاح دلوقتي: رندر الفيديو مش مربوط على السيرفر.",
        )
    if not await tts_available():
        raise HTTPException(
            status_code=503,
            detail="الفيديو مش متاح دلوقتي: التعليق الصوتي مش شغال على السيرفر.",
        )
    try:
        return await produce_video(payload.topic, payload.seconds, payload.scenes)
    except VideoError as exc:
        log.warning("video failed: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/api/video/{job_id}")
async def video_status(job_id: str):
    try:
        return await job_status(job_id)
    except VideoError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

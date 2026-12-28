"""Web search for MH AI, from free sources that need no key and no account.

Three providers are asked in parallel and their answers are merged:

* SearXNG  - a key-less meta search (its JSON API), general web results.
* Wikipedia - article summaries in Arabic or English, with the page picture.
* DuckDuckGo - its instant-answer API, for a short factual summary.

Every result says where it came from (`source`), so the app can show the source
next to the link. If one provider is down the others still answer; only when
all of them fail does the endpoint return an error.

Search engines change and public instances come and go, so the SearXNG hosts
are tried in order and a failure just moves to the next one. Wikipedia and
DuckDuckGo are stable public APIs and carry the search when no instance answers.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import time
import urllib.parse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from .auth import require_quota

log = logging.getLogger("mh_ai.search")

router = APIRouter(dependencies=[Depends(require_quota("search"))])

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
# Wikimedia asks for a descriptive agent; a browser string from a server gets a 403.
WIKI_UA = "MHAI/1.0 (+https://github.com/mhaieg2026/mh-ai)"
ARABIC = re.compile(r"[\u0600-\u06FF]")
TAGS = re.compile(r"<[^>]+>")

# Key-less SearXNG instances, tried in order. Any one of them can be down or
# rate-limited; the next one is used instead.
SEARX_INSTANCES = (
    "https://searxng.world",
    "https://searx.work",
    "https://search.hbubli.cc",
)

MAX_RESULTS = 12
MAX_QUERY_CHARS = 400


class SearchError(Exception):
    """A short Egyptian-Arabic message the app can show as-is."""


class SearchInputError(SearchError):
    """The query itself is unusable: a 400, not a 502."""


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(TAGS.sub(" ", text or ""))).strip()


def _lang(query: str) -> str:
    return "ar" if ARABIC.search(query) else "en"


async def _searx(query: str, limit: int, client: httpx.AsyncClient) -> list[dict]:
    """General web results from the first SearXNG instance that answers."""
    params = {"q": query, "format": "json", "language": _lang(query), "safesearch": "1"}
    last_error = ""
    for base in SEARX_INSTANCES:
        try:
            res = await client.get(f"{base}/search", params=params, headers={"User-Agent": UA})
        except httpx.HTTPError as exc:
            last_error = f"{base}: {exc.__class__.__name__}"
            continue
        if res.status_code != 200:
            last_error = f"{base}: HTTP {res.status_code}"
            continue
        try:
            data = res.json()
        except Exception:
            last_error = f"{base}: not JSON"
            continue
        out: list[dict] = []
        for item in data.get("results", []) or []:
            url = item.get("url") or ""
            title = _clean(item.get("title", ""))
            if not url.startswith("http") or not title:
                continue
            out.append(
                {
                    "title": title,
                    "url": url,
                    "snippet": _clean(item.get("content", ""))[:280],
                    "source": "web",
                }
            )
            if len(out) >= limit:
                break
        if out:
            return out
        last_error = f"{base}: empty"
    raise RuntimeError(last_error or "no searx instance answered")


async def _wikipedia(query: str, limit: int, client: httpx.AsyncClient) -> list[dict]:
    """Articles with their intro and picture: the reliable half of every search."""
    lang = _lang(query)
    api = f"https://{lang}.wikipedia.org/w/api.php"
    search = {
        "action": "query",
        "list": "search",
        "srsearch": query,
        "srlimit": min(limit, 5),
        "format": "json",
        "utf8": 1,
    }
    res = await client.get(api, params=search, headers={"User-Agent": WIKI_UA})
    if res.status_code != 200:
        raise RuntimeError(f"wikipedia HTTP {res.status_code}")
    hits = (res.json().get("query", {}) or {}).get("search", []) or []
    titles = [hit.get("title", "") for hit in hits if hit.get("title")]
    if not titles:
        return []

    info = {
        "action": "query",
        "titles": "|".join(titles),
        "prop": "extracts|pageimages",
        "exintro": 1,
        "explaintext": 1,
        "piprop": "thumbnail",
        "pithumbsize": 480,
        "redirects": 1,
        "format": "json",
    }
    detail = await client.get(api, params=info, headers={"User-Agent": WIKI_UA})
    pages = {}
    if detail.status_code == 200:
        pages = (detail.json().get("query", {}) or {}).get("pages", {}) or {}
    by_title = {page.get("title", ""): page for page in pages.values()}

    out: list[dict] = []
    for title in titles:
        page = by_title.get(title, {})
        item = {
            "title": title,
            "url": f"https://{lang}.wikipedia.org/wiki/{urllib.parse.quote(title.replace(' ', '_'))}",
            "snippet": _clean(page.get("extract", ""))[:280],
            "source": "wikipedia",
        }
        thumb = (page.get("thumbnail") or {}).get("source")
        if thumb:
            item["image"] = thumb
        out.append(item)
    return out


async def _duckduckgo(query: str, limit: int, client: httpx.AsyncClient) -> list[dict]:
    """DuckDuckGo's instant answer: a one-paragraph summary plus related links."""
    params = {"q": query, "format": "json", "no_html": 1, "skip_disambig": 1}
    res = await client.get("https://api.duckduckgo.com/", params=params, headers={"User-Agent": UA})
    if res.status_code != 200:
        raise RuntimeError(f"duckduckgo HTTP {res.status_code}")
    data = res.json()

    out: list[dict] = []
    abstract = _clean(data.get("AbstractText", ""))
    abstract_url = data.get("AbstractURL", "")
    if abstract and abstract_url:
        out.append(
            {
                "title": _clean(data.get("Heading") or query),
                "url": abstract_url,
                "snippet": abstract[:280],
                "source": "duckduckgo",
            }
        )

    def walk(topics):
        for topic in topics or []:
            if isinstance(topic, dict) and topic.get("Topics"):
                yield from walk(topic["Topics"])
            elif isinstance(topic, dict) and topic.get("FirstURL"):
                yield topic

    for topic in walk(data.get("RelatedTopics")):
        if len(out) >= limit:
            break
        text = _clean(topic.get("Text", ""))
        out.append(
            {
                "title": text[:120],
                "url": topic.get("FirstURL", ""),
                "snippet": text[:280],
                "source": "duckduckgo",
            }
        )
    return [item for item in out if item["url"] and item["title"]]


def _domain(url: str) -> str:
    try:
        host = urllib.parse.urlparse(url).netloc.lower()
    except Exception:
        return ""
    return host[4:] if host.startswith("www.") else host


# Words that carry no topic in Arabic or English, so they never count as a match.
STOPWORDS = {
    "من", "هو", "هي", "في", "على", "عن", "الى", "إلى", "ما", "ماذا", "هل", "لماذا",
    "كيف", "متى", "اين", "أين", "كان", "كانت", "هذا", "هذه", "ذلك", "التي", "الذي",
    "مع", "او", "أو", "و", "ثم", "كل", "بعد", "قبل", "بين", "عند", "قد", "لا", "نعم",
    "the", "and", "for", "with", "who", "what", "when", "where", "why", "how", "was",
    "were", "is", "are", "of", "in", "on", "to", "a", "an", "does", "did",
}
DIACRITICS = re.compile(r"[\u064B-\u0652\u0670\u0640]")


def _normalize(text: str) -> str:
    """Loose Arabic/English form, so a match does not depend on spelling details."""
    text = DIACRITICS.sub("", text or "")
    text = re.sub("[أإآ]", "ا", text)
    text = text.replace("ة", "ه").replace("ى", "ي").replace("ؤ", "و").replace("ئ", "ي")
    return text.lower()


def _keywords(query: str) -> list[str]:
    words = re.split(r"[^\w\u0600-\u06FF]+", _normalize(query))
    return [word for word in words if len(word) > 2 and word not in STOPWORDS]


def _relevant(item: dict, keywords: list[str]) -> bool:
    """A result must mention something the question is about."""
    if not keywords:
        return True
    haystack = _normalize(f"{item.get('title', '')} {item.get('snippet', '')}")
    return any(word in haystack for word in keywords)


def _merge(groups: list[list[dict]], limit: int) -> list[dict]:
    merged: list[dict] = []
    seen: set[str] = set()
    for group in groups:
        for item in group:
            key = item["url"].rstrip("/").lower()
            if key in seen:
                continue
            seen.add(key)
            item["domain"] = _domain(item["url"])
            merged.append(item)
            if len(merged) >= limit:
                return merged
    return merged


async def web_search(query: str, limit: int = 8, lang: str | None = None) -> dict:
    text = (query or "").strip()
    if len(text) < 2:
        raise SearchInputError("اكتب اللي عايز تدور عليه الأول.")
    text = text[:MAX_QUERY_CHARS]
    limit = max(1, min(MAX_RESULTS, int(limit or 8)))

    started = time.monotonic()
    providers: dict[str, object] = {}
    async with httpx.AsyncClient(timeout=25, follow_redirects=True) as client:
        jobs = {
            "web": _searx(text, limit, client),
            "wikipedia": _wikipedia(text, limit, client),
            "duckduckgo": _duckduckgo(text, limit, client),
        }
        settled = await asyncio.gather(*jobs.values(), return_exceptions=True)

    found: dict[str, list[dict]] = {"web": [], "wikipedia": [], "duckduckgo": []}
    for name, outcome in zip(jobs.keys(), settled):
        if isinstance(outcome, Exception):
            providers[name] = f"error: {outcome}"
            log.warning("search provider %s failed: %s", name, outcome)
            continue
        providers[name] = len(outcome)
        found[name] = outcome

    # Keep room for Wikipedia and the instant answer: they carry the summary and
    # the picture, which plain web links do not.
    ddg_keep = min(1, len(found["duckduckgo"]))
    wiki_keep = min(3, len(found["wikipedia"]), max(0, limit - ddg_keep))
    web_keep = max(0, limit - wiki_keep - ddg_keep)
    groups = [
        found["web"][:web_keep],
        found["wikipedia"][:wiki_keep],
        found["duckduckgo"][:ddg_keep],
        found["web"][web_keep:],
        found["wikipedia"][wiki_keep:],
        found["duckduckgo"][ddg_keep:],
    ]

    merged = _merge(groups, limit)
    keywords = _keywords(text)
    results = [item for item in merged if _relevant(item, keywords)]
    dropped = len(merged) - len(results)
    if dropped:
        log.info("search dropped %s off-topic results for %r (keywords: %s)", dropped, text, keywords)

    # Nothing relevant from the web: keep the Wikipedia answers, which come from
    # its own keyword search and are on topic by construction.
    if not results:
        results = [item for item in _merge([found["wikipedia"]], limit)][:limit]
    if not results:
        raise SearchError("معلش، مفيش نتايج واضحة للسؤال ده دلوقتي. جرّب كلمات تانية.")

    summary = next(
        (item["snippet"] for item in results if item["source"] == "duckduckgo" and len(item["snippet"]) > 80),
        "",
    )
    answer = await _answer(text, results, summary)
    return {
        "query": text,
        "lang": lang or _lang(text),
        "answer": answer,
        "results": results,
        "summary": answer or summary,      # kept for older clients
        "sources": [item["url"] for item in results[:3]],
        "providers": providers,
        "filtered_out": dropped,
        "took_ms": int((time.monotonic() - started) * 1000),
    }


ANSWER_INSTRUCTIONS = """\
انت بترد على سؤال المستخدم بالعامية المصرية باستخدام نتايج البحث اللي تحت بس.
قواعد:
- ابدأ بالإجابة نفسها في أول سطر (رقم أو حقيقة أو خلاصة)، مش بمقدمة.
- استخدم النتايج اللي تحت بس. لو النتايج مش فيها الإجابة، قول بصراحة: «النتايج اللي لقيتها مش فيها الإجابة دي».
- متخترعش رقم ولا سعر ولا تاريخ.
- ٣ أسطر بالكتير، واذكر اسم الموقع اللي جبت منه المعلومة بين قوسين.
- لو السؤال عن سعر أو نتيجة متغيرة (دولار، ذهب، مباراة)، قول إن الأرقام بتتغير ولازم يتأكد من مصدر لحظي.
"""


async def _answer(query: str, results: list[dict], fallback: str) -> str:
    """A short answer built from the results, with the source named.

    Links alone are not an answer: the user asked a question. The chat model
    summarises the snippets it was given, and if no model is reachable the best
    snippet is returned unchanged rather than nothing.
    """
    if not results:
        return fallback
    lines = []
    for item in results[:5]:
        snippet = (item.get("snippet") or "").strip()
        if not snippet:
            continue
        lines.append(f"- {item.get('title', '')} ({item.get('domain', '')}): {snippet}")
    if not lines:
        return fallback
    try:
        from .ai import generate_reply

        reply, _ = await generate_reply(
            "السؤال: " + query + "\n\nنتايج البحث:\n" + "\n".join(lines),
            extra=ANSWER_INSTRUCTIONS,
        )
        text = (reply or "").strip()
        if text and ARABIC.search(text):
            return text[:900]
    except Exception as exc:
        log.warning("search answer failed: %s", exc)
    return fallback


class SearchIn(BaseModel):
    query: str
    limit: int = 8
    lang: str | None = None


@router.get("/api/search")
async def search_get(q: str = Query(..., description="What to look for"), limit: int = Query(8)):
    """Search the web and return results with their sources."""
    try:
        return await web_search(q, limit)
    except SearchInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SearchError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/api/search")
async def search_post(payload: SearchIn):
    """Same as GET /api/search, for clients that send a JSON body."""
    try:
        return await web_search(payload.query, payload.limit, payload.lang)
    except SearchInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SearchError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

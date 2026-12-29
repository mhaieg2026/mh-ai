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
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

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

CAIRO = ZoneInfo("Africa/Cairo")

# The Central Bank of Egypt publishes the official rates on one page. It is the
# authority for "what is the dollar today", so it is read before anything else.
CBE_URL = "https://www.cbe.org.eg/en/economic-research/statistics/exchange-rates"
# Each entry: what a user may type -> (row name on the CBE page, Arabic label).
# Matching is exact on the row name and there is no fallback to the dollar:
# answering a question about the Turkish lira with the dollar's rate is worse
# than saying there is no official rate for it.
CURRENCY_NAMES: dict[str, tuple[str, str]] = {
    "دولار امريكي": ("US Dollar", "الدولار الأمريكي"),
    "دولار": ("US Dollar", "الدولار الأمريكي"),
    "يورو": ("Euro", "اليورو"),
    "جنيه استرليني": ("Pound Sterling", "الجنيه الإسترليني"),
    "استرليني": ("Pound Sterling", "الجنيه الإسترليني"),
    "استرلينى": ("Pound Sterling", "الجنيه الإسترليني"),
    "ريال سعودي": ("Saudi Riyal", "الريال السعودي"),
    "ريال": ("Saudi Riyal", "الريال السعودي"),
    "درهم اماراتي": ("UAE Dirham", "الدرهم الإماراتي"),
    "درهم": ("UAE Dirham", "الدرهم الإماراتي"),
    "دينار كويتي": ("Kuwaiti Dinar", "الدينار الكويتي"),
    "فرنك": ("Swiss Franc", "الفرنك السويسري"),
    "ين ياباني": ("Japanese Yen", "الين الياباني"),
    "ين": ("Japanese Yen", "الين الياباني"),
}
# The CBE page quotes some currencies per 100 (e.g. «Japanese Yen 100»); the
# unit has to be said out loud or the number reads 100 times too small.
UNIT_RE = re.compile(r"^(?P<name>.+?)\s+(?P<unit>\d{2,4})$")
PRICE_WORDS = re.compile(
    r"سعر|أسعار|اسعار|بكام|سعر الصرف|الدولار|اليورو|الذهب|الفضة|ريال|درهم|دينار|فرنك|"
    r"\bprice\b|\brate\b|exchange rate",
    re.I,
)
NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
NEWS_MAX_AGE_HOURS = 48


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


def _is_price_query(text: str) -> bool:
    """Is the user asking for a price or a rate (something that goes stale)?"""
    return bool(PRICE_WORDS.search(text or ""))


def _has_number(text: str) -> bool:
    return bool(NUMBER.search(text or ""))


def _parse_cbe(html_text: str) -> tuple[list[dict], str]:
    """Read the official rate table: (rows, last updated)."""
    rows: list[dict] = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", html_text or "", re.S | re.I):
        cells = [
            re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", cell)).strip()
            for cell in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S | re.I)
        ]
        if len(cells) < 3:
            continue
        name, buy, sell = cells[0], cells[1], cells[2]
        if not name or not NUMBER.search(buy) or not NUMBER.search(sell):
            continue
        rows.append({"name": name, "buy": buy, "sell": sell})
    updated = ""
    found = re.search(r"Last Updated:?\s*([0-9]{1,2}\s+\w{3,9}\s+[0-9]{4})", html_text or "", re.I)
    if found:
        updated = found.group(1)
    return rows, updated


def _wanted_currencies(query: str) -> list[tuple[str, str]]:
    """(row name, Arabic label) for every currency the question names, longest
    phrase first so «ريال سعودي» wins over «ريال»."""
    found: list[tuple[str, str]] = []
    for word in sorted(CURRENCY_NAMES, key=len, reverse=True):
        name, label = CURRENCY_NAMES[word]
        if word in query and (name, label) not in found:
            found.append((name, label))
    return found


def _row_for(rows: list[dict], name: str) -> dict | None:
    """The exact row for that currency, or None. Never substitutes another."""
    for row in rows:
        base = UNIT_RE.sub(r"\g<name>", row["name"]).strip()
        if base.lower() == name.lower():
            return row
    return None


async def _cbe_rates(query: str, client: httpx.AsyncClient) -> list[dict]:
    """The Central Bank's official rate for the currency the question is about."""
    # The Central Bank page answers a descriptive agent with a 269-byte stub; a
    # browser string gets the real table.
    res = await client.get(CBE_URL, headers={"User-Agent": UA})
    if res.status_code != 200:
        raise RuntimeError(f"cbe HTTP {res.status_code}")
    rows, updated = _parse_cbe(res.text)
    if not rows:
        raise RuntimeError("cbe table not readable")
    out: list[dict] = []
    wanted = _wanted_currencies(query)
    for name, label in wanted:
        row = _row_for(rows, name)
        if row is None:
            continue
        unit_match = UNIT_RE.match(row["name"])
        unit = unit_match.group("unit") if unit_match else ""
        per = f"لكل {unit} " if unit else ""
        out.append(
            {
                "title": f"سعر {label} الرسمي (البنك المركزي المصري)",
                "url": CBE_URL,
                "snippet": f"شراء {row['buy']} — بيع {row['sell']} جنيه {per}{label}"
                + (f" (آخر تحديث {updated})" if updated else ""),
                "source": "cbe",
                "currency": label,
                "unit": unit,
                "published_at": updated or None,
            }
        )
    if not out and wanted:
        # The table was read and this currency is simply not on it. That is a
        # fact worth saying, and different from "I could not reach the bank".
        return [
            {
                "source": "cbe_missing",
                "title": "مفيش سعر رسمي للعملة دي",
                "url": CBE_URL,
                "snippet": "",
                "published_at": updated or None,
            }
        ]
    return out


def _parse_news(
    xml_text: str, max_age_hours: int = NEWS_MAX_AGE_HOURS, now: datetime | None = None
) -> list[dict]:
    """Read a Google News RSS feed, dropping anything older than the window."""
    moment = now or datetime.now(timezone.utc)
    try:
        root = ET.fromstring(xml_text)
    except Exception:
        return []
    out: list[dict] = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        published = (item.findtext("pubDate") or "").strip()
        source = (item.findtext("source") or "").strip()
        if not title or not link:
            continue
        when: datetime | None = None
        try:
            when = parsedate_to_datetime(published)
        except Exception:
            when = None
        if when is not None:
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if (moment - when).total_seconds() / 3600 > max_age_hours:
                continue
        out.append(
            {
                "title": title,
                "url": link,
                "snippet": (f"{source} — " if source else "") + published,
                "source": "news",
                "published_at": when.isoformat() if when else None,
            }
        )
    return out


async def _google_news(
    query: str, limit: int, client: httpx.AsyncClient, max_age_hours: int = NEWS_MAX_AGE_HOURS
) -> list[dict]:
    """Recent news for a query, filtered to the last `max_age_hours`."""
    params = {"q": query, "hl": "ar", "gl": "EG", "ceid": "EG:ar"}
    res = await client.get(
        "https://news.google.com/rss/search", params=params, headers={"User-Agent": UA}
    )
    if res.status_code != 200:
        raise RuntimeError(f"news HTTP {res.status_code}")
    return _parse_news(res.text, max_age_hours)[:limit]


GOOGLE_NEWS_HOSTS = {"news.google.com"}


def _source_urls(results: list[dict], limit: int = 3) -> list[str]:
    """Links for the answer, real articles first.

    A Google News link is a wrapper around a search page, not the article the
    answer came from, so it only appears when nothing else is available.
    """
    urls = [item["url"] for item in results if item.get("url")]
    direct = [url for url in urls if _domain(url) not in GOOGLE_NEWS_HOSTS]
    wrapped = [url for url in urls if _domain(url) in GOOGLE_NEWS_HOSTS]
    return (direct + wrapped)[:limit]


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
    price = _is_price_query(text)
    providers: dict[str, object] = {}
    async with httpx.AsyncClient(timeout=25, follow_redirects=True) as client:
        jobs = {
            "web": _searx(text, limit, client),
            "wikipedia": _wikipedia(text, limit, client),
            "duckduckgo": _duckduckgo(text, limit, client),
        }
        if price:
            # Prices go stale, so a price question also asks the official source
            # and the last two days of news, and the query carries the year.
            year = datetime.now(CAIRO).year
            jobs["cbe"] = _cbe_rates(text, client)
            jobs["news"] = _google_news(f"{text} {year}", limit, client)
        settled = await asyncio.gather(*jobs.values(), return_exceptions=True)

    found: dict[str, list[dict]] = {
        "web": [], "wikipedia": [], "duckduckgo": [], "cbe": [], "news": []
    }
    for name, outcome in zip(jobs.keys(), settled):
        if isinstance(outcome, Exception):
            providers[name] = f"error: {outcome}"
            log.warning("search provider %s failed: %s", name, outcome)
            continue
        providers[name] = len(outcome)
        found[name] = outcome

    # Official rates first, then the freshest news, then the web and Wikipedia.
    official = found["cbe"][:2]
    news_keep = min(3, len(found["news"])) if price else 0
    ddg_keep = min(1, len(found["duckduckgo"]))
    wiki_keep = min(3, len(found["wikipedia"]), max(0, limit - ddg_keep - news_keep))
    web_keep = max(0, limit - wiki_keep - ddg_keep - news_keep - len(official))
    groups = [
        official,
        found["news"][:news_keep],
        found["web"][:web_keep],
        found["wikipedia"][:wiki_keep],
        found["duckduckgo"][:ddg_keep],
        found["news"][news_keep:],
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

    if price:
        # A price question needs a number from the right source. The official
        # rate, when it exists for exactly this currency, is the answer word for
        # word; when the currency is simply not on the official table, say that;
        # and when nothing carries a number, say that too instead of dressing up
        # an old article as today's price.
        official_items = [item for item in results if item.get("source") == "cbe"]
        missing = any(item.get("source") == "cbe_missing" for item in results)
        results = [item for item in results if item.get("source") != "cbe_missing"]
        named = _wanted_currencies(text)
        if official_items:
            answer = "؛ ".join(item["snippet"] for item in official_items[:2])
            answer += ". الأرقام دي رسمية من البنك المركزي المصري."
            if any(item.get("source") == "news" for item in results):
                answer += " وأي رقم تاني تحت من الأخبار ده سعر سوق، مش رسمي."
            if len(official_items) > 1:
                answer += " (سعر صرف مباشر بين العملتين مش منشور رسميًا، فده سعر كل واحدة بالجنيه.)"
        elif missing:
            labels = " و".join(label for _, label in named)
            return {
                "query": text,
                "lang": lang or _lang(text),
                "answer": f"مفيش سعر رسمي لـ{labels} عند البنك المركزي المصري، "
                "ومش هحطلك سعر عملة تانية مكانه.",
                "results": results[:limit],
                "summary": "",
                "sources": _source_urls(results),
                "providers": providers,
                "filtered_out": dropped,
                "took_ms": int((time.monotonic() - started) * 1000),
            }
        elif not any(_has_number(item.get("snippet") or "") for item in results):
            return {
                "query": text,
                "lang": lang or _lang(text),
                "answer": "مالقيتش سعر محدّث دلوقتي. الأرقام اللي لقيتها قديمة أو مش من مصدر موثوق، "
                "فمش هقولك رقم مش مضمون — جرّب تسأل تاني بعد شوية.",
                "results": results[:limit],
                "summary": "",
                "sources": _source_urls(results),
                "providers": providers,
                "filtered_out": dropped,
                "took_ms": int((time.monotonic() - started) * 1000),
            }
        else:
            answer = await _answer(text, results, summary)
    else:
        answer = await _answer(text, results, summary)
    return {
        "query": text,
        "lang": lang or _lang(text),
        "answer": answer,
        "results": results,
        "summary": answer or summary,      # kept for older clients
        "sources": _source_urls(results),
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
- لو طلب «تقرير» أو «تفاصيل» أو «إيه اللي حصل»: خد راحتك لحد ١٠ سطور، كل سطر معلومة
  مختلفة من مصدر مختلف مع اسم المصدر. متكررش نفس الخبر بصيغ مختلفة ومتحشيش.
- لو لينك الخبر من Google News، اذكر اسم الجريدة المكتوب في عنوان الخبر نفسه، مش «Google News».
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

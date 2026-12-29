"""يتصرّف بدالك على النت: يفتح صفحة، يقرا محتواها الحقيقي، ويقارن.

البحث بيرجّع مقتطفات. الميزة دي بتكمّله: بتفتح اللينك نفسه وتجيب النص والعنوان
والأسعار واللينكات اللي جوّه الصفحة، عشان الوكيل يقدر يقارن عروض ويجاوب بدليل
مش بتخمين.

مفيش دفع ومفيش إرسال هنا: الصفحة بتتقرا بس. أي شراء أو حجز حقيقي محتاج وسيلة
دفع، وده مقفول بقصد.
"""

from __future__ import annotations

import html
import ipaddress
import re
import socket
import urllib.parse
from typing import Any

import httpx

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

MAX_BYTES = 1_500_000
MAX_TEXT = 6000
MAX_LINKS = 15

TAGS = re.compile(r"<[^>]+>")
SCRIPT = re.compile(r"<(script|style|noscript|svg)\b.*?</\1>", re.S | re.I)
TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
META = re.compile(
    r'<meta[^>]+(?:property|name)=["\'](?:og:title|og:description|description)["\'][^>]+'
    r'content=["\'](.*?)["\']',
    re.S | re.I,
)
LINK = re.compile(r'<a\b[^>]*href=["\'](.*?)["\'][^>]*>(.*?)</a>', re.S | re.I)
PRICE = re.compile(
    r"(?:[$€£]|USD|EUR|EGP|ج\.م|جنيه)\s?\d[\d.,]*|\d[\d.,]*\s?(?:ج\.م|جنيه|ريال|درهم|دولار)",
    re.I,
)
SPACE = re.compile(r"[ \t\r\f\v]+")
BLANKS = re.compile(r"\n{3,}")
PRIVATE_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "metadata.google.internal"}


class PageBlocked(Exception):
    """الرابط مش مسموح (شبكة داخلية أو بروتوكول غير http)."""


def _clean_url(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        raise PageBlocked("مفيش لينك.")
    if not text.startswith(("http://", "https://")):
        text = "https://" + text
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise PageBlocked("اللينك مش صفحة على النت.")
    host = parsed.hostname.lower()
    if host in PRIVATE_HOSTS or host.endswith(".local") or host.endswith(".internal"):
        raise PageBlocked("اللينك ده مش صفحة عامة.")
    # A hostname that resolves inside the network is refused too, so a link
    # cannot be used to reach the server's own services.
    try:
        for info in socket.getaddrinfo(host, None):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                raise PageBlocked("اللينك ده مش صفحة عامة.")
    except socket.gaierror:
        raise PageBlocked("اللينك مش راضي يفتح.") from None
    return urllib.parse.urlunsplit(parsed)


def _text_of(raw_html: str) -> str:
    body = SCRIPT.sub(" ", raw_html)
    body = re.sub(r"<br\s*/?>|</p>|</div>|</li>|</h[1-6]>", "\n", body, flags=re.I)
    body = TAGS.sub(" ", body)
    body = html.unescape(body)
    body = SPACE.sub(" ", body)
    body = "\n".join(line.strip() for line in body.splitlines())
    return BLANKS.sub("\n\n", body).strip()


def _links_of(raw_html: str, base: str) -> list[dict[str, str]]:
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for href, label in LINK.findall(raw_html):
        href = html.unescape(href).strip()
        if href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        url = urllib.parse.urljoin(base, href)
        if not url.startswith(("http://", "https://")) or url in seen:
            continue
        text = _text_of(label)[:90]
        if not text:
            continue
        seen.add(url)
        out.append({"title": text, "url": url})
        if len(out) >= MAX_LINKS:
            break
    return out


def _prices_of(text: str) -> list[str]:
    found: list[str] = []
    for match in PRICE.findall(text):
        value = match.strip()
        if value not in found:
            found.append(value)
        if len(found) >= 12:
            break
    return found


async def open_page(url: str, max_chars: int = MAX_TEXT) -> dict[str, Any]:
    """افتح صفحة على النت وهات محتواها: العنوان، النص، الأسعار، اللينكات."""
    target = _clean_url(url)
    cap = max(400, min(MAX_TEXT, int(max_chars or MAX_TEXT)))
    async with httpx.AsyncClient(timeout=25, follow_redirects=True, headers={"User-Agent": UA}) as client:
        response = await client.get(target)
        final = str(response.url)
        _clean_url(final)  # redirects are checked as well as the first hop
        ctype = response.headers.get("content-type", "")
        raw = response.content[:MAX_BYTES]
    if "html" not in ctype and "xml" not in ctype:
        # A plain text or JSON page is returned as it is.
        text = raw.decode(response.encoding or "utf-8", errors="replace")[:cap]
        return {"url": final, "status": response.status_code, "title": final, "text": text,
                "links": [], "prices": [], "kind": "text"}
    page = raw.decode(response.encoding or "utf-8", errors="replace")
    title = ""
    match = TITLE.search(page)
    if match:
        title = _text_of(match.group(1))[:200]
    if not title:
        meta = META.search(page)
        if meta:
            title = _text_of(meta.group(1))[:200]
    text = _text_of(page)
    return {
        "url": final,
        "status": response.status_code,
        "title": title or final,
        "text": text[:cap],
        "truncated": len(text) > cap,
        "links": _links_of(page, final),
        "prices": _prices_of(text),
        "kind": "html",
    }

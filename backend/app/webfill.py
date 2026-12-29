"""يتصرّف بدالك: يقرا فورم ويجهّزه، ويقارن صفحات — من غير ما يبعت أي حاجة.

`webact.py` بتفتح الصفحة وتقرا نصها. الملف ده بيكمّل: بيقرا حقول أي فورم في
الصفحة، وبيعبّيها في الذاكرة، ويرجّع **معاينة** بكل اللي هيتكتب — ومفيش POST
ومفيش ضغطة زر ومفيش دفع. الإرسال محتاج موافقة صريحة من محمد، والدفع مقفول خالص.

المقارنة بتفتح لحد ٥ صفحات وترجّع جدول: العنوان، الأسعار، وأهم سطر في كل صفحة،
عشان الوكيل يقارن بدليل من الصفحات نفسها بدل ما يخمّن.
"""

from __future__ import annotations

import html
import re
import urllib.parse
from typing import Any

import httpx

from .webact import MAX_BYTES, MAX_TEXT, UA, PageBlocked, _clean_url, _text_of, open_page

FORM = re.compile(r"<form\b([^>]*)>(.*?)</form>", re.S | re.I)
FIELD = re.compile(r"<(input|select|textarea)\b([^>]*)>", re.I)
ATTR = re.compile(r"""([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""")
OPTION = re.compile(r"<option\b([^>]*)>(.*?)</option>", re.S | re.I)
SKIP_TYPES = {"hidden", "submit", "button", "reset", "image", "file"}
MAX_FORMS = 4
MAX_FIELDS = 40
COMPARE_KEYS = ("سعر", "السعر", "جنيه", "ريال", "درهم", "دولار", "USD", "EGP", "ساعة", "موعد", "متاح")


def _attrs(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for name, dq, sq, bare in ATTR.findall(raw or ""):
        out[name.lower()] = html.unescape(dq or sq or bare or "")
    return out


def _label_for(page: str, name: str, attrs: dict[str, str]) -> str:
    if attrs.get("aria-label"):
        return attrs["aria-label"][:80]
    if name:
        pattern = re.compile(
            r'<label\b[^>]*for=["\']' + re.escape(name) + r'["\'][^>]*>(.*?)</label>', re.S | re.I
        )
        found = pattern.search(page or "")
        if found:
            text = _text_of(found.group(1))[:80]
            if text:
                return text
    if attrs.get("placeholder"):
        return attrs["placeholder"][:80]
    return ""


def forms_of(page: str, base: str) -> list[dict[str, Any]]:
    """كل فورم حقيقي في الصفحة وحقوله، من غير أي طلب شبكة."""
    out: list[dict[str, Any]] = []
    for form_attrs, body in FORM.findall(page or ""):
        attrs = _attrs(form_attrs)
        fields: list[dict[str, Any]] = []
        for tag_match in FIELD.finditer(body):
            tag = tag_match.group(1)
            a = _attrs(tag_match.group(2))
            inner = ""
            if tag.lower() in ("select", "textarea"):
                close = body.lower().find("</" + tag.lower() + ">", tag_match.end())
                if close > tag_match.end():
                    inner = body[tag_match.end():close]
            kind = (a.get("type") or ("textarea" if tag.lower() == "textarea" else "text")).lower()
            raw = tag_match.group(2) or ""
            required = bool(re.search(r"(^|\s)required(\s|=|$)", raw, re.I)) or a.get("aria-required") == "true"
            name = a.get("name") or a.get("id") or ""
            if not name or kind in SKIP_TYPES:
                continue
            field: dict[str, Any] = {
                "name": name,
                "type": kind,
                "label": _label_for(page, name, a),
                "required": required,
            }
            if tag.lower() == "select":
                field["options"] = [
                    (_text_of(text)[:40] or _attrs(opts).get("value", ""))[:40]
                    for opts, text in OPTION.findall(inner)[:12]
                ]
            if a.get("value") and kind != "password":
                field["default"] = html.unescape(a["value"])[:80]
            fields.append(field)
            if len(fields) >= MAX_FIELDS:
                break
        if fields:
            out.append(
                {
                    "action": urllib.parse.urljoin(base, attrs.get("action") or base),
                    "method": (attrs.get("method") or "get").upper(),
                    "fields": fields,
                }
            )
        if len(out) >= MAX_FORMS:
            break
    return out


async def _raw_page(url: str) -> tuple[str, str]:
    """الصفحة الخام (مش النص النضيف) لأن الحقول محتاجة الماركب نفسه."""
    target = _clean_url(url)
    async with httpx.AsyncClient(timeout=25, follow_redirects=True, headers={"User-Agent": UA}) as client:
        response = await client.get(target)
        final = str(response.url)
        _clean_url(final)
        raw = response.content[:MAX_BYTES].decode(response.encoding or "utf-8", errors="replace")
    return final, raw


async def read_form(url: str) -> dict[str, Any]:
    """اقرا فورمات الصفحة: الحقول المطلوبة وأنواعها، من غير ما تبعت أي حاجة."""
    final, raw = await _raw_page(url)
    forms = forms_of(raw, final)
    title = ""
    page = re.search(r"<title[^>]*>(.*?)</title>", raw, re.S | re.I)
    if page:
        title = _text_of(page.group(1))[:200]
    return {"url": final, "title": title or final, "forms": forms, "count": len(forms)}


async def fill_form(url: str, values: dict[str, str] | None = None) -> dict[str, Any]:
    """جهّز فورم واملأه بالقيم، وارجع معاينة بكل اللي هيتكتب — ومتبعتش حاجة."""
    values = {str(k): str(v) for k, v in (values or {}).items()}
    found = await read_form(url)
    if not found["forms"]:
        return {
            "url": found["url"],
            "title": found.get("title", ""),
            "forms": 0,
            "filled": [],
            "missing_required": [],
            "preview": "مفيش فورم في الصفحة دي.",
            "will_submit": False,
        }
    form = found["forms"][0]
    known = {f["name"]: f for f in form["fields"]}
    filled: list[dict[str, Any]] = []
    missing: list[str] = []
    for name, field in known.items():
        if name in values:
            shown = "••••••" if field["type"] == "password" else values[name][:120]
            filled.append(
                {"name": name, "label": field["label"], "type": field["type"], "value": shown}
            )
        elif field.get("required"):
            missing.append(field["label"] or name)
    lines = [f"{item['label'] or item['name']}: {item['value']}" for item in filled]
    preview = "\n".join(lines) if lines else "مفيش قيم اتحددت."
    return {
        "url": found["url"],
        "title": found.get("title", ""),
        "action": form["action"],
        "method": form["method"],
        "filled": filled,
        "missing_required": missing,
        "unknown_fields": [name for name in values if name not in known],
        "preview": preview,
        "will_submit": False,
        "note": "الفورم متعبّي في المعاينة بس: مفيش إرسال ومفيش دفع. اعرض المعاينة على محمد وموافقته قبل أي إرسال.",
    }


def _snippet(text: str, focus: str | None, width: int = 220) -> str:
    if not text:
        return ""
    if focus:
        at = text.lower().find(focus.lower())
        if at >= 0:
            start = max(0, at - width // 3)
            return text[start:start + width].strip()
    for line in text.splitlines():
        if any(key in line for key in COMPARE_KEYS) and len(line) > 12:
            return line[:width].strip()
    return text[:width].strip()


async def compare_pages(urls: list[str], focus: str | None = None) -> dict[str, Any]:
    """افتح أكتر من صفحة وقارنهم: العنوان، الأسعار، وأهم سطر في كل واحدة."""
    cleaned = [_clean_url(u) for u in (urls or [])][:5]
    if len(cleaned) < 2:
        raise PageBlocked("المقارنة محتاجة لينكين على الأقل.")
    pages: list[dict[str, Any]] = []
    for url in cleaned:
        try:
            page = await open_page(url, max_chars=2500)
        except PageBlocked as error:
            pages.append({"url": url, "error": str(error)})
            continue
        except Exception as error:  # noqa: BLE001 - one dead link must not kill the comparison
            pages.append({"url": url, "error": f"الصفحة مفتحتش: {type(error).__name__}"})
            continue
        pages.append(
            {
                "url": page["url"],
                "title": page.get("title", ""),
                "prices": page.get("prices", [])[:6],
                "snippet": _snippet(page.get("text", ""), focus),
            }
        )
    rows: list[str] = []
    for page in pages:
        if page.get("error"):
            rows.append(f"- {page['url']}: {page['error']}")
            continue
        price = " / ".join(page["prices"][:3]) or "مفيش سعر ظاهر"
        rows.append(
            f"- {page['title'][:80]}\n  السعر: {price}\n  {page['snippet'][:200]}\n  {page['url']}"
        )
    return {
        "focus": focus or "",
        "count": len([p for p in pages if not p.get("error")]),
        "pages": pages,
        "table": "\n".join(rows),
        "max_chars": MAX_TEXT,
    }

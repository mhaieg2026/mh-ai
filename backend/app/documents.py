"""مستند وورد أو عرض بوربوينت بيتعمل من جوه الشات.

The user asks in words; the file is built here and kept as an artifact, so it
stays in the conversation after a reload and downloads from the same link as a
picture or a voice (/api/artifacts/{id}/file).

Same shape as app/media.py:

* a small Egyptian-Arabic matcher decides whether the message is asking for a
  document at all, so no model call is spent on the decision;
* the content is the text the user pasted, the previous answer when they point
  at it, or one model call that drafts an outline as JSON;
* python-docx and python-pptx are free and write the file in memory: Render Free
  has no disk, and the bytes go straight into the artifact row.

Arabic is the default, so both formats are written right-to-left: a Word
document gets `w:bidi` on its paragraphs and its section, a right-aligned body,
and `bidiVisual` on tables so the first column starts on the right; a deck gets
`rtl="1"` on every paragraph and right-aligned text. Word and PowerPoint both
flip the list markers and the indentation when those are set, which is why the
builders set the flags rather than pre-mirroring the text.
"""

from __future__ import annotations

import io
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy.orm import Session as OrmSession

from . import artifacts
from .ai import generate_reply
from .auth import QuotaExceeded, spend_quota
from .db import get_engine
from .models import User

log = logging.getLogger("mh_ai.documents")

try:  # free wheels, pinned in requirements.txt
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm, Pt, RGBColor
    from pptx import Presentation
    from pptx.dml.color import RGBColor as SlideColor
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
    from pptx.oxml.ns import qn as pqn
    from pptx.util import Inches
    from pptx.util import Pt as SlidePt

    OFFICE_READY = True
except Exception:  # pragma: no cover - only when the wheel is missing
    OFFICE_READY = False
    log.warning("python-docx / python-pptx are not installed: documents are off")

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PPTX_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"

# A message is capped at 8000 characters by the chat route; the content that
# goes into a file is capped again here so a pathological paste cannot build a
# 500-page document on a free host.
MAX_CONTENT_CHARS = 24000
MAX_BLOCKS = 80
MAX_SLIDES = 24
MAX_TABLE_ROWS = 30
MAX_TABLE_COLS = 6
MAX_FILE_BYTES = 6 * 1024 * 1024

# Below this, the text after a colon is a title, not a body to lay out.
MIN_BODY_CHARS = 30

OFFICE_MISSING = "مش قادر أجهّز الملف ده على السيرفر دلوقتي. جرّب تاني بعد شوية."
DRAFT_FAILED = (
    "مش قادر أكتب محتوى المستند دلوقتي. جرّب تاني بعد شوية، "
    "أو ابعتلي النص نفسه وأنا أحوّله لملف."
)
NO_TOPIC = "قولي المستند عن إيه، أو ابعتلي النص اللي عايزه في الملف وأنا أجهزه."


class DocumentError(Exception):
    """A short Egyptian-Arabic sentence the chat can print as-is."""


@dataclass(frozen=True)
class DocumentRequest:
    """What the user asked for, before anything is written."""

    kind: Literal["docx", "pptx"]
    topic: str            # what the document is about
    body: str             # content the user pasted, "" when there is none
    from_reply: bool      # "حوّل الرد اللي فات لمستند"


@dataclass
class DocumentSpec:
    """A Word document: a title, and blocks of text in reading order."""

    title: str
    subtitle: str = ""
    blocks: list[dict] = field(default_factory=list)


@dataclass
class DeckSpec:
    """A presentation: a cover, then slides of short bullets."""

    title: str
    subtitle: str = ""
    slides: list[dict] = field(default_factory=list)


# ------------------------------------------------------------- the matcher ---
_DIACRITICS = re.compile("[\u0617-\u061A\u064B-\u0652\u0670\u0640]")
_ARABIC_INDIC = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")

# Asking for it, in the words people actually use.
_MAKE = {
    "اعمل", "اعملي", "اعمللي", "اعمللى", "اعمليلي", "اعمله", "اعملها",
    "حضر", "حضري", "حضرلي", "حضرلى", "جهز", "جهزي", "جهزلي", "جهزلى",
    "اكتب", "اكتبلي", "اكتبلى", "صمم", "صممي", "صمملي", "سوي", "سويلي",
    "طلع", "طلعلي", "هات", "هاتلي", "عايز", "عاوز", "عايزه", "محتاج",
    "محتاجه", "ممكن", "حوول", "حول", "حولي", "اعملها",
    "make", "create", "generate", "write", "prepare", "build", "need", "want",
}
_DOC_NOUNS = {
    "مستند", "مستندات", "وثيقه", "وثيقتين", "وورد", "word", "docx", "doc",
    "دوكس", "مذكره", "تقرير", "report",
}
_DECK_NOUNS = {
    "بوربوينت", "بوربوينتس", "بوربينت", "powerpoint", "ppt", "pptx",
    "سلايد", "سلايدات", "سلايدز", "سلايده", "شرائح", "شريحه",
    "presentation", "slides", "slide", "تقديمي", "تقديمى",
}
# "عرض" is a deck only next to a make verb ("اعمل عرض عن..."); "اعرض" is a verb
# and normalises to itself, so the two never collide.
_DECK_HINT = {"عرض"}
# "عرض سعر" is a quotation, not a slide deck.
_DECK_STOP = {"سعر", "اسعار"}
# Words that describe the shape of the file, never its subject. "اعمل مستند
# Word فيه ٣ عناصر" has no subject at all, and the leftovers are not a title.
_SHAPE = {
    "فيه", "فيها", "فيهم", "منهم", "عليه", "عليها", "منه", "منها",
    "عناصر", "عنصر", "نقطه", "نقاط", "سطور", "سطر", "فقرات", "فقره",
    "اقسام", "قسم", "حاجات", "حاجه", "اسئله", "سؤال", "كلمه", "كلمات",
    "جداول", "جدول", "صفحات", "صفحه", "كام", "عدد", "بس", "كده",
    "مقدمه", "خاتمه", "ملخص",
}
# An instruction that is not "make me one": it points at a file that exists.
_NOT_MAKE = {"افتح", "فتح", "اقرا", "اقرالي", "ابعت", "بعت", "بعتلي", "حمل", "نزل", "حمّل"}
_QUESTION = {"ازاي", "ازاى", "ليه", "لماذا", "هل", "ايه", "بتعمل", "بتعملوا", "بتعملي"}
# Sentences that point at the answer before them instead of carrying content.
_REFERENCE = (
    "الرد اللي فات", "الرد السابق", "الرد ده", "الرد دا", "الكلام ده", "الكلام دا",
    "الكلام اللي فات", "الكلام اللي فوق", "اللي فوق", "اللي فات", "الرساله دي",
    "الرساله اللي فاتت", "اللي كتبته", "اللي كتبتها", "اللي قلت", "اللي قلته",
    "اللي اتكلمنا فيه", "الاجابه دي", "الجواب ده", "الشرح ده", "اللي شرحته",
)
_LEAD = (
    _MAKE
    | _DOC_NOUNS
    | _DECK_NOUNS
    | _DECK_HINT
    | {
        "لي", "لى", "ل", "عن", "فى", "في", "على", "من", "بس", "ممكن", "لو",
        "سمحت", "فضلك", "ده", "دي", "دا", "كده", "كدا", "واحد", "واحده",
        "جديد", "جديده", "حلو", "مرتب", "منظم", "سريع", "صغير", "كبير",
    }
)
_PAGE_HINT = re.compile(
    r"\d+\s*(?:صفحه|صفحات|سلايد|سلايدات|شرايح|شريحه|ورقه|ورق)\b"
)


def normalise(text: str) -> str:
    """Lower-case, no diacritics, one spelling for alef/ya/ta-marbuta.

    Only used to recognise words; the payload keeps the user's own spelling.
    """
    out = _DIACRITICS.sub("", text or "").lower().translate(_ARABIC_INDIC)
    for source, target in (
        ("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ى", "ي"), ("ة", "ه"), ("ؤ", "و"), ("ئ", "ي"),
    ):
        out = out.replace(source, target)
    out = re.sub(r"[^\w\u0600-\u06FF]+", " ", out)
    return re.sub(r"\s+", " ", out).strip()


def _bare(word: str) -> str:
    """The word without its definite article: "المستند" is "مستند"."""
    return word[2:] if word.startswith("ال") and len(word) > 3 else word


def _is_shape(word: str) -> bool:
    """A count or a word about the layout: "٣", "عناصر", "فيه", "و٣"."""
    bare = _bare(normalise(word))
    if bare.startswith("و") and len(bare) > 1:
        bare = bare[1:]
    return bare in _SHAPE or bool(re.fullmatch(r"\d+", bare))


def _clean_topic(text: str) -> str:
    """What the document is about, once the request itself is taken out."""
    # "٣ صفحات" is an instruction about the file, not part of its subject, and
    # taking it out first lets the leading "عن" be stripped with the rest.
    words = _PAGE_HINT.sub(" ", text or "").split()
    out = list(words)
    while out and (normalise(out[0]) in _LEAD or _is_shape(out[0])):
        out.pop(0)
    # "عن الحرب العالمية فيه ٣ عناصر": the subject is the war, the tail is shape.
    while out and _is_shape(out[-1]):
        out.pop()
    text = " ".join(out).strip(" .,،:؛-—؟?")
    text = re.sub(r"\s+", " ", text).strip()
    # Nothing but shape words left is no subject: better to ask than to title a
    # document "فيه 3 عناصر".
    if not text or all(_is_shape(word) for word in text.split()):
        return ""
    return text


def _split(raw: str) -> tuple[str, str]:
    """(body, topic): the pasted content, and what the document is about."""
    text = raw.strip()
    for sep in (":", "："):
        if sep in text:
            head, tail = text.split(sep, 1)
            if len(tail.strip()) >= MIN_BODY_CHARS:
                return tail.strip(), _clean_topic(head)
    lines = text.splitlines()
    if len(lines) > 2:
        tail = "\n".join(lines[1:]).strip()
        if len(tail) >= MIN_BODY_CHARS:
            return tail, _clean_topic(lines[0])
    return "", _clean_topic(text)


def _points_at_previous(raw: str) -> bool:
    norm = normalise(raw)
    return any(normalise(phrase) in norm for phrase in _REFERENCE)


def detect(text: str) -> DocumentRequest | None:
    """A Word/PowerPoint request, or None when this is ordinary talk."""
    raw = (text or "").strip()
    if not raw:
        return None
    norm = [normalise(word) for word in raw.split()]
    bare = [_bare(word) for word in norm]
    wordset = set(norm)
    if wordset & _QUESTION:
        return None
    if norm and norm[0] in _NOT_MAKE:
        return None
    # Without a verb that asks for something ("اعمل", "عايز", "اكتب"), a
    # sentence that happens to contain "الوثيقة" is talk about a document, not
    # a request to make one.
    if not wordset & _MAKE:
        return None
    deck_nouns = set(_DECK_NOUNS)
    if not wordset & _DECK_STOP:
        deck_nouns |= _DECK_HINT
    doc_at = next((i for i, w in enumerate(bare) if w in _DOC_NOUNS), None)
    deck_at = next((i for i, w in enumerate(bare) if w in deck_nouns), None)
    if doc_at is None and deck_at is None:
        return None
    # "اعمل عرض بوربوينت" -> pptx; "اعمل مستند وورد" -> docx. When a message
    # names both, the noun the user said first wins.
    kind: Literal["docx", "pptx"] = "docx"
    if deck_at is not None and (doc_at is None or deck_at < doc_at):
        kind = "pptx"
    body, topic = _split(raw)
    return DocumentRequest(kind, topic, body, _points_at_previous(raw))


def _last_assistant(history: list[dict] | None) -> str:
    for message in reversed(history or []):
        if message.get("role") == "assistant" and str(message.get("content") or "").strip():
            return str(message["content"])
    return ""


# ------------------------------------------------------------ text -> blocks
_HEADING_MD = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET = re.compile(r"^([-*•–—])\s+(.*)$")
_NUMBERED = re.compile(r"^(\d{1,2})[.)\-]\s+(.*)$")
_SEPARATOR_ROW = re.compile(r"^[\s|:-]+$")


def _cells(line: str) -> list[str]:
    inner = line.strip().strip("|")
    return [cell.strip() for cell in inner.split("|")]


def blocks_from_text(text: str) -> list[dict]:
    """Read pasted or drafted text into blocks: headings, lists, tables, prose.

    Plain markdown is understood because it is what a model writes when asked
    for structure, and it is also what people paste.
    """
    blocks: list[dict] = []
    bullets: list[str] = []
    numbers: list[str] = []
    table: list[list[str]] = []

    def flush() -> None:
        nonlocal bullets, numbers, table
        if bullets:
            blocks.append({"type": "bullets", "items": bullets})
            bullets = []
        if numbers:
            blocks.append({"type": "numbers", "items": numbers})
            numbers = []
        if table:
            rows = [row for row in table if not _SEPARATOR_ROW.match("|".join(row))]
            if rows:
                width = max(len(row) for row in rows)
                rows = [row + [""] * (width - len(row)) for row in rows]
                if len(rows) > 1:
                    blocks.append({"type": "table", "headers": rows[0], "rows": rows[1:]})
                else:
                    blocks.append({"type": "paragraph", "text": " — ".join(rows[0])})
            table = []

    for line in (text or "").replace("\r\n", "\n").split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("```"):
            flush()
            continue
        heading = _HEADING_MD.match(stripped)
        if heading:
            flush()
            blocks.append({"type": "heading", "text": heading.group(2).strip()})
            continue
        if stripped.startswith("|") and stripped.count("|") >= 2:
            if bullets or numbers:
                flush()
            table.append(_cells(stripped))
            continue
        bullet = _BULLET.match(stripped)
        if bullet:
            if numbers or table:
                flush()
            bullets.append(bullet.group(2).strip())
            continue
        numbered = _NUMBERED.match(stripped)
        if numbered:
            if bullets or table:
                flush()
            numbers.append(numbered.group(2).strip())
            continue
        flush()
        if stripped.endswith(":") and len(stripped) <= 80:
            blocks.append({"type": "heading", "text": stripped.rstrip(":").strip()})
        else:
            blocks.append({"type": "paragraph", "text": stripped})
    flush()
    # A pasted page usually starts with its own title on the first line, and a
    # model writing plain text does the same. Short and unpunctuated is a title.
    if (
        len(blocks) > 1
        and blocks[0]["type"] == "paragraph"
        and len(blocks[0]["text"]) <= 90
        and not blocks[0]["text"].endswith((".", "؟", "!", "،"))
    ):
        blocks[0] = {"type": "heading", "text": blocks[0]["text"]}
    return blocks


def slides_from_text(text: str) -> list[dict]:
    """A deck out of plain prose: a heading starts a slide, lines under it fill it."""
    slides: list[dict] = []
    current: dict | None = None
    for block in blocks_from_text(text):
        kind = block.get("type")
        if kind == "heading":
            current = {"title": block.get("text") or "", "bullets": []}
            slides.append(current)
            continue
        items: list[str] = []
        if kind in ("bullets", "numbers"):
            items = [str(item) for item in block.get("items") or []]
        elif kind == "paragraph":
            items = [str(block.get("text") or "")]
        elif kind == "table":
            headers = [str(h) for h in block.get("headers") or []]
            items = [" — ".join(headers)] if headers else []
        if current is None:
            current = {"title": items[0][:80] if items else "", "bullets": []}
            slides.append(current)
            items = items[1:]
        current["bullets"].extend(items)
    return [slide for slide in slides if slide["bullets"] or slide["title"]]


# ------------------------------------------------------- model -> structures
def parse_outline(text: str) -> dict:
    """The model's JSON, or a marker that the answer was plain text.

    A free model does not always obey "JSON only". When it does not, the text
    itself is still usable: the block reader above lays it out.
    """
    raw = (text or "").strip()
    raw = re.sub(r"^```[A-Za-z0-9_+-]*\s*", "", raw)
    raw = raw.replace("```", "").strip()
    start, end = raw.find("{"), raw.rfind("}")
    if 0 <= start < end:
        try:
            data = json.loads(raw[start : end + 1])
        except ValueError:
            data = None
        if isinstance(data, dict):
            return data
    return {"_raw": raw}


def _as_text(value: Any, limit: int = 4000) -> str:
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        value = str(value)
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", value).strip()[:limit]


def _as_items(value: Any, limit: int = 20) -> list[str]:
    if isinstance(value, str):
        value = [part for part in value.splitlines() if part.strip()]
    if not isinstance(value, (list, tuple)):
        return []
    out = [item for item in (_as_text(v, 500) for v in value) if item]
    return out[:limit]


def _clean_block(raw: Any) -> dict | None:
    if isinstance(raw, str):
        text = _as_text(raw)
        return {"type": "paragraph", "text": text} if text else None
    if not isinstance(raw, dict):
        return None
    kind = _as_text(raw.get("type") or raw.get("kind") or "").lower()
    if not kind:
        if raw.get("headers") or raw.get("rows"):
            kind = "table"
        elif raw.get("items") or raw.get("list"):
            kind = "bullets"
        else:
            kind = "paragraph"
    if kind in ("heading", "head", "title", "subheading"):
        text = _as_text(raw.get("text") or raw.get("content") or raw.get("title"), 200)
        return {"type": "heading", "text": text} if text else None
    if kind in ("bullets", "bullet", "list", "items", "ul"):
        items = _as_items(raw.get("items") or raw.get("list") or raw.get("bullets"))
        return {"type": "bullets", "items": items} if items else None
    if kind in ("numbers", "numbered", "ol", "steps"):
        items = _as_items(raw.get("items") or raw.get("list") or raw.get("steps"))
        return {"type": "numbers", "items": items} if items else None
    if kind in ("table", "grid"):
        headers = _as_items(raw.get("headers") or raw.get("columns"), MAX_TABLE_COLS)
        rows: list[list[str]] = []
        for row in raw.get("rows") or []:
            if isinstance(row, dict):
                row = list(row.values())
            if isinstance(row, (list, tuple)):
                cells = [_as_text(cell, 300) for cell in list(row)[:MAX_TABLE_COLS]]
                if any(cells):
                    rows.append(cells)
        if not headers and rows:
            headers, rows = rows[0], rows[1:]
        if not headers:
            return None
        width = max([len(headers)] + [len(row) for row in rows]) if rows else len(headers)
        headers = (headers + [""] * width)[:width]
        rows = [(row + [""] * (width - len(row)))[:width] for row in rows[:MAX_TABLE_ROWS]]
        return {"type": "table", "headers": headers, "rows": rows}
    text = _as_text(raw.get("text") or raw.get("content") or raw.get("paragraph"))
    return {"type": "paragraph", "text": text} if text else None


def _clean_blocks(raw: Any) -> list[dict]:
    out: list[dict] = []
    for item in raw if isinstance(raw, (list, tuple)) else []:
        block = _clean_block(item)
        if block is not None:
            out.append(block)
        if len(out) >= MAX_BLOCKS:
            break
    return out


def normalise_doc(raw: dict, fallback_title: str) -> DocumentSpec:
    """Whatever the model (or the user's paste) gave, in one shape."""
    if not isinstance(raw, dict):
        raw = {}
    if "_raw" in raw:
        blocks = blocks_from_text(str(raw.get("_raw") or ""))
        title = _as_text(raw.get("title"), 200) or fallback_title
        # The first line already is the title: printing it again as a heading
        # would repeat the same sentence on the page.
        if blocks and blocks[0]["type"] == "heading" and blocks[0]["text"].strip() == title.strip():
            blocks = blocks[1:]
        return DocumentSpec(title, "", blocks[:MAX_BLOCKS])
    title = _as_text(raw.get("title") or raw.get("subject"), 200) or fallback_title
    subtitle = _as_text(raw.get("subtitle") or raw.get("sub"), 300)
    blocks = _clean_blocks(raw.get("blocks") or raw.get("sections") or raw.get("content"))
    return DocumentSpec(title, subtitle, blocks)


def normalise_deck(raw: dict, fallback_title: str) -> DeckSpec:
    if not isinstance(raw, dict):
        raw = {}
    if "_raw" in raw:
        slides = slides_from_text(str(raw.get("_raw") or ""))[:MAX_SLIDES]
        return DeckSpec(fallback_title, "", _clean_slides(slides))
    title = _as_text(raw.get("title") or raw.get("subject"), 200) or fallback_title
    subtitle = _as_text(raw.get("subtitle") or raw.get("sub"), 300)
    return DeckSpec(title, subtitle, _clean_slides(raw.get("slides") or raw.get("sections")))


def _clean_slides(raw: Any) -> list[dict]:
    out: list[dict] = []
    for item in raw if isinstance(raw, (list, tuple)) else []:
        if not isinstance(item, dict):
            text = _as_text(item, 200)
            if text:
                out.append({"title": "", "bullets": [text], "notes": ""})
            continue
        bullets = _as_items(item.get("bullets") or item.get("items") or item.get("lines"), 8)
        if not bullets:
            text = _as_text(item.get("text") or item.get("content"), 400)
            if text:
                bullets = [text]
        slide = {
            "title": _as_text(item.get("title") or item.get("heading"), 120),
            "bullets": bullets,
            "notes": _as_text(item.get("notes") or item.get("speaker_notes"), 1500),
        }
        if slide["title"] or bullets:
            out.append(slide)
        if len(out) >= MAX_SLIDES:
            break
    return out


# --------------------------------------------------------------- the draft ---
_DOC_SYSTEM = (
    "إنت بتكتب محتوى مستند وورد لصاحب الحساب، بالعربية وبأسلوب واضح ومباشر. "
    "رجّع JSON بس، من غير أي كلام حواليه، بالشكل ده: "
    '{"title": "عنوان المستند", "subtitle": "سطر تحت العنوان أو فاضي", "blocks": ['
    '{"type": "heading", "text": "عنوان فرعي"}, '
    '{"type": "paragraph", "text": "فقرة"}, '
    '{"type": "bullets", "items": ["نقطة", "نقطة"]}, '
    '{"type": "table", "headers": ["عمود", "عمود"], "rows": [["خلية", "خلية"]]}]}. '
    "من ٦ لـ٢٠ بلوك، كل بلوك قصير ومفيد، ومفيش بلوك فاضي. "
    "الجدول بس لما فيه بيانات حقيقية، وممنوع تخترع أرقام أو مصادر."
)
_DECK_SYSTEM = (
    "إنت بتجهّز عرض بوربوينت لصاحب الحساب، بالعربية. "
    "رجّع JSON بس، من غير أي كلام حواليه، بالشكل ده: "
    '{"title": "عنوان العرض", "subtitle": "سطر تحت العنوان", "slides": ['
    '{"title": "عنوان الشريحة", "bullets": ["نقطة قصيرة", "نقطة قصيرة"], '
    '"notes": "كلام تقوله وانت بتعرض"}]}. '
    "من ٥ لـ١٢ شريحة، وكل شريحة من ٣ لـ٥ نقط، وكل نقطة أقل من ١٢٠ حرف. "
    "أول شريحة بعد الغلاف تكون مقدمة قصيرة، والأخيرة خلاصة. ممنوع تخترع أرقام أو مصادر."
)


async def draft(kind: str, topic: str, history: list[dict] | None = None) -> dict:
    """One model call: an outline as JSON (or plain text, which still works)."""
    system = _DECK_SYSTEM if kind == "pptx" else _DOC_SYSTEM
    what = "عرض تقديمي" if kind == "pptx" else "مستند"
    prompt = f"اعمل محتوى {what} عن: {topic}\n\nرجّع JSON بس."
    reply, _provider = await generate_reply(prompt, system=system)
    return parse_outline(reply)


# ------------------------------------------------------------- Word builder --
BODY_FONT = "Arial"
INK = RGBColor(0x1F, 0x1F, 0x1F)
NAVY = RGBColor(0x1F, 0x38, 0x64)
MUTED = RGBColor(0x5A, 0x5A, 0x5A)

# The schema wants pPr children in a fixed order; these are the tags that come
# after w:bidi, so the element is inserted in a place Word accepts.
_AFTER_BIDI = (
    "w:adjustRightInd", "w:snapToGrid", "w:spacing", "w:ind", "w:contextualSpacing",
    "w:mirrorIndents", "w:suppressOverlap", "w:jc", "w:textDirection",
    "w:textAlignment", "w:textboxTightWrap", "w:outlineLvl", "w:divId",
    "w:cnfStyle", "w:rPr", "w:sectPr", "w:pPrChange",
)
_AFTER_SZ_CS = (
    "w:highlight", "w:u", "w:effect", "w:bdr", "w:shd", "w:fitText", "w:vertAlign",
    "w:rtl", "w:cs", "w:em", "w:lang", "w:eastAsianLayout", "w:specVanish", "w:oMath",
)
_AFTER_RTL = ("w:cs", "w:em", "w:lang", "w:eastAsianLayout", "w:specVanish", "w:oMath")
_AFTER_BCS = (
    "w:i", "w:iCs", "w:caps", "w:smallCaps", "w:strike", "w:dstrike", "w:outline",
    "w:shadow", "w:emboss", "w:imprint", "w:noProof", "w:snapToGrid", "w:vanish",
    "w:webHidden", "w:color", "w:spacing", "w:w", "w:kern", "w:position", "w:sz",
    "w:szCs", "w:highlight", "w:u", "w:effect", "w:bdr", "w:shd", "w:fitText",
    "w:vertAlign", "w:rtl", "w:cs", "w:em", "w:lang", "w:eastAsianLayout",
    "w:specVanish", "w:oMath",
)


def _bidi_paragraph(paragraph) -> None:
    pPr = paragraph._p.get_or_add_pPr()
    if pPr.find(qn("w:bidi")) is not None:
        return
    bidi = OxmlElement("w:bidi")
    bidi.set(qn("w:val"), "1")
    pPr.insert_element_before(bidi, *_AFTER_BIDI)


def _bidi_section(section) -> None:
    sectPr = section._sectPr
    if sectPr.find(qn("w:bidi")) is not None:
        return
    bidi = OxmlElement("w:bidi")
    bidi.set(qn("w:val"), "1")
    sectPr.insert_element_before(bidi, "w:rtlGutter", "w:docGrid", "w:printerSettings", "w:sectPrChange")


def _style_fonts(style, font: str, size_pt: float | None = None) -> None:
    """Latin and complex-script fonts together: Arabic reads the cs one."""
    rPr = style.element.get_or_add_rPr()
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.insert(0, rFonts)
    for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
        rFonts.set(qn(attr), font)
    if size_pt is not None:
        style.font.size = Pt(size_pt)


def _run_rtl(run, *, size: float | None = None, bold: bool = False, color=None) -> None:
    run.font.name = BODY_FONT
    rPr = run._element.get_or_add_rPr()
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.insert(0, rFonts)
    rFonts.set(qn("w:cs"), BODY_FONT)
    if size is not None:
        run.font.size = Pt(size)
        sz_cs = OxmlElement("w:szCs")
        sz_cs.set(qn("w:val"), str(int(round(size * 2))))
        rPr.insert_element_before(sz_cs, *_AFTER_SZ_CS)
    if bold:
        run.font.bold = True
        b_cs = OxmlElement("w:bCs")
        b_cs.set(qn("w:val"), "1")
        rPr.insert_element_before(b_cs, *_AFTER_BCS)
    if color is not None:
        run.font.color.rgb = color
    rtl = OxmlElement("w:rtl")
    rtl.set(qn("w:val"), "1")
    rPr.insert_element_before(rtl, *_AFTER_RTL)


def _field(paragraph, instruction: str, *, size: float = 9) -> None:
    """A live field (PAGE, NUMPAGES) so the numbers follow the real pagination."""
    def piece(child) -> None:
        run = paragraph.add_run()
        run._r.append(child)
        _run_rtl(run, size=size, color=MUTED)

    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    piece(begin)
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = f" {instruction} "
    piece(instr)
    separate = OxmlElement("w:fldChar")
    separate.set(qn("w:fldCharType"), "separate")
    piece(separate)
    placeholder = OxmlElement("w:t")
    placeholder.text = "1"
    piece(placeholder)
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    piece(end)


def _footer(section, label: str) -> None:
    paragraph = section.footer.paragraphs[0]
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    _bidi_paragraph(paragraph)
    first = paragraph.add_run(f"{label} ")
    _run_rtl(first, size=9, color=MUTED)
    _field(paragraph, "PAGE")
    middle = paragraph.add_run(" من ")
    _run_rtl(middle, size=9, color=MUTED)
    _field(paragraph, "NUMPAGES")


def _shade(cell, hex_fill: str) -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), hex_fill)
    tcPr.append(shd)


def _table_bidi(table) -> None:
    tblPr = table._tbl.tblPr
    if tblPr.find(qn("w:bidiVisual")) is not None:
        return
    bidi = OxmlElement("w:bidiVisual")
    bidi.set(qn("w:val"), "1")
    tblPr.insert_element_before(
        bidi,
        "w:tblStyleRowBandSize", "w:tblStyleColBandSize", "w:tblW", "w:jc",
        "w:tblCellSpacing", "w:tblInd", "w:tblBorders", "w:shd", "w:tblLayout",
        "w:tblCellMar", "w:tblLook", "w:tblCaption", "w:tblDescription", "w:tblPrChange",
    )


def _docx_setup(doc, spec: DocumentSpec) -> None:
    section = doc.sections[0]
    section.page_width = Cm(21)
    section.page_height = Cm(29.7)
    section.top_margin = Cm(2)
    section.bottom_margin = Cm(2)
    section.left_margin = Cm(2.2)
    section.right_margin = Cm(2.2)
    _bidi_section(section)
    _style_fonts(doc.styles["Normal"], BODY_FONT, 11.5)
    for name in ("List Bullet", "List Number"):
        try:
            _style_fonts(doc.styles[name], BODY_FONT, 11.5)
        except KeyError:  # a template without the list styles
            pass
    doc.core_properties.title = spec.title
    doc.core_properties.author = "MH AI"
    doc.core_properties.language = "ar-EG"
    _footer(section, "صفحة")


def _docx_title(doc, spec: DocumentSpec) -> None:
    paragraph = doc.add_paragraph()
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    _bidi_paragraph(paragraph)
    paragraph.paragraph_format.space_after = Pt(4)
    _run_rtl(paragraph.add_run(spec.title), size=20, bold=True, color=NAVY)
    if spec.subtitle:
        sub = doc.add_paragraph()
        sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _bidi_paragraph(sub)
        sub.paragraph_format.space_after = Pt(14)
        _run_rtl(sub.add_run(spec.subtitle), size=12, color=MUTED)
    else:
        paragraph.paragraph_format.space_after = Pt(14)


def _docx_block(doc, block: dict) -> None:
    kind = block.get("type")
    if kind == "heading":
        paragraph = doc.add_paragraph()
        paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        _bidi_paragraph(paragraph)
        paragraph.paragraph_format.space_before = Pt(12)
        paragraph.paragraph_format.space_after = Pt(4)
        paragraph.paragraph_format.keep_with_next = True
        _run_rtl(paragraph.add_run(str(block.get("text") or "")), size=14, bold=True, color=NAVY)
        return
    if kind in ("bullets", "numbers"):
        style = "List Bullet" if kind == "bullets" else "List Number"
        for item in block.get("items") or []:
            try:
                paragraph = doc.add_paragraph(style=style)
            except KeyError:
                paragraph = doc.add_paragraph()
            paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
            _bidi_paragraph(paragraph)
            paragraph.paragraph_format.space_after = Pt(2)
            _run_rtl(paragraph.add_run(str(item)), size=11.5, color=INK)
        return
    if kind == "table":
        headers = [str(h) for h in block.get("headers") or []]
        rows = block.get("rows") or []
        if not headers:
            return
        table = doc.add_table(rows=1, cols=len(headers))
        table.style = "Table Grid"
        _table_bidi(table)
        header_cells = table.rows[0].cells
        for index, header in enumerate(headers):
            cell = header_cells[index]
            _shade(cell, "1F3864")
            paragraph = cell.paragraphs[0]
            paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
            _bidi_paragraph(paragraph)
            _run_rtl(paragraph.add_run(header), size=10, bold=True, color=RGBColor(0xFF, 0xFF, 0xFF))
        for row in rows:
            cells = table.add_row().cells
            for index in range(len(headers)):
                value = str(row[index]) if index < len(row) else ""
                paragraph = cells[index].paragraphs[0]
                paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
                _bidi_paragraph(paragraph)
                _run_rtl(paragraph.add_run(value), size=10, color=INK)
        doc.add_paragraph()
        return
    paragraph = doc.add_paragraph()
    paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    _bidi_paragraph(paragraph)
    paragraph.paragraph_format.space_before = Pt(4)
    paragraph.paragraph_format.space_after = Pt(6)
    paragraph.paragraph_format.line_spacing = 1.25
    _run_rtl(paragraph.add_run(str(block.get("text") or "")), size=11.5, color=INK)


def build_docx(spec: DocumentSpec) -> bytes:
    """The .docx file itself, in memory."""
    if not OFFICE_READY:
        raise DocumentError(OFFICE_MISSING)
    doc = Document()
    _docx_setup(doc, spec)
    _docx_title(doc, spec)
    for block in spec.blocks:
        _docx_block(doc, block)
    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


# ------------------------------------------------------ PowerPoint builder --
SLIDE_W = 13.333
SLIDE_H = 7.5
PAPER = SlideColor(0xFA, 0xFA, 0xF7)
SLIDE_NAVY = SlideColor(0x1F, 0x38, 0x64)
SLIDE_GOLD = SlideColor(0xC9, 0xA2, 0x27)
SLIDE_INK = SlideColor(0x22, 0x22, 0x22)
SLIDE_MUTED = SlideColor(0x6B, 0x6B, 0x6B)
SLIDE_WHITE = SlideColor(0xFF, 0xFF, 0xFF)
BULLETS_PER_SLIDE = 5
MAX_BULLET_CHARS = 180


def _slide_font(run, size: float, color, bold: bool = False) -> None:
    """Arabic in PowerPoint is drawn with the complex-script typeface."""
    run.font.size = SlidePt(size)
    run.font.bold = bold
    run.font.color.rgb = color
    rPr = run._r.get_or_add_rPr()
    latin = rPr.find(pqn("a:latin"))
    if latin is None:
        latin = rPr.makeelement(pqn("a:latin"), {})
        rPr.append(latin)
    latin.set("typeface", BODY_FONT)
    cs = rPr.find(pqn("a:cs"))
    if cs is None:
        cs = rPr.makeelement(pqn("a:cs"), {})
        rPr.append(cs)
    cs.set("typeface", BODY_FONT)


def _slide_paragraph(paragraph, *, size: float, color, bold: bool = False, align=None) -> None:
    pPr = paragraph._p.get_or_add_pPr()
    pPr.set("rtl", "1")
    if align is not None:
        paragraph.alignment = align
    for run in paragraph.runs:
        _slide_font(run, size, color, bold)


def _add_bullet_char(paragraph) -> None:
    """A real bullet, so PowerPoint keeps the marker on the right for RTL."""
    pPr = paragraph._p.get_or_add_pPr()
    pPr.set("marL", str(int(Inches(0.42))))
    pPr.set("indent", str(int(-Inches(0.32))))
    bu_font = pPr.makeelement(pqn("a:buFont"), {"typeface": BODY_FONT})
    bu_char = pPr.makeelement(pqn("a:buChar"), {"char": "•"})
    pPr.append(bu_font)
    pPr.append(bu_char)


def _textbox(slide, *, left, top, width, height, anchor=MSO_ANCHOR.TOP):
    box = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(width), Inches(height))
    frame = box.text_frame
    frame.word_wrap = True
    frame.vertical_anchor = anchor
    return box, frame


def _rect(slide, *, left, top, width, height, color):
    shape = slide.shapes.add_shape(
        MSO_SHAPE.RECTANGLE, Inches(left), Inches(top), Inches(width), Inches(height)
    )
    shape.fill.solid()
    shape.fill.fore_color.rgb = color
    shape.line.fill.background()
    shape.shadow.inherit = False
    return shape


def _blank_slide(prs):
    """A blank layout, then everything is drawn: no theme surprises."""
    layout = prs.slide_layouts[6] if len(prs.slide_layouts) > 6 else prs.slide_layouts[-1]
    slide = prs.slides.add_slide(layout)
    background = slide.background.fill
    background.solid()
    background.fore_color.rgb = PAPER
    return slide


def _cover(prs, spec: DeckSpec) -> None:
    slide = _blank_slide(prs)
    _rect(slide, left=0, top=0, width=SLIDE_W, height=SLIDE_H, color=SLIDE_NAVY)
    _, frame = _textbox(slide, left=1.0, top=1.7, width=SLIDE_W - 2.0, height=2.1,
                        anchor=MSO_ANCHOR.BOTTOM)
    paragraph = frame.paragraphs[0]
    paragraph.text = spec.title
    _slide_paragraph(paragraph, size=40, color=SLIDE_WHITE, bold=True, align=PP_ALIGN.RIGHT)
    # The rule sits between the title and the subtitle, never across the words.
    _rect(slide, left=SLIDE_W - 2.6, top=4.12, width=1.6, height=0.09, color=SLIDE_GOLD)
    if spec.subtitle:
        _, sub_frame = _textbox(slide, left=1.0, top=4.42, width=SLIDE_W - 2.0, height=1.1)
        sub = sub_frame.paragraphs[0]
        sub.text = spec.subtitle
        _slide_paragraph(sub, size=20, color=SLIDE_GOLD, align=PP_ALIGN.RIGHT)


def _content_slide(prs, *, title: str, bullets: list[str], index: int, total: int,
                   footer: str) -> None:
    slide = _blank_slide(prs)
    _rect(slide, left=0, top=0, width=SLIDE_W, height=1.15, color=SLIDE_NAVY)
    _rect(slide, left=0, top=1.15, width=SLIDE_W, height=0.07, color=SLIDE_GOLD)
    _, title_frame = _textbox(slide, left=0.9, top=0.18, width=SLIDE_W - 1.8, height=0.8,
                              anchor=MSO_ANCHOR.MIDDLE)
    heading = title_frame.paragraphs[0]
    heading.text = title
    _slide_paragraph(heading, size=28, color=SLIDE_WHITE, bold=True, align=PP_ALIGN.RIGHT)

    # Fewer, shorter lines get bigger type: the same box reads well either way.
    length = sum(len(item) for item in bullets)
    size = 22 if length <= 340 else 18 if length <= 620 else 16
    # A slide with three lines reads better centred in the space than pinned to
    # the top with half the page empty under it.
    anchor = MSO_ANCHOR.MIDDLE if len(bullets) <= 3 else MSO_ANCHOR.TOP
    _, body = _textbox(
        slide, left=0.9, top=1.55, width=SLIDE_W - 1.8, height=4.9, anchor=anchor
    )
    for position, item in enumerate(bullets):
        paragraph = body.paragraphs[0] if position == 0 else body.add_paragraph()
        paragraph.text = item
        paragraph.space_after = SlidePt(10)
        paragraph.line_spacing = 1.15
        _add_bullet_char(paragraph)
        _slide_paragraph(paragraph, size=size, color=SLIDE_INK, align=PP_ALIGN.RIGHT)

    _, foot = _textbox(slide, left=0.6, top=SLIDE_H - 0.75, width=SLIDE_W - 1.2, height=0.45)
    line = foot.paragraphs[0]
    # "1 / 3" reorders inside a right-to-left paragraph; "1 من 3" reads right.
    line.text = f"{footer}   ·   {index} من {total}"
    _slide_paragraph(line, size=11, color=SLIDE_MUTED, align=PP_ALIGN.LEFT)


def _split_bullets(bullets: list[str]) -> list[list[str]]:
    """Five lines a slide, and a long line becomes two short ones."""
    trimmed: list[str] = []
    for item in bullets:
        text = item.strip()
        while len(text) > MAX_BULLET_CHARS:
            cut = text.rfind(" ", 0, MAX_BULLET_CHARS)
            cut = cut if cut > 40 else MAX_BULLET_CHARS
            trimmed.append(text[:cut].strip())
            text = text[cut:].strip()
        if text:
            trimmed.append(text)
    if not trimmed:
        return [[]]
    return [trimmed[i : i + BULLETS_PER_SLIDE] for i in range(0, len(trimmed), BULLETS_PER_SLIDE)]


def build_pptx(spec: DeckSpec) -> bytes:
    """The .pptx file itself, in memory: a cover, then titled slides."""
    if not OFFICE_READY:
        raise DocumentError(OFFICE_MISSING)
    prs = Presentation()
    prs.slide_width = Inches(SLIDE_W)
    prs.slide_height = Inches(SLIDE_H)
    _cover(prs, spec)

    slides: list[dict] = []
    for slide in spec.slides:
        chunks = _split_bullets([str(item) for item in slide.get("bullets") or []])
        for part, chunk in enumerate(chunks):
            title = str(slide.get("title") or "")
            if part:
                title = f"{title} (تابع)" if title else "تابع"
            slides.append({"title": title, "bullets": chunk, "notes": slide.get("notes") or ""})
    slides = slides[:MAX_SLIDES]

    for position, slide in enumerate(slides, start=1):
        _content_slide(
            prs,
            title=slide["title"],
            bullets=slide["bullets"],
            index=position,
            total=len(slides),
            footer=spec.title,
        )
        if slide["notes"]:
            notes = prs.slides[-1].notes_slide
            notes.notes_text_frame.text = slide["notes"]
    buffer = io.BytesIO()
    prs.save(buffer)
    return buffer.getvalue()


# ------------------------------------------------------------------ the work --
def _filename(title: str, suffix: str, fallback: str) -> str:
    """A file name the user recognises in the downloads folder."""
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", title or "")
    name = re.sub(r"\s+", " ", name).strip(" .")
    return (name[:60] or fallback) + suffix


def _clip(text: str) -> str:
    return text[:MAX_CONTENT_CHARS]


async def handle(
    user_id: str,
    conversation_id: str | None,
    request: DocumentRequest,
    history: list[dict] | None = None,
) -> tuple[str, dict | None]:
    """Make the file, keep it, and answer with what the app should draw.

    Returns (reply_text, artifact_public_dict_or_None). Every failure comes back
    as a sentence the app can print, never as a raised exception: this runs
    inside a chat turn that has to end with an answer.
    """
    db = OrmSession(get_engine())
    try:
        user = db.get(User, user_id)
        if user is None:
            return "مش لاقي حسابك، جرّب تدخل تاني.", None
        try:
            spend_quota(db, user, "document")
        except QuotaExceeded as exc:
            return str(exc), None

        body = request.body.strip()
        if not body and request.from_reply:
            body = _last_assistant(history).strip()
        if not body and not request.topic:
            return NO_TOPIC, None

        if body and len(body) >= MIN_BODY_CHARS:
            raw: dict = {"_raw": _clip(body)}
            if not request.topic:
                raw["title"] = _first_line(body)
            source = "user"
        else:
            topic = request.topic or _first_line(body)
            try:
                raw = await draft(request.kind, topic, history)
            except Exception as exc:  # noqa: BLE001 - a failed draft is an answer
                log.warning("document draft failed: %s", exc)
                return DRAFT_FAILED, None
            if not isinstance(raw, dict):
                raw = {"_raw": str(raw)}
            source = "model"

        try:
            return _save(db, user_id, conversation_id, request, raw, source)
        except DocumentError as exc:
            return str(exc), None
    finally:
        db.close()


def _first_line(text: str) -> str:
    for line in (text or "").splitlines():
        cleaned = line.strip().lstrip("#").strip()
        if cleaned:
            return cleaned[:120]
    return ""


def _save(
    db: OrmSession,
    user_id: str,
    conversation_id: str | None,
    request: DocumentRequest,
    raw: dict,
    source: str,
) -> tuple[str, dict | None]:
    fallback = request.topic or "مستند"
    if request.kind == "pptx":
        deck = normalise_deck(raw, fallback)
        if not deck.slides:
            return NO_TOPIC, None
        data = build_pptx(deck)
        mime, suffix, provider = PPTX_MIME, ".pptx", "python-pptx"
        reply = f"العرض جاهز — {len(deck.slides)} شرائح 👇 نزّله من تحت."
        meta = {
            "title": deck.title,
            "prompt": request.topic,
            "format": "pptx",
            "slides": len(deck.slides),
            "source": source,
        }
        filename = _filename(deck.title, suffix, "عرض")
    else:
        doc = normalise_doc(raw, fallback)
        if not doc.blocks:
            return NO_TOPIC, None
        data = build_docx(doc)
        mime, suffix, provider = DOCX_MIME, ".docx", "python-docx"
        reply = "المستند جاهز 👇 نزّله من تحت."
        meta = {
            "title": doc.title,
            "prompt": request.topic,
            "format": "docx",
            "blocks": len(doc.blocks),
            "source": source,
        }
        filename = _filename(doc.title, suffix, "مستند")

    if len(data) > MAX_FILE_BYTES:
        return "المحتوى كبير أوي على ملف واحد. قسّمه على طلبين وأنا أجهزهم.", None

    row = artifacts.save(
        db,
        user_id=user_id,
        conversation_id=conversation_id,
        kind="document",
        mime=mime,
        data=data,
        filename=filename,
        provider=provider,
        meta=meta,
    )
    return reply, artifacts.public(row)

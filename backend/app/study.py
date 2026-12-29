"""وضع المستر: a printable MH-branded sheet, built from the model's plan.

The user asks for a lesson, an exam or notes; the model writes the content as
JSON, and this module turns it into an A4 PDF in MH's identity — cover page,
framed body, large Arabic type — ready to print or hand to a student.

Everything here is free: reportlab and a Noto Naskh Arabic font that ships with
the app. No external service, no per-file cost.
"""

from __future__ import annotations

import io
import json
import logging
import re
from pathlib import Path
from urllib.parse import quote

import arabic_reshaper
from bidi.algorithm import get_display
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from .ai import AIError, generate_reply
from .auth import get_current_user, spend_quota
from .auth import QuotaExceeded
from .models import User

log = logging.getLogger("mh_ai.study")

router = APIRouter(prefix="/api", tags=["study"])

FONT_DIR = Path(__file__).parent / "static" / "fonts"
GOLD = HexColor("#B08A1E")
INK = HexColor("#14140F")
GREY = HexColor("#5A5A52")
LINE = HexColor("#D9CFAF")
CREAM = HexColor("#FBF7EC")

MAX_TOPIC = 200
FONT_REGULAR = "MHArabic"
FONT_BOLD = "MHArabicBold"
_registered = False


def _register_fonts() -> None:
    """Register the Arabic faces once per process."""
    global _registered
    if _registered:
        return
    regular = FONT_DIR / "Amiri-Regular.ttf"
    bold = FONT_DIR / "Amiri-Bold.ttf"
    if not regular.exists():
        raise RuntimeError("Arabic font missing from app/static/fonts")
    pdfmetrics.registerFont(TTFont(FONT_REGULAR, str(regular)))
    pdfmetrics.registerFont(TTFont(FONT_BOLD, str(bold if bold.exists() else regular)))
    _registered = True


# The Arabic face has no glyphs for these, and a missing glyph prints as an
# empty box. They become characters it does have, or the Arabic word.
SYMBOLS = {
    "→": "←",
    "±": "+/-",
}


def shape(text: str) -> str:
    """Arabic letters joined and the line put in visual order for the PDF."""
    raw = (text or "").strip()
    if not raw:
        return ""
    for bad, good in SYMBOLS.items():
        raw = raw.replace(bad, good)
    return get_display(arabic_reshaper.reshape(raw))


KINDS = {
    "lesson": "حصة",
    "exam": "امتحان",
    "notes": "مذكرة",
}

SYSTEM = """انت مدرّس مصري بيعمل مادة مطبوعة لطلابه على منهج «النخبة» و«كتاب الامتحان».
المطلوب منك ترجّع JSON بس، من غير أي كلام حواليه، بالشكل ده بالظبط:
{
  "title": "عنوان قصير للورقة",
  "subject": "المادة",
  "grade": "الصف",
  "intro": "سطرين مقدمة للطالب",
  "objectives": ["هدف", "هدف"],
  "sections": [{"heading": "عنوان الجزء", "points": ["نقطة كاملة", "نقطة كاملة"]}],
  "questions": [{"q": "سؤال", "a": "الإجابة النموذجية"}]
}
قواعد: عربي مصري واضح، النقاط جمل كاملة مفيدة مش كلمات، ٣ إلى ٥ أجزاء،
و٥ إلى ٨ أسئلة بإجاباتها، ومتخترعش معلومات غلط. المحتوى يبقى مطابق للمنهج المصري.
اكتب المعادلات بالكلام (مثال: «السرعة المتجهة تساوي الإزاحة على الزمن») ومتستخدمش رموز رياضية.
"""


def _parse(raw: str) -> dict:
    """Read the model's JSON, tolerating a fenced block or stray prose."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"```$", "", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no json object in the model reply")
    return json.loads(text[start : end + 1])


def _clean(value: object, fallback: str = "") -> str:
    return value.strip() if isinstance(value, str) and value.strip() else fallback


def _list(value: object, limit: int = 12) -> list[str]:
    if not isinstance(value, list):
        return []
    out = [_clean(v) for v in value]
    return [v for v in out if v][:limit]


def _normalize(data: dict, topic: str, kind: str) -> dict:
    """Whatever the model sent, the sheet needs this shape to print."""
    sections = []
    for raw in (data.get("sections") or [])[:6]:
        if not isinstance(raw, dict):
            continue
        points = _list(raw.get("points"), 8)
        if points:
            sections.append({"heading": _clean(raw.get("heading"), "تفاصيل"), "points": points})
    questions = []
    for raw in (data.get("questions") or [])[:10]:
        if isinstance(raw, dict) and _clean(raw.get("q")):
            questions.append({"q": _clean(raw.get("q")), "a": _clean(raw.get("a"), "—")})
    return {
        "title": _clean(data.get("title"), topic),
        "subject": _clean(data.get("subject"), ""),
        "grade": _clean(data.get("grade"), ""),
        "intro": _clean(data.get("intro"), ""),
        "kind": KINDS.get(kind, "حصة"),
        "objectives": _list(data.get("objectives"), 6),
        "sections": sections,
        "questions": questions,
    }


def _wrap(text: str, font: str, size: float, width: float) -> list[str]:
    """Break one shaped line to the printable width."""
    words = text.split()
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = (current + " " + word).strip()
        if pdfmetrics.stringWidth(candidate, font, size) <= width or not current:
            current = candidate
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


class Sheet:
    """Draws the cover and the body, moving to a new page when the ink runs out."""

    def __init__(self, out: io.BytesIO, sheet: dict) -> None:
        self.c = canvas.Canvas(out, pagesize=A4)
        self.width, self.height = A4
        self.margin = 52
        self.sheet = sheet
        self.page = 0

    # ---------- cover ----------
    def cover(self) -> None:
        c, w, h = self.c, self.width, self.height
        c.setFillColor(CREAM)
        c.rect(0, 0, w, h, fill=1, stroke=0)
        c.setFillColor(INK)
        c.rect(0, h - 132, w, 132, fill=1, stroke=0)
        c.setFillColor(GOLD)
        c.rect(0, h - 138, w, 6, fill=1, stroke=0)

        c.setFillColor(GOLD)
        c.circle(self.margin + 26, h - 66, 26, fill=1, stroke=0)
        c.setFillColor(INK)
        # Latin text needs a Latin face: the Arabic font has no glyphs for it.
        c.setFont("Helvetica-Bold", 19)
        c.drawCentredString(self.margin + 26, h - 74, "MH")

        c.setFillColor(CREAM)
        c.setFont("Helvetica-Bold", 17)
        c.drawRightString(w - self.margin, h - 58, "MH AI")
        c.setFont(FONT_REGULAR, 11)
        c.drawRightString(w - self.margin, h - 80, shape("مساعد المذاكرة — وضع المستر"))

        c.setFillColor(INK)
        c.setFont(FONT_BOLD, 30)
        title_lines = _wrap(shape(self.sheet["title"]), FONT_BOLD, 30, w - 2 * self.margin)
        y = h - 260
        for line in title_lines[:4]:
            c.drawRightString(w - self.margin, y, line)
            y -= 42

        c.setFillColor(GOLD)
        c.setFont(FONT_BOLD, 18)
        c.drawRightString(w - self.margin, y - 6, shape(self.sheet["kind"]))
        y -= 44

        c.setFillColor(GREY)
        c.setFont(FONT_REGULAR, 13)
        meta = " · ".join(part for part in (self.sheet["subject"], self.sheet["grade"]) if part)
        if meta:
            c.drawRightString(w - self.margin, y, shape(meta))
            y -= 26

        if self.sheet["intro"]:
            c.setFillColor(INK)
            c.setFont(FONT_REGULAR, 14)
            for line in _wrap(shape(self.sheet["intro"]), FONT_REGULAR, 14, w - 2 * self.margin)[:6]:
                c.drawRightString(w - self.margin, y, line)
                y -= 24

        c.setStrokeColor(LINE)
        c.setLineWidth(1)
        c.rect(self.margin / 2, self.margin / 2, w - self.margin, h - self.margin, fill=0, stroke=1)
        c.setFillColor(GREY)
        c.setFont(FONT_REGULAR, 10)
        c.drawCentredString(w / 2, self.margin + 12, shape("اتعمل بواسطة مساعد MH"))
        c.setFont("Helvetica", 9)
        c.drawCentredString(w / 2, self.margin - 2, "mh-ai-dd2a.onrender.com")
        self.c.showPage()
        self.page = 0

    # ---------- body ----------
    def _frame(self) -> None:
        c, w, h = self.c, self.width, self.height
        c.setFillColor(CREAM)
        c.rect(0, 0, w, h, fill=1, stroke=0)
        c.setStrokeColor(LINE)
        c.setLineWidth(1)
        c.rect(self.margin / 2, self.margin / 2, w - self.margin, h - self.margin, fill=0, stroke=1)
        c.setFillColor(GOLD)
        c.setFont(FONT_BOLD, 10)
        c.drawRightString(w - self.margin, h - self.margin - 22, shape("وضع المستر"))
        c.setFont("Helvetica-Bold", 10)
        c.drawString(self.margin, h - self.margin - 22, "MH AI")
        c.setFillColor(GREY)
        c.setFont(FONT_REGULAR, 9)
        self.page += 1
        c.drawCentredString(w / 2, self.margin - 6, str(self.page))

    def _new_page(self) -> None:
        self.c.showPage()
        self._frame()
        self.y = self.height - self.margin - 64

    def _line(self, text: str, font: str, size: float, color, *, gap: float = 8, indent: float = 0) -> None:
        for line in _wrap(shape(text), font, size, self.width - 2 * self.margin - indent):
            if self.y < self.margin + 40:
                self._new_page()
            self.c.setFillColor(color)
            self.c.setFont(font, size)
            self.c.drawRightString(self.width - self.margin - indent, self.y, line)
            self.y -= size + gap

    def _heading(self, text: str) -> None:
        if self.y < self.margin + 90:
            self._new_page()
        self.y -= 6
        self.c.setFillColor(GOLD)
        self.c.setFont(FONT_BOLD, 17)
        self.c.drawRightString(self.width - self.margin, self.y, shape(text))
        self.y -= 8
        self.c.setStrokeColor(GOLD)
        self.c.setLineWidth(1.2)
        self.c.line(self.margin, self.y, self.width - self.margin, self.y)
        self.y -= 22

    def body(self) -> None:
        # The cover already ended its page: frame this one instead of adding a
        # blank page between them.
        self._frame()
        self.y = self.height - self.margin - 64
        self.c.setFillColor(INK)
        self.c.setFont(FONT_BOLD, 22)
        self.c.drawRightString(self.width - self.margin, self.y, shape(self.sheet["title"]))
        self.y -= 38

        if self.sheet["objectives"]:
            self._heading("أهداف الورقة")
            for item in self.sheet["objectives"]:
                self._line("• " + item, FONT_REGULAR, 13.5, INK, gap=9)

        for section in self.sheet["sections"]:
            self._heading(section["heading"])
            for point in section["points"]:
                self._line("• " + point, FONT_REGULAR, 13.5, INK, gap=9)

        if self.sheet["questions"]:
            self._heading("أسئلة وإجاباتها")
            for index, qa in enumerate(self.sheet["questions"], start=1):
                self._line(f"{index}) {qa['q']}", FONT_BOLD, 13.5, INK, gap=7)
                self._line("الإجابة: " + qa["a"], FONT_REGULAR, 12.5, GREY, gap=12, indent=10)
        self.c.showPage()

    def build(self) -> bytes:
        _register_fonts()
        self.cover()
        self.body()
        self.c.save()
        return self._out.getvalue() if hasattr(self, "_out") else b""


class SheetIn(BaseModel):
    topic: str
    kind: str = "lesson"
    subject: str | None = None
    grade: str | None = None


def build_pdf(sheet: dict) -> bytes:
    """The whole document as bytes, ready to stream to the browser."""
    _register_fonts()
    buffer = io.BytesIO()
    doc = Sheet(buffer, sheet)
    doc._out = buffer
    doc.build()
    return buffer.getvalue()


@router.post("/study/sheet")
async def study_sheet(payload: SheetIn, user: User = Depends(get_current_user)):
    """A printable MH sheet on any topic: the model writes it, this draws it."""
    topic = (payload.topic or "").strip()
    if len(topic) < 3:
        raise HTTPException(status_code=400, detail="اكتب موضوع الورقة الأول.")
    if len(topic) > MAX_TOPIC:
        raise HTTPException(status_code=400, detail="الموضوع طويل أوي. اختصره شوية.")
    kind = payload.kind if payload.kind in KINDS else "lesson"

    db = None
    try:
        from .db import get_engine
        from sqlalchemy.orm import Session as OrmSession

        db = OrmSession(get_engine())
        spend_quota(db, user, "file")
    except QuotaExceeded as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    finally:
        if db is not None:
            db.close()

    ask = f"اعمل {KINDS[kind]} عن: {topic}."
    if payload.subject:
        ask += f" المادة: {payload.subject}."
    if payload.grade:
        ask += f" الصف: {payload.grade}."
    try:
        raw, _provider = await generate_reply(ask, [], extra=SYSTEM)
        data = _parse(raw)
    except AIError as exc:
        log.error("study sheet model failed: %s", exc)
        raise HTTPException(status_code=502, detail="الموديل مشغول دلوقتي. جرّب تاني.") from exc
    except ValueError as exc:
        log.error("study sheet parse failed: %s", exc)
        raise HTTPException(status_code=502, detail="مش قادر أجهّز المحتوى. جرّب تاني.") from exc

    sheet = _normalize(data, topic, kind)
    if not sheet["sections"] and not sheet["questions"]:
        raise HTTPException(status_code=502, detail="المحتوى رجع فاضي. جرّب تاني.")

    pdf = build_pdf(sheet)
    # An HTTP header is latin-1: the Arabic name travels as an RFC 5987 field and
    # the plain filename stays ASCII for older clients.
    ascii_name = "MH-sheet-" + (re.sub(r"[^A-Za-z0-9]+", "-", sheet["kind"]).strip("-").lower() or "sheet")
    utf8_name = quote(f"MH-{sheet['title'][:40]}.pdf")
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{ascii_name}.pdf"; filename*=UTF-8\'\'{utf8_name}'
            ),
            "Cache-Control": "no-store",
        },
    )

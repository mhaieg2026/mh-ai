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
GOLD = HexColor("#C9A227")
INK = HexColor("#14140F")
GREY = HexColor("#5A5A52")
LINE = HexColor("#D9CFAF")
CREAM = HexColor("#FBF7EC")
GREEN = HexColor("#1F5A3A")     # the booklets' heading colour
BRAND_NAME = "MR. MOHAMED HANY"
BRAND_PHONE = "01064654875"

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
    """Draws the cover and the body in MH's own booklet identity.

    The cover is the brand's: a dark Cairo night, a gold frame, the circular MH
    monogram, a white title, «شرح» and the grade, and his name and number at the
    foot. Every inner page carries the MH watermark behind the text, green
    headings and the footer with his name, number and the page.
    """

    def __init__(self, out: io.BytesIO, sheet: dict) -> None:
        self.c = canvas.Canvas(out, pagesize=A4)
        self.width, self.height = A4
        self.margin = 52
        self.sheet = sheet
        self.page = 0
        self._out = out

    # ---------- shared bits ----------
    def _skyline(self, base_y: float, scale: float = 1.0, color=HexColor("#2A2118")) -> None:
        """A Cairo silhouette: domes, minarets and a pyramid, drawn in shapes."""
        c = self.c
        c.setFillColor(color)
        step = 34 * scale
        x = 0.0
        heights = [26, 34, 22, 44, 30, 20, 38, 26, 46, 24, 32, 20, 40, 28, 36, 22, 30, 42, 24, 34]
        i = 0
        while x < self.width + step:
            h = heights[i % len(heights)] * scale
            c.rect(x, base_y, step * 0.72, h, fill=1, stroke=0)
            if i % 5 == 2:
                # a dome on this block
                c.circle(x + step * 0.36, base_y + h, step * 0.34, fill=1, stroke=0)
            if i % 7 == 3:
                # a minaret
                c.rect(x + step * 0.8, base_y, step * 0.16, h + 40 * scale, fill=1, stroke=0)
                c.circle(x + step * 0.88, base_y + h + 44 * scale, step * 0.12, fill=1, stroke=0)
            x += step
            i += 1
        # one pyramid, the city's other silhouette
        c.setFillColor(color)
        p = c.beginPath()
        p.moveTo(self.width * 0.62, base_y)
        p.lineTo(self.width * 0.74, base_y + 92 * scale)
        p.lineTo(self.width * 0.86, base_y)
        p.close()
        c.drawPath(p, fill=1, stroke=0)

    def _watermark(self) -> None:
        """MH behind the text, faint enough to read through."""
        c = self.c
        c.saveState()
        c.setFillColor(HexColor("#EFE6CC"))
        c.setFont("Helvetica-Bold", 175)
        c.translate(self.width / 2, self.height / 2 - 40)
        c.rotate(18)
        c.drawCentredString(0, 0, "MH")
        c.restoreState()

    def _footer(self) -> None:
        c = self.c
        c.setFillColor(GOLD)
        c.setFont("Helvetica-Bold", 10)
        c.drawString(self.margin, self.margin - 18, BRAND_NAME)
        c.setFont("Helvetica", 9)
        c.setFillColor(GREY)
        c.drawString(self.margin + pdfmetrics.stringWidth(BRAND_NAME, "Helvetica-Bold", 10) + 8,
                     self.margin - 18, BRAND_PHONE)
        c.setFont("Helvetica-Bold", 10)
        c.setFillColor(GOLD)
        c.drawRightString(self.width - self.margin, self.margin - 18, str(self.page))

    # ---------- cover ----------
    def cover(self) -> None:
        c, w, h = self.c, self.width, self.height
        c.setFillColor(HexColor("#0E0F12"))
        c.rect(0, 0, w, h, fill=1, stroke=0)

        # a warm glow behind the title, then the city at the foot of the page
        self._skyline(96, 1.0)
        self._skyline(64, 1.35, HexColor("#1A1712"))

        c.setStrokeColor(GOLD)
        c.setLineWidth(2.4)
        c.rect(26, 26, w - 52, h - 52, fill=0, stroke=1)
        c.setLineWidth(0.9)
        c.rect(34, 34, w - 68, h - 68, fill=0, stroke=1)

        # monogram
        cx, cy = w / 2, h - 168
        c.setFillColor(GOLD)
        c.circle(cx, cy, 46, fill=1, stroke=0)
        c.setFillColor(HexColor("#0E0F12"))
        c.setFont("Helvetica-Bold", 34)
        c.drawCentredString(cx, cy - 12, "MH")
        c.setFillColor(GOLD)
        c.setFont("Helvetica-Bold", 11)
        c.drawCentredString(cx, cy - 66, BRAND_NAME)

        c.setFillColor(HexColor("#FFFFFF"))
        c.setFont(FONT_BOLD, 34)
        y = h - 300
        for line in _wrap(shape(self.sheet["title"]), FONT_BOLD, 34, w - 2 * self.margin)[:4]:
            c.drawCentredString(w / 2, y, line)
            y -= 46

        c.setFillColor(GOLD)
        c.setFont(FONT_BOLD, 22)
        c.drawCentredString(w / 2, y - 10, shape(self.sheet["kind"]))

        grade = self.sheet["grade"] or ""
        if grade:
            c.setFillColor(HexColor("#E8E3D6"))
            c.setFont(FONT_REGULAR, 17)
            c.drawCentredString(w / 2, y - 46, shape(grade))

        if self.sheet["subject"]:
            c.setFillColor(GOLD)
            c.setFont(FONT_REGULAR, 14)
            c.drawCentredString(w / 2, y - 74, shape(self.sheet["subject"]))

        if self.sheet["intro"]:
            c.setFillColor(HexColor("#CFC9BB"))
            c.setFont(FONT_REGULAR, 14)
            intro_y = y - 118
            for line in _wrap(shape(self.sheet["intro"]), FONT_REGULAR, 14, w - 2 * self.margin - 60)[:5]:
                c.drawCentredString(w / 2, intro_y, line)
                intro_y -= 24

        c.setFillColor(HexColor("#FFFFFF"))
        c.setFont(FONT_BOLD, 17)
        c.drawCentredString(w / 2, 196, BRAND_NAME)
        c.setFillColor(GOLD)
        c.setFont("Helvetica-Bold", 14)
        c.drawCentredString(w / 2, 172, BRAND_PHONE)
        c.setFont(FONT_REGULAR, 11)
        c.setFillColor(HexColor("#B9B2A2"))
        c.drawCentredString(w / 2, 150, shape("ثانوية عامة — تاريخ"))

        self.c.showPage()
        self.page = 0

    # ---------- body ----------
    def _frame(self) -> None:
        c, w, h = self.c, self.width, self.height
        c.setFillColor(CREAM)
        c.rect(0, 0, w, h, fill=1, stroke=0)
        self._watermark()
        c.setStrokeColor(GOLD)
        c.setLineWidth(1.1)
        c.rect(self.margin / 2, self.margin / 2, w - self.margin, h - self.margin, fill=0, stroke=1)
        self.page += 1
        self._footer()

    def _new_page(self) -> None:
        self.c.showPage()
        self._frame()
        self.y = self.height - self.margin - 40

    def _line(self, text: str, font: str, size: float, color, *, gap: float = 8, indent: float = 0) -> None:
        for line in _wrap(shape(text), font, size, self.width - 2 * self.margin - indent):
            if self.y < self.margin + 44:
                self._new_page()
            self.c.setFillColor(color)
            self.c.setFont(font, size)
            self.c.drawRightString(self.width - self.margin - indent, self.y, line)
            self.y -= size + gap

    def _heading(self, text: str) -> None:
        if self.y < self.margin + 110:
            self._new_page()
        self.y -= 10
        self.c.setFillColor(GREEN)
        self.c.setFont(FONT_BOLD, 20)
        self.c.drawRightString(self.width - self.margin, self.y, shape(text))
        self.y -= 10
        self.c.setStrokeColor(GREEN)
        self.c.setLineWidth(1.4)
        self.c.line(self.margin, self.y, self.width - self.margin, self.y)
        self.y -= 24

    def body(self) -> None:
        # The cover already ended its page: frame this one instead of adding a
        # blank page between them.
        self._frame()
        self.y = self.height - self.margin - 46

        self.c.setFillColor(INK)
        self.c.setFont(FONT_BOLD, 26)
        for line in _wrap(shape(self.sheet["title"]), FONT_BOLD, 26, self.width - 2 * self.margin):
            self.c.drawRightString(self.width - self.margin, self.y, line)
            self.y -= 34
        self.y -= 6

        if self.sheet["objectives"]:
            self._heading("أهداف الورقة")
            for item in self.sheet["objectives"]:
                self._line("• " + item, FONT_REGULAR, 15, INK, gap=10)

        for section in self.sheet["sections"]:
            self._heading(section["heading"])
            for point in section["points"]:
                self._line("• " + point, FONT_REGULAR, 15, INK, gap=10)

        if self.sheet["questions"]:
            self._heading("أسئلة وإجاباتها")
            for index, qa in enumerate(self.sheet["questions"], start=1):
                self._line(f"{index}) {qa['q']}", FONT_BOLD, 15, INK, gap=8)
                self._line("الإجابة: " + qa["a"], FONT_REGULAR, 14, GREY, gap=14, indent=12)
        self.c.showPage()

    def build(self) -> bytes:
        _register_fonts()
        self.cover()
        self.body()
        self.c.save()
        return self._out.getvalue()


class SheetIn(BaseModel):
    topic: str
    kind: str = "lesson"
    subject: str | None = None
    grade: str | None = None


def build_pdf(sheet: dict) -> bytes:
    """The whole document as bytes, ready to stream to the browser."""
    _register_fonts()
    buffer = io.BytesIO()
    Sheet(buffer, sheet).build()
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

"""تصحيح الإجابات: a marked paper, not a guess.

The student's answers arrive as a photo of the answer sheet, a PDF, or text
typed in the app. The free Gemini vision reads the picture, the model judges
each answer against the answer key (or against the curriculum when no key is
attached), and this module turns that into the report the chat shows: what is
right, what is wrong, the mark, and why each answer lost its mark.

The arithmetic is done here and not by the model. The model decides one
question's mark; this file adds them up, so a report can never say 12 out of 10.
When no answer key is attached the report says so out loud: the marks came from
the model's own knowledge of the syllabus and are worth a look before they go
to a student.
"""

from __future__ import annotations

import base64
import json
import logging
import re

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile

from .ai import generate_reply
from .auth import require_quota
from .config import settings
from .files import FileError, IMAGE_TYPES, MAX_BYTES, extract_text

log = logging.getLogger("mh_ai.grading")

# One photo of a paper, read once, plus one grading call: two free Gemini calls.
# It has its own daily kind, so marking a class does not eat the day's file reads.
router = APIRouter(prefix="/api", tags=["grading"], dependencies=[Depends(require_quota("grade"))])

MAX_QUESTIONS = 60
MAX_MARK = 100.0
MAX_SHEET_CHARS = 24_000        # a long exam is ~6k; the rest is noise
MAX_KEY_CHARS = 24_000
MAX_TEXT_INPUT = 40_000
GRADE_MAX_TOKENS = 3000         # a line per question, not a chat reply

READ_SHEET = (
    "دي صورة ورقة إجابة طالب في امتحان. اكتب كل اللي فيها زي ما هو: رقم كل سؤال، "
    "نص إجابة الطالب، وأي درجة أو علامة كتبها المدرس. متصلحش إجابة ومتضيفش حاجة من "
    "عندك، ولو حاجة مش مقروءة اكتب [مش واضح] مكانها."
)
READ_KEY = (
    "دي صورة ورقة إجابة نموذجية (مفتاح تصحيح) أو ورقة امتحان. اكتب الأسئلة "
    "والإجابات النموذجية اللي فيها زي ما هي، من غير تصحيح ولا إضافة."
)

GRADE_RULES = """انت مدرّس مصري بتصحح ورقة إجابة. رجّع JSON بس، من غير أي كلام حواليه، بالشكل ده:
{
  "student": "اسم الطالب لو مكتوب، وإلا سيبها فاضية",
  "sheet": "اسم الامتحان أو الورقة لو ظاهر",
  "questions": [
    {"n": 1, "q": "نص السؤال", "student": "إجابة الطالب زي ما هي",
     "answer": "الإجابة الصحيحة", "verdict": "صح", "marks": 1, "max": 1,
     "why": ""}
  ],
  "notes": "ملاحظة عامة قصيرة على الورقة"
}
قواعد:
- صحّح كل سؤال لوحده. حدد max لكل سؤال، ولو مش معروف خليه 1.
- verdict واحدة من: «صح» إجابة كاملة، «نص» إجابة ناقصة، «غلط» إجابة غلط، «فاضي» الطالب سابه.
- marks رقم من 0 لـ max، ومتزوّدش عن max.
- why سطر واحد بالعامية المصرية يقول الغلط فين والإجابة الصح إيه. لو الإجابة صح سيبها فاضية.
- انقل إجابة الطالب زي ما هي، ومتغيّرش كلامه ولا تصلّح إملاءه في خانة إجابته.
- لو مفيش مفتاح إجابة، صحّح بمعرفتك بالمنهج المصري، واذكر في notes إن التصحيح من غير مفتاح.
- متخترعش أسئلة مش في الورقة، ومتسيبش سؤال من غير حكم.
"""


class GradeError(Exception):
    """Carries a short Egyptian-Arabic message the app can show as-is."""


class GradeInputError(GradeError):
    """The request itself is wrong: a 400, not a 502."""


# --------------------------------------------------------------------------
# The one seam every model call goes through, so tests never touch a provider.
# --------------------------------------------------------------------------


async def ask_model(prompt: str, image: tuple[bytes, str] | None = None) -> str:
    """One free call: text, or text plus a picture.

    Grading output is longer than a chat reply, so it asks for its own token
    budget instead of the chat's 800. With no Gemini key the text path still
    works through the app's normal provider chain; a picture cannot be read
    without the vision key, and says so instead of grading a blank sheet.
    """
    if settings.gemini_api_key:
        return await _gemini(prompt, image)
    if image is not None:
        raise GradeError("قراية صورة ورقة الإجابة محتاجة مفتاح جيميني المجاني على السيرفر.")
    raw, _provider = await generate_reply(prompt)
    return raw


async def _gemini(prompt: str, image: tuple[bytes, str] | None = None) -> str:
    """Gemini generateContent, with room for a whole sheet's report."""
    from .ai import PROVIDERS

    parts: list[dict] = [{"text": prompt}]
    if image is not None:
        data, mime = image
        parts.append({"inlineData": {"mimeType": mime, "data": base64.b64encode(data).decode()}})
    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": GRADE_MAX_TOKENS},
    }
    provider = PROVIDERS["gemini"]
    models = (provider.default_model, *provider.fallback_models)
    headers = {"x-goog-api-key": settings.gemini_api_key, "Content-Type": "application/json"}
    url = f"{provider.base_url}/models/{{model}}:generateContent"

    errors: list[str] = []
    async with httpx.AsyncClient(timeout=90) as client:
        for model in models:
            try:
                res = await client.post(url.format(model=model), json=payload, headers=headers)
            except httpx.HTTPError as exc:
                errors.append(f"{model}: {exc.__class__.__name__}")
                continue
            if res.status_code != 200:
                errors.append(f"{model}: HTTP {res.status_code}")
                log.warning("grading call failed on %s: %s %s", model, res.status_code, res.text[:160])
                continue
            for candidate in res.json().get("candidates", []) or []:
                for part in (candidate.get("content", {}) or {}).get("parts", []) or []:
                    text = (part.get("text") or "").strip()
                    if text:
                        return text
            errors.append(f"{model}: empty answer")
    raise GradeError("مش قادر أقرا الورقة دلوقتي (" + "; ".join(errors[:2]) + "). جرّب تاني بعد شوية.")


# --------------------------------------------------------------------------
# Reading the two papers
# --------------------------------------------------------------------------


async def _upload_bytes(upload: UploadFile | None, label: str) -> tuple[bytes, str, str]:
    if upload is None:
        return b"", "", ""
    data = await upload.read()
    if not data:
        raise GradeInputError(f"{label} وصل فاضي. جرّب ترفعه تاني.")
    if len(data) > MAX_BYTES:
        raise GradeInputError(
            f"{label} أكبر من {MAX_BYTES // (1024 * 1024)} ميجا. صوّر الصفحة بدقة أقل أو قسّمها."
        )
    return data, upload.filename or "file", upload.content_type or ""


def _is_image(name: str, content_type: str) -> bool:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return content_type in IMAGE_TYPES or ext in ("jpg", "jpeg", "png", "webp", "gif", "heic")


async def read_paper(data: bytes, name: str, content_type: str, prompt: str) -> str:
    """The text of one paper: a picture through vision, a document by its text."""
    if not data:
        return ""
    try:
        text, kind = extract_text(data, name, content_type)
    except FileError as exc:
        # extract_text knows images carry no text of their own; anything else it
        # refuses is a file this feature cannot use.
        if _is_image(name, content_type):
            text, kind = "", "image"
        else:
            raise GradeInputError(str(exc)) from exc
    if kind == "image" or _is_image(name, content_type):
        mime = content_type if content_type in IMAGE_TYPES else "image/jpeg"
        text = await ask_model(prompt, (data, mime))
    text = (text or "").strip()
    if not text:
        raise GradeInputError("مفيش نص واضح في الملف ده. صوّر الورقة بإضاءة أحسن وجرّب تاني.")
    return text


# --------------------------------------------------------------------------
# The report: the model judges, this code counts
# --------------------------------------------------------------------------

VERDICTS = {
    "correct": "correct", "صح": "correct", "صحيح": "correct", "true": "correct",
    "سليم": "correct", "صحه": "correct", "صحة": "correct",
    "partial": "partial", "نص": "partial", "نصف": "partial", "جزئي": "partial",
    "partly": "partial", "half": "partial", "جزئية": "partial",
    "wrong": "wrong", "غلط": "wrong", "خطأ": "wrong", "خطا": "wrong", "false": "wrong",
    "incorrect": "wrong", "مرفوض": "wrong",
    "blank": "blank", "فاضي": "blank", "فارغ": "blank", "مفيش": "blank", "empty": "blank",
}
LABELS = {"correct": "صح", "partial": "نص", "wrong": "غلط", "blank": "فاضي", "unclear": "مش واضح"}


def _clean(value: object, fallback: str = "") -> str:
    if isinstance(value, (int, float)):
        value = str(value)
    return value.strip() if isinstance(value, str) and value.strip() else fallback


def _num(value: object, default: float = 0.0) -> float:
    try:
        return float(str(value).replace("٫", ".").replace(",", ".").strip())
    except (TypeError, ValueError):
        return default


def _half(value: float) -> float:
    """Marks land on half points: 0.5 and 1.5 print, 0.3333 does not."""
    return round(value * 2) / 2


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def parse_json(raw: str) -> dict:
    """The model's JSON, tolerating a fenced block or a sentence around it."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"```$", "", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise GradeError("الرد رجع مش مفهوم. جرّب تصحح تاني.")
    try:
        data = json.loads(text[start : end + 1])
    except ValueError as exc:
        raise GradeError("الرد رجع مش مفهوم. جرّب تصحح تاني.") from exc
    if not isinstance(data, dict):
        raise GradeError("الرد رجع مش مفهوم. جرّب تصحح تاني.")
    return data


def _verdict_of(raw: dict) -> str:
    word = _clean(raw.get("verdict") or raw.get("status") or raw.get("result")).lower()
    for key, verdict in VERDICTS.items():
        if word == key or word.startswith(key + " "):
            return verdict
    for key, verdict in VERDICTS.items():
        if key in word:
            return verdict
    return ""


def _question(raw: object, index: int) -> dict | None:
    """One line of the report, with the mark clamped and half-rounded here."""
    if not isinstance(raw, dict):
        return None
    q = _clean(raw.get("q") or raw.get("question") or raw.get("text"))
    student = _clean(raw.get("student") or raw.get("student_answer") or raw.get("studentAnswer"))
    answer = _clean(raw.get("answer") or raw.get("correct") or raw.get("model_answer"))
    if not q and not student:
        return None

    max_mark = _clamp(_num(raw.get("max"), 1.0), 0.5, MAX_MARK)
    verdict = _verdict_of(raw)
    has_marks = raw.get("marks") not in (None, "")
    if has_marks:
        marks = _clamp(_half(_num(raw.get("marks"), 0.0)), 0.0, max_mark)
    elif verdict == "correct":
        marks = max_mark
    elif verdict == "partial":
        marks = _clamp(_half(max_mark / 2), 0.0, max_mark)
    elif verdict in ("wrong", "blank"):
        marks = 0.0
    else:
        marks = 0.0

    if not verdict:
        if not has_marks:
            verdict = "unclear"
        elif marks >= max_mark:
            verdict = "correct"
        elif marks <= 0:
            verdict = "wrong"
        else:
            verdict = "partial"

    number = _clean(raw.get("n") or raw.get("number")) or str(index)
    return {
        "n": number,
        "q": q,
        "student": student,
        "answer": answer,
        "verdict": verdict,
        "label": LABELS.get(verdict, verdict),
        "marks": marks,
        "max": max_mark,
        "why": _clean(raw.get("why") or raw.get("explanation") or raw.get("note")),
    }


def _fmt_mark(value: float) -> str:
    """1 not 1.0, 1.5 stays 1.5."""
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


def build_report(data: dict, *, title: str = "", basis: str = "knowledge") -> dict:
    """The structured report, with every total computed from the per-question marks."""
    questions: list[dict] = []
    for raw in (data.get("questions") or data.get("answers") or [])[:MAX_QUESTIONS]:
        item = _question(raw, len(questions) + 1)
        if item is not None:
            questions.append(item)
    if not questions:
        raise GradeError("مقدرتش أطلع أسئلة من الورقة. اتأكد إن الصورة واضحة وجرّب تاني.")

    counted = [q for q in questions if q["verdict"] != "unclear"]
    if not counted:
        raise GradeError("الرد رجع من غير أي حكم على الأسئلة. جرّب تصحح تاني.")

    total = _half(sum(q["marks"] for q in counted))
    max_total = _half(sum(q["max"] for q in counted))
    percent = int(round(total / max_total * 100)) if max_total > 0 else 0
    counts = {
        "correct": sum(1 for q in counted if q["verdict"] == "correct"),
        "partial": sum(1 for q in counted if q["verdict"] == "partial"),
        "wrong": sum(1 for q in counted if q["verdict"] == "wrong"),
        "blank": sum(1 for q in counted if q["verdict"] == "blank"),
    }
    return {
        "title": _clean(title) or _clean(data.get("sheet") or data.get("title")),
        "student": _clean(data.get("student") or data.get("name")),
        "basis": basis,
        "questions": questions,
        "total": total,
        "max_total": max_total,
        "percent": percent,
        "counts": counts,
        "unclear": sum(1 for q in questions if q["verdict"] == "unclear"),
        "notes": _clean(data.get("notes")),
    }


def _cut(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def report_text(report: dict) -> str:
    """The report as the chat shows it: one block, no markdown, easy to read."""
    lines: list[str] = []
    head = "صححت"
    if report["title"]:
        head += f" «{_cut(report['title'], 60)}»"
    if report["student"]:
        head += f" لـ {_cut(report['student'], 40)}"
    lines.append(head)
    lines.append(
        f"الدرجة: {_fmt_mark(report['total'])} من {_fmt_mark(report['max_total'])} "
        f"({report['percent']}%)"
    )
    counts = report["counts"]
    parts = [f"صح {counts['correct']}", f"نص {counts['partial']}", f"غلط {counts['wrong']}"]
    if counts["blank"]:
        parts.append(f"فاضي {counts['blank']}")
    lines.append(" · ".join(parts))

    mistakes = [q for q in report["questions"] if q["verdict"] in ("wrong", "blank", "partial")]
    if mistakes:
        lines.append("")
        lines.append("اللي محتاج مراجعة:")
        for q in mistakes:
            lines.append(f"{q['n']}) {q['label']} — {_cut(q['q'], 140) or 'سؤال ' + q['n']}")
            lines.append(f"   إجابتك: {_cut(q['student'], 200) or 'مفيش'}")
            if q["answer"]:
                lines.append(f"   الصح: {_cut(q['answer'], 220)}")
            if q["why"]:
                lines.append(f"   ليه: {_cut(q['why'], 240)}")

    unclear = [q for q in report["questions"] if q["verdict"] == "unclear"]
    if unclear:
        lines.append("")
        lines.append("أسئلة مش قادر أحدد إجابتها — راجعها بنفسك: " +
                     "، ".join(str(q["n"]) for q in unclear))

    if report["basis"] != "key":
        lines.append("")
        lines.append("مفيش مفتاح إجابة مرفوع، فالتصحيح على معرفة المنهج — راجع الدرجات قبل ما تسلّمها.")
    if report["notes"]:
        lines.append("")
        lines.append("ملاحظة: " + _cut(report["notes"], 300))
    return "\n".join(lines)


# --------------------------------------------------------------------------
# The endpoint
# --------------------------------------------------------------------------


@router.post("/grade")
async def grade_paper(
    file: UploadFile | None = File(default=None),
    answers: str | None = Form(default=None),
    key_file: UploadFile | None = File(default=None),
    key: str | None = Form(default=None),
    subject: str | None = Form(default=None),
    title: str | None = Form(default=None),
):
    """Mark one answer sheet: a picture, a document, or answers typed in the app.

    Returns the structured report and the same report as chat text, so the app
    shows it straight away and anything else can reuse the numbers.
    """
    try:
        typed = (answers or "").strip()[:MAX_TEXT_INPUT]
        data, name, ctype = await _upload_bytes(file, "ورقة الإجابة")
        key_data, key_name, key_ctype = await _upload_bytes(key_file, "مفتاح الإجابة")
        key_text = (key or "").strip()[:MAX_TEXT_INPUT]
        if not data and not typed:
            raise GradeInputError("ارفع صورة ورقة الإجابة أو اكتب الإجابات الأول.")

        sheet_text = typed
        if data:
            sheet_text = await read_paper(data, name, ctype, READ_SHEET)
        if key_data and not key_text:
            key_text = await read_paper(key_data, key_name, key_ctype, READ_KEY)
    except GradeInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except GradeError as exc:
        log.warning("grading read failed: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    prompt = GRADE_RULES
    if subject and subject.strip():
        prompt += f"\n\nالمادة: {subject.strip()[:120]}"
    prompt += "\n\nورقة إجابة الطالب:\n" + sheet_text[:MAX_SHEET_CHARS]
    if key_text:
        prompt += "\n\nمفتاح الإجابة:\n" + key_text[:MAX_KEY_CHARS]
    else:
        prompt += "\n\nمفيش مفتاح إجابة مرفوع."

    try:
        raw = await ask_model(prompt)
        report = build_report(raw if isinstance(raw, dict) else parse_json(raw),
                              title=(title or "").strip(), basis="key" if key_text else "knowledge")
    except GradeError as exc:
        log.warning("grading model failed: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:  # a provider hiccup must not look like a wrong paper
        log.exception("grading failed: %s", exc)
        raise HTTPException(status_code=502, detail="مش قادر أصحح دلوقتي. جرّب تاني.") from exc

    return {"report": report, "text": report_text(report)}

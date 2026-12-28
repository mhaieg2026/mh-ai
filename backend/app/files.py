"""Files for MH AI: read a document, summarise it, translate it.

What the app can open:
  PDF        - text layer via pypdf (a scanned PDF has none, so it says so)
  Word       - the XML inside the .docx, no extra dependency
  text       - txt, md, csv, json, and code files as plain UTF-8
  images     - sent to Gemini vision, which reads the text inside them

Summaries and translations come from the same free Gemini key the chat uses,
in Egyptian Arabic unless another language is asked for. Nothing here needs a
paid key, an account or a card, and no file is stored: it is read, answered and
dropped.
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import re
import zipfile
from xml.etree import ElementTree

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel

from .ai import PROVIDERS
from .auth import require_quota
from .config import settings

log = logging.getLogger("mh_ai.files")

router = APIRouter(dependencies=[Depends(require_quota("file"))])

MAX_BYTES = 10 * 1024 * 1024          # a phone upload, not a data dump
MAX_CHARS = 120_000                   # roughly 40k tokens, enough for a booklet
TEXT_EXTENSIONS = {"txt", "md", "csv", "json", "log", "html", "py", "js", "css", "xml", "yaml", "yml"}
IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/heic", "image/gif"}

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
TAGS = re.compile(r"<[^>]+>")
SPACES = re.compile(r"[ \t]+")

SUMMARY_PROMPT = (
    "لخص النص ده بالعامية المصرية. ابدأ بجملة واحدة تقول الموضوع، وبعدين أهم النقاط "
    "في صورة نقاط قصيرة. سيب الأرقام والأسماء المهمة زي ما هي، ومتخترعش أي حاجة مش في النص."
)
TRANSLATE_PROMPT = "ترجم النص ده إلى {target}. سيب التنسيق زي ما هو، ومتضيفش أي تعليق من عندك."


class FileError(Exception):
    """A short Egyptian-Arabic message the app can show as-is."""


def _extension(filename: str) -> str:
    return filename.rsplit(".", 1)[-1].lower() if "." in filename else ""


def _clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = SPACES.sub(" ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _pdf_text(data: bytes) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - the requirement ships with the app
        raise FileError("معلش، قراية الـPDF مش متاحة على السيرفر دلوقتي.") from exc

    try:
        reader = PdfReader(io.BytesIO(data))
    except Exception as exc:
        raise FileError("معلش، الملف مش PDF سليم أو متحمي بكلمة سر.") from exc

    pages = []
    for page in reader.pages[:80]:
        try:
            pages.append(page.extract_text() or "")
        except Exception:
            continue
    text = _clean("\n".join(pages))
    if len(text) < 40:
        raise FileError("الـPDF ده صور مش نص، فمش قادر أقراه. ابعت صفحة منه كصورة وأنا أقراها.")
    return text


def _docx_text(data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as bundle:
            xml = bundle.read("word/document.xml")
    except Exception as exc:
        raise FileError("معلش، ملف الوورد ده مش مقروء.") from exc

    try:
        root = ElementTree.fromstring(xml)
    except Exception as exc:
        raise FileError("معلش، ملف الوورد ده مش مقروء.") from exc

    namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    paragraphs = []
    for paragraph in root.iter(f"{namespace}p"):
        parts = [node.text or "" for node in paragraph.iter(f"{namespace}t")]
        if parts:
            paragraphs.append("".join(parts))
    text = _clean("\n".join(paragraphs))
    if not text:
        raise FileError("ملف الوورد ده فاضي أو فيه صور بس.")
    return text


def extract_text(data: bytes, filename: str, content_type: str = "") -> tuple[str, str]:
    """Returns (text, kind). Images return no text; they go to the vision model."""
    ext = _extension(filename)
    if ext == "pdf" or content_type == "application/pdf":
        return _pdf_text(data), "pdf"
    if ext in ("docx", "doc"):
        return _docx_text(data), "docx"
    if ext in TEXT_EXTENSIONS or (content_type or "").startswith("text/"):
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("utf-8", "ignore")
        text = _clean(text)
        if not text:
            raise FileError("الملف ده فاضي.")
        return text, "text"
    if ext in ("jpg", "jpeg", "png", "webp", "gif", "heic") or content_type in IMAGE_TYPES:
        return "", "image"
    raise FileError("معلش، النوع ده مش مدعوم. ابعت PDF أو Word أو صورة أو ملف نصي.")


async def _gemini(prompt: str, image: tuple[bytes, str] | None = None) -> str:
    """One Gemini call, text or text+image, on the app's free key."""
    if not settings.gemini_api_key:
        raise FileError("معلش، خدمة القراءة والتلخيص مش متظبطة على السيرفر دلوقتي.")

    parts: list[dict] = [{"text": prompt}]
    if image:
        data, mime = image
        parts.append({"inlineData": {"mimeType": mime, "data": base64.b64encode(data).decode()}})
    payload = {"contents": [{"parts": parts}], "generationConfig": {"temperature": 0.3}}

    provider = PROVIDERS["gemini"]
    models = (provider.default_model, *provider.fallback_models)
    headers = {"x-goog-api-key": settings.gemini_api_key, "Content-Type": "application/json"}

    last_error = ""
    async with httpx.AsyncClient(timeout=90) as client:
        for model in models:
            try:
                res = await client.post(GEMINI_URL.format(model=model), json=payload, headers=headers)
            except httpx.HTTPError as exc:
                last_error = exc.__class__.__name__
                continue
            if res.status_code != 200:
                last_error = f"{model}: HTTP {res.status_code}"
                log.warning("gemini file call failed: %s %s", last_error, res.text[:160])
                continue
            for candidate in res.json().get("candidates", []) or []:
                for part in (candidate.get("content", {}) or {}).get("parts", []) or []:
                    text = (part.get("text") or "").strip()
                    if text:
                        return text
            last_error = f"{model}: empty answer"
    raise FileError("معلش، مقدرتش أقرا الملف دلوقتي. جرّب تاني بعد شوية.")


async def _read_upload(upload: UploadFile) -> tuple[bytes, str]:
    data = await upload.read()
    if not data:
        raise FileError("الملف وصل فاضي. جرّب ترفعه تاني.")
    if len(data) > MAX_BYTES:
        raise FileError(
            f"الملف أكبر من {MAX_BYTES // (1024 * 1024)} ميجا. قسّمه أو ابعت نسخة أصغر."
        )
    return data, upload.filename or "file"


@router.post("/api/file/extract")
async def file_extract(file: UploadFile = File(...)):
    """The text inside a document, without any AI in the middle."""
    try:
        data, name = await _read_upload(file)
        text, kind = await asyncio.to_thread(
            extract_text, data, name, file.content_type or ""
        )
        if kind == "image":
            text = await _gemini("اكتب كل النص اللي في الصورة زي ما هو، من غير تعليق.", (data, file.content_type or "image/jpeg"))
    except FileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"filename": name, "kind": kind, "chars": len(text), "text": text[:MAX_CHARS]}


@router.post("/api/file/summarize")
async def file_summarize(file: UploadFile = File(...), lang: str = Form("ar")):
    """A short Egyptian-Arabic summary of a document or of a picture of one."""
    try:
        data, name = await _read_upload(file)
        text, kind = await asyncio.to_thread(
            extract_text, data, name, file.content_type or ""
        )
    except FileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        if kind == "image":
            prompt = SUMMARY_PROMPT + "\n\nالنص موجود في الصورة المرفقة."
            summary = await _gemini(prompt, (data, file.content_type or "image/jpeg"))
            chars = 0
        else:
            body = text[:MAX_CHARS]
            chars = len(body)
            summary = await _gemini(f"{SUMMARY_PROMPT}\n\nالنص:\n{body}")
    except FileError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"filename": name, "kind": kind, "chars": chars, "summary": summary}


@router.post("/api/file/translate")
async def file_translate(file: UploadFile = File(...), target: str = Form("en")):
    """Translate a document, or a picture of one, into another language."""
    names = {"en": "الإنجليزية", "ar": "العربية", "fr": "الفرنسية", "de": "الألمانية", "tr": "التركية"}
    goal = names.get(target.lower(), target)
    try:
        data, name = await _read_upload(file)
        text, kind = await asyncio.to_thread(
            extract_text, data, name, file.content_type or ""
        )
    except FileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    prompt = TRANSLATE_PROMPT.format(target=goal)
    try:
        if kind == "image":
            translation = await _gemini(prompt + "\n\nالنص موجود في الصورة المرفقة.", (data, file.content_type or "image/jpeg"))
            chars = 0
        else:
            body = text[:MAX_CHARS]
            chars = len(body)
            translation = await _gemini(f"{prompt}\n\nالنص:\n{body}")
    except FileError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"filename": name, "kind": kind, "chars": chars, "target": goal, "translation": translation}


class TextIn(BaseModel):
    text: str
    target: str = "en"


@router.post("/api/text/translate")
async def text_translate(payload: TextIn):
    """Translate text typed in the app (no upload needed)."""
    body = payload.text.strip()
    if len(body) < 2:
        raise HTTPException(status_code=400, detail="اكتب النص الأول.")
    names = {"en": "الإنجليزية", "ar": "العربية", "fr": "الفرنسية", "de": "الألمانية", "tr": "التركية"}
    goal = names.get(payload.target.lower(), payload.target)
    try:
        translation = await _gemini(f"{TRANSLATE_PROMPT.format(target=goal)}\n\nالنص:\n{body[:MAX_CHARS]}")
    except FileError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"target": goal, "translation": translation}

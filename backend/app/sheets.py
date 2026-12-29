"""جداول: CSV و Excel — قراءة، وكتابة ملف xlsx جاهز للتنزيل.

المستخدم بيرفع شيت، والمساعد يقراه ويحسب ويجاوب، أو يطلعله شيت جديد. كل ده
من غير أي خدمة مدفوعة: قراءة CSV بمكتبة بايثون القياسية، وxlsx بـopenpyxl.

الحدود مقصودة: أي شيت أكبر من الحد بيترجع مقطوع ومعاه علم `truncated`، عشان
الرد ميعلقش ولا الذاكرة تتفلّت على السيرفر الصغير.
"""

from __future__ import annotations

import csv
import io
from typing import Any

MAX_ROWS = 2000
MAX_COLS = 40
MAX_CELL = 200
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class SheetError(Exception):
    """الملف مش شيت مقروء."""


def _clean_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    return text[:MAX_CELL]


def _trim(rows: list[list[str]]) -> tuple[list[list[str]], bool]:
    cut = False
    out: list[list[str]] = []
    for row in rows[:MAX_ROWS]:
        if len(row) > MAX_COLS:
            row = row[:MAX_COLS]
            cut = True
        out.append(row)
    if len(rows) > MAX_ROWS:
        cut = True
    return out, cut


def read_csv(data: bytes, delimiter: str | None = None) -> dict[str, Any]:
    """CSV لمصفوفة صفوف، بأول صف كعناوين لو الصف فيه أكتر من قيمة."""
    text = None
    for encoding in ("utf-8-sig", "utf-8", "cp1256", "latin-1"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise SheetError("الملف مش نص مقروء.")
    sample = text[:4000]
    if not delimiter:
        try:
            delimiter = csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
        except csv.Error:
            delimiter = ","
    rows = [[_clean_cell(cell) for cell in row] for row in csv.reader(io.StringIO(text), delimiter=delimiter)]
    rows = [row for row in rows if any(cell.strip() for cell in row)]
    if not rows:
        raise SheetError("الملف فاضي.")
    rows, cut = _trim(rows)
    header = rows[0] if len(rows[0]) > 1 else []
    return {
        "kind": "csv",
        "sheets": [{"name": "csv", "header": header, "rows": rows, "row_count": len(rows)}],
        "delimiter": delimiter,
        "truncated": cut,
    }


def read_xlsx(data: bytes) -> dict[str, Any]:
    """كل شيت في ملف Excel: عناوينه وصفوفه، مع حد أقصى للصفوف والأعمدة."""
    try:
        from openpyxl import load_workbook
    except ImportError as error:  # pragma: no cover - covered by the requirements pin
        raise SheetError("قراءة Excel مش متظبطة على السيرفر دلوقتي.") from error
    try:
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as error:  # noqa: BLE001 - openpyxl raises many types
        raise SheetError("الملف مش ملف Excel صالح.") from error
    sheets: list[dict[str, Any]] = []
    truncated = False
    try:
        for sheet in book.worksheets[:8]:
            rows: list[list[str]] = []
            for row in sheet.iter_rows(values_only=True):
                rows.append([_clean_cell(cell) for cell in row])
                if len(rows) >= MAX_ROWS + 1:
                    truncated = True
                    break
            rows = [row for row in rows if any(cell.strip() for cell in row)]
            rows, cut = _trim(rows)
            truncated = truncated or cut
            header = rows[0] if rows and len(rows[0]) > 1 else []
            sheets.append(
                {"name": sheet.title, "header": header, "rows": rows, "row_count": len(rows)}
            )
    finally:
        book.close()
    if not sheets:
        raise SheetError("الملف مفيش فيه شيتات.")
    return {"kind": "xlsx", "sheets": sheets, "truncated": truncated}


def read_sheet(data: bytes, name: str = "") -> dict[str, Any]:
    """اقرا CSV أو xlsx من البايتس، وحدّد النوع من الاسم أو المحتوى."""
    lower = (name or "").lower()
    if lower.endswith((".xlsx", ".xlsm")):
        return read_xlsx(data)
    if lower.endswith((".csv", ".tsv", ".txt")):
        return read_csv(data, "\t" if lower.endswith(".tsv") else None)
    if data[:2] == b"PK":  # zip container: xlsx
        return read_xlsx(data)
    return read_csv(data)


def to_markdown(result: dict[str, Any], max_rows: int = 30) -> str:
    """الشيت كجدول ماركداون قصير، مناسب للرد في الشات."""
    sheet = result["sheets"][0]
    rows = sheet["rows"]
    if not rows:
        return ""
    width = max(len(row) for row in rows[: max_rows + 1])
    lines = []
    for index, row in enumerate(rows[: max_rows + 1]):
        cells = [cell.replace("|", "/") for cell in row] + [""] * (width - len(row))
        lines.append("| " + " | ".join(cells) + " |")
        if index == 0 and sheet.get("header"):
            lines.append("|" + "---|" * width)
    if len(rows) > max_rows + 1:
        lines.append(f"… وفي {len(rows) - max_rows - 1} صف كمان.")
    return "\n".join(lines)


def write_xlsx(rows: list[list[Any]], title: str = "MH AI") -> bytes:
    """اعمل ملف xlsx من مصفوفة صفوف، وأرجّع البايتس."""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill
    except ImportError as error:  # pragma: no cover
        raise SheetError("كتابة Excel مش متظبطة على السيرفر دلوقتي.") from error
    book = Workbook()
    sheet = book.active
    sheet.title = (title or "MH AI")[:28] or "MH AI"
    for row in rows:
        sheet.append([_clean_cell(cell) for cell in row])
    if rows:
        header = PatternFill("solid", fgColor="C9A227")
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="101114")
            cell.fill = header
        sheet.freeze_panes = "A2"
    for column, _ in enumerate(rows[0] if rows else [], start=1):
        letter = sheet.cell(row=1, column=column).column_letter
        sheet.column_dimensions[letter].width = 18
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()

"""Numbers in, a picture and a short analysis out.

A CSV/TSV pasted in the chat, an uploaded .xlsx, or a handful of numbers in a
sentence: the same three steps run, all on this machine and with no key and no
network.

  1. parse   - rows out of the text or the sheet (stdlib `csv`, and the XML
               inside an .xlsx through `zipfile`, the same way files.py reads a
               .docx)
  2. analyse - count, total, mean, median, min/max, the change from the first
               value to the last, the trend, and each item's share of the total
  3. draw    - one PNG with matplotlib: bars for a few categories, a line when
               the labels are periods or there are many points

Arabic is shaped with arabic-reshaper + python-bidi (the app already ships them
for the study PDFs) and drawn in Amiri, the font in app/static/fonts, so a title
and the axis labels read right-to-left instead of as isolated letters.

Nothing here reads the clock, writes a file or calls a provider: the same input
gives the same numbers and the same picture, which is what the tests pin down.
"""

from __future__ import annotations

import csv
import io
import logging
import os
import re
import tempfile
import threading
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree

log = logging.getLogger("mh_ai.charts")

FONT_DIR = Path(__file__).parent / "static" / "fonts"

# The brand colours, the same ones the study PDFs use.
GOLD = "#C9A227"
INK = "#14140F"
GREY = "#5A5A52"
LINE = "#D9CFAF"
CREAM = "#FBF7EC"

# A phone upload, not a data dump. Bigger is refused with a sentence, never
# truncated silently: a chart of half the rows is a wrong chart.
MAX_BYTES = 6 * 1024 * 1024
MAX_CHARS = 20000
MAX_ROWS = 5000
MAX_POINTS = 60          # more than this on a phone screen is a smudge
MAX_CATEGORIES = 10      # above this a bar chart becomes a line chart
MAX_LABEL = 24
MAX_TITLE = 60

_NUM = re.compile(r"[-+−]?\(?\d[\d.,٬٫]*\)?\s*%?")
_DIGITS = str.maketrans(
    "٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٬٫−",
    "01234567890123456789,.-",
)
_CURRENCY = re.compile(
    r"(جنيه|جنية|ج\.م|ريال|درهم|دينار|دولار|يورو|egp|usd|eur|sar|aed|%|٪)",
    re.I,
)
_MONTHS = {
    "يناير", "فبراير", "مارس", "ابريل", "أبريل", "مايو", "يونيو", "يوليو",
    "اغسطس", "أغسطس", "سبتمبر", "اكتوبر", "أكتوبر", "نوفمبر", "ديسمبر",
    "محرم", "صفر", "ربيع", "جمادي", "جمادى", "رجب", "شعبان", "رمضان",
    "شوال", "ذو", "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug",
    "sep", "oct", "nov", "dec",
}
_DAY_WORDS = {
    "السبت", "الاحد", "الأحد", "الاثنين", "الإثنين", "الثلاثاء", "الاربع",
    "الأربع", "الخميس", "الجمعة", "sat", "sun", "mon", "tue", "wed", "thu", "fri",
}
_PERIOD_HINTS = _MONTHS | _DAY_WORDS | {"اسبوع", "أسبوع", "شهر", "سنه", "سنة", "ربع", "سنه", "q1", "q2", "q3", "q4"}

_BAR = "bar"
_LINE = "line"


class ChartError(Exception):
    """A short Egyptian-Arabic sentence the chat can print as it is."""


@dataclass
class Table:
    """One series ready to analyse: a label and a value per row."""

    labels: list[str]
    values: list[float]
    title: str = ""
    unit: str = ""
    source: str = "text"
    extra: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if len(self.labels) != len(self.values):
            raise ChartError("الصفوف مش متطابقة: عندي عنوان من غير رقم أو رقم من غير عنوان.")
        if len(self.values) < 2:
            raise ChartError("محتاج رقمين على الأقل عشان أحسب متوسط أو اتجاه.")
        if len(self.values) > MAX_ROWS:
            raise ChartError(f"الأرقام كتير أوي ({len(self.values)}). ابعت لحد {MAX_ROWS} صف.")
        for value in self.values:
            if value != value or value in (float("inf"), float("-inf")):
                raise ChartError("فيه رقم مش صالح في البيانات.")


# ------------------------------------------------------------------ numbers ---
def to_number(raw: str) -> float | None:
    """A number out of a cell: Arabic-Indic digits, ٫ decimals, ٬ thousands.

    Returns None when the cell holds no number at all. A trailing unit ("120
    جنيه", "25%") is dropped; a negative in parentheses becomes a minus.
    """
    text = (raw or "").strip()
    if not text:
        return None
    text = text.translate(_DIGITS)
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1]
    text = _CURRENCY.sub("", text).strip()
    text = text.replace("\u00a0", " ").replace(" ", "")
    if not re.fullmatch(r"[-+]?\d[\d.,]*", text):
        return None
    if "," in text and "." in text:
        # The last one seen is the decimal separator.
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        parts = text.split(",")
        if len(parts) == 2 and len(parts[1]) != 3:
            text = ".".join(parts)
        elif all(len(part) == 3 for part in parts[1:]):
            text = "".join(parts)
        else:
            text = ".".join(parts)
    try:
        value = float(text)
    except ValueError:
        return None
    return -value if negative else value


def fmt(value: float) -> str:
    """A number as the reply shows it: thousands separated, no trailing .0."""
    if value != value:
        return "—"
    rounded = round(value, 2)
    if abs(rounded) >= 1000:
        text = f"{rounded:,.2f}".rstrip("0").rstrip(".")
        return text
    text = f"{rounded:.2f}".rstrip("0").rstrip(".")
    return text or "0"


def png_size(data: bytes) -> tuple[int, int]:
    """Width and height from a PNG's own header, for the artifact card."""
    if len(data) < 24 or not data.startswith(b"\x89PNG"):
        return (0, 0)
    return (int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big"))


def pct(value: float) -> str:
    return f"{round(value, 1):g}%"


def clean_label(raw: str, fallback: str) -> str:
    """A short label for the axis: one line, no markdown, never empty."""
    text = _plain(raw)
    if not text:
        return fallback
    return text[:MAX_LABEL]


def clean_title(raw: str) -> str:
    """A title may say more than a tick label before it stops being a title."""
    return _plain(raw)[:MAX_TITLE]


def _plain(raw: str) -> str:
    text = re.sub(r"[*_`#>]+", "", str(raw or "")).strip()
    return re.sub(r"\s+", " ", text)


# ------------------------------------------------------------------ parsing ---
def _text(value: str) -> str:
    text = (value or "").replace("\r\n", "\n").replace("\r", "\n")
    if len(text) > MAX_CHARS:
        raise ChartError(f"النص طويل أوي. ابعت لحد {MAX_CHARS} حرف وأنا أحلله.")
    return text.strip()


def _delimiter(lines: list[str]) -> str:
    """The separator that appears the same number of times on most lines."""
    best, best_score = "\t", 0.0
    for mark in ("\t", ";", ",", "|"):
        counts = [line.count(mark) for line in lines[:20]]
        counts = [c for c in counts if c]
        if not counts:
            continue
        common = max(set(counts), key=counts.count)
        score = counts.count(common) / len(lines[:20])
        if score > best_score:
            best, best_score = mark, score
    return best


def parse_table(text: str, *, title: str = "") -> Table:
    """A pasted CSV/TSV block: header row, a label column and a number column."""
    raw = _text(text)
    lines = [line for line in raw.splitlines() if line.strip()]
    if len(lines) < 2:
        raise ChartError("الجدول محتاج سطر عناوين وسطر بيانات على الأقل.")
    rows = [
        [cell.strip() for cell in row]
        for row in csv.reader(io.StringIO(raw), delimiter=_delimiter(lines))
    ]
    rows = [row for row in rows if any(row)]
    if len(rows) < 2:
        raise ChartError("الجدول فيه سطر واحد بس، مش كفاية لتحليل.")

    return _table_from_rows(rows, title, "table")


def _table_from_rows(rows: list[list[str]], title: str, source: str) -> Table:
    """A header row (when there is one), a label column and a number column."""
    header = rows[0] if _mostly_text(rows[0]) else []
    body = rows[1:] if header else rows
    if len(body) < 2:
        raise ChartError("الجدول فيه سطر بيانات واحد بس، مش كفاية لتحليل.")
    width = max(len(row) for row in body)
    body = [row + [""] * (width - len(row)) for row in body]

    numeric: list[int] = []
    for column in range(width):
        filled = [row[column] for row in body if row[column]]
        if filled and sum(1 for cell in filled if to_number(cell) is not None) >= 0.8 * len(filled):
            numeric.append(column)
    if not numeric:
        raise ChartError("مفيش عمود أرقام في الجدول ده.")

    value_at = numeric[0]
    label_at = next((column for column in range(width) if column not in numeric), None)
    labels: list[str] = []
    values: list[float] = []
    for index, row in enumerate(body):
        value = to_number(row[value_at])
        if value is None:
            continue
        values.append(value)
        fallback = header[value_at] if header and value_at < len(header) else "صف"
        if label_at is None:
            labels.append(str(index + 1))
        else:
            labels.append(clean_label(row[label_at], f"{fallback} {index + 1}"))

    name = header[value_at] if header and value_at < len(header) else ""
    others = [header[c] if header and c < len(header) else f"عمود {c + 1}" for c in numeric[1:]]
    return Table(
        labels=labels,
        values=values,
        title=title or _guess_title_name(header, name),
        unit=_unit_of(name),
        source=source,
        extra={"other_columns": others},
    )


def _guess_title_name(header: list[str], name: str) -> str:
    """A one-word header ("المبيعات") is a name; a sentence is not a title."""
    text = clean_title(name)
    return text if text and len(text) <= 30 else ""


def _mostly_text(row: list[str]) -> bool:
    filled = [cell for cell in row if cell.strip()]
    if not filled:
        return False
    return sum(1 for cell in filled if to_number(cell) is None) >= 0.5 * len(filled)


def _unit_of(header: str) -> str:
    found = _CURRENCY.search(header or "")
    if not found:
        return ""
    word = found.group(1)
    return "%" if word in ("%", "٪") else word


# "يناير: 120" and "2024: 50" — an explicit separator makes any short label
# legal, digits included (a year is a label, not a value).
_PAIR_SEP = re.compile(
    r"^\s*(?P<label>.{1,40}?)\s*[:=]\s*"
    r"(?P<num>[-+−]?\(?[\d٠-٩][\d.,٬٫٠-٩]*\)?)\s*$"
)
# "يناير 120" with no separator: the label then has to be words, or "10 20 30"
# would read as one label and one number.
_LINE_PAIR = re.compile(
    r"^\s*(?P<label>[^\d\n]{1,40}?)\s*[:=,\t؛\-–—]?\s*"
    r"(?P<num>[-+−]?\(?[\d٠-٩][\d.,٬٫٠-٩]*\)?)\s*(?P<unit>%|٪|جنيه|جنية|ريال|درهم|دولار|يورو)?\s*$"
)


def _has_letter(text: str) -> bool:
    return bool(re.search(r"[A-Za-z\u0600-\u06FF]", text or ""))


def _pair(line: str) -> tuple[str, float] | None:
    text = line.strip()
    found = _PAIR_SEP.match(text)
    if found:
        label = found.group("label").strip(" :=\t-–—")
        value = to_number(found.group("num"))
        if label and value is not None:
            return label, value
    found = _LINE_PAIR.match(text)
    if not found:
        return None
    label = found.group("label").strip(" :=\t-–—")
    if not _has_letter(label):
        return None
    value = to_number(found.group("num"))
    if value is None:
        return None
    return label, value


def parse_numbers(text: str, *, title: str = "") -> Table:
    """Numbers written in the chat: "يناير: 120" lines, "120، 90، 150", or bare.

    Labels come from the words next to the numbers when there are any; a bare
    list is numbered so the axis still reads.
    """
    raw = _text(text)
    lines = [line for line in raw.splitlines() if line.strip()]

    pairs = [pair for pair in (_pair(line) for line in lines) if pair]
    if len(pairs) >= 2 and len(pairs) * 2 >= len(lines):
        return _series([p[0] for p in pairs], [p[1] for p in pairs], raw, title, "pairs")

    chunks = [chunk for chunk in re.split(r"[،,;؛]|\n", raw) if chunk.strip()]
    inline = [pair for pair in (_pair(chunk) for chunk in chunks) if pair]
    if len(inline) >= 2 and len(inline) * 2 >= len(chunks):
        return _series([p[0] for p in inline], [p[1] for p in inline], raw, title, "pairs")

    numbers = [to_number(match.group(0)) for match in _NUM.finditer(raw)]
    values = [value for value in numbers if value is not None]
    if len(values) < 2:
        raise ChartError("مش لاقي أرقام كفاية في الكلام. ابعتلي الأرقام أو ارفع ملف CSV أو Excel.")
    labels = [f"{index + 1}" for index in range(len(values))]
    return _series(labels, values, raw, title, "numbers")


def _series(labels: list[str], values: list[float], raw: str, title: str, source: str) -> Table:
    cleaned = [clean_label(label, f"{index + 1}") for index, label in enumerate(labels)]
    return Table(
        labels=cleaned,
        values=values,
        title=title or _guess_title(raw),
        unit=_unit_of(raw),
        source=source,
    )


def _guess_title(raw: str) -> str:
    """A line with words and no numbers, if there is one, is the title."""
    for line in (raw or "").splitlines():
        text = line.strip()
        if 3 <= len(text) <= MAX_TITLE and not re.search(r"\d", text) and _has_letter(text):
            return clean_title(text)
    return ""


# --------------------------------------------------------------------- xlsx ---
_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def _local(tag: str) -> str:
    return tag.rpartition("}")[2]


def _column_index(ref: str) -> int:
    """A1 -> 0, B7 -> 1, AA2 -> 26."""
    letters = "".join(ch for ch in ref if ch.isalpha()).upper()
    index = 0
    for ch in letters:
        index = index * 26 + (ord(ch) - 64)
    return max(index - 1, 0)


def _shared_strings(archive: zipfile.ZipFile) -> list[str]:
    try:
        root = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
    except (KeyError, ElementTree.ParseError):
        return []
    out: list[str] = []
    for item in root.iter():
        if _local(item.tag) != "si":
            continue
        out.append("".join(node.text or "" for node in item.iter() if _local(node.tag) == "t"))
    return out


def read_xlsx(data: bytes) -> list[list[str]]:
    """The first sheet of an .xlsx as rows of text, with the stdlib only.

    Excel dates are stored as serial numbers and there is no style table here,
    so a date column reads as a number. Nothing else is lost: formulas keep
    their last calculated value, which is what the sheet shows.
    """
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, ValueError) as exc:
        raise ChartError("الملف ده مش Excel سليم. جرّب تحفظه من جديد بصيغة xlsx.") from exc
    names = archive.namelist()
    sheets = [name for name in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", name)]
    if not sheets:
        raise ChartError("مش لاقي شيت في ملف الإكسل ده.")
    sheets.sort(key=lambda name: int(re.search(r"(\d+)", name).group(1)))
    shared = _shared_strings(archive)
    try:
        root = ElementTree.fromstring(archive.read(sheets[0]))
    except ElementTree.ParseError as exc:
        raise ChartError("شيت الإكسل فيه جزء تالف مش قادر أقراه.") from exc

    rows: dict[int, dict[int, str]] = {}
    for cell in root.iter():
        if _local(cell.tag) != "c":
            continue
        ref = cell.attrib.get("r", "")
        kind = cell.attrib.get("t", "")
        text = ""
        for node in cell:
            name = _local(node.tag)
            if name == "v":
                text = node.text or ""
            elif name == "is":
                text = "".join(part.text or "" for part in node.iter() if _local(part.tag) == "t")
        if kind == "s" and text.strip().isdigit():
            index = int(text)
            text = shared[index] if index < len(shared) else ""
        if not text.strip():
            continue
        row_number = int(re.sub(r"\D", "", ref) or 0)
        rows.setdefault(row_number, {})[_column_index(ref)] = text.strip()

    ordered = [rows[number] for number in sorted(rows)]
    if not ordered:
        raise ChartError("الشيت فاضي، مفيش أرقام أقراها.")
    width = max(max(row) for row in ordered) + 1
    return [[row.get(column, "") for column in range(width)] for row in ordered]


def from_xlsx(data: bytes, *, title: str = "") -> Table:
    if len(data) > MAX_BYTES:
        raise ChartError("الملف كبير أوي. خليه أقل من 6 ميجا.")
    return _table_from_rows(read_xlsx(data), title, "xlsx")


def from_bytes(data: bytes, filename: str, *, title: str = "") -> Table:
    """A CSV, TSV or TXT as text; an .xlsx through the sheet reader."""
    if len(data) > MAX_BYTES:
        raise ChartError("الملف كبير أوي. خليه أقل من 6 ميجا.")
    suffix = (filename.rsplit(".", 1)[-1] if "." in filename else "").lower()
    if suffix in ("xlsx", "xlsm"):
        return from_xlsx(data, title=title)
    if suffix == "xls":
        raise ChartError("صيغة xls القديمة مش مدعومة. افتح الملف في Excel واحفظه xlsx.")
    text = _decode(data)
    if suffix in ("csv", "tsv", "txt", "md") or looks_like_table(text):
        try:
            return parse_table(text, title=title)
        except ChartError:
            return parse_numbers(text, title=title)
    return parse_numbers(text, title=title)


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "cp1256", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ChartError("مش قادر أقرا ترميز الملف ده.")


def looks_like_table(text: str) -> bool:
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) < 3:
        return False
    delimiter = _delimiter(lines)
    return sum(1 for line in lines if delimiter in line) >= 0.8 * len(lines)


# ------------------------------------------------------------------ analysis ---
def _median(values: list[float]) -> float:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def _slope(values: list[float]) -> float:
    """Least-squares change per step: what the trend really does."""
    n = len(values)
    xs = list(range(n))
    mean_x = sum(xs) / n
    mean_y = sum(values) / n
    top = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, values))
    bottom = sum((x - mean_x) ** 2 for x in xs) or 1
    return top / bottom


def _periodic(labels: list[str]) -> bool:
    for label in labels[:12]:
        text = label.strip().lower()
        if text in _PERIOD_HINTS or re.fullmatch(r"(19|20)\d{2}", text):
            return True
        if re.fullmatch(r"\d{1,2}[/-]\d{1,2}([/-]\d{2,4})?", text):
            return True
        if any(hint in text for hint in ("اسبوع", "أسبوع", "شهر", "سنه", "سنة", "ربع")):
            return True
    return False


def analyse(table: Table) -> dict:
    """The numbers the reply quotes, all derived from the table itself."""
    values = table.values
    n = len(values)
    total = sum(values)
    mean = total / n
    high = max(range(n), key=lambda index: values[index])
    low = min(range(n), key=lambda index: values[index])
    first, last = values[0], values[-1]
    change = last - first
    change_pct = (change / abs(first) * 100) if first else None
    steps = [values[index + 1] - values[index] for index in range(n - 1)]
    slope = _slope(values)
    scale = abs(mean) or 1.0
    if abs(slope) <= 0.02 * scale:
        trend = "ثابت"
    else:
        trend = "صاعد" if slope > 0 else "نازل"

    shares: list[dict] = []
    if total > 0 and all(value >= 0 for value in values):
        shares = sorted(
            (
                {"label": table.labels[index], "value": value, "share_pct": value / total * 100}
                for index, value in enumerate(values)
            ),
            key=lambda item: item["value"],
            reverse=True,
        )

    def step_item(step: float, index: int) -> dict:
        return {
            "label": table.labels[index + 1],
            "from": values[index],
            "to": values[index + 1],
            "change": step,
        }

    rise = max(range(len(steps)), key=lambda index: steps[index]) if steps else None
    drop = min(range(len(steps)), key=lambda index: steps[index]) if steps else None
    chart = _LINE if (_periodic(table.labels) and n >= 4) or n > MAX_CATEGORIES else _BAR

    return {
        "title": table.title,
        "unit": table.unit,
        "count": n,
        "total": total,
        "mean": mean,
        "median": _median(values),
        "min": {"label": table.labels[low], "value": values[low]},
        "max": {"label": table.labels[high], "value": values[high]},
        "first": {"label": table.labels[0], "value": first},
        "last": {"label": table.labels[-1], "value": last},
        "change": change,
        "change_pct": change_pct,
        "average_step": change / (n - 1) if n > 1 else 0.0,
        "slope": slope,
        "trend": trend,
        "trend_pct_per_step": slope / scale * 100,
        "up_steps": sum(1 for step in steps if step > 0),
        "down_steps": sum(1 for step in steps if step < 0),
        "flat_steps": sum(1 for step in steps if step == 0),
        "shares": shares,
        "top_share": shares[0] if shares else None,
        "biggest_rise": step_item(steps[rise], rise) if rise is not None and steps[rise] > 0 else None,
        "biggest_drop": step_item(steps[drop], drop) if drop is not None and steps[drop] < 0 else None,
        "chart": chart,
        "other_columns": table.extra.get("other_columns") or [],
    }


# -------------------------------------------------------------------- drawing ---
_LOCK = threading.Lock()
_FONTS_READY = False


def _matplotlib():
    """Import matplotlib only when a chart is asked for.

    It is the heaviest import in the app (numpy and a font stack come with it),
    so a chat that never draws must not pay for it. The Agg canvas needs no
    display, and the cache goes to /tmp because the server's own home may be
    read-only.
    """
    os.environ.setdefault("MPLCONFIGDIR", tempfile.mkdtemp(prefix="mpl-"))
    try:
        import matplotlib

        matplotlib.use("Agg")
        from matplotlib import pyplot as plt  # noqa: F401 - imported for the caller
    except Exception as exc:  # noqa: BLE001 - a missing install is a clear answer
        raise ChartError("الرسم البياني مش متفعّل على السيرفر دلوقتي.") from exc
    return matplotlib


def _prepare_fonts() -> None:
    global _FONTS_READY
    if _FONTS_READY:
        return
    from matplotlib import font_manager, rcParams

    regular = FONT_DIR / "Amiri-Regular.ttf"
    bold = FONT_DIR / "Amiri-Bold.ttf"
    if not regular.exists():
        raise ChartError("خط الرسم العربي ناقص على السيرفر.")
    font_manager.fontManager.addfont(str(regular))
    if bold.exists():
        font_manager.fontManager.addfont(str(bold))
    rcParams["font.family"] = "Amiri"
    rcParams["axes.unicode_minus"] = False
    _FONTS_READY = True


def shape(text: str) -> str:
    """Arabic letters joined and the line put in visual order for matplotlib."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    try:
        import arabic_reshaper
        from bidi.algorithm import get_display
    except Exception:  # noqa: BLE001 - unshaped Arabic still beats no chart
        return raw
    return get_display(arabic_reshaper.reshape(raw))


def _points(labels: list[str], values: list[float]) -> tuple[list[str], list[float]]:
    """At most MAX_POINTS, evenly spaced, always keeping the last one."""
    if len(values) <= MAX_POINTS:
        return labels, values
    step = (len(values) - 1) / (MAX_POINTS - 1)
    picked = sorted({round(index * step) for index in range(MAX_POINTS)} | {len(values) - 1})
    return [labels[index] for index in picked], [values[index] for index in picked]


def _ticks(count: int) -> list[int]:
    """At most eight labels on the axis, evenly spaced, always the last one."""
    if count <= 8:
        return list(range(count))
    step = (count - 1) / 7
    return sorted({round(index * step) for index in range(8)} | {count - 1})


def render(table: Table, analysis: dict) -> bytes:
    """The picture: bars for a few categories, a line for periods or many points."""
    matplotlib = _matplotlib()
    from matplotlib import pyplot as plt

    _prepare_fonts()
    labels, values = _points(table.labels, table.values)
    kind = analysis.get("chart") or _BAR
    title = table.title or "تحليل الأرقام"
    if table.unit and table.unit not in title:
        title = f"{title} ({table.unit})"

    with _LOCK:
        fig, ax = plt.subplots(figsize=(8, 4.5), dpi=130)
        fig.patch.set_facecolor("white")
        ax.set_facecolor(CREAM)
        try:
            if kind == _LINE:
                ax.plot(
                    range(len(values)), values, color=GOLD, linewidth=2.2,
                    marker="o", markersize=4.5, markerfacecolor=GOLD,
                    markeredgecolor="white", markeredgewidth=1,
                )
                ax.fill_between(range(len(values)), values, min(values), color=GOLD, alpha=0.12)
                ax.annotate(
                    fmt(values[-1]), (len(values) - 1, values[-1]), textcoords="offset points",
                    xytext=(0, 10), ha="center", fontsize=10, color=INK,
                )
                ax.set_xticks(_ticks(len(labels)))
                ax.set_xticklabels([shape(labels[index]) for index in _ticks(len(labels))])
            else:
                bars = ax.bar(range(len(values)), values, color=GOLD, width=0.62)
                for bar, value in zip(bars, values):
                    ax.annotate(
                        fmt(value), (bar.get_x() + bar.get_width() / 2, value),
                        textcoords="offset points", xytext=(0, 4), ha="center",
                        fontsize=10, color=INK,
                    )
                ax.set_xticks(_ticks(len(labels)))
                ax.set_xticklabels([shape(labels[index]) for index in _ticks(len(labels))])
                if min(values) >= 0:
                    ax.set_ylim(0, max(values) * 1.18 or 1)
            rotate = 30 if (len(labels) > 6 or max(len(label) for label in labels) > 12) else 0
            for tick in ax.get_xticklabels():
                tick.set_rotation(rotate)
                tick.set_ha("right" if rotate else "center")
                tick.set_fontsize(9)
                tick.set_color(GREY)
            ax.tick_params(axis="y", labelsize=9, colors=GREY)
            ax.set_title(shape(title), fontsize=15, color=INK, pad=14, fontweight="bold")
            ax.grid(axis="y", color=LINE, alpha=0.55, linewidth=0.8)
            ax.set_axisbelow(True)
            for side in ("top", "right"):
                ax.spines[side].set_visible(False)
            for side in ("left", "bottom"):
                ax.spines[side].set_color(LINE)
            ax.margins(x=0.02)
            fig.tight_layout()
            buffer = io.BytesIO()
            fig.savefig(buffer, format="png", facecolor="white")
            png = buffer.getvalue()
        finally:
            plt.close(fig)

    if not png.startswith(b"\x89PNG") or len(png) < 1000:
        raise ChartError("الرسم طلع فاضي. جرّب بيانات تانية.")
    return png


# ------------------------------------------------------------------- the turn ---
def summary(table: Table, analysis: dict) -> str:
    """The short Arabic answer that goes above the picture."""
    unit = f" ({table.unit})" if table.unit else ""
    count = analysis["count"]
    counted = "رقمين" if count == 2 else (f"{count} أرقام" if count <= 10 else f"{count} رقم")
    lines = [
        f"حللت {counted}" + (f" — {table.title}" if table.title else "") + ":",
        f"الإجمالي {fmt(analysis['total'])}، المتوسط {fmt(analysis['mean'])}، "
        f"الوسيط {fmt(analysis['median'])}{unit}.",
        f"أعلى رقم {analysis['max']['label']} ({fmt(analysis['max']['value'])}) "
        f"وأقل رقم {analysis['min']['label']} ({fmt(analysis['min']['value'])}).",
    ]
    change = analysis["change"]
    if analysis["change_pct"] is not None and change:
        direction = "زاد" if change > 0 else "قل"
        lines.append(
            f"من {analysis['first']['label']} لـ {analysis['last']['label']} {direction} "
            f"{fmt(abs(change))} ({pct(abs(analysis['change_pct']))})، والاتجاه {analysis['trend']}."
        )
    else:
        lines.append(f"الاتجاه العام {analysis['trend']}.")
    top = analysis.get("top_share")
    # A share of the total only means something for a handful of categories:
    # on a 120-point series "1% of the total" is noise, not a finding.
    if top and count <= 12:
        lines.append(f"أكبر نسبة: {top['label']} بـ {pct(top['share_pct'])} من الإجمالي.")
    drop = analysis.get("biggest_drop")
    if drop and count <= 20 and analysis["down_steps"] >= 2:
        lines.append(f"أكبر هبوط عند {drop['label']}: نزل {fmt(abs(drop['change']))}.")
    if analysis.get("other_columns"):
        lines.append(f"حللت أول عمود أرقام بس؛ فيه كمان: {', '.join(analysis['other_columns'][:4])}.")
    return "\n".join(lines)


def build(
    *,
    text: str | None = None,
    data: bytes | None = None,
    filename: str = "",
    title: str = "",
) -> tuple[Table, dict, bytes]:
    """Text or a file in, (table, analysis, PNG) out. Raises ChartError."""
    if data:
        table = from_bytes(data, filename or "data.csv", title=title)
    else:
        raw = _text(text or "")
        if not raw:
            raise ChartError("ابعتلي الأرقام أو ارفع ملف CSV أو Excel وأنا أحلله وأرسمه.")
        if looks_like_table(raw):
            try:
                table = parse_table(raw, title=title)
            except ChartError:
                table = parse_numbers(raw, title=title)
        else:
            table = parse_numbers(raw, title=title)
    analysis = analyse(table)
    return table, analysis, render(table, analysis)

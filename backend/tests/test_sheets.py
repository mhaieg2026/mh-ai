"""جداول: CSV و xlsx — قراءة وكتابة، من غير شبكة.

الاختبارات بتغطي الحالة الواقعية: شيت عربي بترميز مختلف، ملف كبير بيتقطع،
وشيت بيتولد ويتقرا تاني بنفس الصفوف.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import sheets


def test_csv_reads_arabic_and_headers():
    data = "الاسم,المبلغ\nمحمد,1200\nسارة,800\n".encode("utf-8-sig")
    out = sheets.read_sheet(data, "report.csv")
    assert out["kind"] == "csv"
    sheet = out["sheets"][0]
    assert sheet["header"] == ["الاسم", "المبلغ"]
    assert sheet["row_count"] == 3
    assert sheet["rows"][1] == ["محمد", "1200"]
    assert out["truncated"] is False


def test_csv_sniffs_semicolons_and_skips_blank_lines():
    data = "a;b\n1;2\n\n3;4\n".encode("utf-8")
    out = sheets.read_csv(data)
    assert out["delimiter"] == ";"
    assert out["sheets"][0]["rows"] == [["a", "b"], ["1", "2"], ["3", "4"]]


def test_csv_is_capped_and_flagged():
    rows = ["n"] + [str(i) for i in range(sheets.MAX_ROWS + 50)]
    out = sheets.read_csv("\n".join(rows).encode("utf-8"))
    assert out["truncated"] is True
    assert len(out["sheets"][0]["rows"]) == sheets.MAX_ROWS


def test_empty_file_is_a_clear_error():
    with pytest.raises(sheets.SheetError):
        sheets.read_csv(b"\n\n")


def test_xlsx_roundtrip():
    rows = [["الاسم", "المبلغ"], ["محمد", 1200], ["سارة", 800]]
    data = sheets.write_xlsx(rows, "تقرير")
    assert data[:2] == b"PK"
    out = sheets.read_sheet(data, "تقرير.xlsx")
    assert out["kind"] == "xlsx"
    sheet = out["sheets"][0]
    assert sheet["name"] == "تقرير"
    assert sheet["rows"][0] == ["الاسم", "المبلغ"]
    assert sheet["rows"][1] == ["محمد", "1200"]


def test_markdown_keeps_it_short():
    rows = [["h"]] + [[str(i)] for i in range(100)]
    text = sheets.to_markdown({"sheets": [{"header": ["h"], "rows": rows}]}, max_rows=5)
    assert text.splitlines()[0] == "| h |"
    assert "صف كمان" in text

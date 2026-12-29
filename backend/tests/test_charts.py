"""الأرقام تتحوّل لتحليل ورسم بياني — ببيانات ثابتة، من غير أي مزوّد.

كل رقم هنا معروف من قبل ما الاختبار يشتغل: المتوسط والوسيط والنسبة والاتجاه
محسوبين بالورقة والقلم، فالاختبار بيتأكد من الحساب نفسه مش من إن الدالة ردّت.
"""

import io
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import charts, media  # noqa: E402
from app.charts import ChartError, Table, analyse, build, parse_numbers, parse_table, to_number  # noqa: E402
from app.main import app  # noqa: E402

client = TestClient(app)

SALES = "المبيعات الشهرية\nيناير: 120\nفبراير: 90\nمارس: 150\nأبريل: 130\nمايو: 180"


def bearer(name="charts"):
    r = client.post("/api/auth/device", json={"device": f"pytest-{name}"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def make_xlsx(rows: list[list]) -> bytes:
    """A real .xlsx (shared strings + one sheet), written with zipfile only."""
    shared: list[str] = []
    index: dict[str, int] = {}

    def sid(text: str) -> int:
        if text not in index:
            index[text] = len(shared)
            shared.append(text)
        return index[text]

    xml_rows = []
    for number, row in enumerate(rows, start=1):
        cells = []
        for column, cell in enumerate(row):
            ref = f"{chr(65 + column)}{number}"
            if isinstance(cell, (int, float)):
                cells.append(f'<c r="{ref}"><v>{cell}</v></c>')
            else:
                cells.append(f'<c r="{ref}" t="s"><v>{sid(str(cell))}</v></c>')
        xml_rows.append(f'<row r="{number}">' + "".join(cells) + "</row>")

    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    sheet = f'<?xml version="1.0"?><worksheet {ns}><sheetData>' + "".join(xml_rows) + "</sheetData></worksheet>"
    strings = f'<?xml version="1.0"?><sst {ns}>' + "".join(
        f"<si><t>{text}</t></si>" for text in shared
    ) + "</sst>"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("xl/worksheets/sheet1.xml", sheet)
        archive.writestr("xl/sharedStrings.xml", strings)
    return buffer.getvalue()


# ------------------------------------------------------------------ numbers ---
def test_arabic_digits_and_separators_read_as_numbers():
    assert to_number("١٢٠") == 120
    assert to_number("١٢٠٠٫٥") == 1200.5
    assert to_number("1٬200") == 1200
    assert to_number("1,200") == 1200
    assert to_number("1,200.50") == 1200.5
    assert to_number("25%") == 25
    assert to_number("120 جنيه") == 120
    assert to_number("(300)") == -300
    assert to_number("سبتمبر") is None
    assert to_number("") is None


def test_labelled_lines_become_a_series():
    table = parse_numbers(SALES)
    assert table.labels == ["يناير", "فبراير", "مارس", "أبريل", "مايو"]
    assert table.values == [120, 90, 150, 130, 180]
    assert table.title == "المبيعات الشهرية"


def test_one_line_of_pairs_works_too():
    table = parse_numbers("يناير: 120، فبراير: 90، مارس: 150")
    assert table.values == [120, 90, 150]
    assert table.labels[0] == "يناير"


def test_years_can_be_labels_not_values():
    table = parse_numbers("النتايج\n2024: 50\n2025: 75\n2026: 90")
    assert table.labels == ["2024", "2025", "2026"]
    assert table.values == [50, 75, 90]


def test_bare_numbers_are_numbered():
    table = parse_numbers("10 20 30 40")
    assert table.values == [10, 20, 30, 40]
    assert table.labels == ["1", "2", "3", "4"]


def test_a_csv_with_an_arabic_header():
    text = "الشهر,المبيعات (جنيه),ملاحظات\nيناير,1200,أول شهر\nفبراير,900.5,أقل شهر\nمارس,1500,أعلى شهر"
    table = parse_table(text)
    assert table.labels == ["يناير", "فبراير", "مارس"]
    assert table.values == [1200, 900.5, 1500]
    assert table.unit == "جنيه"


def test_semicolon_and_tab_tables_are_read():
    for text in (
        "الشهر;العدد\nيناير;10\nفبراير;20\nمارس;30",
        "الشهر\tالعدد\nيناير\t10\nفبراير\t20\nمارس\t30",
    ):
        table = parse_table(text)
        assert table.values == [10, 20, 30]


def test_a_table_with_no_numbers_says_so():
    with pytest.raises(ChartError):
        parse_table("الاسم,المدينة\nمحمد,القاهرة\nسارة,الجيزة")


def test_xlsx_is_read_without_any_extra_package():
    data = make_xlsx([["الشهر", "المبيعات"], ["يناير", 1200], ["فبراير", 900], ["مارس", 1500]])
    rows = charts.read_xlsx(data)
    assert rows[0] == ["الشهر", "المبيعات"]
    assert rows[1] == ["يناير", "1200"]

    table = charts.from_xlsx(data)
    assert table.values == [1200, 900, 1500]
    assert table.source == "xlsx"


# ----------------------------------------------------------------- analysis ---
def test_the_analysis_of_a_known_series():
    table = parse_numbers(SALES)
    result = analyse(table)
    assert result["count"] == 5
    assert result["total"] == 670
    assert result["mean"] == 134
    assert result["median"] == 130
    assert result["max"] == {"label": "مايو", "value": 180}
    assert result["min"] == {"label": "فبراير", "value": 90}
    assert result["change"] == 60
    assert result["change_pct"] == 50
    assert result["trend"] == "صاعد"
    assert result["up_steps"] == 2 and result["down_steps"] == 2
    assert result["biggest_rise"]["label"] == "مارس"
    assert result["biggest_drop"]["label"] == "فبراير"
    assert round(result["top_share"]["share_pct"], 1) == 26.9
    assert result["top_share"]["label"] == "مايو"


def test_median_of_an_even_count_is_the_middle_two():
    result = analyse(parse_numbers("10 20 30 40"))
    assert result["median"] == 25
    assert result["mean"] == 25


def test_a_flat_series_is_flat():
    result = analyse(parse_numbers("50 50 50 50"))
    assert result["trend"] == "ثابت"
    assert result["change"] == 0
    assert result["up_steps"] == 0 and result["down_steps"] == 0


def test_a_falling_series_is_falling():
    result = analyse(parse_numbers("10 8 6"))
    assert result["trend"] == "نازل"
    assert result["change"] == -4
    assert result["change_pct"] == -40


def test_shares_need_a_positive_total():
    result = analyse(parse_numbers("0 0 0"))
    assert result["shares"] == []
    assert result["top_share"] is None


def test_a_rising_change_in_percent_never_divides_by_zero():
    result = analyse(parse_numbers("0 10 20"))
    assert result["change_pct"] is None
    assert result["change"] == 20


def test_month_labels_draw_a_line_and_few_categories_draw_bars():
    assert analyse(parse_numbers(SALES))["chart"] == "line"
    bars = analyse(parse_table("المنتج,العدد\nأ,10\nب,20\nج,15"))
    assert bars["chart"] == "bar"


# -------------------------------------------------------------------- limits ---
def test_too_many_rows_are_refused_with_a_sentence():
    with pytest.raises(ChartError):
        Table(labels=[str(i) for i in range(charts.MAX_ROWS + 1)], values=[1.0] * (charts.MAX_ROWS + 1))


def test_too_much_text_is_refused():
    with pytest.raises(ChartError):
        parse_numbers("1 " * (charts.MAX_CHARS // 2 + 10))


def test_one_number_is_not_enough():
    with pytest.raises(ChartError):
        parse_numbers("عندي 120 جنيه")


def test_a_message_with_no_numbers_asks_for_them():
    with pytest.raises(ChartError) as caught:
        build(text="اعمل رسم بياني")
    assert "أرقام" in str(caught.value)


# ------------------------------------------------------------------- drawing ---
def test_the_picture_is_a_real_png_of_the_expected_size():
    table, result, png = build(text=SALES)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(png) > 5000
    assert charts.png_size(png) == (1040, 585)
    assert result["count"] == 5


def test_a_long_series_is_thinned_for_the_picture():
    table, result, png = build(text=" ".join(str(i) for i in range(200)))
    assert result["count"] == 200
    assert png.startswith(b"\x89PNG")
    labels, values = charts._points(table.labels, table.values)
    assert len(values) <= charts.MAX_POINTS
    assert values[-1] == 199


def test_the_reply_quotes_the_numbers():
    table, result, _png = build(text=SALES)
    text = charts.summary(table, result)
    assert "670" in text and "134" in text and "26.9%" in text
    assert "صاعد" in text


# ------------------------------------------------------------------- matcher ---
def test_a_chart_asked_for_by_name():
    request = media.detect("اعمل رسم بياني للمبيعات: يناير 120، فبراير 90، مارس 150")
    assert request is not None and request.kind == "chart"


def test_numbers_with_a_verb_are_a_chart():
    request = media.detect("حلل الأرقام دي: 10, 20, 30, 40, 50")
    assert request is not None and request.kind == "chart"


def test_a_pasted_table_with_an_instruction_is_a_chart():
    request = media.detect("الشهر,المبيعات\nيناير,120\nفبراير,90\nمارس,150\nحللهم")
    assert request is not None and request.kind == "chart"


def test_the_words_that_asked_for_the_chart_are_not_labels():
    request = media.detect("حلل الأرقام دي: يناير 120، فبراير 90، مارس 150")
    assert request is not None and request.kind == "chart"
    assert request.payload.startswith("يناير")
    table, _result, _png = build(text=request.payload)
    assert table.labels == ["يناير", "فبراير", "مارس"]


def test_a_pasted_table_keeps_its_lines_through_the_matcher():
    request = media.detect("الشهر,المبيعات\nيناير,120\nفبراير,90\nمارس,150\nحللهم")
    assert request is not None and request.kind == "chart"
    assert request.payload.count("\n") == 4


def test_a_question_about_charts_stays_talk():
    assert media.detect("ازاي اعمل رسم بياني في Excel؟") is None


def test_pictures_and_videos_are_not_charts():
    assert media.detect("اعمل صورة لكلب").kind == "image"
    assert media.detect("عايز فيديو عن البحر").kind == "video"


def test_a_table_with_no_instruction_is_left_to_the_model():
    assert media.detect("المبيعات,الارباح\n120,10\n90,20\n150,30") is None


# ------------------------------------------------------------------- the app ---
def test_a_chart_turn_in_the_chat():
    token = bearer("chat")
    r = client.post("/api/chat", json={"message": "حلل الأرقام دي: " + SALES}, headers=token)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["artifact"] is not None
    art = body["artifact"]
    assert art["kind"] == "image"
    assert art["mime"] == "image/png"
    assert art["provider"] == "matplotlib"
    assert art["width"] == 1040 and art["height"] == 585
    assert "134" in body["reply"] and "صاعد" in body["reply"]

    got = client.get(art["url"], headers=token)
    assert got.status_code == 200
    assert got.content.startswith(b"\x89PNG")
    assert got.headers["content-type"] == "image/png"

    conv = client.get(f"/api/conversations/{body['conversation_id']}", headers=token).json()
    assert conv["messages"][-1]["meta"]["artifact"]["id"] == art["id"]


def test_an_uploaded_csv_comes_back_as_a_chart():
    token = bearer("upload")
    csv_bytes = "الشهر,المبيعات\nيناير,1200\nفبراير,900\nمارس,1500\nأبريل,1300".encode("utf-8")
    r = client.post(
        "/api/chart",
        files={"file": ("sales.csv", csv_bytes, "text/csv")},
        data={"title": "مبيعات أول السنة"},
        headers=token,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["analysis"]["count"] == 4
    assert body["analysis"]["mean"] == 1225
    assert body["artifact"]["kind"] == "image"
    assert "1,225" in body["reply"]


def test_an_uploaded_xlsx_comes_back_as_a_chart():
    token = bearer("xlsx")
    data = make_xlsx([["الشهر", "المبيعات"], ["يناير", 1200], ["فبراير", 900], ["مارس", 1500]])
    r = client.post(
        "/api/chart",
        files={"file": ("sales.xlsx", data, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        headers=token,
    )
    assert r.status_code == 200, r.text
    assert r.json()["analysis"]["total"] == 3600


def test_numbers_sent_as_text_are_enough():
    token = bearer("text")
    r = client.post("/api/chart", data={"text": "يناير: 120، فبراير: 90، مارس: 150"}, headers=token)
    assert r.status_code == 200, r.text
    assert r.json()["analysis"]["max"]["value"] == 150


def test_the_endpoint_asks_for_data_when_there_is_none():
    token = bearer("empty")
    r = client.post("/api/chart", data={}, headers=token)
    assert r.status_code == 400


def test_a_file_without_numbers_is_a_clear_answer():
    token = bearer("textonly")
    r = client.post(
        "/api/chart",
        files={"file": ("names.csv", "الاسم,المدينة\nمحمد,القاهرة\nسارة,الجيزة".encode(), "text/csv")},
        headers=token,
    )
    assert r.status_code == 422
    assert "أرقام" in r.json()["detail"]

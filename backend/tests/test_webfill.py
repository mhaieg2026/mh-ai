"""فورم ومقارنة: القراءة والتجهيز من غير أي إرسال.

الاختبارات دي بتشتغل من غير شبكة: الفورم بيتقرا من ماركب ثابت، والتعبية بتختبر
المعاينة نفسها. أهم ضمانة هنا إن `will_submit` دايمًا False.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncio

from app import webfill

PAGE = """
<html><head><title>حجز موعد</title></head><body>
<form action="/book" method="post">
  <label for="name">الاسم بالكامل</label>
  <input id="name" name="name" type="text" required placeholder="اسمك">
  <label for="phone">الموبايل</label>
  <input id="phone" name="phone" type="tel" required>
  <input type="hidden" name="csrf" value="x">
  <select name="branch">
    <option value="cairo">فرع القاهرة</option>
    <option value="giza">فرع الجيزة</option>
  </select>
  <textarea name="note"></textarea>
  <input type="submit" value="احجز">
</form>
</body></html>
"""


def test_forms_of_reads_fields_and_skips_buttons():
    forms = webfill.forms_of(PAGE, "https://example.com/booking")
    assert len(forms) == 1
    form = forms[0]
    assert form["action"] == "https://example.com/book"
    assert form["method"] == "POST"
    names = [f["name"] for f in form["fields"]]
    assert names == ["name", "phone", "branch", "note"]
    assert form["fields"][0]["label"] == "الاسم بالكامل"
    assert form["fields"][0]["required"] is True
    assert form["fields"][2]["options"] == ["فرع القاهرة", "فرع الجيزة"]


def test_forms_of_returns_nothing_on_a_page_without_forms():
    assert webfill.forms_of("<html><body><p>مفيش فورم</p></body></html>", "https://x.test/") == []


def _fill(monkeypatch, values):
    async def fake_read_form(url):
        return {
            "url": "https://example.com/booking",
            "title": "حجز موعد",
            "forms": webfill.forms_of(PAGE, "https://example.com/booking"),
            "count": 1,
        }

    monkeypatch.setattr(webfill, "read_form", fake_read_form)
    return asyncio.run(webfill.fill_form("https://example.com/booking", values))


def test_fill_form_previews_and_never_submits(monkeypatch):
    out = _fill(monkeypatch, {"name": "محمد", "phone": "01000000000", "branch": "cairo"})
    assert out["will_submit"] is False
    assert out["method"] == "POST"
    assert [item["name"] for item in out["filled"]] == ["name", "phone", "branch"]
    assert "محمد" in out["preview"]
    assert out["missing_required"] == []
    assert out["unknown_fields"] == []


def test_fill_form_names_what_is_still_missing(monkeypatch):
    out = _fill(monkeypatch, {"name": "محمد"})
    assert out["will_submit"] is False
    assert "الموبايل" in out["missing_required"]
    assert out["unknown_fields"] == []


def test_fill_form_reports_unknown_fields(monkeypatch):
    out = _fill(monkeypatch, {"name": "محمد", "phone": "1", "card": "4111"})
    assert out["unknown_fields"] == ["card"]
    assert "4111" not in out["preview"]

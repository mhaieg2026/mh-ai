"""وضع المستر: a printable sheet with MH's identity, built from the model's plan."""

import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import study  # noqa: E402
from app.main import app  # noqa: E402
from app.study import _normalize, build_pdf, shape  # noqa: E402

client = TestClient(app)


def bearer(name="study"):
    r = client.post("/api/auth/device", json={"device": f"pytest-{name}"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


SHEET = {
    "title": "الوحدة الأولى: الحركة",
    "subject": "الفيزياء",
    "grade": "الثالث الثانوي",
    "intro": "ورقة تلخيص وتدريب.",
    "objectives": ["تفهم السرعة المتجهة"],
    "sections": [{"heading": "المفاهيم", "points": ["الإزاحة كمية متجهة.", "المسافة كمية قياسية."]}],
    "questions": [{"q": "إيه الفرق؟", "a": "المسافة طول المسار، والإزاحة أقصر خط."}],
}


def test_the_pdf_is_a_real_pdf_with_the_content():
    pdf = build_pdf(_normalize(SHEET, "الحركة", "lesson"))
    assert pdf.startswith(b"%PDF-")
    assert len(pdf) > 8000
    assert pdf.rstrip().endswith(b"%%EOF")


def test_arabic_is_shaped_for_the_page():
    out = shape("السرعة المتجهة = الإزاحة ÷ الزمن")
    assert "السرعة" not in out
    assert "÷" in out or "/" in out


def test_a_sheet_endpoint_streams_a_pdf(monkeypatch):
    async def fake_reply(text, history=None, extra=None, **kwargs):
        import json

        return json.dumps(SHEET, ensure_ascii=False), "fake"

    monkeypatch.setattr(study, "generate_reply", fake_reply)
    r = client.post(
        "/api/study/sheet",
        json={"topic": "الحركة في بعد واحد", "kind": "lesson", "subject": "الفيزياء"},
        headers=bearer(),
    )
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/pdf"
    assert r.content.startswith(b"%PDF-")
    assert "attachment" in r.headers["content-disposition"]


def test_a_short_topic_is_refused():
    r = client.post("/api/study/sheet", json={"topic": "ا"}, headers=bearer())
    assert r.status_code == 400
    assert "موضوع" in r.json()["detail"]


def test_unreadable_model_output_is_a_clear_error(monkeypatch):
    async def fake_reply(text, history=None, extra=None, **kwargs):
        return "مش JSON خالص", "fake"

    monkeypatch.setattr(study, "generate_reply", fake_reply)
    r = client.post("/api/study/sheet", json={"topic": "أي موضوع"}, headers=bearer())
    assert r.status_code == 502
    assert "جرّب تاني" in r.json()["detail"]

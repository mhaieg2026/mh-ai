"""تصحيح الإجابات: the mark comes from the model, the total comes from here.

No test calls a provider: `ask_model` is the one seam, and every test that needs
a model reply replaces it.
"""

import io
import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import grading  # noqa: E402
from app.grading import build_report, parse_json, report_text  # noqa: E402
from app.main import app  # noqa: E402

client = TestClient(app)


def bearer(name="grading"):
    r = client.post("/api/auth/device", json={"device": f"pytest-{name}"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


GRADED = {
    "student": "أحمد",
    "sheet": "امتحان 1",
    "questions": [
        {"n": 1, "q": "علل: قامت الثورة العرابية؟", "student": "بسبب الظلم في الجيش",
         "answer": "بسبب الظلم في الجيش المصري وسيطرة الأتراك والشراكسة على المناصب",
         "verdict": "نص", "marks": 1, "max": 2, "why": "ذكر السبب بس من غير سيطرة الأتراك"},
        {"n": 2, "q": "مين قائد معركة كفر الدوار؟", "student": "طلبة عصام",
         "answer": "طلبة عصام", "verdict": "صح", "marks": 1, "max": 1, "why": ""},
        {"n": 3, "q": "تاريخ احتلال الإسكندرية؟", "student": "1881",
         "answer": "1882", "verdict": "غلط", "marks": 0, "max": 1,
         "why": "1881 هو تاريخ الثورة العرابية، والاحتلال 1882"},
        {"n": 4, "q": "اذكر نتائج الثورة", "student": "", "answer": "سقوط عرابي ونفيه",
         "verdict": "فاضي", "marks": 0, "max": 1, "why": ""},
    ],
    "total": 99,          # the model's own arithmetic: this must be ignored
    "notes": "الورقة ناقصة سؤالين في آخر صفحة.",
}


def test_the_total_is_summed_here_and_the_model_total_is_ignored():
    report = build_report(GRADED)
    assert report["total"] == 2          # 1 + 1 + 0 + 0
    assert report["max_total"] == 5
    assert report["percent"] == 40
    assert report["counts"] == {"correct": 1, "partial": 1, "wrong": 1, "blank": 1}
    assert report["title"] == "امتحان 1"
    assert report["student"] == "أحمد"


def test_a_mark_above_the_maximum_is_capped_and_rounded_to_a_half():
    report = build_report({"questions": [
        {"q": "س", "student": "ج", "verdict": "صح", "marks": 9, "max": 2},
        {"q": "س2", "student": "ج2", "verdict": "نص", "marks": 0.3, "max": 2},
    ]})
    assert report["questions"][0]["marks"] == 2
    assert report["questions"][1]["marks"] == 0.5
    assert report["total"] == 2.5


def test_missing_marks_come_from_the_verdict():
    report = build_report({"questions": [
        {"q": "س", "student": "ج", "verdict": "صح", "max": 2},
        {"q": "س2", "student": "ج2", "verdict": "نص", "max": 3},
        {"q": "س3", "student": "ج3", "verdict": "غلط", "max": 1},
    ]})
    assert [q["marks"] for q in report["questions"]] == [2, 1.5, 0]
    assert report["total"] == 3.5
    assert report["max_total"] == 6


def test_arabic_verdict_words_are_understood():
    report = build_report({"questions": [
        {"q": "س", "student": "ج", "verdict": "صحيح", "marks": 1, "max": 1},
        {"q": "س2", "student": "ج2", "verdict": "خطأ", "marks": 0, "max": 1},
        {"q": "س3", "student": "ج3", "verdict": "جزئي", "marks": 0.5, "max": 1},
        {"q": "س4", "student": "ج4", "verdict": "فارغ", "marks": 0, "max": 1},
    ]})
    assert [q["verdict"] for q in report["questions"]] == ["correct", "wrong", "partial", "blank"]


def test_a_question_the_model_did_not_judge_is_flagged_not_scored():
    report = build_report({"questions": [
        {"q": "س", "student": "ج", "verdict": "صح", "marks": 1, "max": 1},
        {"q": "س2", "student": "ج2"},
    ]})
    assert report["unclear"] == 1
    assert report["total"] == 1          # the unclear one is not counted either way
    assert "راجعها" in report_text(report)


def test_the_chat_text_lists_every_mistake_with_its_reason():
    text = report_text(build_report(GRADED, basis="key"))
    assert "الدرجة: 2 من 5 (40%)" in text
    assert "1) نص" in text and "ذكر السبب بس" in text
    assert "3) غلط" in text and "1882" in text
    assert "4) فاضي" in text
    assert "مفيش مفتاح إجابة" not in text


def test_without_a_key_the_report_says_the_marks_need_a_look():
    text = report_text(build_report(GRADED, basis="knowledge"))
    assert "مفيش مفتاح إجابة مرفوع" in text
    assert "راجع الدرجات" in text


def test_typed_answers_are_graded_against_a_typed_key(monkeypatch):
    async def fake_ask(prompt, image=None):
        assert image is None                      # text in, text out
        assert "مفتاح الإجابة" in prompt
        assert "1882" in prompt                   # the key reached the model
        return json.dumps(GRADED, ensure_ascii=False)

    monkeypatch.setattr(grading, "ask_model", fake_ask)
    r = client.post(
        "/api/grade",
        data={"answers": "1) بسبب الظلم\n2) طلبة عصام", "key": "1) الظلم وسيطرة الأتراك\n3) الإسكندرية 1882",
              "subject": "تاريخ", "title": "امتحان 1"},
        headers=bearer(),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["report"]["basis"] == "key"
    assert body["report"]["total"] == 2
    assert "الدرجة: 2 من 5" in body["text"]


def test_an_answer_sheet_photo_is_read_with_vision_first(monkeypatch):
    seen = {"images": 0}

    async def fake_ask(prompt, image=None):
        if image is not None:
            seen["images"] += 1
            assert image[1].startswith("image/")
            return "1) بسبب الظلم\n2) طلبة عصام\n3) 1881\n4) —"
        assert "ورقة إجابة الطالب" in prompt
        return json.dumps(GRADED, ensure_ascii=False)

    monkeypatch.setattr(grading, "ask_model", fake_ask)
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
    r = client.post(
        "/api/grade",
        files={"file": ("sheet.png", io.BytesIO(png), "image/png")},
        headers=bearer(),
    )
    assert r.status_code == 200, r.text
    assert seen["images"] == 1
    assert r.json()["report"]["percent"] == 40


def test_an_empty_request_is_refused():
    r = client.post("/api/grade", data={"answers": "  "}, headers=bearer())
    assert r.status_code == 400
    assert "ارفع" in r.json()["detail"]


def test_a_file_that_is_not_a_paper_is_refused():
    r = client.post(
        "/api/grade",
        files={"file": ("box.zip", io.BytesIO(b"PK\x03\x04data"), "application/zip")},
        headers=bearer(),
    )
    assert r.status_code == 400


def test_a_model_reply_that_is_not_json_is_a_clear_error(monkeypatch):
    async def fake_ask(prompt, image=None):
        return "معلش مش قادر أصحح"

    monkeypatch.setattr(grading, "ask_model", fake_ask)
    r = client.post("/api/grade", data={"answers": "1) إجابة"}, headers=bearer())
    assert r.status_code == 502
    assert "جرّب" in r.json()["detail"]


def test_a_reply_with_no_questions_is_a_clear_error(monkeypatch):
    async def fake_ask(prompt, image=None):
        return json.dumps({"questions": []}, ensure_ascii=False)

    monkeypatch.setattr(grading, "ask_model", fake_ask)
    r = client.post("/api/grade", data={"answers": "1) إجابة"}, headers=bearer())
    assert r.status_code == 502
    assert "أسئلة" in r.json()["detail"]


def test_a_fenced_json_reply_is_read():
    raw = "```json\n" + json.dumps({"questions": [{"q": "س", "student": "ج", "verdict": "صح",
                                                    "marks": 1, "max": 1}]}, ensure_ascii=False) + "\n```"
    assert parse_json(raw)["questions"][0]["q"] == "س"

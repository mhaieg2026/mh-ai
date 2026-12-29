"""مستند وورد وعرض بوربوينت من جوه الشات.

مفيش ولا اختبار هنا بينادي موديل: المحتوى اللي المستخدم بيبعته بيتحول لملف
بنفسه، والمسار اللي بياخد نداء موديل بيتستبدل بدالة بترجّع نفس شكل الرد،
فاللي بيتختبر هو الطريق كله — التعرّف على الطلب، بناء الملف، الحفظ، التحميل،
وإن الملف فعلًا بيفتح.
"""

import io
import json
import sys
from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from fastapi.testclient import TestClient
from pptx import Presentation

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import documents  # noqa: E402
from app.main import app  # noqa: E402

client = TestClient(app)


def bearer(name="docs"):
    r = client.post("/api/auth/device", json={"device": f"pytest-{name}"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


SAMPLE = (
    "الحملة الفرنسية على مصر\n"
    "بدأت الحملة سنة ١٧٩٨ بقيادة نابليون بونابرت.\n"
    "## أسباب الحملة\n"
    "- قطع طريق الهند على إنجلترا\n"
    "- السيطرة على التجارة في البحر المتوسط\n"
    "### نتايج الحملة\n"
    "1. ظهور الطباعة في مصر\n"
    "2. اكتشاف حجر رشيد\n"
    "| البلد | القائد |\n"
    "| --- | --- |\n"
    "| فرنسا | نابليون |\n"
    "| إنجلترا | نيلسون |\n"
    "وفي الآخر خرجت الحملة من مصر سنة ١٨٠١.\n"
)


# ------------------------------------------------------------------ matcher ---
def test_a_word_document_asked_for_in_words():
    req = documents.detect("اعمل مستند وورد عن الحملة الفرنسية")
    assert req is not None
    assert req.kind == "docx"
    assert "الحملة الفرنسية" in req.topic


def test_a_deck_asked_for_in_words():
    for text in (
        "عايز عرض بوربوينت عن الأهرامات",
        "اعمل عرض تقديمي عن الحرب العالمية الأولى",
        "حضّرلي سلايدات عن الثورة العرابية",
        "make me a pptx about the Nile",
    ):
        req = documents.detect(text)
        assert req is not None and req.kind == "pptx", text


def test_a_document_that_mentions_a_picture_is_still_a_document():
    req = documents.detect("اعمل مستند وورد فيه صورة للخريطة")
    assert req is not None and req.kind == "docx"


def test_ordinary_talk_is_not_a_document_request():
    for text in (
        "ازاي أعمل مستند وورد؟",
        "إيه الفرق بين الوورد والبوربوينت؟",
        "افتح المستند اللي بعتّه امبارح",
        "النهاردة الجو حلو",
        "الوثيقة اللي في الشغل اتأخرت",
    ):
        assert documents.detect(text) is None, text


def test_the_definite_article_does_not_hide_the_noun():
    req = documents.detect("اعمل المستند عن الحملة الفرنسية")
    assert req is not None and req.kind == "docx"


def test_a_price_quote_is_not_a_deck():
    assert documents.detect("اعمل عرض سعر لمشروعي") is None


def test_pointing_at_the_previous_answer():
    req = documents.detect("حوّل الرد اللي فات لمستند وورد")
    assert req is not None and req.from_reply


def test_pasted_content_is_the_body_and_the_rest_is_the_topic():
    req = documents.detect("اعمل مستند وورد عن الحملة الفرنسية:\n" + SAMPLE)
    assert req is not None
    assert "بدأت الحملة" in req.body
    assert "الحملة الفرنسية" in req.topic
    assert "وورد" not in req.topic


def test_a_page_count_is_not_part_of_the_topic():
    req = documents.detect("اعمل مستند وورد ٣ صفحات عن الطاقة الشمسية")
    assert req is not None
    assert req.topic == "الطاقة الشمسية"


def test_words_about_the_layout_are_not_a_subject():
    # Live report: this used to come back titled "فيه 3 عناصر".
    req = documents.detect("اعمل مستند Word فيه ٣ عناصر")
    assert req is not None and req.kind == "docx"
    assert req.topic == ""
    for text in (
        "اعمل مستند وورد فيه مقدمة و٣ عناصر",
        "اعمل مستند وورد فيه جداول",
        "اعمل عرض بوربوينت فيه ٥ سلايدات",
    ):
        assert documents.detect(text).topic == "", text


def test_layout_words_at_the_end_leave_the_subject_alone():
    req = documents.detect("اعمل مستند وورد عن الحرب العالمية فيه ٣ عناصر")
    assert req is not None
    assert req.topic == "الحرب العالمية"


# ------------------------------------------------------------------- blocks ---
def test_text_becomes_headings_lists_tables_and_prose():
    blocks = documents.blocks_from_text(SAMPLE)
    kinds = [block["type"] for block in blocks]
    assert kinds[0] == "heading"
    assert "bullets" in kinds and "numbers" in kinds and "table" in kinds
    assert blocks[0]["text"] == "الحملة الفرنسية على مصر"
    bullets = next(block for block in blocks if block["type"] == "bullets")
    assert bullets["items"][0] == "قطع طريق الهند على إنجلترا"
    numbers = next(block for block in blocks if block["type"] == "numbers")
    assert numbers["items"][1] == "اكتشاف حجر رشيد"
    table = next(block for block in blocks if block["type"] == "table")
    assert table["headers"] == ["البلد", "القائد"]
    assert table["rows"] == [["فرنسا", "نابليون"], ["إنجلترا", "نيلسون"]]


def test_a_line_that_ends_with_a_colon_is_a_heading():
    blocks = documents.blocks_from_text("مقدمة:\nالكلام بعد كده فقرة عادية.")
    assert blocks[0] == {"type": "heading", "text": "مقدمة"}


def test_model_json_inside_a_fence_is_read():
    payload = {
        "title": "الحملة الفرنسية",
        "subtitle": "مذكرة قصيرة",
        "blocks": [
            {"type": "heading", "text": "الأسباب"},
            {"type": "paragraph", "text": "طمع نابليون في الشرق."},
            {"type": "bullets", "items": ["الهند", "التجارة"]},
            {"type": "table", "headers": ["البلد", "القائد"], "rows": [["فرنسا", "نابليون"]]},
            {"type": "paragraph", "text": ""},
        ],
    }
    raw = documents.parse_outline("```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```")
    spec = documents.normalise_doc(raw, "بدون عنوان")
    assert spec.title == "الحملة الفرنسية"
    assert spec.subtitle == "مذكرة قصيرة"
    assert [block["type"] for block in spec.blocks] == ["heading", "paragraph", "bullets", "table"]


def test_a_model_that_answers_in_plain_text_still_makes_a_document():
    raw = documents.parse_outline("عنوان\n## أول جزء\n- نقطة\n- نقطة")
    spec = documents.normalise_doc(raw, "بدون عنوان")
    assert spec.blocks and spec.blocks[0]["type"] == "heading"


# -------------------------------------------------------------- the builders ---
def test_the_word_file_opens_and_is_right_to_left():
    spec = documents.normalise_doc({"_raw": SAMPLE}, "الحملة الفرنسية")
    data = documents.build_docx(spec)
    assert data[:2] == b"PK"

    doc = Document(io.BytesIO(data))
    text = "\n".join(paragraph.text for paragraph in doc.paragraphs)
    assert "الحملة الفرنسية على مصر" in text
    assert "بدأت الحملة سنة ١٧٩٨ بقيادة نابليون بونابرت." in text
    assert doc.paragraphs[0].alignment == WD_ALIGN_PARAGRAPH.CENTER
    body = next(p for p in doc.paragraphs if p.text.startswith("بدأت الحملة"))
    assert body.alignment == WD_ALIGN_PARAGRAPH.RIGHT
    assert body._p.pPr.find(qn("w:bidi")) is not None

    assert doc.sections[0]._sectPr.find(qn("w:bidi")) is not None
    footer_xml = doc.sections[0].footer.paragraphs[0]._p.xml
    assert "PAGE" in footer_xml and "NUMPAGES" in footer_xml

    assert len(doc.tables) == 1
    table = doc.tables[0]
    assert table._tbl.tblPr.find(qn("w:bidiVisual")) is not None
    assert table.rows[0].cells[0].text == "البلد"
    assert table.rows[1].cells[1].text == "نابليون"


def test_the_slides_file_opens_and_is_right_to_left():
    raw = {
        "title": "الحملة الفرنسية",
        "subtitle": "مذكرة قصيرة",
        "slides": [
            {"title": "الأسباب", "bullets": ["قطع طريق الهند", "السيطرة على المتوسط"], "notes": "ابدأ بالخريطة"},
            {"title": "النتايج", "bullets": ["الطباعة", "حجر رشيد"]},
        ],
    }
    spec = documents.normalise_deck(raw, "بدون عنوان")
    data = documents.build_pptx(spec)
    assert data[:2] == b"PK"

    prs = Presentation(io.BytesIO(data))
    assert len(prs.slides) == 3  # الغلاف + شريحتين
    assert prs.slide_width > prs.slide_height  # 16:9

    texts = [
        shape.text_frame.text
        for shape in prs.slides[0].shapes
        if shape.has_text_frame and shape.text_frame.text.strip()
    ]
    assert "الحملة الفرنسية" in texts
    assert "مذكرة قصيرة" in texts

    second = prs.slides[1]
    assert any(
        shape.has_text_frame and "الأسباب" in shape.text_frame.text for shape in second.shapes
    )
    body = next(shape for shape in second.shapes if shape.has_text_frame and "الهند" in shape.text_frame.text)
    paragraph = body.text_frame.paragraphs[0]
    assert paragraph._p.pPr.get("rtl") == "1"
    assert paragraph._p.pPr.find(qn("a:buChar")) is not None
    assert second.notes_slide.notes_text_frame.text.strip() == "ابدأ بالخريطة"


def test_a_long_bullet_is_split_instead_of_cut_off():
    long_text = "كلمة " * 60
    chunks = documents._split_bullets([long_text])
    items = [item for chunk in chunks for item in chunk]
    assert len(items) > 1
    assert all(len(item) <= documents.MAX_BULLET_CHARS for item in items)
    assert " ".join(items).split() == long_text.split()  # nothing lost


# ------------------------------------------------------------------ the chat ---
def test_a_document_made_from_pasted_text_is_kept_in_the_chat():
    token = bearer("pasted")
    r = client.post(
        "/api/chat",
        json={"message": "اعمل مستند وورد عن الحملة الفرنسية:\n" + SAMPLE},
        headers=token,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    art = body["artifact"]
    assert body["provider"] == "document"
    assert art["kind"] == "document"
    assert art["mime"] == documents.DOCX_MIME
    assert art["filename"].endswith(".docx")
    assert art["status"] == "ready"

    got = client.get(art["url"], headers=token)
    assert got.status_code == 200
    assert got.content[:2] == b"PK"
    assert "wordprocessingml" in got.headers["content-type"]
    assert "attachment" in client.get(art["download_url"], headers=token).headers["content-disposition"]

    # The file opens as a real Word document.
    doc = Document(io.BytesIO(got.content))
    assert any("الحملة الفرنسية" in p.text for p in doc.paragraphs)

    # And it is part of the conversation, so a reload draws it again.
    conv = client.get(f"/api/conversations/{body['conversation_id']}", headers=token).json()
    last = conv["messages"][-1]
    assert last["role"] == "assistant"
    assert last["meta"]["artifact"]["id"] == art["id"]


def test_a_deck_is_drafted_by_the_model_and_saved(monkeypatch):
    async def fake_generate_reply(text, history=None, extra=None, system=None):
        assert "بوربوينت" in system
        return json.dumps(
            {
                "title": "الأهرامات",
                "subtitle": "عرض قصير",
                "slides": [
                    {"title": "مقدمة", "bullets": ["أهرامات الجيزة", "من عجائب الدنيا"], "notes": "ابدأ بصورة"},
                    {"title": "الخلاصة", "bullets": ["أهم أثر في مصر"]},
                ],
            },
            ensure_ascii=False,
        ), "fake"

    monkeypatch.setattr(documents, "generate_reply", fake_generate_reply)
    token = bearer("deck")
    r = client.post("/api/chat", json={"message": "اعمل عرض بوربوينت عن الأهرامات"}, headers=token)
    assert r.status_code == 200, r.text
    art = r.json()["artifact"]
    assert art["kind"] == "document"
    assert art["format"] == "pptx"
    assert art["slides"] == 2
    assert art["filename"].endswith(".pptx")
    assert "شرائح" in r.json()["reply"]

    got = client.get(art["url"], headers=token)
    assert got.status_code == 200
    prs = Presentation(io.BytesIO(got.content))
    assert len(prs.slides) == 3


def test_the_previous_answer_can_be_turned_into_a_file(monkeypatch):
    async def fake_generate_reply(*args, **kwargs):
        raise AssertionError("a reference to the previous answer must not draft again")

    monkeypatch.setattr(documents, "generate_reply", fake_generate_reply)
    token = bearer("reference")
    # A thread with no model call in it: the first turn is a document made from
    # pasted text, then a reply is put in the thread the way the chat stores one.
    first = client.post(
        "/api/chat",
        json={"message": "اعمل مستند وورد عن الحملة الفرنسية:\n" + SAMPLE},
        headers=token,
    )
    assert first.status_code == 200, first.text
    conv = first.json()["conversation_id"]

    from sqlalchemy.orm import Session as OrmSession

    from app import conversations as convs
    from app.db import get_engine

    db = OrmSession(get_engine())
    try:
        convs.add_message(
            db, conv, "assistant",
            "الحملة الفرنسية\nبدأت سنة ١٧٩٨ بقيادة نابليون بونابرت وخرجت من مصر سنة ١٨٠١.",
        )
    finally:
        db.close()

    r = client.post(
        "/api/chat",
        json={"message": "حوّل الرد اللي فات لمستند وورد", "conversation_id": conv},
        headers=token,
    )
    assert r.status_code == 200, r.text
    art = r.json()["artifact"]
    assert art is not None and art["kind"] == "document"
    doc = Document(io.BytesIO(client.get(art["url"], headers=token).content))
    assert any("نابليون" in p.text for p in doc.paragraphs)


def test_a_failed_draft_answers_in_words(monkeypatch):
    async def fake_generate_reply(text, history=None, extra=None, system=None):
        raise RuntimeError("no provider today")

    monkeypatch.setattr(documents, "generate_reply", fake_generate_reply)
    token = bearer("nodraft")
    r = client.post("/api/chat", json={"message": "اعمل مستند وورد عن الطاقة الشمسية"}, headers=token)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["artifact"] is None
    assert "مش قادر" in body["reply"]


def test_an_empty_request_asks_what_it_is_about():
    token = bearer("empty")
    r = client.post("/api/chat", json={"message": "اعمل مستند وورد"}, headers=token)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["artifact"] is None
    assert "عن إيه" in body["reply"]


def test_a_request_with_no_subject_is_a_question_not_a_bad_title(monkeypatch):
    async def fake_generate_reply(*args, **kwargs):
        raise AssertionError("a request with no subject must ask, not draft")

    monkeypatch.setattr(documents, "generate_reply", fake_generate_reply)
    token = bearer("shape")
    r = client.post(
        "/api/chat", json={"message": "اعمل مستند Word فيه ٣ عناصر"}, headers=token
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["artifact"] is None
    assert "عن إيه" in body["reply"]


def test_the_stream_carries_the_document(monkeypatch):
    token = bearer("stream-doc")
    r = client.post(
        "/api/chat/stream",
        json={"message": "اعمل مستند وورد عن الحملة الفرنسية:\n" + SAMPLE},
        headers=token,
    )
    assert r.status_code == 200, r.text
    text = r.text
    assert '"artifact"' in text
    assert '"kind": "document"' in text
    assert '"done": true' in text


def test_a_huge_paste_is_capped_not_crashed():
    huge = "\n".join(f"سطر رقم {i} في مستند طويل جدًا عن التاريخ المصري" for i in range(3000))
    req = documents.detect("اعمل مستند وورد عن التاريخ:\n" + huge)
    assert req is not None
    spec = documents.normalise_doc({"_raw": documents._clip(req.body)}, "التاريخ")
    assert len(spec.blocks) <= documents.MAX_BLOCKS
    data = documents.build_docx(spec)
    assert len(data) < documents.MAX_FILE_BYTES
    Document(io.BytesIO(data))

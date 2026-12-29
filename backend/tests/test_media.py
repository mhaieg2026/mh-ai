"""صورة، صوت، فيديو من جوه الشات — والملف بيفضل في المحادثة وقابل للتحميل.

الاختبارات هنا مابتنادي أي مزوّد حقيقي: كل مولّد بيتستبدل بدالة بترجّع بايتات
حقيقية بنفس الشكل اللي الموديول بيرجّعه، فاللي بيتختبر هو الطريق كله —
التعرّف على الطلب، الحفظ، رد الشات، والتحميل.
"""

import io
import sys
import wave
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import media  # noqa: E402
from app.main import app  # noqa: E402
from app.media import detect  # noqa: E402

client = TestClient(app)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 4000


def bearer(name="media"):
    r = client.post("/api/auth/device", json={"device": f"pytest-{name}"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def wav_bytes(seconds=0.6, rate=24000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x10\x27" * int(rate * seconds))
    return buf.getvalue()


# ------------------------------------------------------------------ matcher ---
def test_a_picture_asked_for_in_words():
    req = detect("اعمل صورة لكلب بيجري في الشارع")
    assert req is not None and req.kind == "image"
    assert "كلب" in req.payload


def test_drawing_alone_is_a_picture():
    req = detect("ارسم قطة بتاكل بيتزا")
    assert req is not None and req.kind == "image"
    assert "قطة" in req.payload


def test_a_picture_with_a_wish_verb():
    req = detect("عايز صورة لبرج القاهرة وقت الغروب")
    assert req is not None and req.kind == "image"
    assert "برج القاهرة" in req.payload


def test_a_short_video_about_a_topic():
    req = detect("اعمل فيديو قصير عن الأهرامات")
    assert req is not None and req.kind == "video"
    assert "الأهرامات" in req.payload


def test_a_voice_from_text():
    req = detect("حوّل النص ده لصوت")
    assert req is not None and req.kind == "audio"


def test_read_that_reply_back():
    req = detect("اقرا الرد اللي فات بصوتك")
    assert req is not None and req.kind == "audio"


def test_ordinary_talk_is_not_a_media_request():
    for text in (
        "إيه الفرق بين الصورة والفيديو؟",
        "ازاي أعمل صورة؟",
        "النهاردة الجو حلو",
        "الفيديو اللي بعتّه امبارح كان حلو",
    ):
        assert detect(text) is None, text


# ------------------------------------------------------------------- pieces ---
def test_an_image_is_made_and_kept(monkeypatch):
    async def fake_make_image(prompt, style="ai", width=None, height=None, seed=None):
        return PNG, "image/png", "gemini", ""

    monkeypatch.setattr(media, "make_image", fake_make_image)
    token = bearer("image")
    r = client.post("/api/chat", json={"message": "اعمل صورة لكلب بيجري"}, headers=token)
    assert r.status_code == 200, r.text
    body = r.json()
    art = body["artifact"]
    assert art["kind"] == "image"
    assert art["status"] == "ready"
    assert art["provider"] == "gemini"

    got = client.get(art["url"], headers=token)
    assert got.status_code == 200
    assert got.content == PNG
    assert got.headers["content-type"] == "image/png"
    assert "inline" in got.headers["content-disposition"]

    download = client.get(art["download_url"], headers=token)
    assert download.content == PNG
    assert "attachment" in download.headers["content-disposition"]

    # It is part of the conversation, so a reload draws it again.
    conv = client.get(f"/api/conversations/{body['conversation_id']}", headers=token).json()
    last = conv["messages"][-1]
    assert last["role"] == "assistant"
    assert last["meta"]["artifact"]["id"] == art["id"]


def test_a_voice_take_is_made_and_kept(monkeypatch):
    async def fake_synthesize(text, voice=None):
        return wav_bytes(), "Achird", "audio/wav"

    monkeypatch.setattr(media, "synthesize", fake_synthesize)
    token = bearer("audio")
    r = client.post("/api/chat", json={"message": "اقرا اللي هقوله بصوت: أهلاً بيك في البيت"}, headers=token)
    assert r.status_code == 200, r.text
    art = r.json()["artifact"]
    assert art["kind"] == "audio"
    assert art["mime"] == "audio/wav"
    assert art["duration_s"] and art["duration_s"] > 0

    got = client.get(art["url"], headers=token)
    assert got.status_code == 200
    assert got.content.startswith(b"RIFF")


def test_a_short_video_starts_rendering(monkeypatch):
    async def fake_produce_video(topic, seconds=None, scenes=None):
        return {
            "job_id": "1234567-abcdef",
            "title": "الأهرامات",
            "status": "rendering",
            "video_url": "https://example.invalid/video-1234567-abcdef/video.mp4",
            "scenes": [{"caption": "بداية", "image": None}],
            "estimated_duration": 28.4,
        }

    monkeypatch.setattr(media, "produce_video", fake_produce_video)
    token = bearer("video")
    r = client.post("/api/chat", json={"message": "اعمل فيديو قصير عن الأهرامات"}, headers=token)
    assert r.status_code == 200, r.text
    art = r.json()["artifact"]
    assert art["kind"] == "video"
    assert art["status"] == "rendering"
    assert art["job_id"] == "1234567-abcdef"

    # Nothing to download yet, and the app is told so in Arabic.
    pending = client.get(art["url"], headers=token)
    assert pending.status_code == 409
    assert "بيترندر" in pending.json()["detail"]


def test_a_generator_that_fails_answers_in_words(monkeypatch):
    from app.images import ImageError

    async def fake_make_image(prompt, style="ai", width=None, height=None, seed=None):
        raise ImageError("مش قادر أولّد الصورة دلوقتي. جرّب تاني بعد شوية.")

    monkeypatch.setattr(media, "make_image", fake_make_image)
    token = bearer("fail")
    r = client.post("/api/chat", json={"message": "اعمل صورة لمركب"}, headers=token)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["artifact"] is None
    assert "مش قادر" in body["reply"]


def test_the_stream_carries_the_artifact(monkeypatch):
    async def fake_make_image(prompt, style="ai", width=None, height=None, seed=None):
        return PNG, "image/png", "pollinations", ""

    monkeypatch.setattr(media, "make_image", fake_make_image)
    token = bearer("stream")
    r = client.post("/api/chat/stream", json={"message": "اعمل صورة لشمس بتغيب على البحر"}, headers=token)
    assert r.status_code == 200, r.text
    text = r.text
    assert '"artifact"' in text
    assert '"delta"' in text
    assert '"done": true' in text


def test_read_that_reply_back_uses_the_previous_answer():
    history = [
        {"role": "user", "content": "اكتبلي سطرين"},
        {"role": "assistant", "content": "النهاردة يوم جميل وأنا مبسوط."},
    ]
    assert media._audio_text("الرد اللي فات", history) == "النهاردة يوم جميل وأنا مبسوط."


def test_a_pasted_text_is_read_as_it_is():
    pasted = "أهلاً بيك يا محمد، النهاردة عندنا حصة تاريخ عن الحملة الفرنسية."
    assert media._audio_text(pasted, [{"role": "assistant", "content": "كلام تاني"}]) == pasted


def test_the_instruction_words_are_not_read_out_loud():
    req = detect("اقرا اللي هقوله بصوت: النهاردة يوم جميل وأنا مبسوط")
    assert req is not None and req.kind == "audio"
    assert req.payload == "النهاردة يوم جميل وأنا مبسوط"

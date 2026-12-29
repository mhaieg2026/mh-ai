"""تسجيل مرفوع من الأبلكيشن: نص مفرّغ + ملخص + نقاط، ومحفوظ في المحادثة.

مفيش أي مزوّد حقيقي هنا: `_ask_gemini` بيتستبدل بدالة بترجّع نفس الشكل اللي
Gemini بيرجّعه، فكل اللي بيتختبر هو الطريق كله — الملف المرفوع ب يوصل صح،
التقسيم، قراية الرد، الحفظ كـartifact، والرسايل اللي بتفضل في المحادثة.
"""

import base64
import io
import json
import sys
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import transcripts  # noqa: E402
from app.main import app  # noqa: E402
from app.transcripts import (  # noqa: E402
    NoSpeech,
    UnsupportedAudio,
    audio_mime,
    language_of,
    reply_text,
    split_wav,
    summarise_text,
)

client = TestClient(app)

TRANSCRIPT = "النهاردة هنشرح الدرس التاني عن الحرب العالمية الأولى. الأسباب كانت سياسية واقتصادية."


def bearer(name="transcripts"):
    r = client.post("/api/auth/device", json={"device": f"pytest-{name}"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def wav_bytes(seconds=0.6, rate=8000, freq=440):
    import math

    frames = bytearray()
    for i in range(int(rate * seconds)):
        value = int(12000 * math.sin(2 * math.pi * freq * i / rate))
        frames += value.to_bytes(2, "little", signed=True)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    return buf.getvalue()


class FakeGemini:
    """Stands in for Gemini: hears speech, and answers the summary in JSON."""

    def __init__(self, speech=True, transcript=TRANSCRIPT, summary=None):
        self.calls = []
        self.speech = speech
        self.transcript = transcript
        self.summary = summary or {
            "title": "شرح الدرس التاني",
            "summary": "الدرس بيتكلم عن أسباب الحرب العالمية الأولى.",
            "points": ["أسباب سياسية", "أسباب اقتصادية"],
        }

    async def __call__(self, parts, *, temperature=0, max_tokens=8192):
        self.calls.append(parts)
        prompt = parts[0]["text"]
        if "فرّغ الكلام" in prompt:
            return json.dumps(
                {"speech": self.speech, "transcript": self.transcript if self.speech else ""}
            )
        return json.dumps(self.summary, ensure_ascii=False)

    @property
    def audio_parts(self):
        return [p for p in self.calls if any("inline_data" in x or "file_data" in x for x in p)]


@pytest.fixture()
def fake(monkeypatch):
    fake = FakeGemini()
    monkeypatch.setattr(transcripts, "_ask_gemini", fake)
    return fake


# ------------------------------------------------------------------ types ---
def test_phone_formats_are_known_by_name():
    assert audio_mime("voice note.ogg") == "audio/ogg"
    assert audio_mime("recording.m4a") == "audio/mp4"
    assert audio_mime("lecture.MP3") == "audio/mpeg"
    assert audio_mime("clip.amr") == "audio/amr"


def test_the_header_is_used_when_the_name_says_nothing():
    assert audio_mime("download", "audio/x-wav") == "audio/wav"
    assert audio_mime("download", "audio/mp4; codecs=mp4a") == "audio/mp4"


def test_a_document_is_not_audio():
    with pytest.raises(UnsupportedAudio):
        audio_mime("booklet.pdf", "application/pdf")


# ---------------------------------------------------------------- splitting ---
def test_a_wav_is_cut_into_playable_pieces():
    data = wav_bytes(seconds=12, rate=8000)
    pieces = split_wav(data, seconds=5)
    assert pieces is not None and len(pieces) == 3
    frames = 0
    for piece in pieces:
        with wave.open(io.BytesIO(piece), "rb") as w:
            assert w.getframerate() == 8000
            assert w.getnchannels() == 1
            frames += w.getnframes()
    with wave.open(io.BytesIO(data), "rb") as w:
        assert frames == w.getnframes()


def test_a_piece_is_capped_by_size_as_well_as_time():
    data = wav_bytes(seconds=4, rate=8000)
    pieces = split_wav(data, seconds=300, max_bytes=8000)
    assert pieces is not None and len(pieces) > 1
    assert all(len(piece) <= 8000 + 60 for piece in pieces)


def test_something_that_is_not_a_wav_is_not_split():
    assert split_wav(b"ID3\x03\x00\x00\x00" + b"x" * 500) is None


# ------------------------------------------------------------------ summary ---
def test_the_summary_is_read_out_of_the_json():
    s = summarise_text('{"title": "درس", "summary": "ملخص", "points": ["أ", "ب"]}')
    assert (s.title, s.text, s.points) == ("درس", "ملخص", ["أ", "ب"])


def test_a_fenced_json_answer_still_reads():
    s = summarise_text('```json\n{"title": "درس", "summary": "ملخص", "points": []}\n```')
    assert s.title == "درس" and s.text == "ملخص"


def test_a_plain_answer_is_still_a_summary():
    s = summarise_text("التسجيل بيتكلم عن حاجة بسيطة.", fallback_title="تسجيل")
    assert s.title == "تسجيل" and "بسيطة" in s.text


def test_points_written_as_lines_are_split():
    s = summarise_text('{"summary": "م", "points": "- أول\\n- تاني"}')
    assert s.points == ["أول", "تاني"]


def test_the_reply_holds_the_title_the_summary_and_the_points():
    text = reply_text(summarise_text('{"title": "درس", "summary": "ملخص", "points": ["أ"]}'))
    assert "درس" in text and "ملخص" in text and "- أ" in text


def test_the_language_is_the_alphabet_that_carries_the_words():
    assert language_of("ده كلام عربي") == "ar"
    assert language_of("this is English") == "en"


# ----------------------------------------------------------------- endpoint ---
def test_a_recording_comes_back_transcribed_and_summarised(fake):
    r = client.post(
        "/api/audio/transcribe",
        files={"file": ("lesson.mp3", b"ID3" + b"\x00" * 5000, "audio/mpeg")},
        headers=bearer("endpoint"),
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["summary"] == "الدرس بيتكلم عن أسباب الحرب العالمية الأولى."
    assert data["points"] == ["أسباب سياسية", "أسباب اقتصادية"]
    assert data["title"] == "شرح الدرس التاني"
    assert data["chars"] == len(TRANSCRIPT)
    assert data["language"] == "ar"
    assert data["artifact"]["kind"] == "transcript"
    assert data["artifact"]["summary"] == data["summary"]
    assert data["artifact"]["points"] == data["points"]
    assert data["conversation_id"]


def test_the_uploaded_bytes_reach_the_endpoint_intact(fake):
    payload = b"ID3" + bytes(range(256)) * 20
    r = client.post(
        "/api/audio/transcribe",
        files={"file": ("voice.m4a", payload, "audio/mp4")},
        headers=bearer("bytes"),
    )
    assert r.status_code == 200, r.text
    sent = [
        base64.b64decode(part["inline_data"]["data"])
        for part in fake.audio_parts[0]
        if "inline_data" in part
    ]
    assert sent == [payload]


def test_a_long_wav_is_transcribed_piece_by_piece(fake, monkeypatch):
    monkeypatch.setattr(transcripts, "CHUNK_SECONDS", 2)
    r = client.post(
        "/api/audio/transcribe",
        files={"file": ("long.wav", wav_bytes(seconds=6, rate=8000), "audio/wav")},
        headers=bearer("chunks"),
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["segments"] == 3
    assert len(fake.audio_parts) == 3
    # Three pieces, each its own WAV, and the text joined in one answer.
    assert data["chars"] == len(TRANSCRIPT) * 3 + 4
    assert data["duration_s"] and data["duration_s"] > 5


def test_a_big_compressed_file_goes_up_through_the_files_api(fake, monkeypatch):
    monkeypatch.setattr(transcripts, "INLINE_LIMIT", 100)

    async def upload(audio, mime):
        assert len(audio) > 100 and mime == "audio/mpeg"
        return "https://generativelanguage.googleapis.com/v1beta/files/abc"

    monkeypatch.setattr(transcripts, "_upload_to_files", upload)
    r = client.post(
        "/api/audio/transcribe",
        files={"file": ("lecture.mp3", b"ID3" + b"\x00" * 5000, "audio/mpeg")},
        headers=bearer("big"),
    )
    assert r.status_code == 200, r.text
    parts = fake.audio_parts[0]
    assert any("file_data" in part for part in parts)


def test_silence_is_not_a_transcript(fake, monkeypatch):
    monkeypatch.setattr(transcripts, "_ask_gemini", FakeGemini(speech=False))
    r = client.post(
        "/api/audio/transcribe",
        files={"file": ("empty.mp3", b"ID3" + b"\x00" * 4000, "audio/mpeg")},
        headers=bearer("silence"),
    )
    assert r.status_code == 422
    assert "كلام" in r.json()["detail"]


def test_an_invented_transcript_is_refused(fake, monkeypatch):
    monkeypatch.setattr(
        transcripts, "_ask_gemini", FakeGemini(transcript="يرجى رفع الملف الصوتي")
    )
    r = client.post(
        "/api/audio/transcribe",
        files={"file": ("noise.mp3", b"ID3" + b"\x00" * 4000, "audio/mpeg")},
        headers=bearer("invented"),
    )
    assert r.status_code == 422


def test_an_empty_upload_is_refused():
    r = client.post(
        "/api/audio/transcribe",
        files={"file": ("empty.wav", b"", "audio/wav")},
        headers=bearer("empty"),
    )
    assert r.status_code == 400


def test_a_document_uploaded_by_mistake_is_refused():
    r = client.post(
        "/api/audio/transcribe",
        files={"file": ("booklet.pdf", b"%PDF-1.4" + b"\x00" * 500, "application/pdf")},
        headers=bearer("pdf"),
    )
    assert r.status_code == 415


def test_a_file_over_the_ceiling_is_refused(monkeypatch):
    monkeypatch.setattr(transcripts, "MAX_UPLOAD_BYTES", 1000)
    r = client.post(
        "/api/audio/transcribe",
        files={"file": ("big.mp3", b"ID3" + b"\x00" * 5000, "audio/mpeg")},
        headers=bearer("toobig"),
    )
    assert r.status_code == 413


# ------------------------------------------------------------------ storage ---
def test_the_transcript_is_an_artifact_and_the_thread_keeps_it(fake):
    head = bearer("stored")
    conv = client.post("/api/conversations", json={}, headers=head)
    assert conv.status_code == 201, conv.text
    conversation_id = conv.json()["id"]

    r = client.post(
        "/api/audio/transcribe",
        files={"file": ("meeting.m4a", b"ID3" + b"\x00" * 4000, "audio/mp4")},
        data={"conversation_id": conversation_id},
        headers=head,
    )
    assert r.status_code == 200, r.text
    artifact = r.json()["artifact"]

    # The file downloads the transcript itself, in the user's own token.
    got = client.get(artifact["url"], headers=head)
    assert got.status_code == 200, got.text
    assert got.content.decode("utf-8") == TRANSCRIPT
    saved = client.get(artifact["download_url"], headers=head)
    assert saved.status_code == 200
    assert "attachment" in saved.headers["content-disposition"]
    assert ".txt" in saved.headers["content-disposition"]

    # Reopening the thread shows the same answer and the same card.
    thread = client.get(f"/api/conversations/{conversation_id}", headers=head)
    assert thread.status_code == 200, thread.text
    messages = thread.json()["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert "تسجيل صوتي" in messages[0]["content"]
    assert messages[1]["meta"]["artifact"]["id"] == artifact["id"]
    assert "أسباب سياسية" in messages[1]["content"]


def test_a_recording_started_from_nothing_opens_its_own_thread(fake):
    head = bearer("fresh")
    r = client.post(
        "/api/audio/transcribe",
        files={"file": ("voice.ogg", b"OggS" + b"\x00" * 4000, "audio/ogg")},
        headers=head,
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["conversation_id"]
    listed = client.get("/api/conversations", headers=head)
    assert listed.status_code == 200
    assert any(c["id"] == data["conversation_id"] for c in listed.json()["conversations"])


def test_a_summary_that_fails_does_not_lose_the_transcript(fake, monkeypatch):
    async def no_summary(transcript, fallback_title="تسجيل صوتي"):
        raise transcripts.ProviderDown("الموديل مش راضي يرد دلوقتي")

    monkeypatch.setattr(transcripts, "summarise", no_summary)
    head = bearer("nosummary")
    r = client.post(
        "/api/audio/transcribe",
        files={"file": ("voice.mp3", b"ID3" + b"\x00" * 4000, "audio/mpeg")},
        headers=head,
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["summary_failed"] is True
    assert data["artifact"]["kind"] == "transcript"
    assert "الملخص مش راح" in data["reply"]
    got = client.get(data["artifact"]["url"], headers=head)
    assert got.content.decode("utf-8") == TRANSCRIPT


def test_someone_elses_conversation_is_not_writable(fake):
    other = client.post("/api/conversations", json={}, headers=bearer("owner"))
    assert other.status_code == 201
    r = client.post(
        "/api/audio/transcribe",
        files={"file": ("voice.mp3", b"ID3" + b"\x00" * 4000, "audio/mpeg")},
        data={"conversation_id": other.json()["id"]},
        headers=bearer("stranger"),
    )
    assert r.status_code == 404

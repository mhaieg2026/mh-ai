"""اختبار دخان سريع: الخادم بيقوم، والمسارات الأساسية بترد.

قاعدة أساسية: الاختبار ده مابيتصلش بأي مزوّد ذكاء اصطناعي ومابيستهلكش أي حصة،
عشان يشتغل على CI من غير أي مفتاح. أي مسار محتاج مفتاح بيتأكد إنه بيرفض
بطريقة نظيفة (502) بدل ما يقع.
"""

import io
import sys
from pathlib import Path

from fastapi.testclient import TestClient

# Make the suite runnable from the repo root and from backend/ alike.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.main import app  # noqa: E402

client = TestClient(app)


def test_health_ok():
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["service"] == "MH AI API"


def test_index_is_served():
    r = client.get("/")
    assert r.status_code == 200
    assert "MH AI" in r.text


def test_manifest_and_sw_exist():
    assert client.get("/static/manifest.webmanifest").status_code == 200
    assert client.get("/static/sw.js").status_code == 200


def test_file_extract_reads_arabic_text():
    data = "ده ملف اختبار. الفقرة التانية للتأكد إن القراءة شغالة.".encode("utf-8")
    r = client.post(
        "/api/file/extract",
        files={"file": ("probe.txt", io.BytesIO(data), "text/plain")},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["kind"] == "text"
    assert "اختبار" in body["text"]


def test_empty_chat_message_rejected():
    r = client.post("/api/chat", json={"message": "   "})
    assert r.status_code == 400


def test_chat_without_key_fails_cleanly():
    """من غير مفتاح، المسار لازم يرجّع 502 مفهوم — مش 500 ومش traceback."""
    r = client.post("/api/chat", json={"message": "أهلاً"})
    assert r.status_code in (200, 502)
    if r.status_code == 502:
        assert r.json()["detail"] == "AI provider unavailable"


def test_auth_routes_are_registered():
    # The OpenAPI schema is the stable view of registered routes across
    # FastAPI versions (app.routes wraps included routers differently).
    paths = set(app.openapi()["paths"])
    assert {"/api/auth/device", "/api/me", "/api/auth/logout"} <= paths


def test_health_reports_database_state():
    body = client.get("/health").json()
    assert set(body["database"]) == {"engine", "ready"}
    assert body["database"]["engine"] in {"sqlite", "postgresql", "unknown"}


def test_long_chat_message_is_rejected_in_arabic():
    from app.main import MAX_MESSAGE_CHARS

    r = client.post("/api/chat", json={"message": "ا" * (MAX_MESSAGE_CHARS + 1)})
    assert r.status_code == 400
    assert "طويلة" in r.json()["detail"]


def test_long_tts_text_is_rejected_in_arabic():
    from app.main import MAX_TTS_CHARS

    r = client.post("/api/tts", json={"text": "ا" * (MAX_TTS_CHARS + 1)})
    assert r.status_code == 400
    assert "طويل" in r.json()["detail"]


def test_oversized_voice_payload_is_rejected():
    from app.main import MAX_AUDIO_B64_CHARS

    r = client.post("/api/voice", json={"audio_b64": "A" * (MAX_AUDIO_B64_CHARS + 4)})
    assert r.status_code == 413

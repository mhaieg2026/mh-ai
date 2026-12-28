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

_token: str | None = None


def bearer() -> dict[str, str]:
    """A device token for the suite, taken the same way the browser takes one."""
    global _token
    if _token is None:
        r = client.post("/api/auth/device", json={"device": "pytest-smoke"})
        assert r.status_code == 200, r.text
        _token = r.json()["token"]
    return {"Authorization": f"Bearer {_token}"}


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
        headers=bearer(),
    )
    assert r.status_code == 200
    body = r.json()
    assert body["kind"] == "text"
    assert "اختبار" in body["text"]


def test_empty_chat_message_rejected():
    r = client.post("/api/chat", json={"message": "   "}, headers=bearer())
    assert r.status_code == 400


def test_chat_without_key_fails_cleanly():
    """من غير مفتاح، المسار لازم يرجّع 502 مفهوم — مش 500 ومش traceback."""
    r = client.post("/api/chat", json={"message": "أهلاً"}, headers=bearer())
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

    r = client.post("/api/chat", json={"message": "ا" * (MAX_MESSAGE_CHARS + 1)}, headers=bearer())
    assert r.status_code == 400
    assert "طويلة" in r.json()["detail"]


def test_long_tts_text_is_rejected_in_arabic():
    from app.main import MAX_TTS_CHARS

    r = client.post("/api/tts", json={"text": "ا" * (MAX_TTS_CHARS + 1)}, headers=bearer())
    assert r.status_code == 400
    assert "طويل" in r.json()["detail"]


def test_oversized_voice_payload_is_rejected():
    from app.main import MAX_AUDIO_B64_CHARS

    r = client.post("/api/voice", json={"audio_b64": "A" * (MAX_AUDIO_B64_CHARS + 4)}, headers=bearer())
    assert r.status_code == 413


def test_ai_routes_refuse_anonymous_callers():
    """No token, no answer: the free quota must not be spendable by strangers."""
    assert client.post("/api/chat", json={"message": "أهلاً"}).status_code == 401
    assert client.post("/api/tts", json={"text": "أهلاً"}).status_code == 401
    assert client.get("/api/search", params={"q": "test"}).status_code == 401
    assert client.get("/api/image", params={"prompt": "test"}).status_code == 401
    # The WhatsApp webhook keeps its own rule (signature), not this one.
    assert client.get("/api/whatsapp/webhook").status_code != 401


def test_ai_routes_accept_a_device_token():
    """With a token the same route gets past the guard to its own validation."""
    r = client.get("/api/search", params={"q": "test"}, headers=bearer())
    assert r.status_code != 401


def test_security_headers_are_present():
    r = client.get("/health")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_bad_body_is_a_400_in_arabic():
    r = client.post("/api/chat", json={}, headers=bearer())
    assert r.status_code == 400
    assert "الطلب" in r.json()["detail"]


def test_empty_search_and_image_are_400_not_502():
    r = client.get("/api/search", params={"q": ""}, headers=bearer())
    assert r.status_code == 400
    assert "اكتب" in r.json()["detail"]
    r = client.post("/api/image", json={"prompt": ""}, headers=bearer())
    assert r.status_code == 400


def test_silence_is_not_transcribed():
    """Two seconds of silence must come back as 'I can't hear you', not words."""
    import base64
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 16000 * 2)
    r = client.post(
        "/api/voice",
        json={"audio_b64": base64.b64encode(buf.getvalue()).decode(), "mime": "audio/wav"},
        headers=bearer(),
    )
    assert r.status_code == 422
    assert "سامعك" in r.json()["detail"]


def test_chat_prompt_carries_today():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from app.ai import now_block, system_prompt_now

    today = datetime.now(ZoneInfo("Africa/Cairo"))
    block = now_block()
    assert f"{today.day}/{today.month}/{today.year}" in block
    assert block in system_prompt_now()


def test_image_size_is_read_from_the_bytes():
    import struct
    import zlib

    from app.images import image_size

    ihdr = b"IHDR" + struct.pack(">II", 768, 512) + b"\x08\x02\x00\x00\x00"
    png = (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + ihdr
        + struct.pack(">I", zlib.crc32(ihdr) & 0xFFFFFFFF)
    )
    assert image_size(png) == (768, 512)
    assert image_size(b"not an image") is None


def test_price_question_prefers_the_official_rate(monkeypatch):
    """A price question gets the Central Bank's number, not an old article."""
    from app import search as search_mod

    table = (
        "<table><tr><th>Currency</th><th>Buy</th><th>Sell</th></tr>"
        "<tr><td>US Dollar</td><td>53.8320</td><td>53.9320</td></tr>"
        "<tr><td>Euro</td><td>57.43</td><td>57.76</td></tr></table>"
        " Last Updated: 28 Dec 2026"
    )

    async def fake_cbe(query, client):
        rows, updated = search_mod._parse_cbe(table)
        row = rows[0]
        return [
            {
                "title": "سعر US Dollar الرسمي (البنك المركزي المصري)",
                "url": search_mod.CBE_URL,
                "snippet": f"شراء {row['buy']} — بيع {row['sell']} جنيه (آخر تحديث {updated})",
                "source": "cbe",
                "published_at": updated,
            }
        ]

    async def nothing(*a, **k):
        return []

    monkeypatch.setattr(search_mod, "_cbe_rates", fake_cbe)
    monkeypatch.setattr(search_mod, "_google_news", nothing)
    monkeypatch.setattr(search_mod, "_searx", nothing)
    monkeypatch.setattr(search_mod, "_wikipedia", nothing)
    monkeypatch.setattr(search_mod, "_duckduckgo", nothing)
    monkeypatch.setattr(search_mod, "_answer", nothing)

    import asyncio

    data = asyncio.run(search_mod.web_search("سعر الدولار النهاردة"))
    assert "53.8320" in data["answer"]
    assert "البنك المركزي" in data["answer"]
    assert data["results"][0]["source"] == "cbe"


def test_price_question_without_a_fresh_number_says_so(monkeypatch):
    from app import search as search_mod

    async def nothing(*a, **k):
        return []

    async def stale_web(query, limit, client):
        return [
            {
                "title": "سعر الدولار في 2017",
                "url": "https://example.com/old",
                "snippet": "تقرير قديم عن الأسعار",
                "source": "web",
            }
        ]

    monkeypatch.setattr(search_mod, "_cbe_rates", nothing)
    monkeypatch.setattr(search_mod, "_google_news", nothing)
    monkeypatch.setattr(search_mod, "_searx", stale_web)
    monkeypatch.setattr(search_mod, "_wikipedia", nothing)
    monkeypatch.setattr(search_mod, "_duckduckgo", nothing)

    import asyncio

    data = asyncio.run(search_mod.web_search("سعر الدولار النهاردة"))
    assert "مالقيتش سعر محدّث" in data["answer"]


def test_news_older_than_the_window_is_dropped():
    from datetime import datetime, timedelta, timezone

    from app.search import _parse_news

    now = datetime(2026, 12, 29, 0, 0, tzinfo=timezone.utc)
    fresh = (now - timedelta(hours=5)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    old = (now - timedelta(days=30)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    xml = f"""<rss><channel>
      <item><title>سعر الدولار النهاردة</title><link>https://news.example/a</link>
        <pubDate>{fresh}</pubDate><source>موقع</source></item>
      <item><title>خبر قديم</title><link>https://news.example/b</link>
        <pubDate>{old}</pubDate><source>موقع</source></item>
    </channel></rss>"""
    items = _parse_news(xml, max_age_hours=48, now=now)
    assert [item["url"] for item in items] == ["https://news.example/a"]

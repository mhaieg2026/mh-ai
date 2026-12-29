"""يتصرّف بدالك على النت: قراءة صفحة حقيقية، والحماية من الروابط الداخلية."""

from __future__ import annotations

import asyncio

import pytest

from app import webact


def test_private_and_local_links_are_refused():
    for bad in ("localhost", "http://127.0.0.1/admin", "https://169.254.169.254/latest",
                "ftp://example.com/file", "http://192.168.1.1/"):
        with pytest.raises(webact.PageBlocked):
            webact._clean_url(bad)


def test_a_public_link_gets_a_scheme():
    assert webact._clean_url("example.com/x") == "https://example.com/x"


def test_page_text_drops_scripts_and_keeps_content():
    page = (
        "<html><head><title>سعر اللابتوب</title><script>var x = 1;</script></head>"
        "<body><h1>لابتوب</h1><p>السعر 25,000 جنيه</p><a href='/buy'>اشترِ</a></body></html>"
    )
    text = webact._text_of(page)
    assert "لابتوب" in text and "25,000 جنيه" in text
    assert "var x" not in text
    assert webact._prices_of(text) == ["25,000 جنيه"]


def test_links_are_made_absolute():
    page = "<a href='/buy'>اشترِ</a><a href='https://other.example/x'>تاني</a>"
    links = webact._links_of(page, "https://shop.example/p/1")
    assert links[0]["url"] == "https://shop.example/buy"
    assert links[1]["url"] == "https://other.example/x"


def _fake_dns(monkeypatch):
    """Keep the tests off the network: every name resolves to a public address."""
    monkeypatch.setattr(
        webact.socket, "getaddrinfo",
        lambda host, port, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", 0))],
    )


def test_open_page_reads_a_page_through_httpx(monkeypatch):
    _fake_dns(monkeypatch)
    class FakeResponse:
        status_code = 200
        url = "https://shop.example/p/1"
        headers = {"content-type": "text/html; charset=utf-8"}
        content = (
            "<html><head><title>لابتوب</title></head><body><p>السعر 25,000 جنيه</p>"
            "<a href='/buy'>اشترِ</a></body></html>"
        ).encode()
        encoding = "utf-8"

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            return FakeResponse()

    monkeypatch.setattr(webact.httpx, "AsyncClient", FakeClient)
    data = asyncio.run(webact.open_page("https://shop.example/p/1"))
    assert data["title"] == "لابتوب"
    assert "25,000 جنيه" in data["text"]
    assert data["links"][0]["url"] == "https://shop.example/buy"


def test_the_tool_is_registered_and_reads_a_page(monkeypatch):
    from app.tools.registry import ToolRegistry, register_default_tools

    async def fake_open_page(url, max_chars=6000):
        return {"url": url, "title": "صفحة", "text": "نص " * 100, "links": [], "prices": []}

    monkeypatch.setattr(webact, "open_page", fake_open_page)
    registry = ToolRegistry()
    register_default_tools(registry)
    result = registry.execute("open_page", {"url": "https://example.com"})
    assert result.status == "ok"
    assert result.data["title"] == "صفحة"

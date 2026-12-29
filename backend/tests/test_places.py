"""الأماكن والخرايط: عنوان وإحداثيات ولينك خريطة، ومقارنة اللي حوالين مكان.

مفيش طلب شبكة في الاختبارات: العميل بيتستبدل بردود Nominatim وOverpass الحقيقية
في الشكل، عشان اللي بيتختبر هو الفهم والترتيب والروابط، مش إن النت شغال.
"""

from __future__ import annotations

import asyncio

import pytest

from app import places


NOMINATIM_HIT = [
    {
        "place_id": 1,
        "osm_type": "node",
        "osm_id": 4242,
        "lat": "30.0459000",
        "lon": "31.2357000",
        "class": "amenity",
        "type": "pharmacy",
        "name": "صيدلية العزبي",
        "display_name": "صيدلية العزبي، شارع طلعت حرب، وسط البلد، القاهرة، مصر",
        "address": {"road": "شارع طلعت حرب", "city": "القاهرة", "country": "مصر"},
    },
    {
        "place_id": 2,
        "osm_type": "node",
        "osm_id": 4343,
        "lat": "30.0480000",
        "lon": "31.2400000",
        "class": "amenity",
        "type": "pharmacy",
        "name": "صيدلية ١٩٠١١",
        "display_name": "صيدلية ١٩٠١١، شارع الجمهورية، وسط البلد، القاهرة، مصر",
        "address": {"road": "شارع الجمهورية", "city": "القاهرة"},
    },
]

OVERPASS_ANSWER = {
    "elements": [
        {
            "type": "node",
            "id": 11,
            "lat": 30.0470,
            "lon": 31.2360,
            "tags": {"amenity": "pharmacy", "name": "صيدلية النور", "addr:street": "شارع عبد الخالق ثروت"},
        },
        {
            "type": "node",
            "id": 12,
            "lat": 30.0600,
            "lon": "31.2450",
            "tags": {"amenity": "pharmacy", "name:ar": "صيدلية الشفاء", "opening_hours": "24/7"},
        },
        {"type": "node", "id": 13, "lat": 30.0460, "lon": 31.2350, "tags": {"amenity": "pharmacy"}},
        {
            "type": "way",
            "id": 14,
            "center": {"lat": 30.0490, "lon": 31.2350},
            "tags": {"amenity": "pharmacy", "name": "صيدلية الرحمة", "addr:city": "القاهرة"},
        },
    ]
}


class FakeResponse:
    def __init__(self, payload, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class FakeClient:
    """عميل httpx مزيّف: بيسجّل كل طلب ويرد بالحاجة اللي الاختبار حددها."""

    calls: list[dict] = []
    answer = None

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, params=None, headers=None):
        FakeClient.calls.append({"method": "GET", "url": url, "params": params or {}, "headers": headers or {}})
        return FakeClient.answer(url, params or {})

    async def post(self, url, content=None, headers=None):
        FakeClient.calls.append({"method": "POST", "url": url, "body": content, "headers": headers or {}})
        return FakeClient.answer(url, {"body": content})


@pytest.fixture(autouse=True)
def offline_and_fast(monkeypatch):
    """مفيش نت، ومفيش انتظار ثانية بين الطلبات، ومفيش كاش قديم."""
    places.clear_cache()
    places._last_call = 0.0
    monkeypatch.setattr(places, "MIN_INTERVAL_S", 0.0)
    FakeClient.calls = []
    monkeypatch.setattr(places.httpx, "AsyncClient", FakeClient)


def serve(handler):
    FakeClient.answer = staticmethod(handler)


def test_a_point_is_read_from_coordinates_only():
    assert places.point_of("30.0459,31.2357") == (30.0459, 31.2357)
    assert places.point_of(" 30.0459 31.2357 ") == (30.0459, 31.2357)
    assert places.point_of("وسط البلد") is None
    assert places.point_of("999,31") is None


def test_map_links_open_in_the_app_and_in_a_browser():
    app_link = places.map_url(30.0459, 31.2357, "صيدلية العزبي")
    assert app_link.startswith("geo:30.0459,31.2357?q=")
    assert "%D8%B5" in app_link            # الاسم متشفّر، مش نص حر في اللينك
    assert places.web_map_url(30.0459, 31.2357) == (
        "https://www.google.com/maps/search/?api=1&query=30.0459,31.2357"
    )
    assert places.osm_url(30.0459, 31.2357).startswith("https://www.openstreetmap.org/")


def test_distance_is_in_meters():
    # القاهرة ← الجيزة تقريبًا ٤ كم؛ بنتحقق من الترتيب مش من الرقم بالظبط.
    near = places.distance_m(30.0459, 31.2357, 30.0460, 31.2358)
    far = places.distance_m(30.0459, 31.2357, 30.1000, 31.3000)
    assert 0 < near < 50
    assert far > near


def test_search_returns_the_address_the_coordinates_and_a_map_link():
    serve(lambda url, params: FakeResponse(NOMINATIM_HIT))
    data = asyncio.run(places.search_place("صيدلية العزبي"))

    assert data["count"] == 2
    first = data["places"][0]
    assert first["name"] == "صيدلية العزبي"
    assert "شارع طلعت حرب" in first["address"]
    assert first["lat"] == 30.0459 and first["lon"] == 31.2357
    assert first["city"] == "القاهرة"
    assert first["map_url"].startswith("geo:")
    assert first["web_map_url"].startswith("https://www.google.com/maps/")
    assert "صيدلية العزبي" in data["summary"]


def test_the_request_respects_nominatims_policy():
    serve(lambda url, params: FakeResponse(NOMINATIM_HIT))
    asyncio.run(places.search_place("صيدلية"))
    sent = FakeClient.calls[0]
    assert sent["url"] == places.NOMINATIM_URL
    assert "MHAI" in sent["headers"]["User-Agent"]     # UA بيقول مين بيطلب
    assert sent["params"]["format"] == "jsonv2"


def test_the_same_search_twice_costs_one_request():
    serve(lambda url, params: FakeResponse(NOMINATIM_HIT))
    asyncio.run(places.search_place("صيدلية العزبي"))
    asyncio.run(places.search_place("صيدلية العزبي"))
    assert len(FakeClient.calls) == 1                   # الكاش شغال


def test_calls_are_spaced_by_the_rate_limit(monkeypatch):
    monkeypatch.setattr(places, "MIN_INTERVAL_S", 0.08)
    places._last_call = 0.0
    serve(lambda url, params: FakeResponse(NOMINATIM_HIT))

    import time

    started = time.monotonic()
    asyncio.run(places.search_place("مكان واحد"))
    asyncio.run(places.search_place("مكان تاني"))
    assert time.monotonic() - started >= 0.06


def test_a_near_bias_sends_a_viewbox_and_sorts_by_distance():
    def handler(url, params):
        if params.get("q") == "وسط البلد":
            return FakeResponse([NOMINATIM_HIT[1]])
        return FakeResponse(list(reversed(NOMINATIM_HIT)))

    serve(handler)
    data = asyncio.run(places.search_place("صيدلية", near="وسط البلد"))
    assert data["near"]["name"] == "صيدلية ١٩٠١١"
    assert "viewbox" in FakeClient.calls[-1]["params"]
    assert data["places"][0]["distance_m"] <= data["places"][1]["distance_m"]


def test_nearby_places_come_sorted_with_distance_and_a_table():
    serve(lambda url, params: FakeResponse(OVERPASS_ANSWER))
    data = asyncio.run(places.nearby_places("30.0459,31.2357", kind="صيدلية", radius_m=1500))

    assert data["anchor"]["lat"] == 30.0459
    assert data["count"] == 3                        # المكان اللي من غير اسم اتشال
    names = [place["name"] for place in data["places"]]
    assert names[0] == "صيدلية النور"                # الأقرب
    distances = [place["distance_m"] for place in data["places"]]
    assert distances == sorted(distances)
    assert data["nearest"]["name"] == "صيدلية النور"
    assert "صيدلية الشفاء" in data["table"]
    assert data["places"][0]["map_url"].startswith("geo:")

    sent = FakeClient.calls[0]
    assert "overpass" in sent["url"]
    assert b'node["amenity"="pharmacy"]' in sent["body"] or 'node["amenity"="pharmacy"]' in str(sent["body"])


def test_an_unknown_kind_falls_back_to_a_bounded_text_search():
    serve(lambda url, params: FakeResponse(NOMINATIM_HIT))
    data = asyncio.run(places.nearby_places("30.0459,31.2357", kind="محل بلايستيشن"))
    sent = FakeClient.calls[0]
    assert sent["url"] == places.NOMINATIM_URL
    assert sent["params"]["bounded"] == 1
    assert "viewbox" in sent["params"]
    assert data["count"] == 2


def test_nothing_found_is_an_answer_not_a_crash():
    serve(lambda url, params: FakeResponse([]))
    data = asyncio.run(places.search_place("مكان مش موجود خالص"))
    assert data["count"] == 0
    assert "مالقيتش" in data["summary"]


def test_a_refused_service_is_one_short_message():
    serve(lambda url, params: FakeResponse({}, status_code=429))
    with pytest.raises(places.PlacesError) as caught:
        asyncio.run(places.search_place("صيدلية"))
    assert "حد الاستخدام" in str(caught.value)


def test_a_network_failure_is_one_short_message():
    def boom(url, params):
        raise places.httpx.ConnectError("no route")

    serve(boom)
    with pytest.raises(places.PlacesError) as caught:
        asyncio.run(places.search_place("صيدلية"))
    assert "مش راضية ترد" in str(caught.value)


def test_a_short_query_is_refused_before_any_request():
    with pytest.raises(places.PlaceInputError):
        asyncio.run(places.search_place("ص"))
    assert FakeClient.calls == []


def test_both_maps_tools_are_registered_and_run(monkeypatch):
    from app.tools.registry import ToolRegistry, register_default_tools

    async def fake_search_place(query, near=None, limit=5):
        return {
            "query": query,
            "count": 1,
            "places": [{"name": "صيدلية العزبي", "lat": 30.0459, "lon": 31.2357,
                        "map_url": places.map_url(30.0459, 31.2357, "صيدلية العزبي")}],
            "summary": "- صيدلية العزبي",
        }

    async def fake_nearby_places(place, kind=None, radius_m=1200, limit=6):
        return {"anchor": {"name": place, "lat": 30.0, "lon": 31.0}, "count": 0, "places": [],
                "table": "مالقيتش حاجة قريبة."}

    monkeypatch.setattr(places, "search_place", fake_search_place)
    monkeypatch.setattr(places, "nearby_places", fake_nearby_places)

    registry = ToolRegistry()
    register_default_tools(registry)
    assert registry.get("find_place") is not None
    assert registry.get("compare_nearby") is not None
    assert {"find_place", "compare_nearby"} <= set(registry.names())
    assert any(schema["name"] == "find_place" for schema in registry.schemas())

    found = registry.execute("find_place", {"query": "صيدلية العزبي", "near": "وسط البلد"})
    assert found.status == "ok"
    assert found.data["places"][0]["map_url"].startswith("geo:")

    nearby = registry.execute("compare_nearby", {"place": "وسط البلد", "kind": "صيدلية"})
    assert nearby.status == "ok"
    assert nearby.data["table"]


def test_a_bad_query_is_reported_as_fatal_with_the_arabic_message(monkeypatch):
    from app.tools.registry import ToolRegistry, register_default_tools

    registry = ToolRegistry()
    register_default_tools(registry)
    result = registry.execute("find_place", {"query": "ص"})   # أقل من حرفين
    assert result.status == "retryable"
    assert "معامل غلط" in result.error


def test_a_service_error_from_the_module_is_retryable(monkeypatch):
    from app.tools.registry import ToolRegistry, register_default_tools

    async def refused(query, near=None, limit=5):
        raise places.PlacesError("خدمة الخرايط رفضت الطلبات دلوقتي (تجاوزنا حد الاستخدام). جرّب بعد شوية.")

    monkeypatch.setattr(places, "search_place", refused)
    registry = ToolRegistry()
    register_default_tools(registry)
    result = registry.execute("find_place", {"query": "صيدلية"})
    assert result.status == "retryable"
    assert "حد الاستخدام" in result.error


def test_an_area_inside_the_question_becomes_the_search_area():
    assert places.split_area("قهوة في وسط البلد") == ("قهوة", "وسط البلد")
    assert places.split_area("مطعم جنب ميدان التحرير") == ("مطعم", "ميدان التحرير")
    assert places.split_area("شارع فيصل") == ("شارع فيصل", None)
    assert places.split_area("صيدلية العزبي") == ("صيدلية العزبي", None)


def test_a_plain_search_is_biased_to_cairo_without_being_locked_to_it():
    serve(lambda url, params: FakeResponse(NOMINATIM_HIT))
    asyncio.run(places.search_place("وسط البلد"))
    params = FakeClient.calls[0]["params"]
    assert "viewbox" in params
    assert params["bounded"] == 0          # ترجيح لطيف، مش قصي


def test_an_extra_word_falls_back_to_the_first_two_words():
    def handler(url, params):
        return FakeResponse([] if params["q"] == "بنك مصر مدينة نصر" else NOMINATIM_HIT)

    serve(handler)
    data = asyncio.run(places.search_place("بنك مصر مدينة نصر"))
    assert data["count"] == 2
    assert [call["params"]["q"] for call in FakeClient.calls] == ["بنك مصر مدينة نصر", "بنك مصر"]


def test_nearby_without_a_kind_needs_a_name_not_just_coordinates():
    with pytest.raises(places.PlaceInputError):
        asyncio.run(places.nearby_places("30.0459,31.2357"))
    assert FakeClient.calls == []

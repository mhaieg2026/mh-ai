"""الأماكن والخرايط: يدوّر على مكان، يرجّع عنوانه وإحداثياته ولينك خريطة، ويقارن اللي حواليه.

المصدر كله OpenStreetMap، مجاني ومن غير أي مفتاح:

* Nominatim — البحث بالاسم والجيو-كودينج (اسم مكان ← إحداثيات).
* Overpass — الأماكن اللي حوالين نقطة (صيدليات، مطاعم، بنوك...) عشان المقارنة.

الاتنين ليهم حدود استخدام، والكود بيحترمها: طلب واحد كل ثانية على الأكثر،
وUser-Agent فيه اسم التطبيق زي ما سياسة Nominatim بتطلب، والنتيجة بتتخزن ساعة
فمافيش طلب متكرر لنفس الحاجة. الطلبات اللي بتفشل بترجع رسالة مصرية قصيرة
تتعرض زي ما هي، مش استثناء بيوقع التطبيق.
"""

from __future__ import annotations

import asyncio
import math
import re
import threading
import time
import urllib.parse
from typing import Any

import httpx

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
# Overpass له أكتر من نسخة عامة؛ لو الأولى وقعت التانية بتشتغل.
OVERPASS_URLS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)

# سياسة Nominatim: طلب واحد كل ثانية، وUser-Agent بيقول مين بيطلب.
UA = "MHAI/1.0 (+https://github.com/mhaieg2026/mh-ai)"
MIN_INTERVAL_S = 1.1
CACHE_TTL_S = 3600
MAX_CACHE = 128

MAX_RESULTS = 8
COORDINATE_ANCHOR = "النقطة اللي انت حددتها"
MAX_NEARBY = 12
MAX_RADIUS_M = 5000
MIN_RADIUS_M = 100
DEFAULT_RADIUS_M = 1200

POINT = re.compile(r"^\s*(-?\d{1,3}(?:\.\d+)?)\s*[, ]\s*(-?\d{1,3}(?:\.\d+)?)\s*$")

# التطبيق لمستخدم في القاهرة، وأسماء كتير زي «وسط البلد» موجودة في بلاد تانية
# وNominatim بيرجّعها الأول. فالترجيح هنا **لطيف مش قفل**: نتايج القاهرة بتتقدّم،
# وأي مكان بره مصر اسمه واضح (برج إيفل، فندق في دبي) لسه بيطلع الأول.
HOME = (30.0444, 31.2357)
HOME_BIAS_M = 80_000

# «قهوة في وسط البلد»: النوع الأول والمنطقة بعده، عشان البحث يدور في المكان الصح.
# الكلمات دي بشرط تكون كلمة لوحدها (مسافة قبلها وبعدها)، فـ«شارع فيصل» مش هتتقسم.
AREA_WORDS = ("قريب من", "جنب", "عند", "ناحية", "في")

# الكلمة اللي ممكن يقولها المستخدم ← الوسم في OpenStreetMap.
# الوسوم دي بس هي اللي بتتحوّل لاستعلام Overpass، فمفيش نص حر بيتحط في الاستعلام.
KINDS: dict[str, tuple[str, str]] = {
    "صيدلية": ("amenity", "pharmacy"),
    "صيدليات": ("amenity", "pharmacy"),
    "pharmacy": ("amenity", "pharmacy"),
    "مستشفى": ("amenity", "hospital"),
    "hospital": ("amenity", "hospital"),
    "عيادة": ("amenity", "clinic"),
    "clinic": ("amenity", "clinic"),
    "دكتور": ("amenity", "doctors"),
    "طبيب": ("amenity", "doctors"),
    "دكاترة": ("amenity", "doctors"),
    "مطعم": ("amenity", "restaurant"),
    "مطاعم": ("amenity", "restaurant"),
    "restaurant": ("amenity", "restaurant"),
    "كافيه": ("amenity", "cafe"),
    "قهوة": ("amenity", "cafe"),
    "cafe": ("amenity", "cafe"),
    "سوبر ماركت": ("shop", "supermarket"),
    "سوبرماركت": ("shop", "supermarket"),
    "supermarket": ("shop", "supermarket"),
    "بقالة": ("shop", "convenience"),
    "بنك": ("amenity", "bank"),
    "bank": ("amenity", "bank"),
    "صراف": ("amenity", "atm"),
    "atm": ("amenity", "atm"),
    "ماكينة فلوس": ("amenity", "atm"),
    "محطة بنزين": ("amenity", "fuel"),
    "بنزين": ("amenity", "fuel"),
    "fuel": ("amenity", "fuel"),
    "فندق": ("tourism", "hotel"),
    "hotel": ("tourism", "hotel"),
    "مدرسة": ("amenity", "school"),
    "school": ("amenity", "school"),
    "جامعة": ("amenity", "university"),
    "مسجد": ("amenity", "place_of_worship"),
    "كنيسة": ("amenity", "place_of_worship"),
    "جيم": ("leisure", "fitness_centre"),
    "gym": ("leisure", "fitness_centre"),
    "حديقة": ("leisure", "park"),
    "park": ("leisure", "park"),
    "مخبز": ("shop", "bakery"),
    "فرن": ("shop", "bakery"),
    "bakery": ("shop", "bakery"),
    "حلاق": ("shop", "hairdresser"),
    "كوافير": ("shop", "hairdresser"),
    "مغسلة": ("shop", "laundry"),
    "سوق": ("amenity", "marketplace"),
    "ميكانيكي": ("shop", "car_repair"),
    "قطع غيار": ("shop", "car_parts"),
}


class PlacesError(ValueError):
    """رسالة مصرية قصيرة، بتتعرض للمستخدم زي ما هي."""


class PlaceInputError(PlacesError):
    """الطلب نفسه ناقص أو غلط (مش مشكلة في الخدمة)."""


# ------------------------------------------------------------- rate + cache
_lock = threading.Lock()
_last_call = 0.0
_cache: dict[str, tuple[float, Any]] = {}


async def _throttle() -> None:
    """مسافة ثانية على الأقل بين أي طلبين، حتى لو الطلبات جت في نفس اللحظة."""
    global _last_call
    with _lock:
        now = time.monotonic()
        wait = max(0.0, MIN_INTERVAL_S - (now - _last_call))
        # الحجز بيحصل جوه القفل، فالطلب اللي بعده بيستنى دوره بدل ما يزاحمه.
        _last_call = now + wait
    if wait > 0:
        await asyncio.sleep(wait)


def _cache_key(url: str, params: dict | None, body: str | None) -> str:
    if params:
        flat = urllib.parse.urlencode(sorted((k, str(v)) for k, v in params.items()))
        return f"{url}?{flat}"
    return f"{url}#{body or ''}"


def _cache_get(key: str) -> Any | None:
    hit = _cache.get(key)
    if hit is None:
        return None
    expires, value = hit
    if expires < time.monotonic():
        _cache.pop(key, None)
        return None
    return value


def _cache_put(key: str, value: Any) -> None:
    if len(_cache) >= MAX_CACHE:
        oldest = min(_cache, key=lambda k: _cache[k][0])
        _cache.pop(oldest, None)
    _cache[key] = (time.monotonic() + CACHE_TTL_S, value)


def clear_cache() -> None:
    """للاختبارات: مفيش نتيجة قديمة بتتسرب من اختبار لاختبار."""
    _cache.clear()


async def _get_json(
    url: str,
    params: dict | None = None,
    *,
    body: str | None = None,
) -> Any:
    """طلب واحد لـOpenStreetMap، بحد الاستخدام وبكاش، ورسالة مصرية لو فشل."""
    key = _cache_key(url, params, body)
    cached = _cache_get(key)
    if cached is not None:
        return cached

    headers = {"User-Agent": UA, "Accept": "application/json", "Accept-Language": "ar,en"}
    try:
        async with httpx.AsyncClient(timeout=25, follow_redirects=True) as client:
            if body is None:
                await _throttle()
                response = await client.get(url, params=params, headers=headers)
            else:
                await _throttle()
                response = await client.post(url, content=body.encode("utf-8"), headers=headers)
    except httpx.HTTPError as exc:
        raise PlacesError("خدمة الخرايط مش راضية ترد دلوقتي. جرّب تاني بعد شوية.") from exc

    if response.status_code in (403, 429):
        raise PlacesError("خدمة الخرايط رفضت الطلبات دلوقتي (تجاوزنا حد الاستخدام). جرّب بعد شوية.")
    if response.status_code != 200:
        raise PlacesError(f"خدمة الخرايط رجّعت خطأ ({response.status_code}). جرّب تاني بعد شوية.")
    try:
        data = response.json()
    except ValueError as exc:
        raise PlacesError("رد خدمة الخرايط مش مفهوم.") from exc
    _cache_put(key, data)
    return data


# ------------------------------------------------------------------ geometry
def point_of(text: str | None) -> tuple[float, float] | None:
    """«30.05,31.24» ← إحداثيات. أي حاجة تانية ← None (يعني اسم مكان)."""
    match = POINT.match(text or "")
    if not match:
        return None
    lat, lon = float(match.group(1)), float(match.group(2))
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return lat, lon


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> int:
    """المسافة بين نقطتين بالمتر (خط مستقيم على سطح الأرض)."""
    radius = 6_371_000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = phi2 - phi1
    d_lambda = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return int(round(2 * radius * math.asin(math.sqrt(min(1.0, a)))))


def _fmt_distance(meters: int) -> str:
    if meters < 1000:
        return f"{meters} متر"
    return f"{meters / 1000:.1f} كم".replace(".0 كم", " كم")


# --------------------------------------------------------------------- links
def map_url(lat: float, lon: float, name: str = "") -> str:
    """لينك بيفتح تطبيق الخرايط اللي على الجهاز (Google Maps / Apple Maps / أي تطبيق)."""
    label = urllib.parse.quote(f"{lat},{lon}" + (f" ({name})" if name else ""), safe="")
    return f"geo:{lat},{lon}?q={label}"


def web_map_url(lat: float, lon: float) -> str:
    """لينك خريطة بيفتح في أي متصفح، للكمبيوتر ولللي معندوش تطبيق خرايط."""
    return f"https://www.google.com/maps/search/?api=1&query={lat},{lon}"


def osm_url(lat: float, lon: float) -> str:
    return f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=17/{lat}/{lon}"


def _links(lat: float, lon: float, name: str) -> dict[str, str]:
    return {
        "map_url": map_url(lat, lon, name),
        "web_map_url": web_map_url(lat, lon),
        "osm_url": osm_url(lat, lon),
    }


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _place_of(item: dict) -> dict | None:
    """عنصر Nominatim ← مكان فيه اللي المستخدم محتاجه: الاسم، العنوان، الإحداثيات، اللينك."""
    lat, lon = _num(item.get("lat")), _num(item.get("lon"))
    if lat is None or lon is None:
        return None
    display = (item.get("display_name") or "").strip()
    name = (item.get("name") or "").strip()
    if not name:
        # أول جزء من العنوان هو الاسم في أغلب نتايج Nominatim.
        name = display.split(",")[0].strip()
    if not name and not display:
        return None
    address = item.get("address") or {}
    place: dict[str, Any] = {
        "name": name or display,
        "address": display,
        "lat": round(lat, 6),
        "lon": round(lon, 6),
        "category": item.get("class") or item.get("category") or "",
        "type": item.get("type") or "",
    }
    city = (
        address.get("city")
        or address.get("town")
        or address.get("village")
        or address.get("state")
        or address.get("county")
    )
    if city:
        place["city"] = city
    if item.get("osm_type") and item.get("osm_id"):
        place["osm"] = f"{item['osm_type']}/{item['osm_id']}"
    place.update(_links(place["lat"], place["lon"], place["name"]))
    return place


# ------------------------------------------------------------------ nominatim
def _viewbox(lat: float, lon: float, meters: int) -> str:
    """مستطيل حوالين نقطة، للنوميناتيم (يسار، فوق، يمين، تحت)."""
    d_lat = meters / 111_320
    d_lon = meters / (111_320 * max(0.2, math.cos(math.radians(lat))))
    return f"{lon - d_lon},{lat + d_lat},{lon + d_lon},{lat - d_lat}"


async def geocode(text: str, limit: int = 1) -> list[dict]:
    """اسم مكان ← إحداثياته، من Nominatim."""
    clean = (text or "").strip()
    if len(clean) < 2:
        raise PlaceInputError("اكتب اسم المكان اللي عايز تحدده.")
    params = {
        "q": clean,
        "format": "jsonv2",
        "addressdetails": 1,
        "limit": max(1, min(MAX_RESULTS, limit)),
        "accept-language": "ar,en",
        "viewbox": _viewbox(HOME[0], HOME[1], HOME_BIAS_M),
        "bounded": 0,
    }
    data = await _get_json(NOMINATIM_URL, params)
    if not isinstance(data, list):
        raise PlacesError("رد خدمة الخرايط مش مفهوم.")
    return [place for place in (_place_of(item) for item in data if isinstance(item, dict)) if place]


async def _anchor(text: str) -> dict:
    """النقطة اللي هيدور حواليها: إحداثيات جاهزة، أو اسم بيتحوّل لإحداثيات."""
    coords = point_of(text)
    if coords:
        lat, lon = coords
        return {"name": COORDINATE_ANCHOR, "address": f"{lat}, {lon}", "lat": lat, "lon": lon}
    found = await geocode(text, limit=1)
    if not found:
        raise PlacesError(f"مالقيتش المكان «{(text or '').strip()}» على الخريطة. اكتبه بطريقة تانية.")
    return found[0]


def split_area(text: str) -> tuple[str, str | None]:
    """«قهوة في وسط البلد» ← («قهوة»، «وسط البلد»). من غير كلمة منطقة ← زي ما هي."""
    for word in AREA_WORDS:
        marker = f" {word} "
        at = text.find(marker)
        if at > 0:
            head = text[:at].strip()
            tail = text[at + len(marker):].strip()
            if len(head) >= 2 and len(tail) >= 2:
                return head, tail
    return text, None


def _query_variants(text: str) -> list[str]:
    """النوميناتيم دقيق في الكلام الزيادة: «بنك مصر مدينة نصر» مش بيلاقي حاجة.

    فلو البحث الأول رجع فاضي، بنعيد بأول كلمتين بس، بدل ما نقول «مالقيتش» على
    مكان موجود.
    """
    words = text.split()
    if len(words) > 2:
        shorter = " ".join(words[:2])
        if shorter != text:
            return [text, shorter]
    return [text]


async def _search_nominatim(
    text: str,
    limit: int,
    around: dict | None,
    *,
    bounded: bool,
    box_m: int = 20_000,
) -> list[dict]:
    params: dict[str, Any] = {
        "q": text,
        "format": "jsonv2",
        "addressdetails": 1,
        "limit": limit,
        "accept-language": "ar,en",
    }
    if around:
        params["viewbox"] = _viewbox(around["lat"], around["lon"], box_m)
        # bounded=1 معناها «جوه المنطقة دي بس»، و0 معناها «قرّب منها بس».
        params["bounded"] = 1 if bounded else 0
    else:
        params["viewbox"] = _viewbox(HOME[0], HOME[1], HOME_BIAS_M)
        params["bounded"] = 0
    data = await _get_json(NOMINATIM_URL, params)
    if not isinstance(data, list):
        raise PlacesError("رد خدمة الخرايط مش مفهوم.")
    return [place for place in (_place_of(item) for item in data if isinstance(item, dict)) if place]


async def search_place(query: str, near: str | None = None, limit: int = 5) -> dict:
    """دوّر على مكان بالاسم، وارجع عنوانه وإحداثياته ولينك خريطة بيفتح في التطبيق.

    لو اتدى `near`، النتايج بتترجّح للأماكن القريبة منه (اسم مكان أو «lat,lon»).
    ولو الاسم نفسه فيه منطقة («قهوة في وسط البلد»)، المنطقة بتتفصل وتبقى هي
    اللي البحث بيتقيّد بيها، والنتايج بتترتب بالمسافة منها.
    """
    text = (query or "").strip()
    if len(text) < 2:
        raise PlaceInputError("اكتب اسم المكان اللي بتدوّر عليه.")
    limit = max(1, min(MAX_RESULTS, int(limit or 5)))

    area: str | None = None
    if not (near and near.strip()):
        text, area = split_area(text)
    around: dict | None = None
    if near and near.strip():
        around = await _anchor(near)
    elif area:
        around = await _anchor(area)

    places: list[dict] = []
    # منطقة مسمّاة في السؤال معناها حي أو ميدان: صندوق ١٠ كم حوالينها كفاية،
    # و«قرّب من» بتاخد صندوق أوسع لأنها ترجيح مش قص.
    box = 10_000 if area else 20_000
    for candidate in _query_variants(text):
        places = await _search_nominatim(candidate, limit, around, bounded=area is not None, box_m=box)
        if places:
            break
    if not places and around and text.split():
        # آخر محاولة: أول كلمة بس جوه المنطقة، عشان نوع المكان («قهوة») يلاقي حاجة.
        places = await _search_nominatim(text.split()[0], limit, around, bounded=True, box_m=5_000)
    if around:
        # الترتيب بالمسافة من النقطة اللي حددها المستخدم، مش بالأهمية.
        for place in places:
            place["distance_m"] = distance_m(around["lat"], around["lon"], place["lat"], place["lon"])
            place["distance"] = _fmt_distance(place["distance_m"])
        places.sort(key=lambda place: place["distance_m"])

    lines = []
    for place in places:
        where = place["address"] or place.get("city") or ""
        lines.append(f"- {place['name']}: {where}\n  {place['map_url']}")
    summary = "\n".join(lines) if lines else f"مالقيتش مكان اسمه «{text}». جرّب تكتب الاسم أوضح أو تحدد منطقة."

    return {
        "query": text,
        "area": area,
        "near": around,
        "count": len(places),
        "places": places,
        "summary": summary,
        "source": "OpenStreetMap / Nominatim",
        "note": "map_url بيفتح تطبيق الخرايط على الموبايل، وweb_map_url بيفتح في أي متصفح.",
    }


# ------------------------------------------------------------------- overpass
def _kind_of(text: str | None) -> tuple[str, str] | None:
    """الكلمة اللي المستخدم قالها ← وسم OpenStreetMap، لو معروفة."""
    if not text:
        return None
    word = text.strip().lower()
    return KINDS.get(word)


def _overpass_query(tag: tuple[str, str], lat: float, lon: float, radius_m: int, limit: int) -> str:
    key, value = tag
    return (
        "[out:json][timeout:25];\n"
        "(\n"
        f'  node["{key}"="{value}"](around:{radius_m},{lat},{lon});\n'
        f'  way["{key}"="{value}"](around:{radius_m},{lat},{lon});\n'
        ");\n"
        f"out center {max(10, limit * 4)};"
    )


def _address_of(tags: dict) -> str:
    parts = [
        tags.get("addr:street"),
        tags.get("addr:housenumber"),
        tags.get("addr:suburb") or tags.get("addr:neighbourhood"),
        tags.get("addr:city"),
    ]
    return "، ".join(part for part in parts if part)


def _element_place(element: dict) -> dict | None:
    tags = element.get("tags") or {}
    lat = _num(element.get("lat")) or _num((element.get("center") or {}).get("lat"))
    lon = _num(element.get("lon")) or _num((element.get("center") or {}).get("lon"))
    if lat is None or lon is None:
        return None
    name = (tags.get("name:ar") or tags.get("name") or tags.get("brand") or "").strip()
    if not name:
        # مكان من غير اسم مش مفيد في مقارنة، ومش هينفع المستخدم يروح له.
        return None
    place: dict[str, Any] = {
        "name": name,
        "address": _address_of(tags),
        "lat": round(lat, 6),
        "lon": round(lon, 6),
        "category": tags.get("amenity") or tags.get("shop") or tags.get("tourism") or tags.get("leisure") or "",
        "type": "",
    }
    if tags.get("opening_hours"):
        place["opening_hours"] = tags["opening_hours"][:80]
    if tags.get("phone"):
        place["phone"] = tags["phone"][:40]
    place.update(_links(place["lat"], place["lon"], place["name"]))
    return place


async def _overpass(tag: tuple[str, str], lat: float, lon: float, radius_m: int, limit: int) -> list[dict]:
    query = _overpass_query(tag, lat, lon, radius_m, limit)
    last_error: PlacesError | None = None
    for url in OVERPASS_URLS:
        try:
            data = await _get_json(url, body=query)
        except PlacesError as error:
            last_error = error
            continue
        elements = (data or {}).get("elements") if isinstance(data, dict) else None
        if not isinstance(elements, list):
            last_error = PlacesError("رد خدمة الأماكن القريبة مش مفهوم.")
            continue
        return [place for place in (_element_place(item) for item in elements) if place]
    raise last_error or PlacesError("خدمة الأماكن القريبة مش راضية ترد دلوقتي.")


async def _nominatim_nearby(kind: str, lat: float, lon: float, radius_m: int, limit: int) -> list[dict]:
    """لو النوع مش معروف لـOverpass: بحث نصي مقيّد بالمستطيل اللي حوالين المكان."""
    params = {
        "q": kind,
        "format": "jsonv2",
        "addressdetails": 1,
        "limit": max(1, min(MAX_NEARBY, limit)),
        "bounded": 1,
        "viewbox": _viewbox(lat, lon, radius_m),
        "accept-language": "ar,en",
    }
    data = await _get_json(NOMINATIM_URL, params)
    if not isinstance(data, list):
        raise PlacesError("رد خدمة الخرايط مش مفهوم.")
    return [place for place in (_place_of(item) for item in data if isinstance(item, dict)) if place]


async def nearby_places(
    place: str,
    kind: str | None = None,
    radius_m: int = DEFAULT_RADIUS_M,
    limit: int = 6,
) -> dict:
    """الأماكن اللي حوالين مكان معيّن، مرتّبة بالمسافة، عشان تتقارن.

    `place` اسم مكان أو «lat,lon». `kind` نوع المكان (صيدلية، مطعم، بنك...) —
    لو مش معروف للنوع ده، البحث بيتحوّل لبحث نصي مقيّد بنفس الدايرة.
    """
    anchor = await _anchor(place)
    radius_m = max(MIN_RADIUS_M, min(MAX_RADIUS_M, int(radius_m or DEFAULT_RADIUS_M)))
    limit = max(1, min(MAX_NEARBY, int(limit or 6)))
    wanted = (kind or "").strip()
    if not wanted and anchor["name"] == COORDINATE_ANCHOR:
        # «الأماكن اللي حوالين 30.04,31.23» من غير نوع = كل حاجة في الدنيا.
        raise PlaceInputError("حدد نوع المكان اللي بتدوّر عليه (صيدلية، مطعم، بنك...) أو اسم المكان.")

    if wanted:
        tag = _kind_of(wanted)
        if tag:
            found = await _overpass(tag, anchor["lat"], anchor["lon"], radius_m, limit)
        else:
            found = await _nominatim_nearby(wanted, anchor["lat"], anchor["lon"], radius_m, limit)
    else:
        # من غير نوع: كل اللي حوالين المكان اللي اسمه زي اسمه (فروع، محطات...).
        found = await _nominatim_nearby(anchor["name"], anchor["lat"], anchor["lon"], radius_m, limit)

    for item in found:
        item["distance_m"] = distance_m(anchor["lat"], anchor["lon"], item["lat"], item["lon"])
        item["distance"] = _fmt_distance(item["distance_m"])
    found.sort(key=lambda item: item["distance_m"])
    found = found[:limit]

    title = wanted or "أماكن"
    lines = [f"- {item['name']} — {item['distance']}" + (f" — {item['address']}" if item["address"] else "")
             + f"\n  {item['map_url']}" for item in found]
    table = "\n".join(lines)
    if not found:
        table = (
            f"مالقيتش {title} جوه {_fmt_distance(radius_m)} من {anchor['name']}. "
            "جرّب توسّع المسافة أو تغيّر المكان."
        )

    return {
        "anchor": anchor,
        "kind": wanted,
        "radius_m": radius_m,
        "count": len(found),
        "places": found,
        "nearest": found[0] if found else None,
        "table": table,
        "source": "OpenStreetMap",
    }

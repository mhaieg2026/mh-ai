"""Tool specs, the tool registry and the default tool set.

Every tool has a name, a Pydantic parameter model (extra="forbid"), a timeout,
a quota kind, and an adapter that returns a uniform `ToolResult`. The registry
never raises: every failure is a status the agent loop can reason about.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import importlib
import inspect
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError

Status = Literal["ok", "retryable", "fatal", "unknown"]

_CAIRO = ZoneInfo("Africa/Cairo")


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _size(value: Any) -> int:
    return len(_dumps(value).encode("utf-8", "replace"))


@dataclass
class ToolResult:
    """Outcome of one tool execution. `bytes` is the size of what was produced."""

    status: Status
    data: dict = field(default_factory=dict)
    bytes: int = 0
    provider: str | None = None
    error: str | None = None

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "data": self.data,
            "bytes": self.bytes,
            "provider": self.provider,
            "error": self.error,
        }

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def ok(data: dict | None = None, *, bytes_: int = 0, provider: str | None = None) -> ToolResult:
    return ToolResult("ok", data or {}, bytes_, provider, None)


def retryable(error: str, *, data: dict | None = None, provider: str | None = None) -> ToolResult:
    return ToolResult("retryable", data or {}, 0, provider, error)


def fatal(error: str, *, data: dict | None = None, provider: str | None = None) -> ToolResult:
    return ToolResult("fatal", data or {}, 0, provider, error)


def unknown(error: str, *, data: dict | None = None, provider: str | None = None) -> ToolResult:
    return ToolResult("unknown", data or {}, 0, provider, error)


def _shrink(value: Any, str_cap: int, list_cap: int) -> Any:
    if isinstance(value, str):
        return value[:str_cap]
    if isinstance(value, list):
        return [_shrink(item, str_cap, list_cap) for item in value[:list_cap]]
    if isinstance(value, dict):
        return {k: _shrink(v, str_cap, list_cap) for k, v in value.items()}
    return value


def truncate_result(result: ToolResult, max_bytes: int) -> ToolResult:
    """Return a copy whose serialized form fits in `max_bytes`.

    Truncated results carry data["truncated"] and data["bytes"] (original size).
    Short values such as URLs survive because long strings are cut first.
    """
    original = _size(result.to_dict())
    if original <= max_bytes:
        return result

    data = result.data if isinstance(result.data, dict) else {"value": result.data}
    error = (result.error or "")[:500] or None
    str_cap, list_cap = max_bytes, 64
    while str_cap > 0:
        str_cap //= 2
        list_cap = max(1, list_cap // 2)
        candidate = ToolResult(
            result.status,
            {**_shrink(data, str_cap, list_cap), "truncated": True, "bytes": original},
            result.bytes,
            result.provider,
            error,
        )
        if _size(candidate.to_dict()) <= max_bytes:
            return candidate

    trimmed = ToolResult(result.status, {"truncated": True, "bytes": original}, result.bytes, None, None)
    if _size(trimmed.to_dict()) > max_bytes:
        return ToolResult(result.status, {}, 0, None, None)
    return trimmed


@dataclass
class ToolSpec:
    """Static description of one tool."""

    name: str
    description: str
    params_model: type[BaseModel]
    sensitive: bool
    timeout_s: float
    quota_kind: str | None
    idempotent: bool
    max_bytes: int = 20000
    verify: Callable[[ToolResult], bool] | None = None
    adapter: Callable[[dict], ToolResult] | None = None
    # False when the tool exists in the contract but cannot run on this server
    # yet (sending is closed in phase 1). The loop refuses it up front instead of
    # asking the user to approve something that cannot happen.
    available: bool = True


class ToolRegistry:
    """Holds tool specs and executes them safely."""

    def __init__(self, quota_spender: Callable[[str], None] | None = None) -> None:
        self._specs: dict[str, ToolSpec] = {}
        # Injected by the caller and backed by auth.spend_quota, so the daily
        # ceilings stay in one place instead of a second counter here.
        self.quota_spender = quota_spender

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._specs:
            raise ValueError(f"duplicate tool: {spec.name}")
        self._specs[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._specs.get(name)

    def names(self) -> list[str]:
        return list(self._specs)

    def schemas(self) -> list[dict]:
        """OpenAI-style function schemas for every registered tool."""
        out: list[dict] = []
        for spec in self._specs.values():
            out.append(
                {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": spec.params_model.model_json_schema(),
                }
            )
        return out

    def validate(self, name: str, args: dict) -> tuple[dict | None, ToolResult | None]:
        """Return (clean_args, None) or (None, failure_result)."""
        spec = self.get(name)
        if spec is None:
            return None, fatal(f"الأداة «{name}» مش موجودة", data={"tool": name})
        try:
            model = spec.params_model(**(args or {}))
        except ValidationError as exc:
            first = exc.errors()[0]
            where = ".".join(str(p) for p in first.get("loc", ())) or "المعاملات"
            return None, retryable(
                f"معامل غلط في «{name}»: {where} — {first.get('msg', '')}",
                data={"tool": name, "field": where},
            )
        return model.model_dump(), None

    def execute(self, name: str, args: dict, *, timeout_s: float | None = None) -> ToolResult:
        """Validate, run and truncate. Never raises."""
        spec = self.get(name)
        if spec is None:
            return fatal(f"الأداة «{name}» مش موجودة", data={"tool": name})

        clean, failure = self.validate(name, args)
        if failure is not None:
            return failure
        if spec.adapter is None:
            return fatal(f"الأداة «{name}» مش متظبطة", data={"tool": name})

        if spec.quota_kind and self.quota_spender is not None:
            try:
                self.quota_spender(spec.quota_kind)
            except Exception as exc:  # noqa: BLE001 - a spent quota is a clear failure
                return fatal(
                    str(exc) or "وصلت لحد الاستخدام النهاردة. جرّب تاني بكرة.",
                    data={"tool": name, "quota": spec.quota_kind},
                )

        budget = float(timeout_s if timeout_s is not None else spec.timeout_s)
        try:
            result = self._run_with_timeout(spec, clean or {}, budget)
        except TimeoutError:
            result = retryable(
                f"«{name}» خدت وقت أطول من {budget:.0f} ثانية",
                data={"tool": name, "timeout_s": budget},
            )
        except ValueError as exc:
            result = fatal(f"«{name}» اترفضت: {exc}", data={"tool": name})
        except Exception as exc:  # noqa: BLE001 - the registry never propagates
            result = retryable(
                f"«{name}» حصل فيها خطأ غير متوقع",
                data={"tool": name, "type": type(exc).__name__},
            )
        return truncate_result(result, spec.max_bytes)

    @staticmethod
    def _run_with_timeout(spec: ToolSpec, args: dict, budget: float) -> ToolResult:
        def call() -> ToolResult:
            value = spec.adapter(args)  # type: ignore[misc]
            if inspect.isawaitable(value):
                value = asyncio.run(value)      # safe: this runs in a worker thread
            return value if isinstance(value, ToolResult) else _coerce(value)

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(call)
            try:
                return future.result(timeout=budget)
            except concurrent.futures.TimeoutError as exc:
                raise TimeoutError(str(exc)) from exc


# --------------------------------------------------------------------- params
class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchWebParams(_Params):
    query: str = Field(min_length=1)
    limit: int = Field(default=5, ge=1, le=10)


class OpenPageParams(_Params):
    url: str = Field(min_length=3)
    max_chars: int = Field(default=6000, ge=400, le=6000)


class ComparePagesParams(_Params):
    urls: list[str] = Field(min_length=2, max_length=5)
    focus: str | None = Field(default=None, max_length=80)


class FillFormParams(_Params):
    url: str = Field(min_length=3)
    values: dict[str, str] = Field(default_factory=dict)


class ReadFileParams(_Params):
    file_id: str
    mode: Literal["text", "summary", "translate"] = "text"
    target_lang: str = "en"


class MakeImageParams(_Params):
    prompt: str = Field(min_length=1)
    style: Literal["ai", "real"] = "ai"


class SpeakParams(_Params):
    text: str = Field(min_length=1, max_length=1200)


class MakeVideoParams(_Params):
    topic: str = Field(min_length=1)
    seconds: int = Field(default=30, ge=5, le=60)


class NowParams(_Params):
    pass


class FindPlaceParams(_Params):
    query: str = Field(min_length=2, max_length=200)
    near: str | None = Field(default=None, max_length=200)
    limit: int = Field(default=5, ge=1, le=8)


class CompareNearbyParams(_Params):
    place: str = Field(min_length=2, max_length=200)
    kind: str | None = Field(default=None, max_length=60)
    radius_m: int = Field(default=1200, ge=100, le=5000)
    limit: int = Field(default=6, ge=1, le=12)


class SendMessageParams(_Params):
    channel: Literal["whatsapp", "email"]
    to: str = Field(min_length=1)
    body: str = Field(min_length=1)


# ------------------------------------------------------------------- verifies
def verify_search_web(result: ToolResult) -> bool:
    items = result.data.get("results")
    return isinstance(items, list) and any(
        isinstance(i, dict) and isinstance(i.get("url"), str) and i["url"].strip() for i in items
    )


def verify_open_page(result: ToolResult) -> bool:
    text = str(result.data.get("text") or "")
    return len(text) >= 120 and bool(result.data.get("url"))


def verify_compare_pages(result: ToolResult) -> bool:
    return int(result.data.get("count") or 0) >= 2 and bool(result.data.get("table"))


def verify_fill_form(result: ToolResult) -> bool:
    # A page with no form is a real answer, and a preview is never a submit.
    return bool(result.data.get("preview")) and result.data.get("will_submit") is False


def verify_read_file(result: ToolResult) -> bool:
    return len(str(result.data.get("text") or "")) >= 40


def verify_make_image(result: ToolResult) -> bool:
    ctype = str(result.data.get("content_type") or "")
    return result.bytes > 1000 and ctype.startswith("image/")


def verify_speak(result: ToolResult) -> bool:
    return result.bytes > 2000


def verify_make_video(result: ToolResult) -> bool:
    return bool(result.data.get("job_id")) and result.data.get("status") == "rendering"


def verify_now(result: ToolResult) -> bool:
    return result.status == "ok"


def verify_send_message(result: ToolResult) -> bool:
    return False


def verify_find_place(result: ToolResult) -> bool:
    # A place with a map link is the answer. «مفيش مكان بالاسم ده» is also an
    # answer: the search ran and nothing matched, and repeating it spends the
    # quota for the same empty page.
    places = result.data.get("places")
    if not isinstance(places, list):
        return False
    if not places:
        return "count" in result.data
    return any(
        isinstance(place, dict) and place.get("map_url") and place.get("lat") is not None
        for place in places
    )


def verify_compare_nearby(result: ToolResult) -> bool:
    # Same rule: an anchor and a table (even one saying nothing is nearby) mean
    # the comparison ran. A missing anchor is a real failure.
    return bool(result.data.get("anchor")) and bool(result.data.get("table"))


# ------------------------------------------------------------------- adapters
def _lazy(module: str, func: str) -> Callable[[dict], ToolResult]:
    """Build an adapter that imports the real module only when the tool runs."""

    def adapter(args: dict) -> Any:
        try:
            mod = importlib.import_module(module)
            target = getattr(mod, func)
        except Exception:  # noqa: BLE001 - missing module is a config error, not a crash
            return fatal("الأداة دي مش متظبطة على السيرفر دلوقتي")
        # The real function may be async: hand the coroutine back and let the
        # registry run it inside its worker thread. Calling asyncio.run here
        # would break the moment an adapter is invoked from a running loop.
        return target(**args)

    return adapter


def _places_adapter(func_name: str) -> Callable[[dict], ToolResult]:
    """The maps tools talk to OpenStreetMap, so their Arabic errors are kept.

    A bad query (nothing to search for) is fatal; a service that did not answer
    is retryable. Either way the message is the one app.places wrote, not a
    generic «خطأ غير متوقع».
    """

    def adapter(args: dict) -> ToolResult:
        try:
            mod = importlib.import_module("app.places")
            target = getattr(mod, func_name)
        except Exception:  # noqa: BLE001 - missing module is a config error, not a crash
            return fatal("أداة الأماكن مش متظبطة على السيرفر دلوقتي")
        try:
            value = target(**args)
            if inspect.isawaitable(value):
                value = asyncio.run(value)   # safe: this runs in a worker thread
        except getattr(mod, "PlaceInputError", ValueError) as exc:
            return fatal(str(exc) or "الطلب ناقص.", provider="openstreetmap")
        except ValueError as exc:            # PlacesError
            return retryable(
                str(exc) or "خدمة الخرايط مش راضية ترد دلوقتي. جرّب تاني بعد شوية.",
                provider="openstreetmap",
            )
        except Exception:  # noqa: BLE001 - the registry never propagates
            return retryable(
                "خدمة الخرايط مش راضية ترد دلوقتي. جرّب تاني بعد شوية.", provider="openstreetmap"
            )
        return _coerce(value)

    return adapter


def _coerce(value: Any) -> ToolResult:
    """Normalise whatever the existing modules return into a ToolResult.

    The modules the app already uses return tuples, not dicts:
    images.make_image -> (bytes, content_type, provider, source)
    voice.synthesize  -> (bytes, voice_name, mime_type)
    files.extract_text -> (text, kind)
    Each shape is mapped explicitly; a tuple that falls through would end up as
    bytes inside a dict and break JSON serialisation when the step is saved.
    """
    if isinstance(value, ToolResult):
        return value
    if isinstance(value, dict):
        return ok(value, bytes_=_size(value))
    if isinstance(value, (bytes, bytearray)):
        return ok({"bytes": len(value)}, bytes_=len(value))
    if isinstance(value, tuple):
        return _coerce_tuple(value)
    return ok({"value": value}, bytes_=_size(value))


def _coerce_tuple(value: tuple) -> ToolResult:
    """Map the two real tuple shapes to named fields."""
    items = list(value)
    # (blob, string, string, string) — an image or a recording.
    if len(items) >= 2 and isinstance(items[0], (bytes, bytearray)) and isinstance(items[1], str):
        blob = bytes(items[0])
        strings = [item for item in items[1:] if isinstance(item, str)]
        mime = next((item for item in strings if "/" in item), "")
        others = [item for item in strings if item != mime]
        data: dict[str, Any] = {"bytes": len(blob)}
        if mime:
            data["content_type"] = mime
        provider = None
        if others:
            if mime.startswith("audio/"):
                data["voice"] = others[0]
            else:
                provider = others[0]
                data["provider"] = provider
        if len(others) > 1:
            data["source_url"] = others[1]
        return ok(data, bytes_=len(blob), provider=provider)
    # (text, kind) — extracted file text.
    if items and isinstance(items[0], str):
        text = items[0]
        kind = items[1] if len(items) > 1 and isinstance(items[1], str) else None
        data = {"text": text}
        if kind:
            data["kind"] = kind
        return ok(data, bytes_=len(text.encode("utf-8")))
    return ok({"value": [str(item) for item in items]}, bytes_=_size(value))


def _now_adapter(_args: dict) -> ToolResult:
    now = datetime.now(_CAIRO)
    return ok(
        {"iso": now.isoformat(timespec="seconds"), "date": now.date().isoformat(), "tz": "Africa/Cairo"}
    )


def _send_adapter(_args: dict) -> ToolResult:
    return fatal("الإرسال مش متظبط على السيرفر")


def _read_file_adapter(resolver: Callable[[str], tuple[bytes, str, str]] | None):
    """read_file works on bytes supplied with the request, never on disk."""

    def adapter(args: dict) -> ToolResult:
        if resolver is None:
            return fatal("قراءة الملفات محتاجة الملف يتبعت مع الطلب")
        try:
            data, name, ctype = resolver(args["file_id"])
        except KeyError:
            return fatal("الملف المطلوب مش موجود في الطلب")
        try:
            mod = importlib.import_module("app.files")
            extract = getattr(mod, "extract_text")
        except Exception:  # noqa: BLE001
            return fatal("قراءة الملفات مش متظبطة على السيرفر دلوقتي")
        value = extract(data, name, ctype)
        if inspect.isawaitable(value):
            value = asyncio.run(value)
        # files.extract_text returns (text, kind).
        if isinstance(value, tuple):
            text = str(value[0] or "")
        elif isinstance(value, dict):
            text = str(value.get("text") or "")
        else:
            text = str(value or "")
        if len(text) < 40:
            return retryable("الملف اتقرا بس النص اللي طلع قليل جدًا")
        return ok({"text": text, "name": name}, bytes_=len(text.encode("utf-8")))

    return adapter


def register_default_tools(
    registry: ToolRegistry,
    *,
    file_resolver: Callable[[str], tuple[bytes, str, str]] | None = None,
) -> None:
    """Register the Phase-1 tools on `registry`."""
    rows: list[tuple[str, str, type[BaseModel], bool, float, str | None, bool,
                     Callable[[ToolResult], bool], Callable[[dict], ToolResult]]] = [
        ("search_web", "دوّر على النت وهات نتايج بلينكاتها", SearchWebParams, False, 20,
         "search", True, verify_search_web, _lazy("app.search", "web_search")),
        ("open_page", "افتح لينك على النت واقرا الصفحة نفسها: نصها وأسعارها ولينكاتها",
         OpenPageParams, False, 40, "search", True, verify_open_page,
         _lazy("app.webact", "open_page")),
        ("compare_pages", "افتح أكتر من لينك وقارنهم: العنوان والأسعار وأهم سطر في كل صفحة",
         ComparePagesParams, False, 60, "search", True, verify_compare_pages,
         _lazy("app.webfill", "compare_pages")),
        ("fill_form", "اقرا فورم الصفحة واملأه في معاينة (مفيش إرسال): اعرض اللي هيتكتب على محمد",
         FillFormParams, False, 45, "search", True, verify_fill_form,
         _lazy("app.webfill", "fill_form")),
        ("read_file", "اقرا ملف المستخدم أو لخصه أو ترجمه", ReadFileParams, False, 90,
         "file", True, verify_read_file, _read_file_adapter(file_resolver)),
        ("make_image", "اعمل صورة من وصف", MakeImageParams, False, 60,
         "image", True, verify_make_image, _lazy("app.images", "make_image")),
        ("speak", "حوّل النص لصوت", SpeakParams, False, 60,
         "tts", True, verify_speak, _lazy("app.voice", "synthesize")),
        ("make_video", "ابدأ تجهيز فيديو عن موضوع", MakeVideoParams, False, 300,
         "video", False, verify_make_video, _lazy("app.video", "produce_video")),
        ("now", "هات الوقت والتاريخ دلوقتي في القاهرة", NowParams, False, 2,
         None, True, verify_now, _now_adapter),
        ("find_place", "دوّر على مكان على الخريطة: عنوانه وإحداثياته ولينك خريطة يفتح في التطبيق",
         FindPlaceParams, False, 30, "search", True, verify_find_place,
         _places_adapter("search_place")),
        ("compare_nearby", "هات الأماكن اللي حوالين مكان (صيدلية، مطعم، بنك...) وقارنهم بالمسافة والعنوان",
         CompareNearbyParams, False, 60, "search", True, verify_compare_nearby,
         _places_adapter("nearby_places")),
        ("send_message", "ابعت رسالة واتساب أو إيميل (محتاجة موافقة)", SendMessageParams, True, 30,
         "send", False, verify_send_message, _send_adapter),
    ]
    # Sending stays closed in phase 1: the adapter answers "not configured", and
    # the loop refuses the call before it ever reaches an approval.
    unavailable = {"send_message"}
    for name, desc, params, sensitive, timeout, quota, idem, verify, adapter in rows:
        registry.register(
            ToolSpec(
                name=name,
                description=desc,
                params_model=params,
                sensitive=sensitive,
                timeout_s=timeout,
                quota_kind=quota,
                idempotent=idem,
                verify=verify,
                adapter=adapter,
                available=name not in unavailable,
            )
        )

"""AI provider layer for MH AI.

Every provider is described once in PROVIDERS below. The rest of the app only
calls generate_reply(); to switch provider you change AI_PROVIDER in .env
(or AI_FALLBACK_PROVIDERS for the chain used when the first one fails).

Providers
---------
gemini        Google AI Studio (free tier). Free-tier limits per project:
              Gemini 3.x Flash 5 RPM / 20 requests a day; Flash-Lite 15 RPM / 500 a day.
groq          OpenAI-compatible, very fast, open-weight models.
openrouter    OpenAI-compatible gateway, free models (":free") 20 RPM,
              50 requests a day (1,000 a day after a one-off $10 credit purchase).
mistral       OpenAI-compatible.
pollinations  Keyless free text API (anonymous tier: 1 reply / 45s). Last resort.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from .config import settings
from .prompts import SYSTEM_PROMPT, lean_or_full

log = logging.getLogger("mh_ai.ai")

CAIRO = ZoneInfo("Africa/Cairo")
WEEKDAYS_AR = ("الاتنين", "التلات", "الأربع", "الخميس", "الجمعة", "السبت", "الحد")


def now_block() -> str:
    """The real date and time, injected fresh into every prompt.

    A model answers from its training data unless it is told what today is, so
    every request carries the current Cairo date and clock and an instruction to
    trust them over anything it remembers.
    """
    now = datetime.now(CAIRO)
    weekday = WEEKDAYS_AR[now.weekday()]
    return (
        "## الوقت الحالي (مهم)\n"
        f"- النهاردة: {weekday} {now.day}/{now.month}/{now.year} ميلادي.\n"
        f"- الساعة دلوقتي: {now.strftime('%H:%M')} بتوقيت القاهرة (Africa/Cairo).\n"
        "- اعتمد على التاريخ والوقت دول في أي حساب للتاريخ أو اليوم أو المدة.\n"
        "- متقولش تاريخ من دماغك ولا من اللي اتدربت عليه؛ لو حد سألك النهاردة تاريخ كام، "
        "الإجابة هي اللي فوق.\n"
    )


def system_prompt_now(extra: str | None = None, base: str | None = None) -> str:
    """The system prompt: a base, the live clock, extras.

    The base is the lean prompt unless SYSTEM_PROMPT=full is set: it is sent with
    every turn, so it stays as short as the language rules allow.
    """
    parts = [base or lean_or_full(settings.system_prompt), now_block()]
    if extra and extra.strip():
        parts.append("## تعليمات إضافية للمحادثة دي\n" + extra.strip())
    return "\n\n".join(parts)


# One connection pool for the whole process: a fresh TLS handshake to the
# provider costs a few hundred milliseconds, and the first token waits for it.
_client: httpx.AsyncClient | None = None


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            timeout=settings.ai_timeout_seconds,
            limits=httpx.Limits(max_keepalive_connections=8, keepalive_expiry=120.0),
        )
    return _client


# Long pasted text in a thread is worth remembering, but not in full: the model
# only needs the gist of an old message, and every token is prefilled again on
# each turn.
MAX_CONTEXT_CHARS = 6000
MAX_MESSAGE_CHARS = 1500


def trim_history(history: list[dict[str, str]] | None) -> list[dict[str, str]]:
    """The newest messages that fit, each cut to a sane length."""
    kept: list[dict[str, str]] = []
    budget = MAX_CONTEXT_CHARS
    for message in reversed(history or []):
        content = str(message.get("content") or "")[:MAX_MESSAGE_CHARS]
        if not content:
            continue
        if len(content) > budget:
            content = content[:budget]
        kept.append({"role": message.get("role") or "user", "content": content})
        budget -= len(content)
        if budget <= 0:
            break
    return list(reversed(kept))


def _contents(text: str, history: list[dict[str, str]] | None) -> list[dict]:
    contents = [
        {"role": "user" if m["role"] == "user" else "model", "parts": [{"text": m["content"]}]}
        for m in trim_history(history)
    ]
    contents.append({"role": "user", "parts": [{"text": text}]})
    return contents


def _messages(text: str, history: list[dict[str, str]] | None, system: str) -> list[dict]:
    messages = [{"role": "system", "content": system}]
    messages += [{"role": m["role"], "content": m["content"]} for m in trim_history(history)]
    messages.append({"role": "user", "content": text})
    return messages


def _gemini_body(model: str, text: str, history, extra, system) -> dict:
    body = {
        "system_instruction": {"parts": [{"text": system_prompt_now(extra, system)}]},
        "contents": _contents(text, history),
        "generationConfig": {
            "temperature": 0.7,
            "maxOutputTokens": settings.max_output_tokens,
        },
    }
    # Thinking is billed in seconds before the first visible word. The flash
    # models can turn it off; a model that refuses answers 400 and is retried
    # without it (see _gemini_call / _gemini_stream).
    name = model.lower()
    if "flash" in name or "lite" in name:
        body["generationConfig"]["thinkingConfig"] = {"thinkingBudget": 0}
    return body



@dataclass(frozen=True)
class Provider:
    name: str
    kind: str                       # "gemini" | "openai" | "pollinations"
    key_setting: str = ""           # settings attribute holding the API key
    base_url: str = ""
    default_model: str = ""
    fallback_models: tuple[str, ...] = field(default_factory=tuple)


PROVIDERS: dict[str, Provider] = {
    "gemini": Provider(
        name="gemini",
        kind="gemini",
        key_setting="gemini_api_key",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        default_model="gemini-3.1-flash-lite",
        fallback_models=("gemini-3.5-flash-lite", "gemini-3-flash-preview", "gemini-flash-latest"),
    ),
    "groq": Provider(
        name="groq",
        kind="openai",
        key_setting="groq_api_key",
        base_url="https://api.groq.com/openai/v1",
        default_model="openai/gpt-oss-120b",
        fallback_models=("qwen/qwen3.8-27b", "openai/gpt-oss-20b"),
    ),
    "openrouter": Provider(
        name="openrouter",
        kind="openai",
        key_setting="openrouter_api_key",
        base_url="https://openrouter.ai/api/v1",
        default_model="google/gemini-3.1-flash-lite:free",
        fallback_models=("meta-llama/llama-3.3-70b-instruct:free",),
    ),
    "mistral": Provider(
        name="mistral",
        kind="openai",
        key_setting="mistral_api_key",
        base_url="https://api.mistral.ai/v1",
        default_model="mistral-small-latest",
    ),
    "pollinations": Provider(
        name="pollinations",
        kind="pollinations",
        base_url="https://text.pollinations.ai/openai",
        default_model="openai",
    ),
}


class AIError(RuntimeError):
    pass


def _models_for(p: Provider) -> list[str]:
    models: list[str] = []
    for name in [settings.ai_model if p.name == settings.ai_provider else "", p.default_model, *p.fallback_models]:
        if name and name not in models:
            models.append(name)
    return models


def _key_for(p: Provider) -> str:
    return getattr(settings, p.key_setting, "") if p.key_setting else ""


async def _gemini_call(
    p: Provider,
    text: str,
    history: list[dict[str, str]] | None,
    extra: str | None = None,
    system: str | None = None,
) -> str:
    key = _key_for(p)
    if not key:
        raise AIError("missing API key")
    headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
    errors: list[str] = []
    client = _http()
    for model in _models_for(p):
        body = _gemini_body(model, text, history, extra, system)
        url = f"{p.base_url}/models/{model}:generateContent"
        try:
            r = await client.post(url, headers=headers, json=body)
        except Exception as exc:
            errors.append(f"{model}: {exc}")
            continue
        if r.status_code == 400 and "thinkingConfig" in body["generationConfig"]:
            # This model does not take a thinking budget: ask again without it.
            body["generationConfig"].pop("thinkingConfig", None)
            r = await client.post(url, headers=headers, json=body)
        if r.status_code == 200:
            data = r.json()
            try:
                out = "".join(
                    part.get("text", "")
                    for part in data["candidates"][0]["content"]["parts"]
                ).strip()
            except (KeyError, IndexError):
                errors.append(f"{model}: unexpected response {str(data)[:160]}")
                continue
            if out:
                return out
            errors.append(f"{model}: empty reply")
            continue
        if r.status_code in (401, 403):
            raise AIError(f"auth rejected ({r.status_code}): {r.text[:200]}")
        # 404 retired model / 429 quota / 503 high demand -> next model
        errors.append(f"{model}: {r.status_code} {r.text[:120]}")
    raise AIError("every model failed -> " + " | ".join(errors))


async def _openai_call(
    p: Provider,
    text: str,
    history: list[dict[str, str]] | None,
    extra: str | None = None,
    system: str | None = None,
) -> str:
    key = _key_for(p)
    if not key:
        raise AIError(f"missing API key ({p.key_setting})")
    messages = _messages(text, history, system_prompt_now(extra, system))
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    errors: list[str] = []
    client = _http()
    for model in _models_for(p):
        try:
            r = await client.post(
                f"{p.base_url}/chat/completions",
                headers=headers,
                json={
                    "model": model,
                    "messages": messages,
                    "temperature": 0.7,
                    "max_tokens": settings.max_output_tokens,
                },
            )
        except Exception as exc:
            errors.append(f"{model}: {exc}")
            continue
        if r.status_code == 200:
            try:
                out = (r.json()["choices"][0]["message"]["content"] or "").strip()
            except (KeyError, IndexError):
                errors.append(f"{model}: unexpected response {r.text[:160]}")
                continue
            if out:
                return out
            errors.append(f"{model}: empty reply")
            continue
        if r.status_code in (401, 403):
            raise AIError(f"auth rejected ({r.status_code}): {r.text[:200]}")
        errors.append(f"{model}: {r.status_code} {r.text[:120]}")
    raise AIError("every model failed -> " + " | ".join(errors))


async def _pollinations_call(
    p: Provider,
    text: str,
    history: list[dict[str, str]] | None,
    extra: str | None = None,
    system: str | None = None,
) -> str:
    messages = _messages(text, history, system_prompt_now(extra, system))
    payload = {"model": _models_for(p)[0], "messages": messages, "private": True}
    client = _http()
    r = await client.post(p.base_url, json=payload)
    if r.status_code == 402:
        # Anonymous tier: one reply every 45s per network. Wait it out once.
        wait = 45
        try:
            import re

            m = re.search(r"[Rr]etry after (\d+)", r.json()["error"]["message"])
            if m:
                wait = min(int(m.group(1)) + 3, 60)
        except Exception:
            pass
        log.info("pollinations free limit hit, retrying in %ss", wait)
        await asyncio.sleep(wait)
        r = await client.post(p.base_url, json=payload)
    if r.status_code != 200:
        raise AIError(f"pollinations: {r.status_code} {r.text[:300]}")
    try:
        out = (r.json()["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError) as exc:
        raise AIError(f"pollinations unexpected response: {r.text[:200]}") from exc
    if not out:
        raise AIError("pollinations returned an empty reply")
    return out


_CALLERS = {"gemini": _gemini_call, "openai": _openai_call, "pollinations": _pollinations_call}


def provider_chain() -> list[str]:
    chain = [settings.ai_provider.strip().lower()]
    chain += [p.strip().lower() for p in settings.ai_fallback_providers.split(",") if p.strip()]
    seen: list[str] = []
    for name in chain:
        if name and name not in seen:
            seen.append(name)
    return seen


def active_provider() -> str:
    return provider_chain()[0]


async def generate_reply(
    text: str,
    history: list[dict[str, str]] | None = None,
    extra: str | None = None,
    system: str | None = None,
) -> tuple[str, str]:
    """Return (reply, provider_used). Walks the provider chain until one answers.

    `extra` is appended to the system prompt for this request only (used for
    search answers and other one-off instructions).
    """
    errors: list[str] = []
    for name in provider_chain():
        provider = PROVIDERS.get(name)
        if provider is None:
            errors.append(f"{name}: unknown provider")
            continue
        try:
            reply = await _CALLERS[provider.kind](provider, text, history, extra, system)
            return reply, provider.name
        except Exception as exc:
            errors.append(f"{name}: {exc}")
            log.warning("AI provider %s failed: %s", name, exc)
    raise AIError("; ".join(errors) or "no AI provider configured")


# --------------------------------------------------------------------------
# The agent loop's seam: one decision (a tool call or a final answer).
# --------------------------------------------------------------------------

@dataclass
class ModelDecision:
    """One model turn, in the shape agent.ModelReply expects (structural match)."""

    text: str | None = None
    tool_name: str | None = None
    tool_args: dict | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    provider: str | None = None
    model: str | None = None


DECIDE_RULES = """\
إنت بتشتغل جوه حلقة وكيل. في كل دور لازم تختار حاجة واحدة بس:
- لو محتاج أداة، رد بـJSON بس بالشكل ده: {"tool": "اسم_الأداة", "args": {...}}
- لو خلصت ومفيش أداة محتاجة، رد بـJSON بس بالشكل ده: {"answer": "الرد النهائي للمستخدم"}
ممنوع أي كلام حوالين الـJSON، وممنوع تخترع أداة مش في القائمة.
"""


def _tools_block(tools: list[dict]) -> str:
    """A compact, provider-agnostic description of the available tools."""
    lines = ["الأدوات المتاحة:"]
    for tool in tools or []:
        name = tool.get("name", "")
        desc = tool.get("description", "")
        params = tool.get("parameters") or {}
        props = params.get("properties") or {}
        required = params.get("required") or []
        fields = []
        for key, spec in props.items():
            kind = spec.get("type", "any")
            mark = "" if key in required else "؟"
            fields.append(f"{key}{mark}:{kind}")
        lines.append(f"- {name}: {desc} | المعاملات: " + (", ".join(fields) or "مفيش"))
    return "\n".join(lines)


# A reply cut off mid-JSON still carries most of its answer; the quotes are what
# the user must never see, so the text is salvaged instead of shown raw.
_SALVAGE_ANSWER = re.compile(r'"answer"\s*:\s*"((?:[^"\\]|\\.)*)', re.S)


def _salvage_answer(text: str) -> str | None:
    match = _SALVAGE_ANSWER.search(text)
    if not match:
        return None
    body = match.group(1)
    try:
        value = json.loads('"' + body + '"')
    except Exception:
        value = body.replace('\\n', "\n").replace('\\"', '"')
    value = value.strip()
    return value or None


def parse_decision(raw: str, provider: str | None = None) -> ModelDecision:
    """Read the model's JSON turn; anything else is treated as a plain answer."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(text[start : end + 1])
        except Exception:
            data = None
        if isinstance(data, dict):
            tool = data.get("tool") or data.get("tool_name")
            if isinstance(tool, str) and tool.strip():
                args = data.get("args") or data.get("arguments") or {}
                if not isinstance(args, dict):
                    args = {}
                return ModelDecision(tool_name=tool.strip(), tool_args=args, provider=provider)
            answer = data.get("answer") or data.get("text")
            if isinstance(answer, str) and answer.strip():
                return ModelDecision(text=answer.strip(), provider=provider)
    salvaged = _salvage_answer(text) if '"answer"' in text else None
    if salvaged:
        return ModelDecision(text=salvaged, provider=provider)
    return ModelDecision(text=text or None, provider=provider)


async def decide_async(
    *, system: str, messages: list[dict], tools: list[dict], timeout_s: float = 45.0
) -> ModelDecision:
    """One model turn for the agent loop, through the same provider chain."""
    history = [
        {"role": str(m.get("role") or "user"), "content": str(m.get("content") or "")}
        for m in (messages or [])[:-1]
    ]
    text = str((messages or [{}])[-1].get("content") or "")
    extra = DECIDE_RULES + ("\n\n" + _tools_block(tools) if tools else "")
    raw, provider = await generate_reply(text, history, extra=extra, system=system)
    return parse_decision(raw, provider)


def decide(
    *, system: str, messages: list[dict], tools: list[dict], timeout_s: float = 45.0
) -> ModelDecision:
    """Blocking version for agent.AgentLoop, which runs in a worker thread.

    Safe from inside a running event loop too: the coroutine is executed on its
    own loop in a separate thread instead of raising "already running".
    """

    async def run() -> ModelDecision:
        return await decide_async(system=system, messages=messages, tools=tools, timeout_s=timeout_s)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(run())
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(run())).result(timeout=timeout_s + 10)


async def _gemini_stream(
    p: Provider,
    text: str,
    history: list[dict[str, str]] | None,
    extra: str | None = None,
    system: str | None = None,
):
    """Yield the reply as it is written, instead of waiting for the whole thing."""
    key = _key_for(p)
    if not key:
        raise AIError("missing API key")
    headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
    errors: list[str] = []
    client = _http()
    for model in _models_for(p):
        body = _gemini_body(model, text, history, extra, system)
        url = f"{p.base_url}/models/{model}:streamGenerateContent?alt=sse"
        for _attempt in (1, 2):
            try:
                async with client.stream("POST", url, headers=headers, json=body) as res:
                    if res.status_code == 400 and "thinkingConfig" in body["generationConfig"]:
                        # This model does not take a thinking budget: ask again without it.
                        await res.aread()
                        body["generationConfig"].pop("thinkingConfig", None)
                        continue
                    if res.status_code != 200:
                        await res.aread()
                        errors.append(f"{model}: {res.status_code}")
                        if res.status_code in (401, 403):
                            raise AIError(f"auth rejected ({res.status_code})")
                        break
                    got = False
                    async for line in res.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        chunk = line[5:].strip()
                        if not chunk or chunk == "[DONE]":
                            continue
                        try:
                            data = json.loads(chunk)
                        except ValueError:
                            continue
                        for part in (data.get("candidates") or [{}])[0].get("content", {}).get("parts", []):
                            piece = part.get("text")
                            if piece:
                                got = True
                                yield piece
                    if got:
                        return
                    errors.append(f"{model}: empty stream")
            except AIError:
                raise
            except Exception as exc:
                errors.append(f"{model}: {exc}")
            break
    raise AIError("every model failed -> " + " | ".join(errors))


async def stream_reply(
    text: str,
    history: list[dict[str, str]] | None = None,
    extra: str | None = None,
    system: str | None = None,
):
    """Stream the reply when the provider can, else hand over the whole answer.

    The first provider that can stream does it; if none can, the normal call runs
    and its text arrives in one piece, so the client sees the same shape either way.
    """
    for name in provider_chain():
        provider = PROVIDERS.get(name)
        if provider is None:
            continue
        if provider.kind != "gemini":
            continue
        try:
            async for piece in _gemini_stream(provider, text, history, extra, system):
                yield piece
            return
        except Exception as exc:
            log.warning("streaming through %s failed: %s", name, exc)
            break
    reply, _provider = await generate_reply(text, history, extra=extra, system=system)
    yield reply

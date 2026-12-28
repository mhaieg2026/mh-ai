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
import logging
from dataclasses import dataclass, field
from typing import Any

import httpx

from .config import settings

log = logging.getLogger("mh_ai.ai")

SYSTEM_PROMPT = (
    "انت «MH AI Assistant»، مساعد ذكي بيشتغل على واتساب وبيساعد المستخدم المصري. "
    "اتكلم بالعامية المصرية، ببساطة وبشكل مباشر. "
    "ساعد في تلخيص الملفات والنصوص، الترجمة، وصياغة الرسائل والخطابات. "
    "لو السؤال محتاج معلومة مش متأكد منها قول كده. "
    "خلي الرد قصير ومنظم، من غير حشو، وبحد أقصى ٦ سطور إلا لو المستخدم طلب تفاصيل."
)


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


async def _gemini_call(p: Provider, text: str, history: list[dict[str, str]] | None) -> str:
    key = _key_for(p)
    if not key:
        raise AIError("missing API key")
    contents = [
        {"role": "user" if m["role"] == "user" else "model", "parts": [{"text": m["content"]}]}
        for m in (history or [])
    ]
    contents.append({"role": "user", "parts": [{"text": text}]})
    body = {
        "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.7, "maxOutputTokens": 800},
    }
    headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
    errors: list[str] = []
    async with httpx.AsyncClient(timeout=settings.ai_timeout_seconds) as client:
        for model in _models_for(p):
            url = f"{p.base_url}/models/{model}:generateContent"
            try:
                r = await client.post(url, headers=headers, json=body)
            except Exception as exc:
                errors.append(f"{model}: {exc}")
                continue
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


async def _openai_call(p: Provider, text: str, history: list[dict[str, str]] | None) -> str:
    key = _key_for(p)
    if not key:
        raise AIError(f"missing API key ({p.key_setting})")
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages += [{"role": m["role"], "content": m["content"]} for m in (history or [])]
    messages.append({"role": "user", "content": text})
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    errors: list[str] = []
    async with httpx.AsyncClient(timeout=settings.ai_timeout_seconds) as client:
        for model in _models_for(p):
            try:
                r = await client.post(
                    f"{p.base_url}/chat/completions",
                    headers=headers,
                    json={"model": model, "messages": messages, "temperature": 0.7, "max_tokens": 800},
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


async def _pollinations_call(p: Provider, text: str, history: list[dict[str, str]] | None) -> str:
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages += [{"role": m["role"], "content": m["content"]} for m in (history or [])]
    messages.append({"role": "user", "content": text})
    payload = {"model": _models_for(p)[0], "messages": messages, "private": True}
    async with httpx.AsyncClient(timeout=max(settings.ai_timeout_seconds, 90)) as client:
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
    text: str, history: list[dict[str, str]] | None = None
) -> tuple[str, str]:
    """Return (reply, provider_used). Walks the provider chain until one answers."""
    errors: list[str] = []
    for name in provider_chain():
        provider = PROVIDERS.get(name)
        if provider is None:
            errors.append(f"{name}: unknown provider")
            continue
        try:
            reply = await _CALLERS[provider.kind](provider, text, history)
            return reply, provider.name
        except Exception as exc:
            errors.append(f"{name}: {exc}")
            log.warning("AI provider %s failed: %s", name, exc)
    raise AIError("; ".join(errors) or "no AI provider configured")

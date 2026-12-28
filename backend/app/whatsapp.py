import hashlib
import hmac
from typing import Any

import httpx

from .config import settings

GRAPH_API_VERSION = "v23.0"


def verify_signature(raw_body: bytes, signature_header: str | None) -> bool:
    """Validate Meta's X-Hub-Signature-256 header when an app secret is configured."""
    if not settings.whatsapp_app_secret:
        # In local development, signature validation can be disabled.
        return settings.app_env != "production"
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = hmac.new(
        settings.whatsapp_app_secret.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    supplied = signature_header.removeprefix("sha256=")
    return hmac.compare_digest(expected, supplied)


async def send_text_message(to: str, body: str) -> dict[str, Any]:
    """Send a WhatsApp text message through Meta Cloud API."""
    if not settings.whatsapp_access_token or not settings.whatsapp_phone_number_id:
        raise RuntimeError("WhatsApp credentials are not configured")

    url = (
        f"https://graph.facebook.com/{GRAPH_API_VERSION}/"
        f"{settings.whatsapp_phone_number_id}/messages"
    )
    headers = {"Authorization": f"Bearer {settings.whatsapp_access_token}"}
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "text",
        "text": {"preview_url": False, "body": body},
    }
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(url, headers=headers, json=payload)
        response.raise_for_status()
        return response.json()


def extract_text_messages(payload: dict[str, Any]) -> list[tuple[str, str]]:
    """Return (sender, text) pairs from incoming WhatsApp webhook events."""
    messages_out: list[tuple[str, str]] = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            for message in value.get("messages", []):
                sender = message.get("from")
                if sender and message.get("type") == "text":
                    text = message.get("text", {}).get("body", "")
                    messages_out.append((sender, text))
    return messages_out

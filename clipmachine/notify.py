"""Phone notifications through Discord and/or Telegram (both optional, both free).

Discord: Server settings -> Integrations -> Webhooks -> New webhook -> Copy URL  -> CM_DISCORD_WEBHOOK
Telegram: talk to @BotFather -> /newbot -> token -> CM_TELEGRAM_BOT_TOKEN; send your bot a message, then open
          https://api.telegram.org/bot<token>/getUpdates to find your chat id -> CM_TELEGRAM_CHAT_ID
"""
from __future__ import annotations

import logging
import os
import threading

import requests

log = logging.getLogger(__name__)


def configured() -> bool:
    return bool(os.environ.get("CM_DISCORD_WEBHOOK") or
                (os.environ.get("CM_TELEGRAM_BOT_TOKEN") and os.environ.get("CM_TELEGRAM_CHAT_ID")))


def _send_now(text: str) -> list[str]:
    errors = []
    hook = os.environ.get("CM_DISCORD_WEBHOOK", "").strip()
    if hook:
        try:
            r = requests.post(hook, json={"content": text[:1900]}, timeout=15)
            if r.status_code >= 300:
                errors.append(f"Discord {r.status_code}: {r.text[:120]}")
        except requests.RequestException as e:
            errors.append(f"Discord: {e}")
    token, chat = os.environ.get("CM_TELEGRAM_BOT_TOKEN", "").strip(), os.environ.get("CM_TELEGRAM_CHAT_ID", "").strip()
    if token and chat:
        try:
            r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=15,
                              json={"chat_id": chat, "text": text[:3900], "disable_web_page_preview": False})
            if r.status_code >= 300:
                errors.append(f"Telegram {r.status_code}: {r.text[:120]}")
        except requests.RequestException as e:
            errors.append(f"Telegram: {e}")
    for e in errors:
        log.warning("notification failed: %s", e)
    return errors


def send(text: str, wait: bool = False) -> list[str]:
    """Fire-and-forget by default: a slow or broken webhook never delays clipping or publishing."""
    if not configured():
        return []
    if wait:
        return _send_now(text)
    threading.Thread(target=_send_now, args=(text,), daemon=True).start()
    return []

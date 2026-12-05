#!/usr/bin/env python3
"""Telegram bot to provision Pterodactyl servers for an allowlisted group.

Requires Python 3.10+ and no third-party packages. Configure the required
variables below, then run: python3 telegram_pterodactyl_bot.py

Required environment variables:
  TELEGRAM_BOT_TOKEN          Telegram Bot API token
  ALLOWED_TELEGRAM_USER_IDS   Comma-separated numeric Telegram user IDs
  PTERO_URL                   Panel base URL, e.g. https://panel.example.com
  PTERO_API_KEY               Pterodactyl Application API key (keep secret)
  PTERO_NODE_ID               Node from which a free allocation is selected
  PTERO_NEST_ID               Nest containing the selected egg
  PTERO_EGG_ID                Egg used to create each server
  PTERO_OWNER_USER_ID         Existing Pterodactyl user ID that owns servers

Optional:
  RAM_OPTIONS_MB              Comma-separated RAM choices (default: 512,1024,2048,4096,8192)
  PTERO_DISK_MB               Disk limit per server (default: 10240)
  PTERO_CPU_PERCENT           CPU limit per server; 0 means unlimited (default: 100)
  PTERO_SWAP_MB               Swap limit; 0 disables swap (default: 0)
  PTERO_IO_WEIGHT             I/O weight 10-1000 (default: 500)
  PTERO_DOCKER_IMAGE          Override the egg's Docker image
  PTERO_ENV_JSON              JSON object overriding egg environment defaults
  MAX_NAME_LENGTH             Maximum server name length (default: 50)

The bot provisions servers, not Pterodactyl panel accounts. Restrict the
allowlist and use a dedicated, least-privilege panel API key where possible.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
LOG = logging.getLogger("pterodactyl-telegram-bot")


def required_env(key: str) -> str:
    value = os.getenv(key, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {key}")
    return value


BOT_TOKEN = required_env("TELEGRAM_BOT_TOKEN")
PANEL_URL = required_env("PTERO_URL").rstrip("/")
PANEL_KEY = required_env("PTERO_API_KEY")
NODE_ID = required_env("PTERO_NODE_ID")
NEST_ID = required_env("PTERO_NEST_ID")
EGG_ID = required_env("PTERO_EGG_ID")
OWNER_ID = int(required_env("PTERO_OWNER_USER_ID"))

try:
    ALLOWED_USERS = {int(value.strip()) for value in required_env("ALLOWED_TELEGRAM_USER_IDS").split(",") if value.strip()}
    RAM_CHOICES = sorted({int(value.strip()) for value in os.getenv("RAM_OPTIONS_MB", "512,1024,2048,4096,8192").split(",") if value.strip()})
    DISK_MB = int(os.getenv("PTERO_DISK_MB", "10240"))
    CPU_PERCENT = int(os.getenv("PTERO_CPU_PERCENT", "100"))
    SWAP_MB = int(os.getenv("PTERO_SWAP_MB", "0"))
    IO_WEIGHT = int(os.getenv("PTERO_IO_WEIGHT", "500"))
    MAX_NAME_LENGTH = int(os.getenv("MAX_NAME_LENGTH", "50"))
    ENV_OVERRIDES = json.loads(os.getenv("PTERO_ENV_JSON", "{}"))
except (ValueError, json.JSONDecodeError) as exc:
    raise RuntimeError("Invalid numeric/list/JSON configuration") from exc

if not ALLOWED_USERS:
    raise RuntimeError("ALLOWED_TELEGRAM_USER_IDS must contain at least one user ID")
if not RAM_CHOICES or any(value <= 0 for value in RAM_CHOICES):
    raise RuntimeError("RAM_OPTIONS_MB must contain positive integer values")
if DISK_MB <= 0 or not 10 <= IO_WEIGHT <= 1000 or MAX_NAME_LENGTH < 2:
    raise RuntimeError("Invalid disk, I/O weight, or server name configuration")
if not isinstance(ENV_OVERRIDES, dict):
    raise RuntimeError("PTERO_ENV_JSON must be a JSON object")

TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
PANEL_API = f"{PANEL_URL}/api/application"
USER_STATES: dict[int, dict[str, Any]] = {}


class ApiError(Exception):
    """An API call failed; error text is intentionally not returned to users."""


def http_json(url: str, *, data: dict[str, Any] | None = None, headers: dict[str, str] | None = None,
              timeout: int = 40) -> dict[str, Any]:
    body = None if data is None else json.dumps(data).encode("utf-8")
    request = Request(url, data=body, headers=headers or {}, method="GET" if body is None else "POST")
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read()
        return json.loads(raw.decode("utf-8")) if raw else {}
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as exc:
        # Do not log request headers or URLs containing the Telegram bot token.
        LOG.error("HTTP API request failed (%s)", type(exc).__name__)
        raise ApiError from exc


def telegram(method: str, payload: dict[str, Any]) -> dict[str, Any]:
    result = http_json(f"{TELEGRAM_API}/{method}", data=payload,
                       headers={"Content-Type": "application/json"}, timeout=45)
    if not result.get("ok"):
        raise ApiError(f"Telegram method {method} failed")
    return result


def panel_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {PANEL_KEY}",
        "Accept": "Application/vnd.pterodactyl.v1+json",
        "Content-Type": "application/json",
    }


def panel_get(path: str) -> dict[str, Any]:
    return http_json(f"{PANEL_API}/{path.lstrip('/')}", headers=panel_headers())


def panel_post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    return http_json(f"{PANEL_API}/{path.lstrip('/')}", data=payload, headers=panel_headers())


def telegram_send(chat_id: int, text: str, reply_markup: dict[str, Any] | None = None) -> None:
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    telegram("sendMessage", payload)


def ram_keyboard() -> dict[str, Any]:
    rows = []
    row = []
    for ram in RAM_CHOICES:
        label = f"{ram} MB" if ram < 1024 else (f"{ram // 1024} GB" if ram % 1024 == 0 else f"{ram / 1024:g} GB")
        row.append({"text": label, "callback_data": f"ram:{ram}"})
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([{"text": "Batal", "callback_data": "cancel"}])
    return {"inline_keyboard": rows}


def answer_callback(callback_id: str, text: str = "") -> None:
    telegram("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})


def get_egg() -> dict[str, Any]:
    result = panel_get(f"nests/{NEST_ID}/eggs/{EGG_ID}?include=variables")
    return result.get("attributes", {})


def find_free_allocation() -> dict[str, Any]:
    page = 1
    while True:
        result = panel_get(f"nodes/{NODE_ID}/allocations?per_page=100&page={page}")
        for item in result.get("data", []):
            allocation = item.get("attributes", {})
            if allocation.get("assigned") is False:
                return allocation
        pagination = result.get("meta", {}).get("pagination", {})
        if page >= int(pagination.get("total_pages", 1)):
            break
        page += 1
    raise ApiError("No free allocations")


def create_server(name: str, memory_mb: int) -> dict[str, Any]:
    egg = get_egg()
    allocation = find_free_allocation()
    relationships = egg.get("relationships", {}).get("variables", {}).get("data", [])
    environment: dict[str, str] = {}
    for item in relationships:
        variable = item.get("attributes", {})
        key = variable.get("env_variable")
        if not key:
            continue
        value = ENV_OVERRIDES.get(key, variable.get("default_value"))
        rules = str(variable.get("rules", ""))
        if "required" in rules and (value is None or str(value) == ""):
            raise ApiError("Required egg environment variable is not configured")
        if value is not None:
            environment[key] = str(value)
    # Explicit overrides are also accepted for eggs whose variable relationship
    # does not expose every environment key.
    environment.update({str(key): str(value) for key, value in ENV_OVERRIDES.items()})

    docker_image = os.getenv("PTERO_DOCKER_IMAGE", "").strip() or egg.get("docker_image")
    startup = egg.get("startup")
    if not docker_image or not startup:
        raise ApiError("Egg must define a Docker image and startup command")

    payload = {
        "name": name,
        "user": OWNER_ID,
        "egg": int(EGG_ID),
        "docker_image": docker_image,
        "startup": startup,
        "environment": environment,
        "limits": {
            "memory": memory_mb,
            "swap": SWAP_MB,
            "disk": DISK_MB,
            "io": IO_WEIGHT,
            "cpu": CPU_PERCENT,
        },
        "feature_limits": {"databases": 0, "allocations": 1, "backups": 0},
        "allocation": {"default": int(allocation["id"])},
    }
    result = panel_post("servers", payload)
    return result.get("attributes", {})


def handle_message(message: dict[str, Any]) -> None:
    sender = message.get("from", {})
    user_id = sender.get("id")
    chat_id = message.get("chat", {}).get("id")
    text = (message.get("text") or "").strip()
    if not isinstance(user_id, int) or not isinstance(chat_id, int):
        return
    if user_id not in ALLOWED_USERS:
        telegram_send(chat_id, "Akses bot ini tidak diizinkan.")
        return

    if text in ("/start", "/create"):
        USER_STATES[user_id] = {"step": "name", "chat_id": chat_id}
        telegram_send(chat_id, "Kirim nama server yang ingin dibuat (2–%d karakter).\nKetik /cancel untuk membatalkan." % MAX_NAME_LENGTH)
        return
    if text == "/cancel":
        USER_STATES.pop(user_id, None)
        telegram_send(chat_id, "Pembuatan server dibatalkan.")
        return

    state = USER_STATES.get(user_id)
    if not state or state.get("step") != "name":
        telegram_send(chat_id, "Ketik /create untuk mulai membuat server.")
        return
    if len(text) < 2 or len(text) > MAX_NAME_LENGTH or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _.-]*", text):
        telegram_send(chat_id, "Nama tidak valid. Gunakan huruf, angka, spasi, titik, _ atau -, lalu coba lagi.")
        return
    state["name"] = text
    state["step"] = "ram"
    telegram_send(chat_id, "Pilih RAM untuk server:", ram_keyboard())


def handle_callback(callback: dict[str, Any]) -> None:
    callback_id = callback.get("id", "")
    sender_id = callback.get("from", {}).get("id")
    message = callback.get("message", {})
    chat_id = message.get("chat", {}).get("id")
    data = callback.get("data", "")
    if not isinstance(sender_id, int) or not isinstance(chat_id, int):
        answer_callback(callback_id)
        return
    if sender_id not in ALLOWED_USERS:
        answer_callback(callback_id, "Akses tidak diizinkan")
        return
    if data == "cancel":
        USER_STATES.pop(sender_id, None)
        answer_callback(callback_id, "Dibatalkan")
        telegram_send(chat_id, "Pembuatan server dibatalkan.")
        return

    state = USER_STATES.get(sender_id)
    match = re.fullmatch(r"ram:(\d+)", data)
    if not state or state.get("step") != "ram" or not match or int(match.group(1)) not in RAM_CHOICES:
        answer_callback(callback_id, "Pilihan tidak valid. Mulai lagi dengan /create.")
        return

    memory_mb = int(match.group(1))
    name = str(state["name"])
    USER_STATES.pop(sender_id, None)
    answer_callback(callback_id, "Sedang membuat server…")
    telegram_send(chat_id, "Sedang membuat server, mohon tunggu…")
    try:
        server = create_server(name, memory_mb)
    except Exception as exc:  # Keep panel/API details and credentials out of Telegram.
        LOG.exception("Server provisioning failed (%s)", type(exc).__name__)
        telegram_send(chat_id, "Server gagal dibuat. Periksa konfigurasi bot, egg, node, dan ketersediaan allocation; lalu coba lagi.")
        return

    server_id = server.get("id", "-")
    identifier = server.get("identifier", "-")
    telegram_send(
        chat_id,
        f"Server berhasil dibuat.\nNama: {name}\nRAM: {memory_mb} MB\nID: {server_id}\nIdentifier: {identifier}\nPanel: {PANEL_URL}\n\nLogin panel dan kredensial tidak dikirim oleh bot.",
    )
    LOG.info("Created server id=%s for allowlisted Telegram user=%s", server_id, sender_id)


def main() -> None:
    # Validate connectivity and token before entering the polling loop.
    me = telegram("getMe", {})
    LOG.info("Bot started as @%s; allowlisted users=%d", me.get("result", {}).get("username", "unknown"), len(ALLOWED_USERS))
    offset: int | None = None
    while True:
        payload: dict[str, Any] = {"timeout": 30, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            payload["offset"] = offset
        try:
            updates = telegram("getUpdates", payload).get("result", [])
            for update in updates:
                offset = int(update["update_id"]) + 1
                if "message" in update:
                    handle_message(update["message"])
                elif "callback_query" in update:
                    handle_callback(update["callback_query"])
        except KeyboardInterrupt:
            LOG.info("Bot stopped")
            return
        except (ApiError, OSError) as exc:
            LOG.error("Polling/update failed (%s); retrying in 5 seconds", type(exc).__name__)
            time.sleep(5)


if __name__ == "__main__":
    main()

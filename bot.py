#!/usr/bin/env python3
# ============================================================
# TZSMX AUTO FILE FORWARDER
# INSTANTWARE Edition | Single-file Telegram controller
#
# Install:
#   python -m pip install -U "telethon>=1.45.0,<2.0"
#
# Run:
#   python TZSMX.py
#
# Credentials:
#   Configure BOT_TOKEN, API_ID, API_HASH, ADMIN_ID and SESSION_STRING
#   as hosting environment variables.
#
# IMPORTANT:
#   - Revoke any bot token that has been exposed.
#   - Use only with channels/files you own or are authorized to
#     redistribute. Do not use this tool to conceal another
#     creator's ownership or attribution.
#   - Telegram permissions, rate limits and file-size limits apply.
# ============================================================

import os
import re
import sys
import json
import html
import time
import asyncio
import logging
import tempfile
from pathlib import Path
from typing import Optional

from telethon import TelegramClient, events, utils, Button
from telethon.sessions import StringSession
from telethon.errors import FloodWaitError, RPCError
from telethon.tl.types import (
    MessageMediaDocument,
    MessageMediaPhoto,
)

APP_NAME = "TZSMX AUTO FILE FORWARDER"
CONFIG_PATH = Path("tzsmx_config.json")
STATE_PATH = Path("tzsmx_state.json")
USER_SESSION = "tzsmx_user_session"
BOT_SESSION = "tzsmx_control_bot"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("tzsmx")

CONFIG = {}
STATE = {
    "source": None,
    "destination": None,
    "running": False,
    "paused": False,
    "processed": [],
    "rights_confirmed": False,
}

user_client: Optional[TelegramClient] = None
bot_client: Optional[TelegramClient] = None
forward_task: Optional[asyncio.Task] = None
live_handler_installed = False
admin_id = None
pending_input = {}
runtime_lock = asyncio.Lock()


def load_json(path: Path, fallback: dict) -> dict:
    try:
        if path.exists():
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
    except Exception as exc:
        log.warning("Could not read %s: %s", path, exc)
    return fallback.copy()


def save_json(path: Path, data: dict) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    temp.replace(path)


def load_state() -> None:
    global STATE
    saved = load_json(STATE_PATH, STATE)
    STATE.update(saved)
    STATE["processed"] = list(STATE.get("processed", []))


def save_state() -> None:
    # Keep the on-disk dedupe list bounded.
    STATE["processed"] = STATE["processed"][-10000:]
    save_json(STATE_PATH, STATE)


# ============================================================
# ONE-TIME SETUP: Put your NEW credentials here once.
# After saving this file, you do not need to enter them each run.
# ============================================================
BOT_TOKEN = "9205138253:AAHZLT7TrQG4pEGjMJ6bBEUH3gbN3UAHS3c"
API_ID_VALUE = "35701179"
API_HASH_VALUE = "7c157ece9ec3fb07fa148d5f6c0f5f9d"
ADMIN_ID_VALUE = "8230900070"
SESSION_STRING_VALUE = "1BVtsOLoBu5OexS3OeRtiy_uzvoEObsX8T_x8HMeG_TBrCvR7YQMrWQ0yzPM-pzZYNJ-wI1PaeEAXjehQhiHYvgnmLE6suCPpyIY6Vvgto3jXYkmDhPsfwPhv9f1mU5vpRpeUvuvGMiYLwoUYtePPD_mj7fL8kUgBxYfCOQRjzZa0DC-lSmZ4NuU-A1im4Ai8c9zoAjHG-8-gcEe5kg72EsGPFD8NbnsLEBirM7fiT9ehGjf77ZpnzRuPKseJ0c2K7TsJwi2TJuNcPO20lprxKavSuFwAgRfRUlVwNHAv0zG6cEwTckj9b6TRPG0tTRFAEF6BYtg62xZGFWv-svbzgCG9jCeUn5w="


def setup_config() -> None:
    global CONFIG, admin_id

    missing = []
    if not API_ID_VALUE.isdigit():
        missing.append("API_ID")
    if not API_HASH_VALUE or API_HASH_VALUE == "PASTE_API_HASH_HERE":
        missing.append("API_HASH")
    if not ADMIN_ID_VALUE.isdigit():
        missing.append("ADMIN_ID")
    if not BOT_TOKEN or BOT_TOKEN == "PASTE_YOUR_NEW_BOT_TOKEN_HERE" or ":" not in BOT_TOKEN:
        missing.append("BOT_TOKEN")
    if not SESSION_STRING_VALUE or SESSION_STRING_VALUE == "PASTE_YOUR_NEW_SESSION_STRING_HERE":
        missing.append("SESSION_STRING")

    if missing:
        raise SystemExit(
            "Hosting configuration missing: " + ", ".join(missing) +
            ". Open bot.py and fill the one-time setup values near the top of the file."
        )

    CONFIG = {
        "api_id": int(API_ID_VALUE),
        "api_hash": API_HASH_VALUE,
        "admin_id": int(ADMIN_ID_VALUE),
    }
    admin_id = int(ADMIN_ID_VALUE)


def is_admin(event) -> bool:
    sender = getattr(event, "sender_id", None)
    return sender is not None and int(sender) == int(admin_id)


def file_details(message):
    """Return (filename, size_bytes, extension_type) for supported media."""
    media = message.media
    if not isinstance(media, (MessageMediaDocument, MessageMediaPhoto)):
        return None

    if isinstance(media, MessageMediaPhoto):
        return ("photo.jpg", 0, "PHOTO")

    doc = media.document
    size = int(getattr(doc, "size", 0) or 0)
    filename = None

    for attr in getattr(doc, "attributes", []):
        name = getattr(attr, "file_name", None)
        if name:
            filename = name
            break

    if not filename:
        mime = (getattr(doc, "mime_type", "") or "").lower()
        guessed = {
            "application/pdf": "document.pdf",
            "video/mp4": "video.mp4",
            "audio/mpeg": "audio.mp3",
            "application/zip": "archive.zip",
        }
        filename = guessed.get(mime, "telegram_file.bin")

    ext = Path(filename).suffix.lower().lstrip(".")
    kind_map = {
        "py": "PY", "php": "PHP", "html": "HTML", "htm": "HTML",
        "apk": "APK", "js": "JS", "css": "CSS", "json": "JSON",
        "zip": "ZIP", "rar": "RAR", "7z": "7Z", "txt": "TXT",
        "pdf": "PDF", "mp4": "MP4", "mkv": "MKV", "mp3": "MP3",
        "jpg": "JPG", "jpeg": "JPEG", "png": "PNG", "gif": "GIF",
        "doc": "DOC", "docx": "DOCX", "xls": "XLS", "xlsx": "XLSX",
    }
    kind = kind_map.get(ext, ext.upper() if ext else "FILE")
    return filename, size, kind


def human_size(size: int) -> str:
    if size <= 0:
        return "Unknown"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def build_caption(filename: str, size: int, kind: str) -> str:
    # New caption is generated consistently for each processed file.
    safe_name = html.escape(filename)
    size_text = html.escape(human_size(size))
    safe_kind = html.escape(kind)
    return (
        f"🐍 <b>{safe_name}</b>\n"
        "────────────────────\n"
        f"📦 Size: {size_text}    🏷️ Type: {safe_kind}\n"
        "<blockquote>✨ ᴇxᴄʟᴜsɪᴠᴇ ᴏɴ ᴛᴢ ғʀᴇᴇ ғɪʟᴇ</blockquote>"
    )


def processed_key(source_id: int, message_id: int) -> str:
    return f"{source_id}:{message_id}"


async def admin_send(text: str, **kwargs):
    if bot_client:
        try:
            await bot_client.send_message(admin_id, text, **kwargs)
        except Exception as exc:
            log.warning("Could not send admin notification: %s", exc)


async def wait_if_paused():
    while STATE.get("paused") and STATE.get("running"):
        await asyncio.sleep(1)


async def send_media_copy(message, destination, notify=True) -> bool:
    """
    Re-upload media with a fresh caption. This removes Telegram's
    forwarded-message header only for material the admin is authorized
    to copy and redistribute. Source ownership/attribution must not be
    misrepresented; use this only for your own/authorized material.
    """
    details = file_details(message)
    if not details:
        return False

    filename, size, kind = details
    caption = build_caption(filename, size, kind)
    temp_path = None

    try:
        await wait_if_paused()
        if not STATE.get("running"):
            return False

        suffix = Path(filename).suffix or ".bin"
        fd, temp_path = tempfile.mkstemp(prefix="tzsmx_", suffix=suffix)
        os.close(fd)

        await user_client.download_media(message, file=temp_path)
        if not os.path.exists(temp_path) or os.path.getsize(temp_path) == 0:
            raise RuntimeError("Downloaded file is empty or unavailable.")

        await user_client.send_file(
            entity=destination,
            file=temp_path,
            caption=caption,
            parse_mode="html",
            force_document=True,
        )

        key = processed_key(message.chat_id, message.id)
        if key not in STATE["processed"]:
            STATE["processed"].append(key)
            save_state()

        log.info("Copied %s (%s)", filename, human_size(size))
        if notify:
            await admin_send(
                "✅ File processed\n"
                f"📄 {filename}\n"
                f"📦 {human_size(size)} | 🏷️ {kind}"
            )
        return True

    except FloodWaitError as exc:
        log.warning("Telegram FloodWait: sleeping %s seconds", exc.seconds)
        await admin_send(
            f"⏳ Telegram requested a wait of {exc.seconds} seconds. "
            "Processing will resume afterward."
        )
        await asyncio.sleep(exc.seconds + 1)
        return False
    except (RPCError, OSError, RuntimeError) as exc:
        log.exception("File processing failed")
        await admin_send(f"❌ Could not process {filename}: {exc}")
        return False
    except Exception as exc:
        log.exception("Unexpected file processing error")
        await admin_send(f"❌ Unexpected error for {filename}: {exc}")
        return False
    finally:
        if temp_path:
            try:
                os.remove(temp_path)
            except OSError:
                pass


async def live_file_handler(event):
    if not STATE.get("running"):
        return
    message = event.message
    if not file_details(message):
        return
    source = STATE.get("source")
    destination = STATE.get("destination")
    if not source or not destination:
        return

    key = processed_key(message.chat_id, message.id)
    if key in STATE["processed"]:
        return

    # Serialize live and backfill processing to avoid duplicate sends.
    async with runtime_lock:
        if key in STATE["processed"] or not STATE.get("running"):
            return
        try:
            dest_entity = await user_client.get_entity(destination)
            await send_media_copy(message, dest_entity)
        except Exception as exc:
            log.exception("Live handler failed")
            await admin_send(f"❌ Live processing error: {exc}")


async def backfill_worker():
    scanned = 0
    copied = 0
    try:
        source_ref = STATE.get("source")
        destination_ref = STATE.get("destination")
        if not source_ref or not destination_ref:
            raise RuntimeError("Set both source and destination first.")

        # Resolve channel entities with the logged-in USER client, never the bot client.
        source = await user_client.get_entity(source_ref)
        destination = await user_client.get_entity(destination_ref)

        await admin_send(
            "🚀 Backfill started.\n"
            "Old media will be processed oldest-first. "
            "New arrivals are monitored at the same time."
        )

        async for message in user_client.iter_messages(source, reverse=True):
            if not STATE.get("running"):
                break
            await wait_if_paused()
            if not STATE.get("running"):
                break
            if not file_details(message):
                continue

            scanned += 1
            key = processed_key(message.chat_id, message.id)
            if key in STATE["processed"]:
                continue

            async with runtime_lock:
                if key in STATE["processed"] or not STATE.get("running"):
                    continue
                ok = await send_media_copy(message, destination, notify=False)
            if ok:
                copied += 1

            await asyncio.sleep(1.0)
            if scanned % 25 == 0:
                await admin_send(f"📊 Progress\nScanned: {scanned}\nCopied: {copied}")

        if STATE.get("running"):
            await admin_send(
                "✅ Old-file scan finished.\n"
                f"Scanned: {scanned}\nCopied: {copied}\n"
                "Live monitoring remains active."
            )
        else:
            await admin_send(f"⏹️ Task stopped.\nScanned: {scanned}\nCopied: {copied}")

    except asyncio.CancelledError:
        log.warning("Backfill task was cancelled")
        raise
    except Exception as exc:
        log.exception("Backfill failed")
        STATE["running"] = False
        STATE["paused"] = False
        await admin_send(f"❌ Backfill failed: {exc}\nTask has been stopped. Check hosting logs.")
    finally:
        save_state()


def help_text() -> str:
    return (
        f"💎 <b>{APP_NAME}</b>\n"
        "INSTANTWARE Edition\n\n"
        "নিচের Inline Button দিয়ে বট পরিচালনা করুন।\n"
        "প্রথমে Source ও Destination সেট করুন, তারপর /rights দিয়ে অনুমতি নিশ্চিত করুন।"
    )


def main_keyboard():
    """Color-coded inline control panel (Telegram-supported styles)."""
    return [
        [
            Button.inline("📥 Set Source", b"set_source", style="primary"),
            Button.inline("📤 Set Destination", b"set_dest", style="primary"),
        ],
        [
            Button.inline("🚀 Start Forward", b"start", style="success"),
            Button.inline("⏸ Pause", b"pause", style="primary"),
        ],
        [
            Button.inline("▶️ Resume", b"resume", style="success"),
            Button.inline("⏹ Stop", b"stop", style="danger"),
        ],
        [
            Button.inline("📊 Live Status", b"status", style="primary"),
            Button.inline("⚙️ Configuration", b"show", style="primary"),
        ],
        [
            Button.inline("✅ Confirm File Rights", b"rights", style="success"),
            Button.inline("ℹ️ Help", b"help"),
        ],
    ]


async def resolve_and_save(which: str, value: str):
    entity = await user_client.get_entity(value)
    entity_id = int(utils.get_peer_id(entity))
    title = getattr(entity, "title", None) or getattr(entity, "username", None) or str(entity_id)
    STATE[which] = entity_id
    save_state()
    return title, entity_id


async def command_handler(event):
    if not is_admin(event):
        return

    text = (event.raw_text or "").strip()
    if not text:
        return

    if admin_id in pending_input and not text.startswith("/"):
        field = pending_input.pop(admin_id)
        try:
            title, entity_id = await resolve_and_save(field, text)
            await event.respond(
                f"✅ {field.title()} set: {title}\nID: {entity_id}",
                buttons=main_keyboard(),
            )
        except Exception as exc:
            await event.respond(f"❌ Could not resolve channel: {exc}", buttons=main_keyboard())
        return

    parts = text.split(maxsplit=1)
    command = parts[0].split("@", 1)[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if command in ("/start", "/help"):
        await event.respond(help_text(), parse_mode="html", buttons=main_keyboard())
        return

    if command == "/rights":
        STATE["rights_confirmed"] = True
        save_state()
        await event.respond(
            "✅ Rights confirmation saved. You confirmed that the "
            "files you process are yours or you have permission to "
            "redistribute them. This does not grant access to private "
            "channels or override Telegram restrictions."
        )
        return

    if command in ("/setsource", "/setdest"):
        if not arg:
            await event.respond("Usage: " + command + " <channel id or @username>")
            return
        try:
            field = "source" if command == "/setsource" else "destination"
            title, entity_id = await resolve_and_save(field, arg)
            await event.respond(f"✅ {field.title()} set: {title}\nID: {entity_id}")
        except Exception as exc:
            await event.respond(f"❌ Could not resolve channel: {exc}")
        return

    if command == "/show":
        await event.respond(
            "⚙️ <b>Configuration</b>\n"
            f"Source: <code>{html.escape(str(STATE.get('source')))}</code>\n"
            f"Destination: <code>{html.escape(str(STATE.get('destination')))}</code>\n"
            f"Rights confirmed: {bool(STATE.get('rights_confirmed'))}",
            parse_mode="html",
        )
        return

    if command == "/startforward":
        global forward_task, live_handler_installed
        if not STATE.get("rights_confirmed"):
            await event.respond(
                "⚠️ First use /rights to confirm that you own or are "
                "authorized to redistribute the files."
            )
            return
        if not STATE.get("source") or not STATE.get("destination"):
            await event.respond("⚠️ Set source and destination first.")
            return
        if STATE["source"] == STATE["destination"]:
            await event.respond("❌ Source and destination must be different.")
            return
        if STATE.get("running"):
            await event.respond("ℹ️ A task is already running.")
            return

        try:
            source = await user_client.get_entity(STATE["source"])
            # Check destination access before starting.
            await user_client.get_entity(STATE["destination"])
            STATE["running"] = True
            STATE["paused"] = False
            save_state()

            if not live_handler_installed:
                user_client.add_event_handler(
                    live_file_handler,
                    events.NewMessage(chats=source),
                )
                live_handler_installed = True

            forward_task = asyncio.create_task(backfill_worker())
            await event.respond(
                "🚀 Forwarding started.\n"
                "Old-file scan + live monitoring are active."
            )
        except Exception as exc:
            STATE["running"] = False
            save_state()
            await event.respond(f"❌ Could not start: {exc}")
        return

    if command == "/pause":
        if not STATE.get("running"):
            await event.respond("ℹ️ No active task.")
        else:
            STATE["paused"] = True
            save_state()
            await event.respond("⏸️ Processing paused.")
        return

    if command == "/resume":
        if not STATE.get("running"):
            await event.respond("ℹ️ No active task.")
        else:
            STATE["paused"] = False
            save_state()
            await event.respond("▶️ Processing resumed.")
        return

    if command == "/stop":
        STATE["running"] = False
        STATE["paused"] = False
        save_state()
        await event.respond("⏹️ Stop requested. Current transfer will finish first.")
        return

    if command == "/status":
        status = (
            "RUNNING" if STATE.get("running") and not STATE.get("paused")
            else "PAUSED" if STATE.get("paused")
            else "STOPPED"
        )
        await event.respond(
            f"📊 <b>Status:</b> {status}\n"
            f"📥 Source: <code>{html.escape(str(STATE.get('source')))}</code>\n"
            f"📤 Destination: <code>{html.escape(str(STATE.get('destination')))}</code>\n"
            f"✅ Processed: {len(STATE.get('processed', []))}",
            parse_mode="html",
        )
        return

    await event.respond("Unknown command. Send /help.")


async def callback_handler(event):
    if event.sender_id != admin_id:
        await event.answer("Not authorized", alert=True)
        return

    action = event.data.decode("utf-8", errors="ignore")
    await event.answer()

    if action == "set_source":
        pending_input[admin_id] = "source"
        await event.respond("📥 Source Channel ID বা @username পাঠান:")
        return
    if action == "set_dest":
        pending_input[admin_id] = "destination"
        await event.respond("📤 Destination Channel ID বা @username পাঠান:")
        return
    if action == "rights":
        STATE["rights_confirmed"] = True
        save_state()
        await event.edit("✅ File rights confirmation saved.", buttons=main_keyboard())
        return
    if action == "show":
        await event.edit(
            "⚙️ <b>Configuration</b>\n"
            f"Source: <code>{html.escape(str(STATE.get('source')))}</code>\n"
            f"Destination: <code>{html.escape(str(STATE.get('destination')))}</code>\n"
            f"Rights confirmed: {bool(STATE.get('rights_confirmed'))}",
            parse_mode="html", buttons=main_keyboard(),
        )
        return
    if action == "help":
        await event.edit(help_text(), parse_mode="html", buttons=main_keyboard())
        return
    if action == "status":
        status = "RUNNING" if STATE.get("running") and not STATE.get("paused") else "PAUSED" if STATE.get("paused") else "STOPPED"
        await event.edit(
            f"📊 <b>Status:</b> {status}\n"
            f"📥 Source: <code>{html.escape(str(STATE.get('source')))}</code>\n"
            f"📤 Destination: <code>{html.escape(str(STATE.get('destination')))}</code>\n"
            f"✅ Processed: {len(STATE.get('processed', []))}",
            parse_mode="html", buttons=main_keyboard(),
        )
        return
    if action == "start":
        if not STATE.get("rights_confirmed"):
            await event.edit("⚠️ আগে Confirm File Rights চাপুন।", buttons=main_keyboard())
            return
        if not STATE.get("source") or not STATE.get("destination"):
            await event.edit("⚠️ আগে Source ও Destination সেট করুন।", buttons=main_keyboard())
            return
        if STATE["source"] == STATE["destination"]:
            await event.edit("❌ Source ও Destination আলাদা হতে হবে।", buttons=main_keyboard())
            return
        if STATE.get("running"):
            await event.edit("ℹ️ Task ইতিমধ্যে চলছে।", buttons=main_keyboard())
            return
        try:
            source_entity = await user_client.get_entity(STATE["source"])
            await user_client.get_entity(STATE["destination"])
            STATE["running"] = True
            STATE["paused"] = False
            save_state()
            if not live_handler_installed:
                user_client.add_event_handler(live_file_handler, events.NewMessage(chats=source_entity))
                globals()["live_handler_installed"] = True
            globals()["forward_task"] = asyncio.create_task(backfill_worker())
            await event.edit("🚀 Forwarding started: old-file scan + live monitoring.", buttons=main_keyboard())
        except Exception as exc:
            STATE["running"] = False
            save_state()
            await event.edit(f"❌ Start failed: {html.escape(str(exc))}", buttons=main_keyboard())
        return
    if action == "pause":
        if STATE.get("running"):
            STATE["paused"] = True
            save_state()
            msg = "⏸ Processing paused."
        else:
            msg = "ℹ️ No active task."
        await event.edit(msg, buttons=main_keyboard())
        return
    if action == "resume":
        if STATE.get("running"):
            STATE["paused"] = False
            save_state()
            msg = "▶️ Processing resumed."
        else:
            msg = "ℹ️ No active task."
        await event.edit(msg, buttons=main_keyboard())
        return
    if action == "stop":
        STATE["running"] = False
        STATE["paused"] = False
        save_state()
        await event.edit("⏹ Stop requested. Current transfer may finish first.", buttons=main_keyboard())
        return


async def main():
    global user_client, bot_client

    load_state()
    # A previous hosting crash/restart cannot resume an in-memory task.
    # Clear stale flags so the panel reports STOPPED until Start is pressed.
    STATE["running"] = False
    STATE["paused"] = False
    save_state()
    setup_config()
    bot_token = BOT_TOKEN

    user_client = TelegramClient(
        StringSession(SESSION_STRING_VALUE),
        CONFIG["api_id"],
        CONFIG["api_hash"],
        flood_sleep_threshold=60,
    )
    bot_client = TelegramClient(
        BOT_SESSION,
        CONFIG["api_id"],
        CONFIG["api_hash"],
        flood_sleep_threshold=60,
    )

    print("\nConnecting Telegram User Account from saved StringSession...")
    await user_client.connect()
    if not await user_client.is_user_authorized():
        raise SystemExit("SESSION_STRING is invalid or expired. Generate a fresh Telethon StringSession and update the hosting configuration.")
    me = await user_client.get_me()
    if getattr(me, "bot", False):
        raise SystemExit("SESSION_STRING belongs to a bot account. Generate a StringSession by logging in with your personal Telegram user account.")
    print(f"User session ready: {me.first_name} (ID: {me.id})")

    print("Connecting Telegram Control Bot...")
    await bot_client.start(bot_token=bot_token)
    bot_me = await bot_client.get_me()
    print(f"Control bot ready: @{bot_me.username or bot_me.id}")

    bot_client.add_event_handler(
        command_handler,
        events.NewMessage(incoming=True),
    )
    bot_client.add_event_handler(
        callback_handler,
        events.CallbackQuery(),
    )

    await admin_send(
        f"💎 <b>{APP_NAME}</b>\n"
        "Control bot is online.\n\n"
        "Use the buttons below to control the forwarder.",
        parse_mode="html",
        buttons=main_keyboard(),
    )

    print("\nTZSMX is online. Control it through your Telegram bot.")
    await asyncio.gather(
        user_client.run_until_disconnected(),
        bot_client.run_until_disconnected(),
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nTZSMX stopped.")
    except Exception as exc:
        log.exception("Fatal startup error: %s", exc)
        sys.exit(1)


#!/usr/bin/env python3
# ============================================================
#  PROJECT     : TZSMX AUTO FILE FORWARDER
#  DEVELOPER   : INSTANTWARE
#  TELEGRAM    : @InstantWare_dev
#  PLATFORM    : RENDER BACKGROUND WORKER
# ============================================================

import os
import json
import html
import asyncio
import logging
import tempfile

from pathlib import Path
from typing import Optional

from telethon import TelegramClient, events, utils, Button
from telethon.sessions import StringSession
from telethon.errors import FloodWaitError, RPCError
from telethon.tl.types import MessageMediaDocument, MessageMediaPhoto


# ============================================================
# CONFIGURATION
# ============================================================

APP_NAME = "TZSMX AUTO FILE FORWARDER"

STATE_PATH = Path(
    os.getenv("STATE_FILE", "tzsmx_state.json")
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("tzsmx")


CONFIG = {}

STATE = {
    "source": None,
    "destination": None,
    "running": False,
    "paused": False,
    "processed": [],
    "rights_confirmed": False
}

user_client: Optional[TelegramClient] = None
bot_client: Optional[TelegramClient] = None

forward_task: Optional[asyncio.Task] = None

live_handler_installed = False
admin_id = None

pending_input = {}

runtime_lock = asyncio.Lock()


# ============================================================
# JSON STATE MANAGEMENT
# ============================================================

def load_json(path: Path, fallback: dict) -> dict:
    try:
        if path.exists():
            with path.open("r", encoding="utf-8") as file:
                data = json.load(file)

                if isinstance(data, dict):
                    return data

    except Exception as exc:
        log.warning("Could not read %s: %s", path, exc)

    return fallback.copy()


def save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)

    temp_file = path.with_suffix(
        path.suffix + ".tmp"
    )

    with temp_file.open("w", encoding="utf-8") as file:
        json.dump(
            data,
            file,
            indent=2,
            ensure_ascii=False
        )

    temp_file.replace(path)


def load_state():
    STATE.update(
        load_json(STATE_PATH, STATE)
    )

    STATE["processed"] = list(
        STATE.get("processed", [])
    )


def save_state():
    STATE["processed"] = STATE["processed"][-10000:]

    save_json(STATE_PATH, STATE)


# ============================================================
# ENVIRONMENT CONFIGURATION
# ============================================================

def setup_config():
    global CONFIG, admin_id

    names = (
        "BOT_TOKEN",
        "API_ID",
        "API_HASH",
        "ADMIN_ID",
        "SESSION_STRING"
    )

    values = {
        name: os.getenv(name, "").strip()
        for name in names
    }

    missing = [
        name for name, value in values.items()
        if not value
    ]

    if missing:
        raise SystemExit(
            "Missing Render Environment Variables: "
            + ", ".join(missing)
        )

    try:
        api_id = int(values["API_ID"])
        admin_id = int(values["ADMIN_ID"])

    except ValueError:
        raise SystemExit(
            "API_ID and ADMIN_ID must contain numbers."
        )

    if ":" not in values["BOT_TOKEN"]:
        raise SystemExit("BOT_TOKEN format is invalid.")

    CONFIG = {
        "api_id": api_id,
        "api_hash": values["API_HASH"],
        "admin_id": admin_id,
        "bot_token": values["BOT_TOKEN"],
        "session_string": values["SESSION_STRING"]
    }


# ============================================================
# ADMIN VALIDATION
# ============================================================

def is_admin(event):
    sender = getattr(event, "sender_id", None)

    return (
        sender is not None
        and int(sender) == int(admin_id)
    )


# ============================================================
# FILE INFORMATION
# ============================================================

def file_details(message):
    media = message.media

    if not isinstance(
        media,
        (MessageMediaDocument, MessageMediaPhoto)
    ):
        return None

    if isinstance(media, MessageMediaPhoto):
        return "photo.jpg", 0, "PHOTO"

    doc = media.document

    size = int(
        getattr(doc, "size", 0) or 0
    )

    filename = next(
        (
            getattr(attribute, "file_name", None)
            for attribute in getattr(doc, "attributes", [])
            if getattr(attribute, "file_name", None)
        ),
        None
    )

    if not filename:
        mime = (
            getattr(doc, "mime_type", "") or ""
        ).lower()

        filename = {
            "application/pdf": "document.pdf",
            "video/mp4": "video.mp4",
            "audio/mpeg": "audio.mp3",
            "application/zip": "archive.zip"
        }.get(mime, "telegram_file.bin")

    ext = Path(filename).suffix.lower().lstrip(".")

    kinds = {
        "py": "PY",
        "php": "PHP",
        "html": "HTML",
        "htm": "HTML",
        "apk": "APK",
        "js": "JS",
        "css": "CSS",
        "json": "JSON",
        "zip": "ZIP",
        "rar": "RAR",
        "7z": "7Z",
        "txt": "TXT",
        "pdf": "PDF",
        "mp4": "MP4",
        "mkv": "MKV",
        "mp3": "MP3",
        "jpg": "JPG",
        "jpeg": "JPEG",
        "png": "PNG",
        "gif": "GIF",
        "doc": "DOC",
        "docx": "DOCX",
        "xls": "XLS",
        "xlsx": "XLSX"
    }

    kind = kinds.get(
        ext,
        ext.upper() if ext else "FILE"
    )

    return filename, size, kind


# ============================================================
# FILE SIZE FORMATTER
# ============================================================

def human_size(size):
    if size <= 0:
        return "Unknown"

    value = float(size)

    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}"

        value /= 1024

    return f"{value:.1f} TB"


# ============================================================
# CUSTOM FILE CAPTION
# ============================================================

def build_caption(filename, size, kind):
    return (
        f"🐍 <b>{html.escape(filename)}</b>\n"
        "────────────────────\n"
        f"📦 <b>Size:</b> {html.escape(human_size(size))}"
        f"  •  🏷️ <b>Type:</b> {html.escape(kind)}\n\n"
        '✨ <i>Exclusive on</i> '
        '<a href="https://t.me/TZ_FREE_FILE">'
        '<b>TZ FREE FILE</b></a>'
    )


# ============================================================
# PROCESSED MESSAGE TRACKER
# ============================================================

def processed_key(source_id, message_id):
    return f"{source_id}:{message_id}"


# ============================================================
# ADMIN NOTIFICATION
# ============================================================

async def admin_send(text, **kwargs):
    if bot_client:
        try:
            await bot_client.send_message(
                admin_id,
                text,
                **kwargs
            )

        except Exception as exc:
            log.warning(
                "Could not send admin notification: %s",
                exc
            )


# ============================================================
# PAUSE MANAGEMENT
# ============================================================

async def wait_if_paused():
    while (
        STATE.get("paused")
        and STATE.get("running")
    ):
        await asyncio.sleep(1)


# ============================================================
# MEDIA DOWNLOAD AND UPLOAD
# ============================================================

async def send_media_copy(
    message,
    destination,
    notify=True
):
    details = file_details(message)

    if not details:
        return False

    filename, size, kind = details

    caption = build_caption(
        filename,
        size,
        kind
    )

    temp_path = None

    try:
        await wait_if_paused()

        if not STATE.get("running"):
            return False

        fd, temp_path = tempfile.mkstemp(
            prefix="tzsmx_",
            suffix=Path(filename).suffix or ".bin"
        )

        os.close(fd)

        await user_client.download_media(
            message,
            file=temp_path
        )

        if (
            not os.path.exists(temp_path)
            or os.path.getsize(temp_path) == 0
        ):
            raise RuntimeError(
                "Downloaded file is empty or unavailable."
            )

        await user_client.send_file(
            destination,
            temp_path,
            caption=caption,
            parse_mode="html",
            force_document=True
        )

        key = processed_key(
            message.chat_id,
            message.id
        )

        if key not in STATE["processed"]:
            STATE["processed"].append(key)
            save_state()

        log.info(
            "Copied %s (%s)",
            filename,
            human_size(size)
        )

        if notify:
            await admin_send(
                f"✅ File processed\n"
                f"📄 {filename}\n"
                f"📦 {human_size(size)} | 🏷️ {kind}"
            )

        return True

    except FloodWaitError as exc:
        log.warning(
            "Telegram FloodWait: %s seconds",
            exc.seconds
        )

        await admin_send(
            f"⏳ Telegram requested a wait of "
            f"{exc.seconds} seconds."
        )

        await asyncio.sleep(exc.seconds + 1)

        return False

    except (RPCError, OSError, RuntimeError) as exc:
        log.exception("File processing failed")

        await admin_send(
            f"❌ Could not process {filename}: {exc}"
        )

        return False

    except Exception as exc:
        log.exception(
            "Unexpected file processing error"
        )

        await admin_send(
            f"❌ Unexpected error for {filename}: {exc}"
        )

        return False

    finally:
        if temp_path:
            try:
                os.remove(temp_path)

            except OSError:
                pass


# ============================================================
# LIVE FILE MONITORING
# ============================================================

async def live_file_handler(event):
    if (
        not STATE.get("running")
        or not file_details(event.message)
    ):
        return

    key = processed_key(
        event.message.chat_id,
        event.message.id
    )

    if key in STATE["processed"]:
        return

    async with runtime_lock:
        if (
            key in STATE["processed"]
            or not STATE.get("running")
        ):
            return

        try:
            destination = await user_client.get_entity(
                STATE["destination"]
            )

            await send_media_copy(
                event.message,
                destination
            )

        except Exception as exc:
            log.exception("Live handler failed")

            await admin_send(
                f"❌ Live processing error: {exc}"
            )


# ============================================================
# OLD FILE SCANNER
# ============================================================

async def backfill_worker():
    scanned = 0
    copied = 0

    try:
        source = await user_client.get_entity(
            STATE["source"]
        )

        destination = await user_client.get_entity(
            STATE["destination"]
        )

        await admin_send(
            "🚀 Backfill started.\n"
            "Old media is scanned oldest-first; "
            "new arrivals are monitored."
        )

        async for message in user_client.iter_messages(
            source,
            reverse=True
        ):

            if not STATE.get("running"):
                break

            await wait_if_paused()

            if (
                not STATE.get("running")
                or not file_details(message)
            ):
                continue

            scanned += 1

            key = processed_key(
                message.chat_id,
                message.id
            )

            if key in STATE["processed"]:
                continue

            async with runtime_lock:
                if (
                    key in STATE["processed"]
                    or not STATE.get("running")
                ):
                    continue

                ok = await send_media_copy(
                    message,
                    destination,
                    notify=False
                )

            copied += int(ok)

            await asyncio.sleep(1)

            if scanned % 25 == 0:
                await admin_send(
                    f"📊 Progress\n"
                    f"Scanned: {scanned}\n"
                    f"Copied: {copied}"
                )

        if STATE.get("running"):
            await admin_send(
                f"✅ Old-file scan finished.\n"
                f"Scanned: {scanned}\n"
                f"Copied: {copied}\n"
                f"Live monitoring remains active."
            )

        else:
            await admin_send(
                f"⏹️ Task stopped.\n"
                f"Scanned: {scanned}\n"
                f"Copied: {copied}"
            )

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.exception("Backfill failed")

        STATE["running"] = False
        STATE["paused"] = False

        await admin_send(
            f"❌ Backfill failed: {exc}\n"
            f"Task stopped. Check Render logs."
        )

    finally:
        save_state()


# ============================================================
# HELP MESSAGE
# ============================================================

def help_text():
    return (
        f"💎 <b>{APP_NAME}</b>\n"
        "INSTANTWARE Edition\n\n"
        "নিচের Inline Button দিয়ে বট পরিচালনা করুন। "
        "প্রথমে Source ও Destination সেট করুন, "
        "তারপর Confirm File Rights চাপুন। "
        "শুধু নিজের বা অনুমতিপ্রাপ্ত ফাইল ব্যবহার করুন।"
    )


# ============================================================
# INLINE KEYBOARD
# ============================================================

def main_keyboard():
    return [
        [
            Button.inline(
                "📥 Set Source",
                b"set_source",
                style="primary"
            ),
            Button.inline(
                "📤 Set Destination",
                b"set_dest",
                style="primary"
            )
        ],
        [
            Button.inline(
                "🚀 Start Forward",
                b"start",
                style="success"
            ),
            Button.inline(
                "⏸ Pause",
                b"pause",
                style="primary"
            )
        ],
        [
            Button.inline(
                "▶️ Resume",
                b"resume",
                style="success"
            ),
            Button.inline(
                "⏹ Stop",
                b"stop",
                style="danger"
            )
        ],
        [
            Button.inline(
                "📊 Live Status",
                b"status",
                style="primary"
            ),
            Button.inline(
                "⚙️ Configuration",
                b"show",
                style="primary"
            )
        ],
        [
            Button.inline(
                "✅ Confirm File Rights",
                b"rights",
                style="success"
            ),
            Button.inline(
                "ℹ️ Help",
                b"help"
            )
        ]
    ]


# ============================================================
# SOURCE / DESTINATION SETUP
# ============================================================

async def resolve_and_save(which, value):
    entity = await user_client.get_entity(value)

    entity_id = int(
        utils.get_peer_id(entity)
    )

    title = (
        getattr(entity, "title", None)
        or getattr(entity, "username", None)
        or str(entity_id)
    )

    STATE[which] = entity_id

    save_state()

    return title, entity_id


# ============================================================
# START FORWARDING
# ============================================================

async def start_forward(event):
    global forward_task
    global live_handler_installed

    if not STATE.get("rights_confirmed"):
        await event.respond(
            "⚠️ আগে Confirm File Rights চাপুন বা /rights দিন."
        )
        return

    if (
        not STATE.get("source")
        or not STATE.get("destination")
    ):
        await event.respond(
            "⚠️ আগে Source ও Destination সেট করুন."
        )
        return

    if STATE["source"] == STATE["destination"]:
        await event.respond(
            "❌ Source ও Destination আলাদা হতে হবে."
        )
        return

    if STATE.get("running"):
        await event.respond(
            "ℹ️ একটি Task ইতিমধ্যে চলছে."
        )
        return

    try:
        source = await user_client.get_entity(
            STATE["source"]
        )

        await user_client.get_entity(
            STATE["destination"]
        )

        if live_handler_installed:
            user_client.remove_event_handler(
                live_file_handler
            )

        user_client.add_event_handler(
            live_file_handler,
            events.NewMessage(chats=source)
        )

        live_handler_installed = True

        STATE["running"] = True
        STATE["paused"] = False

        save_state()

        forward_task = asyncio.create_task(
            backfill_worker()
        )

        await event.respond(
            "🚀 Forwarding started: "
            "old-file scan + live monitoring."
        )

    except Exception as exc:
        STATE["running"] = False

        save_state()

        await event.respond(
            f"❌ Could not start: {html.escape(str(exc))}"
        )


# ============================================================
# BOT COMMAND HANDLER
# ============================================================

async def command_handler(event):
    if not is_admin(event):
        return

    text = (event.raw_text or "").strip()

    if not text:
        return

    if admin_id in pending_input and not text.startswith("/"):
        field = pending_input.pop(admin_id)

        try:
            title, entity_id = await resolve_and_save(
                field,
                text
            )

            await event.respond(
                f"✅ {field.title()} set: {title}\n"
                f"ID: {entity_id}",
                buttons=main_keyboard()
            )

        except Exception as exc:
            await event.respond(
                f"❌ Could not resolve channel: {exc}",
                buttons=main_keyboard()
            )

        return

    parts = text.split(maxsplit=1)

    command = parts[0].split("@", 1)[0].lower()

    arg = (
        parts[1].strip()
        if len(parts) > 1
        else ""
    )

    if command in ("/start", "/help"):
        await event.respond(
            help_text(),
            parse_mode="html",
            buttons=main_keyboard()
        )
        return

    if command == "/rights":
        STATE["rights_confirmed"] = True

        save_state()

        await event.respond(
            "✅ Rights confirmation saved. "
            "Confirm only files you own or are authorized to redistribute."
        )
        return

    if command in ("/setsource", "/setdest"):
        if not arg:
            await event.respond(
                "Usage: " + command
                + " <channel id or @username>"
            )
            return

        try:
            field = (
                "source"
                if command == "/setsource"
                else "destination"
            )

            title, entity_id = await resolve_and_save(
                field,
                arg
            )

            await event.respond(
                f"✅ {field.title()} set: {title}\n"
                f"ID: {entity_id}"
            )

        except Exception as exc:
            await event.respond(
                f"❌ Could not resolve channel: {exc}"
            )

        return

    if command == "/show":
        await event.respond(
            f"⚙️ <b>Configuration</b>\n"
            f"Source: <code>{html.escape(str(STATE['source']))}</code>\n"
            f"Destination: <code>{html.escape(str(STATE['destination']))}</code>\n"
            f"Rights confirmed: {bool(STATE['rights_confirmed'])}",
            parse_mode="html"
        )
        return

    if command == "/startforward":
        await start_forward(event)
        return

    if command == "/pause":
        if STATE.get("running"):
            STATE["paused"] = True
            save_state()
            msg = "⏸️ Processing paused."

        else:
            msg = "ℹ️ No active task."

        await event.respond(msg)
        return

    if command == "/resume":
        if STATE.get("running"):
            STATE["paused"] = False
            save_state()
            msg = "▶️ Processing resumed."

        else:
            msg = "ℹ️ No active task."

        await event.respond(msg)
        return

    if command == "/stop":
        STATE["running"] = False
        STATE["paused"] = False

        save_state()

        await event.respond(
            "⏹ Stop requested. "
            "Current transfer may finish first."
        )
        return

    if command == "/status":
        status = (
            "RUNNING"
            if STATE.get("running") and not STATE.get("paused")
            else "PAUSED"
            if STATE.get("paused")
            else "STOPPED"
        )

        await event.respond(
            f"📊 <b>Status:</b> {status}\n"
            f"📥 Source: <code>{html.escape(str(STATE['source']))}</code>\n"
            f"📤 Destination: <code>{html.escape(str(STATE['destination']))}</code>\n"
            f"✅ Processed: {len(STATE['processed'])}",
            parse_mode="html"
        )
        return

    await event.respond(
        "Unknown command. Send /help."
    )


# ============================================================
# INLINE CALLBACK HANDLER
# ============================================================

async def callback_handler(event):
    if event.sender_id != admin_id:
        await event.answer(
            "Not authorized",
            alert=True
        )
        return

    action = event.data.decode(
        "utf-8",
        errors="ignore"
    )

    await event.answer()

    if action == "set_source":
        pending_input[admin_id] = "source"

        await event.respond(
            "📥 Source Channel ID বা @username পাঠান:"
        )
        return

    if action == "set_dest":
        pending_input[admin_id] = "destination"

        await event.respond(
            "📤 Destination Channel ID বা @username পাঠান:"
        )
        return

    if action == "rights":
        STATE["rights_confirmed"] = True

        save_state()

        await event.edit(
            "✅ File rights confirmation saved.",
            buttons=main_keyboard()
        )
        return

    if action == "help":
        await event.edit(
            help_text(),
            parse_mode="html",
            buttons=main_keyboard()
        )
        return

    if action == "show":
        await event.edit(
            f"⚙️ <b>Configuration</b>\n"
            f"Source: <code>{html.escape(str(STATE['source']))}</code>\n"
            f"Destination: <code>{html.escape(str(STATE['destination']))}</code>\n"
            f"Rights confirmed: {bool(STATE['rights_confirmed'])}",
            parse_mode="html",
            buttons=main_keyboard()
        )
        return

    if action == "status":
        status = (
            "RUNNING"
            if STATE.get("running") and not STATE.get("paused")
            else "PAUSED"
            if STATE.get("paused")
            else "STOPPED"
        )

        await event.edit(
            f"📊 <b>Status:</b> {status}\n"
            f"📥 Source: <code>{html.escape(str(STATE['source']))}</code>\n"
            f"📤 Destination: <code>{html.escape(str(STATE['destination']))}</code>\n"
            f"✅ Processed: {len(STATE['processed'])}",
            parse_mode="html",
            buttons=main_keyboard()
        )
        return

    if action == "start":

        class Adapter:
            async def respond(self, message):
                await event.edit(
                    message,
                    buttons=main_keyboard()
                )

        await start_forward(Adapter())
        return

    if action == "pause":
        if STATE.get("running"):
            STATE["paused"] = True
            save_state()

            msg = "⏸ Processing paused."

        else:
            msg = "ℹ️ No active task."

        await event.edit(
            msg,
            buttons=main_keyboard()
        )
        return

    if action == "resume":
        if STATE.get("running"):
            STATE["paused"] = False
            save_state()

            msg = "▶️ Processing resumed."

        else:
            msg = "ℹ️ No active task."

        await event.edit(
            msg,
            buttons=main_keyboard()
        )
        return

    if action == "stop":
        STATE["running"] = False
        STATE["paused"] = False

        save_state()

        await event.edit(
            "⏹ Stop requested. "
            "Current transfer may finish first.",
            buttons=main_keyboard()
        )
        return


# ============================================================
# MAIN APPLICATION
# ============================================================

async def main():
    global user_client
    global bot_client

    setup_config()
    load_state()

    # Reset runtime status after worker restart.
    STATE["running"] = False
    STATE["paused"] = False

    save_state()

    # Telegram user client.
    user_client = TelegramClient(
        StringSession(CONFIG["session_string"]),
        CONFIG["api_id"],
        CONFIG["api_hash"],
        flood_sleep_threshold=60
    )

    # Telegram control bot client.
    bot_client = TelegramClient(
        "tzsmx_control_bot",
        CONFIG["api_id"],
        CONFIG["api_hash"],
        flood_sleep_threshold=60
    )

    log.info(
        "Connecting Telegram user account..."
    )

    await user_client.connect()

    if not await user_client.is_user_authorized():
        raise SystemExit(
            "SESSION_STRING is invalid or expired. "
            "Generate a fresh user StringSession."
        )

    me = await user_client.get_me()

    if getattr(me, "bot", False):
        raise SystemExit(
            "SESSION_STRING must belong to your own "
            "Telegram user account, not a bot account."
        )

    log.info(
        "User session ready: %s (ID: %s)",
        me.first_name,
        me.id
    )

    await bot_client.start(
        bot_token=CONFIG["bot_token"]
    )

    bot_me = await bot_client.get_me()

    log.info(
        "Control bot ready: @%s",
        bot_me.username or bot_me.id
    )

    # Register bot handlers.
    bot_client.add_event_handler(
        command_handler,
        events.NewMessage(incoming=True)
    )

    bot_client.add_event_handler(
        callback_handler,
        events.CallbackQuery()
    )

    # Send startup notification.
    await admin_send(
        f"💎 <b>{APP_NAME}</b>\n"
        "Control bot is online.\n\n"
        "Use the buttons below.",
        parse_mode="html",
        buttons=main_keyboard()
    )

    log.info(
        "TZSMX is online. Control it through Telegram."
    )

    await asyncio.gather(
        user_client.run_until_disconnected(),
        bot_client.run_until_disconnected()
    )


# ============================================================
# APPLICATION ENTRY POINT
# ============================================================

if __name__ == "__main__":

    try:
        asyncio.run(main())

    except KeyboardInterrupt:
        log.info("TZSMX stopped.")

    except Exception:
        log.exception("Fatal startup error")
        raise

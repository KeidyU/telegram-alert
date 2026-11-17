"""
Telegram BDV alert monitor.

Listens to one specific Telegram chat in real time (via Telethon, using your
own Telegram *user* account, not a bot) and fires a Windows toast
notification + an audible alert the instant a message matches the alert
rule (see message_matches() below and config.TARGET_BANK_CODES).

First-run: you'll be prompted in the terminal for your phone number and the
login code Telegram sends you (see README.md). After that, a .session file
stores your login so you won't be asked again -- keep that file private,
it grants full access to your Telegram account.

Usage:
    python main.py                 Start monitoring the configured chat.
    python main.py --list-chats    Print all your dialogs (name + numeric ID)
                                    so you can find the right TELEGRAM_CHAT_ID.
"""

import argparse
import asyncio
import os
import re
import sys
import threading
import time
import unicodedata
import webbrowser
from datetime import datetime, timezone

from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.tl.functions.account import UpdateStatusRequest

import config
from windows_toasts import Toast, WindowsToaster

try:
    import winsound
except ImportError:  # pragma: no cover - this script is Windows-only
    winsound = None

# --- Behavior toggles -----------------------------------------------------
# Open the Banco de Venezuela site in your default browser when a match hits.
OPEN_BROWSER_ON_MATCH = True

# How many times to repeat the alert sound (extra loud/urgent on top of the
# toast's own notification sound).
ALERT_SOUND_REPEATS = 3

# Telegram doesn't reliably push updates from large channels in real time, so
# we also poll the channel for new messages every N seconds and alert on
# whichever path (push or poll) sees a message first.
POLL_INTERVAL_SECONDS = 2
# Upper bound for the poll interval after backing off on FloodWaitError.
POLL_INTERVAL_MAX_SECONDS = 10

# How often to re-mark the account as "online"; Telegram prioritizes update
# delivery to online sessions.
ONLINE_PING_SECONDS = 60


def normalize_text(text: str) -> str:
    """Lowercase and strip accents, so 'INTERVENCIÓN' and 'intervencion'
    compare equal."""
    text = text.lower()
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


# --- Alert rule ------------------------------------------------------------
# A message is an alert only if it contains ACTIVO/ACTIVA, contains
# INTERVENCION, and mentions one of the target banks (config.py ->
# TARGET_BANK_CODES, backed by bancos.txt) -- AND does NOT contain
# CERRADO/CERRADA anywhere (strict: that always disqualifies the message,
# no matter what else it says). All comparisons are case/accent-insensitive
# via normalize_text().
_ACTIVE_RE = re.compile(r"\bactiv[oa]\b")
_CLOSED_RE = re.compile(r"\bcerrad[oa]\b")
# Matches both "INTERVENCIÓN" and "INTERVENCION". normalize_text() already
# strips accents before this runs, but the [oó] alternative is kept as a
# belt-and-suspenders guard against any Unicode edge case.
_INTERVENCION_RE = re.compile(r"\bintervenci[oó]n\b")

_BANK_TERMS = [normalize_text(t) for t in config.get_target_bank_terms()]
_BANK_RE = re.compile(r"\b(?:" + "|".join(re.escape(t) for t in _BANK_TERMS) + r")\b") if _BANK_TERMS else None


def message_matches(text: str) -> bool:
    if not text or _BANK_RE is None:
        return False

    norm = normalize_text(text)

    if _CLOSED_RE.search(norm):
        return False  # strict: CERRADO/CERRADA anywhere disqualifies the message

    return bool(
        _ACTIVE_RE.search(norm)
        and _INTERVENCION_RE.search(norm)
        and _BANK_RE.search(norm)
    )


def play_alert_sound():
    """Play a loud, repeating system alert sound in a background thread so
    it doesn't block the Telethon event loop."""
    if winsound is None:
        return

    def _play():
        for _ in range(ALERT_SOUND_REPEATS):
            winsound.PlaySound("SystemExclamation", winsound.SND_ALIAS)

    threading.Thread(target=_play, daemon=True).start()


_toaster = WindowsToaster("BDV Alert Monitor")


def show_notification(message_text: str):
    toast = Toast()
    toast.text_fields = ["🚨 BDV ACTIVA — COMPRA YA", message_text]
    _toaster.show_toast(toast)


def handle_match(message_text: str):
    """Fire the alert. Sound goes first (most urgent), and the toast and
    browser run in background threads so nothing here blocks the Telethon
    event loop."""
    t0 = time.perf_counter()
    play_alert_sound()
    threading.Thread(target=show_notification, args=(message_text,), daemon=True).start()
    if OPEN_BROWSER_ON_MATCH:
        threading.Thread(target=webbrowser.open, args=(config.BDV_URL,), daemon=True).start()

    print("\n=== MATCH ===")
    print(message_text)
    print(f"(alert dispatched in {(time.perf_counter() - t0) * 1000:.0f} ms)")
    print("=============\n")


def _log_lag(message, path: str):
    """Log how long after Telegram's server timestamp we saw this message,
    to tell Telegram delivery delay apart from local delay."""
    sent = message.edit_date if path == "edit" and message.edit_date else message.date
    now = datetime.now(timezone.utc)
    lag = (now - sent).total_seconds() if sent else float("nan")
    print(f"[{now:%H:%M:%S}] msg={message.id} path={path} lag={lag:.1f}s")


async def list_chats(client: TelegramClient):
    """Print every dialog (chat/group/channel) with its name and numeric ID,
    to help you find the right value for TELEGRAM_CHAT_ID in .env."""
    print(f"{'ID':>16}  Name")
    print("-" * 60)
    async for dialog in client.iter_dialogs():
        print(f"{dialog.id:>16}  {dialog.name}")


async def run_monitor(client: TelegramClient, chat_id):
    entity = await client.get_entity(chat_id)
    chat_name = getattr(entity, "title", None) or getattr(entity, "username", None) or str(chat_id)
    print(f"Monitoring chat: {chat_name} ({chat_id})")
    print(f"Watching banks: {', '.join(config.TARGET_BANK_CODES)}")
    print("Rule: (ACTIVO|ACTIVA) + INTERVENCION + <bank>, excluding CERRADO/CERRADA")
    print(f"Delivery: push + edits + polling every {POLL_INTERVAL_SECONDS}s")
    print("Waiting for messages... (Ctrl+C to stop)\n")

    # A message can reach us by push, by poll and again as an edit; alert once.
    alerted_ids = set()
    # Newest message id seen by any path, so the poller only fetches newer ones.
    latest = await client.get_messages(entity, limit=1)
    state = {"last_seen_id": latest[0].id if latest else 0}

    def process(message, path: str):
        _log_lag(message, path)
        if path != "edit":
            state["last_seen_id"] = max(state["last_seen_id"], message.id)
        if message.id in alerted_ids:
            return
        text = message.raw_text or ""
        if message_matches(text):
            alerted_ids.add(message.id)
            handle_match(text)

    @client.on(events.NewMessage(chats=chat_id))
    async def _on_new(event):
        process(event.message, "push")

    # Channels often post a message and then edit it into "ACTIVA".
    @client.on(events.MessageEdited(chats=chat_id))
    async def _on_edit(event):
        process(event.message, "edit")

    async def poll_loop():
        interval = POLL_INTERVAL_SECONDS
        while True:
            await asyncio.sleep(interval)
            try:
                messages = await client.get_messages(entity, limit=5, min_id=state["last_seen_id"])
            except FloodWaitError as e:
                interval = min(interval * 2, POLL_INTERVAL_MAX_SECONDS)
                print(f"[poll] FloodWait {e.seconds}s; poll interval now {interval}s")
                await asyncio.sleep(e.seconds)
                continue
            except Exception as e:  # keep polling through transient errors
                print(f"[poll] error: {e!r}")
                continue
            for message in reversed(messages):  # oldest first
                if message.id > state["last_seen_id"]:
                    process(message, "poll")

    async def online_loop():
        while True:
            try:
                await client(UpdateStatusRequest(offline=False))
            except Exception as e:
                print(f"[online] error: {e!r}")
            await asyncio.sleep(ONLINE_PING_SECONDS)

    tasks = [asyncio.ensure_future(poll_loop()), asyncio.ensure_future(online_loop())]
    try:
        await client.run_until_disconnected()
    finally:
        for task in tasks:
            task.cancel()


def main():
    parser = argparse.ArgumentParser(description="Telegram BDV alert monitor")
    parser.add_argument(
        "--list-chats",
        action="store_true",
        help="Print all your dialogs with their numeric IDs, then exit.",
    )
    args = parser.parse_args()

    api_id = config.get_api_id()
    api_hash = config.get_api_hash()

    # Absolute path so the login is found no matter which folder the exe is
    # launched from (double-click, shortcut, terminal).
    session_path = os.path.join(config.BASE_DIR, config.SESSION_NAME)
    client = TelegramClient(session_path, api_id, api_hash)

    with client:
        if args.list_chats:
            client.loop.run_until_complete(list_chats(client))
        else:
            chat_id = config.get_chat_id()
            client.loop.run_until_complete(run_monitor(client, chat_id))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
        sys.exit(0)
    except SystemExit as e:
        # When the .exe is double-clicked, keep the console open long enough
        # to read the error before the window closes.
        if getattr(sys, "frozen", False) and e.code not in (0, None):
            try:
                input("Press Enter to exit...")
            except EOFError:
                pass
        raise

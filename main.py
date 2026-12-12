"""
Telegram BDV alert monitor.

Listens to one specific Telegram chat in real time (via Telethon, using your
own Telegram *user* account, not a bot) and reacts the instant a message
matches the alert rule (see message_matches() below and
config.TARGET_BANK_CODES). ALERT_MODE in .env picks the reaction: a Windows
toast + audible alert ("windows"), a POST to the n8n webhook that notifies
subscribers on their phones ("mobile"), or both.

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

import httpx
from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.tl.functions.account import UpdateStatusRequest

import config

# Windows-only pieces; missing on the Linux VPS, where only ALERT_MODE=mobile
# makes sense.
try:
    from windows_toasts import Toast, WindowsToaster
except ImportError:  # pragma: no cover - not on Windows
    Toast = WindowsToaster = None

try:
    import winsound
except ImportError:  # pragma: no cover - not on Windows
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

# ALERT_MODE=mobile: per-attempt timeout for the n8n webhook POST (one retry).
WEBHOOK_TIMEOUT_SECONDS = 3

# ALERT_MODE=mobile: how often to send a "still alive" health event through
# the webhook, so a silently dead listener gets noticed.
HEARTBEAT_HOURS = 24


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


# Normalized bank term (code or full name) -> bank code, so the webhook
# payload always names the bank by its code.
_TERM_TO_CODE = {}
for _code in config.TARGET_BANK_CODES:
    _TERM_TO_CODE[normalize_text(_code)] = _code
    if _code in config.BANCOS:
        _TERM_TO_CODE[normalize_text(config.BANCOS[_code])] = _code


def matched_bank(text: str):
    """Code of the first target bank mentioned in text, or None."""
    if _BANK_RE is None:
        return None
    m = _BANK_RE.search(normalize_text(text))
    return _TERM_TO_CODE.get(m.group(0), m.group(0).upper()) if m else None


def play_alert_sound():
    """Play a loud, repeating system alert sound in a background thread so
    it doesn't block the Telethon event loop."""
    if winsound is None:
        return

    def _play():
        for _ in range(ALERT_SOUND_REPEATS):
            winsound.PlaySound("SystemExclamation", winsound.SND_ALIAS)

    threading.Thread(target=_play, daemon=True).start()


_toaster = WindowsToaster("BDV Alert Monitor") if WindowsToaster else None


def show_notification(message_text: str):
    if _toaster is None:
        return
    toast = Toast()
    toast.text_fields = ["🚨 BDV ACTIVA — COMPRA YA", message_text]
    _toaster.show_toast(toast)


class Webhook:
    """POSTs JSON events to the n8n webhook with the shared-secret header.
    n8n branches on payload["type"]: "alert" goes to subscribers, "health"
    to the operator."""

    def __init__(self, url: str, secret: str):
        self.url = url
        self.headers = {"X-Alert-Secret": secret}
        self.client = httpx.AsyncClient(timeout=WEBHOOK_TIMEOUT_SECONDS)

    async def post(self, payload: dict):
        for attempt in (1, 2):
            t0 = time.perf_counter()
            try:
                r = await self.client.post(self.url, json=payload, headers=self.headers)
            except httpx.HTTPError as e:
                error = repr(e)
            else:
                ms = (time.perf_counter() - t0) * 1000
                if r.status_code < 500:
                    print(f"[webhook] {payload['type']} -> HTTP {r.status_code} in {ms:.0f} ms")
                    return
                error = f"HTTP {r.status_code}"
            print(f"[webhook] {payload['type']} attempt {attempt} failed: {error}")

    async def aclose(self):
        await self.client.aclose()


def handle_match(message, modes: set, webhook):
    """Fire the alert on every configured path. Sound goes first (most
    urgent); the toast, browser and webhook POST all run in the background
    so nothing here blocks the Telethon event loop."""
    message_text = message.raw_text or ""
    t0 = time.perf_counter()
    if "windows" in modes:
        play_alert_sound()
        threading.Thread(target=show_notification, args=(message_text,), daemon=True).start()
        if OPEN_BROWSER_ON_MATCH:
            threading.Thread(target=webbrowser.open, args=(config.BDV_URL,), daemon=True).start()
    if "mobile" in modes:
        asyncio.ensure_future(webhook.post({
            "type": "alert",
            "bank": matched_bank(message_text),
            "message": message_text,
            "message_id": message.id,
            "posted_at": message.date.isoformat() if message.date else None,
        }))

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
    # Validate the alert config before touching Telegram, so a bad .env
    # fails fast.
    modes = config.get_alert_modes()
    webhook = None
    if "mobile" in modes:
        webhook = Webhook(config.get_alert_webhook_url(), config.get_webhook_secret())
    if "windows" in modes and (_toaster is None or winsound is None):
        print("WARNING: ALERT_MODE includes 'windows' but this isn't Windows; "
              "no toast or sound will play.")

    entity = await client.get_entity(chat_id)
    chat_name = getattr(entity, "title", None) or getattr(entity, "username", None) or str(chat_id)
    print(f"Monitoring chat: {chat_name} ({chat_id})")
    print(f"Watching banks: {', '.join(config.TARGET_BANK_CODES)}")
    print("Rule: (ACTIVO|ACTIVA) + INTERVENCION + <bank>, excluding CERRADO/CERRADA")
    print(f"Delivery: push + edits + polling every {POLL_INTERVAL_SECONDS}s")
    print(f"Alert mode: {', '.join(sorted(modes))}")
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
            handle_match(message, modes, webhook)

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

    async def heartbeat_loop():
        while True:
            await asyncio.sleep(HEARTBEAT_HOURS * 3600)
            await webhook.post({
                "type": "health",
                "event": "heartbeat",
                "last_message_id": state["last_seen_id"],
            })

    tasks = [asyncio.ensure_future(poll_loop()), asyncio.ensure_future(online_loop())]
    if webhook:
        # "started" also fires after every systemd restart.
        tasks.append(asyncio.ensure_future(webhook.post({"type": "health", "event": "started", "chat": chat_name})))
        tasks.append(asyncio.ensure_future(heartbeat_loop()))
    try:
        await client.run_until_disconnected()
    finally:
        for task in tasks:
            task.cancel()
        if webhook:
            await webhook.aclose()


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

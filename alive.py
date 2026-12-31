"""Looks from outside whether the bot works, and tells whoever looks after it on Telegram. autostart.ps1 runs it every three minutes.
It can't warn while the PC is off; it says so afterwards."""

import json
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import httpx
from dotenv import load_dotenv

HERE = Path(__file__).parent
MISSED = timedelta(minutes=15)  # it didn't run itself for this long
LONG = timedelta(minutes=10)  # trouble that couldn't be told at the time is still worth telling
OFF = "the PC was off, or nobody had signed in to Windows"


def answer(url: str) -> httpx.Response | None:
    """None if there is no useful one. The error isn't printed, as it would show the token."""
    try:
        reply = httpx.get(url, timeout=10)
    except httpx.HTTPError:
        return None
    return reply if reply.is_success or reply.status_code == 503 else None  # 503: the dashboard has too many visitors


def trouble(telegram: str) -> list[str]:
    found, updates, outside = [], answer(f"{telegram}/getWebhookInfo"), os.getenv("DASHBOARD_URL", "").strip().rstrip("/")
    if not answer("http://127.0.0.1:8000/static/icon.svg"):
        found.append("the bot and the dashboard don't answer")
    elif updates and updates.json().get("result", {}).get("pending_update_count"):
        found.append("the bot doesn't pick up messages")
    if not updates:
        found.append("Telegram can't be reached from this PC")
    elif outside.lower().startswith("https:") and "the bot and the dashboard don't answer" not in found and not answer(f"{outside}/static/icon.svg"):
        found.append("phones can't open the dashboard, so Tailscale may be off")
    if not answer(f"{os.getenv('OLLAMA_URL', 'http://127.0.0.1:11434')}/api/version"):
        found.append("no tickets can be written, as Ollama isn't running")
    return found


def whom(before: list[int]) -> list[int]:
    """The chats of those named in ALERTS_TO, or of every super admin. The same as before if the database can't be read: that may be the trouble."""
    names = [name.strip().lower() for name in os.getenv("ALERTS_TO", "").split(",")]
    try:
        db = sqlite3.connect(f"{(HERE / 'tickets.db').as_uri()}?mode=ro", uri=True, timeout=5)
        try:
            people = db.execute("SELECT name, telegram_id, role FROM people WHERE active AND telegram_id IS NOT NULL").fetchall()
        finally:
            db.close()
    except sqlite3.Error:
        return before
    return [chat for name, chat, _ in people if name.lower() in names] or [chat for _, chat, role in people if role == "super"]


def send(telegram: str, chats: list[int], text: str) -> bool:
    """True if it reached somebody."""
    reached = False
    for chat in chats:
        try:
            reached |= httpx.post(f"{telegram}/sendMessage", json={"chat_id": chat, "text": text}, timeout=10).is_success
        except httpx.HTTPError:
            pass
    return reached


def look(now: datetime) -> None:
    telegram, file = f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}", HERE / "alive.json"
    try:
        was = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        was = {}
    found, chats = trouble(telegram), whom(was.get("chats", []))
    since, last, seen, told = was.get("since"), was.get("last", []), was.get("seen", []), was.get("told", [])
    if was and now - datetime.fromisoformat(was["checked"]) > MISSED:
        since, last, seen = since or was["checked"], [], [*seen, OFF]
    if found:
        since = since or now.isoformat()
    sure = [one for one in found if one in last]  # twice in a row, or every restart would be an alarm
    seen, fresh = list(dict.fromkeys(seen + sure)), [one for one in sure if one not in told]
    start, text = datetime.fromisoformat(since) if since else now, ""
    if fresh:
        text = f"🔴 Ticket bot, since {start:%H:%M}: {', and '.join(fresh)}. I'll write when it works again. If that takes long, restart the PC and sign in to Windows."
    elif not found and (told or OFF in seen or now - start > LONG):
        minutes = int((now - start).total_seconds() // 60)
        first, end = (f"{day:%a} {day.day} {day:%b} {day:%H:%M}" for day in (start, now))
        text = f"🟢 The ticket bot works again. From {first} to {end} ({f'{minutes // 60} h ' if minutes > 59 else ''}{minutes % 60} min) the trouble was: {', and '.join(seen or last)}."
    said = not text or send(telegram, chats, text)
    state = {"checked": now.isoformat(), "chats": chats}
    if found or not said:
        state |= {"since": since, "last": found, "seen": seen, "told": told + fresh * said}
    file.write_text(json.dumps(state), encoding="utf-8")


if __name__ == "__main__":
    load_dotenv(HERE / ".env")
    if os.getenv("TELEGRAM_BOT_TOKEN"):
        look(datetime.now())

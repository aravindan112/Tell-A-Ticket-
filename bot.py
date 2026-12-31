"""Telegram bot: voice note in, ticket out, sent privately to the person who will do it."""

import asyncio
import csv
import functools
import html
import io
import json
import logging
import os
import re
import socket
import sqlite3
import sys
import threading
import time
from collections import defaultdict
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

import httpx
from dotenv import load_dotenv
from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, MenuButtonDefault, MenuButtonWebApp, Message, ReplyParameters, Update, WebAppInfo
from telegram.constants import ChatAction
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)
from telegram.request import HTTPXRequest

import daily
import guard
import moves
import store
import ticket as tk
import web

log = logging.getLogger("bot")
Context = ContextTypes.DEFAULT_TYPE
CHECK_AGAIN = (0, 5, 20)  # seconds before each try, while the writing model isn't answering
MAX_FILE = 20_000_000  # Telegram lets bots fetch files up to 20 MB
MAX_SECONDS = 600  # longer notes could overflow the model's 8192-token window and lose text
PROGRAMS_SHOWN = 3
NAMES_SHOWN = 24  # Telegram refuses a message with more than 100 buttons
CHECK_SECONDS = 3
DRAFT_ACTIONS = ("confirm", "edit", "cancel", "program")
CARD_MOST = 3900  # Telegram refuses a message over 4096 characters, as size() counts them
CUT = "… (the rest is on the dashboard)"
TIMERS = set()  # asyncio forgets tasks nobody holds
WORK_STATUS = {"todo": "assigned", "start": "in_progress", "block": "blocked", "done": "done"}
COLOURS = {"start": "primary", "block": "danger", "delete": "danger", "done": "success", "confirm": "success"}  # older Telegram apps show them all alike
NOW = "● "  # before the status a ticket has
SAY_FOR_EXAMPLE = "“ticket 15 is done” or “move 15 to in progress”"
# questions the bot asks; a reply to one of them says what the answer is for
CHANGE, WHO, WHY = "What should change?", "Who should do this?", "What are you waiting for?"
BLOCKED = "blocked the bot"
TAPS_A_MINUTE = 40  # more than this from one person is a stuck phone or someone playing
VOICE_WAITING = 10  # voice notes of one person that may wait to be written
HANGS = 10  # half-minute checks in a row without an answer before the bot restarts itself
MODELS = asyncio.Lock()  # the graphics card fits one note at a time; others wait their turn
WRITING = defaultdict(asyncio.Lock)  # by ticket: corrections are applied one after the other, never to an old version
HEARING = defaultdict(asyncio.Lock)  # by person: voice notes are taken in the order they came, as one can be about the one before
LISTENING = defaultdict(int)  # voice notes being heard or waiting for it, by person
SENDING = asyncio.Lock()  # whoever sends, moves or removes a card holds this, so none is sent twice


def help_text(me: sqlite3.Row) -> str:
    if store.directs(me):
        when = "" if store.full(me) else " You give work to your own team, and hear when one of them is blocked."
        return (
            "Send me a voice note about one task and I'll turn it into a ticket. Say who should do it, for which program, how "
            "urgent it is and when it's due. If something is missing or wrong, just say it with the ticket's number: “ATLAS-19, high priority, by Friday”. "
            "To divide a ticket, say its number and who does what, or say “make subtickets” "
            f"in the first note. To move one, tap its new status or say {SAY_FOR_EXAMPLE}. /today shows what to do first, /recap what got done, and /reminders when I send messages by myself. For leave, say for example “Ravi is on leave from Monday to Wednesday” or “I'm back”.{when} To take back a ticket you sent, say “delete ATLAS-19”. Everything else is on the /dashboard."
        )
    if me["role"] == "manager":
        return (
            "Send me a voice note about one task and I'll write a ticket and send it to an admin. Say for which "
            "program, how urgent it is and when it's due. If something is missing or wrong, just say it with the ticket's number: “ATLAS-19, by Friday”. To take one back, say “delete ATLAS-19”. I message you when one is finished or blocked. /recap and /dashboard show how all of them are doing. If you'll be away, say “I'm on leave tomorrow”."
        )
    return (
        "I'll message you when you get a ticket. Tap how far it is, To do, In progress, Blocked or Done, or tell me by voice or text: "
        f"{SAY_FOR_EXAMPLE}. To tell the person who raised it something, reply to its message. If somebody gives you work directly, say or type "
        "“new ticket, Ravi asked me to check the clock” and it goes on your own list; “delete ATLAS-19” takes it off again. In the morning I send you what to do, and in "
        "the evening I ask how far you are. /today shows your tickets now. If you'll be away, say “I'm on leave tomorrow”, and “I'm back” when you return. Everything else is on your /dashboard."
    )


def keyboard(*rows: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    def colour(text: str, data: str) -> str | None:
        action = data.removeprefix("day:").removeprefix("pick:").split(":")[0]
        return None if text.startswith(NOW) else COLOURS.get(action)

    return InlineKeyboardMarkup([[InlineKeyboardButton(text, callback_data=data, style=colour(text, data)) for text, data in row] for row in rows])


async def say(context: Context, telegram_id: int, text: str, **last) -> Message:
    """Telegram refuses messages over 4096 characters, so split; buttons go on the last part."""
    while size(text) > 4000:
        part = beginning(text, 4000)
        await context.bot.send_message(telegram_id, part)
        text = text[len(part) :]
    return await context.bot.send_message(telegram_id, text, **last)


async def quietly(call) -> None:
    """For calls that only polish the chat: a network hiccup in one must not cost anyone their tap or message."""
    try:
        await call
    except TelegramError as error:
        log.info("Skipped a cosmetic Telegram call: %s", error)


def invite_link(context_or_app, person: sqlite3.Row) -> str:
    return f"https://t.me/{context_or_app.bot.username}?start={person['invite_code']}"


# --- the card ---------------------------------------------------------------
# Each person has one message about a ticket. It is written from the database alone, so it can be written again at any time.


def size(text: str) -> int:
    """How long Telegram thinks it is: most emoji count as two."""
    return len(text.encode("utf-16-le", "replace")) // 2


def beginning(text: str, most: int) -> str:
    return text.encode("utf-16-le", "replace")[: 2 * max(most, 0)].decode("utf-16-le", "ignore")


def clip(text: str, most: int, cut: str = CUT) -> str:
    return text if size(text) <= most else beginning(text, most - len(cut)) + cut


def esc(text: str) -> str:
    return html.escape(text, quote=False)


def who(db: sqlite3.Connection, viewer: sqlite3.Row, person_id: int) -> str:
    return "You" if person_id == viewer["id"] else store.name(db, person_id)


def editing(db: sqlite3.Connection, viewer: sqlite3.Row, row: sqlite3.Row) -> bool:
    """Their change to a sent ticket is waiting to be saved. Changes from before this was noted are the requester's."""
    by = row["revision"] and json.loads(row["revision"]).get("by", row["requester_id"])
    return by == viewer["id"] and store.may_edit(db, viewer, row)


def moved_on(db: sqlite3.Connection, viewer: sqlite3.Row, row: sqlite3.Row) -> bool:
    """Someone else has added to the ticket since their waiting change was written, so that is what they are looking at."""
    seen = json.loads(row["revision"]).get("seen", 0)
    return bool(db.execute("SELECT 1 FROM history WHERE ticket_id = ? AND id > ? AND person_id != ?", (row["id"], seen, viewer["id"])).fetchone())


def history(db: sqlite3.Connection, ticket_id: int) -> list[sqlite3.Row]:
    """Newest first."""
    return db.execute("SELECT * FROM history WHERE ticket_id = ? ORDER BY id DESC", (ticket_id,)).fetchall()


def _seconds(old: sqlite3.Row, new: sqlite3.Row) -> float:
    return (datetime.fromisoformat(new["at"]) - datetime.fromisoformat(old["at"])).total_seconds()


def latest(db: sqlite3.Connection, row: sqlite3.Row, viewer: sqlite3.Row, lines: list[sqlite3.Row]) -> str:
    """The newest thing that happened. It is the first line, which is what a phone's notification shows."""
    line = next((line for line in lines if line["kind"] != "renamed"), lines[0])  # their tickets have a new number, but nothing happened to them
    by, kind, text = line["person_id"], line["kind"], line["text"]
    name, mine = who(db, viewer, by), by == viewer["id"]
    level = daily.LEVELS.get(tk.Ticket.model_validate_json(row["ticket"]).priority)
    new = f"🔔 New from {name}" + (f": {level}" if level else "")
    blocked = "You're blocked" if mine else f"{name} is blocked"
    if kind == "comment":
        if row["status"] == "blocked" and by == row["owner_id"] and text == row["blocked_reason"]:
            return f"⛔ {blocked}: {text}"
        return f"{name}: {text}" if mine else f"💬 {name}: {text}"
    if kind == "file":
        return f"📎 {name} added a file: {text}"
    if kind == "edited":
        return f"✏️ {name} changed it: {text}"
    if kind == "still":
        return f"🔧 {'You are' if mine else f'{name} is'} still on it"
    if kind == "subtickets":
        together = [old for old in lines if old["kind"] == kind and old["person_id"] == by and old["text"].startswith("added") and _seconds(old, line) < 60]
        if text.startswith("added") and len(together) > 1:
            return f"➕ {name} added {len(together)} subtickets"
        return "✅ Every subticket is done" if text == store.ALL_DONE else f"{'✅' if text.startswith('finished') else '➕'} {name} {text}"
    if kind == "assigned":
        to = text.removeprefix("assigned it to ")
        if row["owner_id"] == viewer["id"]:
            return "📌 You took this" if mine else new
        return f"➡️ {name} sent it to {to}"
    if text == store.BACK:
        return f"↩️ {name} {text}"
    if kind == "status":
        label, _, reason = text.removeprefix("moved it to ").partition(": ")
        if label.endswith(store.WITH_LAST):
            return "✅ Every subticket is done, and so is this"
        if label == store.LABELS["blocked"]:
            return f"⛔ {blocked}" + (f": {reason}" if reason else "")
        if label == store.LABELS["in_progress"]:
            before = next((old["text"] for old in lines[1:] if old["kind"] == "status"), "")
            return f"▶️ {name} {'reopened' if before.startswith(f"moved it to {store.LABELS['done']}") else 'started'} this"
        said = {store.LABELS["done"]: f"✅ {name} finished this", store.LABELS["cancelled"]: f"🗑 {name} deleted this"}
        return said.get(label, f"{name} moved it to {label}")
    return "You raised this" if mine else new


def facts(t: tk.Ticket, *first_and_last: str | None) -> str:
    first, *last = first_and_last
    far = t.due_date and (t.due_date - datetime.now(tk.IST).date()).days > 300  # "20 Dec" alone would be read as this year's
    due = t.due_date and f"due {t.due_date:%a} {t.due_date.day} {t.due_date:%b}{f' {t.due_date.year}' if far else ''}"
    level = t.priority and f"{daily.MARKS[t.priority]} {daily.LEVELS[t.priority]}"
    return " · ".join(filter(None, [first, level, due, *last]))


def part_of(db: sqlite3.Connection, viewer: sqlite3.Row, row: sqlite3.Row) -> str | None:
    """Named only to those who may open the main ticket. For anyone else a subticket is an ordinary ticket."""
    main = store.get(db, row["parent_id"])
    return f"part of {store.number(main)}" if main and store.may_see(db, viewer, main) else None


def progress_line(parts: dict[str, int]) -> str:
    bar = "▰" * parts["done"] + "▱" * (parts["total"] - parts["done"])
    stuck = f" · ⛔ {parts['blocked']} blocked" if parts["blocked"] else ""
    return f"{bar if parts['total'] <= 12 else ''} {parts['done']} of {parts['total']} subtickets done{stuck}".strip()


def part_lines(db: sqlite3.Connection, ticket_id: int, most: int = 10) -> str:
    """Each subticket with its status, for whoever gives them out. If there are many, only those still to finish."""
    rows = db.execute("SELECT * FROM tickets WHERE parent_id = ? AND status NOT IN ('draft', 'cancelled') ORDER BY id", (ticket_id,)).fetchall()
    if len(rows) > most:
        rows = [row for row in rows if row["status"] != "done"]
    lines = [
        f"{daily.SIGNS.get(row['status'], '▫️')} {store.LABELS[row['status']]}: {store.number(row)} {clip(store.title(row), 60, '…')}"
        + (f" ({store.name(db, row['owner_id'])})" if row["owner_id"] else "")
        for row in rows[:most]
    ]
    return "\n".join([*lines, *([f"and {len(rows) - most} more"] if len(rows) > most else [])])


def suggested(db: sqlite3.Connection, me: sqlite3.Row, t: tk.Ticket, owner: sqlite3.Row | None) -> str | None:
    """Whom a project manager named. Their ticket goes to an admin, who decides."""
    if me["role"] != "manager" or not t.owner:
        return None
    named = store.match(store.people(db), t.owner)
    if named and owner and named["id"] == owner["id"]:
        return None
    return named["name"] if named else t.owner


def card_for(context: Context, ticket_id: int, viewer: sqlite3.Row) -> tuple[str, InlineKeyboardMarkup | None] | None:
    """What this person's message about the ticket says now, as HTML, and its buttons. None if they may not have one."""
    db = context.bot_data["db"]
    row = store.get(db, ticket_id)
    if not store.may_see(db, viewer, row) or row["status"] == "draft" and row["requester_id"] != viewer["id"]:
        return None
    if row["status"] == "draft" and not row["ticket"]:
        heard = f"Heard, for ticket #{ticket_id}:\n{clip(row['source'], CARD_MOST)}\n\n"
        if WRITING[ticket_id].locked():
            return esc(heard + "Writing the ticket…"), None
        return esc(heard + "I couldn't write this ticket yet. Reply \"try again\", or cancel it."), keyboard([("Cancel", f"cancel:{ticket_id}")])
    if row["status"] == "draft" or editing(db, viewer, row):
        return draft_card(db, row, viewer)
    if not row["ticket"]:
        return esc(f"Ticket {store.number(row)} was cancelled."), None

    t = tk.Ticket.model_validate_json(row["ticket"])
    lines = history(db, ticket_id)
    news = store.freed(db, viewer, row)
    first = f"✅ {news}" if news else clip(latest(db, row, viewer, lines), 600) if lines else ""
    number, page = f"Ticket {store.number(row)}", web.ticket_page(ticket_id)
    title = f"{number}: {clip(t.title, 200)}"
    linked = f'<a href="{page}">{esc(number)}</a>' if page else esc(number)
    head = f"{esc(first)}\n<b>{linked}{esc(title.removeprefix(number))}</b>".lstrip()
    mine = row["owner_id"] == viewer["id"]
    if row["status"] not in store.OPEN:
        return head, keyboard([("Not done yet", f"start:{ticket_id}")]) if mine and row["status"] == "done" else None

    owner = row["owner_id"] and store.person(db, row["owner_id"])
    other = f"From {store.name(db, row['requester_id'])}" if mine and row["requester_id"] != viewer["id"] else None
    shown_owner = other or (store.name(db, row["owner_id"]) if row["owner_id"] else None)
    about = facts(t, shown_owner, store.LABELS[row["status"]], part_of(db, viewer, row))
    parts = store.progress(db).get(ticket_id)
    if parts:
        about += f"\n{progress_line(parts)}" + (f"\n{part_lines(db, ticket_id)}" if store.directs(viewer) else "")

    thread = [line for line in lines[1:] if line["kind"] in ("comment", "file")][:3]
    thread = [
        f"{who(db, viewer, line['person_id'])}{' added a file' * (line['kind'] == 'file')}: {clip(' '.join(line['text'].split()), 120, '…')}"
        for line in reversed(thread)
    ]
    extra = []
    if owner and not owner["telegram_id"] and owner["invite_code"] and store.may_edit(db, viewer, row):
        # whoever opens the link is that person from then on, so only an admin may see it
        link = f"Forward them this link:\n{invite_link(context, owner)}" if store.full(viewer) else "They get this as soon as they do."
        extra.append(f"{owner['name']} hasn't joined yet. {link}")
    elif owner and not mine and store.may_edit(db, viewer, row):
        sent = db.execute(
            "SELECT problem FROM outbox WHERE ticket_id = ? AND person_id = ? AND text IS NULL ORDER BY id DESC", (ticket_id, owner["id"])
        ).fetchone()
        if sent and sent["problem"] == BLOCKED:
            extra.append(f"⚠️ {owner['name']} has blocked the bot. Please tell them yourself.")

    buttons, rows = [], []
    if mine:
        steps = [(f"{NOW if status == row['status'] else ''}{store.LABELS[status]}", f"{action}:{ticket_id}") for action, status in WORK_STATUS.items()]
        rows += [steps[:2], steps[2:3] if parts and parts["done"] < parts["total"] else steps[2:]]  # not done before its subtickets are
    elif parts and parts["done"] == parts["total"] and store.may_move(db, viewer, row, "done"):
        buttons.append(("Done", f"done:{ticket_id}"))
    if row["requester_id"] == viewer["id"] or mine and store.directs(viewer):  # an admin hands it on with "give it to Meera"
        buttons.append(("Edit", f"change:{ticket_id}"))
    if row["status"] == "new" and store.may_edit(db, viewer, row):
        extra.append(f"{WHO} Tap a name, or reply with one.")
        rows += name_buttons(db, viewer, f"give:{ticket_id}", t.owner)
    if buttons:
        rows.append(buttons)

    after = "".join(f"\n\n{esc(part)}" for part in ["\n".join(thread), *extra] if part)
    room = CARD_MOST - size(first) - size(title) - size(about) - size(after)
    details = f"\n<blockquote expandable>{esc(clip(t.details, room))}</blockquote>" if t.details else ""
    return f"{head}\n{esc(about)}{details}{after}", keyboard(*rows) if rows else None


def which_program(db: sqlite3.Connection, viewer: sqlite3.Row, t: tk.Ticket) -> tuple[str, list[str]]:
    """For a new ticket whose program is missing or not one of ours: what to say about it, and the likeliest ones to tap. Engineers don't learn of other programs."""
    known = store.words(db)
    if not store.may_raise(viewer) or not known.projects or tk.known_program(t.project_code, known):
        return "", []
    likely = [program for _, program in tk.near_programs(t.project_code, known)] if t.project_code else known.projects
    offered = [program for program in likely if len(program.encode()) <= 40][:PROGRAMS_SHOWN]
    return f"❓ “{clip(t.project_code, 40)}” is a new program to me. If I misheard it, tap the right one." if t.project_code else "", offered


def parts_waiting(row: sqlite3.Row) -> list[tk.Part]:
    """The subtickets on this draft or change that are not sent yet."""
    note = row["note"] if row["status"] == "draft" else row["revision"] and json.loads(row["revision"]).get("note")
    return [tk.Part.model_validate(part) for part in json.loads(note or "{}").get("parts", [])]


def main_owner(db: sqlite3.Connection, me: sqlite3.Row, t: tk.Ticket, parts: list[tk.Part]) -> sqlite3.Row | None:
    """Who a new ticket goes to. One that is divided stays with the admin who divides it, unless they named someone."""
    return me if parts and not t.owner else store.owner_for(db, me, t.owner)


def other_program(said: str | None, main: tk.Ticket, number: str) -> str:
    """What to tell someone who names another program for a subticket than its main ticket has."""
    if not said or tk._letters(said) == tk._letters(main.project_code or ""):
        return ""
    if main.project_code:
        return f"⚠️ A subticket has the same program as its main ticket, so it stays {main.project_code} and not {clip(said, 40)}."
    return f"⚠️ A subticket has the same program as its main ticket, which has none yet. Say “{number}, for {clip(said, 40)}” and all of them get it."


def several(db: sqlite3.Connection, viewer: sqlite3.Row, spoken: str | None) -> str:
    """Whom a name can mean, if that is more than one person."""
    names = [person["name"] for person in store.could_be(db, viewer, spoken)]
    return clip(f"“{spoken}” can be {', '.join(names[:-1])} or {names[-1]}", 200) if len(names) > 1 else ""


def parts_text(db: sqlite3.Connection, viewer: sqlite3.Row, main: tk.Ticket, parts: list[tk.Part], room: int, number: str) -> str:
    """The subtickets to check, as HTML."""
    shown = []
    for n, part in enumerate(parts, 1):
        t, owner = part.ticket, store.meant(db, viewer, part.ticket.owner)
        busy, theirs = owner and store.open_count(db, owner["id"]), owner and store.may_give(db, viewer, owner)
        unknown = several(db, viewer, t.owner) or f"I can't tell who “{clip(t.owner, 40)}” is" if t.owner else "Nobody named"
        name = f"👤 {owner['name']} ({busy or 'nothing'} open)" if theirs else f"⚠️ You can't give tickets to {owner['name']}, so I'll ask" if owner else f"⚠️ {unknown}, so I'll ask"
        lines = [facts(t.model_copy(update={"priority": t.priority if t.priority != main.priority else None}), name)]
        if tk._letters(t.details) != tk._letters(t.title):
            lines.append(clip(t.details, max(room // len(parts) - 160, 60), "…"))
        if t.title == tk.NO_TASK:
            lines.append("❓ What has to be done? Just say it.")
        if not t.due_date and (wrong := tk.wrong_deadline(part.said, datetime.now(tk.IST).date())):
            lines.append(f"⚠️ {wrong}, so it has no due date")
        if other := other_program(t.project_code, main, number):
            lines.append(other)
        if late := store.after_main(t.due_date, main, number):
            lines.append(f"⚠️ {late}")
        if theirs and (note := store.away_note(owner, t.due_date)):
            lines.append(note)
        if part.missing:
            lines.append(clip(f"⚠️ Heard, but not in it: {', '.join(part.missing)}", 200))
        if part.invented:
            lines.append(clip(f"⚠️ In it, but not heard: {', '.join(part.invented)}", 200))
        shown.append(f"<b>{n}. {esc(clip(t.title, 90, '…'))}</b>\n{esc(chr(10).join(lines))}")
    return "\n\n".join(shown)


_SMALL = {"the", "a", "an", "of", "on", "in", "for", "to", "and", "is", "it", "its"}


def twin(db: sqlite3.Connection, viewer: sqlite3.Row, row: sqlite3.Row, t: tk.Ticket) -> str:
    """An earlier ticket for the same work, and what to do about it: said twice, still open, or finished already."""
    gist = lambda title: set(re.findall(r"[a-z0-9]+", title.lower())) - _SMALL
    new = gist(t.title)
    others = db.execute(
        f"SELECT * FROM tickets WHERE id < ? AND parent_id IS ? AND ticket <> '' AND (status IN {store.OPEN} OR status = 'done' OR status = 'draft' AND requester_id = ?) ORDER BY status = 'done', id DESC",
        (row["id"], row["parent_id"], viewer["id"]),
    ).fetchall()  # fmt: skip
    for other in others:
        same = tk.Ticket.model_validate_json(other["ticket"])
        old = gist(same.title)
        alike = old == new or min(len(old), len(new)) > 2 and (old <= new or new <= old)  # app.js finds them the same way
        if new and alike and (same.project_code == t.project_code or not (same.project_code and t.project_code)) and store.may_read(db, viewer, other):
            if other["status"] != "done":
                return f"{store.number(other)} looks the same and {'was not sent yet' if other['status'] == 'draft' else 'is still open'}. Cancel this one if you only said it twice."
            by, day = store.person(db, other["owner_id"]), datetime.fromisoformat(other["done_at"] or other["updated_at"] or other["created_at"])
            return f"{store.number(other)} looks the same and was finished{f' by {by["name"]}' if by else ''} on {day.day} {day:%b %Y}. Cancel this one if nothing new has to be done."
    return ""


def called(row: sqlite3.Row) -> str:
    """Its number the way one says it."""
    number = store.number(row)
    return f"Ticket {number[1:]}" if number.startswith("#") else number


def unsaid(t: tk.Ticket, number: str, has_owner: bool, task: bool, asked: bool = True, due: bool = False) -> list[str]:
    """What a new ticket still lacks, and what to say to add it."""
    lacks = [
        (task, "what has to be done", "check the clock on the new board"), (has_owner or t.owner, "who should do it", "for Meera"), (asked, "who asked for it", "Ravi asked me"),
        (t.project_code, "which program it is for", "for Orion"), (t.priority, "how urgent it is", "high priority"), (t.due_date or due, "when it's due", "by Friday"),
    ]  # fmt: skip
    lacks = [(what, example) for there, what, example in lacks if not there]
    if not lacks:
        return []
    listed = "\n".join(f"• {what}" for what, _ in lacks)
    return [f"❓ You didn't say:\n{listed}\nJust say “{', '.join([number, *(example for _, example in lacks)])}”{', or send it as it is' if task else ''}."]


def keep_who_asked(db: sqlite3.Connection, me: sqlite3.Row, before: tk.Ticket, after: tk.Ticket, said: str) -> str:
    """The details after "the customer asked me for it". The model takes that for the new details, or leaves it out."""
    if not says_who_asked(db, me, said) or says_who_asked(db, me, before.details):
        return after.details
    if tk._letters(after.details) in tk._letters(said):
        kept, more = before.details, after.details or said
    elif says_who_asked(db, me, after.details):
        return after.details
    else:
        kept, more = after.details, ". ".join(part for part in re.split(r"[.,;]\s*|\s+and\s+", said) if says_who_asked(db, me, part))
    return f"{kept.rstrip('. ')}. {more[:1].upper()}{more[1:].rstrip('. ')}.".removeprefix(". ")


def says_who_asked(db: sqlite3.Connection, me: sqlite3.Row, words: str) -> bool:
    others = [re.escape(someone["name"].split()[0]) for someone in store.people(db) if someone["id"] != me["id"]]
    return bool(re.search(rf"\b(?:{'|'.join(['asked', 'told', 'said', 'says', 'gave', 'given', 'called', 'wants?', 'wanted', 'requested', *others])})\b", words, re.I))


def draft_card(db: sqlite3.Connection, row: sqlite3.Row, viewer: sqlite3.Row) -> tuple[str, InlineKeyboardMarkup]:
    """A new ticket to check before it is sent, or a change to a sent one before it is saved."""
    ticket_id, is_draft = row["id"], row["status"] == "draft"
    pending = None if is_draft else json.loads(row["revision"])
    t = tk.Ticket.model_validate_json(row["ticket"] if is_draft else pending["ticket"])
    note = json.loads((row["note"] if is_draft else pending.get("note")) or "{}")
    named = store.meant(db, viewer, t.owner)
    moved = not is_draft and tk.Ticket.model_validate_json(row["ticket"]).owner != t.owner
    refused = named and (is_draft or moved) and not store.may_give(db, viewer, named)
    parts = parts_waiting(row)
    owner = main_owner(db, viewer, t, parts) if is_draft else store.person(db, row["owner_id"]) if refused else named
    wish = suggested(db, viewer, t, owner) if is_draft and owner else None
    own = is_draft and not store.may_raise(viewer)  # an engineer adds it for themselves

    checks = []
    if not is_draft:
        different = tk.changes(tk.Ticket.model_validate_json(row["ticket"]), t)
        if different or not parts:
            checks.append(clip("\n".join(["Changed, not saved yet:", *(f"• {line}" for line in different)]), 600))
    if note.get("unclear"):
        checks.append(clip(f"⚠️ In none of the subtickets: {' '.join(note['unclear'])} Tap Edit and say which one it is for, or who does it.", 400))
    if note.get("missing"):
        checks.append(clip(f"⚠️ Heard, but not in the ticket: {', '.join(note['missing'])}", 400))
    if note.get("invented"):
        checks.append(clip(f"⚠️ In the ticket, but not heard: {', '.join(note['invented'])}", 400))
    if note.get("program"):
        checks.append(note["program"])
    then = "I'll ask when you confirm." if is_draft else "It stays with the same person."
    if wish:
        checks.append(f"It goes to {owner['name']}, who will see that you suggested {clip(wish, 100)}.")
    elif refused:
        checks.append(f"⚠️ You can't give tickets to {named['name']}. {then}")
    elif t.owner and not named and (names := several(db, viewer, t.owner)):
        checks.append(f"❓ {names}. {then if is_draft else 'Say the full name, or it stays with the same person.'}")
    elif t.owner and not named:
        checks.append(f"⚠️ I can't tell who should do it from “{clip(t.owner, 100)}”. {then}")
    task = t.title != tk.NO_TASK
    had = None if is_draft else tk.Ticket.model_validate_json(row["ticket"]).due_date
    wrong = tk.wrong_deadline(row["source"] if is_draft else pending["said"], datetime.now(tk.IST).date(), had) if t.due_date == had else ""
    if wrong:
        checks.append(f"⚠️ {wrong}, so {'there is no due date yet' if is_draft else 'the due date stays as it was'}. Say a new one: “{called(row)}, by Friday”.")
    unclear = tk.unclear_date(row["source"] if is_draft else pending["said"]) if t.due_date == had and not wrong else ""
    if unclear:
        kept = "there is no due date yet" if not had else "the due date stays as it was"
        one, other = re.findall(r"\d+ [A-Z]\w+", unclear)
        checks.append(f"❓ {unclear}, so {kept}. Say the month in words: “{called(row)}, by {one}” or “{called(row)}, by {other}”.")
    main = store.get(db, row["parent_id"])
    if main and t.due_date != had and (late := store.after_main(t.due_date, tk.Ticket.model_validate_json(main["ticket"]), store.number(main))):
        checks.append(f"⚠️ {late}")
    if t.due_date != had and (later := store.due_after(db, ticket_id, t.due_date)):
        checks.append(clip(f"⚠️ Still due after that: {', '.join(later)}. Change their dates too.", 300))
    if is_draft and task and (same := twin(db, viewer, row, t)):
        checks.append(f"⚠️ {same}")
    if note.get("sound"):
        checks.append(f"⚠️ {note['sound']} Please check every word, or cancel this and say it again.")
    if is_draft:
        checks += unsaid(t, called(row), bool(owner or parts), task, not own or says_who_asked(db, viewer, row["source"]), bool(wrong or unclear))
    program, programs = which_program(db, viewer, t) if is_draft else ("", [])
    if program:
        checks.append(program)
    offered = [[(clip(name, 24, "…"), f"program:{ticket_id}:{name}") for name in programs]] if programs else []
    if own:
        checks.append("It goes on your own list. Admins can see there that you added it yourself.")
    elif owner and (is_draft or moved and not refused):
        checks.append("The main ticket stays with you, as you named nobody for it." if parts and not t.owner else workload(db, owner, t.due_date))
    if parts and t.priority:
        checks.append(f"The subtickets get the same priority, {daily.LEVELS[t.priority]}, unless it says otherwise below.")
    if is_draft and t.due_date and (over := store.not_a_deadline(t.due_date, datetime.now(tk.IST).date())):
        checks.append(f"⚠️ {over}. Say a new day before you send it: “{called(row)}, by Friday”.")
    if undated := [str(n) for n, part in enumerate(parts, 1) if not part.ticket.due_date]:
        nth = (*tk.NTH, "last")[min(int(undated[0]) - 1, len(tk.NTH))]
        checks.append(f"❓ No due date for subticket{'s' * (len(undated) > 1)} {', '.join(undated)}. Just say “the {nth} one by Friday”, or send it as it is.")

    title = f"Ticket {store.number(row)}: {clip(t.title, 200)}"
    about = facts(t, owner["name"] if owner else "No owner yet", part_of(db, viewer, row))
    checks = "\n".join(checks)
    spelled = f"\nSpelling I corrected: {', '.join(note['spelled'])}" if note.get("spelled") else ""
    spelled = clip(spelled, 300)
    said = row["source"] if is_draft else pending["said"]
    news = clip(latest(db, row, viewer, history(db, ticket_id)), 600) if not is_draft and moved_on(db, viewer, row) else ""
    asked = daily.asked_about(db, row) if is_draft else None
    if asked:
        wrote, last = datetime.fromisoformat(row["created_at"]).date(), daily.kept_till(db, viewer, asked)
        ago = (datetime.now(tk.IST).date() - wrote).days
        which = f"ticket for {clip(t.project_code, 40)}" if t.project_code else "ticket"
        news = (f"This {which} isn't on your list" if own else f"Nobody has this {which}") + f": you wrote it on {store.said_day(wrote)}, {ago} days ago, and never {'added' if own else 'sent'} it."
        news = f"🗑 {news} After {store.said_day(last)} I delete it."
    elif is_draft and daily.reminded(db, row):
        news = "⏰ This isn't on your list yet. Add it or cancel it." if own else "⏰ You haven't sent this ticket yet, so nobody has it. Send it or cancel it."
    room = CARD_MOST - size(news) - size(title) - size(about) - size(checks) - size(spelled)
    details = clip(t.details, room - min(size(said), 500) if not parts else 300) if is_draft or not parts else ""
    listed = parts_text(db, viewer, t, parts, room - size(details) - 300, called(row)) if parts else ""
    said = clip(said, max(room - size(details) - size(listed), 300 if parts else 0))
    text = f"{esc(news)}\n<b>{esc(title)}</b>\n{esc(about)}\n\n{esc(details)}".strip()
    if checks:
        text += f"\n\n{esc(checks)}"
    if parts:
        count = f"{len(parts)} subticket{'s' * (len(parts) != 1)}"
        text += f"\n\n➕ {count}, not sent yet\n\n{listed}"
    if said:
        text += f"\n<blockquote expandable>{'What I heard' if is_draft else 'Your change'}:\n{esc(said + spelled)}</blockquote>"
    refuse = "Delete" if asked else "Cancel" if is_draft else "Discard"
    if parts:
        return text, keyboard(*offered, [(f"Send {count}", f"confirm:{ticket_id}")], [("Edit", f"edit:{ticket_id}"), (refuse, f"cancel:{ticket_id}")])
    if is_draft:
        send = "Add to my list" if own else f"Send to {owner['name']}" if owner else "Give it to someone" if asked else "Confirm"
        return text, keyboard(*offered, [(send, f"confirm:{ticket_id}")], [("Edit", f"edit:{ticket_id}"), (refuse, f"cancel:{ticket_id}")])
    return text, keyboard([("Save changes", f"confirm:{ticket_id}")], [("Edit more", f"edit:{ticket_id}"), ("Discard", f"cancel:{ticket_id}")])


async def remove(context: Context, chat: int, message_id: int, instead: str) -> None:
    """Take a message out of a chat. Telegram won't delete one over 48 hours old, so that one shrinks to a line.
    Raises if Telegram took neither call, so the message is still as it was."""
    try:
        await context.bot.delete_message(chat, message_id)
    except TelegramError:
        try:
            await context.bot.edit_message_text(instead, chat_id=chat, message_id=message_id)
        except BadRequest as error:  # gone already, or Telegram will never accept it
            log.info("Left message %s as it is: %s", message_id, error)


async def drop(context: Context, person: sqlite3.Row, ticket_id: int, instead: str) -> None:
    """Remove this person's card. The caller holds SENDING."""
    db = context.bot_data["db"]
    if held := store.card(db, ticket_id, person["id"]):
        await clear_question(context, person, ticket_id)
        try:
            await remove(context, person["telegram_id"], held["message_id"], instead)
        except Forbidden:
            return  # still noted, so /start tries again
        except TelegramError:
            store.set_card(db, ticket_id, person["id"], stale=1)
            return
        store.drop_card(db, ticket_id, person["id"])


async def ring(context: Context, person: sqlite3.Row, ticket_id: int, shown: tuple | None = None, saved=lambda: None, silent: bool = False) -> None:
    """Put their card at the bottom of their chat, where it notifies them, then remove the old one. The caller holds SENDING."""
    db = context.bot_data["db"]
    old = store.card(db, ticket_id, person["id"])
    store.set_card(db, ticket_id, person["id"], stale=0)  # before reading, so a change made while sending isn't lost
    from_database = shown is None
    shown = shown or card_for(context, ticket_id, person)
    if not shown:
        await drop(context, person, ticket_id, f"Ticket {store.number(store.get(db, ticket_id))} is no longer yours.")
        saved()
        return
    sent = await context.bot.send_message(
        person["telegram_id"], shown[0], parse_mode="HTML", reply_markup=shown[1], link_preview_options=LinkPreviewOptions(is_disabled=True), disable_notification=silent or bool(store.away(person))
    )
    store.set_card(db, ticket_id, person["id"], message_id=sent.message_id)
    saved()
    if from_database and card_for(context, ticket_id, person) != shown:  # it changed while there was no card to mark
        store.set_card(db, ticket_id, person["id"], stale=1)
    if old:
        gone = (person["telegram_id"], old["message_id"], f"Ticket {store.number(store.get(db, ticket_id))}: the newest message is below.")
        try:
            await remove(context, *gone)
        except TelegramError:
            # shortcut: kept in memory, so a restart before the retry leaves two cards; a table if that shows up
            context.bot_data.setdefault("leftovers", []).append(gone)


async def refresh(context: Context, person: sqlite3.Row, ticket_id: int) -> None:
    """Edit their card in place, silently. The caller holds SENDING."""
    db = context.bot_data["db"]
    held = person and store.card(db, ticket_id, person["id"])
    if not held:  # disconnected on the dashboard a moment ago
        return
    store.set_card(db, ticket_id, person["id"], stale=0)
    shown = card_for(context, ticket_id, person)
    if not shown:
        await drop(context, person, ticket_id, f"Ticket {store.number(store.get(db, ticket_id))} is no longer yours.")
        return
    try:
        await context.bot.edit_message_text(
            shown[0], chat_id=person["telegram_id"], message_id=held["message_id"], parse_mode="HTML", reply_markup=shown[1],
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )  # fmt: skip
    except Forbidden:
        pass
    except BadRequest as error:
        if "message to edit not found" in str(error).lower():  # they deleted it; the next news sends a new one
            await clear_question(context, person, ticket_id)
            store.drop_card(db, ticket_id, person["id"])
        elif "not modified" not in str(error).lower():  # India had editing switched off in June 2026, so a new card takes its place
            log.warning("Card for ticket %s can't be edited, sending it again: %s", ticket_id, error)
            try:
                await ring(context, person, ticket_id)
            except BadRequest as again:
                log.error("Card for ticket %s refused: %s", ticket_id, again)
    except TelegramError:
        store.set_card(db, ticket_id, person["id"], stale=1)
        raise


async def show(context: Context, person: sqlite3.Row, ticket_id: int, fresh: bool = False) -> None:
    """Make their card say what the database says now, sending one if they have none."""
    db = context.bot_data["db"]
    if not fresh:
        store.set_card(db, ticket_id, person["id"], stale=1)
        await deliver(context)
    async with SENDING:
        if fresh or not store.card(db, ticket_id, person["id"]):
            try:
                await ring(context, person, ticket_id)
            except (BadRequest, Forbidden):
                raise
            except TelegramError as error:
                log.warning("Telegram isn't answering, will retry: %s", error)
                store.tell(db, person["id"], ticket_id, person["id"], own=True)


# --- messages to other people -----------------------------------------------


async def send_news(context: Context, item: sqlite3.Row) -> None:
    db, person = context.bot_data["db"], store.person(context.bot_data["db"], item["person_id"])
    ticket_id = item["ticket_id"]
    row = store.get(db, ticket_id)
    first_card = bool(row) and row["owner_id"] == item["person_id"] and not store.card(db, ticket_id, item["person_id"])

    def saved(problem: str | None = None) -> None:
        with db:  # several waiting rows about one ticket are one card
            db.execute(
                """UPDATE outbox SET sent_at = ?, problem = ? WHERE id = ?
                   OR ? AND sent_at IS NULL AND text IS NULL AND person_id = ? AND ticket_id = ? AND id < ?""",
                (store.now(), problem, item["id"], not item["text"], item["person_id"], ticket_id, item["id"]),
            )
            if not item["text"] and (problem or first_card):  # the others' cards say whether the owner can be reached
                db.execute("UPDATE cards SET stale = 1 WHERE ticket_id = ? AND person_id != ?", (ticket_id, item["person_id"]))

    try:
        quiet = bool(store.away(person))  # nothing makes a sound while they are on leave
        if not item["text"]:
            waiting = "sent_at IS NULL AND text IS NULL AND person_id = ? AND ticket_id = ?"  # one of them that should ring is enough
            silent = db.execute(f"SELECT min(silent) FROM outbox WHERE {waiting}", (item["person_id"], ticket_id)).fetchone()[0]
            await ring(context, person, ticket_id, saved=saved, silent=bool(silent))
            return
        await say(context, item["telegram_id"], item["text"], disable_notification=quiet)
        saved()
        if row and item["person_id"] not in (row["requester_id"], row["owner_id"]):
            await drop(context, person, ticket_id, f"Ticket {store.number(store.get(db, ticket_id))} is no longer yours.")
    except Forbidden:
        saved(BLOCKED)
    except BadRequest as error:
        saved(str(error))  # Telegram will never accept this one, so don't retry it
        log.error("Message %s refused: %s", item["id"], error)


async def deliver(context: Context) -> None:
    """Send the queued news, then bring changed cards up to date. What Telegram can't take now stays for the next round."""
    db = context.bot_data["db"]
    async with SENDING:
        if time.monotonic() < context.bot_data.get("quiet_until", 0):  # Telegram said how long to wait
            return
        queue = db.execute(
            """SELECT outbox.*, people.telegram_id FROM outbox JOIN people ON people.id = person_id
               WHERE sent_at IS NULL AND telegram_id IS NOT NULL AND active ORDER BY outbox.id"""
        ).fetchall()
        last = {(item["person_id"], item["ticket_id"]): item["id"] for item in queue if not item["text"]}
        try:
            await answer_unfinished(context)
            for item in queue:
                if item["text"] or last[item["person_id"], item["ticket_id"]] == item["id"]:
                    await send_news(context, item)
            stale = db.execute(  # a few at a time, newest first: after a restart hundreds may be waiting, and news must not wait for them
                """SELECT ticket_id, person_id FROM cards JOIN people ON people.id = person_id
                   WHERE stale AND telegram_id IS NOT NULL AND active ORDER BY message_id DESC LIMIT 20"""
            ).fetchall()
            for held in stale:
                await refresh(context, store.person(db, held["person_id"]), held["ticket_id"])
            leftovers = context.bot_data.get("leftovers", [])
            while leftovers:
                try:
                    await remove(context, *leftovers[0])
                except Forbidden:
                    pass
                leftovers.pop(0)
        except RetryAfter as error:
            wait = error.retry_after  # seconds, a timedelta in later versions of the library
            context.bot_data["quiet_until"] = time.monotonic() + (wait.total_seconds() if isinstance(wait, timedelta) else wait)
            log.warning("Telegram asked for a pause: %s", error)
        except TelegramError as error:
            log.warning("Telegram isn't answering, will retry: %s", error)


async def hand_over(context: Context, me: sqlite3.Row, ticket_id: int, owner: sqlite3.Row) -> tuple[str, bool]:
    """Assign and send. Returns what to tell the person who did it, and whether it must not be missed."""
    db = context.bot_data["db"]
    store.assign(db, ticket_id, owner, me["id"])
    name = owner["name"]
    if owner["id"] == me["id"]:
        return "Saved. It's yours.", False
    if not owner["telegram_id"]:
        link = "Forward them the link in the message." if store.full(me) else "They get it as soon as they do."
        return f"{name} hasn't joined yet. {link}", True
    # a tap is answered within seconds or not at all, so only this one message goes first; the caller delivers the rest
    if SENDING.locked():
        return f"Sending to {name}", False
    newest = """SELECT outbox.*, telegram_id FROM outbox JOIN people ON people.id = person_id
                WHERE ticket_id = ? AND person_id = ? AND text IS NULL ORDER BY outbox.id DESC"""
    async with SENDING:
        sent = db.execute(newest, (ticket_id, owner["id"])).fetchone()
        if sent and not sent["sent_at"]:
            try:
                await send_news(context, sent)
            except TelegramError as error:
                log.warning("Telegram isn't answering, will retry: %s", error)
            sent = db.execute(newest, (ticket_id, owner["id"])).fetchone()
    if sent and not sent["sent_at"]:
        return f"Telegram isn't answering, so I'll keep trying to reach {name}.", True
    if sent and sent["problem"]:
        return f"{name} has blocked the bot. Please tell them yourself.", True
    return f"Sent to {name}", False


# --- what a stop cut off ----------------------------------------------------

AGAIN = "I was restarted before I finished this one. Please send it again."


@contextmanager
def unfinished(db: sqlite3.Connection, me: sqlite3.Row, message: Message):
    """Noted before the slow work, so being ended halfway isn't silent: after the next start they are asked to send it again.
    Cancelling is no `Exception`, so what is cut off stays noted."""
    store.note_unfinished(db, me["id"], message.message_id)
    try:
        yield
    except Exception:  # they hear that something went wrong
        store.finished(db, me["id"], message.message_id)
        raise
    store.finished(db, me["id"], message.message_id)


def noted(handler):
    @functools.wraps(handler)
    async def run(update: Update, context: Context) -> None:
        db = context.bot_data["db"]
        with unfinished(db, store.by_telegram(db, update.effective_user.id), update.effective_message):
            await handler(update, context)

    return run


def asked_again(db: sqlite3.Connection) -> list[tuple[int, int | None, str, list[int]]]:
    """Who to answer about what, read at start-up before anything new arrives: person, message to reply to, words, notes this settles.
    Nothing is done again by itself, or a comment could be saved twice."""
    theirs = defaultdict(list)
    for person_id, message_id in db.execute("SELECT person_id, message_id FROM unfinished ORDER BY person_id, message_id").fetchall():
        theirs[person_id].append(message_id)
    answers = []
    for person_id, messages in theirs.items():
        answers += [(person_id, one, AGAIN, [one]) for one in messages[:5]]
        if more := messages[5:]:
            them = "it" if len(more) == 1 else "them"
            said = f"I didn't finish {store.plural(len(more), 'more message', 'more messages')} of yours either. Please send {them} again too."
            answers.append((person_id, None, said, more))
    return answers


async def answer_unfinished(context: Context) -> None:
    db, left = context.bot_data["db"], context.bot_data.get("unfinished", [])
    while left:
        person_id, message_id, words, messages = left[0]
        person = store.person(db, person_id)
        if person and person["telegram_id"]:
            reply = message_id and ReplyParameters(message_id, allow_sending_without_reply=True)
            try:
                await say(context, person["telegram_id"], words, reply_parameters=reply)
            except (BadRequest, Forbidden) as error:
                log.warning("Couldn't ask person %s to send again: %s", person_id, error)
        for message_id in messages:
            store.finished(db, person_id, message_id)
        left.pop(0)


async def back_up(context: Context) -> None:
    """The daily copy, beside the bot's work. After a failure it waits an hour, or a damaged database would be copied every few seconds."""
    if time.monotonic() < context.bot_data.get("backup_after", 0):
        return
    try:
        await asyncio.to_thread(store.back_up)
    except Exception:
        context.bot_data["backup_after"] = time.monotonic() + 3600
        log.exception("No backup was made. Trying again in an hour")


async def background(app: Application) -> None:
    """Deliver what the dashboard queued or the network held up, and pick up people added to people.csv."""
    seen = None
    while True:
        await asyncio.sleep(CHECK_SECONDS)
        try:
            await deliver(app)
            await daily_round(app)
            await back_up(app)
            if store.PEOPLE_FILE.exists() and (changed := store.PEOPLE_FILE.stat().st_mtime) != seen:
                store.import_people(app.bot_data["db"])
                seen = changed
                log.info("Read people.csv")
        except (OSError, ValueError, csv.Error) as error:  # open in Excel, or half saved
            log.warning("people.csv not read yet: %s", error)
        except Exception:
            log.exception("Background round failed")


# --- the day's messages -----------------------------------------------------


async def send_daily(context: Context, person: sqlite3.Row, kind: str, by_itself: bool = True) -> bool:
    """Send one of the day's messages and take the one before it away. False if there is nothing to say."""
    db, now = context.bot_data["db"], datetime.now(tk.IST)
    day, made = now.date() if by_itself else None, daily.write(db, person, kind, now, asked=not by_itself)
    if not made:
        if by_itself:
            daily.note(db, person["id"], kind, None, [], day)
        return False
    (text, buttons), ids = made
    async with SENDING:
        quiet = by_itself and bool(store.away(person))  # the recap still comes to someone on leave
        sent = await context.bot.send_message(person["telegram_id"], text, parse_mode="HTML", reply_markup=keyboard(*buttons) if buttons else None, disable_notification=quiet)
        before = [daily.last(db, person["id"], one) for one in (("recap",) if kind == "recap" else ("morning", "evening"))]
        daily.note(db, person["id"], kind, sent.message_id, ids, day)
        for old in before:
            if old and old["message_id"]:
                gone = (person["telegram_id"], old["message_id"], "My newer message is below.")
                try:
                    await remove(context, *gone)
                except TelegramError:
                    context.bot_data.setdefault("leftovers", []).append(gone)
    return True


async def daily_round(context: Context) -> None:
    """Whatever is due by now and not sent yet. After a restart it carries on where it stopped."""
    db, now = context.bot_data["db"], datetime.now(tk.IST)
    for row in daily.unsent(db, now):  # the next delivery puts it at the bottom of their chat
        store.tell(db, row["requester_id"], row["id"], row["requester_id"], own=True)
    for row in daily.given_up(db, now):
        if not WRITING[row["id"]].locked():  # they are changing it right now
            store.update(db, row["id"], status="cancelled")
            log.info("Deleted ticket %s, which was never sent", row["id"])
            async with SENDING:
                await drop(context, store.person(db, row["requester_id"]), row["id"], f"Ticket {store.number(row)} was never sent, so I deleted it.")
    for kind in daily.due(db, now):
        for person in store.people(db):
            sent = daily.last(db, person["id"], kind)
            if sent and sent["day"] == now.date().isoformat():
                continue
            # someone who joins at noon doesn't get this morning's message, and someone on leave gets no morning or evening one
            if not person["telegram_id"] or kind != "recap" and store.away(person):
                daily.note(db, person["id"], kind, None, [], now.date())
                continue
            try:
                await send_daily(context, person, kind)
            except (Forbidden, BadRequest) as error:
                log.warning("No %s message for person %s: %s", kind, person["id"], error)
                daily.note(db, person["id"], kind, None, [], now.date())
            except TelegramError as error:
                log.warning("Telegram isn't answering, will retry: %s", error)
                return


async def how_they_stand(context: Context, me: sqlite3.Row, command: str) -> None:
    """What /today and /recap answer."""
    if command == "today":
        if not await send_daily(context, me, "morning", by_itself=False):
            await say(context, me["telegram_id"], "Nothing is waiting for you right now.")
    elif not store.may_raise(me):
        await say(context, me["telegram_id"], "The recap is for admins and project managers. /today shows your own tickets.")
    elif not await send_daily(context, me, "recap", by_itself=False):
        await say(context, me["telegram_id"], "Nothing is open right now.")


async def on_command(update: Update, context: Context) -> None:
    """/today, /recap and /reminders"""
    db, message = context.bot_data["db"], update.effective_message
    me = store.by_telegram(db, update.effective_user.id)
    command, _, words = message.text.partition(" ")
    command = command[1:].split("@")[0].lower()
    if command in ("today", "recap"):
        await how_they_stand(context, me, command)
    elif not store.directs(me):
        await say(context, me["telegram_id"], "Only an admin can change when I send messages.")
    else:
        today = datetime.now(tk.IST).date()
        clear = not words.strip() or daily.change(db, words, today, me["name"])
        await say(context, me["telegram_id"], daily.schedule(db, today) if clear else f"I didn't understand “{clip(words, 100, '…')}”, so nothing changed.\n\n{daily.USAGE}")
    await quietly(context.bot.delete_message(me["telegram_id"], message.message_id))


async def on_day(update: Update, context: Context) -> None:
    """A tap under the morning or evening message."""
    query, db = update.callback_query, context.bot_data["db"]
    _, action, ticket_id = query.data.split(":")
    me, row = store.by_telegram(db, query.from_user.id), store.get(db, int(ticket_id))
    if action == "still":  # number 0: everything started that they haven't said something about yet
        shown = daily.last(db, me["id"], "evening")
        for asked in daily.to_ask_about(db, me["id"], datetime.now(tk.IST).date()):
            started = store.get(db, asked)["status"] == "in_progress"
            if shown and asked in json.loads(shown["tickets"]) and started and int(ticket_id) in (0, asked):
                store.log(db, asked, me["id"], "still", "is still on it")
        await quietly(query.answer("Thanks, noted."))
        await deliver(context)
    elif not row or not store.may_see(db, me, row):
        await quietly(query.answer("You can't open that ticket."))
    elif row["status"] not in store.OPEN:  # a button from this morning
        await quietly(query.answer(f"That ticket is already {store.LABELS[row['status']].lower()}."))
    else:
        await on_work(query, context, me, row, WORK_STATUS[action])
    await refresh_day(context, me)


async def refresh_day(context: Context, me: sqlite3.Row) -> None:
    """Make today's morning or evening message say how things are now, whichever way they told us."""
    db, now = context.bot_data["db"], datetime.now(tk.IST)
    # the newer one of the two: it took the other's place
    held = max((one for kind in ("morning", "evening") if (one := daily.last(db, me["id"], kind)) and one["message_id"]), key=lambda one: one["message_id"], default=None)
    if held and (ids := json.loads(held["tickets"])):
        text, buttons = daily.again(db, me, held["kind"], ids, now)
        shown = {"parse_mode": "HTML", "reply_markup": keyboard(*buttons) if buttons else None}
        await quietly(context.bot.edit_message_text(text, chat_id=me["telegram_id"], message_id=held["message_id"], **shown))


# --- who may use the bot ----------------------------------------------------


async def only_registered(update: Update, context: Context) -> None:
    db, user = context.bot_data["db"], update.effective_user
    known = user and store.by_telegram(db, user.id)
    if user and guard.too_many(user.id, TAPS_A_MINUTE if known else 6):
        if guard.too_many(("told", user.id), 1):  # said once a minute, or the answers would be a flood too
            raise ApplicationHandlerStop
        await quietly(say(context, user.id, "That's a lot at once. Please wait a minute; I didn't take the last one."))
        raise ApplicationHandlerStop
    if known:
        return
    if user and update.effective_message:
        words = update.effective_message.text or ""
        if person := store.join(db, words.removeprefix("/start "), user.id, user.full_name[:80], user.username):
            store.send_open_tickets(db, person["id"])
            await say(context, user.id, f"Hello {person['name']}, you're connected. {help_text(person)}")
        elif words.startswith("/start"):
            store.ask_to_join(db, user.id, user.full_name[:80], user.username)
            await say(context, user.id, "This is a private bot. I've asked an admin to let you in and will message you here if they do.")
        else:
            await say(context, user.id, "You're not registered, so I can't take messages from you. Send /start to ask for access.")
        await deliver(context)
    raise ApplicationHandlerStop


async def start(update: Update, context: Context) -> None:
    db = context.bot_data["db"]
    me = store.by_telegram(db, update.effective_user.id)
    with db:  # pressing Start is how someone unblocks the bot, so send what they missed
        blocked = (me["id"], BLOCKED)
        theirs = "SELECT ticket_id FROM outbox WHERE person_id = ? AND text IS NULL AND problem = ?"
        # and every card of theirs, for an edit or a removal that was refused while they had the bot blocked
        db.execute(f"UPDATE cards SET stale = 1 WHERE person_id = ? OR ticket_id IN ({theirs})", (me["id"], *blocked))
        db.execute("UPDATE outbox SET sent_at = NULL, problem = NULL WHERE person_id = ? AND text IS NULL AND problem = ?", blocked)
    await say(context, me["telegram_id"], help_text(me))
    await deliver(context)


async def dashboard(update: Update, context: Context) -> None:
    me = store.by_telegram(context.bot_data["db"], update.effective_user.id)
    await send_link(context, me)
    await quietly(context.bot.delete_message(me["telegram_id"], update.effective_message.message_id))


async def send_link(context: Context, person: sqlite3.Row) -> None:
    # made when asked for, because a link sitting in an old message would have to work for days
    where = "" if web.https() else ", on the office network"
    text = (
        f"Your dashboard link{where}:\n{web.login_link(person)}\n\n"
        f"It's yours only, and works once, on one device, within 10 minutes. That device then stays signed in for 30 days at {web.base_url()}"
    )
    sent = await say(context, person["telegram_id"], text, link_preview_options=LinkPreviewOptions(is_disabled=True))

    async def expire() -> None:  # a restart forgets this and the message stays, with a link that no longer works
        await asyncio.sleep(web.LINK_SECONDS)
        await quietly(context.bot.delete_message(person["telegram_id"], sent.message_id))

    task = asyncio.create_task(expire())
    TIMERS.add(task)
    task.add_done_callback(TIMERS.discard)


# --- on leave ---------------------------------------------------------------


NOT_YOURS = "Only they, their admin or a super admin can say when someone is away."
HOW_AWAY = "Say for example “/away tomorrow”, “/away 2 Jan to 5 Jan” or “/away off”."


def _marked(context: Context, person: sqlite3.Row, me: sqlite3.Row, before: tuple | None) -> tuple[str, InlineKeyboardMarkup]:
    """What their leave is now, with a button that puts it back the way it was."""
    now = store.leave(store.person(context.bot_data["db"], person["id"]))
    own = person["id"] == me["id"]
    if now:
        text = f"{'You are' if own else person['name'] + ' is'} away {store.said_days(*now)}.".replace("You are", "You're")
    else:
        back = "You're back." if own else f"{person['name']} is back."
        text = f"{back} I removed {'your' if own else 'their'} leave {store.said_days(*before)}."
    days = [f"{day:%Y%m%d}" if day else "" for pair in (now, before) for day in pair or (None, None)]
    return text, keyboard([("Undo", ":".join(["away", str(person["id"]), *days]))])


async def leave_said(context: Context, me: sqlite3.Row, words: str, message: Message, trouble: str = "", said: moves.Leave | None = None) -> bool:
    """True if this was about somebody being away, and it is dealt with: set, ended, or asked which days."""
    db, chat, today = context.bot_data["db"], me["telegram_id"], datetime.now(tk.IST).date()
    reply = None if said else message.reply_to_message
    asked = context.bot_data.setdefault("asked_away", {}).get(me["id"])  # (our question, about whom, the first day if that is known)
    if reply and (not asked or asked[0].message_id != reply.message_id):
        return False  # a reply about a ticket
    if reply and (whole := moves.leave(words, today)):
        about = store.person(db, asked[1])
        if set(whole.who.lower().split()) - set(about["name"].lower().split()) if whole.who else asked[1] != me["id"] and re.search(r"\bi(?:m\b|\b)", words, re.I):
            reply = None  # they say it about somebody else, so it is no answer to our question
    if reply:
        _, person_id, first = asked
        rest = re.sub(r"^\W*(?:till|until|to)\b", "", words, flags=re.I)
        said = first and moves.leave(f"I'm away from {first.day} {first:%B %Y} to {rest}", today)
        if not said or not said.last:
            said = moves.leave(words, today) or moves.leave(f"I'm away {words}", today)
        if not said:
            return False
        person = store.person(db, person_id)
        if not person:
            return False
        if not said.back and not said.last:
            said = said._replace(first=said.first or first)
    else:
        said = said or moves.leave(words, today)
        if not said:
            return False
        person = me
        if said.who:
            name = said.who.lower()
            named = [one for one in store.people(db) if set(name.split()) <= set(re.findall(r"[\w.']+", f"{one['name']} {one['also_called']}".lower()))]
            named = [one for one in named if one["name"].lower() == name] or named
            if not named:
                return False  # "the board is away till Friday" is about no person
            if len(named) > 1:
                await say(context, chat, f"I know more than one {said.who}. Say the full name.")
                return True
            person = named[0]
    if trouble:  # what was heard may be wrong, and others are told at once
        await say(context, chat, f"I heard: “{clip(words, 600, '…')}”\n\n⚠️ {trouble} So nothing was changed. Please say it again, or type it.")
        return True
    if not store.may_set_away(db, me, person["id"]):
        await say(context, chat, NOT_YOURS)
        return True
    before, own = store.leave(person), person["id"] == me["id"]
    if said.back:
        if not before:
            await say(context, chat, "You're not marked as away." if own else f"{person['name']} isn't marked as away.")
            return True
    elif not said.last:
        if said.first:
            start = f"{'You' + chr(39) + 're' if own else person['name'] + ' is'} away from {store.said_day(said.first)}. Until which day?"
        else:
            start = f"Which days {'are you' if own else 'is ' + person['name']} away? Say for example “till Friday” or “2 to 5 January”."
        sent = await say(context, chat, start, reply_markup=ForceReply(input_field_placeholder="till Friday"))
        context.bot_data["asked_away"][me["id"]] = (sent, person["id"], said.first)
        return True
    try:
        store.set_away(db, person["id"], said.first, said.last, me["id"])
    except store.NotAllowed as error:
        await say(context, chat, str(error))
        return True
    context.bot_data["asked_away"].pop(me["id"], None)
    text, buttons = _marked(context, person, me, before)
    await say(context, chat, text, reply_markup=buttons)
    await deliver(context)
    return True


async def on_away(update: Update, context: Context) -> None:
    """Undo, under a message that says somebody is away or back."""
    query, db = update.callback_query, context.bot_data["db"]
    _, person_id, *days = query.data.split(":")
    me, person = store.by_telegram(db, query.from_user.id), store.person(db, int(person_id))
    if not person or not store.may_set_away(db, me, person["id"]):
        await quietly(query.answer(NOT_YOURS, show_alert=True))
        return
    now = store.leave(person)
    if days[:2] != ([f"{day:%Y%m%d}" for day in now] if now else ["", ""]):
        await quietly(query.answer("That has changed since, so I left it as it is.", show_alert=True))
        return
    old = [datetime.strptime(day, "%Y%m%d").date() for day in days[2:] if day]
    if old and old[1] < datetime.now(tk.IST).date():
        old = []  # it has ended meanwhile
    store.set_away(db, person["id"], *(old or (None, None)), me["id"])
    who = "You're" if person["id"] == me["id"] else f"{person['name']} is"
    text = f"Undone. {who} away {store.said_days(*old)}." if old else f"Undone. {who} not marked as away."
    await quietly(query.answer())
    await quietly(context.bot.edit_message_text(text, chat_id=me["telegram_id"], message_id=query.message.message_id))
    await deliver(context)


async def on_away_command(update: Update, context: Context) -> None:
    """/away"""
    db, message = context.bot_data["db"], update.effective_message
    me = store.by_telegram(db, update.effective_user.id)
    words = message.text.partition(" ")[2].strip()
    today = datetime.now(tk.IST).date()
    if words.lower() in ("off", "end", "back"):
        await leave_said(context, me, words, message, said=moves.Leave(back=True))
    elif words and (said := moves.leave(f"I'm away {words}", today)) and said.last:
        await leave_said(context, me, words, message, said=said)
    else:
        now = store.leave(me)
        state = f"You're away {store.said_days(*now)}." if now else "You're not marked as away."
        unclear = f"I didn't understand which days, so nothing changed.\n\n" if words else ""
        await say(context, me["telegram_id"], f"{unclear}{state}\n\n{HOW_AWAY}")
    await quietly(context.bot.delete_message(me["telegram_id"], message.message_id))


# --- voice notes and typed replies ------------------------------------------


def lowest(db: sqlite3.Connection, me: sqlite3.Row) -> tuple[sqlite3.Row | None, str]:
    """A message that replies to nothing goes to the card at the bottom of the chat, if that one is waiting for words."""
    held = db.execute("SELECT * FROM cards WHERE person_id = ? ORDER BY message_id DESC", (me["id"],)).fetchone()
    row = held and store.get(db, held["ticket_id"])
    if not row or not store.may_see(db, me, row):
        return None, ""
    if row["status"] == "draft" and row["requester_id"] == me["id"] or editing(db, me, row) and not moved_on(db, me, row):
        return row, "edit"
    last = history(db, row["id"])
    heard = last and last[0]["kind"] == "comment" and last[0]["person_id"] != me["id"] and not store.aside(db, row["id"], me["id"])
    if heard or held["question_id"] and row["status"] == "blocked":
        return row, "comment"
    return None, ""


def answering(db: sqlite3.Connection, me: sqlite3.Row, message: Message) -> tuple[sqlite3.Row | None, str]:
    """The ticket this message is for, and what it is: an edit, an owner or a comment."""
    reply = message.reply_to_message
    if not reply:
        row, purpose = lowest(db, me)
    else:
        asked = reply.text or ""
        held = db.execute(
            "SELECT * FROM cards WHERE person_id = ? AND (message_id = ? OR question_id = ?)", (me["id"], reply.message_id, reply.message_id)
        ).fetchone()
        # a card can mention other tickets, so what we remember comes first, then a line that starts with the number
        number = r"ticket (?:#|[^\n:]*-)(\d+)\b"  # "Ticket ATLAS-15: ...", and "Ticket #15" without a program or from before
        found = re.search(f"^{number}", asked, re.I | re.M) or re.search(number, asked, re.I)
        ticket_id = held["ticket_id"] if held else found and int(found[1])
        row = store.get(db, ticket_id) if ticket_id else None
        if not row or not store.may_see(db, me, row):
            return None, ""
        card = bool(held) and held["message_id"] == reply.message_id
        question = asked if not card and asked.startswith("Ticket ") else ""
        purpose = "comment"
        if row["status"] == "draft":
            purpose = "edit" if row["requester_id"] == me["id"] else ""
        elif CHANGE in question and store.may_edit(db, me, row) or card and editing(db, me, row) and not moved_on(db, me, row):
            purpose = "edit"
        elif (WHO in question or card) and row["status"] == "new" and store.may_edit(db, me, row):
            purpose = "owner"
        if not purpose:
            return None, ""
    if row:
        store.mark_read(db, me["id"], row["id"])
    return row, purpose


class Aim(NamedTuple):
    """Where words that reply to nothing belong. Plain rules and never a guess: what isn't clear is asked."""

    row: sqlite3.Row | None = None  # they change this ticket
    words: str = ""
    choose: list[sqlite3.Row] = []  # they may be for one of these. Ask
    new: bool = True  # and when asking, they may be a new ticket too
    look: sqlite3.Row | None = None  # they said only "send it" or its number: show it with its buttons
    drop: sqlite3.Row | None = None  # they want it deleted. Ask once more
    why: str = ""  # nothing can be done with them, and this is why


def waiting(db: sqlite3.Connection, me: sqlite3.Row) -> list[sqlite3.Row]:
    """Their tickets and changes that are written but not sent yet, the lowest in the chat first."""
    held = db.execute(
        """SELECT tickets.* FROM cards JOIN tickets ON tickets.id = ticket_id
           WHERE person_id = ? AND (status = 'draft' AND requester_id = person_id AND ticket != '' OR revision IS NOT NULL) ORDER BY message_id DESC""",
        (me["id"],),
    ).fetchall()
    return [row for row in held if row["status"] == "draft" or editing(db, me, row) and not moved_on(db, me, row)]


def cannot_divide(db: sqlite3.Connection, me: sqlite3.Row, row: sqlite3.Row) -> str:
    """Why they can't put a subticket under this ticket, or nothing if they can."""
    if not store.directs(me):
        return "Only an admin can add subtickets, so I changed nothing. Send it as one ticket, and they divide it."
    if row["parent_id"]:
        return f"{store.number(row)} is a subticket itself, and a subticket can't have its own, so I changed nothing. Its main ticket is {store.number(store.get(db, row['parent_id']))}: say that number."
    return ""


def programs_said(db: sqlite3.Connection, words: str) -> set[str]:
    return {store.now_called(db, code).upper() for code in store.programs(db) if tk._has(words, code, any_case=True)}


def under(db: sqlite3.Connection, me: sqlite3.Row, words: str) -> Aim | None:
    """They ask for a subticket and say no number: the main ticket that waits, or the only one it can be. Otherwise they choose."""
    if not tk.asks_subticket(words) or tk.before_asking(words, store.words(db)):  # with work of its own first, it is a new ticket that has a subticket
        return None
    if not store.directs(me):
        return Aim(why=cannot_divide(db, me, None)) if not store.may_raise(me) else None
    program = lambda row: (tk.Ticket.model_validate_json(row["ticket"]).project_code or "").upper()
    said = programs_said(db, words)
    fits = lambda rows: [row for row in rows if program(row) in said] or rows if said else rows
    held = [row for row in waiting(db, me) if not row["parent_id"]]
    if held := [row for row in held if parts_waiting(row)][:1] or fits(held):
        return Aim(held[0], words) if len(held) == 1 else Aim(words=words, choose=held)
    sent = db.execute(f"SELECT * FROM tickets WHERE parent_id IS NULL AND status NOT IN ('draft', 'done', 'cancelled') AND {store.sees(me)} ORDER BY id DESC").fetchall()
    if not sent:
        return Aim(why="There is no open ticket to put a subticket under. Say the main ticket first, then its subtickets.")
    can = fits(sent)
    if len(can) == 1:
        return Aim(can[0], words)
    about = {*tk._content(words)}
    return Aim(words=words, choose=sorted(can, key=lambda row: -len(about & {*tk._content(store.title(row))})), new=False)


def by_number(db: sqlite3.Connection, me: sqlite3.Row, words: str) -> Aim | None:
    """The ticket they call by its number, the way the bot writes it: "ATLAS-19, high priority"."""
    programs, part = store.programs(db), tk.asks_subticket(words)
    names = moves.named(words, programs)
    if not names or moves.said(words, programs) and not part:  # "15 is done. Meera, check pin 14" is more than one thing
        return None
    rest = asked = words
    for one in reversed(names):
        rest = moves.without(rest, one)
        asked = f"{asked[:one.start]}it{asked[one.end:]}"
    how = bool(moves.ASKS_HOW.fullmatch(asked))
    drop = bool(moves.ASKS_DELETE.fullmatch(asked))
    buttons = how or drop or bool(moves.ONLY_BUTTONS.fullmatch(rest))
    details = buttons or tk.only_details(rest, store.words(db), programs)
    one = next((one for one in names if one.sure), names[0])
    clear = one.sure or details or part  # "create a subticket for ticket 19": it is for that one, wherever they say the number
    row = store.get(db, one.id)
    called = f"{store.now_called(db, one.program).upper()}-{one.id}" if one.program else f"#{one.id}"
    if not how and (one.alone or not one.program and (not row or row["status"] in ("done", "cancelled"))):  # "3 is for Meera", said to a list of subtickets
        listed = next((row for row in waiting(db, me) if len(parts_waiting(row)) >= one.id), None)
        if listed:
            return Aim(listed, f"{words[:one.start]}number {one.id}{words[one.end:]}")
    if one.alone and not details and not part:
        return None  # "15, please" or a list they count out
    if len({one.id for one in names}) > 1 and (details or part):
        return Aim(why="That names more than one ticket, so I changed nothing. Please say it for one ticket at a time.")
    other = row and one.program and store.number(row) not in (called, f"#{one.id}")  # "ORION 19" isn't ATLAS-19
    if not row or other or not store.may_see(db, me, row) or row["status"] == "draft" and row["requester_id"] != me["id"]:
        if not details and not part and not (one.sure and not one.program):
            return None  # "ORION 40 needs a new cable" can be a new task
        there = f" Number {one.id} is {store.number(row)}: “{clip(store.title(row), 60, '…')}”." if other and row["ticket"] and store.may_see(db, me, row) and row["status"] != "draft" else ""
        return Aim(why=f"I can't find a ticket {called} of yours, so I changed nothing.{there}")
    if drop and row["status"] != "draft":
        return unwanted(db, me, row)
    if row["status"] in ("done", "cancelled") and not how:
        return Aim(why=f"Ticket {store.number(row)} is {store.LABELS[row['status']].lower()}, so I changed nothing.") if clear else None
    if buttons:
        return Aim(look=row)
    if part:
        if why := cannot_divide(db, me, row):
            return Aim(why=why)
        main, said = tk.Ticket.model_validate_json(row["ticket"]).project_code, store.now_called(db, tk.program_of_subticket(words, store.words(db), programs))
        if main and said and tk._letters(said) != tk._letters(main):  # one of the two was heard wrong
            return Aim(why=f"Ticket {store.number(row)} is for {main} and not {said}, so I changed nothing. A subticket has the program of its main ticket. Please say it again with the right number.")
    if not store.may_edit(db, me, row):
        return Aim(why=f"Ticket {store.number(row)} isn't yours to change. To say something about it, reply to its message or use the dashboard.") if clear and store.may_raise(me) else None
    return Aim(row, words) if clear else Aim(words=words, choose=[row])


def unwanted(db: sqlite3.Connection, me: sqlite3.Row, row: sqlite3.Row) -> Aim:
    """"Delete it", about a ticket that was sent."""
    number = store.number(row)
    if row["status"] == "cancelled":
        return Aim(why=f"Ticket {number} is deleted already.")
    if store.may_move(db, me, row, "cancelled"):
        return Aim(drop=row)
    if row["status"] == "done" and store.may_edit(db, me, row):
        return Aim(why=f"Ticket {number} is finished, so it stays in the log. Only a super admin can delete it.")
    return Aim(why=f"Ticket {number} isn't yours to delete. If something is wrong with it, reply to its message and say what.")


def by_meaning(db: sqlite3.Connection, me: sqlite3.Row, words: str) -> Aim | None:
    """No number was said. Only what a ticket lacked goes into the one that waits; work is a new ticket."""
    programs, known, open_ones = store.programs(db), store.words(db), waiting(db, me)
    listed = next((row for row in open_ones if parts_waiting(row)), None)
    main = tk.without_main(words)
    if listed and (main or tk.SUBTICKET_FIRST.match(words) or tk._ABOUT_SUBTICKET.match(words)):
        return Aim(listed, words)
    if part := under(db, me, words):
        return part
    if main and tk.only_details(main, known, programs):  # without a list it is the one that waits
        words = main
    if moves.ONLY_BUTTONS.fullmatch(words):
        return Aim(look=open_ones[0]) if open_ones else None
    if tk.only_details(words, known, programs):
        if not open_ones:
            return Aim(why="There is no task in that, so I made no ticket. If it is for a ticket you sent, say its number too, for example “ATLAS-19, by Friday”.")
        program = lambda row: (tk.Ticket.model_validate_json(row["ticket"] if row["status"] == "draft" else json.loads(row["revision"])["ticket"]).project_code or "").upper()
        said = programs_said(db, words)
        fits = [row for row in open_ones if program(row) in said]
        none = [row for row in open_ones if not program(row)]
        can = fits + none if said else none[:1] if tk.UNKNOWN_PROGRAM.search(words) else []
        if said and not can and len(open_ones) == 1 and tk._PROGRAM_IS.search(words):
            can = open_ones  # "the program is Orion" puts it right
        if len(can) > 1 or said and not can:  # two fit, or theirs is for another program
            return Aim(words=words, choose=can or open_ones[:1], new=False)
        return Aim((can or open_ones)[0], words)
    if (rest := tk.without_pointer(words)) and tk.only_details(rest, known, programs):  # "the second one is for Meera", of a list that is sent
        return Aim(why="I don't know which ticket you mean. Subtickets that are sent have their own numbers, so say that one, for example “ATLAS-20 is for Meera”.")
    if not open_ones:
        return None
    if listed and len(empty := [part for part in parts_waiting(listed) if part.ticket.title == tk.NO_TASK]) == 1:
        named = store.match(store.people(db), words)  # I asked what has to be done, and this is the answer
        if not named or named["name"] == empty[0].ticket.owner:
            return Aim(listed, words)
    last = open_ones[0]
    if moves.LAST_ONE.search(words):
        return Aim(last, moves.LAST_ONE.sub("it", words))
    t = tk.Ticket.model_validate_json(last["ticket"])
    named = store.match(store.people(db), words)
    if named and named["name"] != t.owner:
        return None  # "also, Rohith writes the driver"
    return Aim(words=words, choose=[last]) if moves.GOES_ON.search(words) or t.title == tk.NO_TASK else None


async def aimed(context: Context, me: sqlite3.Row, aim: Aim, message: Message, heard: str = "") -> bool:
    """True if these words are dealt with now: nothing to change, or it has been asked."""
    chat, last = me["telegram_id"], {"reply_parameters": ReplyParameters(message.message_id, allow_sending_without_reply=True)}
    first = f"I heard: “{clip(heard, 600, '…')}”\n\n" if heard else ""
    if aim.look:
        await show(context, me, aim.look["id"], fresh=True)
    elif aim.drop:
        db = context.bot_data["db"]
        row, parts, owner = aim.drop, store.progress(db).get(aim.drop["id"]), store.person(db, aim.drop["owner_id"])
        left = parts["total"] - parts["done"] if parts else 0
        told = f" Its {left} open subticket{'s' * (left != 1)} will be deleted too, and everyone working on them will be told." if left else f" {owner['name']} will be told." if owner and owner["id"] != me["id"] else ""
        await say(context, chat, f"{first}🗑 Delete {store.number(row)}, “{clip(store.title(row), 200, '…')}”?{told}", reply_markup=keyboard([("Delete", f"delete:{row['id']}"), ("Keep it", f"leave:{row['id']}")]), **last)
    elif aim.why:
        await say(context, chat, f"{first}⚠️ {aim.why}", **last)
    elif aim.choose:  # the button finds their words by the message it replies to
        part = tk.asks_subticket(aim.words)
        buttons = [[(f"{'Under' if part else 'Add to'} {store.number(row)}: {clip(store.title(row), 40, '…')}", f"pick:add:{row['id']}")] for row in aim.choose[:NAMES_SHOWN]]
        buttons.append([("➕ New ticket", "pick:new:0") if aim.new else ("Something else", "pick:none:0")])
        which = "Which ticket is the subticket part of?" if part else "Is this for that ticket, or a new one?" if aim.new else "Which ticket is this for?"
        await say(context, chat, f"{first}❓ {which}", reply_markup=keyboard(*buttons), **last)
    return not aim.row


async def react(context: Context, chat: int, message: Message, emoji: str) -> None:
    await quietly(context.bot.set_message_reaction(chat, message.message_id, emoji))


async def fetch(sent) -> io.BytesIO:
    """What they sent, kept in memory only. Tried for a few minutes, as asking them to send it again may not reach them either."""
    for wait in (5, 30, 120, 0):
        contents = io.BytesIO()
        try:
            await (await sent.get_file()).download_to_memory(contents)
            contents.seek(0)
            return contents
        except TelegramError as error:
            if not wait or isinstance(error, BadRequest):  # the second: Telegram will never hand it over
                raise
            log.warning("Couldn't fetch what someone sent, trying again in %s s: %s", wait, error)
            await asyncio.sleep(wait)


async def on_voice(update: Update, context: Context) -> None:
    await hear(context, store.by_telegram(context.bot_data["db"], update.effective_user.id), update.effective_message)


async def hear(context: Context, me: sqlite3.Row, message: Message, new: bool = False, into: sqlite3.Row | None = None) -> None:
    """`new`: they told us that this voice note is a new ticket. `into`: or which ticket it is for."""
    chat, voice = me["telegram_id"], message.voice or message.audio
    if voice.duration > MAX_SECONDS:
        await say(context, chat, "That's over 10 minutes. Please send it as shorter voice notes.")
        return
    if LISTENING[me["id"]] >= VOICE_WAITING:
        await say(context, chat, f"I'm still writing your last {VOICE_WAITING} voice notes. Please send this one again in a minute.")
        return
    LISTENING[me["id"]] += 1
    try:
        with unfinished(context.bot_data["db"], me, message):
            await react(context, chat, message, "👀")
            async with HEARING[me["id"]]:
                await listen(context, me, message, voice, new, into)
    finally:
        LISTENING[me["id"]] -= 1


async def listen(context: Context, me: sqlite3.Row, message: Message, voice, new: bool, into: sqlite3.Row | None) -> None:
    db, chat, alone = context.bot_data["db"], me["telegram_id"], not message.reply_to_message
    # those who give out work mostly mean a new ticket when they reply to nothing; the words decide
    row, purpose = (into, "edit") if into else answering(db, me, message) if not new and not (alone and store.may_raise(me)) else (None, "")
    warming = asyncio.create_task(asyncio.to_thread(tk.warm_up))
    await quietly(context.bot.send_chat_action(chat, ChatAction.TYPING))
    audio = await fetch(voice)
    async with MODELS:
        heard, respelled, trouble = await asyncio.to_thread(tk.transcribe, audio, store.words(db))
    await warming
    if not heard:
        await say(context, chat, f"🔇 I couldn't turn that voice note into text, so nothing was changed. {trouble} Hold the phone closer and say it again, or type it.")
        return
    if alone and not new and not into and moves.ASKS_HOW_ALL.fullmatch(heard):
        await how_they_stand(context, me, "recap" if store.may_raise(me) else "today")
        return
    if not new and not into and await leave_said(context, me, heard, message, trouble):
        return
    purpose = aims_at_part(me, row, purpose, heard)
    aim = by_number(db, me, heard) if alone and not new and not into else None
    if row and row["status"] != "draft" and moves.ASKS_DELETE.fullmatch(heard):
        aim = unwanted(db, me, row)
    if alone and not into and moves.asks_new(heard) and not (aim and aim.row):
        row, purpose, new, aim = None, "", True, None
    if not new and not into and await moved(context, me, row, purpose, heard, message, trouble):
        return
    if alone and not new and not into and store.may_raise(me):
        aim = aim or by_meaning(db, me, heard)
    words = heard
    if aim:
        if await aimed(context, me, aim, message, heard):
            return
        row, purpose, words = aim.row, "edit", aim.words
    if not row and not new and not store.may_raise(me):
        await which_ticket(context, me, heard, trouble, message=message)
        return
    if trouble and row:  # a new ticket is shown before it is sent; this would go straight onto one that is there
        await say(context, chat, f"🔇 I heard: “{clip(heard, 600, '…')}”\n\n⚠️ {trouble} So I didn't add it to ticket {store.number(row)}. Please say it again, or type it.")
        return
    if not await for_work(context, me, heard, not row):
        return
    if not row:
        row, purpose = await begin(context, me, heard, message.message_id, respelled, trouble), ""
    elif purpose in ("edit", "owner"):  # deleted later; what someone said to a colleague stays
        store.add_voice_correction(db, row["id"], message.message_id)
        if purpose == "edit" and store.get(db, row["id"])["status"] != "cancelled":
            text = f"Heard, for ticket {store.number(row)}:\n{clip(heard, CARD_MOST)}\n\nWriting your change…"
            async with SENDING:
                await quietly(ring(context, me, row["id"], shown=(esc(text), None)))
    await on_words(context, me, row, purpose, words, message, respelled)


async def for_work(context: Context, me: sqlite3.Row, words: str, new_ticket: bool = False) -> bool:
    """False, after telling them why, if this doesn't belong on the board. Nothing of it is kept."""
    for pause in CHECK_AGAIN:
        if pause:
            await asyncio.sleep(pause)
        if (kind := await asyncio.to_thread(guard.judge, words)) != "unchecked":
            break
    if kind == "unchecked":
        await say(context, me["telegram_id"], guard.UNCHECKED)
        return False
    if kind == "offensive" or kind == "personal" and new_ticket:
        log.warning("Refused %s content from person %s", kind, me["id"])
        await say(context, me["telegram_id"], guard.OFFENSIVE if kind == "offensive" else guard.PERSONAL)
        return False
    return True


async def begin(context: Context, me: sqlite3.Row, words: str, voice_message_id: int, spelled: list[str], trouble: str = "") -> sqlite3.Row:
    """A new ticket, shown before it is written, so the words survive if the next step fails, and a reply to this tries again."""
    db = context.bot_data["db"]
    with db:  # from here on the words are saved as a draft, which start-up writes and shows by itself
        row = store.get(db, store.add_draft(db, me["id"], words, voice_message_id))
        store.finished(db, me["id"], voice_message_id)
    store.update(db, row["id"], note=json.dumps({"spelled": spelled, "sound": trouble}))
    async with WRITING[row["id"]], SENDING:  # held, or the card would say writing it had failed
        await quietly(ring(context, me, row["id"]))  # if this is lost, the written ticket still comes
    return row


@noted
async def on_file(update: Update, context: Context) -> None:
    """A photo or document sent as a reply to a ticket is kept with that ticket, with its caption as a comment."""
    message, db = update.effective_message, context.bot_data["db"]
    me = store.by_telegram(db, update.effective_user.id)
    chat, sent = me["telegram_id"], message.document or message.photo[-1]
    row, _ = answering(db, me, message) if message.reply_to_message else (None, "")
    if not row or row["status"] == "draft":
        await say(context, chat, "To add a file to a ticket, send it as a reply to that ticket's message.")
        return
    if (sent.file_size or 0) > MAX_FILE:
        await say(context, chat, "Telegram only lets me fetch files up to 20 MB. Please add this one on the dashboard.")
        return
    if message.caption and not await for_work(context, me, message.caption):
        return
    contents, name = (await fetch(sent)).getvalue(), getattr(sent, "file_name", None) or f"photo-{store.now()[:10]}.jpg"
    if problem := await asyncio.to_thread(guard.file_problem, name, contents):
        await say(context, chat, problem)
        return
    store.add_file(db, row["id"], name, contents, me["id"])
    if message.caption:
        store.comment(db, row["id"], message.caption, me["id"])
    store.finished(db, me["id"], message.message_id)
    await react(context, chat, message, "👍")
    await deliver(context)


async def on_video(update: Update, context: Context) -> None:
    await say(context, update.effective_user.id, guard.VIDEO)


@noted
async def on_text(update: Update, context: Context) -> None:
    message, db = update.effective_message, context.bot_data["db"]
    me = store.by_telegram(db, update.effective_user.id)
    words = message.text.strip()  # as they typed it: only what was heard needs its names put right
    if not message.reply_to_message and moves.ASKS_HOW_ALL.fullmatch(words):
        await how_they_stand(context, me, "recap" if store.may_raise(me) else "today")
        return
    if await leave_said(context, me, words, message):
        return
    aim = None if message.reply_to_message else by_number(db, me, words)
    if not message.reply_to_message and moves.asks_new(words) and not (aim and aim.row):
        await typed_ticket(context, me, message)
        return
    row, purpose = answering(db, me, message) if not aim else (None, "")
    if row and row["status"] != "draft" and moves.ASKS_DELETE.fullmatch(words):
        aim = unwanted(db, me, row)
    if not aim and not message.reply_to_message:
        aim = under(db, me, words)
    purpose = aims_at_part(me, row, purpose, words)
    if await moved(context, me, row, purpose, words, message):
        return
    if aim:
        if await aimed(context, me, aim, message):
            return
        row, purpose, words = aim.row, "edit", aim.words
    if row:
        if not await for_work(context, me, words):
            return
        await on_words(context, me, row, purpose, words, message)
    elif not store.may_raise(me) and (store.open_count(db, me["id"]) or len(words.split()) > 3):  # "Thanks" needs no answer about tickets
        await which_ticket(context, me, message=message)
    else:
        await say(context, me["telegram_id"], f"{help_text(me)} To answer about a ticket, reply to its message.")


async def typed_ticket(context: Context, me: sqlite3.Row, message: Message) -> None:
    words = message.text.strip()
    with unfinished(context.bot_data["db"], me, message):  # also reached by a tap on "New ticket"
        if await for_work(context, me, words, new_ticket=True):
            row = await begin(context, me, words, message.message_id, [])
            await on_words(context, me, row, "", words, message)


def _found(db: sqlite3.Connection, me: sqlite3.Row, move: moves.Move) -> list[sqlite3.Row]:
    """Their open tickets that this can be about."""
    mine = [store.get(db, ticket_id) for ticket_id in daily.in_order(db, me["id"], datetime.now(tk.IST).date())]
    if move.about:
        named = set(re.findall(r"\w+", move.about.lower()))
        mine = [row for row in mine if named <= set(re.findall(r"\w+", " ".join(map(str, [store.title(row), tk.Ticket.model_validate_json(row["ticket"]).project_code])).lower()))] or mine
    return mine


async def moved(context: Context, me: sqlite3.Row, row: sqlite3.Row | None, purpose: str, words: str, message: Message, trouble: str = "") -> bool:
    """True if they said how far their tickets are, and that is done now or has been asked back. Never guesses which ticket."""
    db, chat = context.bot_data["db"], me["telegram_id"]
    said, reply = moves.said(words, store.programs(db)), bool(message.reply_to_message)
    here = row if row and reply and row["status"] != "draft" else None
    if not said or purpose == "owner" or store.full(me) and tk.asks_subticket(words):
        return False
    if not here and store.may_raise(me) and any(move.note and move.status != "blocked" for move in said):
        return False  # "15 is done. Meera, check pin 14": there is more in it, so it is shown as a new ticket
    if row and row["status"] == "draft" and not all(move.ids for move in said):
        return False  # they are talking about the draft in front of them
    plan, unknown = [], []  # which ticket goes where, and what they named that isn't there
    for move in said:
        if move.ids:
            rows = [store.get(db, ticket_id) for ticket_id in move.ids]
            for ticket_id, one in zip(move.ids, rows):
                called = f"{store.now_called(db, move.programs[ticket_id]).upper()}-{ticket_id}" if ticket_id in move.programs else None  # "ORION 15" isn't ATLAS-15
                if not one or one["status"] == "draft" or not store.may_see(db, me, one) or called and tk._letters(called) != tk._letters(store.number(one)):
                    unknown.append(called or f"#{ticket_id}")
        elif here and not move.about:
            if here["owner_id"] != me["id"] and not (move.order and store.may_move(db, me, here, move.status)):
                return False  # "it's done" from someone else is something they tell the owner
            rows = [here]
        else:
            rows = _found(db, me, move)
            if here and move.about and len(rows) != 1:
                return False  # a comment that happens to sound like one
            if len(rows) != 1:
                if not rows:
                    return False
                await which_ticket(context, me, words, trouble, move, rows)
                return True
        plan += [(one, move) for one in rows]
    if unknown:
        there = f"{'tickets' if len(unknown) > 1 else 'a ticket'} {', '.join(unknown)}"
        await which_ticket(context, me, words, f"I can't find {there} among yours, so I changed nothing.")
        return True
    if trouble:  # what was heard may be wrong, and "done" is told to others at once
        for one, move in plan:
            await which_ticket(context, me, words, trouble, move, [one])
        return True
    for _, move in plan:
        if move.note and not await for_work(context, me, move.note):
            return True
    refused, done, ask_why = [], [], None
    for one, move in plan:
        label = store.LABELS[move.status]
        if not one["owner_id"]:
            refused.append(f"{store.number(one)}: choose who should do it first.")
        elif not store.may_move(db, me, one, move.status):
            refused.append(f"{store.number(one)}: " + ("it was deleted." if one["status"] == "cancelled" else f"only {store.name(db, one['owner_id'])} can say how far it is."))
        else:
            try:
                changed = store.set_status(db, one["id"], move.status, me["id"], move.note or None if move.status == "blocked" else None)
            except store.NotAllowed as error:
                refused.append(f"{store.number(one)}: {error}")
                continue
            if not changed and move.status == "in_progress":
                store.log(db, one["id"], me["id"], "still", "is still on it")
            if move.note and (move.status != "blocked" or not changed):
                store.comment(db, one["id"], move.note, me["id"])
            if move.status == "blocked" and not move.note and one["owner_id"] == me["id"] and not store.get(db, one["id"])["blocked_reason"]:
                ask_why = one["id"]
            done.append(f"{daily.SIGNS[move.status]} {store.number(one)} {clip(store.title(one), 60, '…')}: {label.lower()}" + (f". {clip(move.note, 200, '…')}" if move.note else ""))
    store.finished(db, me["id"], message.message_id)  # saved; what follows only shows it
    await react(context, chat, message, "👍" if done else "🤔")
    await deliver(context)
    if refused or len(done) > 1 or done and not here:
        await say(context, chat, "\n".join([*done, *(f"⚠️ {text}" for text in refused)]))
    if ask_why:
        await ask(context, me, ask_why, f"{WHY} Say it or type it.", "The new board from the vendor")
    await refresh_day(context, me)
    return True


async def which_ticket(
    context: Context, me: sqlite3.Row, heard: str = "", trouble: str = "", move: moves.Move | None = None, rows: list[sqlite3.Row] | None = None,
    message: Message | None = None,
) -> None:  # fmt: skip
    """Say plainly what wasn't clear, and offer their tickets to tap. `move`: what they said, if only the ticket is unclear.
    `message`: an engineer's, which may be work somebody gave them directly, or something to add to a ticket."""
    db = context.bot_data["db"]
    rows = rows if rows is not None else [store.get(db, ticket_id) for ticket_id in daily.in_order(db, me["id"], datetime.now(tk.IST).date())]
    words = (heard or message and message.text or "").strip()
    guess = None
    if words and not trouble and (not move or len(rows) > 1):  # "I finished the loopback test"
        guess = moves.by_title(words, {row["id"]: store.title(row) for row in rows})
        if guess and (not move or move.status == guess[1].status) and store.get(db, guess[0])["status"] != guess[1].status:
            rows, move = [store.get(db, guess[0])], guess[1]
        else:
            guess = None
    # a sentence is not thrown away: a tap puts it on the ticket. A word or two only shows it
    tell = bool(message and rows) and not move and not trouble and len(words.split()) > 3
    parts = [f"I heard: “{clip(heard, 600, '…')}”"] if heard else []
    if trouble:
        parts.append(f"⚠️ {trouble}")
    if guess:
        parts.append(f"Mark {store.number(rows[0])} as {store.LABELS[move.status].lower()}?")
    elif move and len(rows) == 1:
        parts.append("Is this right?")
    elif move:
        parts.append(f"Which ticket is {store.LABELS[move.status].lower()}?")
    elif tell:
        parts.append(f"❓ Which ticket is this for? Tap it and your words go on it as a message. To only look at one, say its number. To say how far it is, say for example “{rows[0]['id']} is done”.")
    elif rows:
        parts.append(f"❓ I need two things: which ticket, and how far it is. Say for example “{rows[0]['id']} is done” or “{rows[0]['id']} is blocked, the board is missing”. Or tap the ticket:")
    else:
        parts.append("You have no open tickets right now. I'll message you when you get one.")
    if message and not guess:
        more = "" if tell else " To tell someone something about a ticket, reply to its message."
        parts.append(f"Is it work somebody gave you directly? Tap New ticket for me.{more}")
    action = next(name for name, status in WORK_STATUS.items() if status == move.status) if move else "tell" if tell else "show"
    label = f"{store.LABELS[move.status]}: " if move else "Add to " if tell else ""
    colon = ":" if tell else ""
    buttons = [[(f"{label}{store.number(row)}{colon} {clip(store.title(row), 40, '…')}", f"pick:{action}:{row['id']}")] for row in rows[:NAMES_SHOWN]]
    if guess:
        buttons.append([(f"Just a message on {store.number(rows[0])}", f"pick:tell:{rows[0]['id']}")])
    elif move:
        buttons.append([("Something else", "pick:none:0")])
    last = {}
    if message:
        if not guess:
            buttons.append([("➕ New ticket for me", "pick:new:0")])
        last = {"reply_parameters": ReplyParameters(message.message_id, allow_sending_without_reply=True)}  # the button finds their words by it
    asked = await say(context, me["telegram_id"], "\n\n".join(parts), reply_markup=keyboard(*buttons) if buttons else None, **last)
    if move or tell:
        # shortcut: in memory, so after a restart a tap on a voice note's question asks for it again, and a reason is asked anew
        context.bot_data.setdefault("asked", {})[me["telegram_id"], asked.message_id] = (words, move.note if move else "")


async def on_pick(update: Update, context: Context) -> None:
    """A tap on one of the tickets offered by which_ticket. That message has done its work then."""
    query, db = update.callback_query, context.bot_data["db"]
    _, action, ticket_id = query.data.split(":")
    me, row = store.by_telegram(db, query.from_user.id), store.get(db, int(ticket_id))
    if action in ("new", "add"):
        said = getattr(query.message, "reply_to_message", None)  # gone if they deleted it, or after two days
        again = "" if said else f"I don't have your message any more. Please send it again, starting with “{f'ticket {ticket_id}' if action == 'add' else 'new ticket'}”."
        if action == "add" and (not row or row["status"] in ("done", "cancelled") or not store.may_edit(db, me, row)):
            said, again = None, "That ticket has already been dealt with."
        await quietly(query.answer(again or None, show_alert=bool(again)))
        await quietly(remove(context, me["telegram_id"], query.message.message_id, "Answered."))
        if said and action == "new":
            await (typed_ticket(context, me, said) if said.text else hear(context, me, said, new=True))
        elif said and not said.text:
            await hear(context, me, said, into=row)
        elif said:
            with unfinished(db, me, said):
                if await for_work(context, me, said.text):
                    await on_words(context, me, row, "edit", said.text, said)
        return
    held, key = context.bot_data.setdefault("asked", {}), (me["telegram_id"], query.message.message_id)
    if key in held and held[key] is None:  # tapped twice
        await quietly(query.answer())
        return
    said = getattr(query.message, "reply_to_message", None)
    words, note = held.get(key) or (said and said.text or "", "")
    if action == "tell":
        held[key] = None
        if not await add_words(query, context, me, row, words, said):
            held[key] = words, note  # refused or not checked: the buttons stay, and work
        return
    if action == "none":
        await quietly(query.answer(f"Nothing was changed. Say for example {SAY_FOR_EXAMPLE}."))
    elif not row or not store.may_see(db, me, row):
        await quietly(query.answer("You can't open that ticket."))
    elif action == "show":
        await quietly(query.answer())
        await show(context, me, row["id"], fresh=True)
    else:
        held[key] = None
        if note and not await for_work(context, me, note):
            held[key] = words, note
            await quietly(query.answer())
            return
        await on_work(query, context, me, row, WORK_STATUS[action], note)
    await quietly(remove(context, me["telegram_id"], query.message.message_id, "Answered."))


async def add_words(query, context: Context, me: sqlite3.Row, row: sqlite3.Row | None, words: str, said: Message | None) -> bool:
    """Their sentence that had no ticket number goes on the one they tapped, and the question says where it went.
    False if the words may not or could not be added, so the question stays."""
    db, chat, question = context.bot_data["db"], me["telegram_id"], query.message.message_id
    if not words or not row or not store.may_see(db, me, row):
        again = "You can't open that ticket." if words else "I don't have your message any more. Please send it again, with the ticket's number."
        await quietly(query.answer(again, show_alert=True))
        await quietly(remove(context, chat, question, "Answered."))
        return True
    await quietly(query.answer())
    if not await for_work(context, me, words):
        return False
    store.comment(db, row["id"], words, me["id"])
    names = [one["name"] for one in store.thread(db, row["id"], me["id"]) if one["id"] != me["id"] and one["telegram_id"]]
    who_gets = f"{' and '.join(filter(None, [', '.join(names[:-1]), names[-1]]))} {'gets' if len(names) == 1 else 'get'} it" if names else "Nobody else gets it"
    text = f"💬 Added to ticket {store.number(row)}: {clip(store.title(row), 60, '…')}\n{who_gets} in Telegram."
    try:
        await context.bot.edit_message_text(text, chat_id=chat, message_id=question)
    except TelegramError:  # buttons and all would stay, so say it in a new message
        await quietly(say(context, chat, text))
    if said:
        await quietly(react(context, chat, said, "👍"))
    await clear_question(context, me, row["id"])
    await deliver(context)
    await refresh_day(context, me)
    return True


def own_words(db: sqlite3.Connection, row: sqlite3.Row, words: str) -> str:
    """Without the number of the ticket itself, which would land in its text or be taken for a line in its list of subtickets."""
    programs = store.programs(db)
    for one in reversed(moves.named(words, programs)):
        if one.id == row["id"] and not one.alone or one.alone and one.id > len(parts_waiting(row)):
            unknown = store.number(row).startswith("#")  # "ATLAS 19" said of #19 also says which program it is for
            words = moves.without(words, one, one.program if unknown else "") or words
            if parts_waiting(row) and tk.about_nobody(words, store.words(db), programs):
                words = f"The main ticket: {words}"  # they said its number, so it is about none of the lines
    return words


def sent_part(db: sqlite3.Connection, row: sqlite3.Row, words: str) -> str:
    """"The second one is for Meera", or "the subticket is critical", of subtickets that are sent already: those, with their numbers."""
    if parts_waiting(row) or tk.asks_subticket(words):
        return ""
    rest = tk.without_pointer(words)
    if not (rest and tk.only_details(f"{rest} by Friday", store.words(db), store.programs(db))) and not tk._ABOUT_SUBTICKET.match(words):
        return ""
    return part_lines(db, row["id"])


def aims_at_part(me: sqlite3.Row, row: sqlite3.Row | None, purpose: str, words: str) -> str:
    """"Create a subticket for Meera", in reply to a ticket that is sent, is no comment and nobody's name."""
    return "edit" if row and purpose in ("comment", "owner") and store.directs(me) and row["status"] not in ("done", "cancelled") and tk.asks_subticket(words) else purpose


async def on_words(
    context: Context, me: sqlite3.Row, row: sqlite3.Row, purpose: str, words: str, message: Message, spelled: list[str] = []
) -> None:
    """Typed or spoken words, once we know which ticket they are for and why."""
    db, chat = context.bot_data["db"], me["telegram_id"]
    if purpose == "edit":
        row = store.get(db, row["id"])
        words = own_words(db, row, words)
        parts = sent_part(db, row, words)
        why = f"The subtickets of {store.number(row)} have their own numbers now. Say the number of the one you mean:\n{parts}" if parts else ""
        if why := why or tk.asks_subticket(words) and cannot_divide(db, me, row):
            await show(context, me, row["id"])  # its card may still say that a change is being written
            await say(context, chat, why)
            return
    if purpose in ("", "edit"):
        if not await draft(context, me, row["id"], words if purpose else "", spelled, message_id=message.message_id):
            return
    elif purpose == "owner":
        if store.get(db, row["id"])["status"] != "new":  # cancelled or given away while this was being heard
            await say(context, chat, f"Ticket {store.number(row)} has already been dealt with, so I didn't change who has it.")
            return
        if not (owner := store.match(store.takers(db, me), tk.tidy(words, store.words(db))[0])):
            await ask(context, me, row["id"], f"{WHO} I don't know which person that is. Reply with the full name.", "Full name")
            return
        store.finished(db, me["id"], message.message_id)  # hand_over saves it before it sends anything
        await hand_over(context, me, row["id"], owner)
    else:
        store.comment(db, row["id"], words, me["id"])
    store.finished(db, me["id"], message.message_id)  # saved; what follows only shows it
    await clear_question(context, me, row["id"])
    # the card shows it now. What was spoken stays, as a transcript can be wrong, and so does a comment typed without Reply,
    # which may have been meant for another message
    if message.text and (message.reply_to_message or purpose == "edit"):
        await quietly(context.bot.delete_message(chat, message.message_id))
    elif purpose in ("owner", "comment"):
        await react(context, chat, message, "👍")
    await deliver(context)


async def draft(context: Context, me: sqlite3.Row, ticket_id: int, correction: str, spelled: list[str] = [], fresh: bool = False, message_id: int = 0) -> bool:
    """Write a ticket, or apply a correction to one, and show the result with buttons. Nobody else hears of it yet."""
    db = context.bot_data["db"]
    async with WRITING[ticket_id]:
        row = store.get(db, ticket_id)  # as it is now, not as it was before the listening started
        if row["status"] == "cancelled":
            await say(context, me["telegram_id"], f"Ticket {store.number(row)} was deleted, so I didn't change it.")
            return False
        try:
            return await write_draft(context, me, row, correction, spelled, fresh, message_id)
        except Exception:
            store.set_card(db, ticket_id, me["id"], stale=1)  # or the card would go on saying it is being written
            raise


async def write_draft(context: Context, me: sqlite3.Row, row: sqlite3.Row, correction: str, spelled: list[str], fresh: bool, message_id: int) -> bool:
    """False if nothing was changed."""
    db, chat, ticket_id = context.bot_data["db"], me["telegram_id"], row["id"]
    is_draft = row["status"] == "draft"
    pending = json.loads(row["revision"]) if editing(db, me, row) else {"said": "", "ticket": row["ticket"]}
    seen = max((line["id"] for line in history(db, ticket_id)), default=0)  # before writing, so later news still shows
    unshown = is_draft and not store.card(db, ticket_id, me["id"])  # it never arrived, so start afresh
    before = tk.Ticket.model_validate_json(pending["ticket"]) if pending["ticket"] and not unshown else None
    words = store.words(db)
    source = row["source"] + (f"\nCorrection: {pending['said']}" if pending["said"] else "")
    if correction and not before:  # writing it failed the first time
        source += f"\nCorrection: {correction}"
    today = datetime.now(tk.IST).date()
    old = json.loads((row["note"] if is_draft else pending.get("note")) or "{}")
    had = [tk.Part.model_validate(part) for part in old.get("parts", [])] if before else []
    heard = correction if before else tk.without_order(moves.without_opening(source), words)
    about, parts, unclear = heard, had, []
    await quietly(context.bot.send_chat_action(chat, ChatAction.TYPING))
    async with MODELS:
        if store.directs(me) and not row["parent_id"] and (had or tk.may_divide(heard, words, bool(before))):
            about, parts, unclear = await asyncio.to_thread(tk.divide, heard, words, today, me["name"], had, bool(before))
        if about:
            # what was said about subtickets must not find its way into the main ticket
            told = f"{before.title}. {before.details}" if before and parts else source if before else about
            after = await asyncio.to_thread(tk.write_ticket, told, words, today, me["name"], before, about if before else correction)
            if not before and tk.only_details(about, words, store.programs(db)):  # "create a ticket for Meera, P1"
                after = after.model_copy(update={"title": tk.NO_TASK, "details": ""})
        else:
            after = before or tk.Ticket(title=tk.NO_TASK, details="", owner=None, project_code=None, priority=None, due_date=None)

    if is_draft and not store.may_raise(me):
        details = keep_who_asked(db, me, before, after, correction) if before else after.details
        after = after.model_copy(update={"owner": me["name"], "details": details})  # "a task from Asha" is not for Asha
    other, main = "", store.get(db, row["parent_id"])
    if main:
        program = tk.Ticket.model_validate_json(main["ticket"])
        if before and after.project_code != before.project_code:
            other = other_program(after.project_code, program, called(main))
        after = after.model_copy(update={"project_code": program.project_code})
    if before and after == before and parts == had and unclear:
        await show(context, me, ticket_id)
        if had:
            await ask(context, me, ticket_id, f"{CHANGE} I don't know which subticket you mean. Say its number, or “the main ticket”.", "The second one is for Meera")
        else:
            await ask(context, me, ticket_id, f"{CHANGE} I couldn't tell who does what, so nothing is different. Say each subticket with its person.", "Meera tests the board, Anand writes the report")
        return False
    if before and after == before and parts == had:
        await show(context, me, ticket_id)
        wrong = tk.wrong_deadline(correction, today, before.due_date)
        unclear = not wrong and tk.unclear_date(correction)
        why = f"{wrong}. When is it due?" if wrong else f"{unclear}, so nothing is different. Say the month in words." if unclear else other or "I couldn't find a change in that, so nothing is different."
        await ask(context, me, ticket_id, f"{CHANGE} {why}", "By 5 January" if unclear else "By Friday" if wrong else "Pin 40, not 14")
        return False
    if before and not about:
        missing, invented = old.get("missing", []), old.get("invented", [])
    elif before:
        missing, invented = tk.edit_gaps(before, tk.without_wrong_deadline(about, today, before.due_date), after, words)
    else:
        missing, invented = tk.find_gaps(about, after, words)
    missing = [word for word in missing if word not in me["name"] and not (other and tk._has(other, word, any_case=True))]  # "GM here" needn't be in the ticket
    spelled = list(dict.fromkeys(old.get("spelled", []) + spelled))
    note = {"missing": missing, "invented": invented, "spelled": spelled, "sound": old.get("sound", ""), "program": other}
    if parts:
        unclear = list(dict.fromkeys([*tk.still_open(old.get("unclear", []), parts), *unclear]))
        note |= {"unclear": unclear, "parts": [part.model_dump(mode="json") for part in parts]}
    note = json.dumps(note)

    latest_row = store.get(db, ticket_id)  # the dashboard and other buttons don't wait for this
    if before and (latest_row["status"] == "cancelled" or latest_row["ticket"] != row["ticket"]):
        await show(context, me, ticket_id)
        await say(context, chat, f"Ticket {store.number(latest_row)} was changed or deleted while I was writing, so I didn't keep your change.")
        return False
    if is_draft:
        if before and before.project_code and after.project_code != before.project_code:
            store.forget_program(db, row["source"], before.project_code)
        if correction and before:
            source += f"\nCorrection: {correction}"
        store.update(db, ticket_id, source=source, ticket=after.model_dump_json(), note=note)
    else:
        said = "\n".join(filter(None, [pending["said"], correction]))
        store.update(db, ticket_id, revision=json.dumps({"said": said, "ticket": after.model_dump_json(), "by": me["id"], "note": note, "seen": seen}))
    store.finished(db, me["id"], message_id)  # saved, so sending it again would add it twice
    await show(context, me, ticket_id, fresh)  # saved first: if Telegram drops this, it is retried
    return True


def unshown_drafts(db: sqlite3.Connection) -> list[sqlite3.Row]:
    """Drafts of the last day that were heard but never shown, because the bot stopped or lost Telegram."""
    since = (datetime.now(tk.IST) - timedelta(days=1)).isoformat(timespec="seconds")
    return db.execute(
        """SELECT tickets.id, requester_id, ticket FROM tickets LEFT JOIN cards ON ticket_id = tickets.id AND person_id = requester_id
           WHERE status = 'draft' AND created_at > ? AND (ticket = '' OR message_id IS NULL) ORDER BY tickets.id""",
        (since,),
    ).fetchall()


async def recover(context: Context, rows: list[sqlite3.Row]) -> None:
    db = context.bot_data["db"]
    with db:  # a card may still say "Writing your change…" from before the stop, with no buttons
        db.execute(
            """UPDATE cards SET stale = 1 WHERE ticket_id IN
               (SELECT id FROM tickets WHERE status NOT IN ('done', 'cancelled') OR revision IS NOT NULL)"""
        )
    for row in rows:
        me = store.person(db, row["requester_id"])
        if not me or not me["telegram_id"]:
            continue
        try:
            if row["ticket"]:
                await show(context, me, row["id"], fresh=True)
            else:
                await draft(context, me, row["id"], "", fresh=True)
        except Exception:
            log.exception("Ticket %s still couldn't be shown", row["id"])


def workload(db: sqlite3.Connection, owner: sqlite3.Row, due: date | None = None) -> str:
    count = store.open_count(db, owner["id"])
    warning = "⚠️ " if count >= store.BUSY else ""
    note = store.away_note(owner, due)
    return f"{warning}{owner['name']} has {count or 'no'} open ticket{'s' * (count != 1)} right now." + (f"\n{note}" if note else "")


def name_buttons(db: sqlite3.Connection, me: sqlite3.Row, action: str, spoken: str | None = None) -> list[list[tuple[str, str]]]:
    """Names to tap, each with their open tickets. The people this person gives work to most come first, and whoever is on leave last.
    `spoken`: a name that several people have, so only those are asked about."""
    given = dict(
        db.execute(
            """SELECT owner_id, count(DISTINCT tickets.id) FROM tickets JOIN history ON ticket_id = tickets.id
               WHERE kind = 'assigned' AND person_id = ? GROUP BY owner_id""",
            (me["id"],),
        ).fetchall()
    )
    likely = sorted(store.could_be(db, me, spoken) or store.takers(db, me), key=lambda person: (bool(store.away(person)), -given.get(person["id"], 0)))[:NAMES_SHOWN]
    here = [(f"{person['name']} ({store.open_count(db, person['id'])} open)", f"{action}:{person['id']}") for person in likely if not store.away(person)]
    gone = [(f"{person['name']} (away till {store.said_day(last)})", f"{action}:{person['id']}") for person in likely if (last := store.away(person))]
    return [here[i : i + 2] for i in range(0, len(here), 2)] + [[button] for button in gone]  # a whole row each, or a phone cuts the day off


def dividing(db: sqlite3.Connection, me: sqlite3.Row, row: sqlite3.Row) -> str:
    """For whoever may divide the ticket: how, and who has nothing to do."""
    if not store.directs(me) or row["parent_id"]:
        return ""
    free = [someone["name"] for someone in store.takers(db, me) if someone["telegram_id"] and not someone["role"] and not store.away(someone) and not store.open_count(db, someone["id"])]
    more = f" and {len(free) - 8} more" if len(free) > 8 else ""
    return "\n\nTo divide it, say who does what." + (f"\nFree now: {', '.join(free[:8])}{more}." if free else "")


async def clear_question(context: Context, me: sqlite3.Row, ticket_id: int) -> None:
    db = context.bot_data["db"]
    held = store.card(db, ticket_id, me["id"])
    if held and held["question_id"]:
        store.set_card(db, ticket_id, me["id"], question_id=None)
        await quietly(context.bot.delete_message(me["telegram_id"], held["question_id"]))


async def ask(context: Context, me: sqlite3.Row, ticket_id: int, text: str, example: str) -> None:
    """A question that opens the keyboard. It is removed once answered, or when the next one replaces it."""
    # the reply carries "Ticket ATLAS-15" back to us, so it works even if the question was never noted
    number = store.number(store.get(context.bot_data["db"], ticket_id))
    sent = await say(context, me["telegram_id"], f"Ticket {number}: {text}", reply_markup=ForceReply(input_field_placeholder=example))
    await clear_question(context, me, ticket_id)
    store.set_card(context.bot_data["db"], ticket_id, me["id"], question_id=sent.message_id)


# --- buttons ----------------------------------------------------------------
# Every tap is saved before anything is sent, so a dropped connection can't undo it.


async def on_button(update: Update, context: Context) -> None:
    query, db = update.callback_query, context.bot_data["db"]
    action, ticket_id, *rest = query.data.split(":")
    me, row = store.by_telegram(db, query.from_user.id), store.get(db, int(ticket_id))
    if not row or not store.may_see(db, me, row):
        await quietly(query.answer("You can't open that ticket."))
        return
    store.mark_read(db, me["id"], row["id"])
    chat, tapped, held = me["telegram_id"], query.message.message_id, store.card(db, row["id"], me["id"])

    if action in DRAFT_ACTIONS:
        if WRITING[row["id"]].locked():
            await quietly(query.answer("I'm still writing your change. Use the new version when it comes.", show_alert=True))
        elif not (row["status"] == "draft" and row["requester_id"] == me["id"]) and not editing(db, me, row):
            await quietly(query.answer("That ticket has already been dealt with."))
        elif held and held["message_id"] != tapped:
            await quietly(query.answer("This is an older version. Use the newest one.", show_alert=True))
        else:
            store.set_card(db, row["id"], me["id"], message_id=tapped)
            await on_draft(query, context, me, row, action)
        return

    if action in ("delete", "leave"):
        await on_delete(query, context, me, row, action == "delete")
        return

    # they have no card, because they deleted it: the message they tapped takes its place
    if not held and (row["status"] != "draft" or row["requester_id"] == me["id"]):
        store.set_card(db, row["id"], me["id"], message_id=tapped)
    elif held and tapped < held["message_id"]:  # a newer one is their card still being sent
        await quietly(remove(context, chat, tapped, f"Ticket {store.number(row)}: see my newer message about it."))

    if action in WORK_STATUS:
        await on_work(query, context, me, row, WORK_STATUS[action])
    elif row["status"] in ("draft", "cancelled") or not store.may_edit(db, me, row):
        await quietly(query.answer("That ticket has already been dealt with."))
    elif action == "give" and (row["status"] not in store.OPEN or row["owner_id"] not in (None, me["id"])):
        await quietly(query.answer("That ticket has already been given to someone."))
    elif action == "give":
        owner = store.person(db, int(rest[0]))
        if not owner or not store.may_give(db, me, owner):
            await quietly(query.answer("You can't give tickets to that person."))
            return
        said, alert = await hand_over(context, me, row["id"], owner)
        await quietly(query.answer(said, show_alert=alert))
        await deliver(context)
    elif action == "change":
        await quietly(query.answer())
        mine = row["owner_id"] == me["id"]
        away = "\n\nTo delete the ticket, say “delete it”." if store.may_move(db, me, row, "cancelled") else ""
        await ask(context, me, row["id"], f"{CHANGE} Say it or type it.{dividing(db, me, row)}{away}", "Give it to Meera" if mine else "Pin 40, not 14")


async def on_delete(query, context: Context, me: sqlite3.Row, row: sqlite3.Row, sure: bool) -> None:
    db, number = context.bot_data["db"], store.number(row)
    said, alert = f"{number} stays as it is.", False
    if sure and not store.may_move(db, me, row, "cancelled"):
        said, alert = f"{number} isn't yours to delete.", True
    elif sure:
        try:
            said = f"{number} is deleted." if store.set_status(db, row["id"], "cancelled", me["id"]) else f"{number} is deleted already."
        except store.NotAllowed as error:
            said, alert = str(error), True
    await quietly(query.answer(said, show_alert=alert))
    await quietly(remove(context, me["telegram_id"], query.message.message_id, said))
    await clear_question(context, me, row["id"])
    await deliver(context)
    await refresh_day(context, me)


async def on_draft(query, context: Context, me: sqlite3.Row, row: sqlite3.Row, action: str) -> None:
    """Send, edit or drop what the card shows: a new ticket, or changes to one already sent."""
    db, is_draft = context.bot_data["db"], row["status"] == "draft"
    if action == "edit":
        await quietly(query.answer())
        if parts_waiting(row):
            await ask(context, me, row["id"], f"{CHANGE} Name the subticket by its number.", "The second one is for Meera")
        else:
            await ask(context, me, row["id"], f"{CHANGE} Say it or type it.{dividing(db, me, row)}", "Pin 40, not 14")
        return
    if action == "program":
        ticket, program = tk.Ticket.model_validate_json(row["ticket"]), query.data.split(":", 2)[2]
        if not is_draft or program not in store.words(db).projects:
            await quietly(query.answer("That button is out of date. Say the program instead."))
            return
        store.update(db, row["id"], ticket=ticket.model_copy(update={"project_code": program}).model_dump_json())
        if ticket.project_code:
            store.learn_program(db, ticket.project_code, program)
        await quietly(query.answer(f"Program: {program}"))
        await show(context, me, row["id"])
        return
    if action == "cancel":
        old = is_draft and daily.asked_about(db, row)  # before the update, which counts as a change
        store.update(db, row["id"], **({"status": "cancelled"} if is_draft else {"revision": None}))
        await quietly(query.answer("Deleted." if old else "Cancelled. Your voice note is still in the chat." if is_draft else f"Ticket {store.number(row)} stays as it was."))
        await clear_question(context, me, row["id"])
        if is_draft:
            async with SENDING:
                await drop(context, me, row["id"], f"Ticket {store.number(row)} {'deleted' if old else 'cancelled'}.")
        await deliver(context)
        return

    owner, parts, made = None, parts_waiting(row), []
    if no_task := [str(n) for n, part in enumerate(parts, 1) if part.ticket.title == tk.NO_TASK]:
        await quietly(query.answer(f"What has to be done in subticket {' and '.join(no_task)}? Just say it, then send it.", show_alert=True))
        return
    if is_draft:
        ticket = tk.Ticket.model_validate_json(row["ticket"])
        owner = main_owner(db, me, ticket, parts)
        try:
            with db:
                if wish := suggested(db, me, ticket, owner):
                    store.update(db, row["id"], ticket=ticket.model_copy(update={"details": f"{ticket.details}\n\nSuggested person: {wish}".strip()}).model_dump_json())
                if not store.confirm(db, row["id"]):
                    return
                made = store.add_parts(db, row["id"], parts, me["id"])
        except store.NotAllowed as error:
            await quietly(query.answer(str(error), show_alert=True))
            return
    else:
        revision = json.loads(row["revision"])
        try:
            with db:
                store.update(db, row["id"], revision=None)
                store.edit(db, row["id"], tk.Ticket.model_validate_json(revision["ticket"]), me["id"], revision["said"])
                made = store.add_parts(db, row["id"], parts, me["id"])
        except store.NotAllowed as error:
            await quietly(query.answer(str(error), show_alert=True))
            return
    said, alert = ("Saved", False) if not is_draft else ("Saved. Who should do it?", False)
    if owner:
        said, alert = await hand_over(context, me, row["id"], owner)
    if made:
        reached = [part for part in made if part["owner_id"] and store.person(db, part["owner_id"])["telegram_id"]]
        said, alert = f"Sent {len(reached)} of {len(made)} subtickets", len(reached) < len(made)
        if alert:
            said += ". The messages below say what is missing for the others."
    await clear_question(context, me, row["id"])
    if await delete_voice_notes(context, me, row["id"]):
        said, alert = f"{said}. I couldn't delete a voice note, so please delete it yourself.".replace("..", "."), True
    await quietly(query.answer(said, show_alert=alert))
    await deliver(context)


async def delete_voice_notes(context: Context, me: sqlite3.Row, ticket_id: int) -> bool:
    """True if one of them is still there."""
    kept = False
    for message_id in store.take_voice_notes(context.bot_data["db"], ticket_id):
        try:
            await context.bot.delete_message(me["telegram_id"], message_id)
        except TelegramError:  # Telegram only lets a bot delete messages under 48 hours old
            kept = True
    return kept


async def on_work(query, context: Context, me: sqlite3.Row, row: sqlite3.Row, status: str, note: str = "") -> None:
    """The owner tapped how far it is. `note`: what else they had said when the bot asked which ticket."""
    db, label = context.bot_data["db"], store.LABELS[status].lower()
    closes = status == "done" and row["id"] in store.progress(db) and store.may_move(db, me, row, status)  # whoever gave the subtickets out, when all are done
    if row["owner_id"] != me["id"] and not closes:
        await quietly(query.answer("This ticket isn't assigned to you."))
        return
    if row["status"] == "cancelled":
        await quietly(query.answer("This ticket was deleted.", show_alert=True))
        await show(context, me, row["id"])
        return
    try:
        changed = store.set_status(db, row["id"], status, me["id"], note or None if status == "blocked" else None)
        if note and (status != "blocked" or not changed):
            store.comment(db, row["id"], note, me["id"])
    except store.NotAllowed as error:  # a main ticket with open subtickets
        await quietly(query.answer(str(error), show_alert=True))
        await show(context, me, row["id"])
        return
    if not changed:
        await quietly(query.answer(f"Already {label}."))
        await show(context, me, row["id"])
        return
    await quietly(query.answer(f"Marked {label}."))
    await clear_question(context, me, row["id"])
    await deliver(context)
    if status == "blocked" and row["owner_id"] == me["id"] and not note:
        await ask(context, me, row["id"], f"{WHY} Say it or type it.", "The new board from the vendor")
    if not query.data.startswith("day:"):  # on_day does it itself
        await refresh_day(context, me)


async def on_old_button(update: Update, context: Context) -> None:
    await quietly(update.callback_query.answer("That button is gone. Send /dashboard to do this on the dashboard.", show_alert=True))


async def on_error(update: object, context: Context) -> None:
    if isinstance(context.error, store.NotAllowed) and isinstance(update, Update) and update.effective_user:
        await quietly(say(context, update.effective_user.id, str(context.error)))
        return
    log.error("Update failed", exc_info=context.error)
    if isinstance(update, Update) and update.effective_user:
        await quietly(say(context, update.effective_user.id, "Something went wrong with that. Your message is still in the chat, so please try again."))


# --- start-up ---------------------------------------------------------------


COMMANDS = [("dashboard", "Open the dashboard"), ("today", "What to do first"), ("recap", "What got done today"), ("away", "Say when you're away"), ("help", "How to use the bot")]


async def pulse(app: Application) -> None:
    while True:
        app.bot_data["pulse"] = time.monotonic()
        await asyncio.sleep(5)


def watch(app: Application) -> None:
    """A crash is noticed by Windows, a hang isn't. So if the bot or the dashboard stops answering, end the program;
    autostart.ps1 starts it again within a minute."""
    silent = 0
    while silent < HANGS:
        time.sleep(30)
        shorten_log()
        alive = time.monotonic() - app.bot_data.get("pulse", time.monotonic()) < 60  # no pulse yet: still starting
        try:
            answer = httpx.get(f"http://127.0.0.1:{web.PORT}/static/icon.svg", timeout=10)
            if answer.status_code != 503:  # busy: too many visitors, which a restart wouldn't change
                answer.raise_for_status()
        except (httpx.ReadError, httpx.RemoteProtocolError):
            pass  # the same, turned away at the door
        except httpx.HTTPError:
            alive = False
        silent = 0 if alive else silent + 1
    log.critical("No answer for %s minutes, so I'm restarting.", HANGS // 2)
    os._exit(1)


async def after_connect(app: Application) -> None:
    await quietly(app.bot.set_my_commands(COMMANDS))
    web.app.state.bot = app.bot.username  # for the invite links on the Team page
    web.app.state.in_telegram = app.bot.bot.has_main_web_app
    # with a safe address the dashboard opens inside Telegram, already signed in; Telegram takes nothing but https
    button = MenuButtonWebApp("Dashboard", WebAppInfo(f"{web.base_url()}/telegram")) if web.https() else MenuButtonDefault()
    await quietly(app.bot.set_chat_menu_button(menu_button=button))
    app.bot_data["background"] = asyncio.create_task(background(app))
    app.bot_data["heart"] = asyncio.create_task(pulse(app))
    # looked up before any new message is taken, so nothing being written right now is in the lists
    app.bot_data["unfinished"] = asked_again(app.bot_data["db"])
    app.bot_data["recovery"] = asyncio.create_task(recover(app, unshown_drafts(app.bot_data["db"])))
    for person in store.people(app.bot_data["db"]):
        if not person["telegram_id"]:
            print(f"  {person['name']} hasn't joined yet. Their personal link: {invite_link(app, person)}")
    print(f"\nReady. Dashboard: {web.base_url()}\nSend the bot a voice note. Press Ctrl+C here to stop.\n", flush=True)


def log_to_file() -> None:
    """autostart.ps1 starts the bot without a window, so what it prints goes to bot.log."""
    sys.stdout = sys.stderr = (store.HERE / "bot.log").open("a", encoding="utf-8", buffering=1)
    shorten_log()


def shorten_log() -> None:
    """Strangers can make the web server complain, and that must never fill the disk the tickets are on."""
    if os.fstat(sys.stdout.fileno()).st_size > 5_000_000:
        sys.stdout.truncate(0)


def already_running() -> bool:
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex(("127.0.0.1", web.PORT)) == 0


def to_telegram() -> HTTPXRequest:
    # this PC's link to Telegram is slow at times, so wait longer than the default 5 seconds. A connection that fails is tried
    # again; nothing was sent yet at that point, so no message can arrive twice
    return HTTPXRequest(connect_timeout=20, read_timeout=30, httpx_kwargs={"transport": httpx.AsyncHTTPTransport(retries=5)})


def listen_to(app: Application) -> None:
    private = filters.ChatType.PRIVATE
    app.add_handler(TypeHandler(Update, only_registered), group=-1)
    app.add_handler(CommandHandler(["start", "help"], start, private))
    app.add_handler(CommandHandler("dashboard", dashboard, private))
    app.add_handler(CommandHandler(["today", "recap", "reminders"], on_command, private))
    app.add_handler(CommandHandler("away", on_away_command, private))
    app.add_handler(MessageHandler(private & filters.COMMAND, start))  # any other command gets the help
    app.add_handler(MessageHandler(private & (filters.VOICE | filters.AUDIO), on_voice))
    app.add_handler(MessageHandler(private & (filters.PHOTO | filters.Document.ALL), on_file))
    app.add_handler(MessageHandler(private & (filters.VIDEO | filters.VIDEO_NOTE), on_video))
    app.add_handler(MessageHandler(private & filters.TEXT, on_text))
    app.add_handler(MessageHandler(private & ~filters.StatusUpdate.ALL, start))  # a sticker, a place, a contact: no answer looks like a broken bot
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^(confirm|edit|cancel|todo|start|block|done|change|delete|leave):\d+$|^give:\d+:\d+$|^program:\d+:.+$"))
    app.add_handler(CallbackQueryHandler(on_day, pattern=r"^day:(start|block|done|still):\d+$"))
    app.add_handler(CallbackQueryHandler(on_pick, pattern=r"^pick:(todo|start|block|done|show|none|new|add):\d+$"))
    app.add_handler(CallbackQueryHandler(on_away, pattern=r"^away:\d+(:\d*){4}$"))
    app.add_handler(CallbackQueryHandler(on_old_button))
    app.add_error_handler(on_error)


def main() -> None:
    if already_running():  # two bots on one token would each get only some of the messages
        sys.exit("The bot is already running on this PC.")
    if "--log" in sys.argv:
        log_to_file()
    load_dotenv(Path(__file__).with_name(".env"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines contain the bot token
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        sys.exit("Put your BotFather token in the .env file first (TELEGRAM_BOT_TOKEN=...).")
    db = store.open_db()
    try:
        store.import_people(db)
    except (OSError, ValueError, csv.Error) as error:
        log.warning("people.csv not read: %s", error)
    if not any(store.full(person) for person in store.people(db)):
        sys.exit("There is no super admin yet. In people.csv, write 'super' in the role column for at least one person.")

    threading.Thread(target=web.serve, daemon=True).start()  # first, so the dashboard never waits for the graphics card
    print("Loading the speech model...", flush=True)
    try:
        tk._whisper()
    except Exception:  # such as a full graphics card; buttons, tickets and the dashboard work without it
        log.exception("The speech model didn't load. The next voice note tries again.")
    threading.Thread(target=tk.warm_up, daemon=True).start()

    app = Application.builder().token(token).concurrent_updates(True).request(to_telegram()).post_init(after_connect).build()
    app.bot_data["db"] = db
    listen_to(app)
    if "--log" in sys.argv:  # started by Windows, which also starts it again
        threading.Thread(target=watch, args=(app,), daemon=True).start()
    app.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY], bootstrap_retries=-1)


if __name__ == "__main__":
    main()

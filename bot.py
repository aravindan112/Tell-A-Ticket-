"""Telegram bot: voice note in, ticket out, sent privately to the person who will do it."""

import asyncio
import csv
import io
import json
import logging
import os
import re
import socket
import sqlite3
import sys
import threading
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message, Update
from telegram.constants import ChatAction
from telegram.error import BadRequest, Forbidden, TelegramError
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

import store
import ticket as tk
import web

log = logging.getLogger("bot")
Context = ContextTypes.DEFAULT_TYPE
MAX_FILE = 20_000_000  # Telegram lets bots fetch files up to 20 MB
MAX_SECONDS = 600  # longer notes could overflow the model's 8192-token window and lose text
NAMES_SHOWN = 24  # Telegram refuses a message with more than 100 buttons
CHECK_SECONDS = 3
WORK_STATUS = {"start": "in_progress", "blocked": "blocked", "done": "done"}
# questions the bot asks; a reply to one of them says what the answer is for
CHANGE, WAITING, WHO, NOT_HEARD = "What should change?", "What are you waiting on?", "Who should do this?", "I didn't hear a "
BLOCKED = "blocked the bot"
MODELS = asyncio.Lock()  # the graphics card fits one note at a time; others wait their turn
WRITING = defaultdict(asyncio.Lock)  # by ticket: corrections are applied one after the other, never to an old version
SENDING = asyncio.Lock()


def help_text(me: sqlite3.Row) -> str:
    if me["role"] == "admin":
        return (
            "Send me a voice note about one task and I'll turn it into a ticket. Say who should do it, how urgent it is "
            "and when it's due. /dashboard shows everyone's work."
        )
    return (
        "I'll message you when you get a ticket. Tap Start, Blocked or Done under it, or reply to it by voice or text "
        "to tell the person who raised it something. /dashboard shows your tickets."
    )


def keyboard(*rows: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(text, callback_data=data) for text, data in row] for row in rows])


def work_buttons(ticket_id: int, status: str) -> InlineKeyboardMarkup:
    if status == "done":
        return keyboard([("Reopen", f"start:{ticket_id}"), ("Open on dashboard", f"open:{ticket_id}")])
    work = [(name, f"{name.lower()}:{ticket_id}") for name in ("Start", "Blocked", "Done")]
    return keyboard(work, [("View and discuss on dashboard", f"open:{ticket_id}")])


def sent_buttons(ticket_id: int) -> InlineKeyboardMarkup:
    return keyboard([("Edit", f"change:{ticket_id}"), ("Cancel ticket", f"withdraw:{ticket_id}")])


async def say(context: Context, telegram_id: int, text: str, **last) -> Message:
    """Telegram refuses messages over 4096 characters, so split; buttons go on the last part."""
    parts = [text[i : i + 4000] for i in range(0, len(text), 4000)]
    for part in parts[:-1]:
        await context.bot.send_message(telegram_id, part)
    return await context.bot.send_message(telegram_id, parts[-1], **last)


async def quietly(call) -> None:
    """For calls that only polish the chat: a network hiccup in one must not cost anyone their tap or message."""
    try:
        await call
    except TelegramError as error:
        log.info("Skipped a cosmetic Telegram call: %s", error)


def when(iso: str) -> str:
    moment = datetime.fromisoformat(iso)
    return f"{moment:%a %d %b %Y}, {f'{moment:%I:%M %p}'.lstrip('0')}"


def invite_link(context_or_app, person: sqlite3.Row) -> str:
    return f"https://t.me/{context_or_app.bot.username}?start={person['invite_code']}"


# --- messages to other people -----------------------------------------------


def card(db: sqlite3.Connection, row: sqlite3.Row) -> str:
    lines = [
        f"🔔 New ticket from {store.name(db, row['requester_id'])}",
        "",
        tk.render(row["id"], tk.Ticket.model_validate_json(row["ticket"]), datetime.fromisoformat(row["created_at"])),
        "",
        f"Assigned: {when(row['assigned_at'])}",
    ]
    return "\n".join(lines)


async def deliver(context: Context) -> None:
    """Send everything queued for people who have joined. What Telegram can't take now stays for the next round."""
    db = context.bot_data["db"]
    async with SENDING:
        queue = db.execute(
            """SELECT outbox.*, people.telegram_id FROM outbox JOIN people ON people.id = person_id
               WHERE sent_at IS NULL AND telegram_id IS NOT NULL ORDER BY outbox.id"""
        ).fetchall()
        for item in queue:
            row, problem = store.get(db, item["ticket_id"]), None
            try:
                if item["text"]:
                    # someone whose ticket went to another person can't open it any more
                    may_open = not row or store.may_see(store.person(db, item["person_id"]), row)
                    where = keyboard([("Open on dashboard", f"open:{item['ticket_id'] or 0}")]) if may_open else None
                    await say(context, item["telegram_id"], item["text"], reply_markup=where)
                elif row["owner_id"] == item["person_id"] and row["status"] in store.OPEN:  # still theirs to do
                    await say(context, item["telegram_id"], card(db, row), reply_markup=work_buttons(row["id"], row["status"]))
            except Forbidden:
                problem = BLOCKED
            except BadRequest as error:
                problem = str(error)  # Telegram will never accept this one, so don't retry it
                log.error("Message %s refused: %s", item["id"], error)
            except TelegramError as error:
                log.warning("Telegram isn't answering, will retry: %s", error)
                return
            with db:
                db.execute("UPDATE outbox SET sent_at = ?, problem = ? WHERE id = ?", (store.now(), problem, item["id"]))


async def hand_over(context: Context, me: sqlite3.Row, ticket_id: int, owner: sqlite3.Row) -> None:
    store.assign(context.bot_data["db"], ticket_id, owner, me["id"])
    await report(context, me, ticket_id, owner)


async def report(context: Context, me: sqlite3.Row, ticket_id: int, owner: sqlite3.Row) -> None:
    """Send the ticket out and say whether it arrived."""
    db = context.bot_data["db"]
    await deliver(context)
    sent = db.execute(
        "SELECT * FROM outbox WHERE ticket_id = ? AND person_id = ? AND text IS NULL ORDER BY id DESC", (ticket_id, owner["id"])
    ).fetchone()
    if not owner["telegram_id"]:
        text = (
            f"Ticket #{ticket_id} is assigned to {owner['name']}, who hasn't joined the bot yet. "
            f"Send them this link; they'll get the ticket when they press Start:\n{invite_link(context, owner)}"
        )
    elif not sent["sent_at"]:
        text = f"Ticket #{ticket_id} is assigned to {owner['name']}. Telegram isn't answering right now, so I'll keep trying to reach them."
    elif sent["problem"]:
        text = f"Ticket #{ticket_id} is assigned to {owner['name']}, but they have blocked the bot. Please tell them yourself."
    else:
        text = f"Ticket #{ticket_id} sent to {owner['name']}."
    await say(context, me["telegram_id"], text, reply_markup=sent_buttons(ticket_id))


async def background(app: Application) -> None:
    """Deliver what the dashboard queued or the network held up, and pick up people added to people.csv."""
    seen = None
    while True:
        await asyncio.sleep(CHECK_SECONDS)
        try:
            await deliver(app)
            store.back_up(app.bot_data["db"])
            if store.PEOPLE_FILE.exists() and (changed := store.PEOPLE_FILE.stat().st_mtime) != seen:
                store.import_people(app.bot_data["db"])
                seen = changed
                log.info("Read people.csv")
        except (OSError, ValueError, csv.Error) as error:  # open in Excel, or half saved
            log.warning("people.csv not read yet: %s", error)
        except Exception:
            log.exception("Background round failed")


# --- who may use the bot ----------------------------------------------------


async def only_registered(update: Update, context: Context) -> None:
    db, user = context.bot_data["db"], update.effective_user
    if user and store.by_telegram(db, user.id):
        return
    if user and update.effective_message:
        words = update.effective_message.text or ""
        if person := store.join(db, words.removeprefix("/start "), user.id):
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
        db.execute("UPDATE outbox SET sent_at = NULL, problem = NULL WHERE person_id = ? AND text IS NULL AND problem = ?", (me["id"], BLOCKED))
    await say(context, me["telegram_id"], help_text(me))
    await deliver(context)


async def dashboard(update: Update, context: Context) -> None:
    await send_link(context, store.by_telegram(context.bot_data["db"], update.effective_user.id))


async def send_link(context: Context, person: sqlite3.Row, ticket_id: int | None = None) -> None:
    # made when asked for, because a link sitting in an old message would have to work for days
    where = "" if web.https() else ", on the office network"
    text = (
        f"Your dashboard link{where}:\n{web.login_link(person, ticket_id)}\n\n"
        f"It's yours only. Open it within 10 minutes. After that, this device stays signed in for 30 days at {web.base_url()}"
    )
    await say(context, person["telegram_id"], text, link_preview_options=LinkPreviewOptions(is_disabled=True))


# --- voice notes and typed replies ------------------------------------------


def answering(db: sqlite3.Connection, me: sqlite3.Row, message: Message) -> tuple[sqlite3.Row | None, str]:
    """The ticket this message replies to, and what the reply is: an edit, an owner, a reason or a comment."""
    asked = (message.reply_to_message.text or "") if message.reply_to_message else ""
    found = re.search(r"ticket #(\d+)", asked, re.I)
    row = store.get(db, int(found[1])) if found else None
    if not row or not store.may_see(me, row):
        return None, ""
    if row["status"] == "draft":
        return (row, "edit") if row["requester_id"] == me["id"] else (None, "")
    if NOT_HEARD in asked and (message.text or message.voice or message.audio):  # its reply box stays open after Send, so a voice note about the next task lands here
        return (row, "edit") if message.text and store.may_edit(me, row) else (None, "")
    if CHANGE in asked and store.may_edit(me, row) or row["revision"] and row["draft_message_id"] == message.reply_to_message.message_id:
        return row, "edit"
    if WHO in asked and row["status"] == "new" and store.may_edit(me, row):
        return row, "owner"
    if WAITING in asked and row["status"] == "blocked" and row["owner_id"] == me["id"]:
        return row, "reason"
    return row, "comment"


async def on_voice(update: Update, context: Context) -> None:
    message, db = update.effective_message, context.bot_data["db"]
    me = store.by_telegram(db, update.effective_user.id)
    chat, voice = me["telegram_id"], message.voice or message.audio
    row, purpose = answering(db, me, message)
    if not row and me["role"] != "admin":
        await say(context, chat, "Only admins can raise tickets. To say something about a ticket, reply to its message.")
        return
    if voice.duration > MAX_SECONDS:
        await say(context, chat, "That's over 10 minutes. Please send it as shorter voice notes.")
        return
    warming = asyncio.create_task(asyncio.to_thread(tk.warm_up))
    await quietly(context.bot.send_chat_action(chat, ChatAction.TYPING))
    audio = io.BytesIO()  # kept in memory only, never written to disk
    await (await voice.get_file()).download_to_memory(audio)
    audio.seek(0)
    async with MODELS:
        heard, respelled = await asyncio.to_thread(tk.transcribe, audio, store.words(db))
    await warming
    if not heard:
        await say(context, chat, "I couldn't hear any words in that. Please try again.")
        return
    if not row:
        row = store.get(db, store.add_draft(db, me["id"], heard, message.message_id))
    elif purpose in ("edit", "owner"):  # deleted later; what someone said to a colleague stays
        store.add_voice_correction(db, row["id"], message.message_id)
    # shown before the ticket is written, so the words survive if the next step fails, and a reply to this tries again
    text = f"Heard, for ticket #{row['id']}:\n{heard}"
    if respelled:
        text += f"\n\nSpelling I corrected: {', '.join(respelled)}"
    await say(context, chat, text)
    await on_words(context, me, row, purpose, heard)


async def on_file(update: Update, context: Context) -> None:
    """A photo or document sent as a reply to a ticket is kept with that ticket, with its caption as a comment."""
    message, db = update.effective_message, context.bot_data["db"]
    me = store.by_telegram(db, update.effective_user.id)
    chat, sent = me["telegram_id"], message.document or message.photo[-1]
    row, _ = answering(db, me, message)
    if not row or row["status"] == "draft":
        await say(context, chat, "To add a file to a ticket, send it as a reply to that ticket's message.")
        return
    if (sent.file_size or 0) > MAX_FILE:
        await say(context, chat, "Telegram only lets me fetch files up to 20 MB. Please add this one on the dashboard.")
        return
    contents = io.BytesIO()
    await (await sent.get_file()).download_to_memory(contents)
    store.add_file(db, row["id"], getattr(sent, "file_name", None) or f"photo-{store.now()[:10]}.jpg", contents.getvalue(), me["id"])
    if message.caption:
        store.comment(db, row["id"], message.caption, me["id"])
    await quietly(say(context, chat, f"Added to ticket #{row['id']}."))
    await deliver(context)


async def on_video(update: Update, context: Context) -> None:
    await say(context, update.effective_user.id, "I can't take videos. Send it as a file, as a reply to the ticket's message, and I'll add it.")


async def on_text(update: Update, context: Context) -> None:
    message, db = update.effective_message, context.bot_data["db"]
    me = store.by_telegram(db, update.effective_user.id)
    row, purpose = answering(db, me, message)
    if row:
        await on_words(context, me, row, purpose, tk.tidy(message.text, store.words(db))[0])
    else:
        await say(context, me["telegram_id"], f"{help_text(me)} To answer about a ticket, reply to its message.")


async def on_words(context: Context, me: sqlite3.Row, row: sqlite3.Row, purpose: str, words: str) -> None:
    """Typed or spoken words, once we know which ticket they are for and why."""
    db, chat = context.bot_data["db"], me["telegram_id"]
    if purpose in ("", "edit"):
        await draft(context, me, row["id"], words if purpose else "")
    elif purpose == "owner":
        if store.get(db, row["id"])["status"] != "new":  # cancelled or given away while this was being heard
            await say(context, chat, f"Ticket #{row['id']} has already been dealt with, so I didn't change who has it.")
        elif owner := store.match(store.people(db), words):
            await hand_over(context, me, row["id"], owner)
        else:
            await say(context, chat, f"I don't know which person that is. Tap a name above, or reply to this with the full name.\n\nTicket #{row['id']}: {WHO}")
    elif purpose == "reason":
        store.set_reason(db, row["id"], words, me["id"])
        await quietly(say(context, chat, "Noted. Tap Start on the ticket when you can carry on."))
    else:
        store.comment(db, row["id"], words, me["id"])
        await quietly(say(context, chat, f"Added to ticket #{row['id']}."))
    await deliver(context)


async def draft(context: Context, me: sqlite3.Row, ticket_id: int, correction: str) -> None:
    """Write a ticket, or apply a correction to one, and show the result with buttons. Nobody else hears of it yet."""
    async with WRITING[ticket_id]:
        row = store.get(context.bot_data["db"], ticket_id)  # as it is now, not as it was before the listening started
        if row["status"] == "cancelled":
            await say(context, me["telegram_id"], f"Ticket #{ticket_id} was cancelled, so I didn't change it.")
            return
        question = await write_draft(context, me, row, correction)
    if question:
        await ask(context, me["telegram_id"], ticket_id, *question)


async def write_draft(context: Context, me: sqlite3.Row, row: sqlite3.Row, correction: str) -> tuple[str, str] | None:
    """Returns what is still to be asked, and an example of an answer."""
    db, chat, ticket_id = context.bot_data["db"], me["telegram_id"], row["id"]
    pending = json.loads(row["revision"]) if row["revision"] else {"said": "", "ticket": row["ticket"]}
    unshown = row["status"] == "draft" and not row["draft_message_id"]  # sending it failed, so start afresh
    before = tk.Ticket.model_validate_json(pending["ticket"]) if pending["ticket"] and not unshown else None
    words = store.words(db)
    source = row["source"] + (f"\nCorrection: {pending['said']}" if pending["said"] else "")
    if correction and not before:  # writing it failed the first time
        source += f"\nCorrection: {correction}"
    today = datetime.now(tk.IST).date()
    await quietly(context.bot.send_chat_action(chat, ChatAction.TYPING))
    async with MODELS:
        after = await asyncio.to_thread(tk.write_ticket, source, words, today, me["name"], before, correction)

    if before and after == before:
        return f"I couldn't find a change in that, so nothing is different. {CHANGE} Say it or type it.", "Pin 40, not 14"
    text = tk.render(ticket_id, after, datetime.fromisoformat(row["created_at"]))
    if before:
        text += "\n\nChanged:\n" + "\n".join(f"• {line}" for line in tk.changes(before, after))
        missing, invented = tk.edit_gaps(before, correction, after, words)
    else:
        missing, invented = tk.find_gaps(source, after, words)
    missing = [word for word in missing if word not in me["name"]]  # "GM here" needn't be in the ticket
    if missing:
        text += f"\n\n⚠️ Heard, but not in the ticket: {', '.join(missing)}"
    if invented:
        text += f"\n\n⚠️ In the ticket, but not heard: {', '.join(invented)}"
    owner = store.match(store.people(db), after.owner)
    is_draft = row["status"] == "draft"
    if owner and (not before or before.owner != after.owner):
        text += f"\n\n{workload(db, owner)}"
    if after.owner and not owner:
        text += f"\n\n⚠️ I can't tell who should do it from “{after.owner}”. " + (
            "I'll ask when you confirm." if is_draft else "It stays with the same person."
        )
    if is_draft:
        send = f"Send to {owner['name']}" if owner else "Confirm"
        buttons = draft_buttons(ticket_id, send)
        if correction and before:
            source += f"\nCorrection: {correction}"
        saved = {"source": source, "ticket": after.model_dump_json()}
    else:
        buttons = keyboard([("Save changes", f"confirm:{ticket_id}")], [("Edit more", f"edit:{ticket_id}"), ("Discard", f"cancel:{ticket_id}")])
        said = "\n".join(filter(None, [pending["said"], correction]))
        saved = {"revision": json.dumps({"said": said, "ticket": after.model_dump_json()})}
    if not before:  # if Telegram delivers it but loses the answer, its buttons must still work
        store.update(db, ticket_id, **saved)
    shown = await say(context, chat, text, reply_markup=buttons)
    latest = store.get(db, ticket_id)  # the dashboard and other buttons don't wait for this
    if before and (latest["status"] == "cancelled" or latest["ticket"] != row["ticket"]):
        await say(context, chat, f"Ticket #{ticket_id} was changed or cancelled while I was writing, so I didn't keep the version above.")
        return None
    store.update(db, ticket_id, draft_message_id=shown.message_id, **saved)

    task = after.title != "No task heard"  # the title the prompt in ticket.py asks for
    unsaid = [name for name, value in (("task", task), ("priority", after.priority), ("due date", after.due_date)) if not value]
    if unsaid and is_draft:
        return f"{NOT_HEARD}{' or a '.join(unsaid)}. Say it or type it here, or tap {send} to leave it blank.", "P1, due Friday"
    return None


def draft_buttons(ticket_id: int, send: str) -> InlineKeyboardMarkup:
    return keyboard(
        [(send, f"confirm:{ticket_id}")],
        [("Edit", f"edit:{ticket_id}"), ("Reassign", f"who:{ticket_id}"), ("Cancel", f"cancel:{ticket_id}")],
    )


def workload(db: sqlite3.Connection, owner: sqlite3.Row) -> str:
    count = store.open_count(db, owner["id"])
    warning = "⚠️ " if count >= store.BUSY else ""
    return f"{warning}{owner['name']} has {count or 'no'} open ticket{'s' * (count != 1)} right now."


def name_buttons(db: sqlite3.Connection, me: sqlite3.Row, action: str) -> list[list[tuple[str, str]]]:
    """Names to tap, each with their open tickets. The people this admin gives work to most come first."""
    given = dict(db.execute("SELECT owner_id, count(*) FROM tickets WHERE requester_id = ? GROUP BY owner_id", (me["id"],)).fetchall())
    likely = sorted(store.people(db), key=lambda person: -given.get(person["id"], 0))[:NAMES_SHOWN]
    names = [(f"{person['name']} ({store.open_count(db, person['id'])} open)", f"{action}:{person['id']}") for person in likely]
    return [names[i : i + 2] for i in range(0, len(names), 2)]


async def ask(context: Context, chat: int, ticket_id: int, text: str, example: str) -> None:
    # the reply carries "Ticket #n" back to us, so nothing has to be remembered between messages
    await say(context, chat, f"Ticket #{ticket_id}: {text}", reply_markup=ForceReply(input_field_placeholder=example))


# --- buttons ----------------------------------------------------------------
# Every tap is saved before anything is sent, so a dropped connection can't undo it.


async def on_button(update: Update, context: Context) -> None:
    query, db = update.callback_query, context.bot_data["db"]
    action, ticket_id, *rest = query.data.split(":")
    me, row = store.by_telegram(db, query.from_user.id), store.get(db, int(ticket_id))
    if action == "open" and (not row or store.may_see(me, row)):
        await quietly(query.answer())
        await send_link(context, me, row and row["id"])
    elif not row or not store.may_see(me, row):
        await quietly(query.answer("You can't open that ticket."))
    elif action in WORK_STATUS:
        await on_work(query, context, me, row, WORK_STATUS[action])
    elif action in ("confirm", "edit", "cancel", "who", "pick"):
        await on_draft(query, context, me, row, action, *map(int, rest))
    elif not store.may_edit(me, row) or row["status"] in ("draft", "cancelled"):
        await quietly(query.answer("That ticket has already been dealt with."))
    elif action == "give":
        owner = store.person(db, int(rest[0]))
        if row["status"] != "new" or not owner:
            await quietly(query.answer("That ticket has already been given to someone."))
            return
        await hand_over(context, me, row["id"], owner)
        await quietly(query.answer())
        await quietly(query.edit_message_reply_markup(None))
    elif action == "change":
        await ask(context, me["telegram_id"], row["id"], f"{CHANGE} Say it or type it.", "Pin 40, not 14")
        await quietly(query.answer())
    elif action == "withdraw":
        buttons = keyboard([("Yes, cancel it", f"drop:{row['id']}")])
        await say(context, me["telegram_id"], f"Cancel ticket #{row['id']} ({store.title(row)})? If not, ignore this.", reply_markup=buttons)
        await quietly(query.answer())
    elif action == "drop":
        store.set_status(db, row["id"], "cancelled", me["id"])
        await quietly(query.answer())
        await quietly(query.edit_message_reply_markup(None))
        await say(context, me["telegram_id"], f"Ticket #{row['id']} cancelled. You can reopen it on the dashboard.")
        await deliver(context)


async def on_draft(query, context: Context, me: sqlite3.Row, row: sqlite3.Row, action: str, chosen: int = 0) -> None:
    """Send, edit or drop what the bot last showed: a new ticket, or changes to one already sent."""
    db, is_draft = context.bot_data["db"], row["status"] == "draft"
    if WRITING[row["id"]].locked():
        await quietly(query.answer("I'm still writing your change. Use the new version when it comes.", show_alert=True))
        return
    if not (is_draft and row["requester_id"] == me["id"]) and not (row["revision"] and store.may_edit(me, row)):
        await quietly(query.answer("That ticket has already been dealt with."))
        return
    if row["draft_message_id"] not in (None, query.message.message_id):
        await quietly(query.answer("This is an older version. Use the newest one below.", show_alert=True))
        return
    if action == "edit":
        await ask(context, me["telegram_id"], row["id"], f"{CHANGE} Say it or type it.", "Pin 40, not 14")
        await quietly(query.answer())
        return
    if action == "who":
        await quietly(query.answer("Or tap Edit and say the name." if len(store.people(db)) > NAMES_SHOWN else None))
        await query.edit_message_reply_markup(keyboard(*name_buttons(db, me, f"pick:{row['id']}")))
        return
    if action == "pick":
        await reassign_draft(query, context, me, row, chosen)
        return

    text = owner = None
    if action == "cancel":
        store.update(db, row["id"], **({"status": "cancelled"} if is_draft else {"revision": None}))
        text = f"Ticket #{row['id']} cancelled. Your voice note is still in the chat." if is_draft else f"Ticket #{row['id']} stays as it was."
    elif is_draft:
        if not store.confirm(db, row["id"]):
            return
        if owner := store.match(store.people(db), tk.Ticket.model_validate_json(row["ticket"]).owner):
            store.assign(db, row["id"], owner, me["id"])
    else:
        revision = json.loads(row["revision"])
        store.update(db, row["id"], revision=None)
        store.edit(db, row["id"], tk.Ticket.model_validate_json(revision["ticket"]), me["id"], revision["said"])
    await quietly(query.answer())
    await quietly(query.edit_message_reply_markup(None))
    if text:
        await say(context, me["telegram_id"], text)
        return

    note = await delete_voice_notes(context, me, row["id"])
    if not is_draft:
        await deliver(context)
        await say(context, me["telegram_id"], f"✅ Ticket #{row['id']} updated.{note}", reply_markup=sent_buttons(row["id"]))
        return
    await quietly(say(context, me["telegram_id"], f"✅ Ticket #{row['id']} saved.{note}"))
    if owner:
        await report(context, me, row["id"], owner)
        return
    question = f"Ticket #{row['id']}: {WHO} Tap a name, or reply to this message with one."
    await say(context, me["telegram_id"], question, reply_markup=keyboard(*name_buttons(db, me, f"give:{row['id']}")))


async def reassign_draft(query, context: Context, me: sqlite3.Row, row: sqlite3.Row, person_id: int) -> None:
    db, owner = context.bot_data["db"], store.person(context.bot_data["db"], person_id)
    if not owner or row["status"] != "draft":
        await quietly(query.answer("Pick someone else."))
        return
    ticket = tk.Ticket.model_validate_json(row["ticket"]).model_copy(update={"owner": owner["name"]})
    # the choice joins what was said, so a later spoken edit keeps it
    store.update(db, row["id"], ticket=ticket.model_dump_json(), source=f"{row['source']}\nCorrection: give it to {owner['name']}")
    await quietly(query.answer())
    await quietly(query.edit_message_reply_markup(None))
    text = f"{tk.render(row['id'], ticket, datetime.fromisoformat(row['created_at']))}\n\n{workload(db, owner)}"
    shown = await say(context, me["telegram_id"], text, reply_markup=draft_buttons(row["id"], f"Send to {owner['name']}"))
    store.update(db, row["id"], draft_message_id=shown.message_id)


async def delete_voice_notes(context: Context, me: sqlite3.Row, ticket_id: int) -> str:
    notes, kept = store.take_voice_notes(context.bot_data["db"], ticket_id), False
    for message_id in notes:
        try:
            await context.bot.delete_message(me["telegram_id"], message_id)
        except TelegramError:  # Telegram only lets a bot delete messages under 48 hours old
            kept = True
    if kept:
        return " I couldn't delete a voice note, so please delete it yourself."
    return " I've deleted what you recorded." if notes else ""


async def on_work(query, context: Context, me: sqlite3.Row, row: sqlite3.Row, status: str) -> None:
    """The owner tapped Start, Blocked, Done or Reopen."""
    db, chat, label = context.bot_data["db"], me["telegram_id"], store.LABELS[status].lower()
    if row["owner_id"] != me["id"]:
        await quietly(query.answer("This ticket isn't assigned to you."))
        return
    if row["status"] == "cancelled":
        await quietly(query.answer("This ticket was cancelled.", show_alert=True))
        return
    if not store.set_status(db, row["id"], status, me["id"]):
        await quietly(query.answer(f"Already {label}."))
        return
    await quietly(query.answer(f"Marked {label}."))
    if "done" in (status, row["status"]):
        await quietly(query.edit_message_reply_markup(work_buttons(row["id"], status)))
    if status == "blocked":
        await ask(context, chat, row["id"], WAITING, "Waiting for the clock board")
    else:
        await say(context, chat, f"Ticket #{row['id']} is {label}.")
    await deliver(context)


async def on_error(update: object, context: Context) -> None:
    log.error("Update failed", exc_info=context.error)
    if isinstance(update, Update) and update.effective_user:
        await quietly(say(context, update.effective_user.id, "Something went wrong with that. Your message is still in the chat, so please try again."))


# --- start-up ---------------------------------------------------------------


async def after_connect(app: Application) -> None:
    await quietly(app.bot.set_my_commands([("dashboard", "See your tickets"), ("help", "How to use the bot")]))
    web.app.state.bot = app.bot.username  # for the invite links on the Team page
    app.bot_data["background"] = asyncio.create_task(background(app))
    for person in store.people(app.bot_data["db"]):
        if not person["telegram_id"]:
            print(f"  {person['name']} hasn't joined yet. Their personal link: {invite_link(app, person)}")
    print(f"\nReady. Dashboard: {web.base_url()}\nSend the bot a voice note. Press Ctrl+C here to stop.\n", flush=True)


def log_to_file() -> None:
    """autostart.ps1 starts the bot without a window, so what it prints goes to bot.log."""
    file = store.HERE / "bot.log"
    too_big = file.exists() and file.stat().st_size > 5_000_000
    sys.stdout = sys.stderr = file.open("w" if too_big else "a", encoding="utf-8", buffering=1)


def already_running() -> bool:
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex(("127.0.0.1", web.PORT)) == 0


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
    if not any(person["role"] == "admin" for person in store.people(db)):
        sys.exit("There is no admin yet. In people.csv, write 'admin' in the role column for at least one person.")

    threading.Thread(target=web.serve, daemon=True).start()  # first, so the dashboard never waits for the graphics card
    print("Loading the speech model...", flush=True)
    try:
        tk._whisper()
    except Exception:  # such as a full graphics card; buttons, tickets and the dashboard work without it
        log.exception("The speech model didn't load. The next voice note tries again.")
    threading.Thread(target=tk.warm_up, daemon=True).start()

    # this PC's link to Telegram is slow at times, so wait longer than the default 5 seconds
    app = Application.builder().token(token).concurrent_updates(True).connect_timeout(20).read_timeout(30).post_init(after_connect).build()
    app.bot_data["db"] = db
    private = filters.ChatType.PRIVATE
    app.add_handler(TypeHandler(Update, only_registered), group=-1)
    app.add_handler(CommandHandler(["start", "help"], start, private))
    app.add_handler(CommandHandler("dashboard", dashboard, private))
    app.add_handler(MessageHandler(private & (filters.VOICE | filters.AUDIO), on_voice))
    app.add_handler(MessageHandler(private & (filters.PHOTO | filters.Document.ALL), on_file))
    app.add_handler(MessageHandler(private & (filters.VIDEO | filters.VIDEO_NOTE), on_video))
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(
        CallbackQueryHandler(on_button, pattern=r"^(confirm|edit|cancel|who|start|blocked|done|change|withdraw|drop|open):\d+$|^(give|pick):\d+:\d+$")
    )
    app.add_error_handler(on_error)
    app.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY], bootstrap_retries=-1)


if __name__ == "__main__":
    main()

"""Bot flow with a fake Telegram and fake models."""

import asyncio
import json
import re
import socket
import sqlite3
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from itertools import count
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telegram import Update
from telegram.error import BadRequest, Forbidden, RetryAfter, TimedOut
from telegram.ext import ApplicationHandlerStop

import bot
import daily
import guard
import store
from ticket import Ticket

LEAD, MEERA, ANAND, STRANGER = 111, 222, 333, 999
SPOKEN = "Meera, check pin 14 on the K7 board by Thursday, high priority."


class Telegram:
    """One chat per person, as Telegram keeps it: messages are sent, edited, deleted and reacted to, and calls fail the way it fails."""

    username = "test_bot"

    def __init__(self):
        self.ids = count(1)
        self.chats = defaultdict(dict)  # what each person can see now, theirs and the bot's
        self.log = []  # every message the bot sent, kept after it is gone
        self.blocked, self.offline, self.old = set(), set(), set()  # old: message ids past 48 hours
        self.send_chat_action = AsyncMock()

    def reach(self, to):
        if to in self.offline:
            raise TimedOut()
        if to in self.blocked:
            raise Forbidden("bot was blocked by the user")

    def read(self, text, parse_mode, markup):
        if parse_mode == "HTML":
            page = Visible()
            page.feed(text)
            assert not page.open, f"unclosed tags: {page.open}"
            text = page.text
        if len(text.encode("utf-16-le")) // 2 > 4096:
            raise BadRequest("Message is too long")
        buttons = {b.text: b.callback_data for row in getattr(markup, "inline_keyboard", []) for b in row}
        return text, buttons

    async def send_message(self, to, text, parse_mode=None, reply_markup=None, **options):
        self.reach(to)
        shown, buttons = self.read(text, parse_mode, reply_markup)
        reply = options.get("reply_parameters")
        message = NS(message_id=next(self.ids), text=shown, reply_to_message=reply and self.chats[to].get(reply.message_id).message)
        sent = NS(to=to, message=message, text=shown, html=text, buttons=buttons, reactions=[], mine=False, silent=bool(options.get("disable_notification")))
        self.chats[to][message.message_id] = sent
        self.log.append(sent)
        return message

    def find(self, to, message_id, what):
        self.reach(to)
        if message_id not in self.chats[to]:
            raise BadRequest(f"Message to {what} not found")
        return self.chats[to][message_id]

    async def edit_message_text(self, text, chat_id=None, message_id=None, parse_mode=None, reply_markup=None, **options):
        entry = self.find(chat_id, message_id, "edit")
        shown, buttons = self.read(text, parse_mode, reply_markup)
        if (entry.html, entry.buttons) == (text, buttons):
            raise BadRequest("Message is not modified")
        entry.text = entry.message.text = shown
        entry.html, entry.buttons = text, buttons

    async def edit_message_reply_markup(self, chat_id=None, message_id=None, reply_markup=None):
        entry = self.find(chat_id, message_id, "edit")
        entry.buttons = self.read("", None, reply_markup)[1]

    async def delete_message(self, chat_id, message_id):
        self.find(chat_id, message_id, "delete")
        if message_id in self.old:
            raise BadRequest("Message can't be deleted")
        del self.chats[chat_id][message_id]

    async def set_message_reaction(self, chat_id, message_id, reaction):
        self.find(chat_id, message_id, "react").reactions.append(reaction)

    def put(self, who, text=None, **more):
        """A message the person sends to the bot."""
        message = NS(message_id=next(self.ids), text=text, **more)
        self.chats[who][message.message_id] = NS(to=who, message=message, text=text or "(voice note)", buttons={}, reactions=[], mine=True)
        return message

    def visible(self, who):
        """The bot's messages in this person's chat, oldest first."""
        return [entry for _, entry in sorted(self.chats[who].items()) if not entry.mine]


class Visible(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text, self.open = "", []

    def handle_starttag(self, tag, attrs):
        assert tag in ("b", "blockquote", "a"), tag
        self.open.append(tag)

    def handle_endtag(self, tag):
        assert self.open.pop() == tag

    def handle_data(self, data):
        self.text += data


STEPS, GOING = ["● To do", "In progress", "Blocked", "Done"], ["To do", "● In progress", "Blocked", "Done"]


@pytest.fixture
def chat(monkeypatch, tmp_path):
    """The bot with a fake Telegram; `chat.ticket` is what the model will write next."""
    monkeypatch.setattr(bot, "SENDING", asyncio.Lock())  # a lock belongs to the event loop that first waited for it
    monkeypatch.setattr(bot, "WRITING", defaultdict(asyncio.Lock))
    monkeypatch.setattr(bot, "HEARING", defaultdict(asyncio.Lock))
    monkeypatch.setattr(store, "HERE", tmp_path)
    db = store.open_db(":memory:")
    team = tmp_path / "people.csv"
    team.write_text("name,role\nLead,super\nMeera,\nAnand,\n", encoding="utf-8")
    store.import_people(db, team)
    db.execute("UPDATE people SET telegram_id = 111, invite_code = NULL WHERE name = 'Lead'")
    db.execute("UPDATE people SET telegram_id = 222, invite_code = NULL WHERE name = 'Meera'")

    telegram = Telegram()
    self = NS(db=db, bot=telegram, sent=telegram.log, heard=SPOKEN, trouble="", asked=[], blocked=telegram.blocked, offline=telegram.offline)
    self.ticket = Ticket(
        title="Check pin 14", project_code="K7", owner="Meera", priority="P1",
        due_date=date(2026, 12, 24), details="Check pin 14 on the K7 board.",
    )  # fmt: skip
    self.context = NS(bot=telegram, bot_data={"db": db})

    def note(who, seconds=10, reply_to=None):
        audio = NS(duration=seconds, get_file=AsyncMock(return_value=NS(download_to_memory=AsyncMock())))
        return telegram.put(who, voice=audio, audio=None, reply_to_message=reply_to and reply_to.message)

    def voice(seconds=10, who=LEAD, reply_to=None):
        message = note(who, seconds, reply_to)
        asyncio.run(bot.on_voice(NS(effective_message=message, effective_user=NS(id=who)), self.context))
        return message

    def typed(words, reply_to=None, who=LEAD):
        return telegram.put(who, words, voice=None, audio=None, reply_to_message=reply_to and reply_to.message)

    def text(words, reply_to=None, who=LEAD):
        message = typed(words, reply_to, who)
        asyncio.run(bot.on_text(NS(effective_message=message, effective_user=NS(id=who)), self.context))
        return message

    self.answer_later = lambda words, reply_to, who=LEAD: bot.on_text(
        NS(effective_message=typed(words, reply_to, who), effective_user=NS(id=who)), self.context
    )

    def tap(name, on, who=LEAD):
        query = NS(data=on.buttons[name], from_user=NS(id=who), message=on.message, answer=AsyncMock())
        asyncio.run(bot.on_button(NS(callback_query=query), self.context))
        self.toast = query.answer.await_args.args[0] if query.answer.await_args.args else None
        return query

    def knock(words, who=STRANGER, name="Asha R"):
        message = NS(text=words)
        with pytest.raises(ApplicationHandlerStop):
            asyncio.run(bot.only_registered(NS(effective_user=NS(id=who, full_name=name, username="asha"), effective_message=message), self.context))

    def write_ticket(source, words, today, speaker, before=None, correction=""):
        self.asked.append((source, before, correction))
        return self.ticket.model_copy()

    monkeypatch.setattr(bot.tk, "transcribe", lambda audio, words: (self.heard, [], self.trouble))
    monkeypatch.setattr(bot.tk, "write_ticket", write_ticket)
    monkeypatch.setattr(bot.tk, "warm_up", lambda: None)
    self.voice, self.text, self.tap, self.knock, self.note = voice, text, tap, knock, note
    self.row = lambda ticket_id=1: store.get(db, ticket_id)
    self.now = lambda: Ticket.model_validate_json(self.row()["ticket"])
    self.to = lambda who: [s.text for s in self.sent if s.to == who]
    self.see = lambda who: [entry.text for entry in telegram.visible(who)]
    self.last = lambda who: telegram.visible(who)[-1]
    self.deliver = lambda: asyncio.run(bot.deliver(self.context))
    return self


@pytest.fixture
def sent(chat):
    """A ticket Meera already has. `chat.ping` is her card, `chat.receipt` is the lead's."""
    chat.voice()
    chat.tap("Send to Meera", chat.last(LEAD))
    chat.ping, chat.receipt = chat.last(MEERA), chat.last(LEAD)
    return chat


def first_line(message):
    return message.text.split("\n")[0]


# --- a new ticket -----------------------------------------------------------


def test_a_voice_note_gets_a_reaction_and_one_message_that_becomes_the_draft(chat):
    note = chat.voice()
    [card] = chat.bot.visible(LEAD)
    assert chat.bot.chats[LEAD][note.message_id].reactions == ["👀"]
    assert len(chat.sent) == 1 and card.text.startswith("Ticket K7-1: Check pin 14")
    for part in ("Meera · 🟠 P1 High · due Thu 24 Dec", "Check pin 14 on the K7 board.", "Meera has no open tickets right now", f"What I heard:\n{SPOKEN}"):
        assert part in card.text
    assert "<blockquote expandable>What I heard" in card.html and "⚠️" not in card.text
    assert list(card.buttons) == ["Send to Meera", "Edit", "Cancel"]


def test_spoken_words_are_shown_before_the_ticket_is_written(chat, monkeypatch):
    def fail(*_):
        during.extend(chat.see(LEAD))
        1 / 0

    during = []
    monkeypatch.setattr(bot.tk, "write_ticket", fail)
    with pytest.raises(ZeroDivisionError):
        chat.voice()
    assert during == [f"Heard, for ticket #1:\n{SPOKEN}\n\nWriting the ticket…"]
    chat.deliver()
    card = chat.last(LEAD)
    assert SPOKEN in card.text and "couldn't write this ticket yet" in card.text
    chat.tap("Cancel", card)
    assert chat.row()["status"] == "cancelled" and chat.see(LEAD) == []


def test_confirmed_ticket_reaches_the_named_person_privately(chat):
    note = chat.voice()
    assert chat.see(MEERA) == []
    assert note.message_id in chat.bot.chats[LEAD]
    card = chat.last(LEAD)
    chat.tap("Send to Meera", card)
    [ping] = chat.bot.visible(MEERA)
    assert first_line(ping) == "🔔 New from Lead: P1 High"
    for part in ("Ticket K7-1: Check pin 14", "From Lead · 🟠 P1 High · due Thu 24 Dec · To do", "Check pin 14 on the K7 board."):
        assert part in ping.text
    assert list(ping.buttons) == STEPS
    assert chat.row()["status"] == "assigned" and chat.row()["source"] == SPOKEN
    assert note.message_id not in chat.bot.chats[LEAD] and chat.toast == "Sent to Meera"
    assert chat.bot.visible(LEAD) == [card] and first_line(card) == "➡️ You sent it to Meera"
    assert list(card.buttons) == ["Edit"] and len(chat.sent) == 2


def test_tapping_send_twice_sends_once(chat):
    chat.voice()
    card = chat.last(LEAD)
    old = NS(message=card.message, buttons=dict(card.buttons))
    chat.tap("Send to Meera", old)
    chat.tap("Send to Meera", old)
    assert len(chat.to(MEERA)) == 1 and "already" in chat.toast


def pick(chat, name, on, who=MEERA):
    query = NS(data=on.buttons[name], from_user=NS(id=who), message=on.message, answer=AsyncMock())
    asyncio.run(bot.on_pick(NS(callback_query=query), chat.context))
    return query.answer.await_args


@pytest.mark.parametrize("typed", [False, True])
def test_an_engineer_adds_work_somebody_gave_them_directly(chat, typed):
    chat.heard, chat.ticket.owner = "New ticket, Anand asked me to check pin 14 on the K7 board", "Anand"
    note = chat.text(chat.heard, who=MEERA) if typed else chat.voice(who=MEERA)
    card = chat.last(MEERA)
    assert list(card.buttons) == ["Add to my list", "Edit", "Cancel"] and "on your own list" in card.text and "who asked for it" not in card.text
    assert chat.now().owner == "Meera" and chat.see(LEAD) == [] and chat.see(ANAND) == []
    chat.tap("Add to my list", card, MEERA)
    assert owner(chat) == "Meera" and chat.row()["status"] == "assigned" and note.message_id not in chat.bot.chats[MEERA]
    assert list(chat.last(MEERA).buttons) == [*STEPS, "Edit"] and chat.see(LEAD) == [] and chat.see(ANAND) == []


def test_only_an_engineer_is_asked_who_gave_them_the_work(chat):
    chat.heard = "Check pin 14 on the K7 board"
    chat.voice()
    assert "who asked for it" not in chat.last(LEAD).text


@pytest.mark.parametrize("typed", [False, True])
def test_words_of_an_engineer_that_fit_nothing_become_a_ticket_with_one_tap(chat, typed):
    chat.heard = "Please check pin 14 on the K7 board"
    chat.text(chat.heard, who=MEERA) if typed else chat.voice(who=MEERA)
    question = chat.last(MEERA)
    assert chat.row() is None and "You have no open tickets right now" in question.text and list(question.buttons) == ["➕ New ticket for me"]
    pick(chat, "➕ New ticket for me", question)
    card = chat.last(MEERA)
    assert "Add to my list" in card.buttons and "who asked for it" in card.text and chat.row()["source"] == chat.heard
    assert question.message.message_id not in chat.bot.chats[MEERA]


@pytest.mark.parametrize(("said", "written", "kept"), [
    ("The customer asked me for it", "The customer asked me for it", "Check pin 14 on the K7 board. The customer asked me for it."),
    ("Anand asked me, by Friday", "Check pin 14 on the K7 board.", "Check pin 14 on the K7 board. Anand asked me."),
    ("Anand told me, and it is pin 40", "Check pin 40 on the K7 board.", "Check pin 40 on the K7 board. Anand told me."),
    ("Anand told me to", "Check pin 14 on the K7 board. Anand told me to.", "Check pin 14 on the K7 board. Anand told me to."),
    ("Pin 40, not 14", "Check pin 40 on the K7 board.", "Check pin 40 on the K7 board."),
])  # fmt: skip
def test_saying_who_asked_adds_to_the_details_and_replaces_nothing(chat, said, written, kept):
    chat.heard = "New ticket, check pin 14 on the K7 board"
    chat.voice(who=MEERA)
    assert chat.asked[-1][0] == "Check pin 14 on the K7 board"
    chat.heard, chat.ticket.details = said, written
    chat.voice(who=MEERA)
    assert chat.now().details == kept


def test_a_new_ticket_from_a_message_that_is_gone_asks_for_it_again(chat):
    chat.voice(who=MEERA)
    question = chat.last(MEERA)
    question.message.reply_to_message = None
    assert "send it again" in pick(chat, "➕ New ticket for me", question).args[0] and chat.row() is None


def test_a_new_ticket_is_never_taken_for_an_answer(sent):
    sent.tap("Edit", sent.receipt), sent.text("Which revision?", sent.ping, LEAD)
    sent.heard = "New ticket, Anand asked me to finish the report. Ticket 1 is done"
    sent.voice(who=MEERA)
    assert sent.row()["status"] == "assigned" and sent.row(2)["status"] == "draft"


@pytest.fixture
def two_ravis(chat):
    for name in ("Ravi Rao", "Ravi Sen"):
        store.add_person(chat.db, name)
    return chat


def test_a_name_two_people_have_is_asked_with_only_those_two(two_ravis):
    chat = two_ravis
    chat.ticket.owner = "Ravi"
    chat.voice()
    card = chat.last(LEAD)
    assert "“Ravi” can be Ravi Rao or Ravi Sen. I'll ask when you confirm." in card.text
    chat.tap("Confirm", card)
    assert [name for name in card.buttons if "open)" in name] == ["Ravi Rao (0 open)", "Ravi Sen (0 open)"]
    chat.tap("Ravi Sen (0 open)", card)
    assert chat.now().owner == "Ravi Sen" and chat.row()["status"] == "assigned"


def test_a_ticket_stays_where_it_is_until_they_say_which_of_two(two_ravis):
    chat = two_ravis
    chat.voice(), chat.tap("Send to Meera", chat.last(LEAD))
    before = chat.row()["owner_id"]
    chat.ticket.owner = "Ravi"
    chat.tap("Edit", chat.last(LEAD)), chat.text("Give it to Ravi", chat.last(LEAD))
    assert "“Ravi” can be Ravi Rao or Ravi Sen. Say the full name, or it stays with the same person." in chat.last(LEAD).text
    chat.ticket.owner = "Ravi Rao"
    chat.text("Ravi Rao", chat.last(LEAD)), chat.tap("Save changes", chat.last(LEAD))
    assert chat.row()["owner_id"] != before and chat.now().owner == "Ravi Rao"


@pytest.mark.parametrize("owner", [None, "Suresh", "Meera and Anand"])
def test_unclear_owner_is_asked_not_guessed(chat, owner):
    chat.ticket.owner = owner
    chat.voice()
    card = chat.last(LEAD)
    chat.tap("Confirm", card)
    assert chat.row()["status"] == "new" and chat.to(MEERA) == []
    assert chat.bot.visible(LEAD) == [card] and "Who should do this?" in card.text
    assert {"Lead (0 open)", "Meera (0 open)", "Anand (0 open)"} <= set(card.buttons)
    chat.tap("Meera (0 open)", card)
    assert chat.row()["status"] == "assigned" and "New from Lead" in chat.see(MEERA)[0]
    assert chat.bot.visible(LEAD) == [card] and "Who should" not in card.text


def test_owner_question_can_be_answered_by_name(chat):
    chat.ticket.owner = None
    chat.voice()
    card = chat.last(LEAD)
    chat.tap("Confirm", card)
    chat.text("Suresh", card)
    question = chat.last(LEAD)
    assert "don't know which person" in question.text
    chat.text("Meera", question)
    assert chat.row()["status"] == "assigned" and len(chat.to(MEERA)) == 1
    assert chat.bot.visible(LEAD) == [card]  # the question is gone once answered


def test_reassign_before_sending(chat):
    chat.voice()
    card = chat.last(LEAD)
    chat.ticket.owner = "Anand"
    chat.text("Give it to Anand", card)
    assert chat.now().owner == "Anand" and chat.row()["status"] == "draft" and chat.bot.visible(LEAD) == [card]
    chat.tap("Send to Anand", card)
    assert chat.row()["owner_id"] == store.match(store.people(chat.db), "Anand")["id"] and chat.to(MEERA) == []


def test_lost_detail_is_shown_to_the_lead_even_after_the_card_is_rewritten(chat):
    chat.ticket.title, chat.ticket.details = "Check pin", "Check the pin on the K7 board."
    chat.voice()
    card = chat.last(LEAD)
    assert "Heard, but not in the ticket: 14" in card.text
    asyncio.run(bot.show(chat.context, store.person(chat.db, 1), 1))
    assert "Heard, but not in the ticket: 14" in card.text


def test_unspoken_priority_is_asked_and_reply_corrects_the_ticket(chat):
    chat.ticket.priority = None
    chat.voice()
    card = chat.last(LEAD)
    assert "You didn't say:\n• how urgent it is\nJust say “K7-1, high priority”, or send it as it is." in card.text and len(chat.sent) == 1
    chat.ticket.priority = "P2"
    reply = chat.text("P2", card)
    assert chat.asked[-1][2] == "P2" and "🔵 P2 Medium" in card.text and "Missing" not in card.text
    assert reply.message_id not in chat.bot.chats[LEAD] and chat.bot.visible(LEAD) == [card]


def test_spoken_edit_changes_the_same_ticket_and_every_voice_note_is_deleted(chat):
    first = chat.voice()
    chat.tap("Edit", chat.last(LEAD))
    question = chat.last(LEAD)
    chat.heard = "Pin 40, not 14."
    chat.ticket.title, chat.ticket.details = "Check pin 40", "Check pin 40 on the K7 board."
    second = chat.voice(reply_to=question)
    source, before, correction = chat.asked[-1]
    assert (source, before.title, correction) == (SPOKEN, "Check pin 14", "Pin 40, not 14.")
    [card] = chat.bot.visible(LEAD)  # one card, below what was just said; the question is gone
    assert card.message.message_id > second.message_id and "Ticket K7-1: Check pin 40" in card.text and "⚠️" not in card.text
    assert "Pin 40, not 14." in card.text and chat.row(2) is None  # changed, not added
    chat.tap("Send to Meera", card)
    assert not {first.message_id, second.message_id} & set(chat.bot.chats[LEAD])


def test_edit_that_changes_nothing_says_so(chat):
    chat.voice()
    chat.tap("Edit", chat.last(LEAD))
    reply = chat.text("mumble", chat.last(LEAD))
    assert "couldn't find a change" in chat.see(LEAD)[-1] and chat.row()["status"] == "draft"
    assert len(chat.see(LEAD)) == 2 and reply.message_id in chat.bot.chats[LEAD]


def test_old_version_cannot_be_sent(chat):
    chat.voice()
    card = chat.last(LEAD)
    old = NS(message=NS(message_id=999, text=card.text), buttons=dict(card.buttons))
    chat.tap("Send to Meera", old)
    assert chat.row()["status"] == "draft" and chat.to(MEERA) == [] and "older version" in chat.toast


def test_two_corrections_at_once_are_both_applied(chat, monkeypatch):
    chat.voice()
    card = chat.last(LEAD)

    def slow(source, words, today, speaker, before=None, correction=""):
        time.sleep(0.05)
        return before.model_copy(update={"details": f"{before.details} {correction}"})

    monkeypatch.setattr(bot.tk, "write_ticket", slow)

    async def both():
        await asyncio.gather(chat.answer_later("Use the new probe.", card), chat.answer_later("Log the result.", card))

    asyncio.run(both())
    assert "Use the new probe." in card.text and "Log the result." in card.text


def test_ticket_cannot_be_sent_while_a_correction_is_being_written(chat):
    chat.voice()
    card = chat.last(LEAD)

    async def send_while_writing():
        async with bot.WRITING[1]:
            query = NS(data=card.buttons["Send to Meera"], from_user=NS(id=LEAD), message=card.message, answer=AsyncMock())
            await bot.on_button(NS(callback_query=query), chat.context)
            assert "still writing" in query.answer.await_args.args[0]

    asyncio.run(send_while_writing())
    assert chat.row()["status"] == "draft" and chat.to(MEERA) == []


def test_correction_that_arrives_after_cancelling_is_not_kept(chat):
    chat.voice()
    chat.tap("Cancel", chat.last(LEAD))
    asyncio.run(bot.draft(chat.context, store.by_telegram(chat.db, LEAD), 1, "Pin 40"))
    assert "was deleted" in chat.see(LEAD)[-1] and chat.row()["revision"] is None and chat.now().title == "Check pin 14"


def test_ticket_cancelled_or_changed_during_a_correction_stays_that_way(sent, monkeypatch):
    def cancelled_meanwhile(source, words, today, speaker, before=None, correction=""):
        store.set_status(sent.db, 1, "cancelled", 1)
        return before.model_copy(update={"owner": "Anand"})

    monkeypatch.setattr(bot.tk, "write_ticket", cancelled_meanwhile)
    sent.text("Give it to Anand", sent.receipt)  # a comment, not a change
    sent.tap("Edit", sent.receipt)
    sent.text("Give it to Anand", sent.last(LEAD))
    assert "deleted while I was writing" in sent.last(LEAD).text and sent.row()["revision"] is None
    assert "Save changes" not in sent.receipt.buttons and sent.row()["status"] == "cancelled"


def test_owner_named_after_the_ticket_was_cancelled_gets_nothing(chat, monkeypatch):
    chat.ticket.owner = None
    chat.voice()
    card = chat.last(LEAD)
    chat.tap("Confirm", card)
    monkeypatch.setattr(bot.tk, "transcribe", lambda *_: (store.set_status(chat.db, 1, "cancelled", 1) and "Meera", [], ""))
    chat.voice(reply_to=card)
    assert chat.row()["status"] == "cancelled" and chat.to(MEERA) == []


def test_ticket_that_could_not_be_written_is_tried_again_by_a_reply(chat, monkeypatch):
    works = bot.tk.write_ticket
    monkeypatch.setattr(bot.tk, "write_ticket", lambda *_: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        chat.voice()
    monkeypatch.setattr(bot.tk, "write_ticket", works)
    chat.text("Try again", chat.last(LEAD))
    [card] = chat.bot.visible(LEAD)
    assert card.text.startswith("Ticket K7-1: Check pin 14") and chat.row(2) is None


def test_drafts_that_were_never_shown_are_shown_by_themselves_at_start_up(chat, monkeypatch):
    works = bot.tk.write_ticket
    monkeypatch.setattr(bot.tk, "write_ticket", lambda *_: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        chat.voice()  # stopped while writing
    monkeypatch.setattr(bot.tk, "write_ticket", works)
    chat.voice()
    store.drop_card(chat.db, 2, 1)  # written, never shown
    chat.bot.chats[LEAD].pop(chat.last(LEAD).message.message_id)
    chat.voice()  # shown: left alone
    with pytest.raises(ZeroDivisionError):
        monkeypatch.setattr(bot.tk, "write_ticket", lambda *_: 1 / 0)
        chat.voice()
    monkeypatch.setattr(bot.tk, "write_ticket", works)
    chat.db.execute("UPDATE tickets SET created_at = '2020-01-01T00:00:00+05:30' WHERE id = 4")  # too old
    asyncio.run(bot.recover(chat.context, bot.unshown_drafts(chat.db)))
    cards = chat.bot.visible(LEAD)
    assert [c.text.split("\n")[0].split(":")[0] for c in cards] == ["Ticket K7-3", "Heard, for ticket #4", "Ticket K7-1", "Ticket K7-2"]
    assert all("Send to Meera" in c.buttons for c in cards if c.text.startswith("Ticket"))


def stop(*_):
    """The bot is ended right here, as by a restart or the watchdog."""
    raise asyncio.CancelledError


def start_again(chat):
    chat.context.bot_data["unfinished"] = bot.asked_again(chat.db)
    chat.deliver()


AGAIN = "I was restarted before I finished this one. Please send it again."


@pytest.mark.parametrize("kind, slow", [("voice", "transcribe"), ("text", "judge"), ("file", "file_problem")])
def test_what_was_being_worked_on_at_a_restart_is_asked_for_again(sent, monkeypatch, kind, slow):
    def stopped(*_):
        assert not sent.db.in_transaction and sent.db.execute("SELECT count(*) FROM unfinished").fetchone()[0] == 1, "saved before the slow work"
        stop()

    module = bot.tk if slow == "transcribe" else bot.guard
    works, before = getattr(module, slow), len(sent.sent)
    monkeypatch.setattr(module, slow, stopped)
    with pytest.raises(asyncio.CancelledError):
        if kind == "voice":
            message = sent.voice(who=MEERA)
        elif kind == "text":
            message = sent.text("The clock is fine", reply_to=sent.ping, who=MEERA)
        else:
            message = sent.bot.put(MEERA, voice=None, audio=None, caption=None, photo=None, reply_to_message=sent.ping.message,
                                   document=NS(file_size=1, file_name="a.txt", get_file=AsyncMock(return_value=NS(download_to_memory=AsyncMock()))))
            asyncio.run(bot.on_file(NS(effective_message=message, effective_user=NS(id=MEERA)), sent.context))
    monkeypatch.setattr(module, slow, works)
    start_again(sent)
    [answer] = sent.sent[before:]
    theirs = max(key for key, entry in sent.bot.chats[MEERA].items() if entry.mine)
    assert (answer.to, answer.text) == (MEERA, AGAIN) and answer.message.reply_to_message.message_id == theirs, "as a reply to that very message"
    start_again(sent)
    assert len(sent.sent) == before + 1, "once"


def test_what_was_finished_or_failed_is_not_asked_for_again(sent, monkeypatch):
    sent.text("The clock is fine", reply_to=sent.ping, who=MEERA)
    sent.text("K7-1 is blocked, no board", who=MEERA)
    sent.voice()
    monkeypatch.setattr(bot.tk, "write_ticket", stop)  # the words are saved as a draft by now, and start-up writes it
    with pytest.raises(asyncio.CancelledError):
        sent.voice()
    with pytest.raises(ZeroDivisionError):
        monkeypatch.setattr(bot.guard, "judge", lambda text: 1 / 0)
        sent.text("Still fine", reply_to=sent.ping, who=MEERA)
    assert bot.asked_again(sent.db) == []


def test_a_change_that_was_saved_is_not_asked_for_again_while_the_card_is_updated(sent, monkeypatch):
    sent.ticket.title = "Check pin 40"
    sent.tap("Edit", sent.receipt)
    question = sent.last(LEAD)
    monkeypatch.setattr(bot, "show", stop)  # saved; only the card is left to show
    with pytest.raises(asyncio.CancelledError):
        sent.text("Pin 40, not 14", reply_to=question)
    assert sent.row()["revision"] and bot.asked_again(sent.db) == [], "sending it again would add the change twice"


def test_a_name_that_was_taken_is_not_asked_for_again_while_the_news_goes_out(chat, monkeypatch):
    chat.ticket.owner = None
    chat.voice()
    card = chat.last(LEAD)
    chat.tap("Confirm", card)
    monkeypatch.setattr(bot, "send_news", stop)  # theirs now; only the message to them is left
    with pytest.raises(asyncio.CancelledError):
        chat.text("Meera", card)
    assert chat.row(1)["status"] == "assigned" and bot.asked_again(chat.db) == []


def test_many_unfinished_messages_get_five_answers_and_one_line(chat):
    notes = [chat.bot.put(LEAD, "new ticket").message_id for _ in range(7)]
    for message_id in notes:
        store.note_unfinished(chat.db, 1, message_id)
    chat.offline.add(LEAD)
    start_again(chat)
    assert chat.see(LEAD) == []
    chat.offline.clear()
    chat.deliver()
    assert chat.see(LEAD) == [AGAIN] * 5 + ["I didn't finish 2 more messages of yours either. Please send them again too."]
    assert bot.asked_again(chat.db) == []


def test_start_up_looks_for_unfinished_messages_before_new_ones_arrive(chat, monkeypatch):
    store.note_unfinished(chat.db, 1, chat.bot.put(LEAD, "new ticket").message_id)
    monkeypatch.setattr(bot, "background", AsyncMock()), monkeypatch.setattr(bot, "pulse", AsyncMock())
    monkeypatch.setattr(bot.web, "base_url", lambda: "http://127.0.0.1:8000")
    chat.bot.set_my_commands, chat.bot.set_chat_menu_button, chat.bot.bot = AsyncMock(), AsyncMock(), NS(has_main_web_app=False)
    asyncio.run(bot.after_connect(NS(bot=chat.bot, bot_data=chat.context.bot_data)))
    assert [one[2] for one in chat.context.bot_data["unfinished"]] == [AGAIN]


def test_buttons_work_even_if_telegram_never_confirmed_showing_them(chat):
    chat.voice()
    card = chat.last(LEAD)
    store.drop_card(chat.db, 1, 1)
    chat.tap("Send to Meera", card)
    assert chat.row()["status"] == "assigned" and chat.bot.visible(LEAD) == [card]


def test_note_without_a_task_is_asked_about(chat):
    chat.ticket.title = "No task heard"
    chat.voice()
    assert "You didn't say:\n• what has to be done\nJust say “K7-1, check the clock on the new board”." in chat.last(LEAD).text


def test_cancel_keeps_the_voice_note_and_removes_the_draft(chat):
    note = chat.voice()
    chat.tap("Cancel", chat.last(LEAD))
    assert chat.row()["status"] == "cancelled" and chat.see(LEAD) == []
    assert note.message_id in chat.bot.chats[LEAD] and chat.toast == "Cancelled. Your voice note is still in the chat."


def test_dashboard_link_and_the_command_are_removed_when_the_link_expires(chat, monkeypatch):
    monkeypatch.setenv("DASHBOARD_URL", "http://board.test")
    monkeypatch.setattr(bot.web, "LINK_SECONDS", 0.01)
    command = chat.bot.put(LEAD, "/dashboard")

    async def ask_and_wait():
        await bot.dashboard(NS(effective_user=NS(id=LEAD), effective_message=command), chat.context)
        assert command.message_id not in chat.bot.chats[LEAD]
        [link] = chat.bot.visible(LEAD)
        assert "http://board.test/login?t=" in link.text and link.text.endswith("signed in for 30 days at http://board.test")
        await asyncio.sleep(0.05)

    asyncio.run(ask_and_wait())
    assert chat.see(LEAD) == []


@pytest.mark.parametrize("heard, seconds, reply", [("", 3, "couldn't turn that voice note into text"), (SPOKEN, 601, "over 10 minutes")])
def test_unusable_voice_notes_make_no_ticket(chat, heard, seconds, reply):
    chat.heard = heard
    chat.voice(seconds)
    assert chat.row() is None and reply in chat.see(LEAD)[-1]


def test_long_and_html_text_fits_one_message_and_breaks_no_tags(chat):
    chat.ticket.title = "Check <b> & </blockquote> pin 14"
    chat.ticket.details = "a<b & c>d " * 800
    chat.heard = SPOKEN + " <i>&amp;</i>" * 700
    chat.voice()
    [card] = chat.bot.visible(LEAD)
    assert chat.ticket.title in card.text and "a<b & c>d" in card.text and "<i>&amp;</i>" in card.text
    assert "the rest is on the dashboard" in card.text and len(card.text) <= 4096
    chat.tap("Send to Meera", card)
    ping = chat.last(MEERA)
    for n in range(4):
        chat.text(f"<{n}> & " + "long " * 500, ping, MEERA)
    for mine in (chat.last(LEAD), chat.last(MEERA)):
        assert chat.ticket.title in mine.text and "<3> &" in mine.text and len(mine.text) <= 4096


def test_text_full_of_emoji_fits_too_as_telegram_counts_most_of_them_twice(chat):
    chat.ticket.details = "🔧" * 2500
    chat.heard = SPOKEN + " 🔩" * 1500
    chat.voice()
    card, length = chat.last(LEAD), lambda message: len(message.text.encode("utf-16-le")) // 2
    assert length(card) <= 4096 and "the rest is on the dashboard" in card.text
    chat.tap("Send to Meera", card)
    assert "🔧" in chat.last(MEERA).text and length(chat.last(MEERA)) <= 4096
    sent = []
    asyncio.run(bot.say(NS(bot=NS(send_message=AsyncMock(side_effect=lambda to, text: sent.append(text)))), MEERA, "🔧" * 5000))
    assert "".join(sent) == "🔧" * 5000 and max(len(part) for part in sent) == 2000


# --- one message per ticket -------------------------------------------------


def test_a_whole_life_leaves_each_person_one_message_about_the_ticket(chat):
    note = chat.voice()
    chat.tap("Edit", chat.last(LEAD))
    chat.ticket.details = "Check pin 14 on the K7 board with the new probe."
    chat.text("Use the new probe", chat.last(LEAD))
    chat.tap("Send to Meera", chat.last(LEAD))
    chat.tap("In progress", chat.last(MEERA), MEERA)
    assert first_line(chat.last(LEAD)) == "▶️ Meera started this"
    store.set_status(chat.db, 1, "blocked", 2, "Waiting for the clock board")  # on the dashboard
    chat.deliver()
    assert first_line(chat.last(LEAD)) == "⛔ Meera is blocked: Waiting for the clock board"
    assert first_line(chat.last(MEERA)) == "⛔ You're blocked: Waiting for the clock board"
    chat.text("Which clock?", chat.last(MEERA), MEERA)
    assert first_line(chat.last(LEAD)) == "💬 Meera: Which clock?" and first_line(chat.last(MEERA)) == "You: Which clock?"
    chat.text("100 MHz", chat.last(LEAD))
    assert first_line(chat.last(MEERA)) == "💬 Lead: 100 MHz" and "You: Which clock?" in chat.last(MEERA).text
    chat.tap("In progress", chat.last(MEERA), MEERA)
    spoken = chat.voice(who=MEERA, reply_to=chat.last(MEERA))
    chat.text("Good", chat.last(LEAD))
    chat.tap("Done", chat.last(MEERA), MEERA)

    [lead], [meera] = chat.bot.visible(LEAD), chat.bot.visible(MEERA)
    assert lead.text == "✅ Meera finished this\nTicket K7-1: Check pin 14" and lead.buttons == {}
    assert meera.text == "✅ You finished this\nTicket K7-1: Check pin 14" and list(meera.buttons) == ["Not done yet"]
    # typed words are cleared away; what was spoken stays, marked as saved
    assert [e.message.message_id for e in chat.bot.chats[MEERA].values() if e.mine] == [spoken.message_id]
    assert chat.bot.chats[MEERA][spoken.message_id].reactions == ["👀", "👍"]
    assert not [e for e in chat.bot.chats[LEAD].values() if e.mine] and note.message_id not in chat.bot.chats[LEAD]


def test_news_moves_the_card_to_the_bottom_and_an_old_one_shrinks_to_a_line(sent):
    old = sent.ping
    sent.bot.old.add(old.message.message_id)
    sent.text("Rev 3", sent.receipt)
    assert [c.text.split("\n")[0] for c in sent.bot.visible(MEERA)] == ["Ticket K7-1: the newest message is below.", "💬 Lead: Rev 3"]
    assert old.buttons == {}


def test_news_is_not_lost_if_the_bot_stops_between_sending_and_saving(sent, monkeypatch):
    save = store.set_card

    def stop(db, ticket_id, person_id, **fields):
        if "message_id" in fields:
            raise KeyboardInterrupt
        save(db, ticket_id, person_id, **fields)

    monkeypatch.setattr(bot.store, "set_card", stop)
    with pytest.raises(KeyboardInterrupt):
        sent.text("Rev 3", sent.receipt)
    assert sent.ping.message.message_id in sent.bot.chats[MEERA]  # the old card is removed only after saving
    monkeypatch.setattr(bot.store, "set_card", save)
    sent.deliver()
    assert first_line(sent.last(MEERA)) == "💬 Lead: Rev 3"
    assert sent.db.execute("SELECT count(*) FROM outbox WHERE sent_at IS NULL").fetchone()[0] == 0


def test_two_deliveries_at_once_send_one_card(sent, monkeypatch):
    send = sent.bot.send_message

    async def slow(*args, **options):
        await asyncio.sleep(0.02)
        return await send(*args, **options)

    monkeypatch.setattr(sent.bot, "send_message", slow)
    store.comment(sent.db, 1, "Any news?", 1)
    before = len(sent.to(MEERA))

    async def both():
        await asyncio.gather(bot.deliver(sent.context), bot.deliver(sent.context))

    asyncio.run(both())
    assert len(sent.to(MEERA)) == before + 1 and len(sent.bot.visible(MEERA)) == 1


def test_a_change_made_while_a_card_is_being_sent_is_not_lost(sent, monkeypatch):
    send = sent.bot.send_message

    async def change_meanwhile(to, *args, **options):
        message = await send(to, *args, **options)
        store.set_status(sent.db, 1, "done", 2)
        return message

    monkeypatch.setattr(sent.bot, "send_message", change_meanwhile)
    store.comment(sent.db, 1, "Any news?", 1)
    sent.deliver()
    sent.deliver()
    assert "finished this" in sent.last(MEERA).text and len(sent.bot.visible(MEERA)) == 1


def test_a_backup_that_failed_is_tried_again_after_an_hour_and_off_the_bots_loop(chat, monkeypatch):
    tried = []

    def fails():
        tried.append(threading.current_thread() is threading.main_thread())
        raise sqlite3.DatabaseError("database disk image is malformed")

    clock = [1000.0]
    monkeypatch.setattr(store, "back_up", fails)
    monkeypatch.setattr(bot.time, "monotonic", lambda: clock[0])
    for later in (0, 3, 3599, 3601):
        clock[0] = 1000.0 + later
        asyncio.run(bot.back_up(chat.context))
    assert tried == [False, False]


def test_too_many_requests_makes_the_queue_wait_as_long_as_it_was_told(sent, monkeypatch):
    clock, tried, real = [1000.0], [], sent.bot.send_message
    monkeypatch.setattr(bot.time, "monotonic", lambda: clock[0])

    async def flooded(*args, **options):
        tried.append(clock[0])
        raise RetryAfter(60)

    sent.bot.send_message = flooded
    store.tell(sent.db, 2, None, 1, "Hello")
    for later in (0, 3, 59, 61):
        clock[0] = 1000.0 + later
        sent.deliver()
    assert tried == [1000.0, 1061.0]
    sent.bot.send_message = real
    clock[0] += 61
    sent.deliver()
    assert sent.to(MEERA)[-1] == "Hello"


def test_news_while_telegram_is_down_becomes_one_card(sent):
    sent.offline.add(MEERA)
    store.comment(sent.db, 1, "First", 1)
    sent.deliver()
    store.comment(sent.db, 1, "Second", 1)
    sent.deliver()
    sent.offline.clear()
    before = len(sent.to(MEERA))
    sent.deliver()
    assert len(sent.to(MEERA)) == before + 1 and len(sent.bot.visible(MEERA)) == 1
    assert first_line(sent.last(MEERA)) == "💬 Lead: Second" and "Lead: First" in sent.last(MEERA).text


def test_a_card_they_deleted_comes_back_only_with_news(sent):
    sent.bot.chats[MEERA].clear()
    sent.tap("Edit", sent.receipt)
    sent.ticket.title = "Check pin 40"
    sent.text("Pin 40", sent.last(LEAD))
    store.update(sent.db, 1)  # a silent change
    sent.deliver()
    assert sent.see(MEERA) == [] and store.card(sent.db, 1, 2) is None
    sent.tap("Save changes", sent.receipt)
    assert first_line(sent.last(MEERA)).startswith("✏️ Lead changed it")


# --- messages to the bot that reply to nothing ------------------------------


def test_words_that_reply_to_nothing_correct_the_draft_at_the_bottom(chat):
    chat.voice()
    chat.ticket.priority = "P2"
    chat.text("P2")
    assert chat.asked[-1][2] == "P2" and "🔵 P2 Medium" in chat.last(LEAD).text and len(chat.see(LEAD)) == 1


def test_words_that_reply_to_nothing_answer_the_comment_at_the_bottom(sent):
    sent.text("Which revision?", sent.ping, MEERA)
    sent.text("Rev 3")
    assert first_line(sent.last(MEERA)) == "💬 Lead: Rev 3"
    sent.heard = "Thanks"
    sent.voice(who=MEERA)  # not an admin, so a voice note can be an answer too
    assert first_line(sent.last(LEAD)) == "💬 Meera: Thanks" and sent.row(2) is None
    sent.voice()  # an admin's voice note is always a new ticket
    assert sent.row(2)["status"] == "draft"


def test_a_comment_that_an_admin_only_overhears_does_not_catch_what_they_type_next(sent):
    boss = store.add_person(sent.db, "Tara", "admin")
    sent.db.execute("UPDATE people SET telegram_id = 444 WHERE id = ?", (boss,))
    sent.db.execute("UPDATE people SET reports_to = ? WHERE name = 'Meera'", (boss,))
    sent.db.commit()
    sent.text("Which revision?", sent.ping, MEERA)
    heard = sent.last(444)
    assert heard.silent and first_line(heard) == "💬 Meera: Which revision?"
    sent.text("Order the new cable", who=444)
    assert not sent.db.execute("SELECT 1 FROM history WHERE person_id = ?", (boss,)).fetchone()


def test_words_that_reply_to_nothing_get_help_when_nothing_is_waiting(sent):
    sent.text("hello", who=MEERA)
    assert "reply to its message" in sent.last(MEERA).text and sent.row()["status"] == "assigned"


# --- a ticket called by its number, or by what it lacks ----------------------


def says(chat, words, who=LEAD, typed=False):
    """A message that replies to nothing."""
    chat.heard = words
    return chat.text(words, who=who) if typed else chat.voice(who=who)


def draft_of(chat, words=SPOKEN, who=LEAD, **fields):
    """One more ticket that is written and not sent."""
    before, chat.ticket = chat.ticket, chat.ticket.model_copy(update=fields)
    says(chat, words, who)
    chat.ticket = before
    return chat.bot.visible(who)[-1]


def corrected(chat):
    """What the model was last asked to change, and in which ticket."""
    _, before, correction = chat.asked[-1]
    return before and before.title, correction


@pytest.mark.parametrize("typed", [False, True])
@pytest.mark.parametrize(("words", "told"), [
    ("K7-1, high priority, by Friday", "High priority, by Friday"), ("K7 one hundred", None), ("Ticket 1 is for Meera", "It is for Meera"), ("Change the priority of K7-1 to critical", "Change the priority of it to critical"),
    ("K7-1: also check the clock", "Also check the clock"), ("1 is high priority", "It is high priority"),
])  # fmt: skip
def test_the_number_of_a_ticket_says_which_one_is_meant(chat, words, told, typed):
    draft_of(chat)
    draft_of(chat, title="Close timing")
    says(chat, words, typed=typed)
    if told:
        assert corrected(chat) == ("Check pin 14", told) and chat.row(3) is None
        assert chat.last(LEAD).text.startswith("Ticket K7-1") and "K7-1, " not in chat.row()["source"]
    else:
        assert corrected(chat)[0] != "Check pin 14"  # not one of our numbers


def test_a_date_that_can_mean_two_things_is_asked_for_in_words(chat):
    chat.ticket = chat.ticket.model_copy(update={"due_date": None})
    says(chat, "Meera, check pin 14 on the K7 board by 5/1, high priority")
    card = chat.last(LEAD).text
    assert "I heard “by 5/1”. That can be 5 January or 1 May, so there is no due date yet. Say the month in words: “K7-1, by 5 January” or “K7-1, by 1 May”." in card
    assert "when it's due" not in card


def test_a_date_that_can_mean_two_things_changes_nothing_on_a_sent_ticket(sent):
    says(sent, "K7-1, due by 5/1", typed=True)
    assert "I heard “by 5/1”. That can be 5 January or 1 May, so nothing is different. Say the month in words." in sent.last(LEAD).text


@pytest.mark.parametrize("typed", [False, True])
@pytest.mark.parametrize("words", [
    "status of K7-1", "Any update on K7-1?", "How is ticket 1 going?", "how is ticket 1 doing", "What's the status of ticket 1?", "Hi, what is happening with K7-1 now?",
])  # fmt: skip
def test_asking_how_a_ticket_is_doing_shows_its_card(sent, words, typed):
    for who in (LEAD, MEERA):
        before, asked = len(sent.asked), len(sent.to(who))
        says(sent, words, who=who, typed=typed)
        assert "Ticket K7-1: Check pin 14\n" in sent.last(who).text and "❓" not in sent.last(who).text
        assert len(sent.to(who)) == asked + 1 and len(sent.asked) == before and sent.row(2) is None


def test_asking_about_a_finished_or_unknown_ticket(sent):
    store.set_status(sent.db, 1, "done", store.by_telegram(sent.db, MEERA)["id"])
    says(sent, "how is ticket 1 doing", typed=True)
    assert "Ticket K7-1: Check pin 14" in sent.last(LEAD).text and "changed nothing" not in sent.last(LEAD).text
    says(sent, "status of ticket 99", typed=True)
    assert "can't find a ticket #99" in sent.last(LEAD).text


def test_a_reply_that_asks_how_it_is_going_stays_a_comment(sent):
    sent.text("how is it going?", reply_to=sent.receipt)
    assert any("how is it going?" in line["text"] for line in bot.history(sent.db, 1))


@pytest.mark.parametrize("typed", [False, True])
@pytest.mark.parametrize("words", ["How are my requests doing?", "how are my tickets going", "How's my ticket doing?", "any update on my requests?", "status of all my tickets"])
def test_asking_how_my_tickets_are_doing_gives_the_recap_or_today(sent, words, typed):
    says(sent, words, typed=typed)
    assert sent.last(LEAD).text.startswith("📊 Recap") and sent.row(2) is None
    says(sent, words, who=MEERA, typed=typed)
    assert "Start with:" in sent.last(MEERA).text or "Your tickets, Meera" in sent.last(MEERA).text


def test_asking_when_everything_was_finished_before_today_does_not_say_there_were_no_tickets(sent):
    store.set_status(sent.db, 1, "done", MEERA)
    sent.db.execute("UPDATE tickets SET done_at = '2026-01-05T10:00:00+05:30'")
    says(sent, "How are my requests doing?")
    assert sent.last(LEAD).text == "Nothing is open right now."


def test_details_without_a_number_go_into_the_ticket_that_waits(chat):
    draft_of(chat, priority=None, due_date=None)
    says(chat, "High priority, by Friday")
    assert corrected(chat) == ("Check pin 14", "High priority, by Friday") and chat.row(2) is None
    [card] = chat.bot.visible(LEAD)
    assert "Ticket K7-1" in card.text and "Send to Meera" in card.buttons
    says(chat, "Anand, write the report by Friday")  # this is work
    assert chat.row(2)["status"] == "draft" and corrected(chat)[0] is None


@pytest.mark.parametrize("words", ["For Garuda, high priority, by Friday", "High priority, by Friday, for Garuda.", "The program is Garuda", "Garuda project, by Friday", "GARUDA, high priority"])
def test_a_program_the_bot_never_heard_of_is_a_detail_too(chat, words):
    draft_of(chat, title="Write the ICD", project_code=None)
    draft_of(chat)
    says(chat, words)
    assert corrected(chat) == ("Write the ICD", words) and chat.row(3) is None


def test_the_program_finds_the_ticket_and_the_bot_asks_when_two_fit(chat):
    draft_of(chat, title="Check the ORION clock", project_code="ORION")
    draft_of(chat, title="Close timing")
    before, chat.ticket = chat.ticket, chat.ticket.model_copy(update={"title": "Check the ORION clock", "project_code": "ORION"})
    says(chat, "The Orion one is high priority")
    assert corrected(chat)[0] == "Check the ORION clock"
    chat.ticket = before
    draft_of(chat, title="Write the ICD", project_code=None)
    asked = len(chat.asked)
    says(chat, "Orion, by Friday")  # the ORION ticket, or the one without a program
    question = chat.last(LEAD)
    assert len(chat.asked) == asked and chat.row(4) is None and "Which ticket is this for?" in question.text
    assert list(question.buttons) == ["Add to ORION-1: Check the ORION clock", "Add to #3: Write the ICD", "Something else"]
    pick(chat, "Add to #3: Write the ICD", question, LEAD)
    assert corrected(chat) == ("Write the ICD", "Orion, by Friday") and question.message.message_id not in chat.bot.chats[LEAD]


@pytest.mark.parametrize("typed", [False, True])
def test_what_may_be_an_addition_or_new_work_is_asked_with_two_buttons(chat, typed):
    draft_of(chat)
    says(chat, "Meera, write the test report for K7-1", typed=typed)
    question = chat.last(LEAD)
    assert chat.row(2) is None and list(question.buttons) == ["Add to K7-1: Check pin 14", "➕ New ticket"]
    pick(chat, "➕ New ticket", question, LEAD)
    assert chat.row(2)["status"] == "draft"
    says(chat, "Meera, write the test report for K7-1", typed=typed)
    pick(chat, "Add to K7-1: Check pin 14", chat.last(LEAD), LEAD)
    assert corrected(chat) == ("Check pin 14", "Meera, write the test report for it") and chat.row(3) is None


@pytest.mark.parametrize(("words", "asks"), [
    ("Also check the power supply", True), ("Sorry, pin 40, not 14", True), ("Also, Anand writes the report", False), ("Anand, write the report", False), ("Write the report on the clock", False),
])  # fmt: skip
def test_only_words_that_go_on_about_the_last_ticket_are_asked_about(chat, words, asks):
    draft_of(chat)
    says(chat, words)
    assert (chat.row(2) is None) == asks and ("➕ New ticket" in chat.last(LEAD).buttons) == asks


def test_a_sent_ticket_can_be_changed_by_its_number_and_waits_for_save(sent):
    sent.ticket.priority = "P0"
    says(sent, "K7-1 is critical")
    card = sent.last(LEAD)
    assert "Changed, not saved yet" in card.text and list(card.buttons) == ["Save changes", "Edit more", "Discard"] and sent.row(2) is None
    assert sent.now().priority == "P1" and len(sent.to(MEERA)) == 1
    sent.tap("Save changes", card)
    assert sent.now().priority == "P0" and first_line(sent.last(MEERA)).startswith("✏️ Lead changed it")


@pytest.mark.parametrize(("words", "why"), [
    ("K7-9, high priority", "I can't find a ticket K7-9 of yours, so I changed nothing."), ("Ticket 9, by Friday", "I can't find a ticket #9 of yours"),
    ("ORION 1, by Friday", "I can't find a ticket ORION-1 of yours, so I changed nothing. Number 1 is K7-1: “Check pin 14”."),
    ("K7-1 and K7-2 are high priority", "more than one ticket"), ("High priority, by Friday", "There is no task in that, so I made no ticket."), ("The second one is for Meera", "Subtickets that are sent have their own numbers"),
])  # fmt: skip
def test_a_number_that_does_not_fit_changes_nothing_and_makes_no_ticket(sent, words, why):
    old = store.add_draft(sent.db, 1, "Check the clock", 0)  # so that ORION is a program we know
    store.update(sent.db, old, ticket=sent.ticket.model_copy(update={"project_code": "ORION"}).model_dump_json(), status="cancelled")
    asked = len(sent.asked)
    says(sent, words)
    assert why in sent.last(LEAD).text and len(sent.asked) == asked and sent.row(old + 1) is None and sent.row()["revision"] is None


def test_a_closed_ticket_is_not_changed_by_its_number(sent):
    store.set_status(sent.db, 1, "done", 2)
    says(sent, "K7-1, by Friday")
    assert "Ticket K7-1 is done, so I changed nothing." in sent.last(LEAD).text and sent.row()["revision"] is None and sent.row(2) is None


def test_new_ticket_and_a_status_still_mean_what_they_say(sent):
    says(sent, "New ticket, the same as K7-1 for the second board")
    assert sent.row(2)["status"] == "draft"
    says(sent, "K7-1 is done")
    assert sent.row()["status"] == "done"


@pytest.mark.parametrize("words", ["Send it", "K7-1", "Cancel K7-1"])
def test_words_for_a_button_bring_the_ticket_down_with_its_buttons(chat, words):
    draft_of(chat)
    note = says(chat, words)
    [card] = chat.bot.visible(LEAD)
    assert card.message.message_id > note.message_id and list(card.buttons) == ["Send to Meera", "Edit", "Cancel"] and chat.row()["status"] == "draft" and chat.row(2) is None


def test_an_engineer_can_only_change_their_own_by_number(sent):
    says(sent, "K7-1, by Friday", MEERA)
    assert sent.row()["revision"] is None and sent.row(2) is None
    says(sent, "New ticket, check the clock", MEERA)
    says(sent, "K7-2, by Friday", MEERA)
    assert corrected(sent)[1] == "By Friday" and sent.row(3) is None


def test_a_project_manager_changes_only_what_they_raised(office):
    office.voice()  # Lead's own ticket, sent
    office.tap("Send to Meera", office.last(LEAD))
    says(office, "K7-1, by Friday", MOHAN)
    assert office.row()["revision"] is None and ("isn't yours to change" in office.last(MOHAN).text or "can't find" in office.last(MOHAN).text)


def test_two_notes_in_a_row_are_taken_in_order(chat, monkeypatch):
    """The second is about the first, which is still being written when it comes."""
    notes, heard = [chat.note(LEAD), chat.note(LEAD)], [SPOKEN, "High priority, by Friday"]
    monkeypatch.setattr(bot.tk, "transcribe", lambda audio, words: (time.sleep(.05), (heard.pop(0), [], ""))[1])

    async def both():
        monkeypatch.setattr(bot, "MODELS", asyncio.Lock())
        await asyncio.gather(*(bot.on_voice(NS(effective_message=note, effective_user=NS(id=LEAD)), chat.context) for note in notes))

    asyncio.run(both())
    assert corrected(chat) == ("Check pin 14", "High priority, by Friday") and chat.row(2) is None


def test_four_people_speaking_at_once_each_get_their_own_ticket_in_turn(office, monkeypatch):
    said = {LEAD: "Check the clock", LATA: "Check the fan", MOHAN: "Check the filter", MEERA: "Check the relay"}
    office.db.execute("UPDATE people SET role = 'manager' WHERE telegram_id = ?", (MEERA,))
    working, order = [], []

    def works(result):
        """The graphics card, which must never get two at a time."""
        working.append(1)
        time.sleep(.03)
        assert len(working) == 1
        working.pop()
        return result

    def note(who):
        message = office.note(who)
        message.voice.get_file.return_value.download_to_memory = AsyncMock(side_effect=lambda out: out.write(said[who].encode()))
        return message

    def write(source, *_):
        order.append(source)
        return works(office.ticket.model_copy(update={"title": source, "details": ""}))

    monkeypatch.setattr(bot.tk, "transcribe", lambda audio, words: works((audio.read().decode(), [], "")))
    monkeypatch.setattr(bot.tk, "write_ticket", write)

    async def together():
        monkeypatch.setattr(bot, "MODELS", asyncio.Lock())
        await asyncio.gather(*(bot.on_voice(NS(effective_message=note(who), effective_user=NS(id=who)), office.context) for who in said))

    before = office.db.execute("SELECT max(id) FROM tickets").fetchone()[0] or 0
    asyncio.run(together())
    made = office.db.execute("SELECT source, telegram_id, ticket FROM tickets JOIN people ON people.id = requester_id WHERE tickets.id > ? ORDER BY tickets.id", (before,)).fetchall()
    assert [(row["telegram_id"], row["source"], json.loads(row["ticket"])["title"]) for row in made] == [(who, words, words) for who, words in said.items()]
    assert order == list(said.values())  # first come, first served
    for who, words in said.items():
        assert words in office.last(who).text and not any(other in text for other in said.values() if other != words for text in office.see(who))


# --- a change that is waiting to be saved -----------------------------------


def waiting_change(sent):
    sent.tap("Edit", sent.receipt)
    sent.ticket.priority = "P2"
    sent.text("Make it P2", sent.last(LEAD))


def test_news_shows_on_top_of_a_waiting_change_and_the_answer_is_not_taken_as_a_correction(sent):
    waiting_change(sent)
    sent.text("Which clock?", sent.ping, MEERA)
    card = sent.last(LEAD)
    assert first_line(card) == "💬 Meera: Which clock?" and "Save changes" in card.buttons
    asked = len(sent.asked)
    sent.text("100 MHz")
    assert len(sent.asked) == asked and first_line(sent.last(MEERA)) == "💬 Lead: 100 MHz"
    sent.text("and the green one", sent.last(LEAD))  # a reply to the card, which now shows the conversation
    assert len(sent.asked) == asked and "Save changes" in sent.last(LEAD).buttons
    sent.tap("Edit more", sent.last(LEAD))
    sent.text("Make it P3", sent.last(LEAD))
    assert len(sent.asked) == asked + 1 and first_line(sent.last(LEAD)).startswith("Ticket K7-1")


def test_a_finished_ticket_shows_as_finished_over_a_waiting_change(sent):
    waiting_change(sent)
    sent.tap("In progress", sent.ping, MEERA)
    sent.tap("Done", sent.ping, MEERA)
    assert first_line(sent.last(LEAD)) == "✅ Meera finished this"


def test_an_admin_who_lost_the_role_cannot_save_a_change_they_left_waiting(sent):
    sent.db.execute("UPDATE people SET telegram_id = 333, role = 'super' WHERE name = 'Anand'")
    store.assign(sent.db, 1, store.person(sent.db, 3), 1)
    sent.deliver()
    sent.text("Which clock?", sent.last(ANAND), ANAND)
    sent.tap("Edit", sent.last(LEAD))
    sent.ticket.owner = "Meera"
    sent.db.execute("UPDATE tickets SET revision = ?", (json.dumps({"said": "x", "by": 3, "ticket": sent.ticket.model_dump_json()}),))
    store.update(sent.db, 1)
    sent.deliver()
    card = sent.last(ANAND)
    old = NS(message=card.message, buttons=dict(card.buttons))
    sent.db.execute("UPDATE people SET role = '' WHERE name = 'Anand'")
    store.update(sent.db, 1)
    sent.deliver()
    sent.tap("Save changes", old, ANAND)
    assert "Save changes" not in card.buttons and sent.row()["owner_id"] == 3 and "already" in sent.toast


# --- when Telegram is slow or fails -----------------------------------------


def test_a_tap_on_a_card_that_is_still_being_sent_keeps_it(sent, monkeypatch):
    send = sent.bot.send_message

    async def tapped_first(to, *args, **options):
        message = await send(to, *args, **options)
        card = sent.bot.chats[to][message.message_id]
        query = NS(data=card.buttons["In progress"], from_user=NS(id=to), message=message, answer=AsyncMock())
        tap = asyncio.create_task(bot.on_button(NS(callback_query=query), sent.context))
        await asyncio.sleep(0.01)
        taps.append(tap)
        return message

    async def news():
        await bot.deliver(sent.context)
        await asyncio.gather(*taps)

    taps = []
    monkeypatch.setattr(sent.bot, "send_message", tapped_first)
    store.tell(sent.db, 2, 1, 1)
    asyncio.run(news())
    [card] = sent.bot.visible(MEERA)
    assert sent.row()["status"] == "in_progress" and "Done" in card.buttons


def test_a_card_that_could_not_be_removed_is_removed_later(sent, monkeypatch):
    delete, edit = sent.bot.delete_message, sent.bot.edit_message_text
    down = AsyncMock(side_effect=TimedOut())
    monkeypatch.setattr(sent.bot, "delete_message", down)
    monkeypatch.setattr(sent.bot, "edit_message_text", down)
    sent.text("Rev 3", sent.receipt)  # her new card arrives, the old one can't be touched
    sent.db.execute("UPDATE people SET telegram_id = 333 WHERE name = 'Anand'")
    store.assign(sent.db, 1, store.person(sent.db, 3), 1)  # and the ticket moves away from her
    sent.deliver()
    assert store.card(sent.db, 1, 2)
    monkeypatch.setattr(sent.bot, "delete_message", delete)
    monkeypatch.setattr(sent.bot, "edit_message_text", edit)
    sent.deliver()
    [moved] = sent.bot.visible(MEERA)
    assert "moved to Anand" in moved.text and store.card(sent.db, 1, 2) is None


def test_send_is_answered_before_the_rest_of_the_queue_goes_out(chat):
    chat.voice()
    for n in range(5):
        store.tell(chat.db, 2, None, 1, f"news {n}")
    card = chat.last(LEAD)
    query = NS(data=card.buttons["Send to Meera"], from_user=NS(id=LEAD), message=card.message)
    query.answer = AsyncMock(side_effect=lambda *_, **__: before.extend(chat.to(MEERA)))
    before = []
    asyncio.run(bot.on_button(NS(callback_query=query), chat.context))
    assert len(before) == 1 and "New from Lead" in before[0] and len(chat.to(MEERA)) == 6


def test_a_draft_written_while_the_bot_was_blocked_shows_after_start(chat, monkeypatch):
    def block_meanwhile(*_):
        chat.blocked.add(LEAD)
        return chat.ticket.model_copy()

    monkeypatch.setattr(bot.tk, "write_ticket", block_meanwhile)
    chat.voice()
    chat.blocked.clear()
    asyncio.run(bot.start(NS(effective_user=NS(id=LEAD)), chat.context))
    assert "Send to Meera" in chat.bot.visible(LEAD)[0].buttons


def test_someone_who_lost_the_admin_role_loses_the_cards_they_may_no_longer_see(sent):
    sent.db.execute("UPDATE people SET telegram_id = 333, role = 'super' WHERE name = 'Anand'")
    store.tell(sent.db, 3, 1, 1)
    sent.deliver()
    assert sent.see(ANAND)
    store.change_person(sent.db, 3, "Anand", "", "", "")
    sent.deliver()
    assert sent.see(ANAND) == []


def test_nobody_is_messaged_about_what_they_did_themselves(sent):
    sent.db.execute("UPDATE people SET telegram_id = 333, role = 'super' WHERE name = 'Anand'")
    store.comment(sent.db, 1, "My own words", 3)  # joins in on the dashboard, with no card
    sent.deliver()
    assert sent.to(ANAND) == []


def test_a_change_that_was_being_written_at_a_restart_gets_its_buttons_back(chat, monkeypatch):
    chat.voice()

    def stop(*_):
        raise KeyboardInterrupt

    monkeypatch.setattr(bot.tk, "write_ticket", stop)
    with pytest.raises(KeyboardInterrupt):
        chat.voice(reply_to=chat.last(LEAD))
    assert chat.last(LEAD).buttons == {}
    asyncio.run(bot.recover(chat.context, bot.unshown_drafts(chat.db)))
    chat.deliver()
    assert "Send to Meera" in chat.last(LEAD).buttons


# --- typed without Reply ----------------------------------------------------


def test_a_comment_typed_without_reply_stays_in_the_chat(sent):
    sent.text("Which revision?", sent.ping, MEERA)
    message = sent.text("Rev 3")
    assert message.message_id in sent.bot.chats[LEAD] and sent.bot.chats[LEAD][message.message_id].reactions == ["👍"]



# --- after it was sent ------------------------------------------------------


def test_progress_buttons_update_the_ticket_and_tell_the_requester(sent):
    sent.tap("In progress", sent.ping, MEERA)
    assert sent.row()["status"] == "in_progress" and sent.row()["started_at"] and sent.toast == "Marked in progress."
    assert sent.bot.visible(MEERA) == [sent.ping] and len(sent.to(MEERA)) == 1
    assert list(sent.ping.buttons) == GOING
    store.set_status(sent.db, 1, "blocked", 2, "Waiting for the cal table")  # on the dashboard
    sent.deliver()
    assert first_line(sent.last(LEAD)) == "⛔ Meera is blocked: Waiting for the cal table" and len(sent.bot.visible(LEAD)) == 1
    assert list(sent.ping.buttons) == ["To do", "In progress", "● Blocked", "Done"]
    sent.tap("In progress", sent.ping, MEERA)
    sent.tap("Done", sent.ping, MEERA)
    assert (sent.row()["status"], sent.row()["blocked_reason"]) == ("done", None)
    assert first_line(sent.last(LEAD)) == "✅ Meera finished this"


def test_someone_who_raised_and_owns_a_ticket_gets_both_sets_of_buttons(chat):
    chat.ticket.owner = "Lead"
    chat.voice()
    chat.tap("Send to Lead", chat.last(LEAD))
    assert list(chat.last(LEAD).buttons) == [*STEPS, "Edit"] and len(chat.sent) == 1


def test_the_number_in_a_card_leads_to_the_ticket_when_the_dashboard_has_a_safe_address(sent, monkeypatch):
    row = lambda name: store.match(store.people(sent.db), name)
    card = lambda: bot.card_for(sent.context, 1, row("Meera"))[0]
    assert "<a " not in card()
    monkeypatch.setenv("DASHBOARD_URL", "https://board.test")
    assert '<b><a href="https://board.test/?ticket=1">Ticket K7-1</a>: Check pin 14</b>' in card()
    asyncio.run(bot.show(sent.context, row("Meera"), 1))
    assert "Ticket K7-1: Check pin 14" in sent.ping.text


def test_what_an_employee_says_is_never_deleted(sent):
    said = sent.voice(who=MEERA, reply_to=sent.ping)
    sent.tap("Edit", sent.receipt)
    sent.ticket.title = "Check pin 40"
    spoken = sent.voice(reply_to=sent.last(LEAD))
    sent.tap("Save changes", sent.last(LEAD))
    assert spoken.message_id not in sent.bot.chats[LEAD] and said.message_id in sent.bot.chats[MEERA]


def test_only_the_owner_can_change_progress(sent):
    sent.tap("In progress", sent.ping, LEAD)
    assert sent.row()["status"] == "assigned"


def test_replies_go_back_and_forth_also_on_old_messages(sent):
    sent.text("Which revision of the board?", sent.ping, MEERA)
    assert first_line(sent.last(LEAD)) == "💬 Meera: Which revision of the board?"
    asyncio.run(sent.bot.send_message(LEAD, "Meera on ticket #1 (Check pin 14): Which revision of the board?"))
    sent.text("Rev 3", sent.last(LEAD))
    assert first_line(sent.last(MEERA)) == "💬 Lead: Rev 3"
    assert sent.row(2) is None and "Check pin 14" == sent.now().title


@pytest.mark.parametrize("ours", ["Ticket #1: What changed?", "Ticket K7-1: Is it J-2?", "Ticket GROUND RADAR-1: What changed?", "Heard, for ticket MK-2-1:\nPin 3"])
def test_a_reply_finds_its_ticket_by_the_number_in_our_message(sent, ours):
    asyncio.run(sent.bot.send_message(MEERA, ours))
    sent.text("Rev 3", sent.last(MEERA), MEERA)
    assert first_line(sent.last(LEAD)) == "💬 Meera: Rev 3"


def test_a_card_that_mentions_another_ticket_is_answered_about_its_own(sent):
    sent.voice()
    sent.tap("Send to Meera", sent.last(LEAD))
    sent.text("Same as ticket #2", sent.ping, MEERA)
    sent.text("Yes", sent.last(LEAD))
    assert sent.db.execute("SELECT DISTINCT ticket_id FROM history WHERE kind = 'comment'").fetchall()[0][0] == 1
    assert sent.db.execute("SELECT count(*) FROM history WHERE kind = 'comment' AND ticket_id = 2").fetchone()[0] == 0


def test_sent_ticket_changes_only_after_save_and_the_owner_is_told(sent):
    sent.tap("Edit", sent.receipt)
    sent.ticket.title, sent.ticket.details = "Check pin 40", "Check pin 40 on the K7 board."
    sent.heard = "Pin 40, not 14"
    sent.voice(reply_to=sent.last(LEAD))
    [card] = sent.bot.visible(LEAD)
    assert list(card.buttons) == ["Save changes", "Edit more", "Discard"] and "Title: Check pin 14 → Check pin 40" in card.text
    assert sent.now().title == "Check pin 14" and len(sent.to(MEERA)) == 1 and "Check pin 14" in sent.ping.text
    sent.tap("Save changes", card)
    assert sent.now().title == "Check pin 40" and sent.row()["revision"] is None and sent.toast == "Saved"
    assert first_line(sent.last(MEERA)).startswith("✏️ Lead changed it") and "pin 40" in sent.last(MEERA).text
    assert sent.bot.visible(LEAD) == [card] and "Edit" in card.buttons and len(sent.bot.visible(MEERA)) == 1


def test_sent_ticket_moved_to_someone_else_tells_both(sent):
    sent.db.execute("UPDATE people SET telegram_id = 333 WHERE name = 'Anand'")
    sent.tap("Edit", sent.receipt)
    sent.ticket.owner = "Anand"
    sent.text("Give it to Anand", sent.last(LEAD))
    sent.tap("Save changes", sent.receipt)
    [gone] = sent.bot.visible(MEERA)  # her card is removed
    assert "You don't need to do it" in gone.text and gone.buttons == {}
    assert "New from Lead" in sent.last(ANAND).text


def test_someone_who_may_no_longer_see_a_ticket_loses_its_card_and_hears_no_more(sent):
    sent.db.execute("UPDATE people SET telegram_id = 333 WHERE name = 'Anand'")
    store.assign(sent.db, 1, store.match(store.people(sent.db), "Anand"), 1)
    sent.deliver()
    store.comment(sent.db, 1, "Secret", 1)
    store.set_card(sent.db, 1, 2, message_id=sent.bot.put(MEERA).message_id)  # even if a card was left behind
    store.update(sent.db, 1)
    sent.deliver()
    sent.text("Let me see", sent.ping, MEERA)
    assert "Secret" not in " ".join(sent.to(MEERA)) and store.card(sent.db, 1, 2) is None
    assert not any("Check pin" in text for text in sent.see(MEERA) if "moved to" not in text)


def test_discarded_change_leaves_the_ticket_alone(sent):
    sent.tap("Edit", sent.receipt)
    sent.ticket.title = "Check pin 40"
    sent.text("Pin 40", sent.last(LEAD))
    sent.tap("Discard", sent.receipt)
    assert sent.now().title == "Check pin 14" and sent.row()["status"] == "assigned" and len(sent.to(MEERA)) == 1
    assert "Check pin 14" in sent.receipt.text and sent.bot.visible(LEAD) == [sent.receipt]


def test_the_owner_is_told_when_a_ticket_is_cancelled_on_the_dashboard(sent):
    old = NS(message=sent.ping.message, buttons=dict(sent.ping.buttons))
    store.set_status(sent.db, 1, "cancelled", 1)
    sent.deliver()
    assert sent.row()["status"] == "cancelled" and first_line(sent.last(MEERA)) == "🗑 Lead deleted this"
    assert len(sent.see(LEAD)) == 1 == len(sent.see(MEERA))
    sent.tap("In progress", old, MEERA)
    assert sent.row()["status"] == "cancelled"


@pytest.mark.parametrize("typed", [False, True])
def test_whoever_raised_a_ticket_deletes_it_by_its_number_after_one_question(sent, typed):
    says(sent, "Please delete K7-1, it was a mistake", typed=typed)
    question = sent.last(LEAD)
    assert "Delete K7-1, “Check pin 14”? Meera will be told." in question.text and sent.row()["status"] == "assigned"
    sent.tap("Delete", question)
    assert sent.row()["status"] == "cancelled" and sent.toast == "K7-1 is deleted."
    assert first_line(sent.last(MEERA)) == "🗑 Lead deleted this" and not sent.last(MEERA).buttons
    assert question not in sent.bot.visible(LEAD)


def test_a_ticket_that_comes_back_says_so_in_telegram(sent):
    store.set_status(sent.db, 1, "cancelled", 1), store.set_status(sent.db, 1, "assigned", 1)
    sent.deliver()
    assert first_line(sent.last(MEERA)) == "↩️ Lead brought it back" and "In progress" in sent.last(MEERA).buttons


def test_a_ticket_is_kept_when_they_think_better_of_it(sent):
    says(sent, "Cancel K7-1", typed=True)
    question = sent.last(LEAD)
    sent.tap("Keep it", question)
    assert sent.row()["status"] == "assigned" and question not in sent.bot.visible(LEAD)


def test_replying_delete_it_to_a_ticket_asks_too(sent):
    sent.text("Delete this ticket", sent.receipt)
    assert "Delete K7-1" in sent.last(LEAD).text and sent.row()["status"] == "assigned" and not sent.db.execute("SELECT 1 FROM history WHERE kind = 'comment'").fetchone()


def test_only_whoever_may_change_a_ticket_can_delete_it(sent):
    says(sent, "Delete K7-1", MEERA, typed=True)
    assert "isn't yours to delete" in sent.last(MEERA).text and "Delete" not in sent.last(MEERA).buttons
    says(sent, "Delete K7-1", typed=True)
    question = sent.last(LEAD)
    sent.db.execute("UPDATE people SET role = '' WHERE id = 1"), store.update(sent.db, 1, requester_id=2)
    sent.tap("Delete", question)
    assert sent.row()["status"] == "assigned"


def test_file_sent_as_a_reply_is_kept_with_the_ticket(sent, tmp_path):
    async def download(into):
        into.write(b"scope picture")

    document = NS(file_name="../scope?.png", file_size=13, get_file=AsyncMock(return_value=NS(download_to_memory=download)))
    message = sent.bot.put(MEERA, document=document, photo=[], voice=None, audio=None, caption="Pin 14 is flat", reply_to_message=sent.ping.message)
    asyncio.run(bot.on_file(NS(effective_message=message, effective_user=NS(id=MEERA)), sent.context))
    assert (tmp_path / "files" / "1").read_bytes() == b"scope picture"
    assert first_line(sent.last(LEAD)) == "💬 Meera: Pin 14 is flat" and "Meera added a file" in sent.last(LEAD).text
    assert sent.bot.chats[MEERA][message.message_id].reactions == ["👍"] and len(sent.bot.visible(MEERA)) == 1
    assert "/" not in sent.db.execute("SELECT name FROM files").fetchone()[0]


# --- buttons on messages from before ----------------------------------------


def old_message(chat, who, text, buttons):
    """What the earlier bot left in a chat, older than any card."""
    markup = bot.keyboard(*[[button] for button in buttons])
    asyncio.run(chat.bot.send_message(who, text, reply_markup=markup))
    entry = chat.last(who)
    del chat.bot.chats[who][entry.message.message_id]
    entry.message.message_id = -next(chat.bot.ids)
    chat.bot.chats[who][entry.message.message_id] = entry
    return entry


def test_old_buttons_turn_their_message_into_the_card(sent):
    for person in (1, 2):
        store.drop_card(sent.db, 1, person)
    sent.bot.chats[LEAD].clear()
    sent.bot.chats[MEERA].clear()
    ping = old_message(sent, MEERA, "🔔 New ticket from Lead\n\nTicket #1: Check pin 14", [("Start", "start:1")])
    sent.tap("Start", ping, MEERA)
    assert sent.row()["status"] == "in_progress" and sent.bot.visible(MEERA) == [ping] and "Done" in ping.buttons


@pytest.mark.parametrize("name, data", [("Start", "start:1"), ("Done", "done:1")])
def test_an_old_owner_button_still_works_beside_the_card(sent, name, data):
    old = old_message(sent, MEERA, "Ticket #1: Check pin 14", [(name, data)])
    sent.tap(name, old, MEERA)
    assert old.message.message_id not in sent.bot.chats[MEERA] and sent.ping.message.message_id in sent.bot.chats[MEERA]
    assert sent.row()["status"] == bot.WORK_STATUS[data.split(":")[0]]


def test_an_old_edit_button_still_works_beside_the_card(sent):
    old = old_message(sent, LEAD, "Ticket #1 sent to Meera.", [("Edit", "change:1")])
    sent.tap("Edit", old)
    assert old.message.message_id not in sent.bot.chats[LEAD] and "What should change?" in sent.last(LEAD).text


@pytest.mark.parametrize("data", ["blocked:1", "assign:1", "split:1", "withdraw:1", "drop:1", "keep:1", "open:0", "who:1", "pick:1:2", "day:blocked:1"])
def test_a_button_that_was_taken_away_says_where_to_go(sent, data):
    handlers = []
    bot.listen_to(NS(add_handler=lambda handler, group=0: handlers.append(handler), add_error_handler=lambda handler: None))
    taken = next(h for h in handlers if isinstance(h, bot.CallbackQueryHandler) and (h.pattern is None or h.pattern.match(data)))
    query = NS(data=data, from_user=NS(id=MEERA), answer=AsyncMock())
    asyncio.run(taken.callback(NS(callback_query=query), sent.context))
    assert "/dashboard" in query.answer.await_args.args[0] and sent.row()["status"] == "assigned"


def test_an_old_name_button_still_gives_the_ticket(chat):
    chat.ticket.owner = None
    chat.voice()
    chat.tap("Confirm", chat.last(LEAD))
    old = old_message(chat, LEAD, "Ticket #1: Who should do this?", [("Meera (0 open)", "give:1:2")])
    chat.tap("Meera (0 open)", old)
    assert chat.row()["owner_id"] == 2 and len(chat.see(LEAD)) == 1 == len(chat.see(MEERA))


# --- who may do what --------------------------------------------------------


def test_an_employee_cannot_touch_someone_elses_ticket(sent):
    sent.db.execute("UPDATE people SET telegram_id = 333 WHERE name = 'Anand'")
    for button in sent.ping.buttons:
        sent.tap(button, sent.ping, ANAND)
    for button in sent.receipt.buttons:
        sent.tap(button, sent.receipt, ANAND)
    sent.tap("x", old_message(sent, MEERA, "Ticket #1", [("x", "change:1")]), MEERA)  # the owner may not edit it either
    sent.text("Let me see", sent.ping, ANAND)
    assert sent.row()["status"] == "assigned" and sent.row()["revision"] is None
    assert "Check pin" not in " ".join(sent.to(ANAND)) and "Let me see" not in " ".join(sent.to(LEAD) + sent.to(MEERA))


def test_nobody_can_edit_another_persons_draft(chat):
    chat.db.execute("UPDATE people SET role = 'super' WHERE name = 'Meera'")
    chat.voice()
    card = chat.last(LEAD)
    chat.text("Pin 40", card, MEERA)
    chat.tap("Send to Meera", card, MEERA)
    assert chat.row()["source"] == SPOKEN and chat.row()["status"] == "draft"


def test_person_who_has_not_joined_gets_waiting_tickets_on_joining(chat):
    chat.ticket.owner = "Anand"
    chat.voice()
    card = chat.last(LEAD)
    chat.tap("Send to Anand", card)
    assert "hasn't joined" in chat.toast and "Forward them this link:" in card.text
    link = card.text.split("Forward them this link:\n")[1].split("\n")[0]
    assert link.startswith("https://t.me/test_bot?start=")
    code = f"/start {link.split('=')[1]}"
    chat.knock(code, ANAND)
    assert "you're connected" in chat.to(ANAND)[0] and "Ticket K7-1" in chat.to(ANAND)[1] and len(chat.to(ANAND)) == 2
    assert "joined" not in card.text
    chat.knock(code, STRANGER)  # the link works once
    assert store.by_telegram(chat.db, STRANGER) is None


def test_stranger_waits_for_an_admin_and_gets_in_only_when_approved(chat):
    chat.knock("hello")
    assert "not registered" in chat.to(STRANGER)[-1]
    chat.knock("/start")
    chat.knock("/start")
    assert [t for t in chat.to(LEAD) if "“Asha R” (username asha) wants to use the bot" in t] and len(chat.to(LEAD)) == 1  # told once
    assert store.by_telegram(chat.db, STRANGER) is None
    store.approve(chat.db, STRANGER, store.add_person(chat.db, "Asha R"))
    chat.deliver()
    assert "You're in, Asha R" in chat.to(STRANGER)[-1] and store.by_telegram(chat.db, STRANGER)["role"] == ""


@pytest.mark.parametrize("address, kind", [("https://board.test", "web_app"), ("http://10.0.0.5:8000", "default")])
def test_the_dashboard_button_is_there_once_the_address_is_safe(chat, monkeypatch, address, kind):
    monkeypatch.setenv("DASHBOARD_URL", address)
    for name in ("background", "pulse", "recover"):
        monkeypatch.setattr(bot, name, AsyncMock())
    telegram = NS(username="test_bot", bot=NS(has_main_web_app=True), set_my_commands=AsyncMock(), set_chat_menu_button=AsyncMock())
    monkeypatch.setitem(bot.web.app.state._state, "bot", None)
    monkeypatch.setitem(bot.web.app.state._state, "in_telegram", False)
    chat.db.execute("UPDATE people SET telegram_id = id")
    asyncio.run(bot.after_connect(NS(bot=telegram, bot_data={"db": chat.db})))
    button = telegram.set_chat_menu_button.await_args.kwargs["menu_button"]
    assert button.type == kind and (kind == "default" or button.web_app.url == "https://board.test/telegram")
    assert bot.web.ticket_page(7) == ("https://t.me/test_bot?startapp=7" if kind == "web_app" else None)


def test_a_second_copy_of_the_bot_refuses_to_start(monkeypatch):
    with socket.create_server(("127.0.0.1", 0)) as first:
        monkeypatch.setattr(bot.web, "PORT", first.getsockname()[1])
        with pytest.raises(SystemExit, match="already running"):
            bot.main()


# --- when Telegram fails ----------------------------------------------------


def test_a_connection_that_fails_is_tried_again():
    async def answer(reader, writer):
        calls.append(1)
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        writer.close()

    async def ask():
        spare = socket.create_server(("127.0.0.1", 0))
        port = spare.getsockname()[1]
        spare.close()
        telegram = bot.to_telegram()
        reply = asyncio.create_task(telegram.do_request(f"http://127.0.0.1:{port}/", "GET"))
        await asyncio.sleep(0.2)  # nothing listens yet, so the first tries fail
        assert not reply.done()
        async with await asyncio.start_server(answer, "127.0.0.1", port):
            return await reply

    calls = []
    assert asyncio.run(ask()) == (200, b"ok") and len(calls) == 1  # and it arrived once


def test_requester_is_told_when_the_owner_blocked_the_bot(chat):
    chat.blocked.add(MEERA)
    chat.voice()
    chat.tap("Send to Meera", chat.last(LEAD))
    assert "tell them yourself" in chat.toast and "tell them yourself" in chat.last(LEAD).text


def test_ticket_comes_again_once_the_owner_unblocks_the_bot(chat):
    chat.blocked.add(MEERA)
    chat.voice()
    chat.tap("Send to Meera", chat.last(LEAD))
    chat.blocked.clear()
    for _ in range(2):
        asyncio.run(bot.start(NS(effective_user=NS(id=MEERA)), chat.context))
    assert len([text for text in chat.to(MEERA) if "New from Lead" in text]) == 1
    assert "blocked the bot" not in chat.last(LEAD).text


def test_messages_go_out_without_a_people_file(sent, monkeypatch, tmp_path):
    monkeypatch.setattr(store, "PEOPLE_FILE", tmp_path / "missing.csv")
    monkeypatch.setattr(bot, "CHECK_SECONDS", 0.01)
    store.comment(sent.db, 1, "Any news?", 1)
    with pytest.raises(TimeoutError):
        asyncio.run(asyncio.wait_for(bot.background(sent.context), 0.3))
    assert "Any news?" in sent.last(MEERA).text


def test_failed_typing_indicator_or_reaction_does_not_lose_the_message(chat, monkeypatch):
    chat.bot.send_chat_action.side_effect = TimedOut()
    monkeypatch.setattr(chat.bot, "set_message_reaction", AsyncMock(side_effect=TimedOut()))
    chat.voice()
    assert chat.last(LEAD).text.startswith("Ticket K7-1")


def test_ticket_still_goes_out_when_telegram_refuses_the_delete(chat):
    note = chat.voice()
    chat.bot.old.add(note.message_id)
    chat.tap("Send to Meera", chat.last(LEAD))
    assert chat.row()["status"] == "assigned" and "please delete it yourself" in chat.toast


def test_a_voice_note_that_cannot_be_fetched_at_first_still_becomes_a_ticket(chat, monkeypatch):
    waited = AsyncMock()
    monkeypatch.setattr(bot.asyncio, "sleep", waited)
    note = chat.note(LEAD)
    note.voice.get_file.side_effect = [TimedOut(), TimedOut(), note.voice.get_file.return_value]
    asyncio.run(bot.on_voice(NS(effective_message=note, effective_user=NS(id=LEAD)), chat.context))
    assert waited.await_count == 2 and chat.last(LEAD).text.startswith("Ticket K7-1: Check pin 14")


def test_a_file_telegram_will_never_hand_over_is_not_asked_for_again(chat):
    note = chat.note(LEAD)
    note.voice.get_file.side_effect = BadRequest("File is too big")
    with pytest.raises(BadRequest):
        asyncio.run(bot.on_voice(NS(effective_message=note, effective_user=NS(id=LEAD)), chat.context))
    assert note.voice.get_file.await_count == 1


@pytest.mark.parametrize("back", ["while writing", "after writing"])
def test_a_draft_is_shown_once_telegram_is_back(chat, monkeypatch, back):
    def write(*_):
        if back == "while writing":
            chat.offline.clear()
        return chat.ticket.model_copy()

    monkeypatch.setattr(bot.tk, "write_ticket", write)
    chat.offline.add(LEAD)
    chat.voice()
    chat.offline.clear()
    chat.deliver()
    chat.deliver()
    [card] = chat.bot.visible(LEAD)
    assert card.text.startswith("Ticket K7-1: Check pin 14") and list(card.buttons) == ["Send to Meera", "Edit", "Cancel"]


def test_a_spoken_change_is_kept_when_telegram_drops_out(chat):
    chat.voice()
    card = chat.last(LEAD)
    chat.tap("Edit", card)
    question = chat.last(LEAD)
    chat.ticket = chat.ticket.model_copy(update={"title": "Check pin 40"})
    chat.offline.add(LEAD)
    chat.voice(reply_to=question)
    chat.offline.clear()
    chat.deliver()
    assert chat.now().title == "Check pin 40" and any(text.startswith("Ticket K7-1: Check pin 40") for text in chat.see(LEAD))


def test_ticket_waits_for_the_network_and_arrives_once(chat):
    chat.voice()
    chat.offline.add(MEERA)
    chat.tap("Send to Meera", chat.last(LEAD))
    assert "keep trying" in chat.toast and chat.to(MEERA) == []
    chat.offline.clear()
    chat.deliver()
    chat.deliver()
    assert len(chat.to(MEERA)) == 1 and "New from Lead" in chat.to(MEERA)[0]
    assert first_line(chat.last(LEAD)) == "➡️ You sent it to Meera"


def test_ticket_is_assigned_even_if_the_lead_loses_the_connection_after_tapping(chat):
    chat.voice()
    card = chat.last(LEAD)
    chat.offline.add(LEAD)
    chat.tap("Send to Meera", card)
    assert chat.row()["status"] == "assigned" and len(chat.to(MEERA)) == 1
    chat.offline.clear()
    chat.deliver()
    assert first_line(card) == "➡️ You sent it to Meera"


def test_a_tap_counts_even_if_telegram_drops_the_answer(sent):
    query = NS(data=sent.ping.buttons["In progress"], from_user=NS(id=MEERA), message=sent.ping.message, answer=AsyncMock(side_effect=TimedOut()))
    asyncio.run(bot.on_button(NS(callback_query=query), sent.context))
    assert sent.row()["status"] == "in_progress"


# --- roles and subtickets ---------------------------------------------------

HEMA, MOHAN, LATA = 444, 555, 666


@pytest.fixture
def office(chat):
    """Mohan, a project manager, sends work to Hema, the head of the department, who gives it to Lata, another admin."""
    for name, role, telegram_id in (("Hema", "super", HEMA), ("Mohan", "manager", MOHAN), ("Lata", "super", LATA)):
        store.add_person(chat.db, name, role)
        chat.db.execute("UPDATE people SET telegram_id = ?, invite_code = NULL WHERE name = ?", (telegram_id, name))
    chat.db.execute("UPDATE people SET reports_to = (SELECT id FROM people WHERE name = 'Hema') WHERE name = 'Mohan'")
    chat.db.commit()
    return chat


@pytest.fixture
def with_lead(office):
    """Lata has Mohan's ticket #1."""
    office.voice(who=MOHAN)
    office.tap("Send to Hema", office.last(MOHAN), MOHAN)
    give(office, HEMA, "Lata")
    return office


def give(chat, who, name):
    """Hand a ticket on in the chat: Edit, say the name, save."""
    before = chat.ticket.owner
    chat.tap("Edit", chat.last(who), who)
    chat.ticket.owner = name
    chat.text(f"Give it to {name}", chat.last(who), who)
    chat.tap("Save changes", chat.last(who), who)
    chat.ticket.owner = before


def owner(chat, ticket_id=1):
    return store.name(chat.db, chat.row(ticket_id)["owner_id"])


def test_a_managers_voice_note_goes_to_whom_they_report_to_with_the_named_engineer_as_a_suggestion(office):
    office.voice(who=MOHAN)
    card = office.last(MOHAN)
    assert list(card.buttons) == ["Send to Hema", "Edit", "Cancel"]
    assert "It goes to Hema, who will see that you suggested Meera." in card.text and "⚠️" not in card.text
    office.tap("Send to Hema", card, MOHAN)
    assert owner(office) == "Hema" and office.to(MEERA) == office.to(LEAD) == []
    assert "Suggested person: Meera" in office.last(HEMA).text
    assert list(office.last(HEMA).buttons) == [*STEPS, "Edit"]


def test_only_an_admin_sees_a_join_link(office):
    """Whoever opens it becomes that person. A project manager could make themselves the head of the department with it."""
    office.db.execute("UPDATE people SET telegram_id = NULL, invite_code = 'secret' WHERE name IN ('Hema')")
    office.voice(who=MOHAN)
    office.tap("Send to Hema", office.last(MOHAN), MOHAN)
    said = office.toast + "".join(office.to(MOHAN)) + office.last(MOHAN).text
    assert "Hema hasn't joined yet" in said and "secret" not in said and "t.me/" not in said and "Forward" not in said


@pytest.mark.parametrize("named, noted", [(None, False), ("Hema", False), ("Suresh", True)])
def test_only_a_different_name_is_noted_as_a_suggestion(office, named, noted):
    office.ticket.owner = named
    office.voice(who=MOHAN)
    office.tap("Send to Hema", office.last(MOHAN), MOHAN)
    assert owner(office) == "Hema" and ("Suggested person: Suresh" in office.last(HEMA).text) == noted


def test_a_manager_cannot_take_the_ticket_to_someone_else_by_voice(with_lead):
    with_lead.tap("Edit", with_lead.last(MOHAN), MOHAN)
    with_lead.ticket.owner, with_lead.ticket.priority = "Meera", "P2"
    with_lead.voice(who=MOHAN, reply_to=with_lead.last(MOHAN))
    assert "You can't give tickets to Meera. It stays with the same person." in with_lead.last(MOHAN).text
    with_lead.tap("Save changes", with_lead.last(MOHAN), MOHAN)
    assert owner(with_lead) == "Lata" and with_lead.now().priority == "P2"


def test_a_manager_names_the_admin_it_goes_to(office):
    office.ticket.owner = "Lata"
    office.voice(who=MOHAN)
    card = office.last(MOHAN)
    assert list(card.buttons) == ["Send to Lata", "Edit", "Cancel"] and "suggested" not in card.text
    office.tap("Send to Lata", card, MOHAN)
    assert owner(office) == "Lata" and office.to(HEMA) == []


def test_a_manager_chooses_an_admin_when_they_report_to_nobody(office):
    office.db.execute("UPDATE people SET reports_to = NULL")
    office.db.commit()
    office.voice(who=MOHAN)
    office.tap("Confirm", office.last(MOHAN), MOHAN)
    card = office.last(MOHAN)
    assert {"Hema", "Lata", "Lead"} <= {name.split(" (")[0] for name in card.buttons} and not {"Meera", "Anand"} & {name.split(" (")[0] for name in card.buttons}
    office.tap(next(name for name in card.buttons if name.startswith("Lata")), card, MOHAN)
    assert owner(office) == "Lata"


def test_an_admin_passes_a_ticket_on_and_still_has_it_in_sight(with_lead):
    give(with_lead, LATA, "Meera")
    card = with_lead.last(LATA)
    assert owner(with_lead) == "Meera" and first_line(with_lead.last(MEERA)) == "🔔 New from Lata: P1 High"
    assert with_lead.bot.visible(LATA) == [card] and card.buttons == {} and "Meera" in card.text
    assert list(with_lead.last(MEERA).buttons) == STEPS


def split(chat):
    """Lata splits her ticket on the dashboard. Returns her card about the main ticket."""
    main, lata = chat.last(LATA), store.by_telegram(chat.db, LATA)["id"]
    part = store.add_draft(chat.db, lata, "Lint the RTL", 0, 1)
    store.update(chat.db, part, ticket=chat.ticket.model_copy(update={"title": "Lint the RTL", "project_code": None}).model_dump_json())
    store.confirm(chat.db, part)
    store.assign(chat.db, part, store.by_telegram(chat.db, MEERA), lata)
    chat.deliver()
    return main


def test_an_admin_splits_a_ticket_and_the_last_part_closes_it(with_lead):
    main = split(with_lead)
    assert list(main.buttons) == ["● To do", "In progress", "Blocked", "Edit"]
    assert "▱ 0 of 1 subtickets done" in main.text and "Done" not in main.buttons
    engineer = with_lead.last(MEERA)
    assert "-1" not in engineer.text and "part of" not in engineer.text and "Ticket K7-2: Lint the RTL" in engineer.text  # the program came from the main ticket
    with_lead.tap("In progress", engineer, MEERA)
    assert with_lead.row()["status"] == "in_progress" and "In progress" in main.text and list(main.buttons) == ["To do", "● In progress", "Blocked", "Edit"]  # no Done yet
    with_lead.tap("x", NS(message=main.message, buttons={"x": "done:1"}), LATA)  # a button from before the split
    assert with_lead.row()["status"] == "in_progress" and "0 of 1 done" in with_lead.toast
    with_lead.tap("Done", engineer, MEERA)
    assert with_lead.row()["status"] == "done"
    assert first_line(with_lead.last(LATA)) == first_line(with_lead.last(MOHAN)) == "✅ Every subticket is done, and so is this"
    with_lead.tap("Not done yet", with_lead.last(LATA), LATA)
    assert with_lead.row()["status"] == "in_progress" and first_line(with_lead.last(MOHAN)) == "▶️ Lata reopened this"


def test_each_finished_subticket_says_what_is_left_and_the_head_can_close_it(with_lead):
    split(with_lead), split(with_lead)
    anand = with_lead.db.execute("SELECT id FROM people WHERE name = 'Anand'").fetchone()["id"]  # an engineer who may still be at work on the main ticket, so it doesn't close itself
    store.update(with_lead.db, 1, requester_id=store.by_telegram(with_lead.db, LEAD)["id"], owner_id=anand)
    heard = len(with_lead.to(LEAD))
    with_lead.tap("In progress", with_lead.bot.visible(MEERA)[0], MEERA), with_lead.tap("Done", with_lead.bot.visible(MEERA)[0], MEERA)
    ping = with_lead.last(LATA)
    assert first_line(ping) == "✅ Meera finished subticket K7-2" and "Done" not in ping.buttons
    assert "▰▱ 1 of 2 subtickets done\n✅ Done: K7-2 Lint the RTL (Meera)\n▫️ To do: K7-3 Lint the RTL (Meera)" in ping.text
    assert len(with_lead.to(LEAD)) == heard, "whoever raised it hears at the end"
    last = store.by_telegram(with_lead.db, MEERA)["id"]
    store.set_status(with_lead.db, 3, "done", last), with_lead.deliver()
    card = with_lead.last(LEAD)
    assert first_line(card) == first_line(with_lead.last(LATA)) == "✅ Every subticket is done"
    with_lead.tap("x", NS(message=card.message, buttons={"x": "start:1"}))
    assert "isn't assigned to you" in with_lead.toast
    with_lead.tap("Done", card)
    assert with_lead.row()["status"] == "done" and first_line(with_lead.last(LATA)) == "✅ Lead finished this"


def test_an_engineer_with_a_main_ticket_is_not_told_who_does_the_rest(with_lead):
    split(with_lead)
    db = with_lead.db
    db.execute("UPDATE people SET telegram_id = 333 WHERE name = 'Anand'")
    store.assign(db, 1, store.by_telegram(db, ANAND), store.by_telegram(db, LATA)["id"])
    store.set_status(db, 2, "done", store.by_telegram(db, MEERA)["id"]), with_lead.deliver()
    card = with_lead.last(ANAND)
    assert "▰ 1 of 1 subtickets done" in card.text and "Lint" not in card.text and "Meera" not in card.text
    assert list(card.buttons) == GOING



def part(title, owner=None, **more):
    fields = dict(title=title, project_code=None, owner=owner, priority=None, due_date=None, details=f"{title} on the bench.")
    return bot.tk.Part(said=f"said: {title}", ticket=Ticket(**(fields | more)))


@pytest.fixture
def dividing(with_lead, monkeypatch):
    """`dividing.next` is what a note will be taken apart into; `dividing.divided` is what was asked. Lata has ticket #1."""
    with_lead.divided = []
    with_lead.next = bot.tk.Divided("", [part("Test the FIFO", "Meera"), part("Write the driver", "Anand", priority="P0")], [])

    def divide(said, words, today, speaker, before=[], sent=False):
        with_lead.divided.append((said, before, sent))
        return with_lead.next

    monkeypatch.setattr(bot.tk, "divide", divide)
    return with_lead


WHO_DOES_WHAT = "Meera tests the FIFO and Anand writes the driver"


def say_who(chat, words=WHO_DOES_WHAT):
    chat.tap("Edit", chat.last(LATA), LATA)
    chat.text(words, chat.last(LATA), LATA)
    return chat.last(LATA)


def subtickets(chat):
    return chat.db.execute("SELECT * FROM tickets WHERE parent_id IS NOT NULL ORDER BY id").fetchall()


def test_a_lead_divides_a_ticket_by_saying_who_does_what(dividing):
    before, told = dividing.row()["ticket"], len(dividing.to(MEERA))
    dividing.tap("Edit", dividing.last(LATA), LATA)
    assert "To divide it, say who does what.\nFree now: Meera." in dividing.last(LATA).text  # Anand has not joined
    dividing.text(WHO_DOES_WHAT, dividing.last(LATA), LATA)
    card = dividing.last(LATA)
    assert dividing.divided == [(WHO_DOES_WHAT, [], True)]
    assert list(card.buttons) == ["Send 2 subtickets", "Edit", "Discard"]
    for line in ("➕ 2 subtickets, not sent yet", "1. Test the FIFO\n👤 Meera (nothing open)", "2. Write the driver\n👤 Anand (nothing open) · 🔴 P0 Critical", "The subtickets get the same priority, P1 High"):
        assert line in card.text
    assert subtickets(dividing) == [] and len(dividing.to(MEERA)) == told  # nothing before the tap

    dividing.tap("Send 2 subtickets", card, LATA)
    first, second = subtickets(dividing)
    assert [(row["status"], row["parent_id"], store.name(dividing.db, row["owner_id"]), Ticket.model_validate_json(row["ticket"]).priority) for row in (first, second)] == [
        ("assigned", 1, "Meera", "P1"), ("assigned", 1, "Anand", "P0")]  # fmt: skip
    assert dividing.row()["ticket"] == before and dividing.row()["revision"] is None and owner(dividing) == "Lata"
    hers = dividing.last(MEERA)
    assert first_line(hers) == "🔔 New from Lata: P1 High" and list(hers.buttons) == STEPS
    assert "Test the FIFO" in hers.text and "subticket" not in hers.text and "-1" not in hers.text and "driver" not in hers.text
    assert "Sent 1 of 2 subtickets" in dividing.toast  # Anand has no Telegram yet
    assert any("t.me/" in text and "Anand" in text for text in dividing.see(LATA))
    assert any("0 of 2 subtickets done" in text and "Lata" not in first_line(entry) for text, entry in zip(dividing.see(LATA), dividing.bot.visible(LATA)))


def test_the_list_can_be_changed_before_it_is_sent(dividing):
    say_who(dividing)
    old = dividing.next.parts
    dividing.next = bot.tk.Divided("", [old[0], part("Write the driver", "Meera")], [])
    dividing.tap("Edit", dividing.last(LATA), LATA)
    assert "Name the subticket by its number" in dividing.last(LATA).text
    dividing.text("The second one is for Meera", dividing.last(LATA), LATA)
    assert dividing.divided[-1] == ("The second one is for Meera", old, True)
    dividing.tap("Send 2 subtickets", dividing.last(LATA), LATA)
    assert [store.name(dividing.db, row["owner_id"]) for row in subtickets(dividing)] == ["Meera", "Meera"]
    assert dividing.toast == "Sent 2 of 2 subtickets"


@pytest.fixture
def with_team(dividing):
    """Lata is an admin with a team, and only Meera is on it."""
    dividing.db.execute("UPDATE people SET role = 'admin', reports_to = (SELECT id FROM people WHERE name = 'Hema') WHERE name = 'Lata'")
    dividing.db.execute("UPDATE people SET reports_to = (SELECT id FROM people WHERE name = 'Lata') WHERE name = 'Meera'")
    dividing.db.commit()
    return dividing


def test_an_admin_divides_by_voice_among_their_own_people(with_team):
    card = say_who(with_team)
    assert "👤 Meera (nothing open)" in card.text and "⚠️ You can't give tickets to Anand, so I'll ask" in card.text
    with_team.tap("Send 2 subtickets", card, LATA)
    assert [row["owner_id"] and store.name(with_team.db, row["owner_id"]) for row in subtickets(with_team)] == ["Meera", None]
    asks = with_team.last(LATA)
    assert "Who should do this?" in asks.text and {name for name in asks.buttons if "open" in name} == {"Lata (1 open)", "Meera (1 open)"}
    with_team.tap("Meera (1 open)", asks, LATA)
    assert [store.name(with_team.db, row["owner_id"]) for row in subtickets(with_team)] == ["Meera", "Meera"]


def today_plus(days):
    return datetime.now(bot.tk.IST).date() + timedelta(days)


def leave_of(chat, telegram_id):
    return store.leave(store.by_telegram(chat.db, telegram_id))


def undo(chat, on, who):
    query = NS(data=on.buttons["Undo"], from_user=NS(id=who), message=on.message, answer=AsyncMock())
    asyncio.run(bot.on_away(NS(callback_query=query), chat.context))
    return query.answer.await_args.args[0] if query.answer.await_args.args else None


@pytest.mark.parametrize("spoken", [False, True])
def test_leave_by_voice_or_text_is_repeated_in_days_with_one_button_to_undo(chat, spoken):
    day = store.said_day(today_plus(1))
    chat.heard = "I'm on leave tomorrow"
    chat.voice(who=MEERA) if spoken else chat.text(chat.heard, who=MEERA)
    answer = chat.last(MEERA)
    assert answer.text == f"You're away on {day}." and list(answer.buttons) == ["Undo"] and chat.row() is None
    assert leave_of(chat, MEERA) == (today_plus(1), today_plus(1)) and chat.see(LEAD) == []
    undo(chat, answer, MEERA)
    assert leave_of(chat, MEERA) is None and chat.last(MEERA).text == "Undone. You're not marked as away."


def test_a_new_leave_replaces_the_old_one_undo_brings_it_back_and_im_back_ends_it(chat):
    chat.text("I'm on leave tomorrow", who=MEERA)
    first = chat.last(MEERA)
    chat.text("I'm on leave today and tomorrow", who=MEERA)
    second = chat.last(MEERA)
    assert leave_of(chat, MEERA) == (today_plus(0), today_plus(1))
    assert "changed since" in undo(chat, first, MEERA) and leave_of(chat, MEERA) == (today_plus(0), today_plus(1))
    undo(chat, second, MEERA)
    assert leave_of(chat, MEERA) == (today_plus(1), today_plus(1))
    chat.text("I'm back", who=MEERA)
    assert leave_of(chat, MEERA) is None and chat.last(MEERA).text == f"You're back. I removed your leave on {store.said_day(today_plus(1))}."
    undo(chat, chat.last(MEERA), MEERA)
    assert leave_of(chat, MEERA) == (today_plus(1), today_plus(1))


def test_an_unclear_end_is_asked_for_and_never_guessed(chat):
    chat.text("I'm on leave from tomorrow", who=MEERA)
    question = chat.last(MEERA)
    assert question.text == f"You're away from {store.said_day(today_plus(1))}. Until which day?" and leave_of(chat, MEERA) is None
    chat.text("a few days", question, MEERA)
    assert chat.last(MEERA).text == question.text and leave_of(chat, MEERA) is None
    last = today_plus(3)
    chat.text(f"till {last.day} {last:%B}", chat.last(MEERA), MEERA)
    assert leave_of(chat, MEERA) == (today_plus(1), last)
    chat.text("I'm away next week", who=MEERA)
    assert chat.last(MEERA).text.startswith("Which days are you away?")


@pytest.mark.parametrize(("words", "whose"), [("I'm on leave tomorrow", LATA), ("Anand is on leave tomorrow", None)])
def test_an_answer_that_names_somebody_else_is_not_taken_for_the_person_asked_about(with_team, words, whose):
    says(with_team, "Meera is on leave from tomorrow", LATA)
    with_team.text(words, with_team.last(LATA), LATA)
    assert leave_of(with_team, MEERA) is None and not with_team.to(MEERA)
    assert bool(leave_of(with_team, LATA)) == (whose == LATA)


def test_an_admin_sets_leave_for_their_own_people_only_and_they_are_told_once(with_team):
    says(with_team, "Meera is on leave tomorrow", LATA)
    assert with_team.last(LATA).text == f"Meera is away on {store.said_day(today_plus(1))}." and leave_of(with_team, MEERA)
    assert with_team.last(MEERA).text.startswith("Lata marked you as away on ")
    told = len(with_team.to(MEERA))
    says(with_team, "Meera is on leave tomorrow", LATA)
    assert len(with_team.to(MEERA)) == told
    says(with_team, "Anand is on leave tomorrow", LATA)
    assert "their admin or a super admin" in with_team.last(LATA).text
    assert store.leave(with_team.db.execute("SELECT * FROM people WHERE name = 'Anand'").fetchone()) is None


def test_a_reply_about_a_ticket_and_words_with_work_in_them_go_as_before(sent):
    sent.text("I'm on leave tomorrow", sent.ping, MEERA)
    assert leave_of(sent, MEERA) is None and sent.db.execute("SELECT text FROM history ORDER BY id DESC").fetchone()[0] == "I'm on leave tomorrow"
    sent.heard = "Meera is on leave tomorrow, Anand please check pin 14"
    sent.ticket.owner = "Anand"
    sent.voice()
    assert leave_of(sent, MEERA) is None and sent.row(2)["status"] == "draft"


def test_the_away_command(chat):
    def away(words, who=MEERA):
        message = chat.bot.put(who, words)
        asyncio.run(bot.on_away_command(NS(effective_message=message, effective_user=NS(id=who)), chat.context))
        return chat.last(who)

    last = today_plus(3)
    assert away(f"/away tomorrow to {last.day} {last:%B}").text.startswith("You're away from ") and leave_of(chat, MEERA) == (today_plus(1), last)
    assert away("/away off").text.startswith("You're back.") and leave_of(chat, MEERA) is None
    assert "/away off" in away("/away").text and "/away off" in away("/away soon then").text and leave_of(chat, MEERA) is None


def test_someone_away_comes_last_and_is_not_called_free_and_the_draft_says_so(with_team):
    lata, meera = (store.by_telegram(with_team.db, who)["id"] for who in (LATA, MEERA))
    store.set_away(with_team.db, meera, today_plus(0), today_plus(2), lata)
    away = f"Meera (away till {store.said_day(today_plus(2))})"
    lead = store.by_telegram(with_team.db, LEAD)
    names = [name for row in bot.name_buttons(with_team.db, lead, "give:1") for name, _ in row]
    assert names[-1] == away and len(names) == 6
    assert "Free now" not in bot.dividing(with_team.db, store.by_telegram(with_team.db, LATA), with_team.row())
    with_team.ticket.owner = "Meera"
    with_team.voice()
    card = with_team.last(LEAD)
    assert f"Meera is away till {store.said_day(today_plus(2))}." in card.text and "Send to Meera" in card.buttons
    with_team.tap("Send to Meera", card)
    assert store.get(with_team.db, 2)["status"] == "assigned", "it never blocks"


def test_leave_that_starts_later_is_noted_when_the_ticket_is_due_in_it(chat):
    meera = store.by_telegram(chat.db, MEERA)["id"]
    store.set_away(chat.db, meera, today_plus(3), today_plus(5), meera)
    chat.ticket.due_date = today_plus(4)
    chat.voice()
    assert f"Meera is away from {store.said_day(today_plus(3))} to {store.said_day(today_plus(5))}." in chat.last(LEAD).text
    chat.ticket.due_date = today_plus(8)
    chat.voice()
    assert "is away" not in chat.last(LEAD).text


def test_news_arrives_without_sound_while_someone_is_away(sent):
    meera, lead = (store.by_telegram(sent.db, who)["id"] for who in (MEERA, LEAD))
    store.set_away(sent.db, meera, today_plus(0), today_plus(1), meera)
    store.tell(sent.db, meera, 1, lead), sent.deliver()
    assert sent.last(MEERA).silent
    store.tell(sent.db, meera, None, lead, "Some news"), sent.deliver()
    assert sent.last(MEERA).text == "Some news" and sent.last(MEERA).silent
    store.set_away(sent.db, meera, None, None, meera)
    store.tell(sent.db, meera, 1, lead), sent.deliver()
    assert not sent.last(MEERA).silent


def test_only_what_asks_for_something_rings(with_team):
    with_team.tap("Send 2 subtickets", say_who(with_team), LATA)
    with_team.tap("Meera (1 open)", with_team.last(LATA), LATA)
    first, second = (row["id"] for row in subtickets(with_team))
    meera, lead = store.by_telegram(with_team.db, MEERA)["id"], store.by_telegram(with_team.db, LEAD)
    store.update(with_team.db, first, requester_id=lead["id"])  # as if an admin had written this part
    store.set_status(with_team.db, first, "done", meera), with_team.deliver()
    assert first_line(with_team.last(LEAD)) == first_line(with_team.last(LATA)) == f"✅ Meera finished subticket K7-{first}"
    assert with_team.last(LEAD).silent and not with_team.last(LATA).silent
    store.tell(with_team.db, lead["id"], 1, meera), store.tell(with_team.db, lead["id"], 1, meera, silent=True), with_team.deliver()
    assert not with_team.last(LEAD).silent, "two pieces of news in one message, and one of them should ring"
    store.set_status(with_team.db, second, "done", meera), with_team.deliver()
    for person in (LATA, HEMA, MOHAN):
        assert first_line(with_team.last(person)) == "✅ Every subticket is done, and so is this" and not with_team.last(person).silent


def test_an_admin_cannot_reach_tickets_of_others_by_their_number(with_team):
    with_team.ticket.owner = "Anand"
    with_team.voice(), with_team.tap("Send to Anand", with_team.last(LEAD))
    says(with_team, "K7-2, by Friday", LATA)
    assert "I can't find a ticket K7-2 of yours" in with_team.last(LATA).text
    assert with_team.last(LATA).text.count("Anand") == 0


def heard_by_the_list(chat):
    return chat.divided[-1][0]


@pytest.mark.parametrize(("words", "told"), [
    ("The second one is for Meera", "The second one is for Meera"), ("Subticket 2, by Friday", "Subticket 2, by Friday"), ("K7-1, the second one is for Meera", "The second one is for Meera"),
    ("2 is for Meera", "number 2 is for Meera"), ("Ticket 2 is for Meera", "number 2 is for Meera"),  # there is no ticket #2 yet
    ("K7-1, high priority, by Friday", "The main ticket: High priority, by Friday"), ("The main ticket is critical by Friday", "The main ticket is critical by Friday"), ("K7-1, Anand needs it by Friday", "Anand needs it by Friday"),
])  # fmt: skip
def test_a_line_in_the_list_is_never_taken_for_a_ticket_number(dividing, words, told):
    say_who(dividing)
    says(dividing, words, LATA)
    assert heard_by_the_list(dividing) == told and dividing.divided[-1][1] and dividing.row(2) is None


def test_a_real_ticket_number_wins_over_a_line_in_the_list(dividing):
    says(dividing, "Check the clock", LATA)  # ticket 2
    dividing.tap("Edit", next(card for card in dividing.bot.visible(LATA) if card.text.split("\n")[1].startswith("Ticket K7-1") or "Ticket K7-1" in card.text), LATA)
    dividing.text(WHO_DOES_WHAT, dividing.last(LATA), LATA)
    asked = len(dividing.divided)
    says(dividing, "K7-2, by Friday", LATA)
    assert len(dividing.divided) == asked and corrected(dividing)[1] == "By Friday"


def test_a_subticket_has_the_program_of_its_main_ticket(dividing):
    dividing.next = bot.tk.Divided("", [part("Test the FIFO", "Meera", project_code="k7"), part("Write the driver", "Anand", project_code="ORION")], [])
    card = say_who(dividing)
    assert card.text.count("same program as its main ticket") == 1 and "so it stays K7 and not ORION" in card.text.split("2. Write the driver")[1]
    dividing.tap("Send 2 subtickets", card, LATA)
    assert [store.number(row) for row in subtickets(dividing)] == ["K7-2", "K7-3"]
    dividing.ticket = Ticket.model_validate_json(dividing.row(3)["ticket"]).model_copy(update={"project_code": "ORION"})
    says(dividing, "K7-3 is for the Orion program", LATA)
    assert "so it stays K7 and not ORION" in dividing.last(LATA).text and dividing.row(3)["revision"] is None
    dividing.ticket.priority = "P3"
    says(dividing, "K7-3 is for the Orion program and low priority", LATA)
    card = dividing.last(LATA)
    assert "so it stays K7 and not ORION" in card.text and "Changed, not saved yet:\n• Priority" in card.text and "Heard, but not" not in card.text
    dividing.tap("Save changes", card, LATA)
    assert store.number(dividing.row(3)) == "K7-3" and Ticket.model_validate_json(dividing.row(3)["ticket"]).priority == "P3"


def test_a_subticket_that_is_due_too_late_is_not_sent(dividing):
    today = datetime.now(bot.tk.IST).date()
    store.update(dividing.db, 1, ticket=dividing.now().model_copy(update={"due_date": today + timedelta(3)}).model_dump_json())
    dividing.next = bot.tk.Divided("", [part("Test the FIFO", "Meera"), part("Write the driver", "Anand", due_date=today + timedelta(4))], [])
    card = say_who(dividing)
    assert "⚠️ The main ticket K7-1 is due" in card.text.split("2. Write the driver")[1] and card.text.count("The main ticket K7-1 is due") == 1
    assert "❓ No due date for subticket 1. Just say “the first one by Friday”, or send it as it is." in card.text
    dividing.tap("Send 2 subtickets", card, LATA)
    assert "can't be due later" in dividing.toast and len(dividing.toast) <= 200 and subtickets(dividing) == []  # not the first one either
    dividing.next = bot.tk.Divided("", [part("Test the FIFO", "Meera", due_date=today), part("Write the driver", "Anand", due_date=today + timedelta(3))], [])
    says(dividing, "The second one a day earlier", LATA)
    assert "No due date" not in dividing.last(LATA).text
    dividing.tap("Send 2 subtickets", dividing.last(LATA), LATA)
    assert len(subtickets(dividing)) == 2
    dividing.ticket = Ticket.model_validate_json(dividing.row(3)["ticket"]).model_copy(update={"due_date": today + timedelta(4)})
    says(dividing, "K7-3 a day later, by then", LATA)
    assert "⚠️ The main ticket K7-1 is due" in dividing.last(LATA).text
    dividing.ticket = dividing.now().model_copy(update={"due_date": today + timedelta(1)})
    says(dividing, "K7-1, by tomorrow", LATA)
    assert "⚠️ Still due after that: K7-3. Change their dates too." in dividing.last(LATA).text


def test_the_main_ticket_without_a_list_is_the_one_that_waits(chat):
    says(chat, "The main ticket is critical")
    assert "There is no task in that, so I made no ticket." in chat.last(LEAD).text and chat.row(1) is None
    draft_of(chat)
    says(chat, "The main ticket is critical by Friday")
    assert corrected(chat) == ("Check pin 14", "It is critical by Friday") and chat.row(2) is None


def programs_used(chat, *codes):
    """Sent tickets of these programs, the last one used last."""
    for code in codes:
        i = store.add_draft(chat.db, 1, "x", 0)
        store.update(chat.db, i, ticket=chat.ticket.model_copy(update={"project_code": code, "title": f"Old {code}"}).model_dump_json(), status="done")


def test_a_program_that_is_not_ours_can_be_put_right_with_a_tap(chat):
    programs_used(chat, "QDTRM", "4U 8CH", "Garuda", "ORION")
    card = draft_of(chat, "The program is four you age channel, check pin 14", project_code="four you age channel", title="A")
    assert "❓ “four you age channel” is a new program to me. If I misheard it, tap the right one." in card.text
    assert len(card.buttons) == 3 + 3 and "4U 8CH" in card.buttons
    chat.tap("4U 8CH", card)
    card = chat.last(LEAD)
    assert chat.toast == "Program: 4U 8CH" and "4U 8CH" in card.text and "new program" not in card.text and list(card.buttons) == ["Send to Meera", "Edit", "Cancel"]
    assert store.words(chat.db).programs_as == {"four you age channel": "4U 8CH"}  # and next time it is known
    store.forget_program(chat.db, "The program is Four You Age Channel", "4U 8CH")
    assert store.words(chat.db).programs_as == {}


def test_a_missing_program_is_offered_and_a_known_one_is_not_asked_about(chat):
    assert list(draft_of(chat, project_code=None, title="A").buttons) == ["Send to Meera", "Edit", "Cancel"]  # there is none to offer yet
    programs_used(chat, "QDTRM", "4U 8CH", "Garuda", "ORION")
    card = draft_of(chat, project_code=None, title="B")
    assert list(card.buttons)[:3] == ["ORION", "Garuda", "4U 8CH"] and "• which program it is for" in card.text  # the last used first
    chat.tap("Garuda", card)
    assert Ticket.model_validate_json(chat.row(6)["ticket"]).project_code == "Garuda"
    assert store.words(chat.db).programs_as == {} and "Garuda" not in draft_of(chat, project_code="ORION", title="C").buttons


def test_what_was_learned_wrongly_is_forgotten_when_they_change_the_program(chat):
    programs_used(chat, "Garuda", "ORION")
    store.learn_program(chat.db, "oh rye on", "Garuda")
    draft_of(chat, "Check pin 14 for oh rye on", project_code="Garuda")
    chat.ticket = chat.ticket.model_copy(update={"project_code": "ORION"})
    says(chat, "The program is Orion")
    assert store.words(chat.db).programs_as == {}


def test_an_engineer_is_not_shown_other_programs(office):
    programs_used(office, "Garuda", "ORION")
    office.heard = "New ticket, check pin 14"
    office.voice(who=MEERA)
    assert not {"Garuda", "ORION"} & {*office.last(MEERA).buttons} and "Garuda" not in office.last(MEERA).text


@pytest.mark.parametrize("heard", ["Meera", "K7", "Garuda", "ab"])
def test_a_word_with_a_meaning_of_its_own_is_not_learned_as_a_program(chat, heard):
    programs_used(chat, "Garuda", "ORION")
    store.learn_program(chat.db, heard, "ORION")
    assert store.words(chat.db).programs_as == {}


def test_a_ticket_with_details_and_no_work_asks_for_the_work(chat):
    says(chat, "Create a ticket for Meera, P1")
    assert "No task heard" in chat.last(LEAD).text and "• what has to be done" in chat.last(LEAD).text


def test_one_program_in_two_spellings_is_one_program(chat):
    programs_used(chat, "4u 8 channel", "ORION", "4U 8CH")
    known = store.words(chat.db)
    assert known.projects == ["4U 8CH", "ORION"] and known.listen[:2] == ["4U 8CH", "ORION"]


def test_a_ticket_said_twice_is_pointed_out(chat):
    draft_of(chat)
    assert "looks the same" not in chat.last(LEAD).text
    assert "⚠️ K7-1 looks the same and was not sent yet. Cancel this one if you only said it twice." in draft_of(chat, title="Check the Pin 14.").text
    assert "looks the same" not in draft_of(chat, title="Check pin 15").text and "looks the same" not in draft_of(chat, project_code="ORION").text


def test_a_ticket_that_was_finished_already_is_pointed_out(chat):
    draft_of(chat, title="Check pin 14 on the clock board")
    store.update(chat.db, 1, status="done", owner_id=2, done_at="2026-12-22T17:00:00+05:30")
    told = "⚠️ K7-1 looks the same and was finished by Meera on 22 Dec 2026. Cancel this one if nothing new has to be done."
    assert told in draft_of(chat, title="Check pin 14").text  # said in fewer words
    assert "K7-2 looks the same and was not sent yet" in draft_of(chat, title="Check pin 14").text  # what is still open comes first
    assert "looks the same" not in draft_of(chat, title="Check pin").text  # two words can mean anything
    store.update(chat.db, 1, requester_id=2)
    chat.db.execute("DELETE FROM tickets WHERE id > 1")
    chat.db.execute("UPDATE people SET role = '' WHERE id = 1")
    assert "looks the same" not in draft_of(chat, title="Check pin 14").text  # and never one they may not see


def test_a_list_for_a_main_ticket_without_a_program_says_where_to_add_it(dividing):
    store.update(dividing.db, 1, ticket=dividing.now().model_copy(update={"project_code": None}).model_dump_json())
    dividing.next = bot.tk.Divided("", [part("Test the FIFO", "Meera", project_code="ORION")], [])
    assert "which has none yet. Say “Ticket 1, for ORION” and all of them get it." in say_who(dividing).text


def test_sent_subtickets_go_by_their_own_numbers(dividing):
    dividing.tap("Send 2 subtickets", say_who(dividing), LATA)
    for words in ("K7-1, the second one is for Meera", "K7-1, subticket 2 is critical"):
        says(dividing, words, LATA)
        assert "The subtickets of K7-1 have their own numbers now" in dividing.last(LATA).text and "K7-3 Write the driver (Anand)" in dividing.last(LATA).text
    assert dividing.row()["revision"] is None and dividing.row(4) is None
    says(dividing, "Ticket 3 is for Meera", LATA)
    assert corrected(dividing) == ("Write the driver", "It is for Meera") and dividing.row(3)["revision"] and dividing.row(4) is None


def test_a_discarded_list_leaves_the_ticket_as_it_was(dividing):
    before, told = dividing.row()["ticket"], len(dividing.to(MEERA))
    say_who(dividing)
    dividing.tap("Discard", dividing.last(LATA), LATA)
    assert subtickets(dividing) == [] and dividing.row()["ticket"] == before and len(dividing.to(MEERA)) == told
    assert list(dividing.last(LATA).buttons) == [*STEPS, "Edit"]


def test_the_bot_asks_who_does_a_subticket_nobody_was_named_for(dividing):
    dividing.next = bot.tk.Divided("", [part("Test the FIFO", "Meera"), part("Prepare the ICD"), part("Fix the clock", "Zubin")], [])
    card = say_who(dividing)
    assert "⚠️ Nobody named, so I'll ask" in card.text and "⚠️ I can't tell who “Zubin” is, so I'll ask" in card.text
    dividing.tap("Send 3 subtickets", card, LATA)
    assert [row["status"] for row in subtickets(dividing)] == ["assigned", "new", "new"] and "Sent 1 of 3" in dividing.toast
    asking = [entry for entry in dividing.bot.visible(LATA) if "Meera (1 open)" in entry.buttons]
    assert len(asking) == 2
    dividing.tap("Meera (1 open)", asking[0], LATA)
    assert [row["status"] for row in subtickets(dividing)].count("assigned") == 2


def test_a_shared_name_is_shown_as_the_one_in_the_leads_own_team(dividing):
    lata = store.match(store.people(dividing.db), "Lata")["id"]
    store.add_person(dividing.db, "Ravi Rao", reports_to=lata), store.add_person(dividing.db, "Ravi Sen", reports_to=1)
    dividing.next = bot.tk.Divided("", [part("Test the FIFO", "Ravi")], [])
    dividing.db.execute("UPDATE people SET role = 'admin' WHERE id = ?", (lata,))
    card = say_who(dividing)
    assert "👤 Ravi Rao (nothing open)" in card.text
    dividing.tap("Send 1 subticket", card, LATA)
    assert store.person(dividing.db, subtickets(dividing)[0]["owner_id"])["name"] == "Ravi Rao"


def test_a_subticket_for_a_name_two_people_have_is_asked_with_only_those_two(dividing):
    for name in ("Ravi Rao", "Ravi Sen"):
        store.add_person(dividing.db, name)
    dividing.next = bot.tk.Divided("", [part("Test the FIFO", "Ravi")], [])
    card = say_who(dividing)
    assert "⚠️ “Ravi” can be Ravi Rao or Ravi Sen, so I'll ask" in card.text
    dividing.tap("Send 1 subticket", card, LATA)
    asking = next(entry for entry in dividing.bot.visible(LATA) if "Ravi Rao (0 open)" in entry.buttons)
    assert [name for name in asking.buttons if "open)" in name] == ["Ravi Rao (0 open)", "Ravi Sen (0 open)"]


def test_a_line_that_fits_no_subticket_is_shown_before_sending(dividing):
    dividing.next = dividing.next._replace(unclear=["The chamber is booked on Monday morning."])
    assert "⚠️ In none of the subtickets: The chamber is booked on Monday morning." in say_who(dividing).text
    dividing.next = bot.tk.Divided("", dividing.next.parts, ["Give that to Meera."])
    dividing.tap("Edit", dividing.last(LATA), LATA)
    dividing.text("Give that to Meera", dividing.last(LATA), LATA)
    assert "I don't know which subticket you mean" in dividing.last(LATA).text and subtickets(dividing) == []


def test_one_note_makes_a_ticket_and_its_subtickets(dividing):
    dividing.next = dividing.next._replace(main="The receiver has to work.")
    dividing.heard, dividing.ticket.owner = "The receiver has to work. Make subtickets: Meera tests the FIFO, Anand writes the driver.", None
    dividing.voice(who=LATA)
    card = dividing.last(LATA)
    assert dividing.asked[-1][0] == "The receiver has to work." and dividing.divided[-1][2] is False  # its writer never sees the rest
    assert list(card.buttons) == ["Send 2 subtickets", "Edit", "Cancel"] and "The main ticket stays with you, as you named nobody for it." in card.text
    dividing.tap("Send 2 subtickets", card, LATA)
    assert owner(dividing, 2) == "Lata" and [row["parent_id"] for row in subtickets(dividing)] == [2, 2]


def test_only_an_admin_divides_and_only_a_main_ticket(dividing):
    dividing.heard = "Make two subtickets: Meera tests the FIFO, Anand writes the driver."
    dividing.voice(who=MOHAN)  # a project manager
    assert dividing.divided == [] and "subtickets" not in dividing.last(MOHAN).text.split("What I heard")[0]
    split(dividing)
    part_id = subtickets(dividing)[0]["id"]
    lata, row = store.by_telegram(dividing.db, LATA), store.get(dividing.db, part_id)
    assert "divide" not in bot.dividing(dividing.db, lata, row) and bot.dividing(dividing.db, store.by_telegram(dividing.db, MOHAN), dividing.row()) == ""
    asyncio.run(bot.draft(dividing.context, lata, part_id, WHO_DOES_WHAT))
    assert dividing.divided == []


def test_nothing_is_sent_when_the_main_ticket_was_closed_meanwhile(dividing):
    card, told = say_who(dividing), len(dividing.to(MEERA))
    store.set_status(dividing.db, 1, "cancelled", store.by_telegram(dividing.db, LATA)["id"])
    dividing.tap("Send 2 subtickets", card, LATA)
    assert subtickets(dividing) == [] and len(dividing.to(MEERA)) == told


@pytest.mark.parametrize("meanwhile, told", [("done", "is closed, so nothing was sent. Reopen it first."), ("given away", "That ticket has already been dealt with.")])
def test_an_old_send_button_adds_nothing_under_a_ticket_that_is_closed_or_no_longer_theirs(dividing, meanwhile, told):
    card = say_who(dividing)
    db, lata = dividing.db, store.by_telegram(dividing.db, LATA)["id"]
    if meanwhile == "done":
        store.set_status(db, 1, "done", lata)
    else:  # somebody else's arrangement now: Lata still sees it, in her team, but may not divide it
        db.execute("UPDATE people SET reports_to = ? WHERE name = 'Anand'", (lata,))
        db.execute("UPDATE tickets SET owner_id = (SELECT id FROM people WHERE name = 'Anand'), requester_id = 1 WHERE id = 1")
        db.execute("DELETE FROM history WHERE kind = 'assigned'"), db.execute("UPDATE people SET role = 'admin' WHERE id = ?", (lata,)), db.commit()
    before = [tuple(row) for table in ("tickets", "history", "outbox") for row in db.execute(f"SELECT * FROM {table}")]
    dividing.tap("Send 2 subtickets", card, LATA)
    assert told in dividing.toast
    assert [tuple(row) for table in ("tickets", "history", "outbox") for row in db.execute(f"SELECT * FROM {table}")] == before


def test_an_old_send_button_for_one_subticket_says_why_it_sends_nothing(adding):
    says(adding, f"Ticket 1, {ASK_ONE}", LATA)
    card = adding.last(LATA)
    store.set_status(adding.db, 1, "done", store.by_telegram(adding.db, LATA)["id"])
    send = next(label for label in card.buttons if label.startswith("Send"))
    adding.tap(send, card, LATA)
    assert adding.toast.startswith("Ticket K7-1 is closed, so nothing was sent.") and adding.row(4) is None and adding.row(1)["status"] == "done"


@pytest.fixture
def adding(with_lead):
    """As `dividing`, but with the real rules. Lata has #1 of K7; #2 of VEGA is open too, and #3 is a subticket of it."""
    db, lata = with_lead.db, store.by_telegram(with_lead.db, LATA)["id"]
    for number, parent in ((2, None), (3, 2)):
        t = with_lead.now().model_copy(update={"project_code": "VEGA", "title": "Build the bench" if parent is None else "Wire it"})
        store.add_draft(db, lata, "x", 0), store.update(db, number, ticket=t.model_dump_json(), status="assigned", owner_id=lata, parent_id=parent)
    with_lead.ticket = with_lead.ticket.model_copy(update={"title": "Update the manual", "details": "Update the manual.", "owner": "Meera", "due_date": None, "project_code": None, "priority": "P2"})
    return with_lead


ASK_ONE = "create a subticket for Meera to update the manual, P2"


@pytest.mark.parametrize("words", [f"Ticket 1, {ASK_ONE}", "Create a subticket for K7-1 for Meera to update the manual, P2", "Create a subticket for the program K7 and ticket 1 and for that ticket create a subticket for Meera to update the manual, P2",
                                   "Create a subticket for 1 and assign it to Meera to update the manual, P2", f"For the K7 program {ASK_ONE}"])  # fmt: skip
@pytest.mark.parametrize("typed", [False, True])
def test_a_subticket_never_changes_its_main_ticket(adding, words, typed):
    before = adding.row()["ticket"]
    says(adding, words, LATA, typed)
    card = adding.last(LATA)
    assert "Ticket K7-1" in card.text and "Changed, not saved" not in card.text and "1. Update the manual\n👤 Meera" in card.text and "P2 Medium" in card.text
    adding.tap("Send 1 subticket", card, LATA)
    part = adding.row(4)
    assert adding.row()["ticket"] == before and (part["parent_id"], store.number(part), store.name(adding.db, part["owner_id"])) == (1, "K7-4", "Meera")
    assert "subticket" not in adding.last(MEERA).text


def test_without_a_number_the_bot_asks_which_ticket_it_belongs_to(adding):
    says(adding, ASK_ONE, LATA)
    asked = adding.last(LATA)
    assert "Which ticket is the subticket part of?" in asked.text and list(asked.buttons) == ["Under VEGA-2: Build the bench", "Under K7-1: Check pin 14", "Something else"]
    says(adding, "Create a subticket for the pin 14 ticket, Meera updates the manual", LATA)
    assert list(adding.last(LATA).buttons)[0] == "Under K7-1: Check pin 14"  # what they call it comes first
    assert adding.row()["revision"] is None and adding.row(4) is None
    adding.heard = ASK_ONE
    pick(adding, "Under VEGA-2: Build the bench", asked, LATA)
    assert "Ticket VEGA-2" in adding.last(LATA).text and "1. Update the manual" in adding.last(LATA).text
    says(adding, "Add another subticket for Anand to write the report", LATA)  # one waits now, so it is that one
    assert "2 subtickets, not sent yet" in adding.last(LATA).text and "Ticket VEGA-2" in adding.last(LATA).text


def test_a_reply_that_asks_for_a_subticket_is_no_comment(adding):
    adding.deliver()
    card = next(card for card in adding.bot.visible(LATA) if "Ticket K7-1" in card.text)
    adding.text(ASK_ONE, card, LATA)
    assert "1 subticket, not sent yet" in adding.last(LATA).text and not adding.db.execute("SELECT 1 FROM history WHERE kind = 'comment'").fetchone()


@pytest.mark.parametrize(("words", "why"), [
    (f"Ticket 3, {ASK_ONE}", "VEGA-3 is a subticket itself, and a subticket can't have its own, so I changed nothing. Its main ticket is VEGA-2"),
    ("Create a subticket for the program Vega and ticket 1 for Meera to update the manual", "Ticket K7-1 is for K7 and not Vega, so I changed nothing."),
    (f"Ticket 40, {ASK_ONE}", "I can't find a ticket #40"),
    ("Ticket 1 and ticket 2, create a subticket for Meera", "names more than one ticket"),
])  # fmt: skip
def test_a_subticket_in_the_wrong_place_is_explained(adding, words, why):
    adding.db.execute("UPDATE tickets SET revision = NULL")
    says(adding, words, LATA)
    assert why in adding.last(LATA).text and adding.row(4) is None and not adding.db.execute("SELECT 1 FROM tickets WHERE revision IS NOT NULL").fetchone()


def test_a_subticket_of_a_closed_ticket_or_by_someone_else_is_refused(adding):
    says(adding, f"Ticket 1, {ASK_ONE}", MOHAN)
    assert "Only an admin can add subtickets" in adding.last(MOHAN).text
    adding.db.execute("UPDATE tickets SET status = 'cancelled' WHERE id = 1")
    says(adding, f"Ticket 1, {ASK_ONE}", LATA)
    assert "Ticket K7-1 is deleted, so I changed nothing." in adding.last(LATA).text
    adding.db.execute("UPDATE tickets SET status = 'done'")
    says(adding, ASK_ONE, LATA)
    assert "There is no open ticket to put a subticket under." in adding.last(LATA).text and adding.row(4) is None


def test_a_subticket_without_work_is_not_sent_until_they_say_it(adding):
    adding.ticket = adding.ticket.model_copy(update={"title": "Assign it", "details": "Assign it."})
    says(adding, "Ticket 1, create a subticket and assign it to Meera, P2", LATA)
    card = adding.last(LATA)
    assert "1. No task heard" in card.text and "❓ What has to be done? Just say it." in card.text
    adding.tap("Send 1 subticket", card, LATA)
    assert adding.toast == "What has to be done in subticket 1? Just say it, then send it." and adding.row(4) is None
    adding.ticket = adding.ticket.model_copy(update={"title": "Update the manual", "details": "Update the manual.", "owner": None, "priority": None})
    says(adding, "Update the manual", LATA)
    adding.tap("Send 1 subticket", adding.last(LATA), LATA)
    t = Ticket.model_validate_json(adding.row(4)["ticket"])
    assert (t.title, t.priority, store.name(adding.db, adding.row(4)["owner_id"])) == ("Update the manual", "P2", "Meera")


def test_the_subticket_means_the_only_one_or_the_sent_ones(adding):
    says(adding, f"Ticket 1, {ASK_ONE}", LATA)
    adding.ticket.priority = "P0"
    says(adding, "The subticket is critical", LATA)
    assert "P0 Critical" in adding.last(LATA).text.split("1. Update the manual")[1] and "Changed, not saved" not in adding.last(LATA).text
    adding.tap("Send 1 subticket", adding.last(LATA), LATA)
    says(adding, "Ticket 1, the subticket is high priority", LATA)
    assert "The subtickets of K7-1 have their own numbers now" in adding.last(LATA).text and "K7-4 Update the manual (Meera)" in adding.last(LATA).text
    assert adding.row()["revision"] is None and not any("Writing your change" in text for text in adding.see(LATA))


def test_twelve_long_subtickets_still_fit_in_one_message(dividing):
    dividing.next = bot.tk.Divided("", [part(f"Part {n} " + "x" * 150, "Meera", details="Long <b>& odd</b> details. " * 60) for n in range(12)], ["y" * 900])
    card = say_who(dividing, WHO_DOES_WHAT + " and more" * 400)
    assert len(card.text) <= 4096 and "12. Part 11" in card.text and "Send 12 subtickets" in card.buttons

def test_a_long_list_of_subtickets_shows_only_what_is_left(with_lead):
    for _ in range(12):
        split(with_lead)
    for ticket_id in range(2, 6):
        store.set_status(with_lead.db, ticket_id, "done", store.by_telegram(with_lead.db, MEERA)["id"])
    said = bot.part_lines(with_lead.db, 1, 6)
    assert "Done:" not in said and said.count("To do:") == 6 and said.endswith("and 2 more")


# --- the day's messages -----------------------------------------------------


@pytest.fixture
def day(sent, monkeypatch):
    """Meera has ticket #1. `day.round(kinds)` is one look at the clock while those messages are due."""
    monkeypatch.setitem(daily.KINDS, "evening", "23:59")  # what is started after it counts as an answer, whenever these tests run

    def round(*kinds):
        monkeypatch.setattr(daily, "due", lambda db, now: list(kinds))
        asyncio.run(bot.daily_round(sent.context))

    def tap(name, on, who=MEERA):
        query = NS(data=on.buttons[name], from_user=NS(id=who), message=on.message, answer=AsyncMock())
        asyncio.run(bot.on_day(NS(callback_query=query), sent.context))
        sent.toast = query.answer.await_args.args[0]

    def command(words, who=MEERA):
        message = sent.bot.put(who, words)
        asyncio.run(bot.on_command(NS(effective_message=message, effective_user=NS(id=who)), sent.context))
        assert message.message_id not in sent.bot.chats[who]

    sent.round, sent.tap_day, sent.command = round, tap, command
    return sent


def test_each_message_comes_once_a_day_even_after_a_restart(day):
    day.round("morning"), day.round("morning"), day.round("morning")
    assert [text.count("K7-1 · P1 High") for text in day.see(MEERA)] == [0, 1] and "Check pin 14" in day.last(MEERA).text
    assert len(day.see(LEAD)) == 1  # nothing for the lead to do


def test_a_card_sent_again_makes_no_sound_while_someone_is_away(sent):
    meera = store.by_telegram(sent.db, MEERA)["id"]
    store.set_away(sent.db, meera, today_plus(0), today_plus(1), meera)
    asyncio.run(bot.ring(sent.context, store.person(sent.db, meera), 1))  # as refresh() does when a card can't be edited
    assert sent.last(MEERA).silent


def test_no_morning_and_no_evening_message_while_away(day):
    meera = store.by_telegram(day.db, MEERA)["id"]
    today = datetime.now(bot.tk.IST).date()
    store.set_away(day.db, meera, today, today, meera)
    before = day.see(MEERA)
    day.round("morning"), day.round("evening")
    assert day.see(MEERA) == before


def left(chat, ticket_id=2, minutes=40):
    """As if nobody had touched this ticket for a while."""
    before = datetime.now(bot.tk.IST) - timedelta(minutes=minutes)
    chat.db.execute("UPDATE tickets SET created_at = min(created_at, ?1), updated_at = ?1 WHERE id = ?2", (before.isoformat(timespec="seconds"), ticket_id))


def test_a_ticket_somebody_forgot_to_send_comes_back_once_with_its_buttons(day):
    day.voice()
    old = day.last(LEAD)
    left(day)
    for _ in range(3):
        day.round("evening"), day.deliver()
    card = day.last(LEAD)
    assert card is not old and first_line(card) == "⏰ You haven't sent this ticket yet, so nobody has it. Send it or cancel it."
    assert list(card.buttons) == ["Send to Meera", "Edit", "Cancel"] and len(day.see(LEAD)) == 2  # the receipt of #1, and this
    assert not any("haven't sent" in text for text in day.see(MEERA)) and store.unread(day.db, store.by_telegram(day.db, LEAD)["id"]) == []
    day.tap("Send to Meera", card)
    assert "K7-2" in day.last(MEERA).text and "haven't sent" not in day.last(LEAD).text


def test_an_engineer_is_reminded_of_work_they_did_not_put_on_their_list(day):
    day.heard = "New ticket, Anand asked me to check the fan"
    day.voice(who=MEERA)
    left(day)
    day.round("evening"), day.deliver()
    [card] = [entry for entry in day.bot.visible(MEERA) if "Add to my list" in entry.buttons]
    assert first_line(card) == "⏰ This isn't on your list yet. Add it or cancel it."


@pytest.fixture
def nine(monkeypatch):
    """It is a working day, ten o'clock, whenever the tests run."""
    real = datetime.now(bot.tk.IST).replace(hour=10, minute=0)
    monkeypatch.setattr(daily, "is_workday", lambda db, day: True)
    monkeypatch.setattr(bot, "datetime", type("Clock", (datetime,), {"now": classmethod(lambda cls, zone=None: real)}))


def test_a_ticket_nobody_sent_comes_back_with_what_it_is_and_what_can_be_done(day, nine):
    day.ticket.owner = None
    day.voice()
    left(day, minutes=13 * 24 * 60)
    wrote = store.said_day((datetime.now(bot.tk.IST) - timedelta(days=13)).date())
    day.round(), day.deliver()
    card = day.last(LEAD)
    assert re.fullmatch(rf"🗑 Nobody has this ticket for K7: you wrote it on {wrote}, 13 days ago, and never sent it\. After \w+ \d+ \w+ I delete it\.", first_line(card))
    assert "K7-2: Check pin 14" in card.text and "P1 High · due Thu 24 Dec" in card.text and list(card.buttons) == ["Give it to someone", "Edit", "Delete"]
    day.tap("Give it to someone", card)
    day.tap("Meera (1 open)", card)
    assert day.row(2)["status"] == "assigned" and "K7-2" in day.last(MEERA).text and "delete" not in day.last(LEAD).text


def test_a_ticket_nobody_sent_can_be_deleted_from_its_question(day, nine):
    day.voice()
    left(day, minutes=13 * 24 * 60)
    day.round(), day.deliver()
    card = day.last(LEAD)
    assert list(card.buttons) == ["Send to Meera", "Edit", "Delete"]
    day.tap("Delete", card)
    assert day.row(2)["status"] == "cancelled" and day.toast == "Deleted." and card not in day.bot.visible(LEAD)


def test_a_ticket_nobody_answered_about_goes_and_leaves_one_line(day, nine):
    day.voice()
    left(day, minutes=20 * 24 * 60)
    week_ago = (datetime.now(bot.tk.IST) - timedelta(days=7)).isoformat(timespec="seconds")
    lead = store.by_telegram(day.db, LEAD)["id"]
    day.db.execute("INSERT INTO outbox (person_id, ticket_id, created_at, sent_at) VALUES (?, 2, ?, ?)", (lead, week_ago, week_ago))
    day.round()
    assert day.row(2)["status"] == "cancelled" and "Send to Meera" not in day.last(LEAD).buttons
    assert day.row(1)["status"] == "assigned"


def test_an_unsent_ticket_whose_day_is_over_says_so(chat, monkeypatch):
    monkeypatch.setattr(store, "not_a_deadline", lambda day, today: "24 December 2026 is already over")
    chat.voice()
    assert "⚠️ 24 December 2026 is already over. Say a new day before you send it: “K7-1, by Friday”." in chat.last(LEAD).text


def test_a_start_from_the_morning_message_reaches_everyone_and_changes_the_button(day):
    day.round("morning")
    message = day.last(MEERA)
    day.tap_day("Start #1", message)
    assert day.row()["status"] == "in_progress" and first_line(day.receipt) == "▶️ Meera started this"
    assert list(message.buttons) == ["Blocked #1", "Done #1"] and "in progress" in message.text


def test_an_old_start_button_does_not_reopen_a_finished_ticket(day):
    day.round("morning")
    message = day.last(MEERA)
    message.buttons = dict(message.buttons)
    store.set_status(day.db, 1, "done", store.by_telegram(day.db, MEERA)["id"])
    day.tap_day("Start #1", message)
    assert day.row()["status"] == "done" and day.toast == "That ticket is already done."


def test_the_evening_message_replaces_the_morning_one_and_is_answered_with_a_tap(day):
    day.round("morning")
    day.tap_day("Start #1", day.last(MEERA))
    day.round("evening")
    message = day.last(MEERA)
    assert len(day.see(MEERA)) == 2 and list(message.buttons) == ["Still on #1", "Blocked #1", "Done #1"]
    day.tap_day("Still on #1", message)
    assert message.buttons == {} and "All updated, thank you Meera" in message.text
    assert first_line(day.receipt) == "🔧 Meera is still on it" and len(day.to(LEAD)) == 1  # silent for the lead


def test_one_tap_answers_for_the_rest_but_only_for_what_the_message_showed(day):
    day.ticket.due_date = None

    def another():
        day.voice()
        day.tap("Send to Meera", day.last(LEAD))

    another(), another()
    for ticket_id in (1, 2, 3):
        store.set_status(day.db, ticket_id, "in_progress", 2)
    day.round("evening")
    message = day.last(MEERA)
    assert list(message.buttons)[-2:] == ["Done #3", "Still on all the rest"] and len(message.buttons) == 10
    day.tap_day("Done #2", message)
    another()
    store.set_status(day.db, 4, "in_progress", 2)  # after the question
    day.tap_day("Still on all the rest", message)
    said = day.db.execute("SELECT ticket_id FROM history WHERE kind = 'still' ORDER BY ticket_id").fetchall()
    assert [row[0] for row in said] == [1, 3] and [day.row(i)["status"] for i in (1, 2, 3, 4)] == ["in_progress", "done", "in_progress", "in_progress"]


def test_someone_elses_button_does_nothing(day):
    day.round("morning")
    message = day.last(MEERA)
    day.tap_day("Start #1", message, who=LEAD)
    assert day.row()["status"] == "assigned" and "isn't assigned to you" in day.toast


def test_asking_for_it_does_not_stop_the_days_own_message(day):
    day.command("/today")
    assert "K7-1 · P1 High" in day.last(MEERA).text and len(day.see(MEERA)) == 2
    first = day.last(MEERA)
    day.round("morning")
    assert day.last(MEERA) is not first and len(day.see(MEERA)) == 2
    day.command("/recap")
    assert "for admins and project managers" in day.last(MEERA).text
    day.command("/recap", who=LEAD)
    assert day.last(LEAD).text.startswith("📊 Recap") and "1 open" in day.last(LEAD).text


def test_a_lost_connection_or_a_blocked_bot_does_not_stop_the_others(day):
    day.offline.add(MEERA)
    day.round("morning")
    day.offline.clear()
    day.round("morning")
    assert "Start with:" in day.last(MEERA).text
    day.blocked.add(MEERA)
    store.set_status(day.db, 1, "in_progress", store.by_telegram(day.db, MEERA)["id"])
    day.round("evening", "recap")
    assert day.last(LEAD).text.startswith("📊 Recap")


def test_someone_who_joins_later_is_not_greeted_for_this_morning(day):
    day.round("morning")
    day.db.execute("UPDATE people SET telegram_id = ? WHERE name = 'Anand'", (ANAND,))
    store.assign(day.db, 1, store.by_telegram(day.db, ANAND), 1)
    day.round("morning")
    assert day.to(ANAND) == []


def test_only_an_admin_changes_the_times(day):
    day.command("/reminders morning 8:00")
    assert "Only an admin" in day.last(MEERA).text and daily.time_of(day.db, "morning").hour == 9
    day.db.execute("UPDATE people SET role = 'admin' WHERE telegram_id = ?", (LEAD,))
    day.command("/reminders morning 8:00", who=LEAD)
    assert "Morning, each person's most important tickets: 08:00" in day.last(LEAD).text
    assert "Changed by Lead on " in day.last(LEAD).text
    day.command("/reminders sometimes", who=LEAD)
    assert "I didn't understand “sometimes”" in day.last(LEAD).text


# --- work only --------------------------------------------------------------


def test_what_someone_types_is_kept_letter_for_letter(sent):
    """Names are only put right in what was heard. "Mira" may be a customer, not Meera."""
    sent.text("Ask Mira for the lead time", reply_to=sent.ping, who=MEERA)
    assert "Meera: Ask Mira for the lead time" in sent.last(LEAD).text


def test_nothing_goes_on_unread_while_the_checker_is_down(sent, monkeypatch):
    answers = ["unchecked", "work"]
    monkeypatch.setattr(guard, "judge", lambda text: answers.pop(0))
    monkeypatch.setattr(bot, "CHECK_AGAIN", (0, 0.01))
    sent.text("Which clock?", reply_to=sent.ping, who=MEERA)
    assert "Which clock?" in sent.last(LEAD).text, "tried again by itself"
    monkeypatch.setattr(guard, "judge", lambda text: "unchecked")
    sent.text("Which board?", reply_to=sent.last(MEERA), who=MEERA)
    assert "Which board?" not in sent.last(LEAD).text and sent.last(MEERA).text == guard.UNCHECKED


def test_nothing_of_an_offensive_voice_note_is_kept(chat):
    chat.heard = "Meera, you bitch, check pin 14"
    chat.voice()
    assert chat.row() is None and chat.see(LEAD) == [guard.OFFENSIVE]


def test_a_private_voice_note_makes_no_ticket_but_a_private_remark_on_one_is_fine(sent, monkeypatch):
    monkeypatch.setattr(guard, "judge", lambda text: "personal")
    sent.voice()
    assert sent.row(2) is None and sent.see(LEAD)[-1] == guard.PERSONAL
    sent.text("My child is ill, so I'll finish it tomorrow.", reply_to=sent.ping, who=MEERA)
    assert "My child is ill" in sent.last(LEAD).text


@pytest.mark.parametrize("how", ["comment", "edit"])
def test_offensive_words_never_reach_anyone_else(sent, how):
    if how == "comment":
        sent.text("you slut", reply_to=sent.ping, who=MEERA)
    else:
        sent.tap("Edit", sent.receipt)
        sent.text("add that he is an asshole", reply_to=sent.last(LEAD))
    everything = " ".join(str(tuple(row)) for table in ("tickets", "history", "outbox") for row in sent.db.execute(f"SELECT * FROM {table}"))
    assert not guard.bad_words(everything) and guard.OFFENSIVE in sent.see(LEAD if how == "edit" else MEERA)


def test_a_naked_picture_is_refused_and_not_saved(sent, monkeypatch, tmp_path):
    monkeypatch.setattr(guard, "nakedness", lambda contents: 0.9)

    async def picture(contents):
        contents.write(b"\xff\xd8\xff picture")

    photo = NS(file_size=10, get_file=AsyncMock(return_value=NS(download_to_memory=picture)))
    message = sent.bot.put(MEERA, document=None, photo=[photo], caption=None, reply_to_message=sent.ping.message)
    asyncio.run(bot.on_file(NS(effective_message=message, effective_user=NS(id=MEERA)), sent.context))
    assert guard.OFFENSIVE in sent.see(MEERA) and not (tmp_path / "files").exists() and sent.to(LEAD)[1:] == []


def test_a_flood_is_stopped_with_one_answer(chat):
    user = NS(id=MEERA, full_name="Meera", username=None)
    update = NS(effective_user=user, effective_message=NS(text="hello"))
    for _ in range(bot.TAPS_A_MINUTE):
        asyncio.run(bot.only_registered(update, chat.context))
    for _ in range(5):
        with pytest.raises(ApplicationHandlerStop):
            asyncio.run(bot.only_registered(update, chat.context))
    assert len(chat.to(MEERA)) == 1 and "a lot at once" in chat.to(MEERA)[0]


def test_admins_hear_who_used_a_join_link(chat):
    code = chat.db.execute("SELECT invite_code FROM people WHERE name = 'Anand'").fetchone()[0]
    chat.knock(f"/start {code}", who=ANAND, name="Somebody Else")
    assert "👋 Anand joined, from the Telegram account Somebody Else (username asha)" in chat.last(LEAD).text


def test_a_strangers_rude_name_is_not_shown(chat):
    chat.knock("/start", name="Fuck You")
    assert "“Someone (name hidden)” wants to use the bot" in chat.last(LEAD).text


@pytest.mark.parametrize("program", ["<a href=evil.example>Sign in</a>", "A<B", "<5V", "R&D"])
@pytest.mark.parametrize("page", [None, "https://t.me/some_bot?startapp=1"])
def test_a_program_name_is_never_read_as_formatting(sent, monkeypatch, program, page):
    """It would put somebody's link in the bot's own message, or Telegram would refuse the message and the ticket never arrive."""
    monkeypatch.setattr(bot.web, "ticket_page", lambda ticket_id: page)
    [ticket_id] = [row["id"] for row in sent.db.execute("SELECT id FROM tickets")]
    after = bot.tk.Ticket.model_validate_json(store.get(sent.db, ticket_id)["ticket"]).model_copy(update={"project_code": program})
    store.edit(sent.db, ticket_id, after, store.by_telegram(sent.db, LEAD)["id"], owner=store.by_telegram(sent.db, MEERA))
    for person in (LEAD, MEERA):
        text = bot.card_for(sent.context, ticket_id, store.by_telegram(sent.db, person))[0]
        assert bot.esc(program.upper()) in text
        assert set(re.findall("<.*?>", text)) <= {"<b>", "</b>", "<blockquote expandable>", "</blockquote>", f'<a href="{page}">', "</a>"}


def test_the_bot_restarts_itself_only_when_it_hangs(monkeypatch):
    """A dashboard that is full, or shuts the door on visitors, is not hanging: strangers must not be able to restart the bot."""
    hangs, gone, shut = bot.httpx.ReadTimeout("hangs"), bot.httpx.ConnectError("gone"), [bot.httpx.ReadError("reset"), bot.httpx.RemoteProtocolError("closed")]
    ended, answers = [], [200] * 3 + [hangs] * 3 + [503] * bot.HANGS + shut * bot.HANGS + [hangs, gone, 500, hangs, gone] * (bot.HANGS // 5)

    def get(url, **__):
        if isinstance(answer := answers.pop(0), Exception):
            raise answer
        return bot.httpx.Response(answer, request=bot.httpx.Request("GET", url))

    monkeypatch.setattr(bot, "time", NS(sleep=lambda _: None, monotonic=lambda: 100.0))
    monkeypatch.setattr(bot.httpx, "get", get)
    monkeypatch.setattr(bot.os, "_exit", ended.append)
    monkeypatch.setattr(bot, "shorten_log", lambda: None)
    bot.watch(NS(bot_data={"pulse": 90.0}))
    assert ended == [1] and answers == []


def test_the_log_never_fills_the_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(bot.store, "HERE", tmp_path)
    monkeypatch.setattr(bot.sys, "stdout", None)  # put back after the test, like the next one
    monkeypatch.setattr(bot.sys, "stderr", None)
    bot.log_to_file()
    with bot.sys.stdout as log:
        print("kept")
        bot.shorten_log()
        assert (tmp_path / "bot.log").read_text() == "kept\n"
        print("x" * 5_000_001)
        bot.shorten_log()
        print("after")
        assert (tmp_path / "bot.log").read_text() == "after\n"


def test_news_does_not_wait_for_hundreds_of_old_messages(sent, monkeypatch):
    """After a restart every message is written again. That takes minutes, a few at a time."""
    for number in range(50):
        store.set_card(sent.db, store.add_draft(sent.db, 1, "old", 1), 1, message_id=1000 + number)
    sent.db.execute("UPDATE cards SET stale = 1")
    written = AsyncMock()
    monkeypatch.setattr(bot, "refresh", written)
    sent.deliver()
    assert [call.args[2] for call in written.await_args_list] == list(range(51, 31, -1)), "the newest first"


def test_everything_people_send_has_an_answer():
    handlers = []
    bot.listen_to(NS(add_handler=lambda handler, group=0: group == 0 and handlers.append(handler), add_error_handler=lambda handler: None))

    def answers(**message):
        sender = {"id": MEERA, "type": "private", "is_bot": False, "first_name": "Meera"}
        update = Update.de_json({"update_id": 1, "message": {"message_id": 1, "date": 1, "chat": sender, "from": sender} | message}, NS(username="test_bot", defaults=None))
        return next((handler.callback for handler in handlers if handler.check_update(update) not in (None, False)), None)

    def command(text):
        return answers(text=text, entities=[{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}])

    file = {"file_id": "a", "file_unique_id": "a", "duration": 1, "width": 1, "height": 1, "length": 1}
    assert [command(text) for text in ("/start", "/start abc", "/help", "/tickets", "/Dashboard", "/today", "/recap", "/reminders off")] == [
        bot.start, bot.start, bot.start, bot.start, bot.dashboard, bot.on_command, bot.on_command, bot.on_command]  # fmt: skip
    assert [answers(text="hello"), answers(voice=file), answers(audio=file), answers(photo=[file]), answers(document=file)] == [
        bot.on_text, bot.on_voice, bot.on_voice, bot.on_file, bot.on_file]  # fmt: skip
    assert [answers(video=file), answers(video_note=file)] == [bot.on_video, bot.on_video]
    sticker = file | {"is_animated": False, "is_video": False, "type": "regular"}
    assert [answers(sticker=sticker), answers(location={"longitude": 1, "latitude": 1})] == [bot.start, bot.start]
    assert answers(delete_chat_photo=True) is None  # Telegram's own notes about the chat


# --- saying how far it is ---------------------------------------------------


@pytest.fixture
def two(sent):
    """Meera has #1 "Check pin 14" and #2 "Close timing". `two.pick` taps one of the tickets the bot offers."""
    sent.ticket.title, sent.ticket.details = "Close timing", "Close timing on the channelizer."
    sent.voice()
    sent.tap("Send to Meera", sent.last(LEAD))

    def pick(name, on, who=MEERA):
        query = NS(data=on.buttons[name], from_user=NS(id=who), message=on.message, answer=AsyncMock())
        asyncio.run(bot.on_pick(NS(callback_query=query), sent.context))
        sent.toast = query.answer.await_args.args[0] if query.answer.await_args.args else None

    def says(words, reply_to=None, who=MEERA):
        sent.heard = words
        return sent.voice(who=who, reply_to=reply_to)

    sent.pick, sent.says = pick, says
    sent.status = lambda: [sent.row(ticket_id)["status"] for ticket_id in (1, 2)]
    return sent


def test_all_four_steps_can_be_tapped_and_a_blocked_one_asks_why(sent):
    card = sent.last(MEERA)
    sent.tap("In progress", card, MEERA), sent.tap("Blocked", card, MEERA)
    question = sent.last(MEERA)
    assert sent.row()["status"] == "blocked" and "What are you waiting for?" in question.text
    sent.text("The new clock board", question, MEERA)
    assert sent.row()["blocked_reason"] == "The new clock board" and len(sent.bot.visible(MEERA)) == 1
    assert first_line(sent.last(LEAD)) == "⛔ Meera is blocked: The new clock board"
    sent.tap("To do", sent.last(MEERA), MEERA)
    assert sent.row()["status"] == "assigned" and sent.row()["blocked_reason"] is None
    sent.tap("Done", sent.last(MEERA), MEERA), sent.tap("Not done yet", sent.last(MEERA), MEERA)
    assert sent.row()["status"] == "in_progress"


@pytest.mark.parametrize("spoken", [True, False])
def test_an_engineer_moves_tickets_by_saying_so(two, spoken):
    say = two.says if spoken else lambda words: two.text(words, who=MEERA)
    message = say("Move ticket no. 1 to in progress")
    assert two.status() == ["in_progress", "assigned"] and two.bot.chats[MEERA][message.message_id].reactions[-1] == "👍"
    assert two.last(MEERA).text == "▶️ K7-1 Check pin 14: in progress"
    say("1 is done and 2 is blocked because the licence expired")
    assert two.status() == ["done", "blocked"] and two.row(2)["blocked_reason"] == "The licence expired"
    assert {"✅ Meera finished this", "⛔ Meera is blocked: The licence expired"} <= {first_line(card) for card in two.bot.visible(LEAD)}


def test_this_ticket_is_the_one_replied_to(two):
    two.says("It's done, the report is on the server.", reply_to=two.ping)
    assert two.status() == ["done", "assigned"]
    assert "the report is on the server" in two.db.execute("SELECT text FROM history WHERE kind = 'comment' AND ticket_id = 1").fetchone()[0].lower()


def test_when_it_could_be_either_the_bot_asks_and_changes_nothing(two):
    two.says("This ticket is done")
    question = two.last(MEERA)
    assert two.status() == ["assigned", "assigned"] and "Which ticket is done?" in question.text
    assert list(question.buttons) == ["Done: K7-1 Check pin 14", "Done: K7-2 Close timing", "Something else"]
    two.pick("Done: K7-2 Close timing", question)
    assert two.status() == ["assigned", "done"] and question not in two.bot.visible(MEERA)
    two.says("It is done")
    assert two.status() == ["done", "done"], "only one was left"


def test_the_program_may_be_said_with_the_number_but_only_the_right_one(two):
    store.update(two.db, 2, ticket=Ticket.model_validate_json(two.row(2)["ticket"]).model_copy(update={"project_code": "Orion"}).model_dump_json())
    two.says("K7 2 is done")
    assert two.status() == ["assigned", "assigned"] and "I can't find a ticket K7-2 among yours, so I changed nothing." in two.last(MEERA).text
    two.says("Orion 2 is done")
    assert two.status() == ["assigned", "done"] and two.last(MEERA).text == "✅ ORION-2 Close timing: done"


def test_the_old_name_of_a_program_still_finds_the_ticket(two):
    store.rename_program(two.db, "K7", "Vega", 1)
    two.says("K7 2 is done")
    assert two.status() == ["assigned", "done"] and two.last(MEERA).text == "✅ VEGA-2 Close timing: done"
    assert bot.by_number(two.db, store.by_telegram(two.db, LEAD), "K7-1, high priority").row["id"] == 1 == bot.by_number(two.db, store.by_telegram(two.db, LEAD), "Vega 1, high priority").row["id"]
    card = bot.card_for(two.context, 1, store.by_telegram(two.db, MEERA))[0]
    assert "VEGA-1" in card and "renamed" not in card


@pytest.mark.parametrize("words", ["Ticket 7 is done", "1 and 7 are done"])
def test_a_number_that_is_not_theirs_changes_nothing(two, words):
    two.says(words)
    assert two.status() == ["assigned", "assigned"] and "I can't find a ticket #7 among yours, so I changed nothing." in two.last(MEERA).text


def test_nobody_moves_or_even_sees_a_colleagues_ticket(two):
    two.db.execute("UPDATE people SET telegram_id = 333, invite_code = NULL WHERE name = 'Anand'")
    two.says("Ticket 1 is done", who=ANAND)
    assert two.status() == ["assigned", "assigned"] and "can't find" in two.last(ANAND).text and "pin 14" not in two.last(ANAND).text


def test_an_admin_does_not_say_how_far_their_engineer_is_but_can_send_finished_work_back(two):
    two.db.execute("UPDATE people SET role = 'admin' WHERE name = 'Lead'")
    two.says("Ticket 1 is done.", who=LEAD)
    assert two.status() == ["assigned", "assigned"] and "only Meera can say how far it is" in two.last(LEAD).text
    two.says("Ticket 1 is done.", who=MEERA)
    two.says("Put ticket 1 back to to do", who=LEAD)
    assert two.status() == ["assigned", "assigned"]


def test_a_super_admin_can_say_it_too_but_a_note_with_more_in_it_stays_a_new_ticket(two):
    two.says("Ticket 1 is done.", who=LEAD)
    assert two.status() == ["done", "assigned"] and two.row(3) is None
    two.says("Ticket 2 is done. Meera, write the test report.", who=LEAD)
    assert two.status() == ["done", "assigned"] and two.row(3)["status"] == "draft"


def test_a_project_manager_does_not_move_someone_elses_work(two):
    two.db.execute("UPDATE people SET role = 'manager' WHERE name = 'Lead'")
    two.says("Ticket 1 is done.", who=LEAD)
    assert two.status() == ["assigned", "assigned"] and "only Meera can say how far it is" in two.last(LEAD).text


def test_done_said_by_someone_else_is_a_comment(two):
    two.says("It's done.", reply_to=two.bot.visible(LEAD)[0], who=LEAD)
    assert two.status() == ["assigned", "assigned"] and "💬 Lead: It's done." in {first_line(card) for card in two.bot.visible(MEERA)}


def test_a_voice_note_without_words_says_what_was_wrong(two):
    two.trouble = "There was no sound in it."
    two.says("")
    assert two.last(MEERA).text.startswith("🔇 I couldn't turn that voice note into text, so nothing was changed. There was no sound in it.")
    two.says("", reply_to=two.ping, who=MEERA)
    assert not two.db.execute("SELECT 1 FROM history WHERE kind = 'comment'").fetchone()


def test_unclear_sound_is_checked_before_anything_changes(two):
    two.trouble = "The sound wasn't clear: a lot of noise, or a faint voice."
    two.says("Ticket 1 is done")
    question = two.last(MEERA)
    assert two.status() == ["assigned", "assigned"] and "wasn't clear" in question.text and "Is this right?" in question.text
    two.pick("Something else", question)
    assert two.status() == ["assigned", "assigned"] and "Nothing was changed" in two.toast
    two.says("The FIFO is full at 250 MHz", reply_to=two.ping)
    assert "didn't add it to ticket K7-1" in two.last(MEERA).text and not two.db.execute("SELECT 1 FROM history WHERE kind = 'comment'").fetchone()
    two.says("Meera, check pin 14.", who=LEAD)
    assert two.row(3)["status"] == "draft" and "⚠️ The sound wasn't clear" in two.last(LEAD).text


def comments(chat):
    return [tuple(row) for row in chat.db.execute("SELECT ticket_id, text FROM history WHERE kind = 'comment'")]


@pytest.mark.parametrize("typed", [False, True])
def test_words_that_fit_no_ticket_go_on_the_one_they_tap(two, typed):
    words = "My board is dead, I cannot continue"
    two.text(words, who=MEERA) if typed else two.says(words)
    question = two.last(MEERA)
    assert "Which ticket is this for?" in question.text and two.status() == ["assigned", "assigned"] and comments(two) == []
    assert list(question.buttons) == ["Add to K7-1: Check pin 14", "Add to K7-2: Close timing", "➕ New ticket for me"]
    again = NS(buttons=question.buttons, message=question.message)
    two.pick("Add to K7-2: Close timing", question)
    two.pick("Add to K7-2: Close timing", again)  # a second tap before the buttons are gone
    assert comments(two) == [(2, words)] and two.status() == ["assigned", "assigned"]
    assert question.text == "💬 Added to ticket K7-2: Close timing\nLead gets it in Telegram." and question.buttons == {}
    assert f"💬 Meera: {words}" in two.last(LEAD).text


def test_a_few_words_only_show_the_ticket_they_tap(two):
    two.says("Thanks a lot")
    question = two.last(MEERA)
    assert "I need two things: which ticket, and how far it is" in question.text
    two.pick("K7-1 Check pin 14", question)
    assert "Ticket K7-1: Check pin 14" in two.last(MEERA).text and "In progress" in two.last(MEERA).buttons and comments(two) == []


def test_what_does_not_belong_on_the_board_is_not_added_by_a_tap(two):
    two.says("The fucking board is dead again")
    question = two.last(MEERA)
    two.pick("Add to K7-1: Check pin 14", question)
    assert comments(two) == [] and guard.OFFENSIVE in two.see(MEERA)


@pytest.mark.parametrize(("words", "button"), [("My board is dead, I cannot continue", "Add to K7-1: Check pin 14"), ("I am stuck, the licence expired", "Blocked: K7-1 Check pin 14")])
def test_the_buttons_still_work_after_words_that_could_not_be_checked(two, monkeypatch, words, button):
    two.says(words)
    question, judge = two.last(MEERA), guard.judge
    tapped = NS(buttons=question.buttons, message=question.message)
    monkeypatch.setattr(bot, "CHECK_AGAIN", [0])
    monkeypatch.setattr(guard, "judge", lambda text: "unchecked")
    two.pick(button, tapped)
    assert guard.UNCHECKED in two.see(MEERA) and question in two.bot.visible(MEERA) and comments(two) == [] and two.status() == ["assigned", "assigned"]
    monkeypatch.setattr(guard, "judge", judge)
    two.pick(button, tapped)
    assert comments(two) == [(1, words)] or two.row()["blocked_reason"] == "The licence expired"
    assert question not in two.bot.visible(MEERA) or question.buttons == {}


def test_a_status_said_with_the_words_of_one_title_is_confirmed_with_one_tap(two):
    two.says("I finished the close timing")
    question = two.last(MEERA)
    assert "Mark K7-2 as done?" in question.text and two.status() == ["assigned", "assigned"]
    assert list(question.buttons) == ["Done: K7-2 Close timing", "Just a message on K7-2"]
    two.pick("Done: K7-2 Close timing", question)
    assert two.status() == ["assigned", "done"] and comments(two) == []


def test_what_else_they_said_stays_with_the_status_they_confirm(two):
    two.says("I am stuck on the close timing, the licence expired")
    two.pick("Blocked: K7-2 Close timing", two.last(MEERA))
    assert two.status() == ["assigned", "blocked"] and two.row(2)["blocked_reason"] == "The licence expired"
    assert "What are you waiting for?" not in two.last(MEERA).text


def test_the_reason_stays_when_the_bot_asks_which_ticket_is_blocked(two):
    two.says("I am stuck, the licence expired")
    question = two.last(MEERA)
    assert "Which ticket is blocked?" in question.text
    two.pick("Blocked: K7-1 Check pin 14", question)
    assert two.row()["blocked_reason"] == "The licence expired"


def test_the_card_of_a_ticket_that_waited_comes_back_with_its_buttons(two):
    two.pick("Blocked: K7-1 Check pin 14", (two.says("I am stuck, waiting for K7-2"), two.last(MEERA))[1])
    two.says("Ticket 2 is done", who=MEERA)
    store.set_status(two.db, 2, "in_progress", 2), store.set_status(two.db, 2, "done", 1)
    two.deliver()
    card = next(entry for entry in reversed(two.bot.visible(MEERA)) if "K7-1:" in entry.text)
    assert first_line(card) == "✅ K7-2 is done. K7-1 was waiting for it." and not card.silent
    two.tap("In progress", card, MEERA)
    assert two.row(1)["status"] == "in_progress"


def test_saying_it_updates_the_evening_message(day):
    store.set_status(day.db, 1, "in_progress", 2)
    day.round("evening")
    message = day.last(MEERA)
    assert "“1 is done” or “1 is blocked, the board is missing”" in message.text
    day.heard = "Still working on 1"
    day.voice(who=MEERA)
    assert "👍 Thanks, noted" in message.text and message.buttons == {} and day.row()["status"] == "in_progress"


def test_where_telegram_refuses_to_edit_a_new_card_takes_the_old_ones_place(sent, monkeypatch):
    async def refuse(*_, **__):
        raise BadRequest("Message can't be edited")

    monkeypatch.setattr(sent.bot, "edit_message_text", refuse)
    sent.tap("In progress", sent.ping, MEERA)
    [card] = sent.bot.visible(MEERA)
    assert card is not sent.ping and list(card.buttons) == GOING and len(sent.bot.visible(LEAD)) == 1


# --- careless input ----------------------------------------------------------


def test_a_deadline_that_is_over_is_said_on_the_card_and_asked_for(chat):
    chat.heard, chat.ticket = "Meera, check pin 14 on the K7 by yesterday, high priority.", chat.ticket.model_copy(update={"due_date": None})
    chat.voice()
    assert "⚠️ “yesterday” is already over, so there is no due date yet. Say a new one: “K7-1, by Friday”." in chat.last(LEAD).text
    assert "You didn't say" not in chat.last(LEAD).text  # they did


def test_a_ticket_that_waited_until_its_day_was_over_is_not_sent_without_a_new_one(chat):
    due = chat.ticket.due_date
    chat.ticket = chat.ticket.model_copy(update={"due_date": date(2026, 11, 30)})
    chat.voice()
    chat.tap("Send to Meera", chat.last(LEAD))
    assert chat.toast == "30 November 2026 is already over. Please change the due date."
    assert chat.to(MEERA) == [] and chat.row()["status"] == "draft"
    chat.ticket = chat.ticket.model_copy(update={"due_date": due})
    chat.text("by the 24th", chat.last(LEAD))
    chat.tap("Send to Meera", chat.last(LEAD))
    assert len(chat.to(MEERA)) == 1


def test_changing_a_sent_ticket_to_a_day_that_is_over_asks_for_another(sent):
    sent.tap("Edit", sent.receipt)
    sent.text("Change the date to yesterday", sent.last(LEAD))
    assert "“yesterday” is already over. When is it due?" in sent.last(LEAD).text
    assert sent.now().due_date == date(2026, 12, 24) and len(sent.to(MEERA)) == 1

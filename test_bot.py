"""Bot flow with a fake Telegram and fake models."""

import asyncio
import socket
import time
from datetime import date
from itertools import count
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest, Forbidden, TimedOut
from telegram.ext import ApplicationHandlerStop

import bot
import store
from ticket import Ticket

LEAD, MEERA, ANAND, STRANGER = 111, 222, 333, 999
SPOKEN = "Meera, check pin 14 on the K7 board by Thursday, high priority."


@pytest.fixture
def chat(monkeypatch, tmp_path):
    """Records everything the bot sends; `chat.ticket` is what the model will write next."""
    monkeypatch.setattr(store, "HERE", tmp_path)
    db = store.open_db(":memory:")
    team = tmp_path / "people.csv"
    team.write_text("name,role\nLead,admin\nMeera,\nAnand,\n", encoding="utf-8")
    store.import_people(db, team)
    db.execute("UPDATE people SET telegram_id = 111, invite_code = NULL WHERE name = 'Lead'")
    db.execute("UPDATE people SET telegram_id = 222, invite_code = NULL WHERE name = 'Meera'")

    ids = count(1)
    self = NS(db=db, sent=[], heard=SPOKEN, asked=[], blocked=set(), offline=set())
    self.ticket = Ticket(
        title="Check pin 14", project_code="K7", owner="Meera", priority="P1",
        due_date=date(2026, 12, 24), details="Check pin 14 on the K7 board.",
    )  # fmt: skip

    async def send_message(to, text, **options):
        if to in self.offline:
            raise TimedOut()
        if to in self.blocked:
            raise Forbidden("bot was blocked by the user")
        sent = NS(message_id=next(ids), text=text)
        markup = options.get("reply_markup")
        buttons = {b.text: b.callback_data for row in getattr(markup, "inline_keyboard", []) for b in row}
        self.sent.append(NS(to=to, text=text, message=sent, buttons=buttons))
        return sent

    self.answer_later = lambda words, reply_to, who=LEAD: bot.on_text(
        NS(effective_message=NS(text=words, reply_to_message=reply_to.message), effective_user=NS(id=who)), self.context
    )
    self.bot = NS(send_message=send_message, send_chat_action=AsyncMock(), delete_message=AsyncMock(), username="test_bot")
    self.context = NS(bot=self.bot, bot_data={"db": db})

    def voice(seconds=10, who=LEAD, reply_to=None):
        note = NS(message_id=next(ids), text=None, voice=NS(duration=seconds, get_file=AsyncMock(return_value=NS(download_to_memory=AsyncMock()))), audio=None)
        note.reply_to_message = reply_to and reply_to.message
        asyncio.run(bot.on_voice(NS(effective_message=note, effective_user=NS(id=who)), self.context))
        return note

    def text(words, reply_to=None, who=LEAD):
        message = NS(text=words, reply_to_message=reply_to and reply_to.message)
        asyncio.run(bot.on_text(NS(effective_message=message, effective_user=NS(id=who)), self.context))

    def tap(name, on, who=LEAD):
        query = NS(data=on.buttons[name], from_user=NS(id=who), message=on.message, answer=AsyncMock(), edit_message_reply_markup=AsyncMock())
        self.query = query
        asyncio.run(bot.on_button(NS(callback_query=query), self.context))
        return query

    def knock(words, who=STRANGER, name="Asha R"):
        message = NS(text=words)
        with pytest.raises(ApplicationHandlerStop):
            asyncio.run(bot.only_registered(NS(effective_user=NS(id=who, full_name=name, username="asha"), effective_message=message), self.context))

    def write_ticket(source, words, today, speaker, before=None, correction=""):
        self.asked.append((source, before, correction))
        return self.ticket.model_copy()

    monkeypatch.setattr(bot.tk, "transcribe", lambda audio, words: (self.heard, []))
    monkeypatch.setattr(bot.tk, "write_ticket", write_ticket)
    monkeypatch.setattr(bot.tk, "warm_up", lambda: None)
    self.voice, self.text, self.tap, self.knock = voice, text, tap, knock
    self.row = lambda ticket_id=1: store.get(db, ticket_id)
    self.now = lambda: Ticket.model_validate_json(self.row()["ticket"])
    self.to = lambda who: [s.text for s in self.sent if s.to == who]
    self.last = lambda who: [s for s in self.sent if s.to == who][-1]
    self.deliver = lambda: asyncio.run(bot.deliver(self.context))
    return self


@pytest.fixture
def sent(chat):
    """A ticket Meera already has. `chat.ping` is their message, `chat.receipt` is the lead's."""
    chat.voice()
    chat.tap("Send to Meera", chat.sent[1])
    chat.ping, chat.receipt = chat.last(MEERA), chat.last(LEAD)
    return chat


# --- a new ticket -----------------------------------------------------------


def test_spoken_words_come_back_as_text(chat):
    chat.voice()
    assert chat.sent[0].to == LEAD and chat.sent[0].text == f"Heard, for ticket #1:\n{SPOKEN}"


def test_confirmed_ticket_reaches_the_named_person_privately(chat):
    note = chat.voice()
    assert chat.to(MEERA) == [] and "⚠️" not in chat.sent[1].text
    assert "Meera has no open tickets right now" in chat.sent[1].text
    chat.bot.delete_message.assert_not_awaited()

    chat.tap("Send to Meera", chat.sent[1])
    [ping] = [s for s in chat.sent if s.to == MEERA]
    for part in ("New ticket from Lead", "Ticket #1: Check pin 14", "Priority: P1", "Thu 24 Dec 2026", "Assigned: "):
        assert part in ping.text
    assert list(ping.buttons) == ["Start", "Blocked", "Done", "View and discuss on dashboard"]
    assert chat.row()["status"] == "assigned" and chat.row()["source"] == SPOKEN
    chat.bot.delete_message.assert_awaited_once_with(LEAD, note.message_id)
    assert "sent to Meera" in chat.to(LEAD)[-1]


def test_tapping_send_twice_sends_once(chat):
    chat.voice()
    chat.tap("Send to Meera", chat.sent[1])
    chat.tap("Send to Meera", chat.sent[1])
    assert len(chat.to(MEERA)) == 1


def test_only_admins_raise_tickets_by_voice(chat):
    chat.voice(who=MEERA)
    assert chat.row() is None and "Only admins" in chat.to(MEERA)[-1]


@pytest.mark.parametrize("owner", [None, "Suresh", "Meera and Anand"])
def test_unclear_owner_is_asked_not_guessed(chat, owner):
    chat.ticket.owner = owner
    chat.voice()
    chat.tap("Confirm", chat.sent[1])
    assert chat.row()["status"] == "new" and chat.to(MEERA) == []
    question = chat.sent[-1]
    assert set(question.buttons) == {"Lead (0 open)", "Meera (0 open)", "Anand (0 open)"}
    chat.tap("Meera (0 open)", question)
    assert chat.row()["status"] == "assigned" and "Owner: Meera" in chat.to(MEERA)[0]


def test_owner_question_can_be_answered_by_name(chat):
    chat.ticket.owner = None
    chat.voice()
    chat.tap("Confirm", chat.sent[1])
    question = chat.sent[-1]
    chat.text("Suresh", question)
    assert "don't know which person" in chat.to(LEAD)[-1]
    chat.text("Meera", question)
    assert chat.row()["status"] == "assigned" and len(chat.to(MEERA)) == 1


def test_reassign_before_sending(chat):
    chat.voice()
    summary = chat.sent[1]
    query = chat.tap("Reassign", summary)
    names = {b.text: b.callback_data for row in query.edit_message_reply_markup.await_args.args[0].inline_keyboard for b in row}
    summary.buttons.update(names)
    chat.tap("Anand (0 open)", summary)
    assert chat.now().owner == "Anand" and chat.row()["status"] == "draft"
    chat.tap("Send to Anand", chat.sent[-1])
    assert chat.row()["owner_id"] == store.match(store.people(chat.db), "Anand")["id"] and chat.to(MEERA) == []


def test_lost_detail_is_shown_to_the_lead(chat):
    chat.ticket.title, chat.ticket.details = "Check pin", "Check the pin on the K7 board."
    chat.voice()
    assert "Heard, but not in the ticket: 14" in chat.sent[1].text


def test_unspoken_priority_is_asked_and_reply_corrects_the_ticket(chat):
    chat.ticket.priority = None
    chat.voice()
    assert "didn't hear a priority" in chat.sent[-1].text
    chat.ticket.priority = "P2"
    chat.text("P2", chat.sent[-1])
    assert chat.asked[-1][2] == "P2" and "Priority: P2" in chat.sent[-1].text and "Priority: none → P2" in chat.sent[-1].text


def test_spoken_edit_changes_the_same_ticket_and_every_voice_note_is_deleted(chat):
    first = chat.voice()
    chat.tap("Edit", chat.sent[1])
    chat.heard = "Pin 40, not 14."
    chat.ticket.title, chat.ticket.details = "Check pin 40", "Check pin 40 on the K7 board."
    second = chat.voice(reply_to=chat.sent[-1])
    source, before, correction = chat.asked[-1]
    assert (source, before.title, correction) == (SPOKEN, "Check pin 14", "Pin 40, not 14.")
    assert chat.sent[-2].text == "Heard, for ticket #1:\nPin 40, not 14."
    assert "Title: Check pin 14 → Check pin 40" in chat.sent[-1].text and "⚠️" not in chat.sent[-1].text
    assert chat.row(2) is None  # changed, not added
    chat.tap("Send to Meera", chat.sent[-1])
    assert [call.args for call in chat.bot.delete_message.await_args_list] == [(LEAD, first.message_id), (LEAD, second.message_id)]


def test_edit_that_changes_nothing_says_so(chat):
    chat.voice()
    chat.tap("Edit", chat.sent[1])
    chat.text("mumble", chat.sent[-1])
    assert "couldn't find a change" in chat.to(LEAD)[-1] and chat.row()["status"] == "draft"


def test_old_version_cannot_be_confirmed_after_an_edit(chat):
    chat.voice()
    old = chat.sent[1]
    chat.tap("Edit", old)
    chat.ticket.title = "Check pin 40"
    chat.text("Pin 40, not 14", chat.sent[-1])
    chat.tap("Send to Meera", old)
    assert chat.row()["status"] == "draft" and chat.to(MEERA) == []


def test_two_corrections_at_once_are_both_applied(chat, monkeypatch):
    chat.voice()

    def slow(source, words, today, speaker, before=None, correction=""):
        time.sleep(0.05)
        return before.model_copy(update={"details": f"{before.details} {correction}"})

    monkeypatch.setattr(bot.tk, "write_ticket", slow)

    async def both():
        await asyncio.gather(chat.answer_later("Use the new probe.", chat.sent[1]), chat.answer_later("Log the result.", chat.sent[1]))

    asyncio.run(both())
    assert "Use the new probe." in chat.now().details and "Log the result." in chat.now().details


def test_ticket_cannot_be_sent_while_a_correction_is_being_written(chat):
    chat.voice()

    async def send_while_writing():
        async with bot.WRITING[1]:
            query = NS(data=chat.sent[1].buttons["Send to Meera"], from_user=NS(id=LEAD), message=chat.sent[1].message, answer=AsyncMock())
            await bot.on_button(NS(callback_query=query), chat.context)
            assert "still writing" in query.answer.await_args.args[0]

    asyncio.run(send_while_writing())
    assert chat.row()["status"] == "draft" and chat.to(MEERA) == []


def test_correction_that_arrives_after_cancelling_is_not_kept(chat):
    chat.voice()
    chat.tap("Cancel", chat.sent[1])
    asyncio.run(bot.draft(chat.context, store.by_telegram(chat.db, LEAD), 1, "Pin 40"))
    assert "was cancelled" in chat.sent[-1].text and chat.row()["revision"] is None and chat.now().title == "Check pin 14"


def test_ticket_cancelled_or_changed_during_a_correction_stays_that_way(sent, monkeypatch):
    def cancelled_meanwhile(source, words, today, speaker, before=None, correction=""):
        store.set_status(sent.db, 1, "cancelled", 1)
        return before.model_copy(update={"owner": "Anand"})

    monkeypatch.setattr(bot.tk, "write_ticket", cancelled_meanwhile)
    sent.tap("Edit", sent.receipt)
    sent.text("Give it to Anand", sent.last(LEAD))
    assert "cancelled while I was writing" in sent.last(LEAD).text and sent.row()["revision"] is None
    sent.tap("Save changes", next(m for m in reversed(sent.sent) if "Save changes" in m.buttons))
    assert sent.row()["status"] == "cancelled"


def test_owner_named_after_the_ticket_was_cancelled_gets_nothing(chat, monkeypatch):
    chat.ticket.owner = None
    chat.voice()
    chat.tap("Confirm", chat.sent[1])
    question = chat.sent[-1]
    monkeypatch.setattr(bot.tk, "transcribe", lambda *_: (store.set_status(chat.db, 1, "cancelled", 1) and "Meera", []))
    chat.voice(reply_to=question)
    assert chat.row()["status"] == "cancelled" and chat.to(MEERA) == []


def test_draft_that_never_arrived_is_shown_again_by_a_reply(chat):
    chat.voice()
    chat.db.execute("UPDATE tickets SET draft_message_id = NULL")
    chat.text("Try again", chat.sent[0])
    assert "Send to Meera" in chat.sent[-1].buttons


def test_ticket_that_could_not_be_written_is_tried_again_by_a_reply(chat, monkeypatch):
    works = bot.tk.write_ticket
    monkeypatch.setattr(bot.tk, "write_ticket", lambda *_: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        chat.voice()
    monkeypatch.setattr(bot.tk, "write_ticket", works)
    chat.text("Try again", chat.sent[0])
    assert chat.sent[-1].text.startswith("Ticket #1: Check pin 14") and chat.row(2) is None


def test_buttons_work_even_if_telegram_never_confirmed_showing_them(chat):
    chat.voice()
    chat.db.execute("UPDATE tickets SET draft_message_id = NULL")
    chat.tap("Send to Meera", chat.sent[1])
    assert chat.row()["status"] == "assigned"


def test_next_voice_note_is_a_new_ticket_even_in_an_old_question(chat):
    chat.ticket.priority = None
    chat.voice()
    question = chat.sent[-1]
    chat.tap("Send to Meera", chat.sent[1])
    chat.voice(reply_to=question)
    assert chat.row(2)["status"] == "draft" and len(chat.to(MEERA)) == 1
    chat.text("P1", question)  # typed, it can only be the late answer
    assert chat.asked[-1][2] == "P1" and chat.row(3) is None


def test_note_without_a_task_is_asked_about(chat):
    chat.ticket.title = "No task heard"
    chat.voice()
    assert "didn't hear a task" in chat.sent[-1].text


def test_cancel_keeps_the_voice_note(chat):
    chat.voice()
    chat.tap("Cancel", chat.sent[1])
    assert chat.row()["status"] == "cancelled"
    chat.bot.delete_message.assert_not_awaited()


def test_dashboard_message_says_the_device_stays_signed_in(chat, monkeypatch):
    monkeypatch.setenv("DASHBOARD_URL", "http://board.test")
    asyncio.run(bot.dashboard(NS(effective_user=NS(id=LEAD)), chat.context))
    assert "http://board.test/login?t=" in chat.sent[0].text and chat.sent[0].text.endswith("signed in for 30 days at http://board.test")


@pytest.mark.parametrize("heard, seconds, reply", [("", 3, "couldn't hear"), (SPOKEN, 601, "over 10 minutes")])
def test_unusable_voice_notes_make_no_ticket(chat, heard, seconds, reply):
    chat.heard = heard
    chat.voice(seconds)
    assert chat.row() is None and reply in chat.sent[-1].text


def test_long_transcript_is_split_without_losing_text(chat):
    chat.heard = SPOKEN + " word" * 1500
    chat.voice()
    parts = [s.text for s in chat.sent[:-1]]
    assert "".join(parts) == f"Heard, for ticket #1:\n{chat.heard}" and max(map(len, parts)) <= 4096


# --- after it was sent ------------------------------------------------------


def test_progress_buttons_update_the_ticket_and_tell_the_requester(sent):
    sent.tap("Start", sent.ping, MEERA)
    assert sent.row()["status"] == "in_progress" and sent.row()["started_at"]
    before = len(sent.to(LEAD))
    sent.tap("Blocked", sent.ping, MEERA)
    question = next(s for s in sent.sent if s.to == MEERA and "waiting on" in s.text)
    sent.text("Waiting for the cal table", question, MEERA)
    assert (sent.row()["status"], sent.row()["blocked_reason"]) == ("blocked", "Waiting for the cal table")
    assert sent.to(LEAD)[before:] == ["Meera is blocked on ticket #1: Check pin 14", "Meera on ticket #1 (Check pin 14): Waiting for the cal table"]
    sent.tap("Done", sent.ping, MEERA)
    assert (sent.row()["status"], sent.row()["blocked_reason"]) == ("done", None)
    assert sent.to(LEAD)[-1] == "Meera finished ticket #1: Check pin 14"


def test_blocked_reason_can_be_spoken(sent):
    sent.tap("Blocked", sent.ping, MEERA)
    sent.heard = "Waiting for the cal table"
    sent.voice(who=MEERA, reply_to=next(s for s in sent.sent if "waiting on" in s.text))
    assert sent.row()["blocked_reason"] == "Waiting for the cal table" and sent.row(2) is None


def test_what_an_employee_says_is_never_deleted(sent):
    sent.bot.delete_message.reset_mock()
    sent.voice(who=MEERA, reply_to=sent.ping)
    sent.tap("Edit", sent.receipt)
    sent.ticket.title = "Check pin 40"
    spoken = sent.voice(reply_to=sent.last(LEAD))
    sent.tap("Save changes", sent.last(LEAD))
    sent.bot.delete_message.assert_awaited_once_with(LEAD, spoken.message_id)


def test_only_the_owner_can_change_progress(sent):
    sent.tap("Done", sent.ping, LEAD)
    assert sent.row()["status"] == "assigned"


def test_replies_go_back_and_forth(sent):
    sent.text("Which revision of the board?", sent.ping, MEERA)
    assert sent.to(LEAD)[-1] == "Meera on ticket #1 (Check pin 14): Which revision of the board?"
    sent.text("Rev 3", sent.last(LEAD))
    assert sent.to(MEERA)[-1] == "Lead on ticket #1 (Check pin 14): Rev 3"
    assert sent.row(2) is None and "Check pin 14" == sent.now().title


def test_sent_ticket_changes_only_after_save_and_the_owner_is_told(sent):
    sent.tap("Edit", sent.receipt)
    sent.ticket.title, sent.ticket.details = "Check pin 40", "Check pin 40 on the K7 board."
    sent.heard = "Pin 40, not 14"
    sent.voice(reply_to=sent.last(LEAD))
    assert sent.now().title == "Check pin 14" and len(sent.to(MEERA)) == 1
    sent.tap("Save changes", sent.last(LEAD))
    assert sent.now().title == "Check pin 40" and sent.row()["revision"] is None
    assert "Lead changed ticket #1" in sent.to(MEERA)[-1] and "pin 40" in sent.to(MEERA)[-1]


def test_sent_ticket_moved_to_someone_else_tells_both(sent):
    sent.db.execute("UPDATE people SET telegram_id = 333 WHERE name = 'Anand'")
    sent.tap("Edit", sent.receipt)
    sent.ticket.owner = "Anand"
    sent.text("Give it to Anand", sent.last(LEAD))
    sent.tap("Save changes", sent.last(LEAD))
    assert "You don't need to do it" in sent.to(MEERA)[-1] and "New ticket from Lead" in sent.to(ANAND)[-1]
    assert sent.last(MEERA).buttons == {}  # they can't open it any more


def test_discarded_change_leaves_the_ticket_alone(sent):
    sent.tap("Edit", sent.receipt)
    sent.ticket.title = "Check pin 40"
    sent.text("Pin 40", sent.last(LEAD))
    sent.tap("Discard", sent.last(LEAD))
    assert sent.now().title == "Check pin 14" and sent.row()["status"] == "assigned" and len(sent.to(MEERA)) == 1


def test_cancelling_a_sent_ticket_asks_first_and_tells_the_owner(sent):
    sent.tap("Cancel ticket", sent.receipt)
    assert sent.row()["status"] == "assigned"
    sent.tap("Yes, cancel it", sent.last(LEAD))
    assert sent.row()["status"] == "cancelled" and "Lead cancelled ticket #1" in sent.to(MEERA)[-1]
    sent.tap("Start", sent.ping, MEERA)
    assert sent.row()["status"] == "cancelled"


def test_file_sent_as_a_reply_is_kept_with_the_ticket(sent, tmp_path):
    async def download(into):
        into.write(b"scope picture")

    document = NS(file_name="../scope?.png", file_size=13, get_file=AsyncMock(return_value=NS(download_to_memory=download)))
    message = NS(document=document, photo=[], text=None, voice=None, audio=None, caption="Pin 14 is flat", reply_to_message=sent.ping.message)
    asyncio.run(bot.on_file(NS(effective_message=message, effective_user=NS(id=MEERA)), sent.context))
    assert (tmp_path / "files" / "1").read_bytes() == b"scope picture"
    assert "added a file" in sent.to(LEAD)[-2] and "Pin 14 is flat" in sent.to(LEAD)[-1]
    assert "/" not in sent.db.execute("SELECT name FROM files").fetchone()[0]


# --- who may do what --------------------------------------------------------


def test_an_employee_cannot_touch_someone_elses_ticket(sent):
    sent.db.execute("UPDATE people SET telegram_id = 333 WHERE name = 'Anand'")
    for button in sent.ping.buttons:
        sent.tap(button, sent.ping, ANAND)
    for button in sent.receipt.buttons:
        sent.tap(button, sent.receipt, ANAND)
        sent.tap(button, sent.receipt, MEERA)  # the owner may not edit or cancel it either
    sent.text("Let me see", sent.ping, ANAND)
    assert sent.row()["status"] == "assigned" and sent.row()["revision"] is None
    assert "Check pin" not in " ".join(sent.to(ANAND)) and "Let me see" not in " ".join(sent.to(LEAD) + sent.to(MEERA))


def test_nobody_can_edit_another_persons_draft(chat):
    chat.db.execute("UPDATE people SET role = 'admin' WHERE name = 'Meera'")
    chat.voice()
    chat.text("Pin 40", chat.sent[1], MEERA)
    chat.tap("Send to Meera", chat.sent[1], MEERA)
    assert chat.row()["source"] == SPOKEN and chat.row()["status"] == "draft"


def test_person_who_has_not_joined_gets_waiting_tickets_on_joining(chat):
    chat.ticket.owner = "Anand"
    chat.voice()
    chat.tap("Send to Anand", chat.sent[1])
    link = chat.to(LEAD)[-1].split("\n")[-1]
    assert link.startswith("https://t.me/test_bot?start=")
    code = f"/start {link.split('=')[1]}"
    chat.knock(code, ANAND)
    assert "you're connected" in chat.to(ANAND)[0] and "Ticket #1" in chat.to(ANAND)[1] and len(chat.to(ANAND)) == 2
    chat.knock(code, STRANGER)  # the link works once
    assert store.by_telegram(chat.db, STRANGER) is None


def test_stranger_waits_for_an_admin_and_gets_in_only_when_approved(chat):
    chat.knock("hello")
    assert "not registered" in chat.to(STRANGER)[-1]
    chat.knock("/start")
    chat.knock("/start")
    assert [t for t in chat.to(LEAD) if "Asha R (@asha) wants to use the bot" in t] and len(chat.to(LEAD)) == 1  # told once
    assert store.by_telegram(chat.db, STRANGER) is None
    store.approve(chat.db, STRANGER, store.add_person(chat.db, "Asha R"))
    chat.deliver()
    assert "You're in, Asha R" in chat.to(STRANGER)[-1] and store.by_telegram(chat.db, STRANGER)["role"] == ""


def test_a_second_copy_of_the_bot_refuses_to_start(monkeypatch):
    with socket.create_server(("127.0.0.1", 0)) as first:
        monkeypatch.setattr(bot.web, "PORT", first.getsockname()[1])
        with pytest.raises(SystemExit, match="already running"):
            bot.main()


# --- when Telegram fails ----------------------------------------------------


def test_requester_is_told_when_the_owner_blocked_the_bot(chat):
    chat.blocked.add(MEERA)
    chat.voice()
    chat.tap("Send to Meera", chat.sent[1])
    assert "tell them yourself" in chat.to(LEAD)[-1]


def test_ticket_comes_again_once_the_owner_unblocks_the_bot(chat):
    chat.blocked.add(MEERA)
    chat.voice()
    chat.tap("Send to Meera", chat.sent[1])
    chat.blocked.clear()
    for _ in range(2):
        asyncio.run(bot.start(NS(effective_user=NS(id=MEERA)), chat.context))
    assert len([text for text in chat.to(MEERA) if "New ticket from Lead" in text]) == 1


def test_messages_go_out_without_a_people_file(sent, monkeypatch, tmp_path):
    monkeypatch.setattr(store, "PEOPLE_FILE", tmp_path / "missing.csv")
    monkeypatch.setattr(bot, "CHECK_SECONDS", 0.01)
    store.comment(sent.db, 1, "Any news?", 1)
    with pytest.raises(TimeoutError):
        asyncio.run(asyncio.wait_for(bot.background(sent.context), 0.3))
    assert "Any news?" in sent.to(MEERA)[-1]


def test_failed_typing_indicator_does_not_lose_the_message(chat):
    chat.bot.send_chat_action.side_effect = TimedOut()
    chat.voice()
    assert chat.sent[1].text.startswith("Ticket #1")


def test_ticket_still_goes_out_when_telegram_refuses_the_delete(chat):
    chat.bot.delete_message.side_effect = BadRequest("message can't be deleted")
    chat.voice()
    chat.tap("Send to Meera", chat.sent[1])
    assert chat.row()["status"] == "assigned" and any("please delete it yourself" in t for t in chat.to(LEAD))


def test_ticket_waits_for_the_network_and_arrives_once(chat):
    chat.voice()
    chat.offline.add(MEERA)
    chat.tap("Send to Meera", chat.sent[1])
    assert "keep trying" in chat.to(LEAD)[-1] and chat.to(MEERA) == []
    chat.offline.clear()
    chat.deliver()
    chat.deliver()
    assert len(chat.to(MEERA)) == 1 and "New ticket from Lead" in chat.to(MEERA)[0]


def test_ticket_is_assigned_even_if_the_lead_loses_the_connection_after_tapping(chat):
    chat.voice()
    chat.offline.add(LEAD)
    with pytest.raises(TimedOut):
        chat.tap("Send to Meera", chat.sent[1])
    chat.deliver()
    assert chat.row()["status"] == "assigned" and len(chat.to(MEERA)) == 1


def test_a_tap_counts_even_if_telegram_drops_the_answer(sent):
    query = NS(data=sent.ping.buttons["Start"], from_user=NS(id=MEERA), message=sent.ping.message, answer=AsyncMock(side_effect=TimedOut()))
    asyncio.run(bot.on_button(NS(callback_query=query), sent.context))
    assert sent.row()["status"] == "in_progress"

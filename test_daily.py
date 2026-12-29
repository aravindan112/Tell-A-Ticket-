"""Which tickets the day's messages name, when they go out and what an admin can change."""

from datetime import date, datetime, timedelta

import pytest

import daily
import store
from ticket import IST, Ticket

TODAY = date(2026, 12, 23)  # a Wednesday
NOON = datetime(2026, 12, 23, 12, 0, tzinfo=IST)
REAL_DUE = daily.due


@pytest.fixture
def db(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "HERE", tmp_path)
    monkeypatch.setattr(daily, "due", REAL_DUE)
    db = store.open_db(":memory:")
    for n, (name, role) in enumerate((("Asha R", "super"), ("Mohan", "manager"), ("Ben", ""), ("Chitra", "")), 1):
        store.add_person(db, name, role)
        db.execute("UPDATE people SET telegram_id = ? WHERE id = ?", (n * 100, n))
    db.commit()
    return db


ASHA, MOHAN, BEN, CHITRA = 1, 2, 3, 4


def at(monkeypatch, days_ago=0, hour=10):
    monkeypatch.setattr(store, "now", lambda: (NOON.replace(hour=hour) - timedelta(days=days_ago)).isoformat(timespec="seconds"))


@pytest.fixture
def add(db, monkeypatch):
    def add(title="Fix the clock", owner=BEN, status="assigned", due=None, priority="P2", age=0, by=ASHA, parent=None, program="K7", reason=None):
        at(monkeypatch, age)
        ticket_id = store.add_draft(db, by, title, 0, parent)
        due_date = None if due is None else TODAY + timedelta(days=due)
        store.update(db, ticket_id, ticket=Ticket(title=title, details="", owner=None, project_code=program, priority=priority, due_date=due_date).model_dump_json())
        store.confirm(db, ticket_id)
        if owner:
            store.assign(db, ticket_id, store.person(db, owner), ASHA)
            for step in ("in_progress", status) if status in ("blocked", "done") else (status,):
                store.set_status(db, ticket_id, step, owner, reason if step == "blocked" else None)
        at(monkeypatch)
        return ticket_id

    return add


def someone(db, person_id):
    return store.person(db, person_id)


def text(made):
    return made[0][0]


# --- which tickets ----------------------------------------------------------


def test_the_ticket_to_do_first_is_first(db, add):
    rest = add(priority=None)
    new = add(priority="P1")
    working = add(status="in_progress", priority="P3")
    stuck = add(status="blocked", reason="the clock board")
    critical = add(priority="P0")
    now = add(due=0, priority="P3")
    late = add(due=-1, priority="P3")
    later_late = add(due=-1, priority="P1")
    add(status="done", due=-3)
    add(owner=CHITRA, due=-3)
    assert daily.in_order(db, BEN, TODAY) == [later_late, late, now, critical, stuck, working, new, rest]


def test_the_morning_message_shows_five_names_the_others_and_counts_the_rest(db, add):
    ids = [add(f"Task {n:02}", due=n) for n in range(5 + daily.ALSO + 2)]
    message, shown = daily.write(db, someone(db, BEN), "morning", NOON.replace(hour=9))
    first, then = message[0].split("<b>Then</b>")
    assert shown == ids[:5] and "Task 04" in first and "Task 05" not in first
    assert "Task 05" in then and "Task 14" in then and "Task 15" not in then and "+ 2 more on the dashboard" in then
    assert message[0].startswith("☀️ <b>Good morning Ben.</b>")


def test_each_ticket_says_its_program_and_priority_together(db, add):
    add("Check pin 14", due=-1, priority="P0", program="ORION")
    add("Lint <b>& ship", priority="P3", program=None, age=8)
    said = text(daily.write(db, someone(db, BEN), "morning", NOON))
    assert "🔴 <b>ORION-1 · P0 Critical</b> · 1 day late · new\nCheck pin 14" in said
    assert "⚪ <b>#2 · P3 Low</b> · not started for 6 working days\nLint &lt;b&gt;&amp; ship" in said


def test_nobody_gets_an_empty_message(db, add):
    add(owner=None)
    assert daily.write(db, someone(db, BEN), "morning", NOON) is None and daily.write(db, someone(db, BEN), "evening", NOON) is None
    assert "Nobody has these yet" in text(daily.write(db, someone(db, ASHA), "morning", NOON))  # an admin has to give it to someone


def test_a_main_ticket_waits_quietly_for_its_parts(db, add):
    main = add(owner=ASHA, due=0)
    part = add(parent=main)
    assert daily.in_order(db, ASHA, TODAY) == [] and daily.in_order(db, BEN, TODAY) == [part]
    wrong = add(parent=main)
    store.set_status(db, part, "done", BEN), store.set_status(db, wrong, "cancelled", ASHA)
    assert daily.in_order(db, ASHA, TODAY) == [main]


def test_the_evening_asks_only_about_what_nothing_was_said_about(db, add):
    working, due = add(status="in_progress", age=2), add(due=0)
    waiting = add(priority="P0")
    add(status="blocked", reason="parts"), add(owner=ASHA, priority="P0")
    assert daily.to_ask_about(db, BEN, TODAY) == [due, waiting, working], "an engineer is asked about everything that can move"
    assert daily.to_ask_about(db, ASHA, TODAY) == [], "an admin only about what is started or due"
    store.comment(db, working, "Half of it is in.", BEN), store.comment(db, waiting, "Tomorrow.", BEN)
    assert daily.to_ask_about(db, BEN, TODAY) == [due]
    store.set_status(db, due, "in_progress", BEN)  # starting it says nothing about how far it is
    assert daily.to_ask_about(db, BEN, TODAY) == [due]
    store.comment(db, due, "How is it going?", ASHA)
    assert daily.to_ask_about(db, BEN, TODAY) == [due]
    store.log(db, due, BEN, "still", "is still on it")
    assert daily.write(db, someone(db, BEN), "evening", NOON) is None


# --- the recap --------------------------------------------------------------


def test_the_recap_says_what_happened_and_names_each_ticket_once(db, add):
    add("Done now", status="done")
    add("Done long ago", status="done", age=5)
    add("Stuck", status="blocked", due=-2, reason="no parts", priority="P0")
    add("Too late", due=-1)
    add("Fresh start", status="in_progress")
    add("Forgotten", status="in_progress", age=6)
    add("Unowned", owner=None)
    said = text(daily.write(db, someone(db, ASHA), "recap", NOON))
    assert "1 finished · 5 open · 1 blocked · 1 late" in said and "Done long ago" not in said
    assert all(said.count(title) == 1 for title in ("Done now", "Stuck", "Too late", "Fresh start", "Forgotten", "Unowned"))
    assert "🔴 K7-3 · P0 · Stuck (Ben): no parts" in said and "Too late (Ben): due 22 Dec" in said
    assert "ask in the ticket's messages on the /dashboard" in said


def test_the_recap_of_a_very_busy_day_is_still_one_message(db, add):
    long = "🔧" * 40 + " Check the reference clock of the second receiver board"
    for n in range(6):
        add(long, status="done", priority="P0")
        add(long, status="blocked", reason="🔩" * 40 + " waiting for the vendor")
        add(long, due=-3)
        add(long, owner=None, status="new")
        add(long, by=BEN)
        add(long, status="in_progress")
        add(long, status="in_progress", age=20)
    shown = text(daily.write(db, someone(db, ASHA), "recap", NOON))
    assert len(shown.encode("utf-16-le")) // 2 < 4096 and "6 finished" in shown and "+ " in shown and shown.count("<b>") == 8


def test_the_recap_shows_what_engineers_added_for_themselves(db, add):
    add("Clock check", by=BEN, status="in_progress", priority="P1"), add("Given work", status="in_progress"), add("Older", by=BEN, status="blocked", reason="parts", age=3)
    said = text(daily.write(db, someone(db, ASHA), "recap", NOON))
    assert "Engineers added for themselves today\n🟠 K7-1 · P1 · Clock check (Ben, self-added)" in said.replace("</b>", "").replace("<b>", "")
    assert "Given work (Ben)" in said and "Older (Ben, self-added): parts" in said and said.count("Clock check") == 1


def test_a_project_manager_hears_only_about_their_own_tickets_and_an_engineer_gets_no_recap(db, add):
    add("Secret work"), add("Their work", by=MOHAN)
    said = text(daily.write(db, someone(db, MOHAN), "recap", NOON))
    assert "1 open" in said and "Secret" not in said
    assert daily.write(db, someone(db, BEN), "recap", NOON) is None


def test_a_split_ticket_counts_once_and_its_parts_are_its_news(db, add):
    """As on the dashboard: the parts stand behind their main ticket."""
    main = add("Bring up the channel", owner=ASHA, status="in_progress", age=20, by=MOHAN)
    moving = add("Close timing", status="in_progress", parent=main)
    said = text(daily.write(db, someone(db, ASHA), "recap", NOON))
    assert "1 open" in said and "No news" not in said, "a part moved today, so the main ticket has news"

    store.set_status(db, moving, "blocked", BEN, "no board")
    for person_id, shown, hidden in ((ASHA, "no board", "subticket"), (MOHAN, "1 subticket blocked", "no board")):
        said = text(daily.write(db, someone(db, person_id), "recap", NOON))
        assert "1 open · 1 blocked" in said and shown in said and hidden not in said, "a project manager hears that a part is blocked, not what it is"


def test_the_longest_messages_still_fit_in_telegram(db, add):
    for n in range(8):
        for status in ("assigned", "in_progress", "blocked", "done"):
            add("A long title & more " * 9, status=status, due=-1 if n % 2 else None, reason="x&" * 300, program="LONG-PROGRAM-NAME")
        add("A long title & more " * 9, owner=None)
    for person_id, kind in ((ASHA, "recap"), (ASHA, "morning"), (BEN, "morning"), (BEN, "evening")):
        assert len(text(daily.write(db, someone(db, person_id), kind, NOON))) < 4000


# --- when -------------------------------------------------------------------


def moment(day, clock):
    return datetime.fromisoformat(f"2026-12-{day}T{clock}:00+05:30")


@pytest.mark.parametrize(
    "day, clock, kinds",
    [(23, "08:59", []), (23, "09:00", ["morning"]), (23, "10:59", ["morning"]), (23, "11:00", []), (23, "17:30", ["evening"]),
     (23, "18:30", ["evening", "recap"]), (23, "20:00", []), (26, "09:00", []), (27, "17:00", []), (28, "09:00", ["morning"])],
)  # fmt: skip
def test_messages_go_out_on_working_days_for_two_hours_at_most(db, day, clock, kinds):
    assert daily.due(db, moment(day, clock)) == kinds


def test_an_admin_changes_times_days_and_holidays(db):
    assert daily.change(db, "holiday 25 Dec", TODAY) and daily.due(db, moment(25, "09:00")) == []
    assert "Holidays: Fri 25 Dec" in daily.schedule(db, TODAY)
    assert daily.change(db, "workday 25 December", TODAY) and daily.due(db, moment(25, "09:00")) == ["morning"]
    assert daily.change(db, "morning 9.30", TODAY) and daily.due(db, moment(23, "09:15")) == []
    assert daily.change(db, "evening 5", TODAY) and daily.change(db, "recap 6:15 pm", TODAY)
    assert (daily.time_of(db, "evening").hour, daily.time_of(db, "recap").isoformat()) == (17, "18:15:00")
    assert daily.change(db, "Evening OFF", TODAY) and daily.due(db, moment(23, "17:30")) == [] and "Evening, how far are you: off" in daily.schedule(db, TODAY)
    assert daily.change(db, "days mon-sat", TODAY) and daily.workdays(db)[-1] == "sat"
    assert daily.change(db, "days monday, wed", TODAY) and daily.workdays(db) == ["mon", "wed"]


@pytest.mark.parametrize("words", ["morning", "morning 25:00", "morning 9:75", "recap 23:00", "days", "days fri-mon", "days funday", "holiday", "holiday soon", "lunch 13:00", "9:30"])
def test_an_unclear_change_changes_nothing(db, words):
    assert not daily.change(db, words, TODAY) and db.execute("SELECT count(*) FROM settings").fetchone()[0] == 0


def test_days_off_do_not_count_as_days_without_news(db, add):
    ticket_id = add(status="in_progress", age=5)  # Friday
    monday = NOON + timedelta(days=5)
    friday = (NOON + timedelta(days=2)).isoformat()
    assert daily.workdays_since(db, friday, monday.date()) == 1 and daily.workdays_since(db, monday.isoformat(), monday.date()) == 0
    assert f"K7-{ticket_id}" in text(daily.write(db, someone(db, ASHA), "recap", NOON))


# --- tickets that were written but never sent --------------------------------


@pytest.fixture
def wrote(db, monkeypatch):
    """Asha's unsent ticket, as it was left at `when`."""

    def wrote(when, shown=True):
        monkeypatch.setattr(store, "now", lambda: when.isoformat(timespec="seconds"))
        ticket_id = store.add_draft(db, ASHA, "Check the fan", 0)
        store.update(db, ticket_id, ticket=Ticket(title="Check the fan", details="", owner=None, project_code=None, priority=None, due_date=None).model_dump_json())
        if shown:
            store.set_card(db, ticket_id, ASHA, message_id=ticket_id)
        return ticket_id

    return wrote


def reminders(db, monkeypatch, start, hours):
    """When the bot reminds Asha, looking at the clock every ten minutes."""
    times = []
    for step in range(hours * 6 + 1):
        now = start + timedelta(minutes=10 * step)
        monkeypatch.setattr(store, "now", lambda: now.isoformat(timespec="seconds"))
        for row in daily.unsent(db, now):
            store.tell(db, ASHA, row["id"], ASHA, own=True)
            times.append(f"{now:%a %H:%M}")
    return times


@pytest.mark.parametrize(
    "day, clock, expected",
    [
        (23, 10, ["Wed 10:30", "Wed 17:00", "Thu 17:00"]),
        (23, 16, ["Wed 16:30", "Wed 18:30", "Thu 17:00"]),  # not twice within two hours
        (24, 18, ["Thu 18:30", "Mon 17:00"]),  # Friday is a holiday here, then the weekend
        (26, 10, ["Sat 10:30", "Mon 17:00"]),  # whoever works on a Saturday is reminded on it
    ],
)
def test_an_unsent_ticket_comes_back_after_half_an_hour_and_in_the_evening(db, monkeypatch, wrote, day, clock, expected):
    daily.change(db, "holiday 25 Dec", TODAY)
    start = NOON.replace(day=day, hour=clock)
    wrote(start)
    assert reminders(db, monkeypatch, start, 24 * 7) == expected


def test_a_change_starts_the_half_hour_again_and_sending_or_cancelling_ends_it(db, monkeypatch, wrote):
    ticket_id = wrote(NOON)
    assert reminders(db, monkeypatch, NOON, 1) == ["Wed 12:30"] and daily.reminded(db, store.get(db, ticket_id))
    store.update(db, ticket_id, note="{}")  # at 13:00
    assert not daily.reminded(db, store.get(db, ticket_id))
    assert reminders(db, monkeypatch, NOON.replace(hour=13), 1) == ["Wed 13:30"]
    store.confirm(db, ticket_id)
    store.update(db, wrote(NOON.replace(hour=14)), status="cancelled")
    assert reminders(db, monkeypatch, NOON.replace(hour=14), 24) == []


def test_only_a_ticket_they_saw_and_left_lately_comes_back(db, monkeypatch, wrote):
    wrote(NOON - timedelta(days=5))
    wrote(NOON, shown=False)  # the bot was stopped before it could show this one, and does so when it starts
    assert reminders(db, monkeypatch, NOON, 24) == []


def test_a_ticket_that_was_only_held_up_by_the_network_is_not_called_forgotten(db, monkeypatch, wrote):
    ticket_id = wrote(NOON)
    store.tell(db, ASHA, ticket_id, ASHA, own=True)
    assert not daily.reminded(db, store.get(db, ticket_id))
    assert reminders(db, monkeypatch, NOON, 1) == ["Wed 12:30"]


def test_the_evening_reminder_goes_off_with_the_evening_message(db, monkeypatch, wrote):
    daily.change(db, "evening off", TODAY)
    wrote(NOON)
    assert reminders(db, monkeypatch, NOON, 48) == ["Wed 12:30"]

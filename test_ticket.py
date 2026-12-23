import json
from datetime import date, datetime

import pytest

import ticket as tk
from ticket import IST, Ticket, Words, calendar_days, calendar_lines, changes, drop_guesses, edit_gaps, find_gaps, load_words, render, settle, spoken_date, spoken_priority, tidy

tk.VOCAB_FILES = tk.VOCAB_FILES[1:]  # not the private one, so the tests pass on any PC

VOCAB = Words(["Meera"], ["K7", "ATE", "self-cal", "FIR"], ["K7"], [], {})
NOTHING = Words([], [], [], [], {})
HEARD = (
    "Meera, on the K7 board J3 pin 14 is not giving any output at 3.3 volts. "
    "Please check it and update the self-cal ATE script by Thursday, high priority."
)


def make(**changes) -> Ticket:
    fields = dict(
        title="Check J3 pin 14 and update self-cal ATE script",
        project_code="K7",
        owner="Meera",
        priority="P1",
        due_date=date(2026, 12, 24),
        details="J3 pin 14 on the K7 board is not giving any output at 3.3 V. "
        "Find the cause, then update the self-cal ATE script.",
    )
    return Ticket(**(fields | changes))


def test_complete_ticket_has_no_gaps():
    assert find_gaps(HEARD, make(), VOCAB) == ([], [])


@pytest.mark.parametrize(
    "changes, lost",
    [
        ({"title": "Check J3", "details": "J3 is not giving 3.3 V. Update self-cal ATE script."}, "14"),
        ({"details": "Pin 14 is not giving output. Update the self-cal ATE script."}, "3.3"),
        ({"owner": None}, "Meera"),
        ({"due_date": None}, "Thursday"),
        ({"due_date": date(2026, 12, 25)}, "Thursday"),
        ({"details": "J3 pin 14 is giving output at 3.3 V. Update the self-cal ATE script."}, "not"),
    ],
)
def test_lost_detail_is_flagged(changes, lost):
    missing, _ = find_gaps(HEARD, make(**changes), VOCAB)
    assert missing == [lost]


def test_invented_number_is_flagged():
    ticket = make(details=make().details + " Expected current is 250 mA.")
    assert find_gaps(HEARD, ticket, VOCAB) == ([], ["250", "“Expected current is 250 mA.”"])


def test_short_invented_sentence_is_flagged():
    ticket = make(details=make().details + " Keep the time of day in the log.")
    assert find_gaps(HEARD, ticket, VOCAB) == ([], ["“Keep the time of day in the log.”"])


def test_invented_work_is_flagged():
    details = "Update the self-cal firmware as discussed. Check the FIR module, then test the RF path and record every result."
    ticket = make(title="Update firmware", project_code=None, owner=None, priority=None, due_date=None, details=details)
    _, invented = find_gaps("create a ticket for me", ticket, VOCAB)
    assert invented[:3] == ["self-cal", "FIR", "RF"] and [line[:8] for line in invented[3:]] == ["“Update ", "“Check t"]


@pytest.mark.parametrize(
    "heard, details",
    [
        ("Replace twenty four connectors", "Replace 24 connectors."),
        ("Replace 24 connectors", "Replace twenty-four connectors."),
        ("Order five boards", "Order 5 boards."),
        ("Set it to 1,500 hertz", "Set it to 1500 Hz."),
        ("Check J 3 and K 7", "Check J3 and K7."),
        ("It takes 10ms at 5 volts", "It takes 10 ms at 5V."),
        ("The board doesn't boot", "The board does not boot."),
        ("There is no clock", "The clock is not present."),
        ("The rail is 3.3 volts, no hurry", "The rail is 3V3."),
        ("It drops by one volt", "It drops by 1 V."),
        ("Do a one-hour soak", "Do a one-hour soak."),
        ("No, the fault is on this one microcontroller", "The fault is on this microcontroller."),
    ],
)
def test_same_fact_written_differently_is_not_flagged(heard, details):
    ticket = make(title="Task", project_code=None, owner=None, due_date=None, details=details)
    assert find_gaps(heard, ticket, NOTHING) == ([], [])


def test_each_lost_not_is_flagged():
    ticket = make(title="Task", project_code=None, owner=None, due_date=None, details="Change pin 4. Do not power the board.")
    assert find_gaps("Do not change pin 4. Do not power the board.", ticket, NOTHING) == (["not"], [])


def unsaid(source: str) -> list[str]:
    ticket = drop_guesses(source, make())
    return [name for name in ("project_code", "owner", "priority", "due_date") if getattr(ticket, name) is None]


def test_fields_nobody_said_are_left_blank():
    assert unsaid("Someone must fix the script so it skips channel 7.") == ["project_code", "owner", "priority", "due_date"]


def test_fields_that_were_said_are_kept():
    assert drop_guesses(HEARD, make()) == make()


@pytest.mark.parametrize(
    "spoken, blank",
    [
        ("Meera, fix the K 7. It is urgent, needed in two days.", []),
        ("Meera, fix K7.\nCorrection: high, 28 Dec", []),
        ("Meera, fix K7. P1, by the end of the week.", []),
        ("Meera, K7 may fail due to heat on the high voltage rail.", ["priority", "due_date"]),
        ("Meera, fix K9 by Friday, low priority.", ["project_code"]),
        ("Meera, fix connector P1 on K7 at month end.", ["priority"]),
        ("Meera, fix K7, high priority, and extend it by a week.", []),
    ],
)
def test_only_spoken_fields_survive(spoken, blank):
    assert unsaid(spoken) == blank


def test_ticket_shows_every_field_and_raised_time():
    text = render(12, make(), datetime(2026, 12, 22, 16, 20, tzinfo=IST))
    for part in ("#12", "K7", "Meera", "P1", "Thu 24 Dec 2026", "Tue 22 Dec 2026, 4:20 PM", "3.3 V"):
        assert part in text


def test_unspoken_fields_say_so():
    text = render(1, make(owner=None, priority=None, due_date=None), datetime(2026, 12, 22, 9, 5, tzinfo=IST))
    assert text.count("not said") == 3


def test_calendar_gives_model_real_dates():
    lines = calendar_lines(date(2026, 12, 22))
    assert lines[0] == "Tuesday 2026-12-22 (today)"
    assert lines[1] == "Wednesday 2026-12-23 (tomorrow)"
    assert lines[2] == "Thursday 2026-12-24 (day after tomorrow)"
    assert "Thursday 2026-12-31" not in lines  # the same weekday twice must not look the same
    assert len(lines) == 15


@pytest.mark.parametrize("spoken, days", [("by Monday", 7), ("next Monday", 15), ("in ten days", 15), ("in two weeks", 15)])
def test_second_week_is_offered_only_when_it_was_said(spoken, days):
    assert calendar_days(spoken) == days


# --- names and terms, with the real vocab.txt -------------------------------

STAFF = ["Meera", "Anand", "Chandra", "Senthil", "Ganesh Murthy", "Lakshmi Narayana", "Venu", "Naveen", "Mallikarjun", "Arjun", "Prashanth", "Karthikeyan", "Deepa"]


@pytest.fixture(scope="module")
def words():
    return load_words((name, "GM" if name == "Ganesh Murthy" else "") for name in STAFF)


@pytest.mark.parametrize(
    "heard, right",
    [
        ("Senthill, fix it.", "Senthil, fix it."),
        ("Give it to GM.", "Give it to Ganesh Murthy."),
        ("Ask Laxmi Narayan about it.", "Ask Lakshmi Narayana about it."),
        ("Malik Arjun will do it.", "Mallikarjun will do it."),
        ("Ask Malik Arjun, then Tell Prasant.", "Ask Mallikarjun, then Tell Prashanth."),
        ("Prasant and Anand.", "Prashanth and Anand."),
        ("Run the system verilog tests.", "Run the SystemVerilog tests."),
        ("Deep, check pin 4.", "Deepa, check pin 4."),
        ("Malli Karan, check pin 4.", "Mallikarjun, check pin 4."),
        ("Deep will check pin 4.", "Deepa will check pin 4."),
    ],
)
def test_misheard_names_and_terms_are_spelled_our_way(words, heard, right):
    assert tidy(heard, words)[0] == right


@pytest.mark.parametrize("text", ["When the Navy visits, we can test it.", "Suresh will call the vendor on Monday.", "Please do 254 tests and take the bus.", "Many boards failed.", "Deep submicron layout."])
def test_ordinary_words_and_strangers_are_left_alone(words, text):
    assert tidy(text, words) == (text, [])


def test_every_spelling_change_is_shown_to_the_lead(words):
    assert tidy("Senthill, fix it.", words)[1] == ["Senthill → Senthil"]


# --- dates ------------------------------------------------------------------


@pytest.mark.parametrize(
    "said, day",
    [
        ("by tomorrow", 24), ("day after tomorrow", 25), ("by Friday", 25), ("by Wednesday", 30), ("next Friday", date(2027, 1, 1)),
        ("in two weeks", date(2027, 1, 6)), ("end of the month", 31), ("on the 28th", 28), ("by 5 January", date(2027, 1, 5)),
        ("at month end", 31), ("Prepare the month end report by Friday", 25), ("by the 28th", 28), ("by the 28th please", 28), ("push it to the 28th", 28), ("test on the 2nd ADC", None), ("on May 2", date(2027, 5, 2)),
        ("start Monday, finish Friday", None), ("check pin 24", None), ("the 3rd stage", None), ("on the 2nd channel", None), ("it may 2 times fail", None),
    ],
)  # fmt: skip
def test_code_works_out_the_date(said, day):
    assert spoken_date(said, date(2026, 12, 23)) == (date(2026, 12, day) if isinstance(day, int) else day)  # a Wednesday


@pytest.mark.parametrize(
    "said, priority",
    [
        ("Finish by Friday, high priority.", "P1"), ("Priority one.", "P1"), ("Urgent.", "P1"), ("Top priority, today.", "P1"), ("Change the priority to low", "P3"),
        ("It is medium priority.", "P2"), ("P 2", "P2"), ("This is not urgent.", "P3"), ("Move it from high priority to low priority", None),
        ("It is not high priority", None), ("Fix the critical path before the critical design review", None), ("The high priority interrupt is lost", None),
        ("Write the priority encoder", None), ("The voltage is too low", None), ("Fix connector P1 and the P2 header", None), ("P1, fix connector P2", "P1"), ("The P1 and P2 connectors are swapped", None),
        ("Set the interrupt priority to 2", None), ("It is non-urgent", "P3"), ("It is no longer urgent", None),
    ],
)  # fmt: skip
def test_code_reads_the_priority(said, priority):
    assert spoken_priority(said) == priority


@pytest.mark.parametrize(
    "details, kept",
    [
        ("Rerun place and route by Thursday.", "Rerun place and route."),
        ("Log it for the audit. Finish by Thursday. High priority.", "Log it for the audit."),
        ("Log it for the audit, high priority.", "Log it for the audit."),
        ("Call the vendor before 4 PM tomorrow. Urgent.", "Call the vendor before 4 PM on Thursday 24 December."),
        ("Start on the K7 today.", "Start on the K7 on Wednesday 23 December."),
        ("Prepare slides for the review on Thursday.", "Prepare slides for the review on Thursday."),
        ("Use today's build and the high priority interrupt.", "Use today's build and the high priority interrupt."),
        ("Finish the DRC clean-up by Friday.", "Finish the DRC clean-up by Friday."),  # not the due date, so it is news
        ("Do not power the board before Thursday.", "Do not power the board before Thursday."),
        ("Send it to the lab by the 24th.", "Send it to the lab."),
        ("Keep the burn-in running until Thursday.", "Keep the burn-in running until Thursday."),
        ("Urgent.", "Urgent."),
    ],
)
def test_details_do_not_repeat_what_has_its_own_field(details, kept):
    assert settle(make(details=details), date(2026, 12, 23)) == kept


def test_a_date_we_wrote_is_not_called_invented():
    ticket = make(title="Call vendor", details="Call the vendor before 4 PM on Thursday 24 December.", owner=None, project_code=None, priority=None, due_date=None)
    assert find_gaps("Call the vendor before 4 PM tomorrow", ticket, NOTHING) == ([], [])


# --- edits ------------------------------------------------------------------


def test_edit_shows_what_changed_and_nothing_is_missing():
    after = make(title="Check J3 pin 40 and update self-cal ATE script", details=make().details.replace("14", "40"), priority="P2")
    assert changes(make(), after) == [f"Title: {make().title} → {after.title}", "Priority: P1 → P2", "Details changed"]
    assert edit_gaps(make(), "Pin 40, not 14. Medium priority.", after, VOCAB) == ([], [])


def test_edit_that_loses_something_else_is_flagged():
    after = make(details="J3 pin 14 is not giving any output at 3.3 V.", title="Check J3 pin 14")
    assert edit_gaps(make(), "Make it low priority", after, VOCAB)[0] == ["ATE", "self-cal"]


def test_edit_keeps_fields_it_did_not_mention():
    after = drop_guesses("Correction: also attach photos", make(owner=None, priority="P3", due_date=None), "Lead", make())
    assert after == make()


@pytest.mark.parametrize("correction, asked", [("Remove the part about the ATE script", 2), ("Take the ATE script out", 2), ("Okay, thank you", 1)])
def test_an_ignored_removal_is_asked_again_but_thanks_is_not(monkeypatch, correction, asked):
    calls = []
    monkeypatch.setattr(tk, "_written", lambda messages: calls.append(messages) or make())
    tk.write_ticket(HEARD, VOCAB, date(2026, 12, 22), "Lead", make(), correction)
    assert len(calls) == asked and json.loads(calls[0][-2]["content"])["title"] == make().title


def test_code_overrules_the_model_on_dates_priority_names_and_programs(monkeypatch, words):
    wrong = make(owner="Senthill", project_code="UVM", priority="P3", due_date=date(2026, 12, 30), details="Write the UVM tests.")
    monkeypatch.setattr(tk, "_written", lambda messages: wrong.model_copy())
    ticket = tk.write_ticket("Senthil, write the UVM tests by Friday, high priority.", words, date(2026, 12, 23), "Lead")
    assert (ticket.owner, ticket.project_code, ticket.priority, ticket.due_date) == ("Senthil", None, "P1", date(2026, 12, 25))


def test_a_day_mentioned_in_an_edit_does_not_move_the_deadline(monkeypatch):
    after = make(details=make().details + " The vendor visits on Monday.")
    monkeypatch.setattr(tk, "_written", lambda messages: after.model_copy())
    assert tk.write_ticket(HEARD, VOCAB, date(2026, 12, 22), "Lead", make(), "The vendor visits on Monday").due_date == make().due_date


def test_task_for_the_speaker():
    ticket = make(owner="Lead")
    assert drop_guesses("Remind me to fix K7 by Thursday, P1", ticket, "Lead").owner == "Lead"
    assert drop_guesses("Fix K7 by Thursday, P1", ticket, "Lead").owner is None

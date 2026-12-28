import json
from datetime import date, datetime
from types import SimpleNamespace

import pytest

import ticket as tk
from ticket import IST, Ticket, Words, calendar_days, calendar_lines, changes, edit_gaps, find_gaps, load_words, only_said, settle, spoken_date, spoken_priorities, tidy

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
        "Check it, then update the self-cal ATE script.",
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
    assert find_gaps(HEARD, ticket, VOCAB) == ([], ["250", "expected", "current"])


def test_every_word_that_was_not_said_is_flagged():
    ticket = make(details=make().details + " Keep the time in the log.")
    assert find_gaps(HEARD, ticket, VOCAB) == ([], ["keep", "time", "log"])


@pytest.mark.parametrize(
    "heard, details, lost, added",
    [
        ("Set it to 250 milliseconds", "Set it to 250 µs.", ["250 milliseconds"], ["250 µs"]),
        ("The offset is minus 62 dBm", "The offset is 62 dBm.", ["minus 62"], []),
        ("The offset is 62 dBm", "The offset is -62 dBm.", [], ["-62"]),
        ("The board boots", "The board does not boot.", [], ["not"]),
        ("Keep it below 5 volts", "Keep it above 5 V.", ["“Keep it below 5 volts”"], ["above"]),
        ("Disable the watchdog", "Enable the watchdog.", ["“Disable the watchdog”"], ["enable"]),
        ("The priority encoder fails, write a test for it", "The priority encoder fails.", ["“write a test for it”"], []),
        ("Label the cables", "Label the cables to ensure accurate identification.", [], ["ensure", "accurate", "identification"]),
        ("Label the cables. The cooling fan rattles badly when cold", "Label the cables.", ["“The cooling fan rattles badly when cold”"], []),
    ],
)
def test_a_changed_meaning_is_flagged(heard, details, lost, added):
    ticket = make(title="", project_code=None, owner=None, priority=None, due_date=None, details=details)
    assert find_gaps(heard, ticket, NOTHING) == (lost, added)


def test_invented_work_is_flagged():
    details = "Update the self-cal firmware as discussed. Check the FIR module, then test the RF path and record every result."
    ticket = make(title="Update firmware", project_code=None, owner=None, priority=None, due_date=None, details=details)
    _, invented = find_gaps("create a ticket for me", ticket, VOCAB)
    assert invented[:3] == ["self-cal", "FIR", "RF"] and "firmware" in invented and "ticket" not in invented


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
        ("There is no clock", "The clock is not there."),
        ("Set up the bench and verify 2 boards at 18 gigahertz", "Verifying 2 boards at 18 GHz needs the bench setup."),
        ("The rail is 3.3 volts, no hurry", "The rail is 3V3."),
        ("It drops by one volt", "It drops by 1 V."),
        ("Do a one-hour soak", "Do a one-hour soak."),
        ("No, the fault is on this one microcontroller", "The fault is on this microcontroller."),
    ],
)
def test_same_fact_written_differently_is_not_flagged(heard, details):
    ticket = make(title="", project_code=None, owner=None, due_date=None, details=details)
    assert find_gaps(heard, ticket, NOTHING) == ([], [])


def test_each_lost_not_is_flagged():
    ticket = make(title="", project_code=None, owner=None, due_date=None, details="Change pin 4. Do not power the board.")
    assert find_gaps("Do not change pin 4. Do not power the board.", ticket, NOTHING) == (["not"], [])


def unsaid(source: str) -> list[str]:
    ticket = only_said(source, make(), date(2026, 12, 22))
    return [name for name in ("project_code", "owner", "priority", "due_date") if getattr(ticket, name) is None]


def test_fields_nobody_said_are_left_blank():
    assert unsaid("Someone must fix the script so it skips channel 7.") == ["project_code", "owner", "priority", "due_date"]


def test_fields_that_were_said_are_kept():
    assert only_said(HEARD, make(), date(2026, 12, 22)) == make()


@pytest.mark.parametrize(
    "spoken, blank",
    [
        ("Meera, fix the K 7. It is urgent, needed in two days.", []),
        ("Meera, fix K7.\nCorrection: high, 28 Dec", []),
        ("Meera, fix K7. P1, by the end of the week.", []),
        ("Meera, K7 may fail due to heat on the high voltage rail.", ["priority", "due_date"]),
        ("Meera, fix K9 by Friday, low priority.", ["project_code"]),
        ("Meera, fix K7 by the weekend, priority 5.", ["priority", "due_date"]),
        ("Meera, fix K7 on Monday or Friday, P2 or P3.", ["priority", "due_date"]),
        ("Meera, the audit is on Thursday. Fix K7 two days before that. High.", ["due_date"]),
        ("Meera, fix K7. Medium.", ["due_date"]),
        ("Meera, fix K7 on Monday or Thursday, P2 or P1.", []),
        ("Meera, fix connector P1 on K7 at month end.", ["priority"]),
        ("Meera, fix K7, high priority, and extend it by a week.", ["due_date"]),
    ],
)
def test_only_spoken_fields_survive(spoken, blank):
    assert unsaid(spoken) == blank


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
        ("in a month", date(2027, 1, 23)), ("in two months", date(2027, 2, 23)), ("by tomorrow", 24), ("day after tomorrow", 25), ("by Friday", 25), ("by Wednesday", 30), ("next Friday", date(2027, 1, 1)),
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
        ("Priority is P0 and the due date is Monday.", "P0"), ("P0.", "P0"), ("P 0", "P0"), ("P-0", "P0"), ("P zero", "P0"), ("Priority zero", "P0"), ("priority level 0", "P0"),
        ("Priority is PO.", "P0"), ("Raise a PO for the fans", None), ("Drive P0.14 high", None), ("Swap pins P0 and P1", None), ("Critical priority", "P0"), ("Urgent, P0.", "P0"),
        ("It is P1, not P0", "P1"), ("Change it from P1 to P0", None), ("Priority 5", None), ("P4", None), ("The highest priority", "P0"), ("As soon as possible", "P1"), ("Fix the fan. Medium.", "P2"), ("Fix the fan, low", "P3"), ("The voltage is high.", None),
        ("Finish by Friday, high priority.", "P1"), ("Priority one.", "P1"), ("Urgent.", "P1"), ("Top priority, today.", "P0"), ("Change the priority to low", "P3"),
        ("It is medium priority.", "P2"), ("P 2", "P2"), ("This is not urgent.", "P3"), ("Move it from high priority to low priority", None),
        ("It is not high priority", None), ("Fix the critical path before the critical design review", None), ("The high priority interrupt is lost", None),
        ("Write the priority encoder", None), ("The voltage is too low", None), ("Fix connector P1 and the P2 header", None), ("P1, fix connector P2", "P1"), ("The P1 and P2 connectors are swapped", None),
        ("Set the interrupt priority to 2", None), ("It is non-urgent", "P3"), ("It is no longer urgent", None),
    ],
)  # fmt: skip
def test_code_reads_the_priority(said, priority):
    levels = spoken_priorities(said)
    assert (levels.pop() if len(levels) == 1 else None) == priority


@pytest.mark.parametrize(
    "details, kept",
    [
        ("Rerun place and route by Thursday.", "Rerun place and route."),
        ("Log it for the audit. Finish by Thursday. High priority.", "Log it for the audit."),
        ("Log it for the audit, high priority.", "Log it for the audit."),
        ("Call the vendor before 4 PM tomorrow. Urgent.", "Call the vendor before 4 PM on Thursday 24 December."),
        ("Start on the K7 today.", "Start on the K7 on Wednesday 23 December."),
        ("Send the list by tomorrow evening.", "Send the list by Thursday 24 December evening."),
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
    after = only_said("Correction: also attach photos", make(owner=None, priority="P3", due_date=None), date(2026, 12, 22), "Lead", make())
    assert after == make()


@pytest.mark.parametrize(
    "correction, model_says, day",
    [
        ("Extend it by a week", 30, 31), ("Give it two more days", 26, 26), ("Make it a day earlier", 25, 23), ("Move it to Monday", 29, 28), ("Move it to the weekend", 26, 24),
        ("Remove the due date", None, None), ("Attach photos", None, 24),
    ],
)  # fmt: skip
def test_an_edit_moves_the_date_only_as_said(correction, model_says, day):
    in_december = lambda day: day and date(2026, 12, day)
    after = only_said(f"Correction: {correction}", make(due_date=in_december(model_says)), date(2026, 12, 22), "Lead", make())
    assert after.due_date == in_december(day)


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


def write(monkeypatch, model: Ticket, source: str, *edit) -> Ticket:
    monkeypatch.setattr(tk, "_written", lambda messages: model.model_copy())
    return tk.write_ticket(source, VOCAB, date(2026, 12, 23), "Lead", *edit)


@pytest.mark.parametrize("title, right", [("Check J3 pin 41", "The J3 pin 14 is at 3.3 volts, not 5 volts"), ("Check J3 pin 14 at 3.3 volts", "Check J3 pin 14 at 3.3 volts")])
def test_the_speakers_words_replace_text_the_model_changed(monkeypatch, title, right):
    said = "Hi Meera, um, the J3 pin 14 is at 3.3 volts, not 5 volts. Check it today. Priority is P0 and the due date is Friday. Thanks."
    wrong = make(title=title, details="J3 pin 14 is at 5 V. Inspect the solder joints.", project_code=None, priority="P1", due_date=date(2026, 12, 25))
    ticket = write(monkeypatch, wrong, said)
    assert (ticket.title, ticket.priority, ticket.due_date) == (right, "P0", date(2026, 12, 25))
    assert ticket.details == "The J3 pin 14 is at 3.3 volts, not 5 volts. Check it on Wednesday 23 December."


def test_a_slip_of_the_tongue_is_kept_as_it_was_said(monkeypatch):
    said = "Okay so Meera, the receiver, no sorry, the transmitter gets hot."
    ticket = write(monkeypatch, make(title="Receiver gets hot", details="The receiver gets hot.", project_code=None, priority=None, due_date=None), said)
    assert ticket.details == "The receiver, no sorry, the transmitter gets hot."


def test_um_goes_without_a_trace(words):
    assert tk.as_said("Meera, uh, tighten the screws and, um, apply paste. Uh, thanks.", make(), date(2026, 12, 23)) == "Tighten the screws and apply paste."


@pytest.mark.parametrize("correction, changed", [("Prepone it by two days", {"due_date": date(2026, 12, 22)}), ("It is not P1, it is P0", {"priority": "P0"})])
def test_a_plain_change_of_a_field_brings_no_warning(correction, changed):
    assert edit_gaps(make(), correction, make(**changed), VOCAB) == ([], [])


@pytest.mark.parametrize("said, title", [("Meera, ask the vendor about the lead time.", "Ask the vendor about the lead time"), ("Assign a ticket to Meera.", tk.NO_TASK)])
def test_no_task_only_when_there_is_none(monkeypatch, said, title):
    assert write(monkeypatch, make(title=tk.NO_TASK, details=said, project_code=None, priority=None, due_date=None), said).title == title


def test_a_value_that_fits_no_field_stays_in_the_text(monkeypatch):
    ticket = write(monkeypatch, make(title="Fix the fan", details="Fix the fan.", project_code=None, priority="P3", due_date=None), "Meera, fix the fan, priority 5.")
    assert (ticket.priority, ticket.details) == (None, "Fix the fan, priority 5.")


@pytest.mark.parametrize(
    "correction, changed",
    [
        ("Make it P0", {"priority": "P0"}), ("P0", {"priority": "P0"}), ("Change the priority to P0 please", {"priority": "P0"}), ("Critical priority, and give it to Meera", {"priority": "P0"}),
        ("Extend it by a week", {"due_date": date(2026, 12, 31)}), ("Push it by two more days, low priority", {"due_date": date(2026, 12, 26), "priority": "P3"}), ("Okay, thank you", {}),
    ],
)  # fmt: skip
def test_changing_a_field_never_touches_the_text(monkeypatch, correction, changed):
    model = make(title="Check J3", details="Check J3 at once.", due_date=changed.get("due_date", make().due_date))
    assert write(monkeypatch, model, HEARD, make(), correction) == make(**changed)


def test_an_unclear_new_date_is_written_down_not_guessed(monkeypatch):
    after = write(monkeypatch, make(due_date=date(2026, 12, 26)), HEARD, make(), "Move it to the weekend and make it low priority")
    assert after == make(priority="P3", details=make().details + " Move it to the weekend and make it low priority.")


def test_an_edit_that_adds_something_unsaid_keeps_the_old_text(monkeypatch):
    model = make(details=make().details + " Attach photos to ensure traceability.")
    assert write(monkeypatch, model, HEARD, make(), "Attach photos").details == make().details + " Attach photos."


def test_an_edit_may_replace_a_number(monkeypatch):
    model = make(title=make().title.replace("14", "40"), details=make().details.replace("14", "40"))
    assert write(monkeypatch, model, HEARD, make(), "Make it pin 40") == model


def test_task_for_the_speaker():
    ticket, today = make(owner="Lead"), date(2026, 12, 22)
    assert only_said("Remind me to fix K7 by Thursday, P1", ticket, today, "Lead").owner == "Lead"
    assert only_said("Fix K7 by Thursday, P1", ticket, today, "Lead").owner is None


@pytest.mark.parametrize("name", ["कमल", "张伟", "Дмитрий", "--", "__", "🙂🙂"])
def test_a_name_from_telegram_in_any_letters_changes_nothing_else(name):
    """Whoever is let in brings the name they have in Telegram."""
    said = "Ask Ganesh to re-check pin 40 - it's urgent, a big one."
    assert tidy(said, load_words([("Ganesh Murthy", "-, a"), (name, "")])) == (said, [])
    assert tidy(f"Ask {name} to check pin 40.", load_words([(name, "")])) == (f"Ask {name} to check pin 40.", [])


def test_a_slip_in_the_word_file_does_not_break_every_note(monkeypatch, tmp_path):
    file = tmp_path / "vocab.txt"
    file.write_bytes("\ufeffHarrier = hairier\n= stray\n!\n---\n   \nKestrel = kes trail, -\n".encode())
    monkeypatch.setattr(tk, "VOCAB_FILES", [file])
    assert tidy("A stray hairier and the kes trail - today", load_words([]))[0] == "A stray Harrier and the Kestrel - today"


# --- one note, several tickets ----------------------------------------------

TEAM = Words(["Meera Iyer", "Rohith Nair", "Nikhil P"], [], [], [], {})


@pytest.fixture
def split_note(monkeypatch):
    """`split_note(answers, said, ...)`: what `divide` makes of a note when the model sorts its lines like this."""

    def run(answers, said, before=[], sent=False):
        run.asked, run.written = [], []

        def ask(seconds, **request):
            run.asked.append(request)
            keys = request["format"]["required"]
            assert len(keys) == len(answers.split()), request["messages"][1]["content"]
            return type("Answer", (), {"json": lambda self: {"message": {"content": json.dumps(dict(zip(keys, answers.split())))}}})()

        def write(source, words, today, speaker, before=None, correction=""):
            run.written.append(correction or source)
            text = before.title if before else source.split(".")[0]
            return Ticket(title=text, details=f"{before.details} {correction}" if before else source, owner=before and before.owner, project_code=None, priority=None, due_date=None)

        monkeypatch.setattr(tk, "_ask_model", ask)
        monkeypatch.setattr(tk, "write_ticket", write)
        return tk.divide(said, TEAM, date(2026, 12, 24), "Lead", before, sent)

    return run


def waiting(*owned):
    return [tk.Part(said=text, ticket=Ticket(title=text, details=f"{text}.", owner=owner, project_code=None, priority=None, due_date=None)) for owner, text in owned]


@pytest.mark.parametrize(
    "said, on_new, on_sent",
    [
        ("Fix the clock, with three subtickets for Meera, Rohith and Nikhil.", True, True),
        ("Split it into two parts.", True, True),
        ("Meera checks the pins and Rohith writes the driver.", False, True),
        ("Meera checks the pins and tells Meera Iyer.", False, False),  # one person, twice
        ("Pin 40, not 14.", False, False),
    ],
)
def test_only_a_note_that_may_divide_a_ticket_is_sorted(said, on_new, on_sent):
    assert (tk.may_divide(said, TEAM, False), tk.may_divide(said, TEAM, True)) == (on_new, on_sent)


def test_a_long_sentence_is_cut_where_the_next_person_begins():
    said = "Meera checks the pins at 3.3 volts, and Rohith writes the driver, then Nikhil tests the FIFO and the clock. He starts today."
    assert tk.spoken_lines(said, TEAM) == ["Meera checks the pins at 3.3 volts.", "Rohith writes the driver.", "Nikhil tests the FIFO and the clock.", "He starts today."]


@pytest.mark.parametrize(
    "said, told",
    [
        ("Rohith writes the UART driver.", "Rohith, write the UART driver."),
        ("Nikhil P fixes the CDC and carries it over.", "Nikhil P, fix the CDC and carry it over."),
        ("Meera has to close timing.", "Meera, close timing."),
        ("Meera should not touch the pins.", "Meera should not touch the pins."),
        ("Meera is on leave.", "Meera is on leave."),
        ("Meera, check the buffers and the pins.", "Meera, check the buffers and the pins."),
    ],
)
def test_work_for_someone_reads_as_an_instruction_to_them(said, told):
    assert tk._told(said, tk._first_names(TEAM)) == told


def test_each_subticket_is_written_from_its_own_lines_only(split_note):
    said = "The receiver has to work, high priority. Meera checks pin 14. It must hold 3.3 volts. Rohith writes the driver. All of them report to me. Please create subtickets."
    divided = split_note("main new same new all talk", said)
    assert divided.main == "The receiver has to work, high priority." and divided.unclear == []
    assert split_note.written == ["Meera, check pin 14. It must hold 3.3 volts. All of them report to me.", "Rohith, write the driver. All of them report to me."]
    assert [part.ticket.owner for part in divided.parts] == ["Meera", "Rohith"]  # each line starts with who does it
    assert "pin 14" in divided.parts[0].said and "pin 14" not in divided.parts[1].said


def test_a_line_that_fits_nowhere_is_shown_and_not_dropped(split_note):
    divided = split_note("new new talk", "Meera checks pin 14 with subtickets. Rohith writes the driver. The old bench supply trips at 2 amps.")
    assert divided.unclear == ["The old bench supply trips at 2 amps."] and len(divided.parts) == 2


@pytest.mark.parametrize("answers, said", [("new new", "Give it to Meera. Nikhil is on leave."), ("new", "Create a ticket for Meera to check the subticket page.")])
def test_a_note_with_nothing_to_divide_stays_one_ticket(split_note, monkeypatch, answers, said):
    plain = Ticket(title=tk.NO_TASK, details="", owner=None, project_code=None, priority=None, due_date=None)
    run = split_note
    if "leave" in said:
        monkeypatch.setattr(tk, "NO_TASK", "Nikhil is on leave")  # the writer finds no work in it
    assert plain and run(answers, said, sent="leave" in said) == tk.Divided(said, [], [])


@pytest.mark.parametrize(
    "said, changed",
    [
        ("The second one is urgent.", 2),
        ("Number 1 is due Friday.", 1),
        ("The last one is for Nikhil.", 3),
        ("Give the driver to Nikhil.", 2),
        ("Rohith should test at 115200 baud.", 2),
    ],
)
def test_a_correction_finds_its_subticket_without_the_model(split_note, said, changed):
    before = waiting(("Meera", "Check pin 14"), ("Rohith", "Write the UART driver"), (None, "Prepare the ICD"))
    divided = split_note("", said, before)
    assert split_note.asked == [] and divided.main == "" and divided.unclear == []
    assert [new == old for new, old in zip(divided.parts, before)] == [n != changed for n in (1, 2, 3)]
    assert divided.parts[changed - 1].said.startswith(f"{before[changed - 1].said}\nCorrection: ")


def test_a_correction_can_add_remove_and_change_all_subtickets(split_note):
    before = waiting(("Meera", "Check pin 14"), ("Rohith", "Write the UART driver"))
    assert [part.ticket.title for part in split_note("", "Remove the first one.", before).parts] == ["Write the UART driver"]
    added = split_note("", "Add one more for Nikhil, test the FIFO.", before)
    assert added.parts[:2] == before and split_note.written == ["Nikhil, test the FIFO."] and added.parts[2].ticket.owner == "Nikhil"
    everyone = split_note("all", "All of them are due Friday.", before)
    assert split_note.written == ["It are due Friday."] * 2 and len(everyone.parts) == 2


def test_a_correction_for_a_subticket_that_does_not_exist_changes_nothing(split_note):
    before = waiting(("Meera", "Check pin 14"), ("Rohith", "Write the UART driver"))
    divided = split_note("", "The seventh one is urgent.", before)
    assert divided == tk.Divided("", before, ["The seventh one is urgent."]) and split_note.written == []


def test_what_was_unclear_goes_once_a_subticket_covers_it():
    parts = waiting(("Meera", "Check the bench supply at 2 amps"))
    assert tk.still_open(["The bench supply trips at 2 amps.", "The chamber is booked on Monday morning."], parts) == ["The chamber is booked on Monday morning."]


def test_naming_the_old_owner_in_an_edit_only_changes_the_owner(monkeypatch):
    team = Words(["Meera", "Lavanya"], ["K7", "ATE", "self-cal"], ["K7"], [], {})
    monkeypatch.setattr(tk, "_written", lambda messages: make(owner="Lavanya", details="It is for Lavanya, not Meera."))
    after = tk.write_ticket(HEARD, team, date(2026, 12, 23), "Lead", make(), "It is for Lavanya, not Meera")
    assert after == make(owner="Lavanya") and edit_gaps(make(), "It is for Lavanya, not Meera", after, team) == ([], [])


def test_a_new_number_the_model_forgot_is_written_down(monkeypatch):
    after = write(monkeypatch, make(), HEARD, make(), "Make it pin 40")
    assert "40" in after.title + after.details


HINTS = ["Meera", "Rohith", "FPGA", "UART", "FIFO", "RTL"]


@pytest.mark.parametrize(
    "heard, sure, silent, loudness, seconds, text, problem",
    [
        ("Ticket 15 is done.", -0.2, 0.0, 0.1, 2, "Ticket 15 is done.", ""),
        ("Ticket 15 is on. The vote.", -0.8, 0.0, 0.1, 2, "Ticket 15 is on. The vote.", "wasn't clear"),
        ("Done.", -0.6, 0.0, 0.1, 1, "Done.", ""),  # a single word is never as certain
        ("Thank you.", -0.3, 0.1, 0.1, 1, "Thank you.", ""),  # really said
        ("Thank you.", -0.3, 0.9, 0.1, 3, "", "only hear noise"),
        ("Thank you for watching!", -0.2, 0.0, 0.1, 3, "", "only hear noise"),
        ("Meera, Rohith, FPGA, UART, FIFO.", -0.2, 0.0, 0.1, 3, "", "only hear noise"),  # it repeats what it was told to listen for
        ("Thanks for watching.", -0.2, 0.9, 0.0, 3, "", "no sound"),
        ("", 0.0, 1.0, 0.1, 0.3, "", "too short"),
    ],
)
def test_what_nobody_said_is_not_taken_for_words(heard, sure, silent, loudness, seconds, text, problem):
    kept, trouble = tk._trouble(heard, sure, silent, loudness, seconds, HINTS)
    assert kept == text and (problem in trouble if problem else not trouble)


# --- a deadline that can't be one ---------------------------------------------

MONDAY = date(2026, 12, 28)


@pytest.mark.parametrize(
    "said, day, why",
    [
        ("by 20 December", date(2026, 12, 20), "20 December 2026 is already over"), ("by December 20", date(2026, 12, 20), "20 December 2026 is already over"), ("by 20 December 2025", date(2025, 12, 20), "20 December 2025 is already over"),
        ("by yesterday", None, "“yesterday” is already over"), ("by last Friday", None, "“last Friday” is already over"), ("by 30 February", None, "There is no 30 February"), ("change the date to 20 December", date(2026, 12, 20), "20 December 2026 is already over"),
        ("by the 8th of March", date(2027, 3, 8), ""), ("due on the 20th February", date(2027, 2, 20), ""), ("by the 15th of next month", date(2027, 1, 15), ""), ("by the 30th of this month", date(2026, 12, 30), ""),
        ("by 20 December 2027", date(2027, 12, 20), ""), ("by 20 December next year", date(2027, 12, 20), ""), ("by 5 January", date(2027, 1, 5), ""), ("by the 20th", date(2027, 1, 20), ""), ("by 15 August", date(2027, 8, 15), ""), ("by today", MONDAY, ""),
        ("by 20 December 2045", date(2045, 12, 20), "20 December 2045 is more than five years away"), ("in 99999999999 days", None, ""),
        ("It failed last Friday, fix it by Wednesday", date(2026, 12, 30), ""), ("It worked until yesterday", None, ""), ("Go back to yesterday's build", None, ""), ("Compare it to last week", None, ""), ("by the last week of January", None, ""),
    ],
)  # fmt: skip
def test_a_day_that_is_over_is_no_deadline(said, day, why):
    assert (spoken_date(said, MONDAY), tk.wrong_deadline(said, MONDAY)) == (day, why)


def test_a_deadline_that_is_over_stays_out_of_the_ticket_and_in_the_text(monkeypatch):
    said = "Check the fan by 20 December."
    monkeypatch.setattr(tk, "_written", lambda messages: make(title="Check the fan", details=said, owner=None, project_code=None, priority=None, due_date=date(2026, 12, 20)))
    ticket = tk.write_ticket(said, Words([], [], [], [], {}), MONDAY, "Asha")
    assert ticket.due_date is None and "20 December" in ticket.details


@pytest.mark.parametrize(("correction", "day", "level"), [
    ("It is critical by Friday.", date(2027, 1, 1), "P0"), ("High priority, by Friday, for Senthil", date(2027, 1, 1), "P1"), ("Low priority", date(2027, 1, 5), "P3"), ("By yesterday, and urgent", date(2027, 1, 5), "P1"),
])  # fmt: skip
def test_details_alone_never_touch_the_text_of_a_ticket(monkeypatch, correction, day, level):
    """The model once left the date as it was and wrote "It is critical by Friday." into the details."""
    before = make(title="Check the fan", details="Check the fan.", owner=None, project_code=None, priority="P2", due_date=date(2027, 1, 5))
    monkeypatch.setattr(tk, "_written", lambda messages: before.model_copy(update={"title": "Check the fan now", "details": f"Check the fan. {correction}"}))
    after = tk.write_ticket("Check the fan.", Words(["Senthil"], [], [], [], {}), MONDAY, "Asha", before, correction)
    assert (after.title, after.details, after.due_date, after.priority) == ("Check the fan", "Check the fan.", day, level)


@pytest.mark.parametrize(("title", "right"), [
    ("Test the FIFO by the 8th of January", "Test the FIFO"), ("Test the FIFO, due 8 January", "Test the FIFO"), ("Test the FIFO by 9 January", "Test the FIFO by 9 January"), ("Prepare the 8 January review", "Prepare the 8 January review"),
])  # fmt: skip
def test_a_title_does_not_end_with_the_due_date(monkeypatch, title, right):
    said = f"{title}. It is due on 8 January."
    monkeypatch.setattr(tk, "_written", lambda messages: make(title=title, details=f"{title}.", owner=None, project_code=None, priority=None, due_date=date(2027, 1, 8)))
    assert tk.write_ticket(said, Words([], [], [], [], {}), MONDAY, "Asha").title == right


@pytest.mark.parametrize(("heard", "right"), [("Subtica 2, high priority", "subticket 2, high priority"), ("Make two subtacates", "Make two subtickets"), ("Subtitle 2 and subtask 3", "Subtitle 2 and subtask 3"), ("two subtickets", "two subtickets")])
def test_the_word_subticket_is_heard_in_many_ways(heard, right):
    assert tidy(heard, Words([], [], [], [], {}))[0] == right


@pytest.mark.parametrize(("line", "where"), [
    ("Rohith writes the test report.", "2"), ("Rohith should write the test report.", "2"), ("Rohith has the board.", "1"), ("Rohith will help with that.", "1"), ("Rohith needs it by Friday.", "1"), ("Meera checks the clock.", "1"),
])  # fmt: skip
def test_the_next_engineers_work_is_a_subticket_even_if_the_model_says_same(monkeypatch, line, where):
    answer = {"1": "main", "2": "new", "3": "same"}
    monkeypatch.setattr(tk, "_ask_model", lambda *_, **__: SimpleNamespace(json=lambda: {"message": {"content": json.dumps(answer)}}))
    assert tk._sorted(["Bring up the board with subtickets.", "Meera tests the LDO.", line], [], TEAM) == ["main", "1", where]


@pytest.mark.parametrize("correction", ["Change the date to 20 December.", "Make it two weeks earlier.", "The due date is yesterday."])
def test_an_edit_to_a_day_that_is_over_changes_nothing(monkeypatch, correction):
    before = make(title="Check the fan", details="Check the fan.", owner=None, project_code=None, priority=None, due_date=date(2027, 1, 5))
    for model_says in (date(2026, 12, 20), None):
        monkeypatch.setattr(tk, "_written", lambda messages: before.model_copy(update={"due_date": model_says}))
        assert tk.write_ticket("Check the fan by 5 January.", Words([], [], [], [], {}), MONDAY, "Asha", before, correction) == before
    assert tk.wrong_deadline(correction, MONDAY, before.due_date).endswith("is already over")

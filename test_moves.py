"""What counts as saying how far a ticket is, and what must be left alone."""

from datetime import date

import pytest

import moves
from moves import asks_new, by_title, said, without_opening

# said => status [numbers] <how they named it> [what else they said], ! for an order to the bot. "-" is: not about that, or not clear
WEDNESDAY = date(2026, 12, 23)


@pytest.mark.parametrize(("words", "who", "first", "last"), [
    ("I'm on leave tomorrow", "", "12-24", "12-24"),
    ("I am away from 2 to 5 January", "", "01-02", "01-05"),
    ("on leave till Friday", "", "12-23", "12-25"),
    ("I'm on leave till Friday", "", "12-23", "12-25"),
    ("Hi, I’ll be on leave from Monday to Wednesday. Thank you", "", "12-28", "12-30"),
    ("Ravi is on leave from Monday to Wednesday", "Ravi", "12-28", "12-30"),
    ("Ravi Menon will be away on 5 January, please", "Ravi Menon", "01-05", "01-05"),
    ("Tomorrow I am on sick leave", "", "12-24", "12-24"),
    ("I'm on holiday from Friday to Monday", "", "12-25", "12-28"),
    ("I'm away today and tomorrow", "", "12-23", "12-24"),
    ("I will be on leave Dec 28 - Jan 2", "", "12-28", "01-02"),
    ("I'm on leave 28-31 December", "", "12-28", "12-31"),
    ("I'm on leave from 28th December to 3rd", "", "12-28", "01-03"),
    ("I'm away from 30 to 2 January", "", "12-30", "01-02"),
    ("im on leave on Friday", "", "12-25", "12-25"),
])  # fmt: skip
def test_leave_said_in_plain_words(words, who, first, last):
    said = moves.leave(words, WEDNESDAY)
    day = lambda text: date(2027 if text < "12" else 2026, int(text[:2]), int(text[3:]))
    assert (said.who, said.first, said.last, said.back) == (who, day(first), day(last), False)


@pytest.mark.parametrize("words", [
    "I'm on leave", "I am away", "I'm on leave from Monday", "I'm on leave next week", "I'm away for two days", "I'm on leave from 2 to 5", "I'm away till the end of the month",
    "I'm on leave tomorrow afternoon", "I'm on leave from Friday to 2/1", "I'm away till 5", "I am away until 2",
])  # fmt: skip
def test_leave_without_a_clear_end_is_asked_about(words):
    said = moves.leave(words, WEDNESDAY)
    assert said and said.last is None and not said.back


@pytest.mark.parametrize("words", [
    "Ravi is on leave, Meera please take K7-15", "Ravi is on leave tomorrow, give K7-15 to Meera", "I'm on leave tomorrow. Please finish the report", "I'm away at the vendor till Friday",
    "I'm away from my desk", "Is Ravi on leave tomorrow?", "I'm not on leave tomorrow", "I'm on leave tomorrow because of the fever", "The board is on leave till Friday and nobody can test it",
    "Send the leave form by Friday", "Ravi was on leave yesterday", "I am back to testing the board", "15 is done", "Ravi is back with the board", "New ticket, Ravi is on leave tomorrow so check pin 14",
    "Meera and Ravi are on leave tomorrow", "I'm on it", "away", "Ravi is on leave tomorrow but will join the call", "Put it on leave",
    "on Friday", "I'm on Friday", "Ravi is on the 5th", "I'm on it till Friday", "Ravi is going on Monday",
])  # fmt: skip
def test_near_misses_are_not_leave(words):
    assert moves.leave(words, WEDNESDAY) is None


@pytest.mark.parametrize(("words", "who"), [("I'm back", ""), ("Hello, I am back from leave.", ""), ("Ravi is back", "Ravi"), ("I'm back at work", "")])
def test_back_at_work(words, who):
    said = moves.leave(words, WEDNESDAY)
    assert said.back and said.who == who


CASES = """
Move ticket no. 15 to in progress => in_progress [15] !
Move ticket number 15 to In Progress. => in_progress [15] !
Ticket 15 is done. => done [15]
ticket fifteen is done => done [15]
15 is done, 16 is blocked because the board is missing and 17 is still in progress => done [15] | blocked [16] [The board is missing] | in_progress [17]
15 and 16 are done => done [15, 16]
15, 16 and 17 are done. => done [15, 16, 17]
I finished 15 and 16 => done [15, 16]
Done => done 
Done. => done 
This ticket is done => done 
It's done, I uploaded the report. => done  [I uploaded the report]
It is done but the report is missing => -
It's not done yet => -
almost done => -
is 15 done? => -
15 is done? => -
the simulation is done => -
The clock ticket is done => done <clock>
Hi, the pin 14 ticket is done => done <pin 14>
I'm stuck with 16, the license expired => blocked [16] [The license expired]
Blocked, waiting for the vendor => blocked  [Waiting for the vendor]
I am waiting for the board from the vendor => blocked  [Waiting for the board from the vendor]
still working on it => in_progress 
I'm on it => in_progress 
Started 15 => in_progress [15]
I started working on ticket 15 today => in_progress [15]
Please mark it as done => done  !
Mark it as done when the report is in => -
Mark ticket 15 as blocked because the lab is closed. => blocked [15] [The lab is closed] !
move 15 back to to do => assigned [15] !
Move ticket 15 to to-do. => assigned [15] !
Keep it in to do => assigned  !
Set the status of ticket 15 to done => done [15] !
Close ticket 15 => done [15]
15 is no longer blocked => in_progress [15]
Pin 40, not 14 => -
Meera, check pin 14 on the board by Friday. => -
Which pin do you mean, 14 or 40? => -
Start with the 10 MHz clock => -
We finished the layout => -
Finished the layout, starting the DRC tomorrow => -
I'll finish 15 tomorrow => -
The lab is closed => -
ticket number one is complete => done [1]
Ticket 15 completed. Thank you sir. => done [15]
Good evening. Ticket 15 is done and ticket 16 is in progress. => done [15] | in_progress [16]
15 done 16 blocked => -
Make a ticket for Meera to finish the work => -
Create subtickets, ticket 15 is blocked => blocked [15] [Create subtickets]
Move the FIFO ticket to done => done <FIFO> !
15 is on hold => blocked [15]
80 percent done => -
Not started yet => assigned 
The board arrived, so 15 is no longer blocked => in_progress [15] [The board arrived]
Update: 15 is done => done [15]
Is it done? => -
Nobody has started 15 => -
Change the priority to P0 => -
Move it to Friday => -
Move the deadline of ticket 15 to Friday => -
Put it on hold, the customer changed the spec => blocked  [The customer changed the spec] !
"""


def short(move):
    about, note = f"<{move.about}>" * bool(move.about), f"[{move.note}]" * bool(move.note)
    return " ".join(filter(None, [move.status, str(move.ids or ""), about, note, "!" * move.order]))


@pytest.mark.parametrize("line", CASES.strip().splitlines())
def test_only_what_is_clearly_about_a_status_counts(line):
    words, expected = line.split(" => ")
    assert (" | ".join(map(short, said(words))) or "-") == " ".join(expected.split())


# with the programs ATLAS, ORION, MK 2 and MK. {15: ATLAS} is what was said with a number
NAMED = """
ATLAS-15 is done => done [15] {15: ATLAS}
Atlas fifteen is done. => done [15] {15: ATLAS}
atlas one is done => done [1] {1: ATLAS}
Atlas ticket number 15 is blocked, the board is missing => blocked [15] [The board is missing] {15: ATLAS}
the ATLAS 15 ticket is done => done [15] {15: ATLAS}
Atlas 15 and Orion 16 are done => done [15, 16] {15: ATLAS, 16: ORION}
Orion 16 is blocked because Atlas-15 used the last board => blocked [16] [Atlas-15 used the last board] {15: ATLAS, 16: ORION}
MK 2 15 is done => done [15] {15: MK 2}
MK 2 is done => done [2] {2: MK}
the 15 ticket is done => done [15]
Atlas 15 V rail is done => -
Atlas 3.3 volt rail is done => -
Vega 15 is done => -
"""


TITLES = {1: "Run the loopback test", 2: "Update the register map"}


@pytest.mark.parametrize(("words", "found"), [
    ("loopback test is done", (1, "done", "")),
    ("I finished the loopback test", (1, "done", "")),
    ("I am stuck on the register map, no access", (2, "blocked", "No access")),
    ("I started the register map", (2, "in_progress", "")),
    ("the test is done", None),  # one word of a longer title
    ("loopback test is done but the DMA fails", None),
    ("is the loopback test done?", None),
    ("the loopback test report is done", None),
    ("I am blocked, waiting for the loopback test", None),  # that is what they wait for
    ("need two more days for the register map", None),
    ("loopback test is done and the register map is done", None),
])  # fmt: skip
def test_a_title_names_a_ticket_only_when_the_status_is_clearly_said_of_it(words, found):
    got = by_title(words, TITLES)
    assert (got and (got[0], got[1].status, got[1].note)) == found


@pytest.mark.parametrize("line", NAMED.strip().splitlines())
def test_a_ticket_can_be_named_with_its_program(line):
    words, expected = line.split(" => ")
    moves = said(words, {"ATLAS", "ORION", "MK 2", "MK"})
    named = ", ".join(f"{ticket_id}: {program}" for ticket_id, program in sorted(moves[0].programs.items())) if moves else ""
    assert " ".join(filter(None, [" | ".join(map(short, moves)) or "-", f"{{{named}}}" * bool(named)])) == expected


NEW = """
New ticket, Ravi asked me to check the clock on the board
new ticket for me: debug the UART
Ok, a new task. The customer wants the report today
Create a ticket, I am helping Nikhil with the DDR4 timing
Please make me a new ticket for the FIFO test
I got a sudden task from Asha, fix pin 14
Add this to my to-do list, measure the ripple on the 3.3 volt rail
Put the lab cleanup on my list
"""
NOT_NEW = """
Ravi asked me to check the clock
The new ticket is not clear to me
15 is done
Create subtickets, ticket 15 is blocked
Add a comment to ticket 15
Add a photo to the ticket
I started on the new task
Make ticket 15 critical
Make the task due on Friday
New ticket 15 is done
I need a new board for this task
What is on my to-do list?
Mark my task as done
"""


@pytest.mark.parametrize(("words", "new"), [(words, True) for words in NEW.strip().splitlines()] + [(words, False) for words in NOT_NEW.strip().splitlines()])
def test_only_someone_who_says_so_gets_a_new_ticket(words, new):
    assert asks_new(words) is new


@pytest.mark.parametrize(("words", "left"), [
    ("New ticket, check pin 14", "Check pin 14"), ("Ok, new ticket for me: Ravi asked me to check it", "Ravi asked me to check it"), ("New ticket.", "New ticket."),
    ("New ticket for Meera, check pin 14", "New ticket for Meera, check pin 14"), ("Check the new ticket, please", "Check the new ticket, please"),
])  # fmt: skip
def test_the_opening_is_no_part_of_the_ticket(words, left):
    assert without_opening(words) == left


@pytest.mark.parametrize(("words", "asks"), [
    ("Delete it", True), ("please cancel this ticket", True), ("Can you remove it, it was a mistake", True), ("Delete it because the board is wrong.", True), ("Withdraw that ticket please", True), ("ok, delete the ticket it", True),
    ("Delete", False), ("Delete the old logs", False), ("Remove it from the board and test again", False), ("Cancel this order with the vendor", False), ("Don't delete it", False), ("Did you delete it?", False),
])  # fmt: skip
def test_what_asks_to_delete_a_ticket(words, asks):
    assert bool(moves.ASKS_DELETE.fullmatch(words)) is asks

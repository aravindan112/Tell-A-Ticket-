"""What counts as saying how far a ticket is, and what must be left alone."""

import pytest

from moves import said

# said => status [numbers] <how they named it> [what else they said], ! for an order to the bot. "-" is: not about that, or not clear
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


@pytest.mark.parametrize("line", NAMED.strip().splitlines())
def test_a_ticket_can_be_named_with_its_program(line):
    words, expected = line.split(" => ")
    moves = said(words, {"ATLAS", "ORION", "MK 2", "MK"})
    named = ", ".join(f"{ticket_id}: {program}" for ticket_id, program in sorted(moves[0].programs.items())) if moves else ""
    assert " ".join(filter(None, [" | ".join(map(short, moves)) or "-", f"{{{named}}}" * bool(named)])) == expected

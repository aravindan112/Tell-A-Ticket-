"""The day's messages: what to do first, how far it is, and what got done. This file decides and writes; bot.py sends."""

import json
import re
import sqlite3
from datetime import date, datetime, time, timedelta
from html import escape

import store
import ticket as tk

KINDS = {"morning": "09:00", "evening": "17:00", "recap": "18:00"}  # when each goes out, until an admin changes it
STILL_USEFUL = timedelta(hours=2)  # sent this much later at most, if the PC was off at the time
WEEK = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MOST = 5  # tickets in a message; a longer list isn't read
ALSO = 10  # and this many more by their title only
QUIET_DAYS = 2
FORGOTTEN = timedelta(minutes=30)  # a ticket written but not sent for this long was probably forgotten
MARKS = {"P0": "🔴", "P1": "🟠", "P2": "🔵", "P3": "⚪"}
SIGNS = {"assigned": "▫️", "in_progress": "▶️", "blocked": "⛔", "done": "✅"}
LEVELS = {"P0": "P0 Critical", "P1": "P1 High", "P2": "P2 Medium", "P3": "P3 Low"}

# --- when -------------------------------------------------------------------


def time_of(db: sqlite3.Connection, kind: str) -> time | None:
    value = store.setting(db, kind, KINDS[kind])
    return None if value == "off" else time.fromisoformat(value)


def workdays(db: sqlite3.Connection) -> list[str]:
    return store.setting(db, "days", "mon tue wed thu fri").split()


def holidays(db: sqlite3.Connection) -> list[str]:
    return store.setting(db, "holidays", "").split()


def is_workday(db: sqlite3.Connection, day: date) -> bool:
    return WEEK[day.weekday()] in workdays(db) and day.isoformat() not in holidays(db)


def workdays_since(db: sqlite3.Connection, moment: str, today: date) -> int:
    """0 for today, 1 if it was on the last working day or the days off after it, and so on. Counts at most 60 days back."""
    then = datetime.fromisoformat(moment).date()
    return sum(is_workday(db, today - timedelta(n)) for n in range(min((today - then).days, 60)))


def due(db: sqlite3.Connection, now: datetime) -> list[str]:
    """The messages whose time has come today."""
    if not is_workday(db, now.date()):
        return []
    times = {kind: datetime.combine(now.date(), at, tk.IST) for kind in KINDS if (at := time_of(db, kind))}
    return [kind for kind, at in times.items() if at <= now < at + STILL_USEFUL]



def reminded(db: sqlite3.Connection, row: sqlite3.Row) -> datetime | None:
    """When we last reminded someone that this ticket isn't sent, if they haven't changed it since."""
    last = db.execute("SELECT max(created_at) FROM outbox WHERE ticket_id = ? AND person_id = ?", (row["id"], row["requester_id"])).fetchone()[0]
    # what was queued sooner than that is the ticket itself, held up by the network
    return datetime.fromisoformat(last) if last and datetime.fromisoformat(last) >= datetime.fromisoformat(row["updated_at"]) + FORGOTTEN else None


def unsent(db: sqlite3.Connection, now: datetime) -> list[sqlite3.Row]:
    """Tickets somebody wrote but neither sent nor cancelled, and should hear about now: once the same day, and in the evening
    until a working day has passed."""
    evening = "evening" in due(db, now)

    def forgotten(row: sqlite3.Row) -> bool:
        changed, last = datetime.fromisoformat(row["updated_at"]), reminded(db, row)
        if now - changed < FORGOTTEN:
            return False
        if not last and changed.date() == now.date():
            return True
        return evening and workdays_since(db, row["updated_at"], now.date()) <= 1 and (not last or now - last >= STILL_USEFUL)

    rows = db.execute("SELECT tickets.* FROM tickets JOIN cards ON ticket_id = id AND person_id = requester_id WHERE status = 'draft' AND updated_at IS NOT NULL")
    return [row for row in rows.fetchall() if forgotten(row)]


USAGE = """To change them, send for example:
/reminders morning 9:30
/reminders evening off
/reminders days mon-sat
/reminders holiday 26 Jan
/reminders workday 26 Jan (takes the holiday away again)"""


def schedule(db: sqlite3.Connection, today: date) -> str:
    says = {"morning": "Morning, each person's most important tickets", "evening": "Evening, how far are you", "recap": "Recap for admins and project managers"}
    lines = [f"{says[kind]}: {f'{at:%H:%M}' if (at := time_of(db, kind)) else 'off'}" for kind in KINDS]
    off = [f"{day:%a} {day.day} {day:%b}" for text in sorted(holidays(db)) if (day := date.fromisoformat(text)) >= today]
    days = ", ".join(day.capitalize() for day in workdays(db)) or "none"
    return "\n".join(["⏰ Messages I send by myself, the same for everyone", *lines, "A ticket you wrote but didn't send: after 30 minutes, and with the evening message", f"Days: {days}", f"Holidays: {', '.join(off) or 'none'}", "", USAGE])


def change(db: sqlite3.Connection, words: str, today: date) -> bool:
    """Carry out what an admin wrote after /reminders. False if it isn't clear."""
    what, _, rest = words.lower().strip().partition(" ")
    rest = rest.strip()
    if what in KINDS:
        if rest == "off":
            store.set_setting(db, what, "off")
            return True
        said = re.fullmatch(r"(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?", rest)
        if not said:
            return False
        hour, minute = int(said[1]), int(said[2] or 0)
        if said[3]:
            hour = hour % 12 + 12 * (said[3] == "pm")
        elif what != "morning" and hour < 8:  # nobody means 5 in the morning by "evening 5"
            hour += 12
        if hour > 21 or minute > 59:  # later than this, the two hours in which it may still go out would pass midnight
            return False
        store.set_setting(db, what, f"{hour:02}:{minute:02}")
        return True
    if what == "days":
        if span := re.fullmatch(r"(\w{3})\w*\s*(?:-|to)\s*(\w{3})\w*", rest):
            if not {span[1], span[2]} <= set(WEEK) or WEEK.index(span[1]) > WEEK.index(span[2]):
                return False
            chosen = WEEK[WEEK.index(span[1]) : WEEK.index(span[2]) + 1]
        else:
            named = {word[:3] for word in re.findall(r"[a-z]{3,}", rest)}
            chosen = [day for day in WEEK if day in named]
            if not chosen or named - set(WEEK):
                return False
        store.set_setting(db, "days", " ".join(chosen))
        return True
    if what in ("holiday", "workday"):
        day = tk.spoken_date(f"by {rest}", today) or (date.fromisoformat(rest) if re.fullmatch(r"\d{4}-\d\d-\d\d", rest) else None)
        if not day or day < today:
            return False
        kept = {text for text in holidays(db) if text >= today.isoformat()} - {day.isoformat()}
        store.set_setting(db, "holidays", " ".join(sorted(kept | ({day.isoformat()} if what == "holiday" else set()))))
        return True
    return False


# --- which tickets ----------------------------------------------------------


def _open(db: sqlite3.Connection, person_id: int) -> list[tuple[sqlite3.Row, tk.Ticket]]:
    """Their open tickets, without those that wait for subtickets someone else is doing."""
    parts = store.progress(db)
    waits = {ticket_id for ticket_id, part in parts.items() if part["done"] < part["total"]}
    rows = db.execute(f"SELECT * FROM tickets WHERE owner_id = ? AND status IN {store.OPEN}", (person_id,)).fetchall()
    return [(row, tk.Ticket.model_validate_json(row["ticket"])) for row in rows if row["id"] not in waits]


def in_order(db: sqlite3.Connection, person_id: int, today: date) -> list[int]:
    """Their open tickets, the one to do first in front: late, due today, P0, blocked, in progress, new, and the rest."""

    def place(row: sqlite3.Row, ticket: tk.Ticket) -> tuple:
        if ticket.due_date and ticket.due_date <= today:
            group = 0 if ticket.due_date < today else 1
        elif ticket.priority == "P0":
            group = 2
        else:
            group = {"blocked": 3, "in_progress": 4}.get(row["status"], 5)
        return group, ticket.priority or "P9", ticket.due_date or date.max, row["id"]

    return [row["id"] for row, _ in sorted(_open(db, person_id), key=lambda pair: place(*pair))]


def told_today(db: sqlite3.Connection, row: sqlite3.Row, today: date) -> sqlite3.Row | None:
    """The last thing the owner said about how far it is today. Only starting it says nothing about that, unless we just asked."""
    asked = f"{time_of(db, 'evening') or time.max:%H:%M}"
    return db.execute(
        """SELECT * FROM history WHERE ticket_id = ? AND person_id = ? AND substr(at, 1, 10) = ? AND (kind IN ('comment', 'still')
           OR kind = 'status' AND (text NOT LIKE 'moved it to In progress%' OR substr(at, 12, 5) >= ?)) ORDER BY id DESC""",
        (row["id"], row["owner_id"], today.isoformat(), asked),
    ).fetchone()


def to_ask_about(db: sqlite3.Connection, person_id: int, today: date) -> list[int]:
    """Not finished or blocked, and nothing heard about it today. Admins, who hand work on, are only asked about what is started or due."""
    all_of_it = not store.directs(store.person(db, person_id))
    asked = {
        row["id"]
        for row, ticket in _open(db, person_id)
        if (row["status"] == "in_progress" or row["status"] == "assigned" and (all_of_it or ticket.due_date and ticket.due_date <= today)) and not told_today(db, row, today)
    }
    return [ticket_id for ticket_id in in_order(db, person_id, today) if ticket_id in asked]


# --- the words --------------------------------------------------------------


def _state(db: sqlite3.Connection, row: sqlite3.Row, ticket: tk.Ticket, today: date) -> str:
    said = {"assigned": "to do", "in_progress": "in progress", "blocked": "blocked", "done": "✅ done", "cancelled": "cancelled", "new": "no owner"}[row["status"]]
    if row["status"] == "assigned" and row["assigned_at"]:
        waiting = workdays_since(db, row["assigned_at"], today)
        said = "new" if waiting <= 1 else f"not started for {waiting} working days"
    if row["status"] == "blocked" and row["blocked_reason"]:
        said += f", {row['blocked_reason'][:80]}"
    when = None
    if ticket.due_date and row["status"] in store.OPEN:
        days = (today - ticket.due_date).days
        when = f"{days} day{'s' * (days != 1)} late" if days > 0 else "due today" if not days else "due tomorrow" if days == -1 else f"due {ticket.due_date:%a} {ticket.due_date.day} {ticket.due_date:%b}"
    return " · ".join(filter(None, [when, said]))


def _short(text: str, most: int = 90) -> str:
    return text if len(text) <= most else text[: most - 1].rstrip() + "…"


def _block(db: sqlite3.Connection, row: sqlite3.Row, today: date) -> str:
    ticket = tk.Ticket.model_validate_json(row["ticket"])
    about = " · ".join(filter(None, [store.number(row), LEVELS.get(ticket.priority)]))
    return f"{MARKS.get(ticket.priority, '▫️')} <b>{escape(about, quote=False)}</b> · {escape(f'{_state(db, row, ticket, today)}\n{_short(ticket.title)}', quote=False)}"


def _line(row: sqlite3.Row) -> str:
    return escape(f"{store.number(row)} {_short(store.title(row), 60)}", quote=False)


Message = tuple[str, list[list[tuple[str, str]]]]  # HTML, and rows of buttons


def nobody_has(db: sqlite3.Connection, person: sqlite3.Row) -> list[sqlite3.Row]:
    """Tickets without an owner that this person can give to somebody."""
    return db.execute(f"SELECT id, ticket FROM tickets WHERE status = 'new' AND {store.sees(person)} ORDER BY id").fetchall()


def morning(db: sqlite3.Connection, person: sqlite3.Row, ids: list[int], now: datetime) -> Message:
    today, first = now.date(), person["name"].split()[0]
    shown = [row for ticket_id in ids if (row := store.get(db, ticket_id)) and row["owner_id"] == person["id"]]
    others = [ticket_id for ticket_id in in_order(db, person["id"], today) if ticket_id not in ids]
    hello = f"☀️ <b>Good morning {escape(first)}.</b> Start with:" if now.hour < 12 else f"📋 <b>Your tickets, {escape(first)}.</b> Start with:"
    parts = [hello] if shown else [hello.removesuffix(" Start with:")]
    parts += [_block(db, row, today) for row in shown]
    if others:
        also = [_line(store.get(db, ticket_id)) for ticket_id in others[:ALSO]]
        parts.append("\n".join(["<b>Then</b>", *also, *([f"+ {len(others) - ALSO} more on the dashboard"] if len(others) > ALSO else [])]))
    if store.directs(person):
        nobody = nobody_has(db, person)
        if nobody:
            names = [_line(row) for row in nobody[:MOST]]
            parts.append("❓ <b>Nobody has these yet</b>\n" + "\n".join(names) + (f"\n+ {len(nobody) - MOST} more" if len(nobody) > MOST else ""))
    steps = {"assigned": [("Start", "start")], "blocked": [("Go on with", "start")], "in_progress": [("Blocked", "block"), ("Done", "done")]}
    rows = [[(f"{text} #{row['id']}", f"day:{action}:{row['id']}") for text, action in steps.get(row["status"], [])] for row in shown]
    single = [button for row in rows if len(row) == 1 for button in row]
    return "\n\n".join(parts), [row for row in rows if len(row) > 1] + [single[i : i + 2] for i in range(0, len(single), 2)]


def evening(db: sqlite3.Connection, person: sqlite3.Row, ids: list[int], now: datetime) -> Message:
    today, parts, buttons, going = now.date(), [], [], 0
    for ticket_id in ids:
        row = store.get(db, ticket_id)
        if not row or row["owner_id"] != person["id"]:
            continue
        said = told_today(db, row, today)
        parts.append(_block(db, row, today) + ("\n👍 Thanks, noted" if said else ""))
        if not said and row["status"] in ("assigned", "in_progress"):
            started = row["status"] == "in_progress"
            going += started
            middle = (f"Still on #{ticket_id}", f"day:still:{ticket_id}") if started else (f"Started #{ticket_id}", f"day:start:{ticket_id}")
            buttons.append([middle, (f"Blocked #{ticket_id}", f"day:block:{ticket_id}"), (f"Done #{ticket_id}", f"day:done:{ticket_id}")])
    first = escape(person["name"].split()[0])
    if not buttons:
        return "\n\n".join([f"🌙 <b>All updated, thank you {first}.</b>", *parts]), []
    example = buttons[0][0][1].split(":")[2]
    hint = f"Tap a button, or tell me by voice or text: “{example} is done” or “{example} is blocked, the board is missing”."
    rest = [[("Still on all the rest", "day:still:0")]] if going > 1 else []
    return "\n\n".join([f"🌇 <b>{first}, how far are these?</b>", *parts, hint]), buttons + rest


def recap(db: sqlite3.Connection, viewer: sqlite3.Row, now: datetime) -> Message | None:
    """What happened today with the tickets this person may see. Each ticket is named once."""
    today = now.date()
    day = today.isoformat()
    rows = db.execute(  # what was finished before today isn't in here
        f"SELECT * FROM tickets WHERE (status IN {store.OPEN} OR status = 'done' AND done_at >= ?) AND ticket != '' AND {store.sees(viewer)}", (day,)
    ).fetchall()
    last = dict(
        db.execute(  # news about a part is news about its main ticket
            """SELECT id, max(at) FROM (SELECT ticket_id AS id, at FROM history WHERE kind != 'renamed' UNION ALL SELECT parent_id, at FROM history
               JOIN tickets ON tickets.id = ticket_id WHERE parent_id IS NOT NULL AND kind != 'renamed') GROUP BY id"""
        ).fetchall()
    )
    open_ids = {row["id"] for row in rows if row["status"] in store.OPEN}
    seen = {row["parent_id"] for row in rows}
    # whoever doesn't see the parts, a project manager, hears here that one is blocked
    stuck = {ticket_id: part["blocked"] for ticket_id, part in store.progress(db).items() if part["blocked"] and ticket_id not in seen}
    groups = {"✅ <b>Finished today</b>": [], "⛔ <b>Blocked</b>": [], "⏰ <b>Late</b>": [], "❓ <b>Nobody has these yet</b>": [], "🙋 <b>Engineers added for themselves today</b>": [],
              "▶️ <b>Started today</b>": [], f"💤 <b>No news for {QUIET_DAYS} days or more</b>": []}  # fmt: skip
    done, blocked, late, nobody, added, started, quiet = groups.values()
    engineers = store.engineers(db)
    for row in rows:
        ticket = tk.Ticket.model_validate_json(row["ticket"])
        if row["status"] == "done":
            done.append((row, ticket))
        elif row["status"] == "blocked" or row["id"] in stuck:
            blocked.append((row, ticket))
        elif ticket.due_date and ticket.due_date < today:
            late.append((row, ticket))
        elif row["status"] == "new":
            nobody.append((row, ticket))
        elif store.self_added(row, engineers) and row["created_at"].startswith(day):
            added.append((row, ticket))
        elif (row["started_at"] or "").startswith(day):
            started.append((row, ticket))
        elif row["status"] == "in_progress" and workdays_since(db, last.get(row["id"], row["created_at"]), today) >= QUIET_DAYS:
            quiet.append((row, ticket))
    still_open = sum(row["id"] in open_ids and row["parent_id"] not in open_ids for row in rows)
    if not still_open and not done:
        return None

    def line(row: sqlite3.Row, ticket: tk.Ticket) -> str:
        who = row["owner_id"] and store.name(db, row["owner_id"]) + ", self-added" * store.self_added(row, engineers)
        why = None
        if row["status"] == "blocked":
            why = row["blocked_reason"]
        elif count := stuck.get(row["id"]):
            why = f"{count} subticket{'s' * (count != 1)} blocked"
        elif row["status"] != "done" and ticket.due_date and ticket.due_date < today:
            why = f"due {ticket.due_date.day} {ticket.due_date:%b}"
        about = " · ".join(filter(None, [store.number(row), ticket.priority]))
        text = f"{MARKS.get(ticket.priority, '▫️')} {about} · {_short(ticket.title, 60)}"
        return escape(text + (f" ({who})" if who else "") + (f": {_short(why, 60)}" if why else ""), quote=False)

    for most in range(MOST, 0, -1):  # fewer of each on a busy day, or Telegram refuses the whole message
        parts = [f"📊 <b>Recap, {now:%a} {today.day} {now:%b}</b>\n{len(done)} finished · {still_open} open · {len(blocked)} blocked · {len(late)} late"]
        for title, tickets in groups.items():
            if tickets:
                tickets.sort(key=lambda pair: (pair[1].priority or "P9", pair[1].due_date or date.max))
                more = [f"+ {len(tickets) - most} more"] if len(tickets) > most else []
                parts.append("\n".join([title, *(line(*pair) for pair in tickets[:most]), *more]))
        if len("".join(parts).encode("utf-16-le", "replace")) < 2 * 3800:  # the way Telegram counts, of 4096
            break
    if len(parts) == 1:
        parts.append("A quiet day: nothing is late, blocked or waiting for an owner.")
    if blocked or late or quiet:
        parts.append("💬 To know more, ask in the ticket's messages on the /dashboard. The engineer gets it here.")
    return "\n\n".join(parts), []


def write(db: sqlite3.Connection, person: sqlite3.Row, kind: str, now: datetime) -> tuple[Message, list[int]] | None:
    """Today's message for this person and the tickets in it, or None if there is nothing to say."""
    if kind == "recap":
        message = recap(db, person, now) if store.may_raise(person) else None
        return message and (message, [])
    ids = (in_order if kind == "morning" else to_ask_about)(db, person["id"], now.date())[:MOST]
    if not ids and not (kind == "morning" and store.directs(person) and nobody_has(db, person)):
        return None
    return again(db, person, kind, ids, now), ids


def again(db: sqlite3.Connection, person: sqlite3.Row, kind: str, ids: list[int], now: datetime) -> Message:
    """The same message as it reads now, after a tap."""
    return (morning if kind == "morning" else evening)(db, person, ids, now)


# --- what was sent ----------------------------------------------------------


def last(db: sqlite3.Connection, person_id: int, kind: str) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM daily WHERE person_id = ? AND kind = ?", (person_id, kind)).fetchone()


def note(db: sqlite3.Connection, person_id: int, kind: str, message_id: int | None, ids: list[int], day: date | None) -> None:
    """`day` None: they asked for it themselves, so today's own message still comes. `message_id` None: nothing was sent, and the old one stays."""
    with db:
        db.execute(
            """INSERT INTO daily VALUES (:who, :kind, :day, :message, :ids) ON CONFLICT DO UPDATE
               SET day = coalesce(:day, day), message_id = coalesce(:message, message_id), tickets = iif(:message IS NULL, tickets, :ids)""",
            {"who": person_id, "kind": kind, "day": day and day.isoformat(), "message": message_id, "ids": json.dumps(ids)},
        )

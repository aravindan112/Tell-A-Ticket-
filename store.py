"""People, tickets, history and unsent messages in one SQLite file, shared by the bot and the dashboard."""

import contextlib
import csv
import functools
import os
import re
import secrets
import shutil
import sqlite3
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path

import guard
import moves
from ticket import IST, Part, Ticket, Words, _code, _has, _letters, changes, load_words, not_a_deadline, one_line

HERE = Path(__file__).parent
DB_FILE = HERE / "tickets.db"
PEOPLE_FILE = HERE / "people.csv"
KEEP_FREE = 5_000_000_000  # a full disk would stop the bot and the backups too
FILES_A_DAY = 300_000_000  # from one person

SCHEMA = """
CREATE TABLE IF NOT EXISTS people (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, active INTEGER NOT NULL DEFAULT 1,
    telegram_id INTEGER UNIQUE, invite_code TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'draft',  -- draft, cancelled, new, assigned, in_progress, blocked, done
    requester_id INTEGER NOT NULL REFERENCES people(id), owner_id INTEGER REFERENCES people(id),
    source TEXT NOT NULL, ticket TEXT NOT NULL, blocked_reason TEXT,
    voice_message_id INTEGER NOT NULL,
    created_at TEXT NOT NULL, assigned_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS voice_corrections (
    ticket_id INTEGER NOT NULL REFERENCES tickets(id), message_id INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY, ticket_id INTEGER NOT NULL REFERENCES tickets(id), person_id INTEGER REFERENCES people(id),
    at TEXT NOT NULL, kind TEXT NOT NULL,  -- raised, assigned, status, edited, comment, file, still
    text TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS history_ticket ON history(ticket_id);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY, person_id INTEGER NOT NULL REFERENCES people(id),
    ticket_id INTEGER REFERENCES tickets(id),  -- empty: news about the team, not a ticket
    text TEXT,  -- empty: their message about this ticket, written when it is sent
    created_at TEXT NOT NULL, sent_at TEXT, problem TEXT);
CREATE INDEX IF NOT EXISTS outbox_waiting ON outbox(person_id) WHERE sent_at IS NULL;
CREATE TABLE IF NOT EXISTS cards (  -- the one Telegram message each person has about a ticket
    ticket_id INTEGER NOT NULL REFERENCES tickets(id), person_id INTEGER NOT NULL REFERENCES people(id),
    message_id INTEGER NOT NULL,
    question_id INTEGER,  -- a question the bot asked about it that isn't answered yet
    stale INTEGER NOT NULL DEFAULT 0,  -- the ticket changed since the message was written
    PRIMARY KEY (ticket_id, person_id)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS pending (  -- strangers who sent /start and wait for an admin
    telegram_id INTEGER PRIMARY KEY, name TEXT NOT NULL, username TEXT, at TEXT NOT NULL, refused INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS files (  -- the contents are in the files folder, named by id
    id INTEGER PRIMARY KEY, history_id INTEGER NOT NULL REFERENCES history(id), ticket_id INTEGER NOT NULL REFERENCES tickets(id),
    name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS daily (  -- the last morning message, evening question and recap each person got
    person_id INTEGER NOT NULL REFERENCES people(id), kind TEXT NOT NULL, day TEXT, message_id INTEGER, tickets TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (person_id, kind)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS misheard (heard TEXT PRIMARY KEY COLLATE NOCASE, program TEXT NOT NULL);  -- put right with a tap, so it is known next time
CREATE TABLE IF NOT EXISTS programs (name TEXT PRIMARY KEY COLLATE NOCASE, now TEXT);  -- added on the dashboard, or an old name and what it is called now
CREATE TABLE IF NOT EXISTS imported (name TEXT PRIMARY KEY);  -- names already taken from people.csv
CREATE TABLE IF NOT EXISTS unfinished (  -- what someone sent that is being worked on; still here after a start: it was cut off
    person_id INTEGER NOT NULL REFERENCES people(id), message_id INTEGER NOT NULL, PRIMARY KEY (person_id, message_id)) WITHOUT ROWID;
"""
ADDED = {  # columns that older databases lack; `session` is part of every sign-in, so a new value signs the person out
    # away_from, away_to: the first and last day of their leave, and never why
    # reports_to: the admin above them; reads: "all" or "own" where a super admin chose something else than what the level reads
    "people": {name: "TEXT NOT NULL DEFAULT ''" for name in ("role", "team", "also_called", "session", "reads", "away_from", "away_to")} | {"reports_to": "INTEGER"},
    # note: what to check before sending it; parent_id: the main ticket of a subticket
    "tickets": {"revision": "TEXT", "started_at": "TEXT", "done_at": "TEXT", "note": "TEXT", "parent_id": "INTEGER"},
    "outbox": {"history_id": "INTEGER", "read_at": "TEXT", "silent": "INTEGER NOT NULL DEFAULT 0"},  # what the news is, when the person saw it, and whether the phone stays quiet
}
INDEXES = """
CREATE INDEX IF NOT EXISTS tickets_owner ON tickets(owner_id);
CREATE INDEX IF NOT EXISTS tickets_requester ON tickets(requester_id);
CREATE INDEX IF NOT EXISTS tickets_parent ON tickets(parent_id) WHERE parent_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS outbox_unread ON outbox(person_id) WHERE read_at IS NULL;
"""
PROGRAM_HINTS = 10  # so many of the last used programs are named to the speech model
BUSY, OVERLOADED = 4, 7  # open tickets at which a person is shown as busy, and as overloaded
PENDING_SHOWN = 200  # more requests than this is someone playing with the bot
OPEN = ("new", "assigned", "in_progress", "blocked")
LABELS = {"new": "No owner", "assigned": "To do", "in_progress": "In progress", "blocked": "Blocked", "done": "Done", "cancelled": "Deleted"}
ALL_DONE = "closed the last open subticket"
BACK = "brought it back"
WITH_LAST = " with the last subticket"  # behind "moved it to Done"
ROLES = ("super", "admin", "manager", "")  # empty: engineer


def now() -> str:
    return datetime.now(IST).isoformat(timespec="seconds")


class Database(sqlite3.Connection):
    """`with db:` inside another one belongs to it, so an action is saved as a whole or not at all. It is also much
    faster: the disk is slow at each save, and each save wakes every open dashboard."""

    depth = 0

    def __enter__(self):
        self.depth += 1
        return super().__enter__()

    def __exit__(self, *error):
        self.depth -= 1
        return False if self.depth else super().__exit__(*error)


def whole(action):
    """Everything this function saves is one save."""

    @functools.wraps(action)
    def saved(db, *args, **kwargs):
        with db:
            return action(db, *args, **kwargs)

    return saved


def open_db(path: str | Path = DB_FILE, *, again: bool = False) -> sqlite3.Connection:
    """again: this program has opened it before, so only connect. The dashboard does that for every request."""
    # shortcut: SQLite on one PC, move to PostgreSQL when several offices write at once
    # the dashboard opens and uses one connection from different threads, but never from two at once
    db = sqlite3.connect(path, check_same_thread=False, factory=Database)
    db.row_factory = sqlite3.Row
    if again:
        return db
    db.execute("PRAGMA journal_mode = WAL")  # the dashboard can read while the bot writes, and saving is faster
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # what the last run left in tickets.db-wal goes into tickets.db itself
    db.executescript(SCHEMA)
    for table, columns in ADDED.items():
        have = {column["name"] for column in db.execute(f"PRAGMA table_info({table})")}
        if table == "people" and "role" in have and "reads" not in have:  # before there were teams, every admin could do everything
            with db:
                db.execute("UPDATE people SET role = 'super' WHERE role IN ('admin', 'head')")
        for name, kind in columns.items():
            if name not in have:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
    db.executescript(INDEXES)
    return db


BACKUPS = "tickets-????-??-??.db"  # the daily ones; a copy somebody made by hand has another name and is left alone


def _whole(file: Path) -> bool:
    """Not empty and not cut short: its first bytes say how long a database is."""
    with file.open("rb") as copy:
        head = copy.read(32)
    pages = int.from_bytes(head[16:18]) * int.from_bytes(head[28:32])
    return head.startswith(b"SQLite format 3\0") and file.stat().st_size >= pages > 0


def backups() -> list[Path]:
    """The daily copies that are whole, the oldest first."""
    return [file for file in sorted((HERE / "backups").glob(BACKUPS)) if _whole(file)]


def back_up(source: Path = DB_FILE) -> None:
    """One copy a day, the last 14 kept. It is on the same disk, so it helps after a mistake, not after a dead PC.
    It has its own connection, so it can run beside the bot."""
    file = HERE / "backups" / f"tickets-{now()[:10]}.db"
    if file.exists() and _whole(file):
        return
    file.parent.mkdir(exist_ok=True)
    part = file.with_suffix(".part")  # it gets the real name only when it is complete
    for left in file.parent.glob("tickets-*.part"):  # from a copy that a stop cut off
        left.unlink()
    try:
        with contextlib.closing(sqlite3.connect(source)) as db:
            db.execute("VACUUM INTO ?", (str(part),))
        with part.open("r+b") as copy:
            os.fsync(copy.fileno())  # on the disk before it counts, or a power cut leaves an empty one
        part.replace(file)
    finally:
        part.unlink(missing_ok=True)
    good = backups()
    for old in [*set(file.parent.glob(BACKUPS)) - set(good), *good[:-14]]:
        old.unlink()


def setting(db: sqlite3.Connection, name: str, default: str) -> str:
    row = db.execute("SELECT value FROM settings WHERE name = ?", (name,)).fetchone()
    return row["value"] if row else default


def set_setting(db: sqlite3.Connection, name: str, value: str) -> None:
    with db:
        db.execute("INSERT INTO settings VALUES (?, ?) ON CONFLICT DO UPDATE SET value = excluded.value", (name, value))


def note_unfinished(db: sqlite3.Connection, person_id: int, message_id: int) -> None:
    with db:  # saved at once: the program may be ended at any moment
        db.execute("INSERT OR IGNORE INTO unfinished VALUES (?, ?)", (person_id, message_id))


def finished(db: sqlite3.Connection, person_id: int, message_id: int) -> None:
    with db:
        db.execute("DELETE FROM unfinished WHERE person_id = ? AND message_id = ?", (person_id, message_id))


# --- people -----------------------------------------------------------------


class NotAllowed(ValueError):
    """A change the rules forbid. The message is shown to the person who tried."""


NOT_THEM = "You can't give this ticket to that person."  # without a name, or trying numbers would list the team


def import_people(db: sqlite3.Connection, file: Path = PEOPLE_FILE) -> None:
    """Add anyone in people.csv who isn't in the database yet. After that the Team page is in charge of them."""
    with file.open(encoding="utf-8-sig", newline="") as lines:  # utf-8-sig: Excel adds a BOM
        rows = [{key: one_line(value or "") for key, value in row.items() if isinstance(key, str)} for row in csv.DictReader(lines)]
    # `imported` too, or someone renamed on the Team page would come back under the old name
    known = {one_line(row["name"]) for row in db.execute("SELECT name FROM people UNION SELECT name FROM imported")}  # older ones may have two spaces
    first_time = not db.execute("SELECT 1 FROM people WHERE active AND role = 'super'").fetchone()
    for row in rows:
        name = row.get("name")
        role = row.get("role", "").lower()
        role = role if role in ROLES else ""
        if name and name not in known:
            add_person(db, name, role, row.get("team", ""), row.get("also_called", ""))
            known.add(name)
        elif name and first_time:  # nobody could manage the team otherwise
            with db:
                details = (role, row.get("team", ""), row.get("also_called", ""), name)
                db.execute("UPDATE people SET role = ?, team = ?, also_called = ? WHERE name = ?", details)
    with db:
        db.executemany("INSERT OR IGNORE INTO imported VALUES (?)", [(row["name"],) for row in rows if row.get("name")])


def add_person(db: sqlite3.Connection, name: str, role: str = "", team: str = "", also_called: str = "", reports_to: int | None = None, reads: str = "") -> int:
    """Add someone, with a one-time link. Whoever had this name before and left keeps their own tickets, under a longer name."""
    name, team = one_line(name), one_line(team)
    _can_report(db, None, reports_to)
    old = db.execute("SELECT * FROM people WHERE name = ?", (name,)).fetchone()
    if old and old["active"]:
        raise NotAllowed(f"{name} is already on the team.")
    with db:
        if old:
            earlier = f"{name} (former, {old['id']})"
            db.execute("UPDATE people SET name = ? WHERE id = ?", (earlier, old["id"]))
            _rename_on_tickets(db, old["id"], earlier)
        return db.execute(
            "INSERT INTO people (name, role, team, also_called, reports_to, reads, invite_code) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (name, role, team, also_called, reports_to, reads, secrets.token_urlsafe(9)),
        ).lastrowid


def _rename_on_tickets(db: sqlite3.Connection, person_id: int, name: str) -> None:
    for row in db.execute("SELECT id, status, ticket FROM tickets WHERE owner_id = ?", (person_id,)).fetchall():
        ticket = Ticket.model_validate_json(row["ticket"]).model_copy(update={"owner": name})
        db.execute("UPDATE tickets SET ticket = ? WHERE id = ?", (ticket.model_dump_json(), row["id"]))
        if row["status"] not in ("done", "cancelled"):  # years of closed ones would be hundreds of edits in Telegram
            _changed(db, row["id"])


# true while someone else could still sign in and manage the team
ANOTHER_ADMIN = "EXISTS (SELECT 1 FROM people WHERE active AND role = 'super' AND telegram_id IS NOT NULL AND id != :id)"
LAST_ADMIN = "This is the only super admin who can sign in. Make someone else a super admin first."


def _can_report(db: sqlite3.Connection, person_id: int | None, boss_id: int | None) -> None:
    """Refuses a line that leads nowhere, or in a circle."""
    boss = person(db, boss_id)
    if boss_id and not (boss and directs(boss)):
        raise NotAllowed("People report to an admin.")
    if person_id and boss and boss_id in branch(db, person_id):
        raise NotAllowed(f"That would be a circle: {boss['name']} reports to them.")


def _leads_nobody(db: sqlite3.Connection, person_id: int) -> None:
    """Checked before an admin becomes an engineer or leaves, or their people would have nobody above them."""
    if count := db.execute("SELECT count(*) FROM people WHERE active AND reports_to = ?", (person_id,)).fetchone()[0]:
        raise NotAllowed(f"{plural(count, 'person', 'people')} report{'s' * (count == 1)} to {name(db, person_id)}. Choose someone else for them first.")


def plural(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


@whole
def change_person(db: sqlite3.Connection, person_id: int, name: str, role: str, team: str, also_called: str, reports_to: int | None = None, reads: str = "") -> None:
    name, team = one_line(name), one_line(team)
    _can_report(db, person_id, reports_to)
    if role not in ("super", "admin"):
        _leads_nobody(db, person_id)
    if db.execute("SELECT 1 FROM people WHERE name = ? AND id != ?", (name, person_id)).fetchone():
        raise NotAllowed(f"Someone else is already called {name}.")
    with db:
        done = db.execute(
            f"""UPDATE people SET name = :name, role = :role, team = :team, also_called = :also_called, reports_to = :reports_to, reads = :reads
                WHERE id = :id AND active AND (:role = 'super' OR role != 'super' OR {ANOTHER_ADMIN})""",
            {"id": person_id, "name": name, "role": role, "team": team, "also_called": also_called, "reports_to": reports_to, "reads": reads},
        ).rowcount
        if not done:
            raise NotAllowed(LAST_ADMIN)
        # they may have lost sight of some tickets, and so may the admin they had
        db.execute(
            f"""UPDATE cards SET stale = 1 WHERE (person_id = ? OR person_id IN (SELECT id FROM people WHERE role = 'admin'))
                AND ticket_id IN (SELECT id FROM tickets WHERE status IN {OPEN} OR status = 'draft')""",
            (person_id,),
        )
        _rename_on_tickets(db, person_id, name)


def sign_out(db: sqlite3.Connection, person_id: int) -> None:
    """End this person's sign-ins on every phone and computer."""
    with db:
        db.execute("UPDATE people SET session = ? WHERE id = ?", (secrets.token_hex(8), person_id))


def disconnect(db: sqlite3.Connection, person_id: int, by: int, leave: bool = False) -> None:
    """Cut someone's phone and browser off: for a lost phone (they get a new link), or because they leave."""
    if leave and (count := open_count(db, person_id)):
        raise NotAllowed(f"Give their {count} open ticket{'s' * (count > 1)} to someone else first.")
    if leave:
        _leads_nobody(db, person_id)
    with db:
        done = db.execute(
            f"""UPDATE people SET telegram_id = NULL, active = :active, invite_code = :code
                WHERE id = :id AND active AND (role != 'super' OR {ANOTHER_ADMIN})""",
            {"id": person_id, "active": not leave, "code": None if leave else secrets.token_urlsafe(9)},
        ).rowcount
        if done:  # the messages are in a chat that is no longer theirs
            db.execute("DELETE FROM cards WHERE person_id = ?", (person_id,))
        if done and leave:  # someone must still hear that the work they asked for is blocked or finished
            db.execute(f"UPDATE tickets SET requester_id = ? WHERE requester_id = ? AND status IN {OPEN}", (by, person_id))
    if not done:
        raise NotAllowed(LAST_ADMIN)
    sign_out(db, person_id)


def open_count(db: sqlite3.Connection, person_id: int) -> int:
    return db.execute(f"SELECT count(*) FROM tickets WHERE owner_id = ? AND status IN {OPEN}", (person_id,)).fetchone()[0]


def _no_links(words: str) -> str:
    """A stranger chooses their Telegram name, and Telegram makes links, commands and phone numbers out of what looks like one."""
    words = re.sub(r"[/\\@#$:]+", " ", re.sub(r"([.。])(?=\S)", r"\1 ", unicodedata.normalize("NFKC", words)))
    if sum(letter.isdigit() for letter in words) >= 7:
        words = re.sub(r"\d", "", words)
    return one_line(words) or "Someone"


def ask_to_join(db: sqlite3.Connection, telegram_id: int, name: str, username: str | None) -> None:
    """A stranger sent /start: remember them and tell the admins, once."""
    waiting, latest = db.execute("SELECT count(*), max(at) FROM pending WHERE NOT refused").fetchone()
    if waiting >= PENDING_SHOWN:
        return
    if guard.bad_words(f"{name} {username or ''}"):
        name, username = "Someone (name hidden)", None
    name = _no_links(name)
    with db:
        new = db.execute("INSERT OR IGNORE INTO pending VALUES (?, ?, ?, ?, 0)", (telegram_id, name, username, now())).rowcount
    # when the whole company joins in one morning, the admins get one message and not fifty
    if new and (not waiting or latest < (datetime.now(IST) - timedelta(hours=1)).isoformat(timespec="seconds")):
        for admin in db.execute("SELECT id FROM people WHERE active AND role = 'super'").fetchall():
            tell(db, admin["id"], None, 0, f"“{name}”{f' (username {username})' if username else ''} wants to use the bot. Approve or decline on the Team page. Anyone else who asks shows up there too.")


@whole
def approve(db: sqlite3.Connection, telegram_id: int, person_id: int) -> None:
    """Let a waiting stranger in as this person."""
    if not db.execute("SELECT 1 FROM pending WHERE telegram_id = ?", (telegram_id,)).fetchone():
        raise NotAllowed("Someone has already dealt with this request.")
    with db:
        done = db.execute(
            "UPDATE people SET telegram_id = ?, invite_code = NULL WHERE id = ? AND active AND telegram_id IS NULL", (telegram_id, person_id)
        ).rowcount
        if not done:
            raise NotAllowed("That person is already connected from another Telegram account.")
        db.execute("DELETE FROM pending WHERE telegram_id = ?", (telegram_id,))
    tell(db, person_id, None, 0, f"You're in, {name(db, person_id)}. Send /help to see what I can do.")
    send_open_tickets(db, person_id)


def refuse(db: sqlite3.Connection, telegram_id: int) -> None:
    with db:  # kept, so asking again doesn't bother the admins again
        db.execute("UPDATE pending SET refused = 1 WHERE telegram_id = ?", (telegram_id,))


def send_open_tickets(db: sqlite3.Connection, person_id: int) -> None:
    for row in db.execute(f"SELECT id FROM tickets WHERE owner_id = ? AND status IN {OPEN}", (person_id,)).fetchall():
        tell(db, person_id, row["id"], person_id, own=True)


def people(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return db.execute("SELECT * FROM people WHERE active ORDER BY name").fetchall()


def person(db: sqlite3.Connection, person_id: int | None) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM people WHERE id = ? AND active", (person_id,)).fetchone()


def by_telegram(db: sqlite3.Connection, telegram_id: int) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM people WHERE telegram_id = ? AND active", (telegram_id,)).fetchone()


def join(db: sqlite3.Connection, code: str, telegram_id: int, telegram_name: str = "", username: str | None = None) -> sqlite3.Row | None:
    """Link a Telegram account to the person this one-time code was made for."""
    with db:
        joined = db.execute("UPDATE people SET telegram_id = ?, invite_code = NULL WHERE active AND invite_code = ?", (telegram_id, code)).rowcount
        if joined:
            db.execute("DELETE FROM pending WHERE telegram_id = ?", (telegram_id,))  # they may have asked before the link came
    someone = by_telegram(db, telegram_id)
    if guard.bad_words(f"{telegram_name} {username or ''}"):
        telegram_name, username = "(name hidden)", None
    if joined:  # a link works for whoever opens it first, so a wrong person must be noticed
        for admin in db.execute("SELECT id FROM people WHERE active AND role = 'super'").fetchall():
            account = f"{_no_links(telegram_name)}{f' (username {username})' if username else ''}"
            tell(db, admin["id"], None, someone["id"], f"👋 {someone['name']} joined, from the Telegram account {account}. Not them? Tap Disconnect phone on the Team page.")
    return someone


def words(db: sqlite3.Connection) -> Words:
    """Names, the vocabulary files and the programs of all tickets that were sent, the last used first. A draft's program may be misheard."""
    found = load_words((person["name"], person["also_called"]) for person in people(db))
    used = db.execute("SELECT json_extract(ticket, '$.project_code') AS code FROM tickets WHERE status NOT IN ('draft', 'cancelled') AND ticket != '' GROUP BY code ORDER BY MAX(id) DESC")
    listed = db.execute("SELECT name, now FROM programs ORDER BY rowid").fetchall()
    renamed, codes = {_code(old): new for old, new in listed if new}, {}
    for code in [*found.projects, *(code for (code,) in used if code), *(new or name for name, new in listed)]:
        code = renamed.get(_code(code), code)
        codes.setdefault(_code(code), code)  # "4u 8 channel" is 4U 8CH
    found.projects[:] = codes.values()
    found.listen[:0] = [code for code in found.projects[:PROGRAM_HINTS] if code not in found.listen]
    right = {heard: codes.get(_code(program)) for heard, program in [*db.execute("SELECT heard, program FROM misheard"), *(row for row in listed if row["now"])]}
    return found._replace(programs_as={heard: program for heard, program in right.items() if program})


def learn_program(db: sqlite3.Connection, heard: str, program: str) -> None:
    """They tapped the right program for a misheard one. A word that means something else is not taken for it."""
    known = words(db)
    taken = {_letters(word) for word in [*known.terms, *known.names, *(name.split()[0] for name in known.names), *known.projects]}
    if len(_letters(heard)) >= 4 and _letters(heard) not in taken:
        db.execute("INSERT OR REPLACE INTO misheard VALUES (?, ?)", (heard, program))
        db.commit()


def forget_program(db: sqlite3.Connection, said: str, program: str) -> None:
    """They changed the program again, so what was learned from those words was wrong."""
    for (heard,) in db.execute("SELECT heard FROM misheard WHERE program = ?", (program,)).fetchall():
        if _has(said, heard, any_case=True):
            db.execute("DELETE FROM misheard WHERE heard = ?", (heard,))
    db.commit()


def now_called(db: sqlite3.Connection, program: str) -> str:
    """Whoever still says or types the old name of a program means the same one."""
    renamed = {_code(old): new for old, new in db.execute("SELECT name, now FROM programs WHERE now IS NOT NULL")}
    return renamed.get(_code(program), program)


@whole
def add_program(db: sqlite3.Connection, new: str) -> None:
    """Known from now on, on the dashboard and when it is spoken, before it has a ticket."""
    new = _program_name(db, new)
    _in_use(db, new)
    db.execute("INSERT INTO programs (name) VALUES (?)", (new,))


@whole
def rename_program(db: sqlite3.Connection, old: str, new: str, by: int, join: bool = False) -> None:
    """All its tickets go along, finished ones and drafts too, because it is part of their numbers. `join`: the new name is another program's, and they know."""
    if not (known := next((program for program in words(db).projects if _code(program) == _code(old)), None)):
        raise NotAllowed(f"There is no program called {old} any more.")
    old = known  # as the word list writes it
    if join and not full(person(db, by)):  # it can't be undone, and reaches into every team's tickets
        raise NotAllowed("Only a super admin can join two programs into one.")
    new = _program_name(db, new, old, join)
    for row in db.execute("SELECT * FROM tickets WHERE ticket != ''").fetchall():
        ticket = Ticket.model_validate_json(row["ticket"])
        if ticket.project_code and _code(ticket.project_code) == _code(old) and ticket.project_code != new:
            # a change still waiting in Telegram was made from the old version
            update(db, row["id"], ticket=ticket.model_copy(update={"project_code": new}).model_dump_json(), revision=None)
            if row["status"] != "draft":
                log(db, row["id"], by, "renamed", f"renamed the program {ticket.project_code} to {new}")
    for table, name, means in (("misheard", "heard", "program"), ("programs", "name", "now")):  # what led to the old name leads to the new one
        for one, program in db.execute(f"SELECT {name}, {means} FROM {table}").fetchall():
            if program and _code(program) == _code(old):
                db.execute(f"UPDATE {table} SET {means} = ? WHERE {name} = ?", (new, one))
    _in_use(db, new)
    db.execute("INSERT OR REPLACE INTO programs VALUES (?, ?)", (old, new))
    if _code(old) != _code(new):  # known by itself, or it would go when the old name is given to another program
        db.execute("INSERT OR IGNORE INTO programs (name) VALUES (?)", (new,))


def _in_use(db: sqlite3.Connection, new: str) -> None:
    """A name that is given again no longer leads to another program."""
    for name, now in db.execute("SELECT name, now FROM programs").fetchall():
        if _code(name) == _code(new) != _code(now or ""):
            db.execute("DELETE FROM programs WHERE name = ?", (name,))


def _program_name(db: sqlite3.Connection, new: str, old: str = "", join: bool = False) -> str:
    """The name to give, or why it can't be given."""
    _decent(new)
    new = one_line(new)
    if not _code(new):
        raise NotAllowed("A program needs a name with letters or numbers.")
    taken = next((program for program in words(db).projects if _code(program) == _code(new) != _code(old)), None)
    if taken and not join:
        raise NotAllowed(f"There is a program called {taken.upper()} already.")
    return taken or new


def fits(everyone: list[sqlite3.Row], spoken: str | None) -> list[sqlite3.Row]:
    """Everyone this one name can mean: two people if both are called Ravi. Nobody if it is unknown, or two names."""
    said = set(re.findall(r"\w+", (spoken or "").lower()))
    parts = {p["id"]: p["name"].lower().split() for p in everyone}
    full = [p for p in everyone if set(parts[p["id"]]) <= said]
    full = [p for p in full if not any(set(parts[p["id"]]) < set(parts[q["id"]]) for q in full)]  # "Karthik S" is not Karthik
    # a word that belongs to a full name isn't another person's first name: "Ravi Kiran" is not Kiran too
    rest = said - {word for p in full for word in parts[p["id"]]}
    named = [p for p in everyone if p in full or parts[p["id"]][0] in rest]
    if len({parts[p["id"]][0] for p in named}) > 1:
        return []  # two different people, such as "Meera and Anand"
    # a surname alone is enough when only one person has it
    return full or named or [p for p in everyone if said & set(parts[p["id"]])]


def match(everyone: list[sqlite3.Row], spoken: str | None, near: set[int] | None = None) -> sqlite3.Row | None:
    """The one person this name can mean, or None if it is unknown or fits several people. `near`: whose ids decide between people with the same name."""
    found = fits(everyone, spoken)
    if len(found) > 1:
        found = [p for p in found if p["id"] in (near or ())]
    return found[0] if len(found) == 1 else None


# --- on leave ---------------------------------------------------------------


def said_day(day: date) -> str:
    return f"{day:%a} {day.day} {day:%b}"


def said_days(first: date, last: date) -> str:
    return f"on {said_day(first)}" if first == last else f"from {said_day(first)} to {said_day(last)}"


def leave(someone: sqlite3.Row) -> tuple[date, date] | None:
    """The first and last day of the leave that is on or still to come. It ends by itself: after the last day this is None."""
    if someone["away_to"] < now()[:10]:
        return None
    return date.fromisoformat(someone["away_from"]), date.fromisoformat(someone["away_to"])


def away(someone: sqlite3.Row, day: date | None = None) -> date | None:
    """Their last day away, if they are away on that day (today unless said)."""
    day = day.isoformat() if day else now()[:10]
    return date.fromisoformat(someone["away_to"]) if someone["away_from"] <= day <= someone["away_to"] else None


def away_note(someone: sqlite3.Row, due: date | None = None) -> str:
    """For whoever is about to give them work, which it never stops."""
    if last := away(someone):
        return f"{someone['name']} is away till {said_day(last)}."
    if due and away(someone, due):
        return f"{someone['name']} is away {said_days(*leave(someone))}."
    return ""


def may_set_away(db: sqlite3.Connection, viewer: sqlite3.Row, person_id: int) -> bool:
    """Say when someone is away: they themselves, their admin, or a super admin."""
    return viewer["id"] == person_id or full(viewer) or viewer["role"] == "admin" and person_id in branch(db, viewer["id"])


@whole
def set_away(db: sqlite3.Connection, person_id: int, first: date | None, last: date | None, by: int) -> None:
    """A new leave takes the place of the old one; none of both days ends it."""
    someone = person(db, person_id)
    if not someone or not may_set_away(db, person(db, by), person_id):
        raise NotAllowed("Only they, their admin or a super admin can say when someone is away.")
    if first or last:
        if not (first and last):
            raise NotAllowed("Choose the first and the last day.")
        if last.isoformat() < now()[:10]:
            raise NotAllowed(f"{said_day(last)} is already over, so nothing was changed.")
        if last < first:
            raise NotAllowed("The last day is before the first one.")
        if why := not_a_deadline(last, date.fromisoformat(now()[:10])):
            raise NotAllowed(f"{why}, so nothing was changed.")
    days = (first.isoformat(), last.isoformat()) if first else ("", "")
    if days == (someone["away_from"], someone["away_to"]):
        return
    with db:
        db.execute("UPDATE people SET away_from = ?, away_to = ? WHERE id = ?", (*days, person_id))
    if by != person_id:
        marked = f"marked you as away {said_days(first, last)}. If that's wrong, say “I'm back”." if first else "ended your leave, so you are not away."
        tell(db, person_id, None, by, f"{name(db, by)} {marked}")


# --- tickets ----------------------------------------------------------------


def add_draft(db: sqlite3.Connection, requester_id: int, source: str, voice_message_id: int, parent_id: int | None = None) -> int:
    with db:
        return db.execute(
            "INSERT INTO tickets (requester_id, source, ticket, voice_message_id, created_at, parent_id) VALUES (?, ?, '', ?, ?, ?)",
            (requester_id, source, voice_message_id, now(), parent_id),
        ).lastrowid


def get(db: sqlite3.Connection, ticket_id: int) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()


def add_voice_correction(db: sqlite3.Connection, ticket_id: int, message_id: int) -> None:
    with db:
        db.execute("INSERT INTO voice_corrections VALUES (?, ?)", (ticket_id, message_id))


def take_voice_notes(db: sqlite3.Connection, ticket_id: int) -> list[int]:
    """Telegram message ids of every voice note not yet deleted. Each is handed out once."""
    with db:
        spoken = [get(db, ticket_id)["voice_message_id"]]
        spoken += [row["message_id"] for row in db.execute("SELECT message_id FROM voice_corrections WHERE ticket_id = ?", (ticket_id,))]
        db.execute("UPDATE tickets SET voice_message_id = 0 WHERE id = ?", (ticket_id,))
        db.execute("DELETE FROM voice_corrections WHERE ticket_id = ?", (ticket_id,))
    return [message_id for message_id in spoken if message_id]


def update(db: sqlite3.Connection, ticket_id: int, **fields) -> None:
    fields["updated_at"] = now()
    names = ", ".join(f"{name} = ?" for name in fields)  # names come from our own code, never from users
    with db:
        db.execute(f"UPDATE tickets SET {names} WHERE id = ?", (*fields.values(), ticket_id))
        _changed(db, ticket_id)


def _changed(db: sqlite3.Connection, ticket_id: int) -> None:
    # the message about a main ticket says how far its subtickets are
    db.execute("UPDATE cards SET stale = 1 WHERE ticket_id = ? OR ticket_id = (SELECT parent_id FROM tickets WHERE id = ?)", (ticket_id, ticket_id))


def progress(db: sqlite3.Connection) -> dict[int, dict[str, int]]:
    """For each ticket with subtickets: how many it has, and how many are done or blocked. Deleted ones don't count."""
    rows = db.execute(
        """SELECT parent_id, count(*) AS total, sum(status = 'done') AS done, sum(status = 'blocked') AS blocked FROM tickets
           WHERE parent_id IS NOT NULL AND status NOT IN ('draft', 'cancelled') GROUP BY parent_id"""
    )
    return {row["parent_id"]: {"total": row["total"], "done": row["done"], "blocked": row["blocked"]} for row in rows}


# --- the message each person has about a ticket -----------------------------


def card(db: sqlite3.Connection, ticket_id: int, person_id: int) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM cards WHERE ticket_id = ? AND person_id = ?", (ticket_id, person_id)).fetchone()


def set_card(db: sqlite3.Connection, ticket_id: int, person_id: int, **fields) -> None:
    """message_id=... for a new message; question_id=... or stale=... for the one they have."""
    names, marks = ", ".join(fields), ", ".join("?" * len(fields))
    with db:
        if "message_id" in fields:
            sets = ", ".join(f"{name} = excluded.{name}" for name in fields)
            values = (ticket_id, person_id, *fields.values())
            db.execute(f"INSERT INTO cards (ticket_id, person_id, {names}) VALUES (?, ?, {marks}) ON CONFLICT DO UPDATE SET {sets}", values)
        else:
            sets = ", ".join(f"{name} = ?" for name in fields)
            db.execute(f"UPDATE cards SET {sets} WHERE ticket_id = ? AND person_id = ?", (*fields.values(), ticket_id, person_id))


def drop_card(db: sqlite3.Connection, ticket_id: int, person_id: int) -> None:
    with db:
        db.execute("DELETE FROM cards WHERE ticket_id = ? AND person_id = ?", (ticket_id, person_id))


# --- changes that other people hear about -----------------------------------
# `by` is the person making the change. They are never messaged about it themselves.


def log(db: sqlite3.Connection, ticket_id: int, by: int, kind: str, text: str) -> int:
    with db:
        _changed(db, ticket_id)
        return db.execute("INSERT INTO history (ticket_id, person_id, at, kind, text) VALUES (?, ?, ?, ?, ?)", (ticket_id, by, now(), kind, text)).lastrowid


def tell(db: sqlite3.Connection, person_id: int | None, ticket_id: int | None, by: int, text: str | None = None, own: bool = False, silent: bool = False) -> None:
    """Queue news for someone. Their message about the ticket moves to the bottom of their chat, or they get `text` instead.
    `silent`: good to know, but nothing for them to do, so the phone doesn't ring."""
    someone = person(db, person_id)
    if not someone or person_id == by and not own:
        return
    if text and not someone["telegram_id"]:
        return  # when they join they get their tickets, not a pile of old news
    about = db.execute("SELECT max(id) FROM history WHERE ticket_id = ?", (ticket_id,)).fetchone()[0]
    read = now() if person_id == by else None
    with db:
        db.execute(
            "INSERT INTO outbox (person_id, ticket_id, text, created_at, history_id, read_at, silent) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (person_id, ticket_id, text, now(), about, read, silent),
        )


def thread(db: sqlite3.Connection, ticket_id: int, writer: int) -> list[sqlite3.Row]:
    """Everyone in the conversation: who raised it, who does it, who gave it to them, the admin above them, and anyone who has joined in and may still see it.
    An admin who passed it on also reaches whoever had given it to them, because "this is for another team" is for that person."""
    row = get(db, ticket_id)
    joined = db.execute("SELECT DISTINCT person_id FROM history WHERE ticket_id = ? AND kind IN ('comment', 'file')", (ticket_id,))
    given = db.execute("SELECT person_id, text FROM history WHERE ticket_id = ? AND kind = 'assigned' ORDER BY id DESC", (ticket_id,)).fetchall()
    mine = f"assigned it to {name(db, writer)}"
    gave = [line["person_id"] for line in [*given[:1], *[line for line in given if line["text"].split(", back to")[0] == mine][:1]]]
    everyone = sorted({row["requester_id"], row["owner_id"], lead_of(db, row["owner_id"]), *gave, *(line["person_id"] for line in joined)} - {None})
    return [someone for person_id in everyone if (someone := person(db, person_id)) and may_see(db, someone, row)]


def aside(db: sqlite3.Connection, ticket_id: int, person_id: int) -> bool:
    """The admin above its owner who has had no hand in it: what is written there reaches them without sound."""
    row = get(db, ticket_id)
    if person_id != lead_of(db, row["owner_id"]) or person_id == row["requester_id"] or person_id in _handed_on(db, ticket_id):
        return False
    return not db.execute("SELECT 1 FROM history WHERE ticket_id = ? AND person_id = ? AND kind IN ('comment', 'file')", (ticket_id, person_id)).fetchone()


def waited_for(db: sqlite3.Connection, row: sqlite3.Row) -> list[sqlite3.Row]:
    """The tickets that the reason of a blocked one calls by their number: "K7-12", "#12" or "ticket 12", never a bare number."""
    if row["status"] != "blocked" or not row["blocked_reason"]:
        return []
    reason = re.sub(r"\b(?:sub[- ]?)?(ticket|task)s?\b", r"\1", row["blocked_reason"], flags=re.I)
    found = []
    for one in moves.named(reason, programs(db)):
        other = not one.alone and one.id != row["id"] and get(db, one.id)
        if other and other["ticket"] and (not one.program or number(other) == f"{now_called(db, one.program).upper()}-{one.id}"):
            found.append(other)
    return found


def _waiter(db: sqlite3.Connection, done: sqlite3.Row, row: sqlite3.Row) -> int | None:
    """Who hears that the wait is over: the owner of the waiting ticket, or their admin if the owner may not see the finished one."""
    for person_id in (row["owner_id"], lead_of(db, row["owner_id"])):
        someone = person(db, person_id)
        if someone and may_see(db, someone, done) and may_see(db, someone, row):
            return person_id
    return None


def freed(db: sqlite3.Connection, viewer: sqlite3.Row, row: sqlite3.Row) -> str:
    """"K7-12 is done. K7-1 was waiting for it.", for the one who hears it, while nothing newer has happened to K7-1."""
    done = [other for other in waited_for(db, row) if other["status"] == "done" and _waiter(db, other, row) == viewer["id"]]
    if not done:
        return ""
    # by the order things happened in, as two can fall into the same second
    when = lambda ticket_id, which: db.execute(f"SELECT max(id) FROM history WHERE ticket_id = ? AND {which}", (ticket_id,)).fetchone()[0] or 0
    finished, other = max(((when(other["id"], "text LIKE 'moved it to Done%'"), other) for other in done), key=lambda pair: pair[0])
    return f"{number(other)} is done. {number(row)} was waiting for it." if finished > when(row["id"], "kind NOT IN ('subtickets', 'renamed')") else ""


def _tell_waiting(db: sqlite3.Connection, done_id: int, by: int) -> None:
    """Tell whoever is blocked until this ticket is done."""
    done = get(db, done_id)
    for row in db.execute("SELECT * FROM tickets WHERE status = 'blocked' AND blocked_reason IS NOT NULL").fetchall():
        if any(other["id"] == done_id for other in waited_for(db, row)):
            tell(db, _waiter(db, done, row), row["id"], by)


def tell_thread(db: sqlite3.Connection, ticket_id: int, by: int) -> None:
    for someone in thread(db, ticket_id, by):
        tell(db, someone["id"], ticket_id, by, silent=aside(db, ticket_id, someone["id"]))


def unread(db: sqlite3.Connection, person_id: int) -> list[sqlite3.Row]:
    """News this person hasn't seen yet, newest first."""
    return db.execute(
        """SELECT outbox.id, outbox.ticket_id, outbox.created_at AS at, outbox.text AS message, history.id AS history_id, history.person_id AS who, history.kind, history.text
           FROM outbox LEFT JOIN history ON history.id = history_id WHERE outbox.person_id = ? AND read_at IS NULL ORDER BY outbox.id DESC""",
        (person_id,),
    ).fetchall()


def mark_read(db: sqlite3.Connection, person_id: int, ticket_id: int | None = None) -> None:
    """They have seen the news about this ticket, or all of it."""
    with db:
        db.execute(
            "UPDATE outbox SET read_at = ? WHERE person_id = ? AND read_at IS NULL AND (? IS NULL OR ticket_id = ?)",
            (now(), person_id, ticket_id, ticket_id),
        )


def number(row: sqlite3.Row) -> str:
    """What everyone calls a ticket: ATLAS-15, or #15 without a program. The 15 is its own for good; the program can still change."""
    code = row["ticket"] and Ticket.model_validate_json(row["ticket"]).project_code
    return f"{code.upper()}-{row['id']}" if code else f"#{row['id']}"


def programs(db: sqlite3.Connection) -> set[str]:
    """Every program we know, in capitals: from the vocabulary, from the tickets, and what they were called before."""
    used = db.execute("SELECT DISTINCT json_extract(ticket, '$.project_code') FROM tickets WHERE ticket != ''")
    return {code.upper() for code in [*words(db).projects, *(row[0] for row in used), *(row[0] for row in db.execute("SELECT name FROM programs"))] if code}


def title(row: sqlite3.Row) -> str:
    return Ticket.model_validate_json(row["ticket"]).title


def name(db: sqlite3.Connection, person_id: int) -> str:
    return db.execute("SELECT name FROM people WHERE id = ?", (person_id,)).fetchone()["name"]


def _decent(*texts: str | None) -> None:
    """The last gate before anything is saved where others see it. Callers also ask the writing model, which catches more."""
    if any(text and guard.bad_words(text) for text in texts):
        raise NotAllowed(guard.OFFENSIVE)


def _can_be_due(day: date | None) -> None:
    if day and (why := not_a_deadline(day, date.fromisoformat(now()[:10]))):
        raise NotAllowed(f"{why}. Please change the due date.")


def after_main(day: date | None, main: Ticket, main_number: str) -> str:
    """Why a subticket can't be due on this day, or nothing if it can. A main ticket that is late already sets no limit, or nothing could be added to it."""
    last = main.due_date
    if not day or not last or not date.fromisoformat(now()[:10]) <= last < day:
        return ""
    return f"The main ticket {main_number} is due {last:%a} {last.day} {last:%b}, so a subticket can't be due later. Change one of the two dates."


def _in_time(db: sqlite3.Connection, row: sqlite3.Row, day: date | None) -> None:
    main = get(db, row["parent_id"])
    if main and (why := after_main(day, Ticket.model_validate_json(main["ticket"]), number(main))):
        raise NotAllowed(why)


def due_after(db: sqlite3.Connection, main_id: int, day: date | None) -> list[str]:
    """The open subtickets that are due later than this day, when their main ticket is moved to it."""
    parts = db.execute(f"SELECT * FROM tickets WHERE parent_id = ? AND status IN {OPEN} ORDER BY id", (main_id,)).fetchall() if day else []
    return [number(part) for part in parts if (due := Ticket.model_validate_json(part["ticket"]).due_date) and due > day]


def _same_program(db: sqlite3.Connection, row: sqlite3.Row, ticket: Ticket) -> Ticket:
    """A subticket always belongs to the program of its main ticket."""
    main = get(db, row["parent_id"])
    return ticket.model_copy(update={"project_code": Ticket.model_validate_json(main["ticket"]).project_code}) if main else ticket


@whole
def confirm(db: sqlite3.Connection, ticket_id: int, reopens: bool = False) -> bool:
    """Turn a draft into a ticket. False if it already was one, so a double tap sends nothing twice.
    `reopens`: they are adding a part to a finished ticket while looking at it, not tapping Send under an old message."""
    row = get(db, ticket_id)
    by, main = row["requester_id"], get(db, row["parent_id"])
    if row["status"] != "draft":
        return False
    if main and not runs(db, person(db, by), main):
        raise NotAllowed("That ticket is no longer yours to divide, so nothing was sent.")
    if main and (main["status"] == "cancelled" or main["status"] == "done" and not reopens):
        raise NotAllowed(f"Ticket {number(main)} is closed, so nothing was sent. Reopen it first.")
    _decent(row["ticket"], row["source"])
    due = Ticket.model_validate_json(row["ticket"]).due_date
    _can_be_due(due)
    _in_time(db, row, due)
    _main_follows(db, row, "new", by)
    with db:
        done = db.execute("UPDATE tickets SET status = 'new' WHERE id = ? AND status = 'draft'", (ticket_id,)).rowcount
    if done:
        log(db, ticket_id, by, "raised", "raised the ticket")
    if done and main:
        update(db, ticket_id, ticket=_same_program(db, row, Ticket.model_validate_json(row["ticket"])).model_dump_json())
        log(db, main["id"], by, "subtickets", f"added subticket {number(get(db, ticket_id))}")  # no title: a project manager reads this too
        tell(db, main["owner_id"], main["id"], by)
    return bool(done)


@whole
def add_parts(db: sqlite3.Connection, main_id: int, parts: list[Part], by: int) -> list[sqlite3.Row]:
    """Send subtickets that were checked together, all of them or none. They get the main ticket's priority if none was said."""
    priority, me, made = Ticket.model_validate_json(get(db, main_id)["ticket"]).priority, person(db, by), []
    for part in parts:
        ticket = part.ticket.model_copy(update={"priority": part.ticket.priority or priority})
        part_id = add_draft(db, by, part.said, 0, main_id)
        update(db, part_id, ticket=ticket.model_dump_json())
        confirm(db, part_id)
        owner = meant(db, me, ticket.owner)
        owner = owner if owner and may_give(db, me, owner) else None  # the list said so before they sent it
        if owner:
            assign(db, part_id, owner, by)
        if not owner or not owner["telegram_id"]:
            tell(db, by, part_id, by, own=True)  # their message about it asks who should do it, or has the link to forward
        made.append(get(db, part_id))
    return made


def _refuse(db: sqlite3.Connection, by: int, why: str, about: sqlite3.Row) -> None:
    """The reason names a ticket or its owner, so only those who can open that one hear it."""
    raise NotAllowed(why if may_read(db, person(db, by), about) and may_raise(person(db, by)) else "This ticket can't be opened again like this. Please ask an admin.")


def _gone_with(db: sqlite3.Connection, row: sqlite3.Row) -> list[sqlite3.Row]:
    """The subtickets that were deleted together with this ticket, and not before it. They come back with it, except to someone who has left."""
    if row["status"] != "cancelled":
        return []
    last = "(SELECT MAX(id) FROM history WHERE kind = 'status' AND ticket_id = {})"
    parts = db.execute(f"SELECT * FROM tickets WHERE parent_id = ? AND status = 'cancelled' AND {last.format('tickets.id')} > {last.format('?')} ORDER BY id", (row["id"], row["id"]))
    return [part for part in parts.fetchall() if not part["owner_id"] or person(db, part["owner_id"])]


def _main_follows(db: sqlite3.Connection, row: sqlite3.Row, status: str, by: int) -> None:
    """What a subticket's coming status means for its main ticket. Called before the change, so a refusal changes nothing."""
    main = get(db, row["parent_id"])
    if not main or status == "cancelled":
        return
    if main["status"] == "cancelled":
        _refuse(db, by, f"Ticket {number(main)}, which this is part of, was deleted. Bring that one back first.", main)
    if main["status"] == "done" and status in OPEN:
        set_status(db, main["id"], "in_progress", by)
    elif main["status"] == "assigned" and status in ("in_progress", "blocked", "done"):
        set_status(db, main["id"], "in_progress", by, quiet=True)


@whole
def assign(db: sqlite3.Connection, ticket_id: int, owner: sqlite3.Row, by: int) -> None:
    row = get(db, ticket_id)
    if not may_give(db, person(db, by), owner):
        raise NotAllowed(NOT_THEM)
    other = row["owner_id"] and row["owner_id"] != owner["id"]
    if other and row["status"] == "done":
        raise NotAllowed(f"Ticket {number(row)} is finished. Reopen it first, then give it to {owner['name']}.")
    gone_with_it = _gone_with(db, row)
    if row["status"] == "cancelled":
        _main_follows(db, row, "assigned", by)
    ticket = Ticket.model_validate_json(row["ticket"])
    ticket.owner = owner["name"]
    # whoever takes over has not started yet, but a main ticket is as far as its subtickets are
    again = other and row["status"] == "in_progress" and ticket_id not in progress(db)
    status = "assigned" if again or row["status"] in ("new", "cancelled") else row["status"]
    started = None if again else row["started_at"]
    update(db, ticket_id, status=status, owner_id=owner["id"], ticket=ticket.model_dump_json(), assigned_at=now(), started_at=started)
    log(db, ticket_id, by, "assigned", f"assigned it to {owner['name']}" + (f", back to {LABELS['assigned']}" if again else ""))
    if other:
        tell(db, row["owner_id"], ticket_id, by, f"➡️ Ticket {number(row)} moved to {owner['name']}. You don't need to do it: {ticket.title}")
    tell(db, owner["id"], ticket_id, by)
    lead = lead_of(db, owner["id"])
    if owner["id"] != by and lead != row["owner_id"]:  # it is their team's work now, whoever gave it out
        _tell_if_seen(db, lead, get(db, ticket_id), by, silent=True)
    for part in gone_with_it:
        set_status(db, part["id"], "assigned", by)


def _parts_of_others(db: sqlite3.Connection, ticket_id: int, by: int) -> None:
    """An engineer's own ticket can be split by an admin. What happens to it then happens to other people's work, so it is no longer theirs to cancel or rename."""
    someone = person(db, by)
    if someone and not may_raise(someone) and db.execute(
        "SELECT 1 FROM tickets WHERE parent_id = ? AND status NOT IN ('draft', 'cancelled') AND owner_id IS NOT ?", (ticket_id, by)
    ).fetchone():
        raise NotAllowed("Others work on subtickets of this ticket. Ask an admin to change that.")


def _handed_on(db: sqlite3.Connection, ticket_id: int) -> set[int]:
    """Everyone who gave it to somebody: a super admin who passed a project manager's ticket to an admin still wants to know how it ends."""
    return {row[0] for row in db.execute("SELECT DISTINCT person_id FROM history WHERE ticket_id = ? AND kind = 'assigned'", (ticket_id,))}


def lead_of(db: sqlite3.Connection, person_id: int | None) -> int | None:
    someone = person(db, person_id)
    boss = someone and person(db, someone["reports_to"])
    return boss["id"] if boss and boss["role"] == "admin" else None  # a super admin has the recap


def _hears(db: sqlite3.Connection, row: sqlite3.Row) -> set[int]:
    """Who wants to know that this ticket is blocked or over."""
    return ({row["requester_id"], lead_of(db, row["owner_id"])} | _handed_on(db, row["id"])) - {None}


def _tell_if_seen(db: sqlite3.Connection, person_id: int | None, row: sqlite3.Row, by: int, silent: bool = False) -> bool:
    someone = person(db, person_id)
    if not someone or not may_see(db, someone, row):
        return False
    tell(db, person_id, row["id"], by, silent=silent)
    return True


@whole
def set_status(db: sqlite3.Connection, ticket_id: int, status: str, by: int, reason: str | None = None, quiet: bool = False, how: str = "") -> bool:
    row = get(db, ticket_id)
    if row["status"] == "cancelled" and status == "assigned" and not row["owner_id"]:
        status = "new"  # brought back as it was
    if row["status"] == status:
        return False
    _decent(reason)
    if status not in ("new", "cancelled") and not row["owner_id"]:
        raise NotAllowed("Choose who should do it first.")
    if status in OPEN and row["owner_id"] and not person(db, row["owner_id"]):
        _refuse(db, by, f"{name(db, row['owner_id'])} has left. Choose a new owner first.", row)
    parts = progress(db).get(ticket_id)
    if status == "done" and parts and parts["done"] < parts["total"]:
        raise NotAllowed(f"Finish the other subtickets first: {parts['done']} of {parts['total']} done.")
    main = get(db, row["parent_id"])
    _main_follows(db, row, status, by)
    gone_with_it = _gone_with(db, row) if status in OPEN else []
    if status == "cancelled":
        _parts_of_others(db, ticket_id, by)
        update(db, ticket_id, revision=None)  # saving a half-made change would bring it back
    started = row["started_at"] or (now() if status == "in_progress" else None)
    update(db, ticket_id, status=status, blocked_reason=reason, started_at=started, done_at=now() if status == "done" else None)
    log(db, ticket_id, by, "status", BACK if row["status"] == "cancelled" else f"moved it to {LABELS[status]}{how}" + (f": {reason}" if reason else ""))
    if quiet:
        return True
    if by != row["owner_id"]:
        tell(db, row["owner_id"], ticket_id, by)
    step = main and status in ("done", "cancelled") and row["status"] in OPEN and main["status"] in OPEN
    parts = progress(db).get(main["id"]) if step else None
    over = parts and parts["done"] == parts["total"]
    # whoever only handed the parts out has nothing left to do. An engineer may still be working on the main ticket itself
    in_charge = main and person(db, main["owner_id"])
    in_charge = in_charge and directs(in_charge)
    closes = over and status == "done" and main["status"] != "blocked" and in_charge
    heard = set()  # one message is enough
    if closes:
        set_status(db, main["id"], "done", by, how=WITH_LAST)
        heard = {main["owner_id"], *_hears(db, main)}
    elif step and (status == "done" or over):
        # their message about the main ticket, because it lists all subtickets
        log(db, main["id"], by, "subtickets", ALL_DONE if over else f"finished subticket {number(row)}")
        raiser = person(db, main["requester_id"])
        heard = {main["owner_id"], raiser["id"] if over and raiser and full(raiser) else None}
        for person_id in heard:
            _tell_if_seen(db, person_id, main, by)
    if status != "in_progress" and not (step and status == "done") or row["status"] == "done":
        hear = {row["requester_id"], main and main["owner_id"]} | (_hears(db, row) if status != "assigned" or row["status"] == "done" else set())
        if main and "done" in (status, main["status"]):
            hear.discard(main["owner_id"])  # their message about the main ticket says it
        if main and main["status"] == "cancelled":
            hear -= {main["owner_id"], *_hears(db, main)}  # they heard that all of it is cancelled
        for person_id in hear - {row["owner_id"]}:
            must = status == "blocked" or person_id in (row["requester_id"], main and main["owner_id"])
            _tell_if_seen(db, person_id, row, by, silent=not must and person_id not in _handed_on(db, row["id"]))
    elif step:  # who gave this part out, and the admin of whoever did it
        for person_id in _hears(db, row) - heard - {row["owner_id"]}:
            silent = in_charge or person_id != row["requester_id"]
            _tell_if_seen(db, person_id, main, by, silent) or _tell_if_seen(db, person_id, row, by, silent)
    if status == "cancelled":  # nobody should go on working on a part of it
        for part in db.execute(f"SELECT id FROM tickets WHERE parent_id = ? AND status IN {OPEN}", (ticket_id,)).fetchall():
            set_status(db, part["id"], "cancelled", by)
    for part in gone_with_it:
        set_status(db, part["id"], "assigned", by)
    if status == "done":
        _tell_waiting(db, ticket_id, by)
    return True


@whole
def comment(db: sqlite3.Connection, ticket_id: int, words: str, by: int) -> None:
    _decent(words)
    row = get(db, ticket_id)
    # what the owner writes on a ticket they just marked blocked is why
    why = row["status"] == "blocked" and not row["blocked_reason"] and by == row["owner_id"]
    update(db, ticket_id, **({"blocked_reason": words} if why else {}))
    log(db, ticket_id, by, "comment", words)
    tell_thread(db, ticket_id, by)


def _room_for(db: sqlite3.Connection, by: int, size: int) -> None:
    if shutil.disk_usage(HERE).free < KEEP_FREE:
        raise NotAllowed("The server's disk is nearly full, so files can't be added. Please tell an admin.")
    today = db.execute("SELECT files.id FROM files JOIN history ON history.id = history_id WHERE person_id = ? AND at >= ?", (by, now()[:10]))
    kept = [HERE / "files" / str(row["id"]) for row in today]
    if sum(file.stat().st_size for file in kept if file.exists()) + size > FILES_A_DAY:
        raise NotAllowed("That's a lot of files for one day. Please add the rest tomorrow, or write where they are.")


@whole
def add_file(db: sqlite3.Connection, ticket_id: int, file_name: str, contents: bytes, by: int) -> None:
    file_name = re.sub(r"[^\w .()+-]", "_", file_name)[-120:].strip(". ") or "file"
    if problem := guard.file_problem(file_name, contents):  # the name it will be saved under
        raise NotAllowed(problem)
    _room_for(db, by, len(contents))
    line = log(db, ticket_id, by, "file", file_name)
    with db:
        file_id = db.execute("INSERT INTO files (history_id, ticket_id, name) VALUES (?, ?, ?)", (line, ticket_id, file_name)).lastrowid
    folder = HERE / "files"
    folder.mkdir(exist_ok=True)
    (folder / str(file_id)).write_bytes(contents)
    update(db, ticket_id)
    tell_thread(db, ticket_id, by)


@whole
def edit(db: sqlite3.Connection, ticket_id: int, after: Ticket, by: int, said: str = "", owner: sqlite3.Row | None = None) -> list[str]:
    """Save an edited ticket, record what changed and tell the owner. A spoken owner is found by name, and
    ignored if this person may not give them work; their card said so before they saved."""
    _decent(after.title, after.details, after.project_code, said)
    row = get(db, ticket_id)
    before = Ticket.model_validate_json(row["ticket"])
    if after.due_date != before.due_date:  # one that is late already can still be changed
        _can_be_due(after.due_date)
        _in_time(db, row, after.due_date)
    chosen, owner = owner, owner or meant(db, person(db, by), after.owner)
    moved = owner and owner["id"] != row["owner_id"]
    if moved and not may_give(db, person(db, by), owner):
        if chosen:
            raise NotAllowed(NOT_THEM)
        moved = False
    after = _same_program(db, row, after).model_copy(update={"owner": before.owner})  # assign() changes the name together with the owner
    if (after.project_code or "").upper() == (before.project_code or "").upper():
        after = after.model_copy(update={"project_code": before.project_code})  # the dashboard shows and sends it in capitals
    different = changes(before, after)
    if different and row["status"] == "cancelled" and not moved:
        raise NotAllowed(f"Ticket {number(row)} was deleted. Bring it back first.")
    if after.project_code != before.project_code:
        _parts_of_others(db, ticket_id, by)
    if different:
        # what was typed or said joins the record, so later checks don't call it invented
        source = f"{row['source']}\nCorrection: {said or f'{after.title}. {after.details}'}"
        update(db, ticket_id, ticket=after.model_dump_json(), source=source)
        log(db, ticket_id, by, "edited", "; ".join(different))
    if after.project_code != before.project_code:  # its subtickets go along, finished ones too, or their numbers would differ
        for part in db.execute("SELECT * FROM tickets WHERE parent_id = ?", (ticket_id,)).fetchall():
            old = Ticket.model_validate_json(part["ticket"])
            new = old.model_copy(update={"project_code": after.project_code})
            if new != old:
                update(db, part["id"], ticket=new.model_dump_json())
                log(db, part["id"], by, "edited", "; ".join(changes(old, new)))
    if moved:
        assign(db, ticket_id, owner, by)
        different.append(f"Owner: {before.owner or 'none'} → {owner['name']}")
    elif different:
        tell(db, row["owner_id"], ticket_id, by)
    if different:
        update(db, ticket_id, revision=None)  # a change still waiting in Telegram was made from the old version
    return different


# --- who may do what --------------------------------------------------------
# Four levels, and a tree: everyone can report to an admin or a super admin.
#   super admin      sees and does everything, and manages the team
#   admin            hears about everything their team does, and decides about what they raised or were given to hand out. Can read all others
#   project manager  raises main tickets, which go to the admin they choose, and reads how their subtickets are doing
#   engineer         sees and works on their own tickets, and can add one for themselves when somebody gives them work directly


def _below(person_id: int) -> str:
    """This person and everyone below them in the tree, as SQL. UNION, so even a circle comes to an end."""
    return f"(WITH RECURSIVE below(id) AS (SELECT {person_id:d} UNION SELECT people.id FROM people JOIN below ON reports_to = below.id) SELECT id FROM below)"


def branch(db: sqlite3.Connection, person_id: int) -> set[int]:
    return {row[0] for row in db.execute(_below(person_id)[1:-1])}


def sees(viewer: sqlite3.Row, reading: bool = False) -> str:
    """The tickets someone has a part in, as a condition: they hear about them and may write on them.
    `reading`: everything they can look up on the dashboard."""
    me, role = viewer["id"], viewer["role"]
    if full(viewer) or reading and reads_all(viewer):
        return "1"
    if role == "admin":
        below = _below(me)
        theirs = f"(requester_id = {me:d} OR owner_id IN {below} OR requester_id IN {below} AND owner_id IS NULL)"
    else:
        raised = f"requester_id = {me:d}" + " AND owner_id IS NULL" * (not role)  # see may_edit()
        theirs = f"({raised} OR owner_id = {me:d})"
    if role == "admin" or role == "manager" and reading:  # with the subtickets of these
        return f"({theirs} OR parent_id IN (SELECT id FROM tickets WHERE {theirs}))"
    return theirs


def reads_all(viewer: sqlite3.Row) -> bool:
    """Look at everyone's tickets: an admin unless a super admin says no, a project manager only if one says yes."""
    return {"super": True, "admin": viewer["reads"] != "own", "manager": viewer["reads"] == "all"}.get(viewer["role"], False)


def full(viewer: sqlite3.Row) -> bool:
    return viewer["role"] == "super"


def directs(viewer: sqlite3.Row) -> bool:
    """Divides tickets and gives them to others."""
    return viewer["role"] in ("super", "admin")


def may_see(db: sqlite3.Connection, viewer: sqlite3.Row, row: sqlite3.Row) -> bool:
    return bool(db.execute(f"SELECT 1 FROM tickets WHERE id = ? AND {sees(viewer)}", (row["id"],)).fetchone())


def may_read(db: sqlite3.Connection, viewer: sqlite3.Row, row: sqlite3.Row) -> bool:
    return bool(db.execute(f"SELECT 1 FROM tickets WHERE id = ? AND {sees(viewer, reading=True)}", (row["id"],)).fetchone())


def decides(viewer: sqlite3.Row) -> str:
    """The tickets that are theirs to change, split and hand out, as a condition: all for a super admin. For an admin what they raised,
    were given or handed on, with its subtickets. The rest of their team's work was arranged by somebody else, so they only look at it."""
    if viewer["role"] != "admin":
        return "1" if full(viewer) else "0"
    me = viewer["id"]
    theirs = f"({sees(viewer)} AND (requester_id = {me:d} OR owner_id = {me:d} OR id IN (SELECT ticket_id FROM history WHERE kind = 'assigned' AND person_id = {me:d})))"
    return f"({theirs} OR parent_id IN (SELECT id FROM tickets WHERE {theirs}))"


def runs(db: sqlite3.Connection, viewer: sqlite3.Row, row: sqlite3.Row) -> bool:
    return bool(db.execute(f"SELECT 1 FROM tickets WHERE id = ? AND {decides(viewer)}", (row["id"],)).fetchone())


def may_edit(db: sqlite3.Connection, viewer: sqlite3.Row, row: sqlite3.Row) -> bool:
    """Change, cancel or reopen a ticket: whoever runs or raised it. An engineer raises only their own work, so it is out of their hands once an admin gives it to someone else."""
    return runs(db, viewer, row) or viewer["id"] == row["requester_id"] and (may_raise(viewer) or row["owner_id"] in (None, viewer["id"]))


def may_move(db: sqlite3.Connection, viewer: sqlite3.Row, row: sqlite3.Row, status: str) -> bool:
    """Say how far a ticket is: only whoever does it, or a super admin. Whoever may change it can delete it, and put a finished or
    deleted one back. What was finished stays in the log, unless a super admin deletes it."""
    if status == "cancelled":
        return may_edit(db, viewer, row) and (row["status"] != "done" or full(viewer))
    if full(viewer) or viewer["id"] == row["owner_id"] and row["status"] != "cancelled":
        return True
    return status == "assigned" and row["status"] not in OPEN and may_edit(db, viewer, row)


def engineers(db: sqlite3.Connection) -> set[int]:
    return {row["id"] for row in db.execute("SELECT id FROM people WHERE role = ''")}


def self_added(row: sqlite3.Row, engineers: set[int]) -> bool:
    """An engineer put this on their own list, so it didn't come through an admin or project manager."""
    return row["requester_id"] == row["owner_id"] and row["owner_id"] in engineers


def may_raise(viewer: sqlite3.Row) -> bool:
    """Tickets for others."""
    return directs(viewer) or viewer["role"] == "manager"


def may_split(db: sqlite3.Connection, viewer: sqlite3.Row, row: sqlite3.Row) -> bool:
    """Add a subticket to this one. A subticket has none of its own."""
    return runs(db, viewer, row) and row["parent_id"] is None and row["status"] not in ("draft", "cancelled")


def takers(db: sqlite3.Connection, viewer: sqlite3.Row) -> list[sqlite3.Row]:
    """The people they may give a ticket to."""
    if full(viewer):
        return people(db)
    if viewer["role"] == "admin":
        below = branch(db, viewer["id"])
        return [someone for someone in people(db) if someone["id"] in below]
    if viewer["role"] == "manager":
        return [someone for someone in people(db) if directs(someone)]
    return [] if viewer["role"] else [viewer]


def may_give(db: sqlite3.Connection, viewer: sqlite3.Row, someone: sqlite3.Row) -> bool:
    return someone["id"] in {taker["id"] for taker in takers(db, viewer)}


def meant(db: sqlite3.Connection, viewer: sqlite3.Row, spoken: str | None) -> sqlite3.Row | None:
    """Whom they name for a ticket. When two people are called Ravi, an admin means the one in their own team."""
    return match(people(db), spoken, branch(db, viewer["id"]) if viewer["role"] == "admin" else None)


def could_be(db: sqlite3.Connection, viewer: sqlite3.Row, spoken: str | None) -> list[sqlite3.Row]:
    """The people this name can mean, of those they may give a ticket to."""
    named = {person["id"] for person in fits(people(db), spoken)}
    return [someone for someone in takers(db, viewer) if someone["id"] in named]


def owner_for(db: sqlite3.Connection, viewer: sqlite3.Row, spoken: str | None) -> sqlite3.Row | None:
    """Who a new ticket goes to: the person they named, if they may give them work. A project manager's goes to whom they report to otherwise, an engineer's stays with them."""
    named, allowed = meant(db, viewer, spoken), takers(db, viewer)
    if named and may_give(db, viewer, named):
        return named
    if directs(viewer):
        return None
    supers = [someone for someone in allowed if full(someone)]
    likely = [someone for someone in allowed if someone["id"] == viewer["reports_to"]] or (supers if len(supers) == 1 else allowed)
    return likely[0] if len(likely) == 1 else None

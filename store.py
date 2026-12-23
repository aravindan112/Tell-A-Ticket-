"""People, tickets, history and unsent messages in one SQLite file, shared by the bot and the dashboard."""

import csv
import re
import secrets
import sqlite3
from datetime import datetime
from pathlib import Path

from ticket import IST, Ticket, Words, changes, load_words

HERE = Path(__file__).parent
DB_FILE = HERE / "tickets.db"
PEOPLE_FILE = HERE / "people.csv"

SCHEMA = """
CREATE TABLE IF NOT EXISTS people (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, active INTEGER NOT NULL DEFAULT 1,
    telegram_id INTEGER UNIQUE, invite_code TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'draft',  -- draft, cancelled, new, assigned, in_progress, blocked, done
    requester_id INTEGER NOT NULL REFERENCES people(id), owner_id INTEGER REFERENCES people(id),
    source TEXT NOT NULL, ticket TEXT NOT NULL, blocked_reason TEXT,
    voice_message_id INTEGER NOT NULL, draft_message_id INTEGER,
    created_at TEXT NOT NULL, assigned_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS voice_corrections (
    ticket_id INTEGER NOT NULL REFERENCES tickets(id), message_id INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY, ticket_id INTEGER NOT NULL REFERENCES tickets(id), person_id INTEGER REFERENCES people(id),
    at TEXT NOT NULL, kind TEXT NOT NULL,  -- raised, assigned, status, edited, comment, file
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
CREATE TABLE IF NOT EXISTS imported (name TEXT PRIMARY KEY);  -- names already taken from people.csv
"""
ADDED = {  # columns that older databases lack; `session` is part of every sign-in, so a new value signs the person out
    "people": {name: "TEXT NOT NULL DEFAULT ''" for name in ("role", "team", "also_called", "session")},
    "tickets": {"revision": "TEXT", "started_at": "TEXT", "done_at": "TEXT", "note": "TEXT"},  # note: what to check before sending it
    "outbox": {"history_id": "INTEGER", "read_at": "TEXT"},  # what the news is, and when the person saw it
}
ONCE = {  # for databases that lack the column: what was there before counts as read, and open drafts keep their message
    "read_at": """UPDATE outbox SET read_at = created_at;
        INSERT OR IGNORE INTO cards (ticket_id, person_id, message_id)
        SELECT id, requester_id, draft_message_id FROM tickets WHERE status = 'draft' AND draft_message_id
        AND datetime(created_at) > datetime('now', '-1 day');""",  # an abandoned draft must not catch what they type next
}
BUSY, OVERLOADED = 4, 7  # open tickets at which a person is shown as busy, and as overloaded
PENDING_SHOWN = 50  # more requests than this is someone playing with the bot
OPEN = ("new", "assigned", "in_progress", "blocked")
LABELS = {"new": "No owner", "assigned": "To do", "in_progress": "In progress", "blocked": "Blocked", "done": "Done", "cancelled": "Cancelled"}


def now() -> str:
    return datetime.now(IST).isoformat(timespec="seconds")


def open_db(path: str | Path = DB_FILE) -> sqlite3.Connection:
    # shortcut: SQLite on one PC, move to PostgreSQL when several offices write at once
    # the dashboard opens and uses one connection from different threads, but never from two at once
    db = sqlite3.connect(path, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode = WAL")  # the dashboard can read while the bot writes, and saving is faster
    db.executescript(SCHEMA)
    for table, columns in ADDED.items():
        have = {column["name"] for column in db.execute(f"PRAGMA table_info({table})")}
        for name, kind in columns.items():
            if name not in have:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
                db.executescript(ONCE.get(name, ""))
    return db


def back_up(db: sqlite3.Connection) -> None:
    """One copy a day, the last 14 kept. It is on the same disk, so it helps after a mistake, not after a dead PC."""
    file = HERE / "backups" / f"tickets-{now()[:10]}.db"
    if not file.exists():
        file.parent.mkdir(exist_ok=True)
        db.execute("VACUUM INTO ?", (str(file),))
        for old in sorted(file.parent.glob("tickets-*.db"))[:-14]:
            old.unlink()


# --- people -----------------------------------------------------------------


class NotAllowed(ValueError):
    """A change the rules forbid. The message is shown to the person who tried."""


def import_people(db: sqlite3.Connection, file: Path = PEOPLE_FILE) -> None:
    """Add anyone in people.csv who isn't in the database yet. After that the Team page is in charge of them."""
    with file.open(encoding="utf-8-sig", newline="") as lines:  # utf-8-sig: Excel adds a BOM
        rows = [{key: (value or "").strip() for key, value in row.items() if isinstance(key, str)} for row in csv.DictReader(lines)]
    # `imported` too, or someone renamed on the Team page would come back under the old name
    known = {row["name"] for row in db.execute("SELECT name FROM people UNION SELECT name FROM imported")}
    first_time = not db.execute("SELECT 1 FROM people WHERE active AND role = 'admin'").fetchone()
    for row in rows:
        name = row.get("name")
        role = "admin" if row.get("role", "").lower() == "admin" else ""
        if name and name not in known:
            add_person(db, name, role, row.get("team", ""), row.get("also_called", ""))
            known.add(name)
        elif name and first_time:  # nobody could manage the team otherwise
            with db:
                details = (role, row.get("team", ""), row.get("also_called", ""), name)
                db.execute("UPDATE people SET role = ?, team = ?, also_called = ? WHERE name = ?", details)
    with db:
        db.executemany("INSERT OR IGNORE INTO imported VALUES (?)", [(row["name"],) for row in rows if row.get("name")])


def add_person(db: sqlite3.Connection, name: str, role: str = "", team: str = "", also_called: str = "") -> int:
    """Add someone, or bring back a former member, with a new one-time link."""
    old = db.execute("SELECT * FROM people WHERE name = ?", (name,)).fetchone()
    if old and old["active"]:
        raise NotAllowed(f"{name} is already on the team.")
    with db:
        db.execute(
            """INSERT INTO people (name, role, team, also_called, invite_code) VALUES (?, ?, ?, ?, ?) ON CONFLICT (name) DO UPDATE
               SET active = 1, role = excluded.role, team = excluded.team, also_called = excluded.also_called, invite_code = excluded.invite_code""",
            (name, role, team, also_called, secrets.token_urlsafe(9)),
        )
    return db.execute("SELECT id FROM people WHERE name = ?", (name,)).fetchone()["id"]


# true while someone else could still sign in and manage the team
ANOTHER_ADMIN = "EXISTS (SELECT 1 FROM people WHERE active AND role = 'admin' AND telegram_id IS NOT NULL AND id != :id)"
LAST_ADMIN = "This is the only admin who can sign in. Make someone else an admin first."


def change_person(db: sqlite3.Connection, person_id: int, name: str, role: str, team: str, also_called: str) -> None:
    if db.execute("SELECT 1 FROM people WHERE name = ? AND id != ?", (name, person_id)).fetchone():
        raise NotAllowed(f"Someone else is already called {name}.")
    with db:
        done = db.execute(
            f"""UPDATE people SET name = :name, role = :role, team = :team, also_called = :also_called
                WHERE id = :id AND active AND (:role = 'admin' OR role != 'admin' OR {ANOTHER_ADMIN})""",
            {"id": person_id, "name": name, "role": role, "team": team, "also_called": also_called},
        ).rowcount
        if not done:
            raise NotAllowed(LAST_ADMIN)
        db.execute("UPDATE cards SET stale = 1 WHERE person_id = ?", (person_id,))  # they may have lost sight of some tickets
        for row in db.execute("SELECT id, ticket FROM tickets WHERE owner_id = ?", (person_id,)).fetchall():
            ticket = Ticket.model_validate_json(row["ticket"]).model_copy(update={"owner": name})
            db.execute("UPDATE tickets SET ticket = ? WHERE id = ?", (ticket.model_dump_json(), row["id"]))
            _changed(db, row["id"])


def sign_out(db: sqlite3.Connection, person_id: int) -> None:
    """End this person's sign-ins on every phone and computer."""
    with db:
        db.execute("UPDATE people SET session = ? WHERE id = ?", (secrets.token_hex(8), person_id))


def disconnect(db: sqlite3.Connection, person_id: int, by: int, leave: bool = False) -> None:
    """Cut someone's phone and browser off: for a lost phone (they get a new link), or because they leave."""
    if leave and (count := open_count(db, person_id)):
        raise NotAllowed(f"Give their {count} open ticket{'s' * (count > 1)} to someone else first.")
    with db:
        done = db.execute(
            f"""UPDATE people SET telegram_id = NULL, active = :active, invite_code = :code
                WHERE id = :id AND active AND (role != 'admin' OR {ANOTHER_ADMIN})""",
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


def ask_to_join(db: sqlite3.Connection, telegram_id: int, name: str, username: str | None) -> None:
    """A stranger sent /start: remember them and tell the admins, once."""
    if db.execute("SELECT count(*) FROM pending WHERE NOT refused").fetchone()[0] >= PENDING_SHOWN:
        return
    with db:
        new = db.execute("INSERT OR IGNORE INTO pending VALUES (?, ?, ?, ?, 0)", (telegram_id, name, username, now())).rowcount
    if new:
        for admin in db.execute("SELECT id FROM people WHERE active AND role = 'admin'").fetchall():
            tell(db, admin["id"], None, 0, f"{name}{f' (@{username})' if username else ''} wants to use the bot. Approve or decline on the Team page.")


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


def join(db: sqlite3.Connection, code: str, telegram_id: int) -> sqlite3.Row | None:
    """Link a Telegram account to the person this one-time code was made for."""
    with db:
        if db.execute("UPDATE people SET telegram_id = ?, invite_code = NULL WHERE invite_code = ?", (telegram_id, code)).rowcount:
            db.execute("DELETE FROM pending WHERE telegram_id = ?", (telegram_id,))  # they may have asked before the link came
    return by_telegram(db, telegram_id)


def words(db: sqlite3.Connection) -> Words:
    return load_words((person["name"], person["also_called"]) for person in people(db))


def match(everyone: list[sqlite3.Row], spoken: str | None) -> sqlite3.Row | None:
    """The one person this name can mean, or None if it is unknown or fits several people."""
    said = set(re.findall(r"\w+", (spoken or "").lower()))
    parts = {p["id"]: p["name"].lower().split() for p in everyone}
    full = [p for p in everyone if set(parts[p["id"]]) <= said]
    full = [p for p in full if not any(set(parts[p["id"]]) < set(parts[q["id"]]) for q in full)]  # "Karthik S" is not Karthik
    named = [p for p in everyone if parts[p["id"]][0] in said]
    if len({parts[p["id"]][0] for p in named}) > 1:
        return None  # two different people, such as "Meera and Anand"
    # a surname alone is enough when only one person has it
    found = full or named or [p for p in everyone if said & set(parts[p["id"]])]
    return found[0] if len(found) == 1 else None


# --- tickets ----------------------------------------------------------------


def add_draft(db: sqlite3.Connection, requester_id: int, source: str, voice_message_id: int) -> int:
    with db:
        return db.execute(
            "INSERT INTO tickets (requester_id, source, ticket, voice_message_id, created_at) VALUES (?, ?, '', ?, ?)",
            (requester_id, source, voice_message_id, now()),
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
    db.execute("UPDATE cards SET stale = 1 WHERE ticket_id = ?", (ticket_id,))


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


def tell(db: sqlite3.Connection, person_id: int | None, ticket_id: int | None, by: int, text: str | None = None, own: bool = False) -> None:
    """Queue news for someone. Their message about the ticket moves to the bottom of their chat, or they get `text` instead."""
    someone = person(db, person_id)
    if not someone or person_id == by and not own:
        return
    if text and not someone["telegram_id"]:
        return  # when they join they get their tickets, not a pile of old news
    about = db.execute("SELECT max(id) FROM history WHERE ticket_id = ?", (ticket_id,)).fetchone()[0]
    read = now() if person_id == by else None
    with db:
        db.execute(
            "INSERT INTO outbox (person_id, ticket_id, text, created_at, history_id, read_at) VALUES (?, ?, ?, ?, ?, ?)",
            (person_id, ticket_id, text, now(), about, read),
        )


def thread(db: sqlite3.Connection, ticket_id: int) -> list[sqlite3.Row]:
    """Everyone in the conversation: who raised it, who does it, and anyone who has joined in and may still see it."""
    row = get(db, ticket_id)
    joined = db.execute("SELECT DISTINCT person_id FROM history WHERE ticket_id = ? AND kind IN ('comment', 'file')", (ticket_id,))
    everyone = sorted({row["requester_id"], row["owner_id"], *(line["person_id"] for line in joined)} - {None})
    return [someone for person_id in everyone if (someone := person(db, person_id)) and may_see(someone, row)]


def tell_thread(db: sqlite3.Connection, ticket_id: int, by: int) -> None:
    for someone in thread(db, ticket_id):
        tell(db, someone["id"], ticket_id, by)


def unread(db: sqlite3.Connection, person_id: int) -> list[sqlite3.Row]:
    """News this person hasn't seen yet, newest first."""
    return db.execute(
        """SELECT outbox.id, outbox.ticket_id, outbox.created_at AS at, outbox.text AS message, history.person_id AS who, history.kind, history.text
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


def title(row: sqlite3.Row) -> str:
    return Ticket.model_validate_json(row["ticket"]).title


def name(db: sqlite3.Connection, person_id: int) -> str:
    return db.execute("SELECT name FROM people WHERE id = ?", (person_id,)).fetchone()["name"]


def confirm(db: sqlite3.Connection, ticket_id: int) -> bool:
    """Turn a draft into a ticket. False if it already was one, so a double tap sends nothing twice."""
    with db:
        done = db.execute("UPDATE tickets SET status = 'new' WHERE id = ? AND status = 'draft'", (ticket_id,)).rowcount
    if done:
        log(db, ticket_id, get(db, ticket_id)["requester_id"], "raised", "raised the ticket")
    return bool(done)


def assign(db: sqlite3.Connection, ticket_id: int, owner: sqlite3.Row, by: int) -> None:
    row = get(db, ticket_id)
    ticket = Ticket.model_validate_json(row["ticket"])
    ticket.owner = owner["name"]
    status = "assigned" if row["status"] in ("new", "cancelled") else row["status"]
    update(db, ticket_id, status=status, owner_id=owner["id"], ticket=ticket.model_dump_json(), assigned_at=now())
    log(db, ticket_id, by, "assigned", f"assigned it to {owner['name']}")
    if row["owner_id"] and row["owner_id"] != owner["id"]:
        tell(db, row["owner_id"], ticket_id, by, f"➡️ Ticket #{ticket_id} moved to {owner['name']}. You don't need to do it: {ticket.title}")
    tell(db, owner["id"], ticket_id, by)


def set_status(db: sqlite3.Connection, ticket_id: int, status: str, by: int, reason: str | None = None) -> bool:
    row = get(db, ticket_id)
    if row["status"] == status:
        return False
    if status in OPEN and row["owner_id"] and not person(db, row["owner_id"]):
        raise NotAllowed(f"{name(db, row['owner_id'])} has left. Choose a new owner first.")
    if status == "cancelled":
        update(db, ticket_id, revision=None)  # saving a half-made change would bring it back
    started = row["started_at"] or (now() if status == "in_progress" else None)
    update(db, ticket_id, status=status, blocked_reason=reason, started_at=started, done_at=now() if status == "done" else None)
    log(db, ticket_id, by, "status", f"moved it to {LABELS[status]}" + (f": {reason}" if reason else ""))
    if by != row["owner_id"]:
        tell(db, row["owner_id"], ticket_id, by)
    if (status != "in_progress" or row["status"] == "done") and row["requester_id"] != row["owner_id"]:
        tell(db, row["requester_id"], ticket_id, by)
    return True


def set_reason(db: sqlite3.Connection, ticket_id: int, reason: str, by: int) -> None:
    update(db, ticket_id, blocked_reason=reason)
    comment(db, ticket_id, reason, by)


def comment(db: sqlite3.Connection, ticket_id: int, words: str, by: int) -> None:
    update(db, ticket_id)
    log(db, ticket_id, by, "comment", words)
    tell_thread(db, ticket_id, by)


def add_file(db: sqlite3.Connection, ticket_id: int, file_name: str, contents: bytes, by: int) -> None:
    file_name = re.sub(r"[^\w .()+-]", "_", file_name)[-120:].strip(". ") or "file"
    line = log(db, ticket_id, by, "file", file_name)
    with db:
        file_id = db.execute("INSERT INTO files (history_id, ticket_id, name) VALUES (?, ?, ?)", (line, ticket_id, file_name)).lastrowid
    folder = HERE / "files"
    folder.mkdir(exist_ok=True)
    (folder / str(file_id)).write_bytes(contents)
    update(db, ticket_id)
    tell_thread(db, ticket_id, by)


def edit(db: sqlite3.Connection, ticket_id: int, after: Ticket, by: int, said: str = "", owner: sqlite3.Row | None = None) -> list[str]:
    """Save an edited ticket, record what changed and tell the owner. A spoken owner is found by name."""
    row = get(db, ticket_id)
    before = Ticket.model_validate_json(row["ticket"])
    owner = owner or match(people(db), after.owner)
    moved = owner and owner["id"] != row["owner_id"]
    after = after.model_copy(update={"owner": before.owner})  # assign() changes the name together with the owner
    different = changes(before, after)
    if different:
        # what was typed or said joins the record, so later checks don't call it invented
        source = f"{row['source']}\nCorrection: {said or f'{after.title}. {after.details}'}"
        update(db, ticket_id, ticket=after.model_dump_json(), source=source)
        log(db, ticket_id, by, "edited", "; ".join(different))
    if moved:
        assign(db, ticket_id, owner, by)
        different.append(f"Owner: {before.owner or 'none'} → {owner['name']}")
    elif different:
        tell(db, row["owner_id"], ticket_id, by)
    if different:
        update(db, ticket_id, revision=None)  # a change still waiting in Telegram was made from the old version
    return different


def may_see(viewer: sqlite3.Row, row: sqlite3.Row) -> bool:
    """Admins see every ticket. Everyone else sees only the ones they raised or own."""
    return viewer["role"] == "admin" or viewer["id"] in (row["requester_id"], row["owner_id"])


def may_edit(viewer: sqlite3.Row, row: sqlite3.Row) -> bool:
    return viewer["role"] == "admin" or viewer["id"] == row["requester_id"]

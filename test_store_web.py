"""People, roles, name matching and what the dashboard lets each person see and do."""

import asyncio
import csv
import hashlib
import hmac
import io
import json
import re
import socket
import sqlite3
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

import guard
import store
import ticket as tk_module
import web
from ticket import Part, Ticket

BOARD = {"x-board": "1"}  # the header our own page sends with every change


@pytest.fixture
def db(tmp_path, monkeypatch):
    """Asha is an admin. Ben, Chitra and Chandra are employees. All four have joined."""
    connect = sqlite3.connect

    def quick(*args, **options):  # waiting for the disk after every save takes a second per test
        db = connect(*args, **options)
        db.execute("PRAGMA synchronous = OFF")
        return db

    monkeypatch.setattr(sqlite3, "connect", quick)
    monkeypatch.setattr(store, "HERE", tmp_path)
    monkeypatch.setattr(web, "WAIT_SECONDS", 0.5)
    monkeypatch.setattr(web, "_signed_out", {})
    monkeypatch.delenv("DASHBOARD_URL", raising=False)
    monkeypatch.setattr(store.open_db, "__defaults__", (tmp_path / "tickets.db",))
    db = store.open_db()
    people_file(db, tmp_path, "Asha,super", "Ben,", "Chitra,", "Chandra,")
    db.execute("UPDATE people SET telegram_id = id * 100, invite_code = NULL")
    db.commit()
    return db


def people_file(db, folder, *lines):
    file = folder / "people.csv"
    file.write_text("\n".join(["name,role", *lines]), encoding="utf-8-sig")
    store.import_people(db, file)


def who(db, name):
    return db.execute("SELECT * FROM people WHERE name = ?", (name,)).fetchone()


def link(db, name):
    return web.login_link(who(db, name)).removeprefix(web.base_url())


def browser(db, name):
    client = TestClient(web.app, headers=BOARD)
    client.get(link(db, name))
    return client


def add(db, by="Asha", owner="Ben", title="Fix clock"):
    ticket = Ticket(title=title, project_code="K7", owner=None, priority="P1", due_date=None, details="Details.")
    ticket_id = store.add_draft(db, who(db, by)["id"], "what was said", 1)
    store.update(db, ticket_id, ticket=ticket.model_dump_json())
    store.confirm(db, ticket_id)
    if owner:  # someone who raised it as an admin and is an employee now can't give it to anyone, so an admin does
        giver = by if store.may_give(db, who(db, by), who(db, owner)) else "Asha"
        store.assign(db, ticket_id, who(db, owner), who(db, giver)["id"])
    return ticket_id


def manager(db, name):
    store.change_person(db, who(db, name)["id"], name, "manager", "", "")


# --- people -----------------------------------------------------------------


@pytest.mark.parametrize(
    "spoken, name",
    [("Chandra", "Chandra"), ("meera m", "Meera M"), ("Meera", None), ("Chandra and Meera K", None), ("Suresh", None), ("Rao", "Kiran Rao"), (None, None)],
)
def test_match_never_guesses_between_people(db, spoken, name):
    for person in ("Meera K", "Meera M", "Kiran Rao"):
        store.add_person(db, person)
    found = store.match(store.people(db), spoken)
    assert (found and found["name"]) == name


def test_a_full_name_can_hold_another_persons_first_name(db):
    for person in ("Kiran Rao", "Ravi Kiran"):
        store.add_person(db, person)
    found = lambda spoken: (store.match(store.people(db), spoken) or {"name": None})["name"]
    assert (found("Ravi Kiran"), found("Kiran Rao"), found("Kiran"), found("Ravi Kiran and Asha")) == ("Ravi Kiran", "Kiran Rao", "Kiran Rao", None)


def test_full_name_wins_over_a_shorter_one_inside_it(db):
    store.add_person(db, "Karthik")
    store.add_person(db, "Karthik S")
    assert store.match(store.people(db), "Karthik S")["name"] == "Karthik S"


def test_database_from_before_the_roles_is_upgraded_without_losing_anything(tmp_path):
    old = sqlite3.connect(tmp_path / "old.db")
    old.executescript("""
        CREATE TABLE people (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, active INTEGER NOT NULL DEFAULT 1,
            telegram_id INTEGER UNIQUE, invite_code TEXT UNIQUE);
        CREATE TABLE tickets (id INTEGER PRIMARY KEY, status TEXT NOT NULL DEFAULT 'draft', requester_id INTEGER NOT NULL,
            owner_id INTEGER, source TEXT NOT NULL, ticket TEXT NOT NULL, blocked_reason TEXT, voice_message_id INTEGER NOT NULL,
            draft_message_id INTEGER, created_at TEXT NOT NULL, assigned_at TEXT, updated_at TEXT);
        INSERT INTO people (name, telegram_id) VALUES ('Asha', 100), ('Ben', 200);
        INSERT INTO tickets (status, requester_id, owner_id, source, ticket, voice_message_id, created_at) VALUES ('assigned', 1, 2, 'said', '{}', 5, 'then');
    """)
    old.commit()
    old.close()
    db = store.open_db(tmp_path / "old.db")
    people_file(db, tmp_path, "Asha,super", "Ben,")
    assert [(p["name"], p["telegram_id"], p["role"]) for p in store.people(db)] == [("Asha", 100, "super"), ("Ben", 200, "")]
    assert (store.get(db, 1)["status"], store.get(db, 1)["source"]) == ("assigned", "said")
    store.open_db(tmp_path / "old.db")  # a second start changes nothing


def test_daily_backup_holds_the_tickets_and_old_ones_go(db, tmp_path):
    add(db)
    folder = tmp_path / "backups"
    store.back_up(tmp_path / "tickets.db")
    [made] = folder.iterdir()
    for day in range(1, 21):
        (folder / f"tickets-2020-01-{day:02}.db").write_bytes(made.read_bytes())
    store.back_up(tmp_path / "tickets.db")
    made.unlink()
    store.back_up(tmp_path / "tickets.db")
    files = sorted(folder.iterdir())
    assert len(files) == 14 and files[0].name == "tickets-2020-01-08.db"
    assert sqlite3.connect(files[-1]).execute("SELECT count(*) FROM tickets").fetchone()[0] == 1


def test_an_empty_or_broken_backup_never_counts_and_today_is_made_again(db, tmp_path):
    add(db)
    folder = tmp_path / "backups"
    store.back_up(tmp_path / "tickets.db")
    [made] = folder.iterdir()
    good = made.read_bytes()
    for day in range(1, 14):
        (folder / f"tickets-2020-01-{day:02}.db").write_bytes(good)
    (folder / "tickets-2020-02-01.db").touch()
    (folder / "tickets-2020-02-02.db").write_bytes(good[: len(good) // 2])  # ended halfway, by an earlier version
    (folder / "tickets-before-the-repair.db").touch()  # somebody's own copy is left alone
    made.write_bytes(b"")
    assert len(store.backups()) == 13
    store.back_up(tmp_path / "tickets.db")
    assert len(store.backups()) == 14 and store.backups()[-1] == made
    assert sorted(file.name for file in folder.iterdir())[-2:] == [made.name, "tickets-before-the-repair.db"] and len(list(folder.iterdir())) == 15


def test_a_backup_that_fails_leaves_nothing_behind(db, tmp_path):
    (tmp_path / "damaged.db").write_bytes(b"not a database " * 1000)
    with pytest.raises(sqlite3.DatabaseError):
        store.back_up(tmp_path / "damaged.db")
    assert list((tmp_path / "backups").iterdir()) == []


def test_a_copy_that_a_stop_cut_off_on_an_earlier_day_is_removed(db, tmp_path):
    folder = tmp_path / "backups"
    folder.mkdir()
    (folder / "tickets-2020-01-01.part").write_bytes(b"SQLite format 3" * 100)
    store.back_up(tmp_path / "tickets.db")
    assert [file.suffix for file in folder.iterdir()] == [".db"]


def test_people_file_adds_new_names_but_never_overrides_the_team_page(db, tmp_path):
    people_file(db, tmp_path, "Asha,", "Ben,super", "Esha,")
    assert (who(db, "Asha")["role"], who(db, "Ben")["role"], who(db, "Esha")["role"]) == ("super", "", "")
    assert who(db, "Esha")["invite_code"] and who(db, "Chandra")["active"]
    store.change_person(db, who(db, "Ben")["id"], "Benjamin", "", "", "")
    people_file(db, tmp_path, "Asha,", "Ben,", "Esha,")
    assert who(db, "Ben") is None  # renamed, so the old name must not come back as a second person


def test_a_name_with_two_spaces_saved_before_is_not_added_a_second_time(db, tmp_path):
    for table in ("people (name)", "imported"):  # as an older version took it from people.csv
        db.execute(f"INSERT INTO {table} VALUES (?)", ("Meera  Rao",))
    people_file(db, tmp_path, "Meera  Rao,")
    assert [row["name"] for row in db.execute("SELECT name FROM people WHERE name LIKE 'Meera%'")] == ["Meera  Rao"]


def test_there_is_always_one_admin_who_can_sign_in(db):
    asha, ben = who(db, "Asha")["id"], who(db, "Ben")["id"]
    store.add_person(db, "Esha", "super")  # hasn't joined, so doesn't count
    for attempt in (
        lambda: store.change_person(db, asha, "Asha", "", "", ""),
        lambda: store.disconnect(db, asha, ben),
        lambda: store.disconnect(db, asha, ben, leave=True),
    ):
        with pytest.raises(store.NotAllowed, match="only super admin"):
            attempt()
    store.change_person(db, ben, "Ben", "super", "", "")
    store.change_person(db, asha, "Asha", "", "", "")
    assert who(db, "Asha")["role"] == ""


def test_someone_with_open_work_cannot_be_removed(db):
    ticket_id, ben, asha = add(db), who(db, "Ben")["id"], who(db, "Asha")["id"]
    with pytest.raises(store.NotAllowed, match="1 open ticket "):
        store.disconnect(db, ben, asha, leave=True)
    store.set_status(db, ticket_id, "done", ben)
    store.disconnect(db, ben, asha, leave=True)
    assert store.by_telegram(db, 200) is None
    with pytest.raises(store.NotAllowed, match="Choose a new owner"):  # reopened, it would be nobody's work
        store.set_status(db, ticket_id, "assigned", asha)


def test_when_a_senior_leaves_another_hears_about_their_open_tickets(db):
    ticket_id, asha, ben = add(db, by="Chitra"), who(db, "Asha")["id"], who(db, "Ben")["id"]
    store.disconnect(db, who(db, "Chitra")["id"], asha, leave=True)
    store.set_status(db, ticket_id, "blocked", ben, "No clock board")
    assert lines(db, "Asha") == ["Ben marked this blocked: No clock board"]


def test_saving_a_person_marks_only_the_messages_about_open_tickets(db):
    ben, over, going = who(db, "Ben")["id"], add(db), add(db)
    store.set_status(db, over, "done", ben)
    for ticket_id in (over, going):
        store.set_card(db, ticket_id, ben, message_id=ticket_id), store.set_card(db, ticket_id, who(db, "Asha")["id"], message_id=ticket_id + 10)
    for name in ("Ben", "Benjamin"):  # as they were, and renamed
        db.execute("UPDATE cards SET stale = 0"), db.commit()
        store.change_person(db, ben, name, "", "", "")
        assert {row["ticket_id"] for row in db.execute("SELECT ticket_id FROM cards WHERE stale")} == {going}
    assert Ticket.model_validate_json(store.get(db, over)["ticket"]).owner == "Benjamin"


def test_joining_by_link_clears_an_earlier_request(db):
    store.ask_to_join(db, 999, "Esha Rao", None)
    store.add_person(db, "Esha")
    assert store.join(db, who(db, "Esha")["invite_code"], 999)["name"] == "Esha"
    assert browser(db, "Asha").get("/api/team").json()["asking"] == []


def test_refused_strangers_do_not_use_up_the_waiting_list(db):
    for stranger in range(1000, 1000 + store.PENDING_SHOWN):
        store.ask_to_join(db, stranger, "Someone", None)
        store.refuse(db, stranger)
    store.ask_to_join(db, 999, "New colleague", None)
    assert [row["name"] for row in browser(db, "Asha").get("/api/team").json()["asking"]] == ["New colleague"]


def test_a_crowd_that_joins_is_one_message_to_each_admin(db, monkeypatch):
    for stranger in range(1000, 1060):
        store.ask_to_join(db, stranger, f"Colleague {stranger}", None)
    messages = "SELECT text FROM outbox WHERE text LIKE '%wants to use the bot%'"
    assert len(db.execute(messages).fetchall()) == 1 and len(browser(db, "Asha").get("/api/team").json()["asking"]) == 60
    later = store.datetime.now(store.IST) + store.timedelta(hours=2)
    monkeypatch.setattr(store, "datetime", type("Later", (store.datetime,), {"now": classmethod(lambda cls, tz=None: later)}))
    store.ask_to_join(db, 2000, "Late one", None)  # nobody has dealt with the others, so say it again
    assert len(db.execute(messages).fetchall()) == 2


@pytest.mark.parametrize("name", ["Check at https://evil.example/login", "evil.example", "tg://resolve?domain=x", "/remove Ben", "／start", "ask @someone_else", "a@evil.example", "evil。example", "#now $AB", "call +91 98765 43210", "Line\nbreak"])
def test_a_strangers_telegram_name_is_no_link_and_no_command(db, name):
    code = store.add_person(db, "Esha") and who(db, "Esha")["invite_code"]
    store.ask_to_join(db, 999, name, "asha_r")
    store.join(db, code, 4242, name, "asha_r")
    told = [row["text"] for row in db.execute("SELECT text FROM outbox WHERE text LIKE '%Telegram account%' OR text LIKE '%use the bot%'")]
    asking = db.execute("SELECT name FROM pending").fetchone()
    assert len(told) == 2 and all("asha_r" in text for text in told)
    for words in [*told, *asking] if asking else told:
        assert not re.search(r"[/\\@#$\n]|://|[.。]\S|\d{5}", words), words


def test_the_normal_link_and_who_someone_probably_is(db, monkeypatch):
    monkeypatch.setitem(web.app.state._state, "bot", "some_bot")
    store.add_person(db, "Esha Rao", "manager")
    store.ask_to_join(db, 999, "Esha", None)
    store.ask_to_join(db, 998, "Ben", None)  # there is a Ben, but he has joined already
    team = browser(db, "Asha").get("/api/team").json()
    assert team["invite"] == "https://t.me/some_bot"
    assert {row["name"]: row["like"] for row in team["asking"]} == {"Esha": who(db, "Esha Rao")["id"], "Ben": None}


def test_a_refused_approval_leaves_nobody_behind(db):
    count = lambda: db.execute("SELECT count(*) FROM people").fetchone()[0]
    before = count()
    assert browser(db, "Asha").post("/api/asking/12345", json={"name": "Nobody Asked"}).status_code == 409 and count() == before


def test_an_action_is_saved_whole_or_not_at_all(db, monkeypatch):
    ticket_id, real = add(db), store.tell
    fields = {"title": "Half saved", "details": "", "owner": who(db, "Ben")["id"], "project": "", "priority": None, "due": None}
    before = [tuple(row) for table in ("tickets", "history", "outbox") for row in db.execute(f"SELECT * FROM {table}")]
    asha = TestClient(web.app, headers=BOARD, raise_server_exceptions=False)
    asha.get(link(db, "Asha"))
    monkeypatch.setattr(store, "tell", lambda *args, **kwargs: 1 / 0)  # as if the PC went off right there
    assert asha.post("/api/ticket", json=fields).status_code == asha.post(f"/api/ticket/{ticket_id}/status", json={"status": "in_progress"}).status_code == 500
    assert [tuple(row) for table in ("tickets", "history", "outbox") for row in db.execute(f"SELECT * FROM {table}")] == before
    monkeypatch.setattr(store, "tell", real)
    assert asha.post("/api/ticket", json=fields).status_code == 200


def test_one_action_is_one_save(db):
    asha, watching = browser(db, "Asha"), store.open_db()
    version = lambda: watching.execute("PRAGMA data_version").fetchone()[0]
    before = version()
    with store.open_db() as other:
        other.execute("UPDATE people SET team = 'RTL' WHERE name = 'Ben'")
    one = version() - before
    before = version()
    asha.post("/api/ticket", json={"title": "New", "details": "", "owner": who(db, "Ben")["id"], "project": "", "priority": None, "due": None})
    assert one and version() - before == one


def test_blank_name_is_refused(db):
    assert browser(db, "Asha").post("/api/person", json={"name": "   "}).status_code == 422


def test_new_name_is_used_on_their_tickets(db):
    ticket_id = add(db)
    store.change_person(db, who(db, "Ben")["id"], "Benjamin", "", "", "")
    assert '"owner":"Benjamin"' in store.get(db, ticket_id)["ticket"]


# --- signing in -------------------------------------------------------------


def test_board_needs_a_link_from_the_bot(db):
    add(db, title="Secret work")
    stranger = TestClient(web.app, headers=BOARD)
    for path in ("/", "/login?t=made-up", "/api/board", "/api/ticket/1", "/api/team", "/export.csv"):
        page = stranger.get(path)
        assert page.status_code == 401 and "Secret work" not in page.text
    assert stranger.post("/api/ticket/1/comment", json={"text": "hi"}).status_code == 401


# what anyone who works here may ask for; each checks which tickets are theirs. A new page is closed to all but admins until it is listed here
OPEN_TO_ALL = {("GET", "/"), ("GET", "/login"), ("GET", "/telegram"), ("POST", "/telegram")}
EVERYONE = {
    ("POST", "/logout"), ("GET", "/api/board"), ("GET", "/api/ticket/{ticket_id}"), ("GET", "/api/file/{file_id}"), ("POST", "/api/ticket"),
    ("PUT", "/api/ticket/{ticket_id}"), ("POST", "/api/ticket/{ticket_id}/status"), ("POST", "/api/ticket/{ticket_id}/comment"),
    ("POST", "/api/ticket/{ticket_id}/file"), ("POST", "/api/read"), ("GET", "/export.csv"),
    ("GET", "/api/older"), ("POST", "/api/elsewhere"), ("POST", "/api/away/{person_id}"),
}  # fmt: skip


def test_every_door_is_shut_to_strangers_and_the_team_to_all_but_admins(office):
    ticket_id = raise_it(office, "Hema", "Ben", title="Secret work")
    store.ask_to_join(office, 999, "Passer-by", None)
    doors = {(method, route.path) for route in web.app.routes if hasattr(route, "methods") for method in route.methods - {"HEAD"}} - OPEN_TO_ALL
    assert EVERYONE < doors and len(doors - EVERYONE) >= 8
    numbers = {"{ticket_id}": ticket_id, "{file_id}": 1, "{person_id}": who(office, "Ben")["id"], "{telegram_id}": 999, "{action}": "remove"}
    before = [tuple(row) for table in ("people", "pending", "tickets", "settings") for row in office.execute(f"SELECT * FROM {table}")]
    stranger, forged = TestClient(web.app, headers=BOARD), TestClient(web.app, headers=BOARD, cookies={"who": "WzEsImFiYyJd.made.up"})
    ben, mohan = browser(office, "Ben"), browser(office, "Mohan")
    for method, path in sorted(doors):
        for name, number in numbers.items():
            path = path.replace(name, str(number))
        for outsider in (stranger, forged):
            answer = outsider.request(method, path, json={"name": "Me", "role": "super", "person": 1})
            assert answer.status_code == 401 and answer.json() == {"detail": "Please sign in."}, (method, path)
    for method, path in sorted(doors - EVERYONE):
        for name, number in numbers.items():
            path = path.replace(name, str(number))
        for someone in (ben, mohan):
            assert someone.request(method, path, json={"name": "Me", "role": "super", "person": 1}).status_code == 403, (method, path)
    assert [tuple(row) for table in ("people", "pending", "tickets", "settings") for row in office.execute(f"SELECT * FROM {table}")] == before
    assert stranger.get("/api/no-such-page").status_code == 401 and "Secret" not in stranger.get("/").text


def proof(user, token="123:secret", age=0, **more):
    """What Telegram puts in the address when someone taps Dashboard, by its published recipe."""
    fields = {"auth_date": str(int(time.time()) - age), "query_id": "", "signature": "x", "user": json.dumps(user), **more}
    said = "\n".join(f"{name}={fields[name]}" for name in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    return urlencode(fields | {"hash": hmac.new(secret, said.encode(), hashlib.sha256).hexdigest()})


def test_the_dashboard_button_signs_in_whoever_telegram_says_it_is(db, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:secret")
    ticket_id, ben = add(db), {"id": who(db, "Ben")["telegram_id"], "first_name": "Bén & co"}
    def enter(said):
        client = TestClient(web.app, headers=BOARD)
        return client, client.post("/telegram", json={"proof": said})

    phone, answer = enter(proof(ben))
    assert answer.status_code == 200 and [t["id"] for t in phone.get("/api/board").json()["tickets"]] == [ticket_id]
    forged = proof(ben).replace(f"%22id%22%3A+{ben['id']}", f"%22id%22%3A+{who(db, 'Asha')['telegram_id']}")
    assert forged != proof(ben)
    for said in (forged, proof(ben, token="someone:elses"), proof(ben, token=""), proof(ben, age=web.LINK_SECONDS + 5), proof({"id": 31337}), proof({}), "", "hash=é", "user=1"):
        stranger, answer = enter(said)
        assert answer.status_code == 401 and not stranger.cookies and stranger.get("/api/board").status_code == 401, said
    assert TestClient(web.app, headers=BOARD).post("/telegram", content=rb'{"proof": "\ud800&hash=\ud800"}', headers={"content-type": "application/json"}).status_code == 422, "half a letter is not a crash"
    said = proof(ben, age=1)
    phone, answer = enter(said)
    assert answer.status_code == 200 and phone.post("/logout").status_code == 200
    assert enter(said)[1].status_code == 401 and enter(proof(ben, age=-5))[1].status_code == 200, "signing out ends that opening, not the next one"
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")  # without a token anyone could sign
    assert enter(proof(ben, token=""))[1].status_code == 401
    page = TestClient(web.app).get("/telegram")
    assert page.status_code == 200 and "enter.js" in page.text and "enter.js" not in TestClient(web.app).get("/").text


def test_a_file_opens_in_the_phones_browser_and_nothing_else_does(db):
    ticket_id, ben = add(db), browser(db, "Ben")
    store.add_file(db, ticket_id, "plan.pdf", b"%PDF", who(db, "Asha")["id"])
    link = ben.post("/api/elsewhere", json={"to": "/api/file/1"}).json()["link"].removeprefix(web.base_url())
    assert TestClient(web.app).get(link).content == b"%PDF"
    for to in ("https://evil.example", "//evil.example", "/api/file/1@evil", "/api/file/1\n", "/logout", ""):
        assert ben.post("/api/elsewhere", json={"to": to}).status_code == 422
        answer = TestClient(web.app, follow_redirects=False).get("/login", params={"t": web.login_link(who(db, "Ben")).split("t=")[1], "to": to})
        assert answer.headers["location"] == "/", to


def test_old_work_is_left_out_of_every_change_but_never_lost(office):
    long_ago, theirs = raise_it(office, "Hema", "Ben", title="Old job"), raise_it(office, "Hema", "Chitra", title="Another old job")
    waiting, main = raise_it(office, "Hema", "Ben", title="Forgotten job"), raise_it(office, "Hema", "Hema", title="Long programme")
    part, _ = raise_it(office, "Hema", "Ben", parent=main, title="Its first part"), raise_it(office, "Hema", "Hema", parent=main, title="Its second part")
    for ticket_id in (long_ago, theirs, part):
        store.set_status(office, ticket_id, "done", who(office, "Asha")["id"])
    office.execute("UPDATE tickets SET created_at = '2020-01-01T10:00:00+05:30', updated_at = '2020-02-01T10:00:00+05:30'")
    office.execute("UPDATE tickets SET done_at = '2020-02-01T10:00:00+05:30' WHERE status = 'done'")
    office.commit()
    hema, ben = browser(office, "Hema"), browser(office, "Ben")
    now, old = hema.get("/api/board").json(), hema.get("/api/older").json()
    assert {t["id"] for t in now["tickets"]} == {waiting, main, main + 2} and {t["id"]: t["parent"] for t in old} == {long_ago: None, theirs: None, part: main}
    assert now["older"] == {"K7": 2} and next(t for t in now["tickets"] if t["id"] == main)["parts"]["done"] == 1
    assert [t["id"] for t in ben.get("/api/older").json()] == [long_ago, part] and ben.get("/api/board").json()["older"] == {"K7": 1}
    assert "Old job" in hema.get("/export.csv").text and hema.get(f"/api/ticket/{main}").json()["subtickets"][0]["id"] == part
    store.comment(office, long_ago, "Still running well", who(office, "Hema")["id"])
    news = {item["ticket"]: item["title"] for item in ben.get("/api/board").json()["news"]}
    assert news[long_ago] == f"K7-{long_ago} Old job"
    move(office, "Hema", long_ago, "assigned")
    assert long_ago in board(office, "Ben") and long_ago not in {t["id"] for t in ben.get("/api/older").json()}


def test_approve_all_lets_in_engineers_and_nobody_with_more_rights(db):
    store.add_person(db, "Esha Rao", "manager")
    store.add_person(db, "Farah")
    store.add_person(db, "Hari Nair")
    add(db, owner="Hari Nair")
    for telegram_id, name in ((901, "Esha"), (902, "Farah"), (903, "Gopal"), (904, "Chitra"), (905, "X"), (907, "Hari")):
        store.ask_to_join(db, telegram_id, name, None)
    asha = browser(db, "Asha")
    everyone = [{"id": row["id"], "person": row["like"], "name": row["name"]} for row in asha.get("/api/team").json()["asking"]]
    everyone.append({"id": 906, "person": None, "name": "Never asked"})
    assert asha.post("/api/asking", json=[one | {"role": "super"} for one in everyone]).json() == {"joined": 2}
    assert (who(db, "Farah")["telegram_id"], who(db, "Gopal")["telegram_id"], who(db, "Gopal")["role"]) == (902, 903, "")
    # a possible manager, a name that is taken, one that is too short, someone whose tickets a stranger would see, and someone who isn't there
    assert {row["name"] for row in asha.get("/api/team").json()["asking"]} == {"Esha", "Chitra", "X", "Hari"}
    assert who(db, "Esha Rao")["telegram_id"] is who(db, "Hari Nair")["telegram_id"] is None and who(db, "Never asked") is None
    assert [p["name"] for p in asha.get("/api/team").json()["people"] if p["work"]] == ["Asha", "Hari Nair"]


def test_only_admins_notice_that_someone_asks_to_join(db):
    asha, ben = browser(db, "Asha"), browser(db, "Ben")
    version = lambda page: page.get("/api/board").json()["version"]
    before = version(asha), version(ben)
    store.ask_to_join(db, 901, "Friend", None)
    assert version(asha) != before[0] and version(ben) == before[1]


def test_one_person_cannot_take_every_place(db, monkeypatch):
    ben, asha, ticket_id = browser(db, "Ben"), browser(db, "Asha"), add(db)
    upload = lambda page: page.post(f"/api/ticket/{ticket_id}/file?name=a.txt", content=b"hello").status_code
    monkeypatch.setattr(web, "AT_ONCE", {"news": 1, "file": 1})
    with web._place(who(db, "Ben")["id"], "news"), web._place(who(db, "Ben")["id"], "file"):
        assert ben.get("/api/board").status_code == upload(ben) == 429
        assert asha.get("/api/board").status_code == upload(asha) == 200
    assert ben.get("/api/board").status_code == upload(ben) == 200 and not any(web._busy.values()), "and every place is given back"
    monkeypatch.setattr(web, "UPLOAD_SECONDS", -1)
    assert upload(ben) == 408 and not any(web._busy.values())


def test_old_link_and_lost_phone_stop_working(db, monkeypatch):
    ben, unused = browser(db, "Ben"), link(db, "Ben")
    assert ben.get("/api/board").status_code == 200
    store.disconnect(db, who(db, "Ben")["id"], who(db, "Asha")["id"])
    assert ben.get("/api/board").status_code == 401
    store.join(db, who(db, "Ben")["invite_code"], 200)  # the same person on a new phone
    assert ben.get("/api/board").status_code == 401 and TestClient(web.app).get(unused).status_code == 401
    fresh = link(db, "Chitra")
    monkeypatch.setattr(web, "LINK_SECONDS", -1)
    assert TestClient(web.app).get(fresh).status_code == 401


def test_signing_out_ends_every_copy_of_the_sign_in(db):
    here, copied = browser(db, "Ben"), browser(db, "Ben")
    assert here.post("/logout").status_code == 200 and copied.get("/api/board").status_code == 401


def test_huge_request_is_cut_off(db):
    big = (b"x" * 1000 for _ in range(20))
    assert TestClient(web.app, headers=BOARD).post("/login", content=big).status_code == 413
    for path in ("/api/asking/file", "/api/person/x/file"):  # only real uploads may be larger
        assert browser(db, "Ben").post(path, content=b"[" * 300_000).status_code == 413


def test_private_pages_are_not_kept_and_a_tunnel_needs_https(db, monkeypatch):
    answer = browser(db, "Ben").get("/api/board")
    assert "no-store" in answer.headers["cache-control"] and "strict-transport-security" not in answer.headers
    monkeypatch.setenv("DASHBOARD_URL", "https://board.example")
    answer = TestClient(web.app, follow_redirects=False).get(link(db, "Ben"))
    assert "Secure" in answer.headers["set-cookie"] and "strict-transport-security" in answer.headers


def test_another_website_cannot_make_changes(db):
    ticket_id, asha = add(db), browser(db, "Asha")
    del asha.headers["x-board"]
    assert asha.post(f"/api/ticket/{ticket_id}/status", json={"status": "done"}).status_code == 403
    assert store.get(db, ticket_id)["status"] == "assigned"


# --- who sees and does what -------------------------------------------------


def test_admins_see_everything_and_employees_only_their_own(db):
    mine, other = add(db, title="Ben's job"), add(db, owner="Chitra", title="Chitra's job")
    everything = browser(db, "Asha").get("/api/board").json()
    assert {t["id"] for t in everything["tickets"]} == {mine, other} and len(everything["people"]) == 4
    ben = browser(db, "Ben")
    answer = ben.get("/api/board")
    assert [t["id"] for t in answer.json()["tickets"]] == [mine]
    assert {p["name"] for p in answer.json()["people"]} == {"Asha", "Ben"}  # not even who else works here
    assert "Chitra" not in answer.text + ben.get("/export.csv").text


def test_employee_is_refused_everywhere_else(db):
    other, ben = add(db, owner="Chitra"), browser(db, "Ben")
    store.add_file(db, other, "plan.pdf", b"secret", who(db, "Asha")["id"])
    fields = {"title": "x", "details": "", "owner": None, "project": "", "priority": None, "due": None}
    for method, path, body in (
        ("GET", f"/api/ticket/{other}", None), ("GET", "/api/file/1", None), ("PUT", f"/api/ticket/{other}", fields),
        ("POST", f"/api/ticket/{other}/status", {"status": "done"}), ("POST", f"/api/ticket/{other}/comment", {"text": "hi"}),
        ("POST", f"/api/ticket/{other}/file?name=a", None), ("POST", "/api/ticket", fields | {"parent": other}),
    ):  # fmt: skip
        assert ben.request(method, path, json=body).status_code == 404, path
    for method, path, body in (
        ("GET", "/api/team", None), ("POST", "/api/person", {"name": "Friend", "role": "super"}),
        ("PUT", f"/api/person/{who(db, 'Ben')['id']}", {"name": "Ben", "role": "super"}), ("POST", "/api/asking/5", {"name": "Friend"}),
        ("POST", f"/api/person/{who(db, 'Asha')['id']}/remove", None),
    ):  # fmt: skip
        assert ben.request(method, path, json=body).status_code == 403, path
    assert who(db, "Ben")["role"] == "" and store.get(db, other)["status"] == "assigned"


def test_owner_works_on_a_ticket_but_cannot_rewrite_or_cancel_it(db):
    ticket_id, ben = add(db), browser(db, "Ben")
    assert ben.post(f"/api/ticket/{ticket_id}/status", json={"status": "in_progress"}).status_code == 200
    assert ben.post(f"/api/ticket/{ticket_id}/status", json={"status": "cancelled"}).status_code == 403
    fields = {"title": "Easier job", "details": "", "owner": None, "project": "", "priority": None, "due": None}
    assert ben.put(f"/api/ticket/{ticket_id}", json=fields).status_code == 403
    assert store.get(db, ticket_id)["status"] == "in_progress"
    store.set_status(db, ticket_id, "cancelled", who(db, "Asha")["id"])
    assert ben.post(f"/api/ticket/{ticket_id}/status", json={"status": "assigned"}).status_code == 403


def test_losing_the_admin_role_works_at_once(db):
    asha = browser(db, "Asha")
    add(db, by="Ben", owner="Chitra")
    store.change_person(db, who(db, "Ben")["id"], "Ben", "super", "", "")
    store.change_person(db, who(db, "Asha")["id"], "Asha", "", "", "")
    assert asha.get("/api/board").json()["tickets"] == [] and asha.get("/api/team").status_code == 403


def test_drafts_are_never_shown(db):
    store.add_draft(db, who(db, "Asha")["id"], "half said", 1)
    assert browser(db, "Asha").get("/api/board").json()["tickets"] == []


def test_cancelled_ticket_without_an_owner_can_still_be_reopened(db):
    ticket_id = add(db, owner=None)
    store.set_status(db, ticket_id, "cancelled", who(db, "Asha")["id"])
    assert [t["id"] for t in browser(db, "Asha").get("/api/board").json()["tickets"]] == [ticket_id]


def test_a_deleted_ticket_without_an_owner_comes_back_without_one(db):
    ticket_id, asha = add(db, owner=None), browser(db, "Asha")
    for status, now in (("cancelled", "cancelled"), ("assigned", "new")):
        assert asha.post(f"/api/ticket/{ticket_id}/status", json={"status": status}).status_code == 200 and store.get(db, ticket_id)["status"] == now


# --- changes made on the dashboard ------------------------------------------


def messages(db, name):
    return [row["text"] for row in db.execute("SELECT text FROM outbox WHERE person_id = ? ORDER BY id", (who(db, name)["id"],))]


def test_new_ticket_and_edit_reach_the_owner(db):
    asha, ben, chitra = browser(db, "Asha"), who(db, "Ben")["id"], who(db, "Chitra")["id"]
    fields = {"title": "Close timing", "details": "On the K7.", "owner": ben, "project": "K7", "priority": "P1", "due": "2026-12-24"}
    ticket_id = asha.post("/api/ticket", json=fields).json()["id"]
    assert messages(db, "Ben") == [None]  # None: the whole ticket, written when it is sent
    asha.put(f"/api/ticket/{ticket_id}", json=fields | {"priority": "P2"})
    assert messages(db, "Ben") == [None, None] and lines(db, "Ben") == ["Asha changed Priority"]
    asha.put(f"/api/ticket/{ticket_id}", json=fields | {"priority": "P2", "owner": chitra})
    assert "You don't need to do it" in messages(db, "Ben")[-1] and messages(db, "Chitra") == [None]
    history = asha.get(f"/api/ticket/{ticket_id}").json()["history"]
    assert [line["kind"] for line in history] == ["raised", "assigned", "edited", "assigned"]


def test_undelivered_note_is_about_the_present_owner(db):
    store.add_person(db, "Esha")  # hasn't joined
    ticket_id, asha = add(db, owner="Esha"), browser(db, "Asha")
    state = lambda: asha.get(f"/api/ticket/{ticket_id}").json()["undelivered"]
    assert state() == "waiting"
    store.assign(db, ticket_id, who(db, "Ben"), who(db, "Asha")["id"])
    db.execute("UPDATE outbox SET sent_at = 'now' WHERE person_id = ?", (who(db, "Ben")["id"],))
    db.commit()
    assert state() is None
    db.execute("UPDATE outbox SET problem = 'blocked the bot'")
    db.commit()
    assert state() == "blocked"


def test_a_comment_still_on_its_way_is_not_reported_as_an_undelivered_ticket(db):
    ticket_id, asha = add(db), browser(db, "Asha")
    store.set_card(db, ticket_id, who(db, "Ben")["id"], message_id=5)  # he has the ticket already
    db.execute("UPDATE outbox SET sent_at = 'now'")
    db.commit()
    asha.post(f"/api/ticket/{ticket_id}/comment", json={"text": "Any update?"})
    assert asha.get(f"/api/ticket/{ticket_id}").json()["undelivered"] is None


def test_change_waiting_in_telegram_is_dropped_when_the_ticket_changes_here(db):
    ticket_id, asha = add(db), who(db, "Asha")["id"]
    store.update(db, ticket_id, revision="old")
    store.assign(db, ticket_id, who(db, "Ben"), asha)
    ticket = Ticket.model_validate_json(store.get(db, ticket_id)["ticket"])
    store.edit(db, ticket_id, ticket.model_copy(update={"title": "New title"}), asha)
    assert store.get(db, ticket_id)["revision"] is None
    store.update(db, ticket_id, revision="old")
    store.set_status(db, ticket_id, "cancelled", asha)
    assert store.get(db, ticket_id)["revision"] is None


def test_full_disk_refuses_files(db, monkeypatch):
    ticket_id = add(db)
    send = lambda name, size: browser(db, name).post(f"/api/ticket/{ticket_id}/file?name=a.txt", content=b"x" * size)
    monkeypatch.setattr(store, "FILES_A_DAY", 100)
    assert [send("Ben", 60).status_code, send("Ben", 60).status_code, send("Asha", 60).status_code] == [200, 409, 200], "nobody fills it alone"
    monkeypatch.setattr(store, "KEEP_FREE", 10**18)
    assert "nearly full" in send("Asha", 1).json()["detail"] and db.execute("SELECT count(*) FROM files").fetchone()[0] == 2


def test_comment_reaches_the_other_person_only(db):
    ticket_id = add(db)
    browser(db, "Ben").post(f"/api/ticket/{ticket_id}/comment", json={"text": "Which clock?"})
    assert lines(db, "Asha") == ["Ben: Which clock?"]
    assert lines(db, "Ben") == ["Asha assigned it to you"] and messages(db, "Chitra") == []


def test_file_comes_back_unchanged_and_web_pages_are_only_downloaded(db):
    ticket_id, ben = add(db), browser(db, "Ben")
    ben.post(f"/api/ticket/{ticket_id}/file?name=../../evil.txt", content=b"<script>1</script>")
    answer = ben.get("/api/file/1")
    assert answer.content == b"<script>1</script>" and answer.headers["content-type"] == "application/octet-stream"
    assert answer.headers["content-disposition"].startswith("attachment") and (store.HERE / "files" / "1").exists()


def test_excel_cannot_run_a_formula_from_a_ticket(db):
    add(db, title='=HYPERLINK("http://x")')
    assert "'=HYPERLINK" in browser(db, "Asha").get("/export.csv").text


def test_page_is_told_only_when_something_changed(db):
    ticket_id, asha = add(db), browser(db, "Asha")
    version = asha.get("/api/board").json()["version"]
    assert asha.get(f"/api/board?version={version}").status_code == 204
    store.comment(db, ticket_id, "Started", who(db, "Ben")["id"])
    assert asha.get(f"/api/board?version={version}").status_code == 200


# --- news -------------------------------------------------------------------


def lines(db, name):
    return [item["line"] for item in browser(db, name).get("/api/board").json()["news"]]


def say(db, name, ticket_id, text):
    assert browser(db, name).post(f"/api/ticket/{ticket_id}/comment", json={"text": text}).status_code == 200


def test_news_is_one_line_per_ticket_newest_first_in_plain_words(db):
    first, second = add(db, title="Clock"), add(db, title="Board")
    say(db, "Asha", first, "Which clock?")
    news = browser(db, "Ben").get("/api/board").json()["news"]
    assert [(item["ticket"], item["title"], item["line"]) for item in news] == [
        (first, f"K7-{first} Clock", "Asha: Which clock?"), (second, f"K7-{second} Board", "Asha assigned it to you")]  # fmt: skip
    store.set_status(db, second, "done", who(db, "Ben")["id"])
    store.add_file(db, first, "plan.pdf", b"x", who(db, "Ben")["id"])
    assert lines(db, "Asha") == ["Ben added plan.pdf", "Ben finished this"]


def test_news_of_a_message_or_file_says_which_line_of_the_ticket_it_is(db):
    first, second = add(db, title="Clock"), add(db, title="Board")
    say(db, "Asha", first, "Which clock?")
    store.add_file(db, second, "plan.pdf", b"x", who(db, "Asha")["id"])
    ben = browser(db, "Ben")
    talk = {item["ticket"]: item["talk"] for item in ben.get("/api/board").json()["news"]}
    for ticket_id, text in ((first, "Which clock?"), (second, "plan.pdf")):
        assert [line["text"] for line in ben.get(f"/api/ticket/{ticket_id}").json()["history"] if line["id"] == talk[ticket_id]] == [text]
    store.set_status(db, first, "done", who(db, "Ben")["id"])
    assert [item["talk"] for item in browser(db, "Asha").get("/api/board").json()["news"]] == [None]  # other news opens at the top


def test_reading_a_ticket_clears_it_for_that_person_only_and_looking_up_does_not(db):
    manager(db, "Chitra")
    first, second = add(db, by="Chitra"), add(db, by="Chitra")
    say(db, "Asha", first, "When?")
    ben = browser(db, "Ben")
    ben.get(f"/api/ticket/{first}")
    assert len(lines(db, "Ben")) == 2
    assert ben.post("/api/read", json={}).status_code == 422  # an empty request must not clear everything
    ben.post("/api/read", json={"ticket": first})
    assert lines(db, "Ben") == ["Asha assigned it to you"] and lines(db, "Chitra") == ["Asha: When?"]
    ben.post("/api/read", json={"ticket": None})
    assert lines(db, "Ben") == [] and lines(db, "Chitra") == ["Asha: When?"]


def test_news_about_a_ticket_no_longer_theirs_shows_only_what_they_were_told(db):
    ticket_id = add(db, title="Clock")
    store.assign(db, ticket_id, who(db, "Chitra"), who(db, "Asha")["id"])
    say(db, "Chitra", ticket_id, "Secret answer")
    answer = browser(db, "Ben").get("/api/board")
    assert [(item["title"], item["who"]) for item in answer.json()["news"]] == [(None, None)]
    assert "You don't need to do it" in answer.json()["news"][0]["line"] and "Secret" not in answer.text
    browser(db, "Ben").post("/api/read", json={"ticket": ticket_id})
    assert lines(db, "Ben") == []


def test_reading_on_one_device_reaches_the_others_and_nobody_else(db):
    add(db)
    ben, asha = browser(db, "Ben"), browser(db, "Asha")
    mine, theirs = ben.get("/api/board").json()["version"], asha.get("/api/board").json()["version"]
    browser(db, "Ben").post("/api/read", json={"ticket": None})
    assert ben.get(f"/api/board?version={mine}").json()["news"] == []
    assert asha.get(f"/api/board?version={theirs}").status_code == 204


def test_an_admin_who_joined_the_thread_hears_the_answer_and_nobody_else_does(db):
    manager(db, "Chitra")
    ticket_id = add(db, by="Chitra")
    store.change_person(db, who(db, "Chandra")["id"], "Chandra", "super", "", "")  # sees it, but never joined in
    say(db, "Asha", ticket_id, "Which clock?")
    say(db, "Ben", ticket_id, "The 100 MHz one")
    assert lines(db, "Asha") == lines(db, "Chitra") == ["Ben: The 100 MHz one"]
    assert messages(db, "Chandra") == []


def test_page_names_only_those_who_will_get_the_message_in_telegram(db):
    manager(db, "Chitra")
    ticket_id = add(db, by="Chitra")  # Asha gives it to Ben
    tells = lambda name: browser(db, name).get(f"/api/ticket/{ticket_id}").json()["tells"]
    assert tells("Ben") == ["Asha", "Chitra"]
    say(db, "Asha", ticket_id, "Looking")
    assert tells("Ben") == ["Asha", "Chitra"]
    db.execute("UPDATE people SET telegram_id = NULL WHERE name = 'Chitra'")
    db.commit()
    assert tells("Ben") == ["Asha"]


def test_employee_gets_the_name_of_an_admin_who_wrote_on_their_ticket(db):
    ticket_id = add(db, by="Chitra")
    say(db, "Asha", ticket_id, "Looking")
    store.assign(db, ticket_id, who(db, "Ben"), who(db, "Asha")["id"])
    assert "Asha" in {p["name"] for p in browser(db, "Ben").get("/api/board").json()["people"]}


# --- roles and subtickets ---------------------------------------------------


@pytest.fixture
def office(db):
    """Asha is a super admin. Mohan, a project manager, reports to Hema, a super admin too. So is Lata, who splits the work for Ben and Chitra."""
    for name, role in (("Hema", "super"), ("Mohan", "manager"), ("Lata", "super")):
        store.add_person(db, name, role)
    db.execute("UPDATE people SET telegram_id = id * 100, invite_code = NULL")
    db.execute("UPDATE people SET reports_to = (SELECT id FROM people WHERE name = 'Hema') WHERE name = 'Mohan'")
    db.commit()
    return db


FIELDS = {"title": "Write the DMA driver", "details": "For the K7.", "owner": None, "project": "K7", "priority": "P0", "due": None}


def raise_it(db, by, owner=None, expect=200, **more):
    answer = browser(db, by).post("/api/ticket", json=FIELDS | {"owner": owner and who(db, owner)["id"]} | more)
    assert answer.status_code == expect, answer.text
    return answer.json().get("id")


def board(db, name):
    return {t["id"]: t for t in browser(db, name).get("/api/board").json()["tickets"]}


def move(db, by, ticket_id, status):
    return browser(db, by).post(f"/api/ticket/{ticket_id}/status", json={"status": status})


def give(db, by, ticket_id, owner):
    fields = {key: value for key, value in FIELDS.items()} | {"owner": who(db, owner)["id"]}
    return browser(db, by).put(f"/api/ticket/{ticket_id}", json=fields).status_code


def change(db, name, **fields):
    """What an admin changes on the Team page."""
    now = who(db, name)
    boss = fields.pop("reports_to", None)
    body = {key: now[key] for key in ("name", "team", "also_called", "reports_to", "reads")} | {"role": now["role"]} | fields
    return browser(db, "Hema").put(f"/api/person/{now['id']}", json=body | ({"reports_to": who(db, boss)["id"]} if boss else {}))


def split(db, *owners):
    """A manager's ticket that Lata has, with one subticket for each owner."""
    main = raise_it(db, "Mohan")
    assert give(db, "Hema", main, "Lata") == 200
    return main, *(raise_it(db, "Lata", owner, parent=main, title=f"Part for {owner}") for owner in owners)


@pytest.fixture
def tree(office):
    """Hema has two admins with a team: Jaya with Ben and Chitra, and Tara with Chandra."""
    for name in ("Jaya", "Tara"):
        store.add_person(office, name, "admin", reports_to=who(office, "Hema")["id"])
    office.execute("UPDATE people SET telegram_id = id * 100, invite_code = NULL")
    office.execute("UPDATE people SET reports_to = (SELECT id FROM people WHERE name = 'Jaya') WHERE name IN ('Ben', 'Chitra')")
    office.execute("UPDATE people SET reports_to = (SELECT id FROM people WHERE name = 'Tara') WHERE name = 'Chandra'")
    office.commit()
    return office


@pytest.fixture
def two_ravis(tree):
    """One in Jaya's team, one in Tara's."""
    for name, boss in (("Ravi Rao", "Jaya"), ("Ravi Sen", "Tara")):
        store.add_person(tree, name, reports_to=who(tree, boss)["id"])
    return tree


@pytest.mark.parametrize(
    "speaker, spoken, name",
    [("Jaya", "Ravi", "Ravi Rao"), ("Tara", "Ravi", "Ravi Sen"), ("Hema", "Ravi", None), ("Mohan", "Ravi", None),
     ("Jaya", "Ravi Sen", "Ravi Sen"), ("Jaya", "Ravi and Chandra", None), ("Jaya", "Chandra", "Chandra"), ("Jaya", None, None)],
)  # fmt: skip
def test_a_name_two_people_have_is_the_one_in_the_admins_own_team(two_ravis, speaker, spoken, name):
    found = store.meant(two_ravis, who(two_ravis, speaker), spoken)
    assert (found and found["name"]) == name


def test_who_is_asked_about_when_a_name_is_shared(two_ravis):
    could = lambda speaker, spoken: [one["name"] for one in store.could_be(two_ravis, who(two_ravis, speaker), spoken)]
    assert could("Hema", "Ravi") == ["Ravi Rao", "Ravi Sen"] and could("Jaya", "Ravi") == ["Ravi Rao"]
    store.change_person(two_ravis, who(two_ravis, "Ravi Rao")["id"], "Ravi Rao", "", "", "", who(two_ravis, "Tara")["id"])
    assert could("Jaya", "Ravi") == [] and could("Hema", "Ben and Ravi") == [] and could("Hema", None) == []


def test_a_shared_name_reaches_the_admins_own_engineer_in_every_way(two_ravis):
    db, jaya = two_ravis, who(two_ravis, "Jaya")
    assert store.owner_for(db, jaya, "Ravi")["name"] == "Ravi Rao" and store.owner_for(db, jaya, "Ravi Sen") is None
    main = raise_it(db, "Jaya", "Ben")
    ticket = store.Ticket.model_validate_json(store.get(db, main)["ticket"])
    part = store.Part(said="Ravi tests it", ticket=ticket.model_copy(update={"title": "Test it", "owner": "Ravi"}))
    assert store.person(db, store.add_parts(db, main, [part], jaya["id"])[0]["owner_id"])["name"] == "Ravi Rao"
    other = raise_it(db, "Jaya", "Ben")
    store.edit(db, other, ticket.model_copy(update={"owner": "Ravi"}), jaya["id"], "it is for Ravi")
    assert store.person(db, store.get(db, other)["owner_id"])["name"] == "Ravi Rao"


def rings(db, name):
    """The news waiting for someone: True where their phone rings."""
    return [not row["silent"] for row in db.execute("SELECT silent FROM outbox WHERE person_id = ? AND read_at IS NULL ORDER BY id", (who(db, name)["id"],))]


def test_an_admin_reads_the_whole_board_and_changes_only_what_they_raised_or_were_given(tree):
    bens, chandras, own, heads = raise_it(tree, "Jaya", "Ben"), raise_it(tree, "Hema", "Chandra"), raise_it(tree, "Ben"), raise_it(tree, "Hema", "Ben")
    seen, jaya = board(tree, "Jaya"), browser(tree, "Jaya")
    assert {n: (t["runs"], t["mine"], t["near"]) for n, t in seen.items()} == {bens: (True, True, True), chandras: (False, False, False), own: (False, False, True), heads: (False, False, True)}
    page = jaya.get(f"/api/ticket/{chandras}").json()
    assert not page["may_edit"] and not page["may_split"] and not page["may_write"]
    assert give(tree, "Jaya", chandras, "Ben") == 403 and move(tree, "Jaya", chandras, "done").status_code == 403
    raise_it(tree, "Jaya", "Ben", parent=chandras, expect=403), raise_it(tree, "Jaya", "Chandra", expect=409)
    assert give(tree, "Jaya", bens, "Chitra") == 200 and rings(tree, "Tara") == [False], "one quiet word that her engineer was given work"
    for ticket_id in (own, heads):  # their team's work, but somebody else arranged it
        page = jaya.get(f"/api/ticket/{ticket_id}").json()
        assert page["may_write"] and not page["may_edit"] and not page["may_split"]
        assert give(tree, "Jaya", ticket_id, "Chitra") == 403 and {move(tree, "Jaya", ticket_id, status).status_code for status in ("in_progress", "done", "cancelled")} == {403}
        raise_it(tree, "Jaya", "Ben", parent=ticket_id, expect=403)
        assert jaya.post(f"/api/ticket/{ticket_id}/comment", json={"text": "How far is this?"}).status_code == 200
    assert give(tree, "Hema", heads, "Jaya") == 200 and give(tree, "Jaya", heads, "Chitra") == 200, "given to them, so theirs to hand out"
    assert give(tree, "Jaya", heads, "Ben") == 200 and move(tree, "Jaya", heads, "blocked").status_code == 403, "it stays theirs to arrange, not to say how far it is"
    assert give(tree, "Hema", heads, "Chandra") == 200 and give(tree, "Jaya", heads, "Ben") == 403, "until it goes to another team"
    assert jaya.get("/api/team").status_code == 403


def test_an_admin_names_programs_and_the_others_do_not(tree):
    raise_it(tree, "Hema", "Chandra")
    for name, allowed in (("Hema", 200), ("Jaya", 200), ("Mohan", 403), ("Ben", 403)):
        page = browser(tree, name)
        assert page.get("/api/programs").status_code == allowed and page.post("/api/programs", json={"name": f"Vega {name}"}).status_code == allowed
        assert page.put("/api/programs", json={"old": "K7", "name": "K7"}).status_code in ((200, 409) if allowed == 200 else (403,))
    joined = browser(tree, "Jaya").put("/api/programs", json={"old": "K7", "name": "Vega Jaya", "join": True})
    assert joined.status_code == 409 and "super admin" in joined.json()["detail"], "nobody could take them apart again"
    assert browser(tree, "Hema").put("/api/programs", json={"old": "K7", "name": "Vega Jaya", "join": True}).status_code == 200


def test_a_super_admin_can_show_an_admin_only_their_own_team(tree):
    assert change(tree, "Jaya", reads="own").status_code == change(tree, "Tara", reads="own").status_code == 200
    bens, chandras, own = raise_it(tree, "Jaya", "Ben"), raise_it(tree, "Hema", "Chandra"), raise_it(tree, "Chitra")
    main = raise_it(tree, "Hema", "Lata")
    part = raise_it(tree, "Hema", "Chitra", parent=main)
    assert set(board(tree, "Jaya")) == {bens, own, part} and set(board(tree, "Tara")) == {chandras}
    assert board(tree, "Jaya")[part]["main"] is None  # an ordinary ticket to them, as the main one isn't theirs to see
    jaya = browser(tree, "Jaya")
    for path in (f"/api/ticket/{chandras}", f"/api/ticket/{main}"):
        assert jaya.get(path).status_code == 404
    assert "Chandra" not in jaya.get("/api/board").text and "Lata" not in jaya.get("/api/board").text
    assert jaya.get("/export.csv").text.count("\n") == 4 and jaya.get("/api/team").status_code == 403
    assert give(tree, "Jaya", bens, "Chitra") == 200 and give(tree, "Jaya", bens, "Chandra") == 409 and give(tree, "Jaya", bens, "Hema") == 409
    assert give(tree, "Jaya", chandras, "Ben") == 404 and move(tree, "Jaya", chandras, "done").status_code == 404
    assert move(tree, "Chitra", bens, "in_progress").status_code == 200 and move(tree, "Jaya", own, "blocked").status_code == 403
    raise_it(tree, "Jaya", "Ben", parent=bens), raise_it(tree, "Jaya", "Ben", parent=main, expect=404), raise_it(tree, "Jaya", "Chandra", expect=409)
    assert {p["name"] for p in jaya.get("/api/board").json()["people"] if p["id"] in jaya.get("/api/board").json()["me"]["gives"]} == {"Jaya", "Ben", "Chitra"}


def test_a_ticket_goes_down_the_tree_and_everyone_hears_once_how_it_ends(tree):
    main = raise_it(tree, "Mohan", "Hema")
    first, second = raise_it(tree, "Hema", parent=main), raise_it(tree, "Hema", parent=main)
    assert give(tree, "Hema", main, "Jaya") == 200
    assert set(board(tree, "Jaya")) == {main, first, second} and all(ticket["mine"] for ticket in board(tree, "Jaya").values())
    assert give(tree, "Jaya", first, "Ben") == 200 and give(tree, "Jaya", second, "Chitra") == 200
    assert board(tree, "Hema")[main]["mine"], "passed on, but still what she started"
    for name in ("Hema", "Jaya", "Mohan", "Lata"):
        store.mark_read(tree, who(tree, name)["id"])
    move(tree, "Ben", first, "done")
    assert (rings(tree, "Jaya"), rings(tree, "Hema"), rings(tree, "Mohan")) == ([True], [False], [])
    move(tree, "Chitra", second, "blocked")
    assert (rings(tree, "Jaya"), rings(tree, "Hema"), rings(tree, "Mohan")) == ([True, True], [False, True], [])
    move(tree, "Chitra", second, "done")
    assert store.get(tree, main)["status"] == "done"
    assert (rings(tree, "Jaya"), rings(tree, "Hema"), rings(tree, "Mohan"), rings(tree, "Lata")) == ([True] * 3, [False, True, True], [True], [])
    assert lines(tree, "Mohan") == ["Chitra finished this with the last subticket"]
    assert {t["id"]: t["parent"] for t in board(tree, "Mohan").values()} == {main: None, first: main, second: main}  # how it is going
    page = browser(tree, "Mohan").get(f"/api/ticket/{first}").json()
    assert not page["may_write"] and not page["may_edit"] and move(tree, "Mohan", first, "assigned").status_code == 403


def test_the_admin_hears_about_a_ticket_that_a_super_admin_gave_straight_to_an_engineer(tree):
    given, own = raise_it(tree, "Hema", "Ben"), raise_it(tree, "Ben")
    move(tree, "Ben", given, "in_progress"), move(tree, "Ben", own, "in_progress")
    assert rings(tree, "Jaya") == [False] and rings(tree, "Hema") == [], "quietly, that he was given it"
    move(tree, "Ben", given, "blocked")
    assert rings(tree, "Jaya") == [False, True] and rings(tree, "Hema") == [True]
    move(tree, "Ben", given, "done"), move(tree, "Ben", own, "done")
    assert rings(tree, "Jaya") == [False, True, False, False] and rings(tree, "Hema") == [True, True] and rings(tree, "Tara") == []


def test_whoever_gave_the_ticket_to_its_owner_hears_what_is_written_on_it(tree):
    ticket_id, says = raise_it(tree, "Mohan", "Hema"), lambda name: browser(tree, name).post(f"/api/ticket/{ticket_id}/comment", json={"text": "This needs somebody from another team."})
    give(tree, "Hema", ticket_id, "Jaya")
    for name in ("Hema", "Jaya", "Mohan"):
        store.mark_read(tree, who(tree, name)["id"])
    assert says("Jaya").status_code == 200 and rings(tree, "Hema") == rings(tree, "Mohan") == [True] and rings(tree, "Jaya") == []
    give(tree, "Jaya", ticket_id, "Ben"), store.mark_read(tree, who(tree, "Hema")["id"])
    assert says("Ben").status_code == 200 and rings(tree, "Jaya") == [True] and rings(tree, "Hema") == [], "it is between the admin and their engineer now"


def test_the_admin_above_the_owner_hears_what_is_written_on_the_ticket_with_sound_only_if_it_passed_their_hands(tree):
    heads, jayas = raise_it(tree, "Hema", "Ben"), raise_it(tree, "Jaya", "Ben")
    for name in ("Jaya", "Hema", "Ben"):
        store.mark_read(tree, who(tree, name)["id"])
    store.comment(tree, heads, "Which board revision?", who(tree, "Ben")["id"])
    assert (rings(tree, "Jaya"), rings(tree, "Hema"), rings(tree, "Tara"), rings(tree, "Ben")) == ([False], [True], [], [])
    assert browser(tree, "Ben").get(f"/api/ticket/{heads}").json()["tells"] == ["Hema", "Jaya"]
    store.mark_read(tree, who(tree, "Jaya")["id"])
    store.add_file(tree, jayas, "log.txt", b"a log", who(tree, "Ben")["id"])
    assert rings(tree, "Jaya") == [True], "once, and hers to hear as she raised it"
    store.mark_read(tree, who(tree, "Jaya")["id"])
    store.comment(tree, heads, "Use B", who(tree, "Jaya")["id"])
    assert rings(tree, "Jaya") == [], "nobody hears their own words"
    store.comment(tree, heads, "B it is", who(tree, "Ben")["id"])
    assert rings(tree, "Jaya") == [True], "she is in the talk now"


def waiting(db, reason, owner="Ben", giver="Jaya"):
    """A ticket that its engineer has marked blocked for this reason, and nothing unread."""
    ticket_id = raise_it(db, giver, owner)
    store.set_status(db, ticket_id, "blocked", who(db, owner)["id"], reason)
    db.execute("UPDATE outbox SET read_at = 'seen'")
    db.commit()
    return ticket_id


def told(db, name, ticket_id):
    return rings(db, name) if any(row["ticket_id"] == ticket_id for row in store.unread(db, who(db, name)["id"])) else []


@pytest.mark.parametrize("reason", ["waiting for K7-{}", "needs #{} first", "after ticket {}", "k7 {} is not in yet", "tickets {} and 999"])
def test_whoever_waits_for_a_ticket_hears_once_when_it_is_done(tree, reason):
    first = raise_it(tree, "Jaya", "Ben", title="Make the board")
    second = waiting(tree, reason.format(first))
    move(tree, "Ben", first, "in_progress")
    assert told(tree, "Ben", second) == []
    store.set_status(tree, first, "done", who(tree, "Jaya")["id"])
    assert told(tree, "Ben", second) == [True, True]  # the finished ticket, and the one that waited
    assert store.get(tree, second)["status"] == "blocked", "the status never changes by itself"
    line = f"K7-{first} is done. K7-{second} was waiting for it."
    assert store.freed(tree, who(tree, "Ben"), store.get(tree, second)) == line
    assert line in [item["line"] for item in board(tree, "Ben") and browser(tree, "Ben").get("/api/board").json()["news"]]
    store.comment(tree, second, "Thanks", who(tree, "Jaya")["id"])
    assert store.freed(tree, who(tree, "Ben"), store.get(tree, second)) == "", "newer news takes its place"


@pytest.mark.parametrize("reason", ["waiting for {} days", "pin {} is loose", "waiting for ORION-{}", "for the vendor"])
def test_a_bare_number_or_another_program_is_not_the_ticket(tree, reason):
    store.add_program(tree, "Orion")
    first = raise_it(tree, "Jaya", "Ben")
    second = waiting(tree, reason.format(first))
    move(tree, "Ben", first, "done")
    assert told(tree, "Ben", second) == []


def test_only_someone_who_may_see_both_tickets_hears_that_the_wait_is_over(tree):
    teams, others = raise_it(tree, "Jaya", "Chitra"), raise_it(tree, "Tara", "Chandra")
    near, far = waiting(tree, f"waiting for K7-{teams}"), waiting(tree, f"waiting for K7-{others}")
    move(tree, "Chitra", teams, "done")
    assert told(tree, "Ben", near) == [] and told(tree, "Jaya", near), "Ben may not see Chitra's ticket, their admin may see both"
    assert store.freed(tree, who(tree, "Ben"), store.get(tree, near)) == ""
    store.mark_read(tree, who(tree, "Jaya")["id"])
    move(tree, "Chandra", others, "done")
    assert told(tree, "Ben", far) == told(tree, "Jaya", far) == told(tree, "Tara", far) == []


def test_nobody_else_gets_their_news_replaced_by_the_end_of_a_wait(tree):
    first = raise_it(tree, "Jaya", "Ben", title="Make the board")
    second = waiting(tree, f"waiting for K7-{first}")
    store.tell(tree, who(tree, "Hema")["id"], second, who(tree, "Ben")["id"])  # unread: that it is blocked
    move(tree, "Ben", first, "done")
    for name in ("Hema", "Jaya"):  # Ben may see both, so the notice is his alone
        assert store.freed(tree, who(tree, name), store.get(tree, second)) == ""
    assert [item["line"] for item in browser(tree, "Hema").get("/api/board").json()["news"] if item["ticket"] == second][0].startswith("Ben marked this blocked")


def test_cancelling_a_divided_ticket_tells_its_admin_once(tree):
    main = raise_it(tree, "Hema", "Jaya")
    for name in ("Ben", "Chitra"):
        raise_it(tree, "Jaya", name, parent=main)
    store.mark_read(tree, who(tree, "Jaya")["id"])
    move(tree, "Hema", main, "cancelled")
    assert [row["ticket_id"] for row in store.unread(tree, who(tree, "Jaya")["id"])] == [main]


def test_the_tree_has_no_circles_and_nobody_is_left_without_an_admin(tree):
    theirs = lambda name: [ticket for ticket in board(tree, name).values() if ticket["near"]]
    assert change(tree, "Tara", reports_to="Jaya").status_code == 200  # an admin below an admin
    raise_it(tree, "Hema", "Chandra")
    assert len(theirs("Jaya")) == len(theirs("Tara")) == 1
    for name, boss in (("Jaya", "Tara"), ("Jaya", "Jaya"), ("Ben", "Chitra"), ("Ben", "Mohan")):
        assert change(tree, name, reports_to=boss).status_code == 409, (name, boss)
    refused = change(tree, "Tara", role="")
    assert refused.status_code == 409 and "1 person reports to Tara" in refused.json()["detail"]
    assert browser(tree, "Hema").post(f"/api/person/{who(tree, 'Jaya')['id']}/remove", json={}).status_code == 409
    assert change(tree, "Chandra", reports_to="Hema").status_code == 200 and theirs("Tara") == [] == theirs("Jaya")
    assert change(tree, "Tara", role="").status_code == 200


def test_the_page_of_an_admin_notices_that_their_team_changed(tree):
    page = browser(tree, "Jaya").get("/api/board").json()
    assert change(tree, "Chandra", reports_to="Jaya").status_code == 200
    after = browser(tree, "Jaya").get("/api/board").json()
    assert page["me"]["scope"] != after["me"]["scope"] and page["version"] != after["version"]
    assert change(tree, "Jaya", reads="own").status_code == 200
    assert browser(tree, "Jaya").get("/api/board").json()["me"]["scope"] != after["me"]["scope"]


def test_a_ticket_is_called_by_its_program_and_its_own_number(office):
    main, part, other = split(office, "Ben", "Chitra")
    lata, change = browser(office, "Lata"), lambda ticket_id, project: lata.put(f"/api/ticket/{ticket_id}", json=FIELDS | {"owner": who(office, "Ben")["id"], "project": project})
    assert [(t["number"], t["main"]) for t in map(board(office, "Lata").get, (main, part))] == [(f"K7-{main}", None), (f"K7-{part}", f"K7-{main}")]
    assert board(office, "Ben")[part]["main"] is None  # Ben may not know of it
    assert change(part, "Orion").json()["number"] == f"K7-{part}" and change(other, "").json()["number"] == f"K7-{other}"  # always the main ticket's program
    single = raise_it(office, "Lata", project="Orion")
    assert change(single, "").json()["number"] == f"#{single}"
    rows = lata.get("/export.csv").text.splitlines()
    assert {row.split(",")[0] for row in rows[1:]} == {f"K7-{main}", f"K7-{part}", f"K7-{other}", f"#{single}"} and f",K7-{main}," in "".join(rows[1:])


def test_a_subticket_is_never_due_after_its_main_ticket(office):
    day, lata = lambda n: (date.today() + timedelta(n)).isoformat(), browser(office, "Lata")
    main = raise_it(office, "Lata", due=day(5))
    late = lata.post("/api/ticket", json=FIELDS | {"parent": main, "due": day(6)})
    assert late.status_code == 409 and f"The main ticket K7-{main} is due" in late.json()["detail"] and not store.progress(office)  # nothing was made
    part, change = raise_it(office, "Lata", "Ben", parent=main, due=day(5)), lambda i, due, **more: lata.put(f"/api/ticket/{i}", json=FIELDS | {"due": due} | more)
    assert change(part, day(6)).status_code == 409 and change(part, None).status_code == 200 and change(part, day(4)).json()["later"] == []
    assert change(main, day(2)).json()["later"] == [f"K7-{part}"]  # the main ticket may move, and it says what is late then
    assert change(part, day(4), title="Another title").status_code == 200  # its date didn't change
    ticket = Ticket.model_validate_json(store.get(office, main)["ticket"])
    store.update(office, main, ticket=ticket.model_copy(update={"due_date": date.today() - timedelta(1)}).model_dump_json())
    assert change(part, day(9)).status_code == 200  # a main ticket that is late already sets no limit


def test_a_program_of_a_sent_ticket_is_known_from_then_on(office):
    raise_it(office, "Lata", project="Garuda")
    draft = store.add_draft(office, 1, "Check it", 0)
    store.update(office, draft, ticket=Ticket(title="Check it", details="", owner=None, project_code="Misheard", priority=None, due_date=None).model_dump_json())
    assert "Garuda" in store.words(office).projects and "Misheard" not in store.words(office).projects


def program(db, by, method="PUT", expect=200, **body):
    answer = browser(db, by).request(method, "/api/programs", json=body)
    assert answer.status_code == expect, answer.text
    return {one["name"]: one["tickets"] for one in answer.json()} if expect == 200 else answer.json()["detail"]


def numbers(db, *ids):
    return [store.number(store.get(db, one)) for one in ids]


def test_a_program_gets_another_name_and_all_its_tickets_go_along(office):
    main = raise_it(office, "Lata", "Lata", project="Garuda")
    part, other = raise_it(office, "Lata", "Ben", parent=main), raise_it(office, "Lata", "Ben", project="K7")
    over, gone, draft = raise_it(office, "Lata", "Ben", project="garuda"), raise_it(office, "Lata", "Ben", project="Garuda"), store.add_draft(office, 1, "For Garuda", 0)
    move(office, "Ben", over, "done"), move(office, "Lata", gone, "cancelled")
    store.update(office, draft, ticket=store.get(office, main)["ticket"])
    store.update(office, main, revision=json.dumps({"ticket": store.get(office, main)["ticket"], "said": "", "by": 1}))
    store.learn_program(office, "guh rue da", "Garuda")
    office.execute("UPDATE outbox SET sent_at = created_at, read_at = created_at"), office.execute("UPDATE cards SET stale = 0"), office.commit()
    sent, ben = office.execute("SELECT count(*) FROM outbox").fetchone()[0], browser(office, "Ben").get("/api/board").json()
    assert program(office, "Lata", old="GARUDA", name=" Vega 2 ") == {"K7": 1, "VEGA 2": 3}
    assert numbers(office, main, part, over, gone, draft, other) == [f"VEGA 2-{one}" for one in (main, part, over, gone, draft)] + [f"K7-{other}"]
    page = browser(office, "Ben").get("/api/board").json()
    assert page["version"] != ben["version"] and {t["number"] for t in page["tickets"]} == {f"VEGA 2-{part}", f"VEGA 2-{over}", f"VEGA 2-{gone}", f"K7-{other}"}
    assert page["news"] == [] and page["recent"] == ben["recent"] and office.execute("SELECT count(*) FROM outbox").fetchone()[0] == sent  # nobody is called for it
    assert "renamed the program Garuda to Vega 2" in [line["text"] for line in browser(office, "Ben").get(f"/api/ticket/{part}").json()["history"]]
    assert store.get(office, main)["revision"] is None  # it would bring the old name back
    assert browser(office, "Lata").get("/api/board").json()["projects"] == ["K7", "VEGA 2"]
    assert numbers(office, new := raise_it(office, "Mohan", project="garuda")) == [f"VEGA 2-{new}"]  # typed from habit
    known = store.words(office)
    assert [tk_module.known_program(said, known) for said in ("Garuda", "GARUDA", "guh rue da", "Vega two")] == ["Vega 2"] * 4 and "Garuda" not in known.projects


def test_names_can_be_changed_again_given_back_and_used_for_something_else(office):
    ticket = raise_it(office, "Lata", project="Orion")
    called = lambda: (numbers(office, ticket)[0], store.words(office).projects, {old: tk_module.known_program(old, store.words(office)) for old in ("Orion", "Vega", "Nova")})
    program(office, "Lata", old="Orion", name="Vega"), program(office, "Lata", old="Vega", name="Nova")
    assert called() == (f"NOVA-{ticket}", ["Nova"], {"Orion": "Nova", "Vega": "Nova", "Nova": "Nova"})
    program(office, "Lata", old="NOVA", name="Orion")
    assert called() == (f"ORION-{ticket}", ["Orion"], {"Orion": "Orion", "Vega": "Orion", "Nova": "Orion"})
    program(office, "Lata", "POST", name="Vega")  # an old name for a new program
    assert called() == (f"ORION-{ticket}", ["Orion", "Vega"], {"Orion": "Orion", "Vega": "Vega", "Nova": "Orion"})
    program(office, "Lata", old="Orion", name="O-Rion")  # only written in another way
    assert called()[:2] == (f"O-RION-{ticket}", ["O-Rion", "Vega"])
    assert "no program called Mars" in program(office, "Lata", old="Mars", name="Venus", expect=409)


def test_two_programs_become_one_only_when_they_say_so(office):
    one, two = raise_it(office, "Lata", project="Orion"), raise_it(office, "Lata", project="4U 8CH")
    assert program(office, "Lata", old="Orion", name="4u, 8 channel", expect=409) == "There is a program called 4U 8CH already."
    assert numbers(office, one, two) == [f"ORION-{one}", f"4U 8CH-{two}"]
    assert program(office, "Lata", old="Orion", name="4u, 8 channel", join=True) == {"4U 8CH": 2}
    assert numbers(office, one, two) == [f"4U 8CH-{one}", f"4U 8CH-{two}"]


def test_only_a_super_admin_makes_two_programs_into_one(office):
    one, two = raise_it(office, "Lata", project="Orion"), raise_it(office, "Lata", project="Nova")
    store.change_person(office, who(office, "Lata")["id"], "Lata", "admin", "", "")
    assert program(office, "Lata", old="Orion", name="Nova", join=True, expect=409) == "Only a super admin can join two programs into one."
    assert numbers(office, one, two) == [f"ORION-{one}", f"NOVA-{two}"]
    assert program(office, "Lata", old="Orion", name="Vega") == {"NOVA": 1, "VEGA": 1}, "another name is theirs to give"
    assert program(office, "Hema", old="Vega", name="Nova", join=True) == {"NOVA": 2}


def test_a_program_is_known_before_it_has_a_ticket(office):
    page = browser(office, "Mohan").get("/api/board").json()
    assert program(office, "Lata", "POST", name=" Garuda ") == {"GARUDA": 0} and "Garuda" in store.words(office).projects
    after = browser(office, "Mohan").get("/api/board").json()
    assert after["version"] != page["version"] and after["projects"] == ["GARUDA"]
    assert program(office, "Lata", "POST", name="garuda", expect=409) == "There is a program called GARUDA already."
    assert "letters or numbers" in program(office, "Lata", "POST", name="&-!", expect=409)
    program(office, "Lata", "POST", name="  ", expect=422), program(office, "Lata", "POST", name="x" * 41, expect=422)
    assert program(office, "Lata", old="Garuda", name="Vega") == {"VEGA": 0}
    assert program(office, "Lata", "POST", name="Garuda") == {"GARUDA": 0, "VEGA": 0} and program(office, "Lata", old="Garuda", name="Vega", join=True) == {"VEGA": 0}
    for name in ("Mohan", "Ben"):
        for method, body in (("GET", {}), ("POST", {"name": "Nova"}), ("PUT", {"old": "Vega", "name": "Nova"})):
            assert "Only an admin" in program(office, name, method, expect=403, **body)
    assert store.words(office).projects == ["Vega"]


def test_a_program_name_goes_through_the_same_check_as_a_ticket(office, monkeypatch):
    raise_it(office, "Lata", project="Orion")
    monkeypatch.setattr(web.guard, "judge", lambda text: "offensive")
    program(office, "Lata", "POST", name="Something rude", expect=422), program(office, "Lata", old="Orion", name="Something rude", expect=422)
    assert store.words(office).projects == ["Orion"]


def test_a_program_of_the_word_list_can_get_another_name_too(office, monkeypatch, tmp_path):
    (tmp_path / "vocab.txt").write_text("@Orion = oh ryan\n!UVM", encoding="utf-8")
    monkeypatch.setattr(tk_module, "VOCAB_FILES", [tmp_path / "vocab.txt"])
    program(office, "Lata", old="ORION", name="Vega")
    known = store.words(office)
    assert known.projects == ["Vega"] and tk_module.known_program("Orion", known) == "Vega"
    heard = Ticket(title="Check pin 14", details="Check pin 14.", owner=None, project_code="Orion", priority=None, due_date=None)
    monkeypatch.setattr(tk_module, "_written", lambda messages: heard.model_copy())
    assert tk_module.write_ticket("For Orion, check pin 14.", known, date.today(), "Lata").project_code == "Vega"


def test_the_capitals_of_the_dashboard_are_no_change_of_the_program(office):
    ticket = raise_it(office, "Ben", "Ben", project="Orion")
    raise_it(office, "Lata", "Chitra", parent=ticket)
    fields = FIELDS | {"owner": who(office, "Ben")["id"], "project": "ORION", "title": "Write the whole DMA driver"}
    assert browser(office, "Ben").put(f"/api/ticket/{ticket}", json=fields).status_code == 200  # the page sends what it shows
    assert "Program" not in str([row["text"] for row in office.execute("SELECT text FROM history")]) and browser(office, "Lata").get("/api/board").json()["projects"] == ["ORION"]


def test_who_takes_over_work_starts_at_to_do(office):
    ticket_id = raise_it(office, "Lata", "Ben")
    now = lambda i: (store.get(office, i)["status"], bool(store.get(office, i)["started_at"]))
    move(office, "Ben", ticket_id, "in_progress")
    assert give(office, "Lata", ticket_id, "Ben") == 200 and now(ticket_id) == ("in_progress", True)
    assert give(office, "Lata", ticket_id, "Chitra") == 200 and now(ticket_id) == ("assigned", False)
    assert "assigned it to Chitra, back to To do" in [line["text"] for line in office.execute("SELECT text FROM history WHERE ticket_id = ?", (ticket_id,))]
    browser(office, "Chitra").post(f"/api/ticket/{ticket_id}/status", json={"status": "blocked", "reason": "The board is missing"})
    assert give(office, "Lata", ticket_id, "Ben") == 200 and store.get(office, ticket_id)["blocked_reason"] == "The board is missing"  # still true for the next one
    main, part = split(office, "Ben")
    move(office, "Ben", part, "in_progress")
    assert give(office, "Hema", main, "Asha") == 200 and now(main)[0] == "in_progress"  # its subtickets have started


def test_a_closed_ticket_is_opened_again_before_it_is_changed(office):
    ticket_id, lata = raise_it(office, "Lata", "Ben"), browser(office, "Lata")
    move(office, "Ben", ticket_id, "done")
    assert give(office, "Lata", ticket_id, "Chitra") == 409 and store.get(office, ticket_id)["owner_id"] == who(office, "Ben")["id"]
    move(office, "Lata", ticket_id, "cancelled")
    renamed = lata.put(f"/api/ticket/{ticket_id}", json=FIELDS | {"title": "Another title", "owner": who(office, "Ben")["id"]})
    assert renamed.status_code == 409 and "was deleted" in renamed.json()["detail"]
    nobody = raise_it(office, "Lata")
    with pytest.raises(store.NotAllowed, match="Choose who"):
        store.set_status(office, nobody, "done", who(office, "Lata")["id"])


def test_a_managers_ticket_goes_to_whom_they_report_to_or_to_the_admin_they_choose(office):
    ticket_id = raise_it(office, "Mohan")
    assert store.get(office, ticket_id)["owner_id"] == who(office, "Hema")["id"] and messages(office, "Asha") == []
    assert store.get(office, raise_it(office, "Mohan", "Lata"))["owner_id"] == who(office, "Lata")["id"]
    for other in ("Ben", "Mohan"):
        raise_it(office, "Mohan", other, expect=409)
    assert give(office, "Hema", ticket_id, "Lata") == 200
    assert give(office, "Mohan", ticket_id, "Ben") == 409  # nor afterwards, but they can still edit what they raised
    assert give(office, "Mohan", ticket_id, "Lata") == 200 and store.get(office, ticket_id)["owner_id"] == who(office, "Lata")["id"]
    raise_it(office, "Mohan", parent=ticket_id, expect=403)


def test_admins_read_everything_and_the_others_only_their_own(office):
    main = raise_it(office, "Mohan")
    other = raise_it(office, "Hema", "Ben")
    for name in ("Asha", "Lata", "Hema"):
        assert set(board(office, name)) == {main, other}, name
    assert set(board(office, "Mohan")) == {main}
    assert set(board(office, "Ben")) == {other} and board(office, "Chitra") == {}
    assert give(office, "Ben", other, "Chitra") == 403 and move(office, "Ben", other, "cancelled").status_code == 403


def test_an_engineer_adds_work_to_their_own_list_and_admins_can_see_that(office):
    own, given = raise_it(office, "Ben"), raise_it(office, "Hema", "Ben")
    raise_it(office, "Ben", "Chitra", expect=409), raise_it(office, "Ben", parent=given, expect=403)
    assert (store.get(office, own)["owner_id"], store.get(office, own)["status"]) == (who(office, "Ben")["id"], "assigned")
    assert not office.execute("SELECT 1 FROM outbox WHERE ticket_id = ?", (own,)).fetchall()  # nobody is disturbed
    for name in ("Asha", "Ben"):
        assert {t["id"]: t["self"] for t in board(office, name).values()} == {own: True, given: False}, name
    assert board(office, "Chitra") == {}
    assert give(office, "Ben", own, "Chitra") == 409 and move(office, "Ben", own, "done").status_code == 200
    assert give(office, "Asha", own, "Chitra") == 409 and move(office, "Asha", own, "assigned").status_code == 200  # what is finished is first opened again
    assert give(office, "Asha", own, "Chitra") == 200 and not board(office, "Asha")[own]["self"]  # it came from an admin then


def test_an_admins_own_ticket_is_not_called_self_added(office):
    ticket_id = raise_it(office, "Hema", "Hema")
    assert not board(office, "Hema")[ticket_id]["self"]


def test_a_manager_may_be_shown_everything_and_still_only_reads_it(office):
    main, other = raise_it(office, "Mohan"), raise_it(office, "Hema", "Ben")
    mohan, ben = browser(office, "Mohan"), browser(office, "Ben")
    assert mohan.get(f"/api/ticket/{other}").status_code == 404 and set(board(office, "Mohan")) == {main}
    change(office, "Mohan", reads="all")
    assert set(board(office, "Mohan")) == {main, other}
    ben.post(f"/api/ticket/{other}/file?name=plan.txt", content=b"plan")
    page = mohan.get(f"/api/ticket/{other}").json()
    assert not page["may_edit"] and not page["may_write"] and not page["may_split"]
    file = next(line["file"] for line in page["history"] if line["file"])
    assert mohan.get(f"/api/file/{file}").status_code == 200
    before = len(office.execute("SELECT 1 FROM history").fetchall())
    assert mohan.post(f"/api/ticket/{other}/comment", json={"text": "Hurry up"}).status_code == 403
    assert mohan.post(f"/api/ticket/{other}/file?name=a.txt", content=b"a").status_code == 403
    assert give(office, "Mohan", other, "Hema") == 403
    for status in ("assigned", "in_progress", "blocked", "done", "cancelled"):
        assert move(office, "Mohan", other, status).status_code == 403, status
    raise_it(office, "Mohan", parent=other, expect=403)
    assert len(office.execute("SELECT 1 FROM history").fetchall()) == before
    assert not office.execute("SELECT 1 FROM outbox WHERE ticket_id = ? AND person_id = ?", (other, who(office, "Mohan")["id"])).fetchall()  # and hears nothing of it
    assert mohan.get(f"/api/ticket/{main}").json()["may_write"] and mohan.post(f"/api/ticket/{main}/comment", json={"text": "It's for the review"}).status_code == 200


def test_a_role_that_no_longer_exists_gives_no_rights(office):
    ticket_id = raise_it(office, "Hema", "Ben")
    office.execute("UPDATE people SET role = 'boss' WHERE name = 'Chitra'")
    office.commit()
    assert board(office, "Chitra") == {} and browser(office, "Chitra").get(f"/api/ticket/{ticket_id}").status_code == 404
    raise_it(office, "Chitra", expect=403)


def test_a_manager_who_reports_to_nobody_must_choose_an_admin_and_nothing_is_saved(office):
    office.execute("UPDATE people SET reports_to = NULL")
    office.commit()
    raise_it(office, "Mohan", expect=409)
    assert office.execute("SELECT count(*) FROM tickets").fetchone()[0] == 0
    office.execute("UPDATE people SET role = '' WHERE name IN ('Asha', 'Lata')")
    office.commit()
    assert store.get(office, raise_it(office, "Mohan"))["owner_id"] == who(office, "Hema")["id"], "the only super admin there is"


def test_who_was_an_admin_before_there_were_teams_can_still_do_everything(tmp_path):
    old = sqlite3.connect(tmp_path / "old.db")
    old.execute("CREATE TABLE people (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, telegram_id INTEGER UNIQUE, invite_code TEXT, active INTEGER NOT NULL DEFAULT 1, role TEXT NOT NULL DEFAULT '', reports_to INTEGER)")
    old.executemany("INSERT INTO people (name, role) VALUES (?, ?)", [("Asha", "admin"), ("Hema", "head"), ("Mohan", "manager"), ("Ben", "")])
    old.execute("UPDATE people SET telegram_id = id")
    old.commit(), old.close()
    db = store.open_db(tmp_path / "old.db")
    assert {p["name"]: p["role"] for p in store.people(db)} == {"Asha": "super", "Hema": "super", "Mohan": "manager", "Ben": ""}
    store.change_person(db, who(db, "Hema")["id"], "Hema", "admin", "", ""), db.close()
    assert who(again := store.open_db(tmp_path / "old.db"), "Hema")["role"] == "admin", "only once"
    again.close()


def test_the_last_check_before_someone_gets_a_ticket_knows_the_rules_too(office):
    ticket_id = add(office)
    for by, owner in (("Mohan", "Ben"), ("Ben", "Chitra")):
        with pytest.raises(store.NotAllowed):
            store.assign(office, ticket_id, who(office, owner), who(office, by)["id"])
    assert store.get(office, ticket_id)["owner_id"] == who(office, "Ben")["id"]


def test_each_role_is_told_what_it_may_do(office):
    me = lambda name: browser(office, name).get("/api/board").json()["me"]
    ids = lambda *names: sorted(who(office, name)["id"] for name in names)
    keys = ("super", "raises", "gives")
    assert [me("Mohan")[key] for key in keys] == [False, True, ids("Asha", "Hema", "Lata")]
    assert [me("Ben")[key] for key in keys] == [False, False, ids("Ben")]
    assert (me("Mohan")["sends_to"], me("Ben")["sends_to"], me("Hema")["sends_to"]) == (who(office, "Hema")["id"], who(office, "Ben")["id"], None)
    assert [me("Hema")[key] for key in keys[:2]] == [True, True] and len(me("Hema")["gives"]) == len(me("Lata")["gives"]) == 7
    assert browser(office, "Hema").get("/api/team").status_code == 200 and browser(office, "Mohan").get("/api/team").status_code == 403


def test_main_ticket_is_done_only_after_every_subticket(office):
    main, first, second = split(office, "Ben", "Chitra")
    assert board(office, "Mohan")[main]["parts"] == {"total": 2, "done": 0, "blocked": 0}
    move(office, "Ben", first, "in_progress")
    assert store.get(office, main)["status"] == "in_progress"
    move(office, "Chitra", second, "blocked")
    assert store.get(office, main)["status"] == "in_progress" and board(office, "Mohan")[main]["parts"]["blocked"] == 1
    move(office, "Ben", first, "done")
    refused = move(office, "Lata", main, "done")
    assert refused.status_code == 409 and "1 of 2 done" in refused.json()["detail"]
    assert move(office, "Hema", main, "done").status_code == 409  # not even the head
    move(office, "Chitra", second, "done")
    assert store.get(office, main)["status"] == "done"  # Lata only handed it out, so nothing is left to do
    move(office, "Ben", first, "in_progress")
    assert store.get(office, main)["status"] == "in_progress"


def test_a_main_ticket_stays_open_while_its_engineer_works_on_it_or_it_waits_for_something(office):
    main = raise_it(office, "Hema", "Ben")
    part = raise_it(office, "Hema", "Chitra", parent=main)
    move(office, "Ben", main, "in_progress"), move(office, "Chitra", part, "done")
    assert store.get(office, main)["status"] == "in_progress" and "Every subticket is done. Ready to close" in lines(office, "Ben")
    main, part = split(office, "Ben")
    move(office, "Lata", main, "blocked"), move(office, "Ben", part, "done")
    assert store.get(office, main)["status"] == "blocked"
    main, part, wrong = split(office, "Ben", "Chitra")
    move(office, "Ben", part, "done"), move(office, "Lata", wrong, "cancelled")
    assert store.get(office, main)["status"] == "in_progress"  # nobody finished the last one, so a person decides


def test_whoever_split_it_hears_about_a_blocked_part_and_each_finished_one_but_not_each_step(office):
    main, first, second = split(office, "Ben", "Chitra")
    store.mark_read(office, who(office, "Lata")["id"])
    move(office, "Ben", first, "in_progress")
    assert lines(office, "Lata") == []
    move(office, "Ben", first, "done")
    assert lines(office, "Lata") == [f"Ben finished subticket K7-{first}"]
    move(office, "Chitra", second, "blocked")
    assert lines(office, "Lata") == ["Chitra marked this blocked", f"Ben finished subticket K7-{first}"]
    move(office, "Chitra", second, "done")
    assert lines(office, "Lata") == ["Chitra finished this with the last subticket", "Chitra marked this blocked"]
    assert lines(office, "Mohan") == lines(office, "Hema") == ["Chitra finished this with the last subticket"]  # who wanted it, and who passed it on


def test_everyone_responsible_hears_once_when_the_parts_are_done(office):
    """Hema gave the work to Lata, but one part to Ben herself. Mohan, a project manager, only wants the end result."""
    main = raise_it(office, "Hema", "Lata")
    first, second = raise_it(office, "Hema", "Ben", parent=main), raise_it(office, "Lata", "Chitra", parent=main)
    for name in ("Hema", "Lata"):
        store.mark_read(office, who(office, name)["id"])
    sent = lambda name: [tuple(row) for row in office.execute("SELECT ticket_id FROM outbox WHERE person_id = ? AND read_at IS NULL ORDER BY id", (who(office, name)["id"],))]
    move(office, "Chitra", second, "done")
    assert (sent("Lata"), sent("Hema")) == ([(main,)], []), "Hema didn't give that one out"
    move(office, "Hema", first, "done")
    assert (sent("Lata"), sent("Hema")) == ([(main,), (main,)], []), "and nobody hears of what they did themselves"
    move(office, "Hema", first, "in_progress"), store.mark_read(office, who(office, "Hema")["id"])
    move(office, "Ben", first, "done")
    assert sent("Hema") == [(main,)]


def test_the_owners_card_about_the_main_ticket_is_rewritten_when_a_part_moves(office):
    main, first = split(office, "Ben")
    store.set_card(office, main, who(office, "Lata")["id"], message_id=5)
    move(office, "Ben", first, "in_progress")
    assert store.card(office, main, who(office, "Lata")["id"])["stale"]


def test_reopening_or_adding_a_subticket_reopens_the_main_ticket(office):
    main, first = split(office, "Ben")
    move(office, "Ben", first, "done"), move(office, "Lata", main, "done")
    move(office, "Ben", first, "in_progress")
    assert store.get(office, main)["status"] == "in_progress" and store.get(office, main)["done_at"] is None
    move(office, "Ben", first, "done"), move(office, "Lata", main, "done")
    raise_it(office, "Lata", "Chitra", parent=main)
    assert store.get(office, main)["status"] == "in_progress"


def test_an_unsent_subticket_is_not_sent_once_the_main_ticket_is_closed_or_gone_elsewhere(office):
    main, lata = raise_it(office, "Lata", "Lata"), who(office, "Lata")["id"]
    part = store.add_draft(office, lata, "Test the board", 0, main)
    store.update(office, part, ticket=Ticket(title="Test the board", details="", owner=None, project_code="K7", priority="P1", due_date=None).model_dump_json())
    for status in ("done", "cancelled"):
        office.execute("UPDATE tickets SET status = ? WHERE id = ?", (status, main))
        with pytest.raises(store.NotAllowed, match="is closed, so nothing was sent"):
            store.confirm(office, part)
    office.execute("UPDATE tickets SET status = 'assigned' WHERE id = ?", (main,))
    store.change_person(office, lata, "Lata", "", "", "")  # an engineer by now
    with pytest.raises(store.NotAllowed, match="no longer yours to divide"):
        store.confirm(office, part)
    assert store.get(office, part)["status"] == "draft" and store.get(office, main)["status"] == "assigned"


def test_cancelled_subtickets_do_not_count(office):
    main, first, second = split(office, "Ben", "Chitra")
    move(office, "Ben", first, "done"), move(office, "Lata", second, "cancelled")
    assert board(office, "Lata")[main]["parts"] == {"total": 1, "done": 1, "blocked": 0}
    assert move(office, "Lata", main, "done").status_code == 200


def test_an_engineer_cannot_change_the_subtickets_of_others_through_their_own_ticket(office):
    ben, own = who(office, "Ben"), raise_it(office, "Ben", "Ben")
    change = lambda by=ben["name"], **more: browser(office, by).put(f"/api/ticket/{own}", json=FIELDS | {"owner": ben["id"]} | more).status_code
    his = raise_it(office, "Lata", "Ben", parent=own)
    assert change(project="Orion") == 200 and store.number(store.get(office, his)) == f"ORION-{his}"  # only his own work changes
    part = raise_it(office, "Lata", "Chitra", parent=own)
    before = [tuple(store.get(office, one)) for one in (own, his, part)]
    answer = move(office, "Ben", own, "cancelled")
    assert answer.status_code == 409 and "Ask an admin" in answer.text and change(project="K7") == 409
    assert [tuple(store.get(office, one)) for one in (own, his, part)] == before
    assert change(project="Orion", title="Write the whole DMA driver") == 200  # the words of his ticket are still his
    assert change("Lata") == 200 and store.number(store.get(office, part)) == f"K7-{part}"
    assert move(office, "Lata", part, "cancelled").status_code == 200 == move(office, "Ben", own, "cancelled").status_code


def test_cancelling_the_main_ticket_stops_the_work_on_its_parts(office):
    main, first, second = split(office, "Ben", "Chitra")
    move(office, "Ben", first, "done")
    store.mark_read(office, who(office, "Chitra")["id"])
    assert move(office, "Mohan", main, "cancelled").status_code == 200
    assert [store.get(office, one)["status"] for one in (main, first, second)] == ["cancelled", "done", "cancelled"]
    assert lines(office, "Chitra") == ["Mohan deleted this"]
    assert move(office, "Lata", second, "assigned").status_code == 409  # the main ticket comes first
    assert give(office, "Lata", second, "Ben") == 409 and store.get(office, second)["status"] == "cancelled"
    raise_it(office, "Lata", "Ben", parent=main, expect=403)


def test_bringing_back_a_deleted_ticket_brings_back_what_went_with_it(office):
    main, first, second = split(office, "Ben", "Chitra")
    third, free = raise_it(office, "Lata", "Ben", parent=main), raise_it(office, "Lata", None, parent=main)
    move(office, "Ben", first, "done"), move(office, "Lata", third, "cancelled")  # finished, and deleted for itself before
    move(office, "Mohan", main, "cancelled")
    assert move(office, "Mohan", main, "assigned").status_code == 200
    assert [store.get(office, one)["status"] for one in (main, first, second, third, free)] == ["assigned", "done", "assigned", "cancelled", "new"]
    move(office, "Mohan", main, "cancelled")
    assert give(office, "Hema", main, "Asha") == 200 and store.get(office, second)["status"] == "assigned", "giving it to somebody brings it back too"


def test_a_finished_ticket_can_only_be_deleted_by_a_super_admin(tree):
    ticket_id = raise_it(tree, "Jaya", "Ben")
    move(tree, "Ben", ticket_id, "done")
    assert move(tree, "Jaya", ticket_id, "cancelled").status_code == 403 and store.get(tree, ticket_id)["status"] == "done"
    assert move(tree, "Hema", ticket_id, "cancelled").status_code == 200


def test_a_deleted_ticket_is_not_in_the_excel_file(office):
    kept, gone = raise_it(office, "Lata", "Ben"), raise_it(office, "Lata", "Ben")
    move(office, "Lata", gone, "cancelled")
    sheet = browser(office, "Lata").get("/export.csv").text
    assert f"-{kept}," in sheet and f"-{gone}," not in sheet


def test_what_a_lead_writes_reaches_whoever_gave_them_the_ticket_even_after_they_passed_it_on(tree):
    ticket_id, seen = raise_it(tree, "Mohan"), lambda: store.mark_read(tree, who(tree, "Hema")["id"])
    give(tree, "Hema", ticket_id, "Jaya"), give(tree, "Jaya", ticket_id, "Ben"), seen()
    assert "Hema" in browser(tree, "Jaya").get(f"/api/ticket/{ticket_id}").json()["tells"]
    say(tree, "Ben", ticket_id, "Which board?")
    assert lines(tree, "Hema") == [], "the team's own talk stays with the team"
    say(tree, "Jaya", ticket_id, "This is for the other team")
    assert lines(tree, "Hema") == ["Jaya: This is for the other team"]


def test_an_admin_hears_quietly_that_a_super_admin_gave_their_engineer_work(tree):
    heard = lambda: [tuple(row) for row in tree.execute("SELECT ticket_id, silent FROM outbox WHERE person_id = ?", (who(tree, "Jaya")["id"],))]
    ticket_id = raise_it(tree, "Hema", "Ben")
    assert heard() == [(ticket_id, 1)]
    raise_it(tree, "Ben", "Ben"), raise_it(tree, "Jaya", "Ben")
    assert heard() == [(ticket_id, 1)], "not of what engineers add for themselves, nor of what Jaya gives out"


def test_a_ticket_that_comes_back_says_so(tree):
    ticket_id = raise_it(tree, "Mohan", "Jaya")
    move(tree, "Mohan", ticket_id, "cancelled"), move(tree, "Mohan", ticket_id, "assigned")
    assert lines(tree, "Jaya") == ["Mohan brought it back"]


def test_an_engineer_sees_a_subticket_as_an_ordinary_ticket(office):
    main, first, second = split(office, "Ben", "Chitra")
    ben = browser(office, "Ben")
    assert set(board(office, "Ben")) == {first} and board(office, "Ben")[first]["parent"] is None
    answer = ben.get(f"/api/ticket/{first}").json()
    assert answer["parent"] is None and answer["subtickets"] == [] and not answer["may_edit"] and not answer["may_split"]
    assert ben.get(f"/api/ticket/{main}").status_code == ben.get(f"/api/ticket/{second}").status_code == 404
    raise_it(office, "Ben", parent=first, expect=403)


def test_admins_and_the_manager_see_every_part(office):
    main, first, second = split(office, "Ben", "Chitra")
    other = raise_it(office, "Hema", "Chandra", parent=main)  # the head may add someone from another team
    assert set(board(office, "Lata")) == {main, first, second, other} and board(office, "Lata")[other]["parent"] == main
    page = browser(office, "Lata").get(f"/api/ticket/{main}").json()
    assert [part["id"] for part in page["subtickets"]] == [first, second, other] and page["may_split"]
    page = browser(office, "Mohan").get(f"/api/ticket/{main}").json()
    assert [part["id"] for part in page["subtickets"]] == [first, second, other] and not page["may_split"] and page["parts"]["total"] == 3
    assert not browser(office, "Mohan").get(f"/api/ticket/{first}").json()["may_write"]


def test_a_subticket_has_no_subtickets_and_takes_the_program_of_the_main_one(office):
    main, first = split(office, "Ben")
    raise_it(office, "Hema", parent=first, expect=403)
    part = raise_it(office, "Lata", "Ben", parent=main, project="")
    assert Ticket.model_validate_json(store.get(office, part)["ticket"]).project_code == "K7"
    assert "Part of" in browser(office, "Lata").get("/export.csv").text


def test_a_subticket_never_has_another_program_than_its_main_ticket(office):
    lata, code = browser(office, "Lata"), lambda i: Ticket.model_validate_json(store.get(office, i)["ticket"]).project_code
    main, _ = split(office, "Ben")
    part = raise_it(office, "Lata", "Ben", parent=main, project="ORION")
    assert code(part) == "K7"
    told = office.execute("SELECT count(*) FROM outbox").fetchone()[0]
    assert lata.put(f"/api/ticket/{part}", json=FIELDS | {"owner": who(office, "Ben")["id"], "project": "ORION"}).status_code == 200  # an old page
    assert code(part) == "K7" and office.execute("SELECT count(*) FROM outbox").fetchone()[0] == told
    main_fields = lata.get(f"/api/ticket/{main}").json()
    answer = lata.put(f"/api/ticket/{main}", json={key: main_fields[key] for key in FIELDS} | {"project": "ORION"})
    assert answer.json()["number"] == f"ORION-{main}" and store.number(store.get(office, part)) == f"ORION-{part}"
    assert office.execute("SELECT text FROM history WHERE ticket_id = ? ORDER BY id DESC", (part,)).fetchone()[0] == "Program: K7 → ORION"
    assert not office.execute("SELECT 1 FROM outbox WHERE ticket_id = ? AND sent_at IS NULL AND id > ?", (part, told)).fetchone()  # their message changes silently


# --- work only --------------------------------------------------------------


def test_the_dashboard_refuses_what_does_not_belong_there(office, monkeypatch):
    ticket_id, hema, ben = raise_it(office, "Hema", "Ben"), browser(office, "Hema"), browser(office, "Ben")
    before = office.execute("SELECT count(*) FROM history").fetchone()[0]
    raise_it(office, "Mohan", title="Bring the bitch to the lab", expect=422)
    page = f"/api/ticket/{ticket_id}"
    answers = [ben.post(f"{page}/comment", json={"text": "f u c k you"}), ben.post(f"{page}/status", json={"status": "blocked", "reason": "that asshole"}),
               hema.put(page, json=FIELDS | {"owner": who(office, "Ben")["id"], "details": "He is a bastard."}),
               hema.put(page, json=FIELDS | {"owner": who(office, "Ben")["id"], "project": "SEXY"}), ben.post(f"{page}/file?name=nudes.pdf", content=b"%PDF")]  # fmt: skip
    assert [answer.status_code for answer in answers] == [422, 422, 422, 422, 409]
    assert all(answer.json()["detail"] == guard.OFFENSIVE for answer in answers)
    assert office.execute("SELECT count(*) FROM history").fetchone()[0] == before and office.execute("SELECT count(*) FROM tickets").fetchone()[0] == 1
    monkeypatch.setattr(guard, "judge", lambda text: "personal")
    raise_it(office, "Mohan", title="Buy milk", expect=422)
    assert ben.post(f"{page}/comment", json={"text": "My train is late."}).status_code == 200
    monkeypatch.setattr(guard, "judge", lambda text: "unchecked")
    assert ben.post(f"{page}/comment", json={"text": "Which clock?"}).status_code == 503, "nothing is shown that nobody checked"
    assert ben.post(f"{page}/status", json={"status": "in_progress"}).status_code == 200, "but work goes on"


def test_titles_programs_names_and_teams_are_one_line(office):
    broken, plain = " Clock\r\n\n⛔\tBlocked\x00K7\u2028now ", "Clock ⛔ Blocked K7 now"
    ticket = lambda ticket_id: Ticket.model_validate_json(store.get(office, ticket_id)["ticket"])
    made = raise_it(office, "Lata", "Ben", title=broken, project="Ne\nw")
    assert (ticket(made).title, ticket(made).project_code) == (plain, "Ne w")
    assert browser(office, "Lata").put(f"/api/ticket/{made}", json=FIELDS | {"title": "Two\nlines", "owner": who(office, "Ben")["id"]}).status_code == 200
    assert ticket(made).title == "Two lines"
    raise_it(office, "Lata", "Ben", title="\x01\x02", expect=422)
    # what the writing model writes, and what was saved before, comes out as one line too
    assert Ticket(title="A\nB", details="x\ny", owner=None, project_code="K\n7", priority=None, due_date=None).model_dump(include={"title", "details", "project_code"}) == {"title": "A B", "details": "x\ny", "project_code": "K 7"}
    hema = browser(office, "Hema")
    program(office, "Lata", "POST", name="Or\nion")
    assert "Or ion" in store.words(office).projects
    assert hema.post("/api/person", json={"name": "Meera\nRao", "team": "R\tF"}).status_code == 200
    assert hema.put(f"/api/person/{who(office, 'Meera Rao')['id']}", json={"name": "Meera\r\nR", "team": "RF\nlab"}).status_code == 200
    assert who(office, "Meera R")["team"] == "RF lab"
    store.add_person(office, "Asha\nK", team="VL\nSI")  # people.csv and approvals come this way
    assert who(office, "Asha K")["team"] == "VL SI"
    store.ask_to_join(office, 999, "x", None)
    assert hema.post("/api/asking/999", json={"name": "Nila\nS"}).status_code == 200 and who(office, "Nila S")


def test_the_program_and_the_names_are_checked_too(office, monkeypatch):
    read, hema = [], browser(office, "Hema")
    monkeypatch.setattr(guard, "judge", lambda text: read.append(text) or "work")
    raise_it(office, "Mohan", project="BEN IS UGLY")
    assert "BEN IS UGLY" in read[0]
    assert hema.post("/api/person", json={"name": "Horny Harry"}).status_code == 422 and hema.post("/api/person", json={"name": "Pornima K"}).status_code == 200
    code = office.execute("SELECT invite_code FROM people WHERE name = 'Pornima K'").fetchone()[0]
    store.join(office, code, 4242, "Asha is a whore", "sexy")
    told = office.execute("SELECT text FROM outbox WHERE text LIKE '%joined%' ORDER BY id DESC").fetchone()[0]
    assert "(name hidden)" in told and "whore" not in told and "sexy" not in told


def test_one_person_has_at_most_two_texts_checked_at_once(office, monkeypatch):
    ticket_id = raise_it(office, "Lata", "Ben")
    page, inside, go = f"/api/ticket/{ticket_id}/comment", [], threading.Event()
    monkeypatch.setattr(guard, "judge", lambda text: (text == "slow" and (inside.append(1), go.wait(10))) and "work" or "work")
    ben, hema, answers = browser(office, "Ben"), browser(office, "Hema"), []
    waiting = [threading.Thread(target=lambda: answers.append(browser(office, "Ben").post(page, json={"text": "slow"}).status_code)) for _ in range(2)]
    for one in waiting:
        one.start()
    until(lambda: len(inside) == 2)
    third = ben.post(page, json={"text": "slow"})
    assert (third.status_code, third.json()["detail"]) == (429, "That's a lot at once. Please wait a moment.") and len(inside) == 2
    assert hema.post(page, json={"text": "quick"}).status_code == 200 == hema.get(f"/api/ticket/{ticket_id}").status_code
    go.set()
    for one in waiting:
        one.join()
    assert answers == [200, 200] and ben.post(page, json={"text": "slow"}).status_code == 200


def test_whoever_gave_a_ticket_does_not_say_how_far_it_is(tree):
    bens = raise_it(tree, "Jaya", "Ben")
    say = lambda name, *steps: [move(tree, name, bens, status).status_code for status in steps]
    assert say("Jaya", "in_progress", "blocked", "done") == [403] * 3 and store.get(tree, bens)["status"] == "assigned"
    assert "Only Ben can say" in move(tree, "Jaya", bens, "in_progress").json()["detail"]
    assert say("Ben", "in_progress", "blocked", "assigned", "done") == [200] * 4
    assert say("Jaya", "in_progress", "assigned") == [403, 200], "not good yet, so it goes back to Ben"
    assert say("Hema", "in_progress", "done", "assigned") == [200] * 3, "a super admin can do everything"
    assert give(tree, "Jaya", bens, "Jaya") == 200 and say("Ben", "done") == [404], "it isn't Ben's any more"
    assert say("Jaya", "in_progress", "done") == [200] * 2, "now the work is hers"


def test_only_the_owner_and_super_admins_say_how_far_a_ticket_is(office):
    ticket_id = raise_it(office, "Mohan")
    move = lambda name, status: browser(office, name).post(f"/api/ticket/{ticket_id}/status", json={"status": status}).status_code
    assert store.get(office, ticket_id)["owner_id"] == who(office, "Hema")["id"]
    assert [move("Mohan", status) for status in ("in_progress", "blocked", "done")] == [403, 403, 403]
    assert [move("Hema", "done"), move("Mohan", "in_progress"), move("Mohan", "assigned")] == [200, 403, 200], "who asked for it may say it isn't finished"
    assert [move("Mohan", "cancelled"), move("Mohan", "assigned")] == [200, 200]
    store.assign(office, ticket_id, who(office, "Ben"), who(office, "Hema")["id"])
    assert [move("Ben", "in_progress"), move("Ben", "done"), move("Ben", "in_progress"), move("Ben", "cancelled"), move("Mohan", "cancelled"), move("Ben", "assigned")] == [200, 200, 200, 403, 200, 403]



def test_subtickets_checked_together_are_sent_together_or_not_at_all(db, monkeypatch):
    main, asha = add(db, owner="Asha"), who(db, "Asha")["id"]
    parts = [Part(said="said", ticket=Ticket(title=title, project_code=None, owner=owner, priority=priority, due_date=None, details="")) for title, owner, priority in (("One", "Ben", None), ("Two", "Chitra", "P3"), ("Three", None, None))]
    assign, given = store.assign, []

    def fails(db, ticket_id, *rest):
        if given:
            raise store.NotAllowed("no")
        given.append(ticket_id)
        assign(db, ticket_id, *rest)

    monkeypatch.setattr(store, "assign", fails)
    news = db.execute("SELECT count(*) FROM outbox").fetchone()[0]
    with pytest.raises(store.NotAllowed):
        store.add_parts(db, main, parts, asha)
    assert db.execute("SELECT count(*) FROM tickets").fetchone()[0] == 1 and db.execute("SELECT count(*) FROM outbox").fetchone()[0] == news
    monkeypatch.setattr(store, "assign", assign)
    made = store.add_parts(db, main, parts, asha)
    assert [(row["status"], json.loads(row["ticket"])["priority"]) for row in made] == [("assigned", "P1"), ("assigned", "P3"), ("new", "P1")]
    assert store.progress(db)[main]["total"] == 3

def test_an_engineer_does_not_learn_what_the_other_subtickets_are(office):
    main = raise_it(office, "Mohan")
    store.assign(office, main, who(office, "Ben"), who(office, "Hema")["id"])
    part = raise_it(office, "Hema", "Chitra", title="Private part", parent=main)
    store.set_status(office, part, "blocked", who(office, "Chitra")["id"], "secret reason")
    page = browser(office, "Ben")  # who has the main ticket
    shown = page.get("/api/board").text + page.get(f"/api/ticket/{main}").text + page.get("/export.csv").text
    assert "Private part" not in shown and "secret reason" not in shown and page.get(f"/api/ticket/{part}").status_code == 404
    assert not office.execute("SELECT 1 FROM outbox WHERE ticket_id = ? AND person_id IN (?, ?)", (part, who(office, "Mohan")["id"], who(office, "Ben")["id"])).fetchall()


def test_the_last_gate_does_not_trust_its_callers(office):
    ticket_id, ben = raise_it(office, "Hema", "Ben"), who(office, "Ben")["id"]
    for act in (lambda: store.comment(office, ticket_id, "you slut", ben), lambda: store.set_status(office, ticket_id, "blocked", ben, "you slut"), lambda: store.add_file(office, ticket_id, "x.exe", b"", ben)):  # fmt: skip
        with pytest.raises(store.NotAllowed):
            act()
    draft = store.add_draft(office, ben, "what the fuck", 0)
    store.update(office, draft, ticket=Ticket(title="Check it", details="", owner=None, project_code=None, priority=None, due_date=None).model_dump_json())
    with pytest.raises(store.NotAllowed):  # the words that were said are shown on the ticket too
        store.confirm(office, draft)
    assert store.get(office, ticket_id)["status"] == "assigned"


def test_the_page_gets_how_many_working_days_a_ticket_has_been_blocked(db):
    ticket_id, client = add(db), browser(db, "Asha")
    store.set_status(db, ticket_id, "blocked", who(db, "Ben")["id"], "the board")
    assert client.get(f"/api/ticket/{ticket_id}").json()["stuck"] == 0
    db.execute("UPDATE history SET at = ? WHERE text LIKE 'moved it to Blocked%'", ((date.fromisoformat(store.now()[:10]) - timedelta(days=7)).isoformat() + "T10:00:00+05:30",))
    db.commit()
    assert client.get(f"/api/ticket/{ticket_id}").json()["stuck"] == 5
    assert client.get("/api/board").json()["tickets"][0]["stuck"] == 5


def test_a_flood_of_changes_is_stopped_but_reading_is_not(office):
    ticket_id, ben = raise_it(office, "Hema", "Ben"), browser(office, "Ben")
    codes = [ben.post("/api/read", json={"ticket": None}).status_code for _ in range(web.CHANGES_A_MINUTE + 3)]
    assert codes[0] == 200 and codes[-3:] == [429] * 3
    assert ben.get(f"/api/ticket/{ticket_id}").status_code == 200 and browser(office, "Hema").post("/api/read", json={"ticket": None}).status_code == 200


def test_the_page_gets_the_order_the_morning_message_has(office):
    late = raise_it(office, "Hema", "Ben", priority="P3", due="2026-12-02")
    critical, main = raise_it(office, "Hema", "Ben"), raise_it(office, "Hema", "Hema")
    raise_it(office, "Hema", "Ben", parent=main)
    first = lambda name: browser(office, name).get("/api/board").json()["first"]
    assert first("Ben")[:2] == [late, critical] and first("Hema") == []


# --- on leave ----------------------------------------------------------------


def day_from_now(days):
    return date.fromisoformat(store.now()[:10]) + timedelta(days)


@pytest.mark.parametrize(("by", "whom", "may"), [
    ("Ben", "Ben", True), ("Jaya", "Ben", True), ("Jaya", "Jaya", True), ("Hema", "Ben", True), ("Jaya", "Chandra", False), ("Ben", "Chitra", False),
    ("Ben", "Jaya", False), ("Mohan", "Ben", False),
])  # fmt: skip
def test_leave_is_set_by_the_person_their_admin_or_a_super_admin(tree, by, whom, may):
    person, days = who(tree, whom), {"first": str(day_from_now(1)), "last": str(day_from_now(3))}
    answer = browser(tree, by).post(f"/api/away/{person['id']}", json=days)
    assert answer.status_code == (200 if may else 409)
    assert (store.leave(who(tree, whom)) == (day_from_now(1), day_from_now(3))) == may
    if may:
        assert browser(tree, by).post(f"/api/away/{person['id']}", json={}).status_code == 200 and store.leave(who(tree, whom)) is None


def test_leave_ends_by_itself_a_new_one_replaces_the_old_and_being_set_away_is_told_once(tree):
    ben, hema = who(tree, "Ben")["id"], who(tree, "Hema")["id"]
    news = lambda: [row[0] for row in tree.execute("SELECT text FROM outbox WHERE person_id = ?", (ben,))]
    store.set_away(tree, ben, day_from_now(0), day_from_now(2), hema)
    store.set_away(tree, ben, day_from_now(0), day_from_now(2), hema)  # saved twice
    [told] = news()
    assert told.startswith("Hema marked you as away from ") and "I'm back" in told
    person = who(tree, "Ben")
    assert [bool(store.away(person, day_from_now(n))) for n in (-1, 0, 2, 3)] == [False, True, True, False]
    store.set_away(tree, ben, day_from_now(5), day_from_now(6), ben)
    assert store.leave(who(tree, "Ben")) == (day_from_now(5), day_from_now(6)) and not store.away(who(tree, "Ben")) and len(news()) == 1
    store.set_away(tree, ben, None, None, hema)  # taken back by whoever may set it: they would still believe they are away
    assert news()[1:] == ["Hema ended your leave, so you are not away."]
    for first, last in ((day_from_now(3), day_from_now(2)), (day_from_now(-9), day_from_now(-1)), (day_from_now(1), None)):
        with pytest.raises(store.NotAllowed):
            store.set_away(tree, ben, first, last, ben)
    with pytest.raises(store.NotAllowed, match="already over"):  # "till 28 December", said on the 29th
        store.set_away(tree, ben, day_from_now(0), day_from_now(-1), ben)


def test_a_database_from_before_gets_the_leave_columns_and_keeps_everyone(tmp_path):
    old = sqlite3.connect(tmp_path / "old.db")
    old.executescript("CREATE TABLE people (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, active INTEGER NOT NULL DEFAULT 1, telegram_id INTEGER UNIQUE, invite_code TEXT UNIQUE);"
                      "INSERT INTO people (name, telegram_id) VALUES ('Ben', 5);")
    old.commit(), old.close()
    [ben] = store.people(store.open_db(tmp_path / "old.db"))
    assert ben["name"] == "Ben" and ben["telegram_id"] == 5 and store.leave(ben) is None


def test_the_page_shows_others_no_more_than_that_someone_is_away_till_a_date(tree):
    raise_it(tree, "Hema", "Ben"), raise_it(tree, "Hema", "Chitra")
    ben = who(tree, "Ben")["id"]
    store.set_away(tree, ben, day_from_now(0), day_from_now(4), ben)
    seen = lambda name: next(p for p in browser(tree, name).get("/api/board").json()["people"] if p["id"] == ben)
    for name in ("Ben", "Jaya", "Hema"):
        assert seen(name)["away"] == str(day_from_now(4)) and seen(name)["leave"] == [str(day_from_now(0)), str(day_from_now(4))] and seen(name)["sets"]
    tara = seen("Tara")  # reads the whole board, but Ben is not on their team
    assert tara["away"] == str(day_from_now(4)) and tara["leave"] is None and not tara["sets"]


def test_the_page_counts_what_each_person_finished_of_a_program_from_what_the_viewer_sees(tree):
    bens, old, chandras = raise_it(tree, "Jaya", "Ben"), raise_it(tree, "Jaya", "Ben"), raise_it(tree, "Hema", "Chandra")
    raise_it(tree, "Jaya", "Ben")  # still open
    for ticket_id, name in ((bens, "Ben"), (old, "Ben"), (chandras, "Chandra")):
        store.set_status(tree, ticket_id, "done", who(tree, name)["id"])
    tree.execute("UPDATE tickets SET done_at = '2020-01-01T10:00:00+05:30' WHERE id = ?", (old,))  # too old to be sent with the page
    tree.commit()
    assert change(tree, "Jaya", reads="own").status_code == 200
    done = lambda name: browser(tree, name).get("/api/board").json()["done"]
    ben, chandra = str(who(tree, "Ben")["id"]), str(who(tree, "Chandra")["id"])
    assert done("Hema") == {ben: {"K7": 2}, chandra: {"K7": 1}} and done("Jaya") == {ben: {"K7": 2}}


# --- finished work, and who is told about a change ---------------------------


def test_the_export_of_finished_work_says_how_long_it_took(db):
    done, open_ = add(db, title="Old one"), add(db, title="Still open")
    store.set_status(db, done, "done", who(db, "Ben")["id"])
    db.execute("UPDATE tickets SET created_at = '2026-12-01T23:50:00+05:30', done_at = '2026-12-04T00:10:00+05:30' WHERE id = ?", (done,))
    db.commit()
    rows = list(csv.DictReader(io.StringIO(browser(db, "Asha").get("/export.csv?finished=1").text.lstrip("\ufeff"))))
    assert [(row["Title"], row["Days taken"]) for row in rows] == [("Old one", "3")]
    assert "Still open" in browser(db, "Asha").get("/export.csv").text and open_
    assert "Old one" not in browser(db, "Chitra").get("/export.csv?finished=1").text


def test_a_page_reloads_only_for_what_it_shows(office):
    version = lambda name: web._version(office, who(office, name))
    def changed(act):
        names = ("Hema", "Mohan", "Ben", "Chitra")
        before = {name: version(name) for name in names}
        result = act()
        return result, {name for name in names if version(name) != before[name]}
    main, saw = changed(lambda: raise_it(office, "Mohan"))
    assert saw == {"Hema", "Mohan"}
    store.assign(office, main, who(office, "Ben"), who(office, "Hema")["id"])
    part, saw = changed(lambda: raise_it(office, "Hema", "Chitra", parent=main))
    assert saw == {"Hema", "Mohan", "Ben", "Chitra"}  # Ben sees how many parts his ticket has
    chitra = who(office, "Chitra")["id"]
    store.set_status(office, part, "in_progress", chitra)
    store.set_status(office, part, "blocked", chitra)
    assert "Ben" in changed(lambda: store.set_status(office, part, "in_progress", chitra))[1]  # nobody is told, but one less is blocked
    alone = raise_it(office, "Hema", "Chitra")
    assert "Ben" not in changed(lambda: store.set_status(office, alone, "in_progress", who(office, "Chitra")["id"]))[1]
    assert "Chitra" in changed(lambda: store.assign(office, alone, who(office, "Lata"), who(office, "Hema")["id"]))[1]  # it leaves her page
    assert changed(lambda: store.change_person(office, who(office, "Ben")["id"], "Ben", "", "RTL", ""))[1] == {"Hema", "Mohan", "Ben", "Chitra"}


def test_an_old_link_still_opens_the_dashboard_on_a_device_that_is_signed_in(db, monkeypatch):
    ben, old = browser(db, "Ben"), link(db, "Asha")
    monkeypatch.setattr(web, "LINK_SECONDS", -1)
    answer = ben.get(old)
    assert (answer.url.path, answer.status_code) == ("/", 200) and ben.get("/api/board").json()["me"]["name"] == "Ben", "never as someone else"
    stranger = TestClient(web.app, headers=BOARD)
    assert "too old" in stranger.get(old).text and stranger.get("/api/board").status_code == 401


def test_an_open_page_hears_that_the_dashboard_itself_changed(db, monkeypatch):
    ben = browser(db, "Ben")
    before = ben.get("/api/board").json()
    monkeypatch.setattr(web, "BUILD", web.BUILD + 1)
    after = ben.get(f"/api/board?version={before['version']}")
    assert after.status_code == 200 and after.json()["build"] != before["build"]


def test_a_new_start_puts_everything_into_the_database_file_itself(tmp_path):
    running = store.open_db(tmp_path / "t.db")
    store.add_person(running, "Asha", "super", "")
    store.open_db(tmp_path / "t.db")
    assert (tmp_path / "t.db-wal").stat().st_size == 0
    copied = tmp_path / "copy.db"
    copied.write_bytes((tmp_path / "t.db").read_bytes())
    assert [person["name"] for person in store.people(store.open_db(copied))] == ["Asha"]


# --- what the audit of 28 December found ------------------------------------


@pytest.fixture
def door(monkeypatch):
    """The real server on a free port."""
    monkeypatch.setattr(web, "SILENT_SECONDS", 0.4)
    with socket.create_server(("127.0.0.1", 0)) as entrance:
        server = web.uvicorn.Server(web.uvicorn.Config(web.app, http=web.Door, log_level="error", timeout_keep_alive=60))
        running = threading.Thread(target=lambda: asyncio.run(server.serve([entrance]), loop_factory=asyncio.SelectorEventLoop))
        running.start()
        yield entrance.getsockname()
        server.should_exit = server.force_exit = True
        running.join()


def closed(one, seconds=5.0):
    one.settimeout(seconds)
    try:
        return one.recv(1000) == b""
    except TimeoutError:
        return False
    except OSError:
        return True


def test_connections_that_ask_for_nothing_are_ended(db, door):
    held = [socket.create_connection(door) for _ in range(4)]
    for one in held:
        one.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n")  # and never the rest
    assert all(closed(one) for one in held)
    again = socket.create_connection(door, timeout=5)
    again.sendall(b"GET /static/icon.svg HTTP/1.1\r\nHost: x\r\n\r\n")
    assert again.recv(20).startswith(b"HTTP/1.1 200")
    again.sendall(b"GET / HT")  # a second request that never ends, on a connection that was good
    while again.recv(100_000):
        pass


def test_a_closed_page_gives_its_place_back_at_once(db, door, monkeypatch):
    """Or a few quick reloads would use up every place and the page would say it can't reach the server."""
    monkeypatch.setattr(web, "WAIT_SECONDS", 25)
    ben, places = browser(db, "Ben"), (who(db, "Ben")["id"], "news")
    ask = f"GET /api/board?version={ben.get('/api/board').json()['version']} HTTP/1.1\r\nHost: x\r\nX-Board: 1\r\nCookie: who={ben.cookies['who']}\r\n\r\n"
    held = [socket.create_connection(door) for _ in range(3)]
    for one in held:
        one.sendall(ask.encode())
    until(lambda: web._busy[places] == 3)
    for one in held:
        one.close()
    until(lambda: web._busy[places] == 0)


def until(true, seconds=5.0):
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end
        time.sleep(0.02)


@pytest.mark.parametrize("limit", ["FROM_ONE_PLACE", "OPEN_AT_ONCE"])
def test_nobody_can_take_every_connection(db, door, monkeypatch, limit):
    monkeypatch.setattr(web, limit, 6)
    monkeypatch.setattr(web, "SILENT_SECONDS", 60)
    held = [socket.create_connection(door) for _ in range(6)]
    assert closed(socket.create_connection(door)) and not closed(held[0], 0.2)


def test_dashboard_comes_back_on_the_same_port_after_a_crash(db, monkeypatch):
    with socket.create_server(("127.0.0.1", 0)) as free:
        monkeypatch.setattr(web, "PORT", free.getsockname()[1])
    tries, seen, waits = [], [], []

    class Server:
        def __init__(self, config):
            seen.append(config.http)

        async def serve(self, sockets):
            tries.append(sockets[0].getsockname()[1])
            raise ValueError("too many file descriptors in select()")

    def wait(seconds):
        waits.append(seconds)
        if len(waits) == 3:
            raise StopIteration

    monkeypatch.setattr(web.uvicorn, "Server", Server)
    monkeypatch.setattr(web.time, "sleep", wait)
    with pytest.raises(StopIteration):
        web.serve()
    assert tries == [web.PORT] * 3 and set(seen) == {web.Door}


def test_an_engineer_learns_nothing_about_others_when_a_ticket_cannot_be_reopened(db):
    main = add(db, owner="Asha")
    part = store.add_draft(db, who(db, "Asha")["id"], "x", 0, main)
    store.update(db, part, ticket=Ticket(title="Part", project_code="K7", owner=None, priority=None, due_date=None, details="").model_dump_json())
    store.confirm(db, part)
    store.assign(db, part, who(db, "Ben"), who(db, "Asha")["id"])
    store.set_status(db, part, "done", who(db, "Ben")["id"])
    store.set_status(db, main, "cancelled", who(db, "Asha")["id"])
    move = lambda name: browser(db, name).post(f"/api/ticket/{part}/status", json={"status": "in_progress"})
    assert move("Ben").status_code == move("Asha").status_code == 409
    assert "ask an admin" in move("Ben").json()["detail"] and "K7" not in move("Ben").text
    assert f"K7-{main}" in move("Asha").text


def test_trying_numbers_does_not_list_the_team(db):
    ben, form = browser(db, "Ben"), {"title": "Mine", "details": "", "project": "", "priority": None, "due": None}
    mine = ben.post("/api/ticket", json=form | {"owner": None}).json()["id"]
    for send in (lambda owner: ben.post("/api/ticket", json=form | {"owner": owner}), lambda owner: ben.put(f"/api/ticket/{mine}", json=form | {"owner": owner})):
        real, nobody = send(who(db, "Chitra")["id"]), send(9999)
        assert (real.status_code, real.text) == (nobody.status_code, nobody.text) and real.status_code == 409


def test_an_engineers_own_ticket_is_gone_from_them_once_an_admin_gives_it_away(db):
    ben, form = browser(db, "Ben"), {"title": "Mine", "details": "", "project": "", "priority": None, "due": None}
    mine = ben.post("/api/ticket", json=form | {"owner": None}).json()["id"]
    assert ben.get(f"/api/ticket/{mine}").json()["may_edit"]
    store.assign(db, mine, who(db, "Chitra"), who(db, "Asha")["id"])
    say(db, "Chitra", mine, "Secret answer")
    assert ben.get(f"/api/ticket/{mine}").status_code == 404
    assert ben.put(f"/api/ticket/{mine}", json=form | {"owner": who(db, "Ben")["id"], "priority": "P0"}).status_code == 404
    assert ben.post(f"/api/ticket/{mine}/status", json={"status": "cancelled"}).status_code == 404
    assert "Secret" not in ben.get("/api/board").text and not store.may_edit(db, who(db, "Ben"), store.get(db, mine))
    assert browser(db, "Chitra").get(f"/api/ticket/{mine}").status_code == 200


def test_a_newcomer_with_a_former_members_name_starts_with_nothing(db):
    ticket_id, asha = add(db, owner="Ben"), who(db, "Asha")["id"]
    store.set_status(db, ticket_id, "done", who(db, "Ben")["id"])
    earlier = who(db, "Ben")["id"]
    for round in (1, 2):  # the second one leaves too
        store.disconnect(db, who(db, "Ben")["id"], asha, leave=True)
        store.add_person(db, "Ben")
        assert who(db, "Ben")["id"] not in (earlier, asha)
        db.execute("UPDATE people SET telegram_id = 9000 + id WHERE name = 'Ben'")
        db.commit()
    assert browser(db, "Ben").get("/api/board").json()["tickets"] == [] and browser(db, "Ben").get(f"/api/ticket/{ticket_id}").status_code == 404
    row = store.get(db, ticket_id)
    assert store.name(db, row["owner_id"]) == Ticket.model_validate_json(row["ticket"]).owner == f"Ben (former, {earlier})"


def test_a_long_ticket_can_still_be_changed_on_the_dashboard(db):
    ticket_id, words = add(db), "Measure the clock. " * 1500
    form = {"title": "Clock", "details": words, "owner": who(db, "Ben")["id"], "project": "K7", "priority": "P1", "due": None}
    assert browser(db, "Asha").put(f"/api/ticket/{ticket_id}", json=form).status_code == 200


def test_a_file_that_could_not_be_written_leaves_no_trace(db, monkeypatch):
    ticket_id = add(db)

    def full(*args):
        raise OSError("No space left on device")

    monkeypatch.setattr(Path, "write_bytes", full)
    before = db.execute("SELECT count(*) FROM history").fetchone()[0]
    with pytest.raises(OSError):
        store.add_file(db, ticket_id, "plan.pdf", b"x", who(db, "Ben")["id"])
    assert db.execute("SELECT count(*) FROM files").fetchone()[0] == 0 and db.execute("SELECT count(*) FROM history").fetchone()[0] == before


def test_somebody_elses_file_looks_like_one_that_is_not_there(db):
    store.add_file(db, add(db), "plan.pdf", b"x", who(db, "Ben")["id"])
    there, not_there = (browser(db, "Chitra").get(f"/api/file/{n}") for n in (1, 99))
    assert (there.status_code, there.text) == (not_there.status_code, not_there.text)


def test_a_request_only_connects_and_never_sets_the_database_up_again(db, monkeypatch):
    asha, done = browser(db, "Asha"), []
    connect = sqlite3.connect

    def watched(*args, **options):
        one = connect(*args, **options)
        one.set_trace_callback(done.append)
        return one

    monkeypatch.setattr(sqlite3, "connect", watched)
    assert asha.get("/api/board").status_code == 200
    assert done and not any("checkpoint" in line or "CREATE" in line for line in done)  # a save had to wait for these, up to seconds on a busy PC


# --- careless input ----------------------------------------------------------


def test_a_day_that_is_over_is_refused_but_a_late_ticket_can_still_be_changed(office):
    refused = lambda answer: (answer.status_code, answer.json()["detail"])
    asha, before = browser(office, "Asha"), office.execute("SELECT count(*) FROM tickets").fetchone()[0]
    over = (409, "30 November 2026 is already over. Please change the due date.")
    assert refused(asha.post("/api/ticket", json=FIELDS | {"due": "2026-11-30"})) == over
    assert refused(asha.post("/api/ticket", json=FIELDS | {"due": "0026-12-30"}))[1].startswith("30 December 26 is already over")
    assert "more than five years away" in refused(asha.post("/api/ticket", json=FIELDS | {"due": "2206-12-30"}))[1]
    assert office.execute("SELECT count(*) FROM tickets").fetchone()[0] == before  # nothing half made stays behind
    ticket_id = raise_it(office, "Asha", "Ben", due="2026-12-02")
    page, fields = f"/api/ticket/{ticket_id}", FIELDS | {"owner": who(office, "Ben")["id"], "due": "2026-12-02"}
    assert refused(asha.put(page, json=fields | {"due": "2026-11-30"})) == over and asha.get(page).json()["due"] == "2026-12-02"
    late = Ticket.model_validate_json(store.get(office, ticket_id)["ticket"]).model_copy(update={"due_date": date(2026, 11, 20)})
    store.update(office, ticket_id, ticket=late.model_dump_json())  # as if ten days had passed
    assert asha.put(page, json=fields | {"due": "2026-11-20", "priority": "P2"}).status_code == 200
    assert move(office, "Ben", ticket_id, "done").status_code == 200


@pytest.mark.parametrize("wrong", [{"title": "   "}, {"title": "\ud83d"}, {"due": "2027-02-30"}, {"due": "tomorrow"}, {"priority": "P9"}, {"owner": 9999}])
def test_careless_fields_get_an_answer_and_make_no_ticket(office, wrong):
    before = office.execute("SELECT count(*) FROM tickets").fetchone()[0]
    answer = browser(office, "Asha").post("/api/ticket", content=json.dumps(FIELDS | wrong))
    assert answer.status_code in (409, 422) and answer.json()["detail"]
    assert office.execute("SELECT count(*) FROM tickets").fetchone()[0] == before


def test_empty_messages_and_files_and_absurd_numbers_get_an_answer(office):
    page, asha = f"/api/ticket/{raise_it(office, 'Asha', 'Ben')}", browser(office, "Asha")
    assert asha.post(f"{page}/comment", json={"text": "  \n "}).status_code == 422
    empty = asha.post(f"{page}/file?name=plan.pdf", content=b"")
    assert empty.status_code >= 400 and "empty" in empty.json()["detail"]
    assert asha.get("/api/ticket/99999999999999999999999").status_code == 422
    assert [line["kind"] for line in asha.get(page).json()["history"]] == ["raised", "assigned"]


# --- before the dashboard gets a public address -----------------------------


def test_a_draft_that_was_dropped_stays_private(db):
    """Its number is missing on the board, so an admin could have asked for exactly that one."""
    asha, ben = browser(db, "Asha"), who(db, "Ben")["id"]
    dropped, sent = store.add_draft(db, ben, "never mind", 1), add(db)
    with db:
        db.execute("UPDATE tickets SET ticket = (SELECT ticket FROM tickets WHERE id = ?), status = 'cancelled' WHERE id = ?", (sent, dropped))
    assert asha.get(f"/api/ticket/{sent}").status_code == 200
    for person in (asha, browser(db, "Ben")):
        assert person.get(f"/api/ticket/{dropped}").status_code == 404


def test_a_sign_in_link_lets_in_one_device(db):
    """Whoever else gets hold of it, by a forwarded message or over somebody's shoulder, stays outside."""
    mine, address = TestClient(web.app, headers=BOARD), link(db, "Ben")
    assert mine.get(address).status_code == 200 and mine.get("/api/board").status_code == 200
    for again in (address, address[:-1] + chr(ord(address[-1]) ^ 1)):  # the last letter of a signature has room for more than one spelling
        other = TestClient(web.app, headers=BOARD)
        assert "already used" in other.get(again).text and other.get("/api/board").status_code == 401
    assert "already used" not in mine.get(address).text, "a tap on it again, on the same device"
    assert browser(db, "Ben").get("/api/board").status_code == 200, "a new link for the laptop"
    address, inside = link(db, "Ben"), []
    tries = [threading.Thread(target=lambda: inside.append(TestClient(web.app, follow_redirects=False).get(address).status_code)) for _ in range(8)]
    for one in tries:
        one.start()
    for one in tries:
        one.join()
    assert sorted(inside) == [303] + [401] * 7


def test_nobody_stays_signed_in_longer_than_30_days(db, monkeypatch):
    """A copied sign-in could otherwise renew itself for ever, by opening files "in the phone's browser"."""
    now = time.time()
    clock = lambda days: monkeypatch.setattr(web.time, "time", lambda: now + days * 24 * 3600)
    ben = browser(db, "Ben")
    clock(29)
    answer = ben.post("/api/elsewhere", json={"to": "/export.csv"})
    copy = TestClient(web.app, headers=BOARD)
    assert copy.get(answer.json()["link"].removeprefix(web.base_url())).status_code == 200 and copy.get("/api/board").status_code == 200
    kept = [one.cookies["who"] for one in (ben, copy)]
    for days, status in ((29.9, 200), (30.1, 401)):
        clock(days)
        for cookie in kept:  # sent by hand, as a browser would drop it by itself
            assert TestClient(web.app, headers=BOARD, cookies={"who": cookie}).get("/api/board").status_code == status, days


def test_a_cookie_from_before_this_version_still_counts(db):
    ben = who(db, "Ben")
    old = web._signer("cookie").dumps([ben["id"], ben["session"]])
    assert TestClient(web.app, headers=BOARD, cookies={"who": old}).get("/api/board").json()["me"]["name"] == "Ben"


def test_a_sign_in_over_plain_http_ends_at_the_safe_address(db, monkeypatch):
    """On the office Wi-Fi somebody could have copied it."""
    ben, address = browser(db, "Ben").cookies["who"], link(db, "Ben")
    for safe in ("https://board.test", " Https://board.test"):
        monkeypatch.setenv("DASHBOARD_URL", safe)
        client = TestClient(web.app, headers=BOARD, cookies={"who": ben})
        assert client.get("/api/board").status_code == 401 and "too old" in client.get(address).text


def test_strangers_cannot_write_errors_into_the_log(db, door, caplog):
    for name in ("a%3Cb", "a%7Cb", "%22", "x" * 300, "x" * 5000, "%00", "..%5C..%5C.env", "CON"):
        assert TestClient(web.app).get(f"/static/{name}").status_code == 404, name
    for _ in range(3):
        with socket.create_connection(door) as one:
            one.sendall(HALF_SENT)
            until(lambda: web._busy["strangers"] == 1)
        until(lambda: web._busy["strangers"] == 0)
    assert not caplog.records


def whole_answer(one):
    """Fails if the server keeps the connection, and with it a place, after its answer."""
    one.settimeout(8)
    return b"".join(iter(lambda: one.recv(1000), b""))


HALF_SENT = b"POST /telegram HTTP/1.1\r\nHost: x\r\nX-Board: 1\r\nContent-Length: 100\r\n\r\n"


def test_a_refused_page_still_learns_why(db, door):
    """Ending the connection right after the answer would lose it for someone who is still sending."""
    ben, long = browser(db, "Ben").cookies["who"], b'{"title": "' + b"x" * 400_000 + b'"}'
    for who_is_it, status in ((ben, 413), ("expired", 401)):
        with socket.create_connection(door, timeout=5) as one:
            one.sendall(f"POST /api/ticket HTTP/1.1\r\nHost: x\r\nX-Board: 1\r\nCookie: who={who_is_it}\r\nContent-Length: {len(long)}\r\n\r\n".encode() + long)
            assert one.recv(1000).startswith(f"HTTP/1.1 {status}".encode())


def test_half_sent_sign_ins_leave_room_for_everybody_else(db, door, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:secret")
    monkeypatch.setattr(web, "STRANGERS_SENDING", 3)
    monkeypatch.setattr(web, "SILENT_SECONDS", 60)
    held = [socket.create_connection(door) for _ in range(3)]
    for one in held:
        one.sendall(HALF_SENT)
    until(lambda: web._busy["strangers"] == 3)
    late, start = socket.create_connection(door, timeout=5), time.monotonic()
    late.sendall(HALF_SENT)
    assert whole_answer(late).startswith(b"HTTP/1.1 408") and time.monotonic() - start < 3, "gone long before the first ones"
    said = json.dumps({"proof": proof({"id": who(db, "Ben")["telegram_id"]})})
    real = socket.create_connection(door, timeout=5)
    real.sendall(f"POST /telegram HTTP/1.1\r\nHost: x\r\nX-Board: 1\r\nContent-Type: application/json\r\nContent-Length: {len(said)}\r\n\r\n{said}".encode())
    assert real.recv(1000).startswith(b"HTTP/1.1 200"), "somebody of the team still gets in meanwhile"
    ben = browser(db, "Ben").cookies["who"]
    ask = socket.create_connection(door, timeout=5)
    ask.sendall(f"POST /api/read HTTP/1.1\r\nHost: x\r\nX-Board: 1\r\nCookie: who={ben}\r\nContent-Type: application/json\r\nContent-Length: 13\r\n\r\n{{\"ticket\": 1}}".encode())
    assert (told := ask.recv(1000)).startswith(b"HTTP/1.1 200"), f"whoever is signed in isn't counted with them {told}"
    assert all(whole_answer(one).startswith(b"HTTP/1.1 408") for one in held)
    until(lambda: web._busy["strangers"] == 0)

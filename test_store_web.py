"""People, roles, name matching and what the dashboard lets each person see and do."""

import sqlite3
from datetime import date

import pytest
from fastapi.testclient import TestClient

import store
import web
from ticket import Ticket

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
    monkeypatch.delenv("DASHBOARD_URL", raising=False)
    monkeypatch.setattr(store.open_db, "__defaults__", (tmp_path / "tickets.db",))
    db = store.open_db()
    people_file(db, tmp_path, "Asha,admin", "Ben,", "Chitra,", "Chandra,")
    db.execute("UPDATE people SET telegram_id = id * 100, invite_code = NULL")
    db.commit()
    return db


def people_file(db, folder, *lines):
    file = folder / "people.csv"
    file.write_text("\n".join(["name,role", *lines]), encoding="utf-8-sig")
    store.import_people(db, file)


def who(db, name):
    return db.execute("SELECT * FROM people WHERE name = ?", (name,)).fetchone()


def link(db, name, ticket_id=None):
    return web.login_link(who(db, name), ticket_id).removeprefix(web.base_url())


def browser(db, name):
    client = TestClient(web.app, headers=BOARD)
    client.get(link(db, name))
    return client


def add(db, by="Asha", owner="Ben", title="Fix clock"):
    ticket = Ticket(title=title, project_code="K7", owner=None, priority="P1", due_date=None, details="Details.")
    ticket_id = store.add_draft(db, who(db, by)["id"], "what was said", 1)
    store.update(db, ticket_id, ticket=ticket.model_dump_json())
    store.confirm(db, ticket_id)
    if owner:
        store.assign(db, ticket_id, who(db, owner), who(db, by)["id"])
    return ticket_id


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
    people_file(db, tmp_path, "Asha,admin", "Ben,")
    assert [(p["name"], p["telegram_id"], p["role"]) for p in store.people(db)] == [("Asha", 100, "admin"), ("Ben", 200, "")]
    assert (store.get(db, 1)["status"], store.get(db, 1)["source"]) == ("assigned", "said")
    store.open_db(tmp_path / "old.db")  # a second start changes nothing


def test_daily_backup_holds_the_tickets_and_old_ones_go(db, tmp_path):
    add(db)
    folder = tmp_path / "backups"
    folder.mkdir()
    for day in range(1, 21):
        (folder / f"tickets-2020-01-{day:02}.db").touch()
    store.back_up(db)
    store.back_up(db)
    files = sorted(folder.iterdir())
    assert len(files) == 14 and sqlite3.connect(files[-1]).execute("SELECT count(*) FROM tickets").fetchone()[0] == 1


def test_people_file_adds_new_names_but_never_overrides_the_team_page(db, tmp_path):
    people_file(db, tmp_path, "Asha,", "Ben,admin", "Esha,")
    assert (who(db, "Asha")["role"], who(db, "Ben")["role"], who(db, "Esha")["role"]) == ("admin", "", "")
    assert who(db, "Esha")["invite_code"] and who(db, "Chandra")["active"]
    store.change_person(db, who(db, "Ben")["id"], "Benjamin", "", "", "")
    people_file(db, tmp_path, "Asha,", "Ben,", "Esha,")
    assert who(db, "Ben") is None  # renamed, so the old name must not come back as a second person


def test_there_is_always_one_admin_who_can_sign_in(db):
    asha, ben = who(db, "Asha")["id"], who(db, "Ben")["id"]
    store.add_person(db, "Esha", "admin")  # hasn't joined, so doesn't count
    for attempt in (
        lambda: store.change_person(db, asha, "Asha", "", "", ""),
        lambda: store.disconnect(db, asha, ben),
        lambda: store.disconnect(db, asha, ben, leave=True),
    ):
        with pytest.raises(store.NotAllowed, match="only admin"):
            attempt()
    store.change_person(db, ben, "Ben", "admin", "", "")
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


def test_link_from_a_ticket_opens_that_ticket(db):
    assert TestClient(web.app, follow_redirects=False).get(link(db, "Ben", 7)).headers["location"] == "/?ticket=7"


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


def test_huge_request_from_a_stranger_is_cut_off(db):
    big = (b"x" * 10_000 for _ in range(20))
    assert TestClient(web.app, headers=BOARD).post("/api/ticket", content=big).status_code == 413
    for path in ("/api/asking/file", "/api/person/x/file"):  # only real uploads may be larger
        assert TestClient(web.app, headers=BOARD).post(path, content=b"[" * 100_000).status_code == 413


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
        ("POST", f"/api/ticket/{other}/file?name=a", None),
    ):  # fmt: skip
        assert ben.request(method, path, json=body).status_code == 404, path
    for method, path, body in (
        ("POST", "/api/ticket", fields), ("GET", "/api/team", None), ("POST", "/api/person", {"name": "Friend", "role": "admin"}),
        ("PUT", f"/api/person/{who(db, 'Ben')['id']}", {"name": "Ben", "role": "admin"}), ("POST", "/api/asking/5", {"name": "Friend"}),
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
    store.change_person(db, who(db, "Ben")["id"], "Ben", "admin", "", "")
    store.change_person(db, who(db, "Asha")["id"], "Asha", "", "", "")
    assert asha.get("/api/board").json()["tickets"] == [] and asha.get("/api/team").status_code == 403


def test_drafts_are_never_shown(db):
    store.add_draft(db, who(db, "Asha")["id"], "half said", 1)
    assert browser(db, "Asha").get("/api/board").json()["tickets"] == []


def test_cancelled_ticket_without_an_owner_can_still_be_reopened(db):
    ticket_id = add(db, owner=None)
    store.set_status(db, ticket_id, "cancelled", who(db, "Asha")["id"])
    assert [t["id"] for t in browser(db, "Asha").get("/api/board").json()["tickets"]] == [ticket_id]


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
    monkeypatch.setattr(web, "KEEP_FREE", 10**18)
    assert browser(db, "Ben").post(f"/api/ticket/{ticket_id}/file?name=a.txt", content=b"x").status_code == 507


def test_comment_reaches_the_other_person_only(db):
    ticket_id = add(db)
    browser(db, "Ben").post(f"/api/ticket/{ticket_id}/comment", json={"text": "Which clock?"})
    assert lines(db, "Asha") == ["Ben: Which clock?"]
    assert lines(db, "Ben") == ["Asha assigned it to you"] and messages(db, "Chitra") == []


def test_file_comes_back_unchanged_and_web_pages_are_only_downloaded(db):
    ticket_id, ben = add(db), browser(db, "Ben")
    ben.post(f"/api/ticket/{ticket_id}/file?name=../../evil.html", content=b"<script>1</script>")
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
        (first, "Clock", "Asha: Which clock?"), (second, "Board", "Asha assigned it to you")]  # fmt: skip
    store.set_status(db, second, "done", who(db, "Ben")["id"])
    store.add_file(db, first, "plan.pdf", b"x", who(db, "Ben")["id"])
    assert lines(db, "Asha") == ["Ben added plan.pdf", "Ben finished this"]


def test_reading_a_ticket_clears_it_for_that_person_only_and_looking_up_does_not(db):
    first, second = add(db, by="Chitra"), add(db, by="Chitra")
    say(db, "Asha", first, "When?")
    ben = browser(db, "Ben")
    ben.get(f"/api/ticket/{first}")
    assert len(lines(db, "Ben")) == 2
    assert ben.post("/api/read", json={}).status_code == 422  # an empty request must not clear everything
    ben.post("/api/read", json={"ticket": first})
    assert lines(db, "Ben") == ["Chitra assigned it to you"] and lines(db, "Chitra") == ["Asha: When?"]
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
    ticket_id = add(db, by="Chitra")
    store.change_person(db, who(db, "Chandra")["id"], "Chandra", "admin", "", "")  # sees it, but never joined in
    say(db, "Asha", ticket_id, "Which clock?")
    say(db, "Ben", ticket_id, "The 100 MHz one")
    assert lines(db, "Asha") == lines(db, "Chitra") == ["Ben: The 100 MHz one"]
    assert messages(db, "Chandra") == []


def test_page_names_only_those_who_will_get_the_message_in_telegram(db):
    ticket_id = add(db, by="Chitra")
    tells = lambda name: browser(db, name).get(f"/api/ticket/{ticket_id}").json()["tells"]
    assert tells("Ben") == ["Chitra"]
    say(db, "Asha", ticket_id, "Looking")
    assert tells("Ben") == ["Asha", "Chitra"]
    db.execute("UPDATE people SET telegram_id = NULL WHERE name = 'Chitra'")
    db.commit()
    assert tells("Ben") == ["Asha"]


def test_employee_gets_the_name_of_an_admin_who_wrote_on_their_ticket(db):
    ticket_id = add(db, by="Chitra")
    say(db, "Asha", ticket_id, "Looking")
    store.assign(db, ticket_id, who(db, "Ben"), who(db, "Chitra")["id"])
    assert "Asha" in {p["name"] for p in browser(db, "Ben").get("/api/board").json()["people"]}

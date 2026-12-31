import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import httpx
import pytest

import alive

TOKEN = "123:secret"
NOON = datetime(2026, 12, 30, 12, 0)
BOT, TELEGRAM, OLLAMA, OUTSIDE = "127.0.0.1:8000", "api.telegram.org", "127.0.0.1:11434", "tickets.example.net"


@pytest.fixture
def pc(monkeypatch, tmp_path):
    """A PC on which everything works. `off` holds the addresses that don't answer, `phones` what each chat got."""
    self = NS(off=set(), pending=0, busy=False, phones=[], now=NOON, folder=tmp_path)

    def answer(url, **_):
        host = url.split("/")[2]
        if host in self.off:
            raise httpx.ConnectError(f"no answer from {url}")
        status = 503 if self.busy and host == BOT else 200
        return httpx.Response(status, json={"ok": True, "result": {"pending_update_count": self.pending}}, request=httpx.Request("GET", url))

    def post(url, json, **_):
        reply = answer(url)
        self.phones.append((json["chat_id"], json["text"]))
        return reply

    def look(minutes=3, times=1):
        """What it says on the next `times` looks."""
        before = len(self.phones)
        for _ in range(times):
            self.now += timedelta(minutes=minutes)
            alive.look(self.now)
        return [text for _, text in self.phones[before:]]

    monkeypatch.setattr(alive, "HERE", tmp_path)
    monkeypatch.setattr(alive.httpx, "get", answer)
    monkeypatch.setattr(alive.httpx, "post", post)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("DASHBOARD_URL", f"https://{OUTSIDE}")
    monkeypatch.setenv("ALERTS_TO", "")
    db = sqlite3.connect(tmp_path / "tickets.db")
    db.execute("CREATE TABLE people (name TEXT, telegram_id INTEGER, role TEXT, active INTEGER)")
    db.executemany("INSERT INTO people VALUES (?, ?, ?, ?)", [("Lead", 111, "super", 1), ("Meera", 222, "", 1), ("Gone", 333, "super", 0), ("New", None, "super", 1)])
    db.commit()
    self.db, self.look = db, look
    return self


def test_nothing_is_said_while_everything_works(pc):
    assert pc.look(times=50) == []


@pytest.mark.parametrize(
    "off, words",
    [(BOT, "the bot and the dashboard don't answer"), (OLLAMA, "Ollama"), (OUTSIDE, "phones can't open the dashboard")],
)
def test_trouble_is_told_once_and_so_is_its_end(pc, off, words):
    pc.look()
    pc.off = {off}
    assert pc.look() == []  # a restart takes less than two looks
    (alarm,) = pc.look(times=20)
    assert alarm.startswith("🔴 Ticket bot, since 12:06: ") and words in alarm
    pc.off = set()
    (over,) = pc.look(times=20)
    assert over.startswith("🟢 The ticket bot works again. From Wed 30 Dec 12:06 to Wed 30 Dec 13:09 (1 h 3 min) the trouble was: ") and words in over
    assert TOKEN not in alarm + over


def test_a_bot_that_runs_but_picks_up_no_messages_is_told(pc):
    pc.pending = 2
    assert pc.look() == [] and "doesn't pick up messages" in pc.look()[0]


def test_one_message_on_its_way_and_a_busy_dashboard_are_no_trouble(pc):
    pc.busy = True
    for pc.pending in (1, 0, 1, 0):
        assert pc.look() == []


def test_a_second_trouble_during_the_first_is_told_too(pc):
    pc.off = {OLLAMA}
    assert len(pc.look(times=5)) == 1
    pc.off = {OLLAMA, BOT}
    (alarm,) = pc.look(times=5)
    assert "the bot and the dashboard don't answer" in alarm and "Ollama" not in alarm


def test_after_the_pc_was_off_it_says_from_when_to_when(pc):
    pc.look()
    pc.off = {BOT}  # it is still starting when Windows is ready
    assert pc.look(minutes=12 * 60) == []
    pc.off = set()
    assert pc.look() == ["🟢 The ticket bot works again. From Wed 30 Dec 12:03 to Thu 31 Dec 00:06 (12 h 3 min) the trouble was: the PC was off, or nobody had signed in to Windows."]
    assert pc.look(times=5) == []


def test_a_bot_that_stopped_while_the_pc_went_off_is_not_an_alarm_at_the_next_start(pc):
    pc.look()
    pc.off = {BOT}
    pc.look()
    assert pc.look(minutes=600) == [] and pc.look()[0].startswith("🔴")


@pytest.mark.parametrize("minutes, told", [(6, False), (30, True)])
def test_trouble_that_could_not_be_told_is_told_afterwards(pc, minutes, told):
    pc.look()
    pc.off = {TELEGRAM, OUTSIDE}
    assert pc.look(times=minutes // 3) == []
    pc.off = set()
    said = pc.look(times=5)
    assert len(said) == told and all("Telegram can't be reached" in text for text in said)


def test_the_news_that_it_works_again_waits_until_it_can_be_sent(pc, monkeypatch):
    pc.off = {BOT}
    pc.look(times=3)
    pc.off, post = set(), alive.httpx.post
    monkeypatch.setattr(alive.httpx, "post", lambda url, **_: httpx.Response(502, request=httpx.Request("POST", url)))
    assert pc.look() == []
    monkeypatch.setattr(alive.httpx, "post", post)
    assert len(pc.look(times=5)) == 1


@pytest.mark.parametrize("names, chats", [("", [111]), ("meera", [222]), ("Lead, Meera", [111, 222]), ("Nobody", [111])])
def test_who_is_told(pc, monkeypatch, names, chats):
    monkeypatch.setenv("ALERTS_TO", names)
    pc.off = {BOT}
    pc.look(times=2)
    assert [chat for chat, _ in pc.phones] == chats


@pytest.mark.parametrize("contents", [None, b"not a database"])
def test_a_broken_database_does_not_stop_the_alarm(pc, contents):
    pc.look()
    pc.db.close()
    (pc.folder / "tickets.db").unlink()
    contents and (pc.folder / "tickets.db").write_bytes(contents)
    pc.off = {BOT}
    pc.look(times=2)
    assert [chat for chat, _ in pc.phones] == [111]


def test_a_note_cut_short_by_a_power_cut_is_ignored(pc):
    pc.look()
    (pc.folder / "alive.json").write_text('{"checked": "2026-', encoding="utf-8")
    pc.off = {BOT}
    assert len(pc.look(times=3)) == 1


def test_the_office_network_address_is_not_checked_from_outside(pc, monkeypatch):
    monkeypatch.setenv("DASHBOARD_URL", f"http://{OUTSIDE}")
    pc.off = {OUTSIDE}
    assert pc.look(times=3) == []

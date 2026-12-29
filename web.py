"""Dashboard. What each person sees and may change is decided in store.py."""

import asyncio
import csv
import gzip
import hmac
import io
import json
import logging
import mimetypes
import os
import re
import secrets
import socket
import sqlite3
import threading
import time
import zlib
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime
from typing import Annotated, Literal
from urllib.parse import parse_qsl, quote

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, URLSafeTimedSerializer
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import ClientDisconnect
from uvicorn.protocols.http.auto import AutoHTTPProtocol

import daily
import guard
import store
from ticket import IST, Ticket, _code, one_line

PORT = 8000
LINK_SECONDS = 10 * 60
COOKIE_SECONDS = 30 * 24 * 3600
WAIT_SECONDS = 25  # how long a page's question may stay open; tunnels and phones cut much longer ones off
MAX_FILE = 25_000_000
UPLOAD_SECONDS = 5 * 60  # the largest file over a slow phone connection
OLD_DAYS = 60  # more than the eight weeks the chart shows
CHANGES_A_MINUTE = 35  # by one person. Fewer than the 40 the server handles at once, so nobody can keep it busy alone
# by one person: pages waiting for news, files on their way, and texts the writing model is checking. Nobody can take every place
AT_ONCE = {"news": 12, "file": 5, "check": 2}
MAX_BODY = 262_144  # everything except files is a form
STRANGERS_SENDING = 100  # at once. More than this is somebody filling the server with half-sent sign-ins. A real one is tiny and arrives whole
OPEN_AT_ONCE = 450  # connections. Windows can wait for 512, and one more would stop the dashboard
FROM_ONE_PLACE = 300  # of them from one address: a computer, or a Wi-Fi router with everybody's phones behind it
LEAVE = {"Connection": "close"}  # frees the place at once. Not for people who may still be sending: they would never see the answer
SILENT_SECONDS = 10  # for a connection that asks for nothing
SHOWN_INLINE = {"image/png", "image/jpeg", "image/gif", "image/webp"}  # anything else is only ever downloaded
CODE = store.HERE  # templates and static files stay here even when tests move the data


class Static(StaticFiles):
    def lookup_path(self, path: str):
        try:
            return super().lookup_path(path)
        except OSError:  # Windows refuses names like a<b. Anyone can ask for one, and each would write an error to bot.log
            return "", None


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", GZipMiddleware(Static(directory=CODE / "static")), name="static")  # a third of the size, for phones
app.state.bot = None  # the bot's Telegram username, set once it has connected
app.state.in_telegram = False  # true once @BotFather knows the dashboard's address, so a link can open a ticket inside Telegram
pages = Jinja2Templates(CODE / "templates")
# other after every change to the page itself, so a dashboard that stays open for days knows it is an old one
BUILD = zlib.crc32(b"".join(file.read_bytes() for folder in ("static", "templates") for file in sorted((CODE / folder).iterdir())))


async def refused(request: Request) -> Response | None:
    """What is turned away before the server does any work for it."""
    path = request.scope["path"]
    stranger = path in ("/", "/login", "/telegram") or path.startswith("/static/")  # all they can open: how to sign in
    if not stranger:
        try:
            _signer("cookie").loads(request.cookies.get("who", ""), max_age=COOKIE_SECONDS)  # signed_in() then checks who it is
        except BadSignature:
            return JSONResponse({"detail": "Please sign in."}, status_code=401)
    # another website can make a browser send a form here, but not with this header
    if request.method not in ("GET", "HEAD"):
        if request.headers.get("x-board") != "1":
            return Response("Refused", status_code=403)
        if not re.fullmatch(r"/api/ticket/\d+/file", path):  # add_file() checks who is asking before it reads anything
            body = bytearray()
            most, seconds = (16_384, 5) if stranger else (MAX_BODY, 20)
            if stranger and _busy["strangers"] >= STRANGERS_SENDING:
                seconds = 0.5  # not refused: that would keep the team out for as long as somebody does this
            _busy["strangers"] += stranger
            try:
                async with asyncio.timeout(seconds):  # nobody can keep a place occupied by sending one letter at a time
                    async for part in request.stream():
                        body += part
                        if len(body) > most:
                            return Response("Too large", status_code=413)
            except TimeoutError:
                return Response("Too slow", status_code=408, headers=LEAVE)
            except ClientDisconnect:
                return Response("Cut off", status_code=400)
            finally:
                _busy["strangers"] -= stranger
            request._body = bytes(body)
    return None


@app.middleware("http")
async def protect(request: Request, call_next):
    response = await refused(request) or await call_next(request)
    response.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"  # search engines
    # shared computers must not keep tickets after someone signs out
    response.headers["Cache-Control"] = "no-cache" if request.url.path.startswith("/static/") else "private, no-store"
    if https():
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    return response


# --- signing in -------------------------------------------------------------


def _signer(purpose: str) -> URLSafeTimedSerializer:
    file = store.HERE / ".secret"
    if not file.exists():
        file.write_text(secrets.token_hex(32), encoding="utf-8")
    # what was made over plain http, where the same Wi-Fi can listen, is worth nothing at a safe address
    return URLSafeTimedSerializer(file.read_text(encoding="utf-8"), salt=f"{purpose} over https" if https() else purpose)


def https() -> bool:
    """True when people reach the dashboard through a tunnel that ends on this PC, instead of over the office network."""
    return os.getenv("DASHBOARD_URL", "").strip().lower().startswith("https:")


def base_url() -> str:
    if url := os.getenv("DASHBOARD_URL"):
        return url.rstrip("/")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("8.8.8.8", 80))  # sends nothing; only asks Windows which address it would use
        return f"http://{probe.getsockname()[0]}:{PORT}"


def login_link(person: sqlite3.Row, since: float | None = None) -> str:
    """`since`: when the device that asks was let in. What it opens elsewhere stays signed in no longer than itself."""
    return f"{base_url()}/login?t={_signer('link').dumps([person['id'], person['session'], since, secrets.token_hex(8)])}"


def ticket_page(ticket_id: int) -> str | None:
    """For the ticket number in a chat. None on the office network, where the address may change and Telegram may not link it."""
    if app.state.in_telegram and https():
        return f"https://t.me/{app.state.bot}?startapp={ticket_id}"
    return f"{base_url()}/?ticket={ticket_id}" if https() else None


def database():
    db = store.open_db(again=True)
    try:
        yield db
    finally:
        db.close()


def _person(db, purpose: str, text: str, seconds: int) -> tuple[sqlite3.Row, float]:
    """Who a link or cookie was made for, checked against the people list every time, and when they were let in. Raises 401 if it no longer counts.
    A link also has a number, and counts only for the first device that opens it."""
    try:
        (person_id, session, *more), made = _signer(purpose).loads(text, max_age=seconds, return_timestamp=True)
        since, *number = more or [None]  # none in a cookie from before 28 December 2026
        since = since or made.timestamp()
    except (BadSignature, TypeError, ValueError):  # the last two: made by an older version
        raise HTTPException(401)
    person = store.person(db, person_id)
    if not person or person["session"] != session or person["telegram_id"] is None:  # signed out, or a lost phone cut off
        raise HTTPException(401)
    if time.time() - since > COOKIE_SECONDS:
        raise HTTPException(401)
    if number and _opened.setdefault(number[0], this_time := object()) is not this_time:
        raise HTTPException(401)
    return person, since


_opened = {}  # sign-in links, by number. In memory, because they are only good for ten minutes, and a few a day take no room


def signed_in(request: Request, db=Depends(database)):
    viewer, request.state.since = _person(db, "cookie", request.cookies.get("who", ""), COOKIE_SECONDS)
    if request.method != "GET" and guard.too_many(("web", viewer["id"]), CHANGES_A_MINUTE):
        raise HTTPException(429, "That's a lot at once. Please wait a minute.")
    return viewer


_busy = Counter()
_counting = threading.Lock()  # places are also taken from the server's threads


@contextmanager
def _place(person_id: int, what: str):
    """Turned away at once when theirs are all taken: waiting for one would keep a thread that other people's pages need."""
    with _counting:
        if _busy[person_id, what] >= AT_ONCE[what]:
            raise HTTPException(429, "That's a lot at once. Please wait a moment.")
        _busy[person_id, what] += 1
    try:
        yield
    finally:
        with _counting:
            _busy[person_id, what] -= 1


def super_admin(viewer=Depends(signed_in)):
    if not store.full(viewer):
        raise HTTPException(403, "Only a super admin can do that.")
    return viewer


def admin(viewer=Depends(signed_in)):
    if not store.directs(viewer):
        raise HTTPException(403, "Only an admin can do that.")
    return viewer


SIGN_IN = "Send /dashboard to the bot in Telegram and open the link it gives you."


def _message(request: Request, text: str, status: int = 401) -> HTMLResponse:
    return pages.TemplateResponse(request, "message.html", {"text": text, "entering": status == 200}, status_code=status)


def _keep_signed_in(reply: Response, person: sqlite3.Row, since: float) -> Response:
    cookie = _signer("cookie").dumps([person["id"], person["session"], since])
    reply.set_cookie("who", cookie, max_age=int(since + COOKIE_SECONDS - time.time()), httponly=True, samesite="lax", secure=https())
    return reply


FILE_PAGES = r"/api/file/\d+|/export\.csv(\?finished=1)?"


@app.get("/login")
def login(request: Request, t: str = "", to: str = "", db=Depends(database)):
    try:
        person, since = _person(db, "link", t, LINK_SECONDS)
    except HTTPException:
        try:
            signed_in(request, db)  # an old link, on a device that doesn't need one
        except HTTPException:
            return _message(request, f"This link was already used, or is too old. {SIGN_IN}")
        person = None
    reply = RedirectResponse(to if re.fullmatch(FILE_PAGES, to) else "/", status_code=303)
    return _keep_signed_in(reply, person, since) if person else reply


class Elsewhere(BaseModel):
    to: str = Field(pattern=f"^({FILE_PAGES})$")


@app.post("/api/elsewhere")
def elsewhere(page: Elsewhere, request: Request, viewer=Depends(signed_in)):
    """The window inside Telegram can't save files, so they open in the phone's browser, signed in as the same person."""
    return {"link": f"{login_link(viewer, request.state.since)}&to={quote(page.to)}"}


_signed_out = {}  # person: when. In memory, because what Telegram signed is only good for ten minutes


def _telegram_account(proof: str) -> tuple[int | None, int]:
    """Who opened the dashboard inside Telegram, and when. Telegram signs it with the bot's token, so nobody else can make one."""
    token, fields = os.getenv("TELEGRAM_BOT_TOKEN"), dict(parse_qsl(proof, keep_blank_values=True))
    if not token:
        return None, 0
    signature, said = fields.pop("hash", ""), "\n".join(f"{name}={value}" for name, value in sorted(fields.items()))
    right = hmac.digest(hmac.digest(b"WebAppData", token.encode(), "sha256"), said.encode(), "sha256").hex()
    if not hmac.compare_digest(right.encode(), signature.encode()) or time.time() - (opened := int(fields.get("auth_date") or 0)) > LINK_SECONDS:
        return None, 0
    return json.loads(fields.get("user", "{}")).get("id"), opened


class Proof(BaseModel):
    proof: str = Field(max_length=8000)


@app.get("/telegram")
def opening(request: Request):
    return _message(request, "Opening your dashboard…", 200)  # enter.js on it sends what Telegram put in the address


@app.post("/telegram")
def open_in_telegram(sent: Proof, db=Depends(database)):
    account, opened = _telegram_account(sent.proof)
    person = account and store.by_telegram(db, account)
    if person and opened <= _signed_out.get(person["id"], 0):
        person = account = None
    if not person:
        raise HTTPException(401, "The bot doesn't know you yet. Send it /start first." if account else "This has expired. Close it and tap Dashboard again.")
    return _keep_signed_in(JSONResponse({"ok": True}), person, time.time())


@app.post("/logout")
def logout(response: Response, db=Depends(database), viewer=Depends(signed_in)):
    store.sign_out(db, viewer["id"])
    _signed_out[viewer["id"]] = time.time()
    response.delete_cookie("who")
    return {"ok": True}


@app.get("/")
def page(request: Request, db=Depends(database)):
    try:
        signed_in(request, db)
    except HTTPException:
        return _message(request, SIGN_IN)
    return pages.TemplateResponse(request, "app.html", {"company": os.getenv("COMPANY") or "Tel-a-Ticket"})


# --- what the page shows ----------------------------------------------------


# finished or cancelled this long ago: no longer sent with every change, but only when a page asks for it
OLD = f"(status IN ('done', 'cancelled') AND coalesce(done_at, updated_at, created_at) < date('now', '-{OLD_DAYS} days'))"


def _visible(db, viewer, which: str = "1", *values) -> list:
    # a deleted ticket stays, so it can be brought back; a draft that was dropped before sending never was one
    was_sent = "(assigned_at IS NOT NULL OR EXISTS (SELECT 1 FROM history WHERE ticket_id = tickets.id AND kind = 'raised'))"
    shown = f"status != 'draft' AND ticket != '' AND (status != 'cancelled' OR {was_sent})"
    return db.execute(f"SELECT * FROM tickets WHERE {shown} AND {store.sees(viewer, reading=True)} AND {which}", values).fetchall()


def _cards(db, viewer, rows: list) -> list[dict]:
    """Someone who sees only a subticket isn't told that it is part of something."""
    parts, engineers, mine, runs = store.progress(db), store.engineers(db), _own(db, viewer), _run_by(db, viewer)
    team = {row[0] for row in db.execute(f"SELECT id FROM tickets WHERE {store.sees(viewer)}")} if viewer["role"] == "admin" else set()
    seen = {row["id"]: store.number(row) for row in db.execute(f"SELECT id, ticket FROM tickets WHERE id IN (SELECT parent_id FROM tickets WHERE parent_id IS NOT NULL) AND {store.sees(viewer, reading=True)}")}
    today = datetime.now(IST).date()
    cards = [_card(row) | {"stuck": daily.blocked_days(db, row, today), "parent": row["parent_id"] if row["parent_id"] in seen else None, "main": seen.get(row["parent_id"]), "parts": parts.get(row["id"]), "self": store.self_added(row, engineers),
             "mine": row["id"] in mine or row["parent_id"] in mine, "runs": runs is None or row["id"] in runs} for row in rows]
    return [card | {"near": card["mine"] or card["id"] in team} for card in cards]  # near: what their page starts with


def _own(db, viewer) -> set[int]:
    """What they raised, do or passed on. The rest of what they see is one tap away."""
    me = viewer["id"]
    return {row[0] for row in db.execute(
        "SELECT id FROM tickets WHERE owner_id = ? OR requester_id = ? UNION SELECT ticket_id FROM history WHERE kind = 'assigned' AND person_id = ?", (me, me, me))}  # fmt: skip


def _run_by(db, viewer) -> set[int] | None:
    """The tickets they decide about. None: all of them."""
    return None if store.full(viewer) else {row[0] for row in db.execute(f"SELECT id FROM tickets WHERE {store.decides(viewer)}")}


def _card(row) -> dict:
    ticket = Ticket.model_validate_json(row["ticket"])
    return {
        "id": row["id"], "number": store.number(row), "status": row["status"], "title": ticket.title, "details": ticket.details,
        "project": (ticket.project_code or "").upper(), "priority": ticket.priority, "due": ticket.due_date,
        "owner": row["owner_id"], "requester": row["requester_id"], "reason": row["blocked_reason"],
        "created": row["created_at"], "assigned": row["assigned_at"], "started": row["started_at"],
        "done": row["done_at"] or (row["updated_at"] if row["status"] == "done" else None), "updated": row["updated_at"] or row["created_at"],
    }  # fmt: skip


def _asking(db, viewer) -> int:
    return db.execute("SELECT count(*) FROM pending WHERE NOT refused").fetchone()[0] if store.full(viewer) else 0


def _version(db, viewer) -> str:
    """Changes whenever anything on this person's page would, and not for the rest, or every ticket would redraw everybody's page."""
    mine = f"SELECT id FROM tickets WHERE {store.sees(viewer, reading=True)}"
    # a main ticket shows how far its subtickets are
    theirs = "ticket_id IS NOT NULL" if store.sees(viewer, reading=True) == "1" else f"ticket_id IN ({mine} UNION SELECT id FROM tickets WHERE parent_id IN ({mine}))"
    last = db.execute(f"SELECT max(id) FROM history WHERE {theirs}").fetchone()[0]
    team = [tuple(row) for row in db.execute("SELECT id, active, role, team, name, also_called, telegram_id, reports_to, reads, away_from, away_to FROM people")]
    asking = _asking(db, viewer)
    unsent = db.execute(f"SELECT count(*) FROM outbox WHERE sent_at IS NULL AND {theirs}").fetchone()[0]
    news = tuple(db.execute("SELECT count(*), max(id) FROM outbox WHERE person_id = ? AND read_at IS NULL", (viewer["id"],)).fetchone())
    programs = [tuple(row) for row in db.execute("SELECT * FROM programs")] if store.may_raise(viewer) else []
    return f"{BUILD}-{last}-{hash((*team, *programs))}-{asking}-{unsent}-{news[0]}.{news[1]}-{datetime.now(IST).date()}"


async def _left(request: Request) -> None:
    """Ends when the page that asked is closed, or has its answer. request.is_disconnected() never notices that behind protect()."""
    while (await request.receive())["type"] != "http.disconnect":
        pass


@app.get("/api/board")
async def board(request: Request, version: str = "", db=Depends(database), viewer=Depends(signed_in)):
    """Answers as soon as there is something the page doesn't show yet, so the page never has to keep asking."""
    seen = None
    with _place(viewer["id"], "news"):
        left = asyncio.create_task(_left(request))
        for _ in range(int(WAIT_SECONDS / 0.25)):
            if (changed := db.execute("PRAGMA data_version").fetchone()[0]) != seen:  # costs next to nothing
                seen = changed
                if (latest := _version(db, viewer)) != version:
                    # packed: with a thousand tickets this is over half a megabyte, too much for a phone at each change
                    packed = await asyncio.to_thread(lambda: gzip.compress(json.dumps(_everything(db, signed_in(request, db), latest), default=str).encode(), 1))
                    return Response(packed, media_type="application/json", headers={"Content-Encoding": "gzip"})
            if (await asyncio.wait([left], timeout=0.25))[0]:  # closed or reloaded: its place is free again
                break
    return Response(status_code=204)


def _everything(db, viewer, version: str) -> dict:
    tickets = _cards(db, viewer, _visible(db, viewer, f"NOT {OLD}"))
    reads_all, raises, gives = store.sees(viewer, reading=True) == "1", store.may_raise(viewer), {p["id"] for p in store.takers(db, viewer)}
    theirs = f"FROM tickets WHERE {store.sees(viewer, reading=True)}"  # whoever wrote on one of these needs a name too
    on_them = set() if reads_all else gives | {viewer["id"]} | {row[0] for row in db.execute(
        f"SELECT owner_id {theirs} UNION SELECT requester_id {theirs} UNION SELECT person_id FROM history WHERE ticket_id IN (SELECT id {theirs})")}  # fmt: skip
    # how many main tickets of each program are left out here
    older = {code.upper(): count for code, count in db.execute(
        f"SELECT coalesce(json_extract(ticket, '$.project_code'), ''), count(*) {theirs} AND {OLD} AND status = 'done' AND parent_id IS NULL GROUP BY 1")}  # fmt: skip
    sets = {p["id"] for p in store.people(db) if store.may_set_away(db, viewer, p["id"])}
    team = [  # whoever only sees a name learns at most that they are away till a day
        {"id": p["id"], "name": p["name"], "team": p["team"], "role": p["role"], "active": bool(p["active"]), "joined": p["telegram_id"] is not None,
         "away": store.away(p), "leave": store.leave(p) if p["id"] in sets | gives else None, "sets": p["id"] in sets}
        for p in db.execute("SELECT * FROM people ORDER BY name")
        if reads_all or p["id"] in on_them
    ]
    done = {}  # by person and program, for the menu of people. Old ones count too, so the page can't work it out
    for owner, code, count in db.execute(f"SELECT owner_id, json_extract(ticket, '$.project_code'), count(*) {theirs} AND status = 'done' AND ticket != '' GROUP BY 1, 2"):
        if owner and code:
            done.setdefault(owner, Counter())[code.upper()] += count
    return {
        "version": version,
        "build": BUILD,
        "me": {"id": viewer["id"], "name": viewer["name"], "role": viewer["role"], "super": store.full(viewer), "directs": store.directs(viewer), "raises": raises, "gives": sorted(gives),
               "sends_to": usual["id"] if (usual := store.owner_for(db, viewer, None)) else None,  # who gets a new ticket unless they choose someone else
               "reads_all": reads_all,
               "scope": hash((reads_all, *(sorted(gives) if store.directs(viewer) and not store.full(viewer) else ())))},
        "today": datetime.now(IST).date(), "first": daily.in_order(db, viewer["id"], datetime.now(IST).date()), "people": team, "tickets": tickets, "recent": _recent(db, viewer, tickets), "news": _news(db, viewer, tickets),
        "older": older, "old_days": OLD_DAYS, "done": done,
        "projects": sorted(({ticket["project"] for ticket in tickets} | set(older)) - {""} | ({code.upper() for code in store.words(db).projects} if raises else set())),
        "busy": store.BUSY, "overloaded": store.OVERLOADED,
        "asking": _asking(db, viewer),
    }  # fmt: skip


def _recent(db, viewer, tickets: list[dict]) -> list[dict]:
    """The last things that happened, and the last on their own tickets, for when they look at those only."""
    seen = {ticket["id"]: ticket["near"] for ticket in tickets}
    recent, own = [], 0
    for row in db.execute("SELECT * FROM history WHERE kind != 'renamed' ORDER BY id DESC LIMIT 500"):
        if row["ticket_id"] in seen and (len(recent) < 15 or seen[row["ticket_id"]] and own < 15):
            own += seen[row["ticket_id"]]
            recent.append({"ticket": row["ticket_id"], "who": row["person_id"], "at": row["at"], "kind": row["kind"], "text": row["text"]})
    return recent


def _news(db, viewer, tickets: list[dict]) -> list[dict]:
    """One line for each ticket with something they haven't seen, newest first."""
    titles = {ticket["id"]: f"{ticket['number']} {ticket['title']}" for ticket in tickets}
    names = {p["id"]: p["name"] for p in db.execute("SELECT id, name FROM people")}
    news = {}
    for row in store.unread(db, viewer["id"]):
        ticket_id = row["ticket_id"]
        if ticket_id is None or ticket_id in news:  # news about the team shows on the Team page
            continue
        if ticket_id not in titles and (old := store.get(db, ticket_id)) and store.may_read(db, viewer, old):  # an old one, not sent with the page
            titles[ticket_id] = f"{store.number(old)} {store.title(old)}"
        if ticket_id in titles:
            who, line = row["who"], _happened(row, names.get(row["who"], "Someone"), viewer["name"])
            if freed := store.freed(db, viewer, store.get(db, ticket_id)):
                who, line = None, freed
        elif row["message"]:  # no longer theirs to see: only what they were told at the time
            who, line = None, row["message"]
        else:
            continue
        news[ticket_id] = {"id": row["id"], "ticket": ticket_id, "title": titles.get(ticket_id), "who": who, "line": line, "at": row["at"],
                           "talk": row["history_id"] if who and row["kind"] in ("comment", "file") else None}  # the message or file the page opens at
    return list(news.values())


def _happened(row, who: str, me: str) -> str:
    kind, text = row["kind"], row["text"]
    if kind == "comment":
        return f"{who}: {text}"
    if kind == "file":
        return f"{who} added {text}"
    if kind == "edited":
        fields = re.findall(r"(?:^|; )(Title|Owner|Program|Priority|Due|Details)(?=:| changed)", text)
        return f"{who} changed {', '.join(fields) or 'this'}"
    if kind == "assigned":
        return f"{who} {'assigned it to you' if text == f'assigned it to {me}' else text}"
    if kind == "status":
        for start, words in (("moved it to Done", "finished this"), ("moved it to Deleted", "deleted this"), ("moved it to Cancelled", "deleted this"), ("moved it to Blocked", "marked this blocked")):
            if text.startswith(start):
                return f"{who} {words}{text.removeprefix(start)}"
    if text == store.ALL_DONE:
        return "Every subticket is done. Ready to close"
    return f"{who} {text}" if text else "There is news on this ticket"


def _find(db, viewer, ticket_id: int):
    rows = _visible(db, viewer, "id = ?", ticket_id)
    if not rows:
        raise HTTPException(404, "Ticket not found.")  # the same answer either way, so nobody learns it exists
    return rows[0]


def _part_in(db, viewer, ticket_id: int) -> None:
    if not store.may_see(db, viewer, _find(db, viewer, ticket_id)):
        raise HTTPException(403, "You can read this ticket, but only the people on it and admins can write here.")


@app.get("/api/ticket/{ticket_id}")
def ticket(ticket_id: int, db=Depends(database), viewer=Depends(signed_in)):
    row = _find(db, viewer, ticket_id)
    history = db.execute(
        """SELECT history.id, person_id AS who, at, kind, text, files.id AS file FROM history LEFT JOIN files ON history_id = history.id
           WHERE history.ticket_id = ? ORDER BY history.id""",
        (ticket_id,),
    )
    last = db.execute(
        "SELECT sent_at, problem FROM outbox WHERE ticket_id = ? AND person_id = ? AND text IS NULL ORDER BY id DESC", (ticket_id, row["owner_id"])
    ).fetchone()
    # once the owner has the ticket in their chat, a later change still on its way is nothing to warn about
    waiting = last and not last["sent_at"] and not store.card(db, ticket_id, row["owner_id"])
    undelivered = last and row["status"] in store.OPEN and ("waiting" if waiting else "blocked" if last["problem"] else None)
    tells = [p["name"] for p in store.thread(db, ticket_id, viewer["id"]) if p["id"] != viewer["id"] and p["telegram_id"] is not None]
    card, *others = _cards(db, viewer, [row, *_visible(db, viewer, "parent_id = ?", ticket_id)])
    return {
        **card, "tells": tells, "said": row["source"], "history": [dict(line) for line in history], "undelivered": undelivered or None,
        "subtickets": [part for part in others if part["status"] != "cancelled"],
        "may_edit": store.may_edit(db, viewer, row), "may_write": store.may_see(db, viewer, row), "may_split": store.may_split(db, viewer, row),
    }  # fmt: skip


@app.get("/api/older")
def older(db=Depends(database), viewer=Depends(signed_in)):
    """What was finished or cancelled long ago, for the pages that look back."""
    # shortcut: all of it at once, add a search on the server when it takes a phone too long, at about 20,000
    packed = gzip.compress(json.dumps(_cards(db, viewer, _visible(db, viewer, OLD)), default=str).encode(), 1)
    return Response(packed, media_type="application/json", headers={"Content-Encoding": "gzip"})


@app.get("/api/file/{file_id}")
def read_file(file_id: int, db=Depends(database), viewer=Depends(signed_in)):
    file = db.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
    if not file:
        raise HTTPException(404, "Ticket not found.")  # as _find() says, so nobody can count the files
    _find(db, viewer, file["ticket_id"])
    kind = mimetypes.guess_type(file["name"])[0]
    inline = kind in SHOWN_INLINE
    return FileResponse(
        store.HERE / "files" / str(file_id), filename=file["name"],
        media_type=kind if inline else "application/octet-stream", content_disposition_type="inline" if inline else "attachment",
    )  # fmt: skip


# --- what the page can change -----------------------------------------------


Line = Annotated[str, BeforeValidator(lambda value: one_line(value) if isinstance(value, str) else value)]  # before the length is looked at


class Fields(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)  # a title of only spaces is none
    title: Line = Field(min_length=1, max_length=200)
    details: str = Field(max_length=40_000)  # a ticket can grow by voice; one that is longer than this couldn't be changed here
    owner: int | None
    project: Line = Field(max_length=40)
    priority: Literal["P0", "P1", "P2", "P3"] | None
    due: date | None


class New(Fields):
    parent: int | None = None  # the ticket this is a part of


class Status(BaseModel):
    status: Literal["assigned", "in_progress", "blocked", "done", "cancelled"]
    reason: str = Field("", max_length=1000)


class Away(BaseModel):
    first: date | None = None  # neither: back at work
    last: date | None = None


class Comment(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    text: str = Field(min_length=1, max_length=4000)


class Seen(BaseModel):
    ticket: int | None  # None: everything. It must be said, so an empty request clears nothing


def _for_work(viewer: sqlite3.Row, *texts: str, new_ticket: bool = False) -> None:
    """Stops what doesn't belong on the board, with the reason, before anything of it is saved."""
    with _place(viewer["id"], "check"):  # a long text is many calls to the model, each holding one of the server's threads
        kind = guard.judge("\n".join(filter(None, texts)))
    if kind == "unchecked":
        raise HTTPException(503, guard.UNCHECKED)
    if kind == "offensive" or kind == "personal" and new_ticket:
        raise HTTPException(422, guard.OFFENSIVE if kind == "offensive" else guard.PERSONAL)


def _as_ticket(db, fields: Fields) -> tuple[Ticket, object]:
    owner = store.person(db, fields.owner)
    if fields.owner and not owner:
        raise store.NotAllowed(store.NOT_THEM)
    ticket = Ticket(
        title=fields.title.strip(), details=fields.details.strip(), owner=owner["name"] if owner else None,
        project_code=store.now_called(db, fields.project) or None, priority=fields.priority, due_date=fields.due,
    )  # fmt: skip
    return ticket, owner


@app.post("/api/ticket")
def add(fields: New, db=Depends(database), viewer=Depends(signed_in)):
    if fields.parent and not store.may_split(db, viewer, _find(db, viewer, fields.parent)):
        raise HTTPException(403, "You can't add a subticket to this ticket.")
    if not store.may_raise(viewer) and not store.takers(db, viewer):
        raise HTTPException(403, "You can't raise tickets.")
    ticket, owner = _as_ticket(db, fields)
    if owner and not store.may_give(db, viewer, owner):
        raise store.NotAllowed(store.NOT_THEM)
    owner = owner or store.owner_for(db, viewer, None)
    if not owner and viewer["role"] == "manager":
        raise store.NotAllowed("Choose which admin it goes to.")
    _for_work(viewer, ticket.title, ticket.details, ticket.project_code, new_ticket=True)
    with db:
        ticket_id = store.add_draft(db, viewer["id"], f"{ticket.title}. {ticket.details}", 0, fields.parent)
        store.update(db, ticket_id, ticket=ticket.model_dump_json())
        store.confirm(db, ticket_id, reopens=True)  # they pressed Add on the ticket as it is now
        if owner:
            store.assign(db, ticket_id, owner, viewer["id"])
    return {"id": ticket_id, "number": store.number(store.get(db, ticket_id))}


@app.put("/api/ticket/{ticket_id}")
def change(ticket_id: int, fields: Fields, db=Depends(database), viewer=Depends(signed_in)):
    row = _find(db, viewer, ticket_id)
    if not store.may_edit(db, viewer, row):
        raise HTTPException(403, "Only the person who raised this ticket, the admin it was given to or a super admin can edit it.")
    after, owner = _as_ticket(db, fields)
    before = Ticket.model_validate_json(row["ticket"])
    if (after.title, after.details, (after.project_code or "").upper()) != (before.title, before.details, (before.project_code or "").upper()):
        _for_work(viewer, after.title, after.details, after.project_code)
    store.edit(db, ticket_id, after, viewer["id"], owner=owner)
    later = store.due_after(db, ticket_id, after.due_date) if after.due_date != before.due_date else []
    return {"number": store.number(store.get(db, ticket_id)), "later": later}


@app.post("/api/ticket/{ticket_id}/status")
def move(ticket_id: int, new: Status, db=Depends(database), viewer=Depends(signed_in)):
    row = _find(db, viewer, ticket_id)
    if not store.may_move(db, viewer, row, new.status):
        raise HTTPException(403, f"Only {store.name(db, row['owner_id'])} can say how far this is. Write them a message instead." if row["owner_id"] else "Choose who should do it first.")
    if new.reason.strip():
        _for_work(viewer, new.reason)
    store.set_status(db, ticket_id, new.status, viewer["id"], new.reason.strip() or None)
    return {"ok": True}


@app.post("/api/ticket/{ticket_id}/comment")
def comment(ticket_id: int, words: Comment, db=Depends(database), viewer=Depends(signed_in)):
    _part_in(db, viewer, ticket_id)
    _for_work(viewer, words.text)
    store.comment(db, ticket_id, words.text.strip(), viewer["id"])
    return {"ok": True}


@app.post("/api/away/{person_id}")
def set_away(person_id: int, away: Away, db=Depends(database), viewer=Depends(signed_in)):
    store.set_away(db, person_id, away.first, away.last, viewer["id"])
    return {"ok": True}


@app.post("/api/ticket/{ticket_id}/file")
async def add_file(ticket_id: int, request: Request, name: str = "file", db=Depends(database), viewer=Depends(signed_in)):
    _part_in(db, viewer, ticket_id)
    contents = bytearray()
    with _place(viewer["id"], "file"):
        try:
            async with asyncio.timeout(UPLOAD_SECONDS):
                async for part in request.stream():
                    contents += part
                    if len(contents) > MAX_FILE:
                        raise HTTPException(413, "Files can be up to 25 MB.")
        except TimeoutError:
            raise HTTPException(408, "That took too long. Try again on a faster connection.")
        await asyncio.to_thread(store.add_file, db, ticket_id, name, bytes(contents), viewer["id"])  # looking at a picture takes a moment
    return {"ok": True}


@app.post("/api/read")
def read(seen: Seen, db=Depends(database), viewer=Depends(signed_in)):
    store.mark_read(db, viewer["id"], seen.ticket)  # only ever their own news
    return {"ok": True}


# --- the team ---------------------------------------------------------------


class Person(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: Line = Field(min_length=2, max_length=80)
    role: Literal[store.ROLES] = ""
    team: Line = Field("", max_length=60)
    also_called: str = Field("", max_length=300)
    reports_to: int | None = None
    reads: Literal["", "all", "own"] = ""


class Program(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: Line = Field(min_length=1, max_length=40)


class Renamed(Program):
    old: str
    join: bool = False  # another program has this name, and the two become one


class Approval(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    person: int | None = None  # someone already on the list, or
    name: Line = Field("", max_length=80)  # a new name
    role: Literal[store.ROLES] = ""


class Engineer(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    id: int  # who is asking
    person: int | None
    name: Line = Field(max_length=80)


@app.exception_handler(RequestValidationError)
@app.exception_handler(UnicodeEncodeError)  # an emoji cut in half
@app.exception_handler(OverflowError)  # a ticket number with thirty digits
def not_understood(request: Request, error: Exception):
    """The usual answer repeats what was sent, and fails on half a letter."""
    return JSONResponse({"detail": "That couldn't be saved. Check the fields and try again."}, status_code=422)


@app.exception_handler(store.NotAllowed)
def not_allowed(request: Request, error: store.NotAllowed):
    return JSONResponse({"detail": str(error)}, status_code=409)


@app.get("/api/team")
def team(db=Depends(database), viewer=Depends(super_admin)):
    link = lambda p: f"https://t.me/{app.state.bot}?start={p['invite_code']}" if app.state.bot and p["invite_code"] else None
    everyone = store.people(db)
    free = [p for p in everyone if p["telegram_id"] is None]
    with_work = _with_work(db)
    asking = db.execute("SELECT telegram_id AS id, name, username, at FROM pending WHERE NOT refused ORDER BY at")
    return {
        "people": [{key: p[key] for key in ("id", "name", "team", "also_called", "reports_to", "reads")} | {"role": p["role"], "joined": p["telegram_id"] is not None, "link": link(p), "work": p["id"] in with_work} for p in everyone],
        # `like`: who on the list this may be, so nobody ends up on it twice
        "asking": [dict(row) | {"like": like["id"] if (like := store.match(free, row["name"])) else None} for row in asking],
        "invite": f"https://t.me/{app.state.bot}" if app.state.bot else None,
    }  # fmt: skip


def _with_work(db) -> set[int]:
    return {row[0] for row in db.execute("SELECT owner_id FROM tickets UNION SELECT requester_id FROM tickets")}


def _decent(*texts: str) -> None:
    if guard.bad_words(" ".join(texts)):
        raise HTTPException(422, guard.OFFENSIVE)


@app.get("/api/programs")
def programs(db=Depends(database), viewer=Depends(admin)):
    """Every program, with how many tickets it ever had."""
    used = db.execute("SELECT json_extract(ticket, '$.project_code') FROM tickets WHERE status NOT IN ('draft', 'cancelled') AND ticket != ''")
    tickets = Counter(_code(code) for (code,) in used if code)
    return [{"name": name.upper(), "tickets": tickets[_code(name)]} for name in sorted(store.words(db).projects, key=str.upper)]


@app.post("/api/programs")
def add_program(program: Program, db=Depends(database), viewer=Depends(admin)):
    _for_work(viewer, program.name)
    store.add_program(db, program.name)
    return programs(db, viewer)


@app.put("/api/programs")
def rename_program(program: Renamed, db=Depends(database), viewer=Depends(admin)):
    _for_work(viewer, program.name)
    store.rename_program(db, program.old, program.name, viewer["id"], program.join)
    return programs(db, viewer)


@app.post("/api/person")
def add_person(person: Person, db=Depends(database), viewer=Depends(super_admin)):
    _decent(person.name, person.team, person.also_called)
    return {"id": store.add_person(db, person.name, person.role, person.team, person.also_called, person.reports_to, person.reads)}


@app.put("/api/person/{person_id}")
def change_person(person_id: int, person: Person, db=Depends(database), viewer=Depends(super_admin)):
    _decent(person.name, person.team, person.also_called)
    store.change_person(db, person_id, person.name, person.role, person.team, person.also_called, person.reports_to, person.reads)
    return {"ok": True}


@app.post("/api/person/{person_id}/{action}")
def disconnect(person_id: int, action: Literal["relink", "remove"], db=Depends(database), viewer=Depends(super_admin)):
    if action == "remove" and person_id == viewer["id"]:
        raise HTTPException(409, "Ask another super admin to remove you.")
    store.disconnect(db, person_id, viewer["id"], leave=action == "remove")
    return {"ok": True}


def _let_in(db, telegram_id: int, person_id: int | None, name: str, role: str) -> None:
    if not person_id and len(name) < 2:
        raise HTTPException(422, "Type their name first.")
    _decent(name)
    with db:
        store.approve(db, telegram_id, person_id or store.add_person(db, name, role))


@app.post("/api/asking")
def approve_all(asking: list[Engineer], db=Depends(database), viewer=Depends(super_admin)):
    """Lets a crowd in as engineers. Whoever would see any ticket at once is looked at one by one: anybody can call themselves anything in Telegram."""
    joined, with_work = 0, _with_work(db)
    for one in asking:
        someone = store.person(db, one.person)
        if someone and (someone["role"] or someone["id"] in with_work):
            continue
        try:
            _let_in(db, one.id, one.person, one.name, "")
            joined += 1
        except (HTTPException, store.NotAllowed):  # they stay on the list, and the admin gets the reason when approving that one
            pass
    return {"joined": joined}


@app.post("/api/asking/{telegram_id}")
def approve(telegram_id: int, approval: Approval, db=Depends(database), viewer=Depends(super_admin)):
    _let_in(db, telegram_id, approval.person, approval.name, approval.role)
    return {"ok": True}


@app.delete("/api/asking/{telegram_id}")
def refuse(telegram_id: int, db=Depends(database), viewer=Depends(super_admin)):
    store.refuse(db, telegram_id)
    return {"ok": True}


@app.get("/export.csv")
def export(finished: bool = False, db=Depends(database), viewer=Depends(signed_in)):
    names = {p["id"]: p["name"] for p in db.execute("SELECT id, name FROM people")}
    # Excel runs cells that start with these as formulas
    safe = lambda text: f"'{text}" if str(text or "").startswith(("=", "+", "-", "@", "\t", "\r")) else text
    sheet = io.StringIO()
    rows = csv.writer(sheet)
    rows.writerow(["Ticket", "Title", "Status", "Priority", "Program", "Owner", "Raised by", "Due", "Raised", "Started", "Done", "Blocked on", "Details", "Part of", "Days taken"])
    for t in _cards(db, viewer, _visible(db, viewer)):
        if t["status"] == "cancelled" or finished and t["status"] != "done":
            continue
        days = (date.fromisoformat(t["done"][:10]) - date.fromisoformat(t["created"][:10])).days if t["done"] else None
        line = [t["number"], t["title"], store.LABELS[t["status"]], t["priority"], t["project"], names.get(t["owner"]), names[t["requester"]], t["due"]]
        rows.writerow([safe(cell) for cell in [*line, t["created"], t["started"], t["done"], t["reason"], t["details"], t["main"], days]])
    name = f"{'finished' if finished else 'tickets'}-{datetime.now(IST):%Y-%m-%d}.csv"
    return Response("\ufeff" + sheet.getvalue(), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{name}"'})


class Door(AutoHTTPProtocol):
    """Turns connections away before they fill the server, and ends those that ask for nothing."""

    def connection_made(self, transport) -> None:
        super().connection_made(transport)
        near = 0 if https() else sum(other.client and self.client and other.client[0] == self.client[0] for other in self.connections)  # a tunnel is one address
        if len(self.connections) > OPEN_AT_ONCE or near > FROM_ONE_PLACE:
            transport.abort()
        else:
            self.loop.call_later(SILENT_SECONDS, self._look, None)

    def _look(self, before) -> None:
        """`before`: the request that was answered at the last look. The same one again: nothing new was asked since."""
        idle = self.cycle is None or self.cycle.response_complete
        if idle and self.cycle is before:
            self.transport.abort()
        elif not self.transport.is_closing():
            self.loop.call_later(SILENT_SECONDS, self._look, self.cycle if idle else self)


def serve() -> None:
    """Runs for as long as the bot does, and starts again if it ever stops."""
    # access log off: it would write the sign-in links to the log
    # with a tunnel, only the tunnel may connect; plain http on the office network would expose the sign-ins
    config = uvicorn.Config(
        app, http=Door, log_level="error", ws="none", access_log=False, server_header=False,
        limit_concurrency=400,  # the ones over this are told to come back
    )  # fmt: skip
    while True:
        try:
            with socket.create_server(("127.0.0.1" if https() else "0.0.0.0", PORT)) as entrance:  # closed after a crash too, so the next try gets the port
                # Windows' default loop stops taking visitors for good if one phone drops off the Wi-Fi while connecting
                asyncio.run(uvicorn.Server(config).serve([entrance]), loop_factory=asyncio.SelectorEventLoop)
        except (SystemExit, Exception) as error:
            logging.getLogger("web").error("The dashboard stopped (%r). Is port %s already in use? Trying again.", error, PORT)
        time.sleep(2)

"""Dashboard. What each person sees and may change is decided in store.py."""

import asyncio
import csv
import gzip
import io
import json
import logging
import mimetypes
import os
import re
import secrets
import socket
import sqlite3
import time
from datetime import date, datetime
from typing import Literal

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, URLSafeTimedSerializer
from pydantic import BaseModel, ConfigDict, Field

import daily
import guard
import store
from ticket import IST, Ticket

PORT = 8000
LINK_SECONDS = 10 * 60
COOKIE_SECONDS = 30 * 24 * 3600
WAIT_SECONDS = 25  # how long a page's question may stay open; tunnels and phones cut much longer ones off
MAX_FILE = 25_000_000
CHANGES_A_MINUTE = 35  # by one person. Fewer than the 40 the server handles at once, so nobody can keep it busy alone
MAX_BODY = 65_536  # everything except files is a short form
SHOWN_INLINE = {"image/png", "image/jpeg", "image/gif", "image/webp"}  # anything else is only ever downloaded
CODE = store.HERE  # templates and static files stay here even when tests move the data

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=CODE / "static"), name="static")
app.state.bot = None  # the bot's Telegram username, set once it has connected
pages = Jinja2Templates(CODE / "templates")


@app.middleware("http")
async def protect(request: Request, call_next):
    # another website can make a browser send a form here, but not with this header
    if request.method not in ("GET", "HEAD"):
        if request.headers.get("x-board") != "1":
            return Response("Refused", status_code=403)
        if not re.fullmatch(r"/api/ticket/\d+/file", request.scope["path"]):  # add_file() checks who is asking before it reads anything
            body = bytearray()
            async for part in request.stream():
                body += part
                if len(body) > MAX_BODY:
                    return Response("Too large", status_code=413)
            request._body = bytes(body)
    response = await call_next(request)
    response.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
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
    return URLSafeTimedSerializer(file.read_text(encoding="utf-8"), salt=purpose)


def https() -> bool:
    """True when people reach the dashboard through a tunnel that ends on this PC, instead of over the office network."""
    return os.getenv("DASHBOARD_URL", "").startswith("https:")


def base_url() -> str:
    if url := os.getenv("DASHBOARD_URL"):
        return url.rstrip("/")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("8.8.8.8", 80))  # sends nothing; only asks Windows which address it would use
        return f"http://{probe.getsockname()[0]}:{PORT}"


def login_link(person: sqlite3.Row, ticket_id: int | None = None) -> str:
    return f"{base_url()}/login?t={_signer('link').dumps([person['id'], person['session'], ticket_id])}"


def database():
    db = store.open_db()
    try:
        yield db
    finally:
        db.close()


def _person(db, purpose: str, text: str, seconds: int) -> tuple:
    """Who a link or cookie was made for, checked against the people list every time. Raises 401 if it no longer counts."""
    try:
        person_id, session, *rest = _signer(purpose).loads(text, max_age=seconds)
    except (BadSignature, TypeError, ValueError):  # the last two: made by an older version
        raise HTTPException(401)
    person = store.person(db, person_id)
    if not person or person["session"] != session or person["telegram_id"] is None:  # signed out, or a lost phone cut off
        raise HTTPException(401)
    return person, *rest


def signed_in(request: Request, db=Depends(database)):
    viewer = _person(db, "cookie", request.cookies.get("who", ""), COOKIE_SECONDS)[0]
    if request.method != "GET" and guard.too_many(("web", viewer["id"]), CHANGES_A_MINUTE):
        raise HTTPException(429, "That's a lot at once. Please wait a minute.")
    return viewer


def admin(viewer=Depends(signed_in)):
    if not store.full(viewer):
        raise HTTPException(403, "Only admins can do that.")
    return viewer


SIGN_IN = "Send /dashboard to the bot in Telegram and open the link it gives you."


def _message(request: Request, text: str) -> HTMLResponse:
    return pages.TemplateResponse(request, "message.html", {"text": text}, status_code=401)


@app.get("/login")
def login(request: Request, t: str = "", db=Depends(database)):
    try:
        person, ticket_id = _person(db, "link", t, LINK_SECONDS)
    except HTTPException:
        return _message(request, f"This link has expired. {SIGN_IN}")
    reply = RedirectResponse(f"/?ticket={ticket_id}" if ticket_id else "/", status_code=303)
    cookie = _signer("cookie").dumps([person["id"], person["session"]])
    reply.set_cookie("who", cookie, max_age=COOKIE_SECONDS, httponly=True, samesite="lax", secure=https())
    return reply


@app.post("/logout")
def logout(response: Response, db=Depends(database), viewer=Depends(signed_in)):
    store.sign_out(db, viewer["id"])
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


def _visible(db, viewer) -> list:
    # shortcut: every ticket goes to the browser, add paging when there are more than about 5,000
    # a cancelled ticket stays, so it can be reopened; a draft that was dropped before sending never was one
    was_sent = "(assigned_at IS NOT NULL OR EXISTS (SELECT 1 FROM history WHERE ticket_id = tickets.id AND kind = 'raised'))"
    shown = f"status != 'draft' AND ticket != '' AND (status != 'cancelled' OR {was_sent})"
    return db.execute(f"SELECT * FROM tickets WHERE {shown} AND {store.SEES}", store.sees(viewer, reading=True)).fetchall()


def _cards(db, rows: list, seen: set[int]) -> list[dict]:
    """`seen`: the tickets this person sees. Someone who sees only a subticket isn't told that it is part of something."""
    parts = store.progress(db)
    return [_card(row) | {"parent": row["parent_id"] if row["parent_id"] in seen else None, "parts": parts.get(row["id"])} for row in rows]


def _card(row) -> dict:
    ticket = Ticket.model_validate_json(row["ticket"])
    return {
        "id": row["id"], "status": row["status"], "title": ticket.title, "details": ticket.details,
        "project": (ticket.project_code or "").upper(), "priority": ticket.priority, "due": ticket.due_date,
        "owner": row["owner_id"], "requester": row["requester_id"], "reason": row["blocked_reason"],
        "created": row["created_at"], "assigned": row["assigned_at"], "started": row["started_at"],
        "done": row["done_at"] or (row["updated_at"] if row["status"] == "done" else None), "updated": row["updated_at"] or row["created_at"],
    }  # fmt: skip


def _version(db, viewer) -> str:
    """Changes whenever anything on this person's page would, and not for the rest, or every ticket would redraw everybody's page."""
    mine = f"SELECT id FROM tickets WHERE {store.SEES}"
    theirs = f"ticket_id IN ({mine} UNION SELECT id FROM tickets WHERE parent_id IN ({mine}))"  # a main ticket shows how far its subtickets are
    last = db.execute(f"SELECT max(id) FROM history WHERE {theirs}", store.sees(viewer, reading=True)).fetchone()[0]
    team = [tuple(row) for row in db.execute("SELECT id, active, role, team, name, also_called, telegram_id FROM people")]
    asking = db.execute("SELECT count(*) FROM pending WHERE NOT refused").fetchone()[0]
    unsent = db.execute(f"SELECT count(*) FROM outbox WHERE sent_at IS NULL AND {theirs}", store.sees(viewer, reading=True)).fetchone()[0]
    news = tuple(db.execute("SELECT count(*), max(id) FROM outbox WHERE person_id = ? AND read_at IS NULL", (viewer["id"],)).fetchone())
    return f"{last}-{hash(tuple(team))}-{asking}-{unsent}-{news[0]}.{news[1]}-{datetime.now(IST).date()}"


@app.get("/api/board")
async def board(request: Request, version: str = "", db=Depends(database), viewer=Depends(signed_in)):
    """Answers as soon as there is something the page doesn't show yet, so the page never has to keep asking."""
    seen = None
    for _ in range(int(WAIT_SECONDS / 0.25)):
        if (changed := db.execute("PRAGMA data_version").fetchone()[0]) != seen:  # costs next to nothing
            seen = changed
            if (latest := _version(db, viewer)) != version:
                # packed: with a thousand tickets this is over half a megabyte, too much for a phone at each change
                packed = await asyncio.to_thread(lambda: gzip.compress(json.dumps(_everything(db, signed_in(request, db), latest), default=str).encode(), 1))
                return Response(packed, media_type="application/json", headers={"Content-Encoding": "gzip"})
        await asyncio.sleep(0.25)
    return Response(status_code=204)


def _everything(db, viewer, version: str) -> dict:
    rows = _visible(db, viewer)
    tickets = _cards(db, rows, {row["id"] for row in rows})
    is_admin, reads_all, gives = store.full(viewer), store.may_raise(viewer), {p["id"] for p in store.takers(db, viewer)}
    on_them = {viewer["id"]} | {ticket[who] for ticket in tickets for who in ("owner", "requester")}
    seen = {ticket["id"] for ticket in tickets}  # whoever wrote on one of these needs a name too
    on_them |= {row["person_id"] for row in db.execute("SELECT DISTINCT ticket_id, person_id FROM history") if row["ticket_id"] in seen}
    team = [
        {"id": p["id"], "name": p["name"], "team": p["team"], "role": store.level(p), "active": bool(p["active"]), "joined": p["telegram_id"] is not None}
        for p in db.execute("SELECT * FROM people ORDER BY name")
        if reads_all or p["id"] in on_them
    ]
    return {
        "version": version,
        "me": {"id": viewer["id"], "name": viewer["name"], "role": store.level(viewer), "admin": is_admin, "raises": reads_all, "gives": sorted(gives)},
        "today": datetime.now(IST).date(), "first": daily.in_order(db, viewer["id"], datetime.now(IST).date()), "people": team, "tickets": tickets, "recent": _recent(db, viewer, tickets), "news": _news(db, viewer, tickets),
        "projects": sorted({ticket["project"] for ticket in tickets if ticket["project"]} | (set(store.words(db).projects) if reads_all else set())),
        "busy": store.BUSY, "overloaded": store.OVERLOADED,
        "asking": db.execute("SELECT count(*) FROM pending WHERE NOT refused").fetchone()[0] if is_admin else 0,
    }  # fmt: skip


def _recent(db, viewer, tickets: list[dict]) -> list[dict]:
    """The last things that happened, and the last on tickets they raised, for a project manager's own page."""
    seen = {ticket["id"]: ticket["requester"] == viewer["id"] for ticket in tickets}
    recent, own = [], 0
    for row in db.execute("SELECT * FROM history ORDER BY id DESC LIMIT 500"):
        if row["ticket_id"] in seen and (len(recent) < 15 or seen[row["ticket_id"]] and own < 15):
            own += seen[row["ticket_id"]]
            recent.append({"ticket": row["ticket_id"], "who": row["person_id"], "at": row["at"], "kind": row["kind"], "text": row["text"]})
    return recent


def _news(db, viewer, tickets: list[dict]) -> list[dict]:
    """One line for each ticket with something they haven't seen, newest first."""
    titles = {ticket["id"]: ticket["title"] for ticket in tickets}
    names = {p["id"]: p["name"] for p in db.execute("SELECT id, name FROM people")}
    news = {}
    for row in store.unread(db, viewer["id"]):
        ticket_id = row["ticket_id"]
        if ticket_id is None or ticket_id in news:  # news about the team shows on the Team page
            continue
        if ticket_id in titles:
            who, line = row["who"], _happened(row, names.get(row["who"], "Someone"), viewer["name"])
        elif row["message"]:  # no longer theirs to see: only what they were told at the time
            who, line = None, row["message"]
        else:
            continue
        news[ticket_id] = {"id": row["id"], "ticket": ticket_id, "title": titles.get(ticket_id), "who": who, "line": line, "at": row["at"]}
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
        for start, words in (("moved it to Done", "finished this"), ("moved it to Cancelled", "cancelled this"), ("moved it to Blocked", "marked this blocked")):
            if text.startswith(start):
                return f"{who} {words}{text.removeprefix(start)}"
    return f"{who} {text}" if text else "There is news on this ticket"


def _find(db, viewer, ticket_id: int):
    row = store.get(db, ticket_id)
    if not row or row["status"] == "draft" or not row["ticket"] or not store.may_read(db, viewer, row):
        raise HTTPException(404, "Ticket not found.")  # the same answer either way, so nobody learns it exists
    return row


def _part_in(db, viewer, ticket_id: int) -> None:
    if not store.may_see(db, viewer, _find(db, viewer, ticket_id)):
        raise HTTPException(403, "You can read this ticket, but only the people on it and admins can write here.")


@app.get("/api/ticket/{ticket_id}")
def ticket(ticket_id: int, db=Depends(database), viewer=Depends(signed_in)):
    row = _find(db, viewer, ticket_id)
    history = db.execute(
        """SELECT person_id AS who, at, kind, text, files.id AS file FROM history LEFT JOIN files ON history_id = history.id
           WHERE history.ticket_id = ? ORDER BY history.id""",
        (ticket_id,),
    )
    last = db.execute(
        "SELECT sent_at, problem FROM outbox WHERE ticket_id = ? AND person_id = ? AND text IS NULL ORDER BY id DESC", (ticket_id, row["owner_id"])
    ).fetchone()
    # once the owner has the ticket in their chat, a later change still on its way is nothing to warn about
    waiting = last and not last["sent_at"] and not store.card(db, ticket_id, row["owner_id"])
    undelivered = last and row["status"] in store.OPEN and ("waiting" if waiting else "blocked" if last["problem"] else None)
    tells = [p["name"] for p in store.thread(db, ticket_id) if p["id"] != viewer["id"] and p["telegram_id"] is not None]
    near = [other for other in _visible(db, viewer) if ticket_id == other["parent_id"] or row["parent_id"] == other["id"]]
    card, *others = _cards(db, [row, *near], {other["id"] for other in near} | {ticket_id})
    return {
        **card, "tells": tells, "said": row["source"], "history": [dict(line) for line in history], "undelivered": undelivered or None,
        "subtickets": [other for other in others if other["parent"] == ticket_id],
        "may_edit": store.may_edit(viewer, row), "may_write": store.may_see(db, viewer, row), "may_split": store.may_split(viewer, row),
    }  # fmt: skip


@app.get("/api/file/{file_id}")
def read_file(file_id: int, db=Depends(database), viewer=Depends(signed_in)):
    file = db.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
    if not file:
        raise HTTPException(404, "File not found.")
    _find(db, viewer, file["ticket_id"])
    kind = mimetypes.guess_type(file["name"])[0]
    inline = kind in SHOWN_INLINE
    return FileResponse(
        store.HERE / "files" / str(file_id), filename=file["name"],
        media_type=kind if inline else "application/octet-stream", content_disposition_type="inline" if inline else "attachment",
    )  # fmt: skip


# --- what the page can change -----------------------------------------------


class Fields(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    details: str = Field(max_length=8000)
    owner: int | None
    project: str = Field(max_length=40)
    priority: Literal["P0", "P1", "P2", "P3"] | None
    due: date | None


class New(Fields):
    parent: int | None = None  # the ticket this is a part of


class Status(BaseModel):
    status: Literal["assigned", "in_progress", "blocked", "done", "cancelled"]
    reason: str = Field("", max_length=1000)


class Comment(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


class Seen(BaseModel):
    ticket: int | None  # None: everything. It must be said, so an empty request clears nothing


def _for_work(*texts: str, new_ticket: bool = False) -> None:
    """Stops what doesn't belong on the board, with the reason, before anything of it is saved."""
    kind = guard.judge("\n".join(filter(None, texts)))
    if kind == "unchecked":
        raise HTTPException(503, guard.UNCHECKED)
    if kind == "offensive" or kind == "personal" and new_ticket:
        raise HTTPException(422, guard.OFFENSIVE if kind == "offensive" else guard.PERSONAL)


def _as_ticket(db, fields: Fields) -> tuple[Ticket, object]:
    owner = store.person(db, fields.owner)
    if fields.owner and not owner:
        raise HTTPException(422, "That person is no longer on the team.")
    ticket = Ticket(
        title=fields.title.strip(), details=fields.details.strip(), owner=owner["name"] if owner else None,
        project_code=fields.project.strip() or None, priority=fields.priority, due_date=fields.due,
    )  # fmt: skip
    return ticket, owner


@app.post("/api/ticket")
def add(fields: New, db=Depends(database), viewer=Depends(signed_in)):
    if fields.parent and not store.may_split(viewer, _find(db, viewer, fields.parent)):
        raise HTTPException(403, "You can't add a subticket to this ticket.")
    if not fields.parent and not store.may_raise(viewer):
        raise HTTPException(403, "Only admins and project managers can raise tickets.")
    ticket, owner = _as_ticket(db, fields)
    if owner and not store.may_give(db, viewer, owner):
        raise store.NotAllowed(f"You can't give tickets to {owner['name']}.")
    owner = owner or store.owner_for(db, viewer, None)
    if not owner and viewer["role"] == "manager":
        raise store.NotAllowed("Choose which admin it goes to.")
    _for_work(ticket.title, ticket.details, ticket.project_code, new_ticket=True)
    with db:
        ticket_id = store.add_draft(db, viewer["id"], f"{ticket.title}. {ticket.details}", 0, fields.parent)
        store.update(db, ticket_id, ticket=ticket.model_dump_json())
        store.confirm(db, ticket_id)
        if owner:
            store.assign(db, ticket_id, owner, viewer["id"])
    return {"id": ticket_id}


@app.put("/api/ticket/{ticket_id}")
def change(ticket_id: int, fields: Fields, db=Depends(database), viewer=Depends(signed_in)):
    row = _find(db, viewer, ticket_id)
    if not store.may_edit(viewer, row):
        raise HTTPException(403, "Only the person who raised this ticket, or an admin, can edit it.")
    after, owner = _as_ticket(db, fields)
    before = Ticket.model_validate_json(row["ticket"])
    if (after.title, after.details, after.project_code) != (before.title, before.details, before.project_code):
        _for_work(after.title, after.details, after.project_code)
    store.edit(db, ticket_id, after, viewer["id"], owner=owner)
    return {"ok": True}


@app.post("/api/ticket/{ticket_id}/status")
def move(ticket_id: int, new: Status, db=Depends(database), viewer=Depends(signed_in)):
    row = _find(db, viewer, ticket_id)
    if not store.may_move(viewer, row, new.status):
        raise HTTPException(403, "Only the person who does this ticket, or an admin, can change that. Write them a message instead.")
    if not row["owner_id"] and new.status != "cancelled":
        raise HTTPException(409, "Choose who should do it first.")
    if new.reason.strip():
        _for_work(new.reason)
    store.set_status(db, ticket_id, new.status, viewer["id"], new.reason.strip() or None)
    return {"ok": True}


@app.post("/api/ticket/{ticket_id}/comment")
def comment(ticket_id: int, words: Comment, db=Depends(database), viewer=Depends(signed_in)):
    _part_in(db, viewer, ticket_id)
    _for_work(words.text)
    store.comment(db, ticket_id, words.text.strip(), viewer["id"])
    return {"ok": True}


@app.post("/api/ticket/{ticket_id}/file")
async def add_file(ticket_id: int, request: Request, name: str = "file", db=Depends(database), viewer=Depends(signed_in)):
    _part_in(db, viewer, ticket_id)
    contents = bytearray()
    async for part in request.stream():
        contents += part
        if len(contents) > MAX_FILE:
            raise HTTPException(413, "Files can be up to 25 MB.")
    await asyncio.to_thread(store.add_file, db, ticket_id, name, bytes(contents), viewer["id"])  # looking at a picture takes a moment
    return {"ok": True}


@app.post("/api/read")
def read(seen: Seen, db=Depends(database), viewer=Depends(signed_in)):
    store.mark_read(db, viewer["id"], seen.ticket)  # only ever their own news
    return {"ok": True}


# --- the team ---------------------------------------------------------------


class Person(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=2, max_length=80)
    role: Literal[store.ROLES] = ""
    team: str = Field("", max_length=60)
    also_called: str = Field("", max_length=300)


class RequestsTo(BaseModel):
    person: int | None  # None: project managers choose an admin for each ticket


class Approval(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    person: int | None = None  # someone already on the list, or
    name: str = Field("", max_length=80)  # a new name
    role: Literal[store.ROLES] = ""


@app.exception_handler(store.NotAllowed)
def not_allowed(request: Request, error: store.NotAllowed):
    return JSONResponse({"detail": str(error)}, status_code=409)


@app.get("/api/team")
def team(db=Depends(database), viewer=Depends(admin)):
    link = lambda p: f"https://t.me/{app.state.bot}?start={p['invite_code']}" if app.state.bot and p["invite_code"] else None
    everyone = store.people(db)
    free = [p for p in everyone if p["telegram_id"] is None]
    asking = db.execute("SELECT telegram_id AS id, name, username, at FROM pending WHERE NOT refused ORDER BY at")
    return {
        "people": [{key: p[key] for key in ("id", "name", "team", "also_called")} | {"role": store.level(p), "joined": p["telegram_id"] is not None, "link": link(p)} for p in everyone],
        # `like`: who on the list this may be, so nobody ends up on it twice
        "asking": [dict(row) | {"like": like["id"] if (like := store.match(free, row["name"])) else None} for row in asking],
        "invite": f"https://t.me/{app.state.bot}" if app.state.bot else None,
        "requests_to": next((p["id"] for p in everyone if p["role"] == "head"), None),
    }  # fmt: skip


def _decent(*texts: str) -> None:
    if guard.bad_words(" ".join(texts)):
        raise HTTPException(422, guard.OFFENSIVE)


@app.post("/api/person")
def add_person(person: Person, db=Depends(database), viewer=Depends(admin)):
    _decent(person.name, person.team, person.also_called)
    return {"id": store.add_person(db, person.name, person.role, person.team, person.also_called)}


@app.put("/api/person/{person_id}")
def change_person(person_id: int, person: Person, db=Depends(database), viewer=Depends(admin)):
    _decent(person.name, person.team, person.also_called)
    store.change_person(db, person_id, person.name, person.role, person.team, person.also_called)
    return {"ok": True}


@app.put("/api/requests-to")
def requests_to(chosen: RequestsTo, db=Depends(database), viewer=Depends(admin)):
    store.give_requests_to(db, chosen.person)
    return {"ok": True}


@app.post("/api/person/{person_id}/{action}")
def disconnect(person_id: int, action: Literal["relink", "remove"], db=Depends(database), viewer=Depends(admin)):
    if action == "remove" and person_id == viewer["id"]:
        raise HTTPException(409, "Ask another admin to remove you.")
    store.disconnect(db, person_id, viewer["id"], leave=action == "remove")
    return {"ok": True}


@app.post("/api/asking/{telegram_id}")
def approve(telegram_id: int, approval: Approval, db=Depends(database), viewer=Depends(admin)):
    if not approval.person and len(approval.name) < 2:
        raise HTTPException(422, "Type their name first.")
    _decent(approval.name)
    with db:
        store.approve(db, telegram_id, approval.person or store.add_person(db, approval.name, approval.role))
    return {"ok": True}


@app.delete("/api/asking/{telegram_id}")
def refuse(telegram_id: int, db=Depends(database), viewer=Depends(admin)):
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
    seen = _visible(db, viewer)
    for t in _cards(db, seen, {row["id"] for row in seen}):
        if finished and t["status"] != "done":
            continue
        days = (date.fromisoformat(t["done"][:10]) - date.fromisoformat(t["created"][:10])).days if t["done"] else None
        line = [t["id"], t["title"], store.LABELS[t["status"]], t["priority"], t["project"], names.get(t["owner"]), names[t["requester"]], t["due"]]
        rows.writerow([safe(cell) for cell in [*line, t["created"], t["started"], t["done"], t["reason"], t["details"], t["parent"], days]])
    name = f"{'finished' if finished else 'tickets'}-{datetime.now(IST):%Y-%m-%d}.csv"
    return Response("\ufeff" + sheet.getvalue(), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{name}"'})


def serve() -> None:
    """Runs for as long as the bot does, and starts again if it ever stops."""
    # access log off: it would write the sign-in links to the log
    # with a tunnel, only the tunnel may connect; plain http on the office network would expose the sign-ins
    config = uvicorn.Config(app, host="127.0.0.1" if https() else "0.0.0.0", port=PORT, log_level="warning", access_log=False)
    while True:
        try:
            # Windows' default loop stops taking visitors for good if one phone drops off the Wi-Fi while connecting
            asyncio.run(uvicorn.Server(config).serve(), loop_factory=asyncio.SelectorEventLoop)
        except (SystemExit, OSError) as error:
            logging.getLogger("web").error("The dashboard stopped (%s). Is port %s already in use? Trying again.", error, PORT)
        time.sleep(2)

"use strict";
// Work board. The server decides what this person may see; this file only draws it.

const LABELS = { new: "No owner", assigned: "To do", in_progress: "In progress", blocked: "Blocked", done: "Done", cancelled: "Deleted" };
const TONES = { new: "var(--soft)", assigned: "var(--todo)", in_progress: "var(--doing)", blocked: "var(--stuck)", done: "var(--done)", cancelled: "var(--soft)" };
const PRIORITY = { P0: "Critical", P1: "High", P2: "Medium", P3: "Low" };
const ROLES = { "": "Engineer", manager: "Project manager", admin: "Admin", super: "Super admin" };
const READS = { "": "What their level allows", all: "Everyone's tickets", own: "Only their own and their team's" };
const OPEN = ["new", "assigned", "in_progress", "blocked"];
const DONE_SHOWN = 20;
const KEPT = 7; // days a finished ticket stays on the board
const QUIET = 14; // days until a program with nothing left to do leaves the start page
const LIST_SHOWN = 200;
const SMALL = new Set("the a an of on in for to and is it its".split(" ")); // words that say nothing about a title, as in bot.py
const $ = (id) => document.getElementById(id);
const COMPANY = document.title;

let data = null; // the last answer from /api/board
let sort = { by: "due", down: false };
let month = null; // first day of the month on show
let unfolded = false; // the filters, on a phone
let whole = false; // every row of a long list
const calm = matchMedia("(prefers-reduced-motion: reduce)");

// --- building the page ------------------------------------------------------

/** h("p.soft", {onclick}, "text", child): text is always inserted as text, so nothing in a ticket can run. */
function h(tag, attributes, ...children) {
  if (attributes instanceof Node || typeof attributes !== "object" || Array.isArray(attributes)) [children, attributes] = [[attributes, ...children], {}];
  const [name, ...classes] = tag.split(".");
  const element = document.createElement(name || "div");
  element.classList.add(...classes);
  for (const [key, value] of Object.entries(attributes || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith("on")) element.addEventListener(key.slice(2), value);
    else if (key === "class") element.classList.add(...value.split(" ").filter(Boolean));
    else if (key === "style") for (const [property, setting] of Object.entries(value)) element.style.setProperty(property, setting);
    else element.setAttribute(key, value === true ? "" : value);
  }
  element.append(...children.flat(3).filter((child) => child !== null && child !== undefined && child !== false));
  return element;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", `#i-${name}`);
  svg.setAttribute("class", "i");
  svg.setAttribute("aria-hidden", "true");
  svg.append(use);
  return svg;
}

function drawing(viewBox, className, paths) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", viewBox);
  svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("aria-hidden", "true");
  if (className) svg.setAttribute("class", className);
  for (const [tag, attributes] of paths) {
    const part = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [key, value] of Object.entries(attributes)) part.setAttribute(key, value);
    svg.append(part);
  }
  return svg;
}

// --- facts about people, tickets and dates ----------------------------------

const person = (id) => data.people.find((someone) => someone.id === id);
const nameOf = (id) => person(id)?.name ?? "Former member";
const day = (iso) => new Date(`${iso.slice(0, 10)}T00:00:00`);
const today = () => day(data.today);
const isoDay = (date) => `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
const addDays = (date, days) => new Date(date.getFullYear(), date.getMonth(), date.getDate() + days);
const monday = (date) => addDays(date, -((date.getDay() + 6) % 7));
const isOpen = (ticket) => OPEN.includes(ticket.status);
const isLate = (ticket) => isOpen(ticket) && ticket.due && ticket.due < data.today;
const daysSince = (iso) => Math.round((today() - day(iso)) / 864e5);
/** Finished a while ago: off the board. It stays on the Finished page for good. */
const filed = (ticket) => ticket.status === "done" && daysSince(ticket.done) >= KEPT;
const longDate = (iso) => day(iso).toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" });
/** With the year if it is far away: "20 Dec" alone would be read as this year's. */
const shortDate = (iso) => day(iso).toLocaleDateString("en-IN", { day: "numeric", month: "short", year: Math.abs(day(iso) - today()) > 300 * 864e5 ? "numeric" : undefined });
/** The first day that can be chosen: today, or the day it already has if that is over. */
const firstDue = (ticket) => (ticket?.due && ticket.due < data.today ? ticket.due : data.today);
const weekDate = (iso) => `${day(iso).toLocaleDateString("en-GB", { weekday: "short" })} ${day(iso).getDate()} ${day(iso).toLocaleDateString("en-GB", { month: "short" })}`;
const awayTill = (someone) => `Away till ${shortDate(someone.away)}`;
/** A warning for whoever is about to give them work, which it never stops. `due`: when the ticket is due. */
function leaveNote(someone, due) {
  if (someone?.away) return `${someone.name} is away till ${weekDate(someone.away)}.`;
  const [first, last] = someone?.leave || [];
  if (!due || !first || due < first || due > last) return "";
  return `${someone.name} is away ${first === last ? `on ${weekDate(first)}` : `from ${weekDate(first)} to ${weekDate(last)}`}.`;
}
const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;
/** What a blocked ticket waits for, and for how many working days once it is more than today. */
const waitsOn = (ticket) => ticket.stuck ? `Blocked for ${plural(ticket.stuck, "day")}: ${ticket.reason || "no reason given yet"}` : ticket.reason || "No reason given yet";
/** Without subtickets whose main ticket is in there too: that one stands for them, so nothing is shown or counted twice. */
const outer = (tickets) => { const ids = new Set(tickets.map((ticket) => ticket.id)); return tickets.filter((ticket) => !ids.has(ticket.parent)); };
/** ATLAS-15, or #15 without a program. A subticket stands behind its main ticket, and the program is said once: ATLAS-14 › 15 */
const partOf = (ticket) => `${ticket.main} › ${ticket.project && ticket.main === `${ticket.project}-${ticket.parent}` ? ticket.id : ticket.number}`;
const idOf = (ticket) => h("span.id", ticket.parent && { "data-tip": `Part of ${ticket.main}` }, ticket.parent ? partOf(ticket) : ticket.number);
const numberOf = (id) => data.tickets.find((ticket) => ticket.id === id)?.number || `#${id}`;

/** How far a ticket's subtickets are: one small block for each, and the words. */
/** Every subticket is done, so somebody only has to look at it and close it. */
const ready = (ticket) => isOpen(ticket) && ticket.parts?.done > 0 && ticket.parts.done === ticket.parts.total;

/** One tap to close it, for those who may. It stands on cards that react to a press themselves. */
function closing(ticket) {
  const alone = (event) => event.stopPropagation();
  return ready(ticket) && mayMove(ticket, "done") && h("button.btn.go", { "data-id": `close-${ticket.id}`, onpointerdown: alone, onkeydown: alone, onclick: (event) => (alone(event), changeStatus(ticket, "done")) }, icon("check"), "Move to Done");
}

function progress(ticket) {
  if (!ticket.parts) return null;
  const { total, done, blocked } = ticket.parts;
  return h(".parts", { class: ready(ticket) ? "ready" : "" }, h("span.blocks", { "aria-hidden": "true" }, Array.from({ length: total }, (_, i) => h("i", { class: i < done ? "done" : i < done + blocked ? "blocked" : "" }))),
    h("span", ready(ticket) ? (total > 1 ? `All ${total} subtickets done` : "Its subticket is done") : `${done} of ${total} done`), blocked > 0 && h("span.stuck", `${blocked} blocked`));
}

function dueText(ticket) {
  if (!ticket.due) return "No due date";
  const days = Math.round((day(ticket.due) - today()) / 864e5);
  if (!isOpen(ticket)) return `Due ${shortDate(ticket.due)}`;
  if (days < 0) return `${plural(-days, "day")} late`;
  return days === 0 ? "Due today" : days === 1 ? "Due tomorrow" : `Due ${shortDate(ticket.due)}`;
}

function ago(iso) {
  const minutes = Math.round((Date.now() - new Date(iso)) / 6e4);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  if (minutes < 1440) return `${plural(Math.round(minutes / 60), "hour")} ago`;
  return new Date(iso).toLocaleString("en-IN", { day: "numeric", month: "short", hour: "numeric", minute: "2-digit" });
}

/** "5 min ago", kept right by the clock at the end of this file. */
const since = (iso) => h("time", { "data-at": iso }, ago(iso));

const initials = (name) => name.split(/\s+/).map((part) => part[0]).slice(0, 2).join("").toUpperCase();
/** One person in a menu. The face is drawn by the style sheet, so a phone's own list shows only the words. */
const personOption = ({ id, name }, selected, more = "") => h("option", { value: id, selected, "data-face": initials(name) }, name + more);

function face(id, className = "") {
  if (!id) return h("span.face.none", { class: className, "data-tip": "Nobody yet" }, "?");
  const name = nameOf(id);
  return h("span.face", { class: className, "data-tip": name, "aria-label": name, role: "img" }, initials(name));
}

const tag = ({ priority }) => priority && h("span.tag", { class: priority, "data-tip": `${PRIORITY[priority]} priority`, "aria-label": `${priority}, ${PRIORITY[priority]} priority`, role: "img" }, priority);

const statusChip = (status, why) => h("span.chip.state", { class: status, style: { "--tone": TONES[status] }, "data-tip": why }, LABELS[status]);
const dueChip = (ticket) => ticket.due && h("span.chip.when", { class: isLate(ticket) ? "late" : "" }, dueText(ticket));

// --- where we are: kept in the address, so Back and bookmarks work ----------

function place() {
  const [view, query] = location.hash.slice(2).split("?");
  const filters = Object.fromEntries(new URLSearchParams(query));
  const allowed = Object.hasOwn(VIEWS, view) && (!data || mayOpen(view));
  if (data && filters.project !== "none" && !data.projects.includes(filters.project)) delete filters.project; // renamed since, and an empty page would look like lost tickets
  return { view: allowed ? view : "overview", ...filters };
}

const reader = () => data.me.role === "manager";
const lead = () => data.me.role === "admin";
/** What they raised, do or passed on, with its subtickets. For an admin also what their team does. */
const own = (ticket) => ticket.near;
/** The page starts with these. `all` in the address is "1" for everyone's, and "me" where an admin leaves out their team. */
const everyones = () => place().all === "1";
const chosen = (ticket) => everyones() || (lead() && place().all === "me" ? ticket.mine : own(ticket));
/** Deleted tickets are on one page only: Tickets, Deleted. */
const deleted = () => place().view === "list" && place().gone === "1";
const inView = () => everyTicket().filter((ticket) => chosen(ticket) && (ticket.status === "cancelled") === deleted());
/** For links that lead to somebody else's tickets. */
const widely = () => ({ all: data.me.reads_all ? "1" : "" });

let older = null; // finished or cancelled long ago: not sent with every change, fetched for the pages that look back
let olderAt = 0;
const looksBack = () => ["list", "finished"].includes(place().view) || (place().view === "calendar" && month && month < new Date(today().getFullYear(), today().getMonth(), 1));

function everyTicket() {
  if (!looksBack()) return data.tickets;
  if (Date.now() - olderAt > 60000) loadOlder();
  if (!older) return data.tickets;
  const live = new Set(data.tickets.map((ticket) => ticket.id));
  return data.tickets.concat(older.filter((ticket) => !live.has(ticket.id)));
}

async function loadOlder() {
  olderAt = Date.now(); // also while it is on its way, so it is asked for once
  const answer = await request("/api/older", { signal: AbortSignal.timeout(60000) });
  if (answer) older = answer;
  else olderAt = 0;
  if (answer && looksBack()) update();
}
const olderNote = () => !older && h("p.small.soft", "Loading the older tickets…");

function go(view, filters = {}) {
  const query = new URLSearchParams(Object.entries({ all: place().all, ...filters }).filter(([, value]) => value)).toString();
  location.hash = `/${view}${query ? `?${query}` : ""}`;
}

function setFilter(changes, replace) {
  const { view, ...filters } = place();
  const query = new URLSearchParams(Object.entries({ ...filters, ...changes }).filter(([, value]) => value)).toString();
  const address = `#/${view}${query ? `?${query}` : ""}`;
  if (replace) history.replaceState(null, "", address), draw();
  else location.hash = address.slice(1);
}

const textOf = (ticket) => `#${ticket.id} ${ticket.number} ${ticket.title} ${ticket.details} ${ticket.project} ${ticket.owner ? nameOf(ticket.owner) : ""}`.toLowerCase();

function shown() {
  const { q = "", owner, project, priority, due, raised, when } = place();
  const words = q.toLowerCase().split(/\s+/).filter(Boolean);
  const week = isoDay(addDays(monday(today()), 6)), from = { week: isoDay(monday(today())), month: `${data.today.slice(0, 7)}-01`, year: `${data.today.slice(0, 4)}-01-01` }[when];
  return inView().filter((ticket) => {
    const text = textOf(ticket);
    return (
      words.every((word) => text.includes(word)) &&
      (!owner || String(ticket.owner ?? "none") === owner) &&
      (!project || (ticket.project || "none") === project) &&
      (!priority || (ticket.priority || "none") === priority) &&
      (!raised || (raised === "self" ? ticket.self : ticket.requester === data.me.id)) &&
      (!from || (ticket.done && ticket.done.slice(0, 10) >= from)) &&
      (!due || (due === "late" ? isLate(ticket) : due === "week" ? isOpen(ticket) && ticket.due && ticket.due <= week : !ticket.due))
    );
  });
}

/** Above the filters, for whoever may see more than their own tickets. */
function viewSwitch() {
  const now = everyones() ? "1" : lead() && place().all === "me" ? "me" : "";
  const choice = (all, text) => h("button", { "aria-pressed": String(now === all), "data-id": `all-${all}`, onclick: () => setFilter({ all, owner: "" }) }, text);
  const says = { me: "What you raised, do or passed on", "": reader() ? "What you raised" : lead() ? "Your own and your team's tickets" : "What you raised, do or passed on", 1: `${lead() ? "Your team's" : "Yours"} are marked.${data.me.super ? "" : " The others are to look at only."}` };
  return (data.me.reads_all || lead()) && h(".switch", h(".pick", { role: "group", "aria-label": "Whose tickets" }, lead() && choice("me", "Mine"), choice("", reader() ? "My requests" : lead() ? "My team's" : "Mine"), data.me.reads_all && choice("1", "Everyone's")),
    h("span.small.soft", says[now]));
}

/** `log`: for the Finished page, where dates and priorities no longer matter but when it was does. */
function filterBar(log = false) {
  const now = place();
  const choose = (key, all, options) =>
    h("select", { name: key, "aria-label": all, class: now[key] ? "on" : "", onchange: (event) => setFilter({ [key]: event.target.value }) },
      h("option", { value: "" }, all), options.map((one) => (one.name ? personOption(one, now[key] === String(one.id)) : h("option", { value: one[0], selected: now[key] === one[0] }, one[1]))));
  const active = ["owner", "project", "priority", "due", "raised", "when", "gone", "q"].some((key) => now[key]);
  return [viewSwitch(), h(".filters", { class: unfolded ? "open" : "" },
    h(".search", icon("search"), h("input", { id: "search", name: "search", type: "search", placeholder: "Search tickets", "aria-label": "Search tickets", value: now.q || "", oninput: (event) => setFilter({ q: event.target.value }, true) })),
    h("button.btn.fold", { "aria-expanded": String(unfolded), "aria-label": "Filters", onclick: () => { unfolded = !unfolded; draw(); } }, icon("filter"), h("span", "Filter")),
    data.me.raises && choose("owner", "Anyone", [["none", "No owner"], ...data.people]),
    choose("project", "Any program", [...data.projects.map((code) => [code, code]), ["none", "No program"]]),
    log && choose("when", "Any time", [["week", "This week"], ["month", "This month"], ["year", "This year"]]),
    !log && choose("priority", "Any priority", [...Object.entries(PRIORITY).map(([code, text]) => [code, `${code} ${text}`]), ["none", "Not set"]]),
    !log && choose("due", "Any due date", [["late", "Overdue"], ["week", "Due this week"], ["none", "No due date"]]),
    (data.me.directs || everyones()) && choose("raised", "Raised by anyone", [data.me.directs && ["me", "Raised by me"], ["self", "Self-added"]].filter(Boolean)),
    active && h("button.btn", { onclick: () => go(now.view) }, icon("close"), "Clear"))];
}

function heading(title, ...extra) {
  return h(".top", h("h1", title), extra);
}

// --- the start page: one for each level --------------------------------------

function overview() {
  return !data.me.raises ? myWork() : [viewSwitch(), ...(data.me.directs || everyones() ? everything() : myRequests())];
}

/** The top of the start page: a greeting, the day in one sentence, the five numbers and the scope. */
function deck(sums) {
  const hour = new Date().getHours();
  return h(".deck.rise", h("header.hero", h("h1", `Good ${hour < 12 ? "morning" : hour < 17 ? "afternoon" : "evening"}, ${data.me.name.split(" ")[0]}`),
    h("p.soft", `${today().toLocaleDateString("en-IN", { weekday: "long", day: "numeric", month: "long" })}. ${inWords(sums)}`)), radar(sums.open), tiles(sums));
}

const TURN = 7; // seconds for one sweep
const FAR = 14; // days from today to the rim

/** Open tickets as echoes on a radar scope: what is due today is in the centre, two weeks or more is at the rim.
    The sweep lights each one up as it passes. The lists say the same in words, so screen readers and the Tab key skip it. */
function radar(open) {
  const out = (days) => 0.2 + 0.8 * Math.sqrt(Math.min(days, FAR) / FAR);
  return h("figure.radar", { "aria-hidden": "true", style: { "--turn": `${TURN}s` } }, h("i.wave"),
    h(".screen.night", { "data-tip": "Every open ticket with a date.\nThe closer to the centre, the sooner it is due." },
      Object.entries({ 0: "", 3: "3 days", 7: "1 week", [FAR]: "2 weeks" }).map(([days, name]) => h("i.ring", { style: { "--r": out(days) } }, name && h("span", name))),
      h("i.sweep"),
      open.filter((ticket) => ticket.due).sort(byUrgency).slice(0, 60).map((ticket) => {
        const angle = (ticket.id * 137.5) % 360, far = isLate(ticket) ? 0.1 : Math.min(out(-daysSince(ticket.due)), 0.96), turn = (angle * Math.PI) / 180;
        return h("button.blip", { class: ticket.priority === "P0" ? "big" : "", tabindex: -1, "data-aim": ticket.id, onclick: () => openTicket(ticket.id), "data-tip": `${ticket.title}\n${dueText(ticket)}, ${ticket.owner ? nameOf(ticket.owner) : "nobody yet"}`,
          style: { "--tone": isLate(ticket) ? "var(--late)" : TONES[ticket.status], left: `${50 + 50 * far * Math.sin(turn)}%`, top: `${50 - 50 * far * Math.cos(turn)}%`, "animation-delay": `${(angle / 360) * TURN - TURN}s` } });
      })));
}

/** A smooth line through the points that never swings past them, so it shows no number that isn't there. */
function curve(points) {
  const step = points[1][0] - points[0][0], rise = points.slice(1).map(([, y], i) => y - points[i][1]);
  const lean = points.map((_, i) => (i === 0 ? rise[0] : i === rise.length ? rise[i - 1] : rise[i - 1] * rise[i] <= 0 ? 0 : (2 * rise[i - 1] * rise[i]) / (rise[i - 1] + rise[i])));
  return points.slice(1).map(([x, y], i) => `C${x - (2 * step) / 3} ${points[i][1] + lean[i] / 3} ${x - step / 3} ${y - lean[i + 1] / 3} ${x} ${y}`);
}

/** Raised and finished in each of the last eight weeks. The dashes lead to this week, which isn't over. */
function scope(all) {
  const first = addDays(monday(today()), -49), weeks = Array.from({ length: 8 }, (_, i) => {
    const from = isoDay(addDays(first, i * 7)), to = isoDay(addDays(first, i * 7 + 6)), within = (iso) => iso && iso.slice(0, 10) >= from && iso.slice(0, 10) <= to;
    return { from, name: i === 7 ? "This week" : shortDate(from), raised: all.filter((ticket) => within(ticket.created)).length, finished: all.filter((ticket) => ticket.status === "done" && within(ticket.done)).length };
  });
  const most = Math.max(...weeks.flatMap((week) => [week.raised, week.finished]), 4), high = (value) => 92 - (80 * value) / most, across = (i) => 6.25 + i * 12.5;
  const line = (key, tone, fill) => {
    const points = weeks.map((week, i) => [across(i), high(week[key])]), parts = curve(points), start = `M${points[0]}`, last = points[6];
    return [fill && ["path", { d: `${start}${parts.slice(0, 6).join("")}V100H${points[0][0]}Z`, style: `fill:color-mix(in srgb,${tone} 12%,transparent)` }],
      ["path", { d: start + parts.slice(0, 6).join(""), style: `stroke:${tone}` }], ["path", { class: "now", d: `M${last}${parts[6]}`, style: `stroke:${tone}` }]].filter(Boolean);
  };
  const now = weeks[7], dot = (key, tone) => h("i.dot", { style: { left: `${across(7)}%`, top: `${high(now[key])}%`, "--tone": tone } });
  return h(".scope",
    h(".glass.night", { "aria-hidden": "true" }, drawing("0 0 100 100", "", [...line("raised", "var(--todo)"), ...line("finished", "var(--power)", true)]), dot("raised", "var(--todo)"), dot("finished", "var(--power)"),
      weeks.map((week, i) => h(".week", { style: { left: `${across(i)}%` }, "data-tip": `${i === 7 ? "This week so far" : `Week of ${week.name}`}\nRaised: ${week.raised}\nFinished: ${week.finished}` }))),
    h(".legend", h("span", { style: { "--tone": "var(--todo)" } }, `${now.raised} raised`), h("span", { style: { "--tone": "var(--power)" } }, `${now.finished} finished this week`)),
    h("table.unseen", h("caption", "Raised and finished each week"), h("tr", h("th", "Week of"), h("th", "Raised"), h("th", "Finished")), weeks.map((week) => h("tr", h("td", week.name), h("td", String(week.raised)), h("td", String(week.finished))))));
}

/** The numbers the start pages share. Subtickets stand behind their main ticket. */
function totals() {
  const all = inView().filter((ticket) => !ticket.parent), every = inView().filter(isOpen), open = outer(every), weekStart = isoDay(monday(today()));
  // if a blocked subticket is not in view, its main ticket counts as blocked
  const stuck = (ticket) => ticket.status === "blocked" || (ticket.parts?.blocked > 0 && !every.some((part) => part.parent === ticket.id));
  return { all, every, open, late: outer(every.filter(isLate)), blocked: outer(every.filter(stuck)),
    thisWeek: all.filter((ticket) => ticket.status === "done" && ticket.done.slice(0, 10) >= weekStart) };
}

function inWords({ open, late, blocked }) {
  if (!open.length) return "Nothing is open right now.";
  if (late.length) return `${plural(late.length, "ticket")} overdue${blocked.length ? ` and ${blocked.length} blocked` : ""}.${reader() ? "" : ` Start with ${late.length + blocked.length > 1 ? "those" : "that one"}.`}`;
  return blocked.length ? `Nothing is overdue. ${plural(blocked.length, "ticket")} blocked.` : `${plural(open.length, "ticket")} open, none late or blocked.`;
}

/** One small cell for each ticket, so a bar can be counted at a glance. */
const cells = (tones, room) => h("span.cells", { "aria-hidden": "true" }, Array.from({ length: Math.max(room, tones.length) }, (_, i) => h("i", tones[i] && { class: "on", style: { "--tone": tones[i] } })));
const inOrder = (tickets) => [...tickets].sort((a, b) => OPEN.indexOf(a.status) - OPEN.indexOf(b.status)).map((ticket) => TONES[ticket.status]);
/** With more tickets than this, a cell on a number card stands for several. A narrow phone has five cards in one row. */
const mostCells = () => (matchMedia("(max-width:480px)").matches ? 10 : 24);

function tile(label, symbol, value, tones, room, click, tone = "", tip) {
  const most = mostCells(), few = Math.min(room, most), lit = room > most ? Math.ceil((tones.length * most) / room) : tones.length;
  return h("button.tile", { class: value ? tone : "", onclick: click, "data-tip": tip }, icon(symbol), h("span.label", label), h("b.num", { "data-count": value }, String(value)),
    cells(Array.from({ length: lit }, (_, i) => tones[Math.floor((i * tones.length) / lit)]), few));
}

/** The same five numbers for everyone, counted over what this person may see. The dark cells are the other open tickets. */
function tiles({ all, open, late, blocked, thisWeek }) {
  const now = monday(today()), before = all.filter((ticket) => ticket.status === "done" && ticket.done.slice(0, 10) >= isoDay(addDays(now, -7)) && ticket.done.slice(0, 10) < isoDay(now)).length;
  const moving = open.filter((ticket) => ticket.status === "in_progress"), some = (tickets, tone) => tickets.map(() => tone);
  return h("section.tiles", { "aria-label": "Totals" },
    tile("Open", "antenna", open.length, inOrder(open), open.length, () => go("board")),
    tile("In progress", "pulse", moving.length, some(moving, "var(--doing)"), open.length, () => go("board")),
    tile("Blocked", "stop", blocked.length, some(blocked, "var(--stuck)"), open.length, () => go("board"), "blocked"),
    tile("Overdue", "clock", late.length, some(late, "var(--late)"), open.length, () => go(data.me.raises ? "list" : "board", data.me.raises ? { due: "late" } : {}), "late"),
    tile("Done this week", "finished", thisWeek.length, some(thisWeek, "var(--done)"), Math.max(before, thisWeek.length), () => go("finished", { when: "week" }), "", `${before} last week`));
}

/** What is due on each of the next seven days. */
function ahead(n) {
  const open = outer(inView().filter(isOpen));
  return box("Next 7 days", n, h("a.small", { href: "#/calendar" }, "Calendar"), h(".ahead", Array.from({ length: 7 }, (_, i) => {
    const date = addDays(today(), i), due = open.filter((ticket) => ticket.due === isoDay(date)).sort(byUrgency), name = date.toLocaleDateString("en-IN", { weekday: "short" });
    return h("button", { class: due.length ? "some" : "", onclick: () => (due.length === 1 ? openTicket(due[0].id) : go("calendar")), "aria-label": `${name} ${date.getDate()}: ${due.length} due`, "data-tip": due.length ? due.map((ticket) => ticket.title).join("\n") : "Nothing due" },
      h("span.small", i ? name : "Today"), h("b.num", String(date.getDate())), cells(inOrder(due).slice(0, 4), 0));
  })));
}

const trend = (all, n) => box("Raised and finished", n, h("span.small.soft", "last 8 weeks"), scope(all));

/** A subticket of something another admin has: that person hands it out. */
const withLead = (ticket) => {
  const main = ticket.parent && data.tickets.find((one) => one.id === ticket.parent);
  return main && main.owner && main.owner !== data.me.id && ["super", "admin"].includes(person(main.owner)?.role);
};

/** Nobody does it yet, or somebody sent it to me and it is neither started nor divided: the next step is to choose a person. */
const toGive = (ticket) => isOpen(ticket) && ticket.runs && !withLead(ticket) && (!ticket.owner || (ticket.owner === data.me.id && ticket.requester !== data.me.id && ticket.status === "assigned" && !ticket.parts));

function handOut(ticket) {
  return h(".closing", ticketLine(ticket), h("select", { name: "give", "data-id": `give-${ticket.id}`, "aria-label": `Who does ${ticket.title}`, onchange: async ({ target }) => {
    const to = Number(target.value);
    target.disabled = true;
    if (await saveFields(ticket.id, { owner: to })) say(`${ticket.number} is with ${nameOf(to)} now`);
    else target.value = "", target.disabled = false;
    target.blur();
  } }, h("option", { value: "" }, "Give to…"), ownerOptions({ project: ticket.project }).filter((one) => Number(one.value) !== ticket.owner)));
}

/** What is wrong elsewhere, while they look at their own tickets only. */
function elsewhere() {
  const count = data.me.reads_all && !everyones() ? outer(data.tickets.filter((ticket) => isOpen(ticket) && !chosen(ticket) && (isLate(ticket) || ticket.status === "blocked" || !ticket.owner))).length : 0;
  return count > 0 && h("button.more", { "data-id": "elsewhere", onclick: () => setFilter({ all: "1" }) }, `${plural(count, "other ticket")} ${count === 1 ? "is" : "are"} late, blocked or without an owner`);
}

/** Admin: what needs a decision first, who has how much, and the rest one tap away. */
function everything() {
  const sums = totals(), { all, every, late, blocked } = sums, finish = every.filter(ready).sort(byUrgency), give = every.filter(toGive).sort(byUrgency);
  const urgent = [...new Set([...late, ...blocked, ...outer(every.filter((ticket) => ticket.due === data.today || ticket.priority === "P0"))])].filter((ticket) => !ready(ticket) && !give.includes(ticket)).slice(0, 5);
  const desk = openOnes(data.first).filter((ticket) => !ready(ticket) && !urgent.includes(ticket) && !give.includes(ticket)).slice(0, 5);
  const part = (title, lines, name = "") => lines.length > 0 && h("section.part", { class: name }, h("h3", title), lines);
  return [deck(sums),
    h(".two",
      h(".stack", box("Next up", 2, h("a.small", { href: "#/list" }, "All tickets"),
        part("Ready to close", finish.map((ticket) => h(".closing", ticketLine(ticket), closing(ticket))), "ready"),
        part("To hand out", [...give.slice(0, 6).map(handOut), give.length > 6 && h("a.small", { href: "#/list?all=1&owner=none" }, `and ${give.length - 6} more`)].filter(Boolean)), part("Needs attention", urgent.map(ticketLine)), part("On my desk", desk.map(ticketLine)),
        !finish.length && !give.length && !urgent.length && !desk.length && h("p.soft", "Nothing is late, blocked or waiting for you."), elsewhere()), trend(all, 5)),
      h(".stack", box("Workload", 3, h("a.small", { href: "#/people" }, data.me.reads_all ? "Everyone" : "All of them"), workloadRows(busiest().filter((someone) => !data.me.directs || data.me.gives.includes(someone.id)).slice(0, 6)), legend()), corner(data.tickets.filter((ticket) => !ticket.parent))))];
}

let tab = "programs"; // which of the three is open in the corner

/** What is good to know but asks for nothing, one at a time. */
function corner(all) {
  const tabs = { programs: ["Programs", () => programs(all)], today: ["Today", dayRows], news: ["Activity", () => (data.recent.length ? h(".feed", activity(6)) : h("p.soft", "Nothing has happened yet."))] };
  return h("section.box.rise", { style: { "--n": 4 }, "aria-label": "More" }, h("header", h(".pick", { role: "group", "aria-label": "Show" }, Object.entries(tabs).map(([key, [name]]) =>
    h("button", { "aria-pressed": String(tab === key), "data-id": `tab-${key}`, onclick: () => { tab = key; draw(); } }, name)))), tabs[tab][1]());
}

/** Project manager: what they asked for, by program, and how far it is. */
function myRequests() {
  const sums = totals(), week = new Set(sums.thisWeek), shown = sums.all.filter((ticket) => isOpen(ticket) || week.has(ticket));
  const codes = [...new Set(shown.map((ticket) => ticket.project))].sort((a, b) => !a - !b || a.localeCompare(b));
  return [deck(sums),
    h(".two", h(".stack", !shown.length && h("section.box.rise", h("p.soft", "You have nothing open. Send the bot a voice note, or tap New ticket.")), codes.map((code, n) => {
      const mine = shown.filter((ticket) => ticket.project === code).sort((a, b) => isOpen(b) - isOpen(a) || byUrgency(a, b));
      return box(code || "No program", 2 + n, h("span.small.soft", `${mine.filter(isOpen).length} open`), mine.map(ticketLine));
    })), h(".stack", ahead(3), data.recent.length > 0 && box("Latest activity", 4, null, activity(5))))];
}

/** Engineer: only their own tickets, in the order the bot's morning message has too, each with its next step. */
function myWork() {
  const sums = totals(), first = openOnes(data.first), waits = sums.open.filter((ticket) => !data.first.includes(ticket.id));
  const news = activity(4, (line, ticket) => line.who !== data.me.id && isOpen(ticket));
  return [deck(sums),
    h(".two", box("Do these in this order", 2, null, [...first, ...waits].map(job), !sums.open.length && h("p.soft", "Nothing is waiting for you. New tickets show up here and in Telegram.")),
      h(".stack", ahead(3), news.length > 0 && box("What others did", 4, null, news)))];
}

function job(ticket, n) {
  const [step, next] = { assigned: ["Start", "in_progress"], in_progress: ["Done", "done"], blocked: ["Go on", "in_progress"] }[ticket.status];
  return h("article.job", { class: n ? "" : "now", "data-aim": ticket.parent || ticket.id }, h("span.nth.num", { "aria-hidden": "true" }, String(n + 1)),
    h("button.what", { "data-id": ticket.id, onclick: () => openTicket(ticket.id) }, h("b", ticket.title),
      h("span.row.small.soft", idOf(ticket), tag(ticket), dueChip(ticket), statusChip(ticket.status), h("span", ticket.self ? "Added by you" : `From ${nameOf(ticket.requester)}`), progress(ticket), newMark(ticket.id)),
      ticket.status === "blocked" && h("span.small.stuck", waitsOn(ticket))),
    h(".act", h("button.btn", { class: n ? "" : "main", "data-id": `step-${ticket.id}`, onclick: () => changeStatus(ticket, next) }, step),
      ticket.status !== "blocked" && h("button.btn.quiet", { "data-id": `stop-${ticket.id}`, onclick: () => changeStatus(ticket, "blocked") }, "Blocked")));
}

/** Without what was finished on this page a moment ago, before the server's next answer. */
const openOnes = (ids) => ids.map((id) => data.tickets.find((ticket) => ticket.id === id)).filter((ticket) => ticket && isOpen(ticket));
const box = (title, n, extra, ...inside) => h("section.box.rise", { style: { "--n": n } }, h("header", h("h2", title), extra), inside);
const activity = (most, wanted = () => true) => data.recent.filter((line) => inView().some((ticket) => ticket.id === line.ticket && wanted(line, ticket))).slice(0, most).map((line) => h("button.event", { onclick: () => openTicket(line.ticket) }, face(line.who),
  h("span.grow", h(".cut", h("b", nameOf(line.who)), " ", line.kind === "comment" ? `said: ${line.text}` : line.text), h("span.small.soft", `${numberOf(line.ticket)}, `, since(line.at)))));

/** The day so far, the same facts as the bot's evening recap. */
function dayRows() {
  const on = (iso) => iso?.slice(0, 10) === data.today, live = data.tickets.filter((ticket) => ticket.status !== "cancelled");
  const groups = [["finished", live.filter((ticket) => ticket.status === "done" && on(ticket.done))], ["started", live.filter((ticket) => ticket.status !== "done" && on(ticket.started))],
    ["new", live.filter((ticket) => on(ticket.created) && !on(ticket.started) && ticket.status !== "done")]].filter(([, tickets]) => tickets.length);
  if (!groups.length) return h("p.soft", "Nothing has moved yet today.");
  return h(".lately", groups.map(([label, tickets]) => h("div", h("h3", `${tickets.length} ${label}`),
    tickets.slice(0, 4).map((ticket) => h("button.cut", { "data-id": `today-${ticket.id}`, onclick: () => openTicket(ticket.id) }, ticket.title, h("span.soft", ticket.owner ? `, ${nameOf(ticket.owner).split(" ")[0]}` : ""))),
    tickets.length > 4 && h("span.small.soft", `and ${tickets.length - 4} more`))));
}

/** One ticket in one line. The same facts stand in the same place in every row. */
function ticketLine(ticket) {
  return h("button.item", { "data-id": ticket.id, "data-aim": ticket.parent || ticket.id, onclick: () => openTicket(ticket.id) },
    tag(ticket) || h("span.tag", { "data-tip": "No priority yet" }, "–"),
    h("span.name", h("span.cut", ticket.title), h("span.sub.small", idOf(ticket), ticket.self && selfMark(ticket), progress(ticket), ticket.status === "blocked" && h("span.cut.stuck", waitsOn(ticket)))),
    ticket.owner || !isOpen(ticket) ? statusChip(ticket.status) : statusChip("new"), dueChip(ticket) || h("span.chip.when", "No due date"), face(ticket.owner));
}

/** Each program: what is open, and how much is finished. */
function programs(all) {
  const live = all.filter((ticket) => ticket.status !== "cancelled"), codes = [...new Set([...live.map((ticket) => ticket.project), ...Object.keys(data.older)])].filter(Boolean);
  const rows = codes.map((code) => {
    const mine = live.filter((ticket) => ticket.project === code), open = mine.filter(isOpen).sort(byUrgency), total = mine.length + (data.older[code] || 0);
    return { code, open, done: total - open.length, all: total, first: `${open[0]?.priority || "P9"}${code}`, over: !open.length && mine.every((ticket) => daysSince(ticket.done) >= QUIET) };
  }).sort((a, b) => a.first.localeCompare(b.first)), over = rows.filter((row) => row.over).length;
  const edit = data.me.directs && h("button.btn", { "data-id": "programs", onclick: () => openPrograms() }, icon("edit"), "Add or rename");
  if (!rows.length) return [h("p.soft", "No program has a ticket yet."), h(".row.last", edit)];
  return [h(".programs", rows.filter((row) => !row.over).map(({ code, open, done, all }) => {
    const critical = open.filter((ticket) => ticket.priority === "P0").length;
    return h("button.program", { onclick: () => go("board", { project: code, ...widely() }) }, h("b", code), h("span.small.soft", open.length ? `${open.length} open` : "All finished", critical > 0 && h("span.chip.late", `, ${critical} critical`)),
      h("span.meter", { "aria-hidden": "true" }, h("i", { style: { width: `${(100 * done) / all}%` } })), h("span.small.soft", `${done} of ${all} done`));
  })), h(".row.last", edit, over > 0 && h("a.small", { href: `#/finished${data.me.reads_all ? "?all=1" : ""}` }, plural(over, "finished program")))];
}

/** For an admin: add a program before it has a ticket, or give one another name. The server answers with the new list. */
async function openPrograms(list) {
  list ??= await get("/api/programs");
  if (!list) return;
  const name = (value, label) => h("input", { name: "name", maxlength: 40, required: true, autocomplete: "off", value, "aria-label": label });
  const row = (one) => h("form.rename", { "data-id": one.name, oninput: ({ currentTarget: form }) => form.classList.toggle("changed", form.name.value.trim().toUpperCase() !== one.name), onsubmit: async (event) => {
    event.preventDefault();
    const wish = event.target.elements.name.value.trim(), twin = list.find((other) => other !== one && other.name === wish.toUpperCase());
    if (wish.toUpperCase() === one.name) return;
    if (twin && !data.me.super) return void say(`${twin.name} exists already. Only a super admin can join two programs.`, true);
    if (twin && !(await sure(`${twin.name} exists already. Make ${one.name} part of it? ${one.tickets ? `${plural(one.tickets, "ticket")} will move there. ` : ""}You can't separate them again.`, "Join them", true))) return;
    const now = await send("/api/programs", "PUT", { old: one.name, name: wish, join: !!twin });
    if (now) say(twin ? `${one.name} is part of ${twin.name} now` : `${one.name} is ${wish.toUpperCase()} now`), openPrograms(now);
  } }, name(one.name, `Name of ${one.name}`), h("span.small.soft", one.tickets ? plural(one.tickets, "ticket") : "No tickets yet"), h("button.btn.main", "Rename"));
  present($("form"), "Programs", h(".inside", h("h1", "Programs"),
    h("form.add", { onsubmit: async (event) => {
      event.preventDefault();
      const wish = event.target.elements.name.value.trim(), now = await send("/api/programs", "POST", { name: wish });
      if (now) say(`${wish.toUpperCase()} is added`), openPrograms(now);
    } }, h("label", "New program", h(".row", name("", "New program"), h("button.btn.main", icon("plus"), "Add")))),
    list.length > 0 && h("section", h("h3", "Change a name"), h("p.small.soft", "All its tickets and their numbers change with it. Whoever still says the old name to the bot means the new one."), list.map(row)),
    h(".end", h("button.btn", { onclick: () => $("form").close() }, "Close"))));
}

// --- board ------------------------------------------------------------------

const byUrgency = (a, b) => (a.priority || "P9").localeCompare(b.priority || "P9") || (a.due || "9999").localeCompare(b.due || "9999") || a.id - b.id;

function board() {
  const found = shown(), main = new Set(outer(found).filter((ticket) => !filed(ticket))), { q, owner, project } = place(), tickets = found.filter((ticket) => main.has(ticket) || ticket.status === "blocked");
  const lanes = ["new", "assigned", "in_progress", "blocked", "done"].filter((status) => status !== "new" || tickets.some((ticket) => ticket.status === "new"));
  const count = (status) => tickets.filter((ticket) => ticket.status === status).length;
  const jump = (status) => document.querySelector(`.lane[data-status="${status}"]`).scrollIntoView({ behavior: calm.matches ? "auto" : "smooth", inline: "center", block: "nearest" });
  return [heading("Board"), ...filterBar(),
    h(".tabs", lanes.map((status) => h("button", { style: { "--tone": TONES[status] }, "data-lane": status, onclick: () => jump(status) }, LABELS[status], h("span.num", String(count(status)))))),
    h(".board", { onscroll: markTab }, lanes.map((status) => {
      const inLane = tickets.filter((ticket) => ticket.status === status).sort(status === "done" ? (a, b) => b.done.localeCompare(a.done) : byUrgency);
      const visible = status === "done" ? inLane.slice(0, DONE_SHOWN) : inLane;
      return h("section.lane", { "data-status": status, style: { "--tone": TONES[status] }, "aria-label": LABELS[status] },
        h("header", h("h2", LABELS[status]), h("span.num", String(inLane.length))),
        visible.map((ticket, n) => card(ticket, n)),
        !inLane.length && h("p.small.soft", "Nothing here"),
        status === "done" && (inLane.length > visible.length || found.some(filed)) && h("button.btn", { "data-id": "older", onclick: () => go("finished", { q, owner, project }) }, icon("finished"), "Finished earlier"),
        status === "done" && inLane.length > 0 && h("p.small.soft", `Stays here for ${KEPT} days, then on Finished for good.`));
    }))];
}

/** On a phone one lane shows at a time; light up its tab. */
function markTab() {
  const middle = innerWidth / 2;
  for (const lane of document.querySelectorAll(".lane")) {
    const box = lane.getBoundingClientRect();
    document.querySelector(`.tabs [data-lane="${lane.dataset.status}"]`)?.toggleAttribute("data-on", box.left <= middle && box.right >= middle);
  }
}

function card(ticket, n) {
  return h("article.ticket.rise", {
    "data-id": ticket.id, class: `${ticket.status}${ready(ticket) ? " ready" : ""}${unread(ticket.id) ? " unread" : ""}${yours(ticket) ? " yours" : ""}${mayMove(ticket, "assigned") ? "" : " still"}`, tabindex: 0, role: "button", style: { "--n": Math.min(n, 10) },
    onpointerdown: (event) => pickUp(event, ticket), onclick: () => openTicket(ticket.id),
    onkeydown: press(() => openTicket(ticket.id)),
  },
    h(".row", idOf(ticket), h("span.grow"), tag(ticket)),
    h("h3", ticket.title),
    progress(ticket), closing(ticket),
    ticket.status === "blocked" && h("p.why", waitsOn(ticket)),
    newMark(ticket.id),
    h(".row", dueChip(ticket) || h("span.chip", ticket.status === "done" ? "" : "No due date"), selfMark(ticket), h("span.grow"), yours(ticket), face(ticket.owner)));
}

/** An engineer put it on their own list. */
const selfMark = (ticket) => ticket.self && h("span.chip", { "data-tip": `${nameOf(ticket.owner)} added this to their own list.\nIt didn't come through an admin or a project manager.` }, "Self-added");
/** Marks their own, wherever everyone's tickets are on show. */
const yours = (ticket) => data.me.reads_all && everyones() && own(ticket) && h("span.chip.own", lead() ? "My team" : "Yours");

/** Enter and Space, for things that work as a button but aren't one. */
const press = (act) => (event) => ["Enter", " "].includes(event.key) && (event.preventDefault(), act());

/** Drag a card with the mouse. On a phone, open the ticket and tap its new status instead. */
function pickUp(event, ticket) {
  if (event.pointerType === "touch" || event.button !== 0 || !mayMove(ticket, "assigned")) return;
  const original = event.currentTarget, box = original.getBoundingClientRect(), from = { x: event.clientX, y: event.clientY };
  let flying = null, lane = null;
  const allowed = (target) => target && target.dataset.status !== "new" && target.dataset.status !== ticket.status && mayMove(ticket, target.dataset.status);
  const move = (now) => {
    if (!now.buttons) return finish(now); // the release was missed, for example behind another window
    if (!flying) {
      if (Math.hypot(now.clientX - from.x, now.clientY - from.y) < 6) return;
      flying = original.cloneNode(true);
      flying.classList.remove("rise");
      flying.classList.add("flying");
      flying.style.width = `${box.width}px`;
      document.body.append(flying);
      original.classList.add("held");
      hideTip();
      dragging = true;
      document.querySelector('.lane[data-status="new"]')?.classList.add("no");
    }
    flying.style.left = `${box.left + now.clientX - from.x}px`;
    flying.style.top = `${box.top + now.clientY - from.y}px`;
    const under = document.elementFromPoint(now.clientX, now.clientY)?.closest(".lane");
    if (under !== lane) {
      lane?.classList.remove("over");
      lane = under;
      if (allowed(lane)) lane.classList.add("over");
    }
  };
  const escape = (key) => key.key === "Escape" && finish(key);
  const finish = (now) => {
    removeEventListener("pointermove", move);
    for (const end of ["pointerup", "pointercancel", "blur"]) removeEventListener(end, finish);
    removeEventListener("keydown", escape);
    if (!flying) return;
    dragging = false;
    addEventListener("click", (click) => click.stopPropagation(), { capture: true, once: true }); // the drop is not a click
    setTimeout(() => dispatchEvent(new Event("click")), 0);
    const dropped = flying.getBoundingClientRect();
    flying.remove();
    original.classList.remove("held");
    document.querySelectorAll(".lane").forEach((one) => one.classList.remove("over", "no"));
    if (now.type === "pointerup" && allowed(lane)) changeStatus(ticket, lane.dataset.status, dropped);
  };
  addEventListener("pointermove", move);
  for (const end of ["pointerup", "pointercancel", "blur"]) addEventListener(end, finish); // blur: they switched to another window
  addEventListener("keydown", escape);
}
let dragging = false;

/** Only its owner and super admins say how far a ticket is. Whoever gave it out can put a finished or deleted one back. store.py decides.
 *  Without an owner a move only asks who should do it. */
const moves = (ticket) => data.me.super || (ticket.owner ? ticket.owner === data.me.id && ticket.status !== "cancelled" : ticket.runs);
const mayMove = (ticket, status) => moves(ticket) || ((ticket.runs || ticket.requester === data.me.id) && !isOpen(ticket) && status === "assigned");

/** Inside Telegram a status change they tapped is felt in the hand: lightly when saved, as an error when refused. */
const felt = (saved) => telegram?.("web_app_trigger_haptic_feedback", saved ? { type: "impact", impact_style: "light" } : { type: "notification", notification_type: "error" });

/** Says what was done, with one tap to take it back. */
function undoable(text, undo) {
  const toast = say(text, false, true);
  toast.append(h("button.more", { onclick: () => (toast.remove(), undo()) }, "Undo"));
  setTimeout(() => toast.remove(), 8000);
}

async function changeStatus(ticket, status, from) {
  if (status === "done" && ticket.parts?.done < ticket.parts?.total) return void (felt(false), say(`Finish the other subtickets first: ${ticket.parts.done} of ${ticket.parts.total} done.`, true));
  if (!ticket.owner && status !== "cancelled") {
    openForm(ticket);
    say("Choose who should do it first.");
    return;
  }
  let reason = "";
  if (status === "blocked") {
    reason = await askReason(ticket);
    if (reason === null) return;
  }
  const before = { ...ticket };
  Object.assign(ticket, { status, reason, done: status === "done" ? new Date().toISOString() : null });
  draw({ from: from && { [ticket.id]: from } });
  if (status === "done") burst(from || document.querySelector(`.ticket[data-id="${ticket.id}"]`)?.getBoundingClientRect());
  const saved = await send(`/api/ticket/${ticket.id}/status`, "POST", { status, reason });
  felt(saved);
  if (!saved) Object.assign(ticket, before), draw();
  else if (before.status === "new" || !mayMove(ticket, before.status)) say(`${ticket.number} is now ${LABELS[status].toLowerCase()}`);
  else undoable(`${ticket.number} is now ${LABELS[status].toLowerCase()}`, async () => {
    const back = await send(`/api/ticket/${ticket.id}/status`, "POST", { status: before.status, reason: before.reason || "" });
    felt(back);
    if (back) say(`${ticket.number} is back in ${LABELS[before.status]}`);
  });
}

/** A small shower of solder for a finished ticket. */
function burst(box) {
  if (!box || calm.matches) return;
  for (let i = 0; i < 26; i++) {
    const angle = Math.random() * 2 * Math.PI, far = 60 + Math.random() * 110, dot = h("i.spark", { style: { left: `${box.left + box.width / 2}px`, top: `${box.top + box.height / 2}px`, "--tone": ["var(--power)", "var(--stuck)", "var(--late)"][i % 3] } });
    (document.querySelector("dialog[open]") || document.body).append(dot);
    dot.animate([{ translate: "0 0", scale: 1 }, { translate: `${far * Math.cos(angle)}px ${far * Math.sin(angle)}px`, scale: 1, opacity: 1, offset: 0.6 }, { translate: `${far * 1.1 * Math.cos(angle)}px ${far * Math.sin(angle) + 50}px`, scale: 0, opacity: 0 }],
      { duration: 700 + Math.random() * 300, easing: "cubic-bezier(.1,.8,.3,1)" }).onfinish = () => dot.remove();
  }
}

function askReason(ticket) {
  return new Promise((resolve) => {
    const form = $("form");
    let answer = null;
    present(form, "What is it waiting on?", h(".inside", h("form", { onsubmit: (event) => { event.preventDefault(); answer = event.target.reason.value.trim(); form.close(); } },
      h("h1", "What is it waiting on?"), h("p.soft", `${ticket.number} ${ticket.title}`),
      h("label", "Reason", h("textarea", { name: "reason", maxlength: 1000, placeholder: "Waiting for the clock board from the vendor" })),
      h(".end", h("button.btn", { type: "button", onclick: () => form.close() }, "Keep as it is"), h("button.btn.main", "Mark blocked")))));
    form.addEventListener("close", () => resolve(answer), { once: true });
  });
}

// --- list -------------------------------------------------------------------

const COLUMNS = [
  ["id", "Ticket", (ticket) => ticket.id], ["title", "Title", (ticket) => ticket.title.toLowerCase()], ["status", "Status", (ticket) => Object.keys(LABELS).indexOf(ticket.status)],
  ["priority", "Priority", (ticket) => ticket.priority || "P9"], ["owner", "Owner", (ticket) => (ticket.owner ? nameOf(ticket.owner) : "~")],
  ["project", "Program", (ticket) => ticket.project || "~"], ["due", "Due", (ticket) => ticket.due || "9999"], ["updated", "Last change", (ticket) => ticket.updated],
];

function list() {
  const value = COLUMNS.find(([key]) => key === sort.by)[2];
  const all = outer(shown()).sort((a, b) => isOpen(b) - isOpen(a) || (value(a) < value(b) ? -1 : value(a) > value(b) ? 1 : 0) * (sort.down ? -1 : 1));
  const tickets = whole ? all : all.slice(0, LIST_SHOWN);
  const gone = everyTicket().filter((ticket) => chosen(ticket) && ticket.status === "cancelled").length;
  return [heading(deleted() ? "Deleted tickets" : viewName("list"), !deleted() && h("a.btn", { href: "/export.csv", download: true }, icon("export"), "Export for Excel")), ...filterBar(),
    h(".box.sheet.tickets", h("table",
      h("thead", h("tr", COLUMNS.map(([key, label]) => h("th", { "aria-sort": sort.by === key ? (sort.down ? "descending" : "ascending") : undefined },
        h("button", { onclick: () => { sort = { by: key, down: sort.by === key && !sort.down }; draw(); } }, label, sort.by === key ? (sort.down ? " ↓" : " ↑") : ""))))),
      h("tbody", tickets.map((ticket) => h("tr", { "data-id": ticket.id, tabindex: 0, onclick: () => openTicket(ticket.id), onkeydown: press(() => openTicket(ticket.id)) },
        h("td.a-id", idOf(ticket)), h("td.a-title", newMark(ticket.id), yours(ticket), ticket.title, " ", selfMark(ticket), progress(ticket)), h("td", statusChip(ticket.status)), h("td", tag({ priority: ticket.priority }) || h("span.soft.wide", "Not set")),
        h("td.a-owner", h(".row", face(ticket.owner), ticket.owner ? nameOf(ticket.owner) : h("span.soft", "Nobody yet"))), h("td.wide", ticket.project && h("span.code", ticket.project)),
        h("td", dueChip(ticket) || h("span.soft.wide", "Not set")), h("td.small.soft.wide", since(ticket.updated)))))),
      all.length > tickets.length && h("button.btn", { style: { margin: "14px" }, onclick: () => { whole = true; draw(); } }, `Show all ${all.length} tickets`),
      !tickets.length && h("p.empty", { style: { padding: "20px" } }, deleted() ? "Nothing was deleted." : "No ticket matches these filters.")), olderNote(),
    !deleted() && gone > 0 && h("button.more", { "data-id": "gone", style: { "margin-top": "10px" }, onclick: () => setFilter({ gone: "1" }) }, plural(gone, "deleted ticket"))];
}

// --- finished ---------------------------------------------------------------

/** The log of everything that was finished, by program, the latest first. Nothing ever leaves this page. */
function finished() {
  const done = shown().filter((ticket) => ticket.status === "done").sort((a, b) => b.done.localeCompare(a.done)), top = outer(done), { project, owner } = place();
  const codes = [...new Set(top.map((ticket) => ticket.project))], row = (ticket) => {
    const days = Math.max(0, Math.round((day(ticket.done) - day(ticket.created)) / 864e5));
    return h("tr", { "data-id": ticket.id, class: ticket.parent && !top.includes(ticket) ? "part" : "", tabindex: 0, onclick: () => openTicket(ticket.id), onkeydown: press(() => openTicket(ticket.id)) },
      h("td.a-id", idOf(ticket)), h("td.a-title", yours(ticket), ticket.title, " ", selfMark(ticket), progress(ticket)), h("td.a-owner", h(".row", face(ticket.owner), ticket.owner ? nameOf(ticket.owner) : h("span.soft", "Nobody"))),
      h("td", longDate(ticket.done)), h("td.soft", { "data-tip": [`Raised ${longDate(ticket.created)}`, ticket.started && `Started ${longDate(ticket.started)}`, `Finished ${longDate(ticket.done)}`].filter(Boolean).join("\n") }, days ? plural(days, "day") : "Same day"));
  };
  return [heading(person(Number(owner)) ? `Finished by ${nameOf(Number(owner))}` : "Finished", h("a.btn", { href: "/export.csv?finished=1", download: true }, icon("export"), "Export for Excel")), ...filterBar(true),
    h(".box.sheet.tickets.log", h("table", h("thead", h("tr", ["Ticket", "Title", "Done by", "Finished", "Took"].map((label) => h("th", label)))),
      codes.map((code) => {
        const mine = top.filter((ticket) => ticket.project === code), left = data.tickets.filter((ticket) => ticket.project === code && isOpen(ticket) && !ticket.parent).length;
        const visible = mine.slice(0, whole ? mine.length : project ? LIST_SHOWN : 10);
        return h("tbody", h("tr.group", h("td", { colspan: 5 }, h(".row", h("b", code || "No program"), h("span.small.soft", `${mine.length} finished${left ? `, ${left} still open` : ""}`),
          code && !left && h("span.chip.state.done", { style: { "--tone": TONES.done } }, "Program finished")))),
          visible.map((ticket) => [row(ticket), done.filter((part) => part.parent === ticket.id).map(row)]),
          mine.length > visible.length && h("tr.group", h("td", { colspan: 5 }, h("button.btn", { "data-id": `more-${code}`, onclick: () => (project ? ((whole = true), draw()) : setFilter({ project: code || "none" })) }, `Show all ${mine.length}`))));
      })), !done.length && h("p.empty", { style: { padding: "20px" } }, "Nothing finished matches this yet.")), olderNote(),
    h("p.small.soft", { style: { "margin-top": "12px" } }, `Finished tickets stay on the board for ${KEPT} days and here for good. To bring one back, open it and tap To do.`)];
}

// --- workload ---------------------------------------------------------------

function busiest() {
  return data.people.filter((someone) => someone.active && (data.me.reads_all || data.me.gives.includes(someone.id))).map((someone) => {
    const mine = data.tickets.filter((ticket) => ticket.owner === someone.id), open = mine.filter(isOpen);
    return { ...someone, open, late: open.filter(isLate).length, blocked: open.filter((ticket) => ticket.status === "blocked").length,
      finished: mine.filter((ticket) => ticket.status === "done" && ticket.done.slice(0, 10) >= isoDay(addDays(today(), -30))).length };
  }).sort((a, b) => b.open.length - a.open.length || b.late - a.late || a.name.localeCompare(b.name));
}

const legend = () => h(".legend", ["assigned", "in_progress", "blocked"].map((status) => h("span", { style: { "--tone": TONES[status] } }, LABELS[status])));

const loadBar = (someone, most) => cells(inOrder(someone.open), most);

/** `team` comes busiest first. */
function workloadRows(team) {
  const most = team[0]?.open.length || 1;
  return team.map((someone) => h("button.person", { "data-id": `person-${someone.id}`, "data-aim": someone.open.map((ticket) => ticket.parent || ticket.id).join(" "), onclick: () => go("board", { owner: someone.id, ...widely() }), "data-tip": loadText(someone) },
    h("span.row", face(someone.id), h("span.cut", someone.name, someone.away && h(".small.soft.cut", awayTill(someone)))), loadBar(someone, most), busyChip(someone)));
}

/** How full someone's plate is, as a number with a word in the tooltip and a colour. */
function busyChip(someone) {
  const count = someone.open.length, [tone, word] = count >= data.overloaded ? ["late", "Overloaded"] : count >= data.busy ? ["blocked", "Busy"] : ["", count ? "Has room" : someone.away ? awayTill(someone) : "Free"];
  return h("span.chip.num", { class: tone, "data-tip": `${word}: ${count} open` }, String(count));
}

function loadText(someone) {
  const count = (status) => someone.open.filter((ticket) => ticket.status === status).length;
  return `${someone.name}${someone.away ? `\n${awayTill(someone)}` : ""}\nTo do: ${count("assigned")}\nIn progress: ${count("in_progress")}\nBlocked: ${count("blocked")}\nOverdue: ${someone.late}`;
}

function people() {
  const { q = "", team = "", free } = place();
  const everyone = busiest(), most = everyone[0]?.open.length || 1, teams = [...new Set(everyone.map((someone) => someone.team).filter(Boolean))].sort();
  const some = everyone.filter((someone) => someone.name.toLowerCase().includes(q.toLowerCase()) && (!team || someone.team === team) && (!free || (!someone.open.length && !someone.away)));
  return [heading("Workload"),
    h(".filters", h(".search", icon("search"), h("input", { id: "search", name: "search", type: "search", placeholder: "Find a person", "aria-label": "Find a person", value: q, oninput: (event) => setFilter({ q: event.target.value }, true) })),
      teams.length > 0 && h("select", { name: "team", "aria-label": "Team", class: team ? "on" : "", onchange: (event) => setFilter({ team: event.target.value }) }, h("option", { value: "" }, "All teams"), teams.map((name) => h("option", { selected: name === team }, name))),
      h("button.btn", { "aria-pressed": String(!!free), class: free ? "main" : "", onclick: () => setFilter({ free: free ? "" : "1" }) }, "Free now")),
    h(".box.sheet.crew.rise", h("table", h("thead", h("tr", ["Person", "Open work", "Open", "Overdue", "Blocked", "Finished in 30 days", ...(everyone.some((someone) => someone.sets) ? [""] : [])].map((label, i) => h("th", { style: { width: i === 1 ? "34%" : "" } }, label)))),
      h("tbody", some.map((someone) => h("tr", { "data-id": `person-${someone.id}`, tabindex: 0, onclick: () => go("board", { owner: someone.id, ...widely() }), onkeydown: press(() => go("board", { owner: someone.id, ...widely() })) },
        h("td.a-name", h(".row", face(someone.id), h("span", someone.name, h(".small.soft", [someone.team, someone.role && ROLES[someone.role], !someone.joined && "Not on the bot yet", someone.open.length && someone.away && awayTill(someone)].filter(Boolean).join(", "))))),
        h("td.a-bar", { "data-tip": loadText(someone) }, someone.open.length ? loadBar(someone, most) : someone.away ? h("span.chip", awayTill(someone)) : h("span.soft", "Free")),
        h("td.a-count", h("span.row", busyChip(someone), h("span.small.soft", someone.open.length >= data.overloaded ? "Overloaded" : someone.open.length >= data.busy ? "Busy" : ""))),
        h("td", someone.late ? h("span.chip.late", String(someone.late)) : h("span.soft.wide", "0")),
        h("td", someone.blocked ? h("span.chip.blocked", String(someone.blocked)) : h("span.soft.wide", "0")), h("td.num", h("button.more", { "data-id": `log-${someone.id}`, "data-tip": `Everything ${someone.name} has finished`, onclick: (event) => { event.stopPropagation(); go("finished", { owner: someone.id, ...widely() }); }, onkeydown: (event) => event.stopPropagation() }, String(someone.finished), h("span.narrow", " done"))),
        someone.sets && h("td.a-leave", h("button.btn", { "data-id": `leave-${someone.id}`, "aria-label": `Leave for ${someone.name}`, onclick: (event) => (event.stopPropagation(), openLeave(someone)), onkeydown: (event) => event.stopPropagation() }, "Leave"))))))),
    h(".row", { style: { "margin-top": "14px" } }, legend())];
}

// --- calendar ---------------------------------------------------------------

function calendar() {
  month ??= new Date(today().getFullYear(), today().getMonth(), 1);
  const start = monday(month), days = Array.from({ length: 42 }, (_, i) => addDays(start, i)), tickets = shown().filter((ticket) => ticket.due);
  const weeks = days.slice(0, addDays(start, 35).getMonth() === month.getMonth() ? 42 : 35);
  const turn = (by) => () => { month = by ? new Date(month.getFullYear(), month.getMonth() + by, 1) : null; draw({ enter: true }); };
  return [heading(month.toLocaleDateString("en-IN", { month: "long", year: "numeric" }),
    h(".row", h("button.btn.icon", { onclick: turn(-1), "aria-label": "Previous month" }, icon("left")), h("button.btn", { onclick: turn(0) }, "Today"), h("button.btn.icon", { onclick: turn(1), "aria-label": "Next month" }, icon("right")))), // together, so a long month never splits the arrows
    ...filterBar(),
    h(".month.rise", ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].map((name) => h("b", name)),
      weeks.map((date) => {
        const iso = isoDay(date), due = tickets.filter((ticket) => ticket.due === iso).sort(byUrgency);
        return h(".day", { class: `${date.getMonth() !== month.getMonth() ? "out" : ""} ${iso === data.today ? "today" : ""} ${due.length || iso === data.today ? "" : "free"}` },
          h("span", h("span.day-name", `${date.toLocaleDateString("en-IN", { weekday: "short" })} `), String(date.getDate())),
          due.map((ticket, i) => h("button.due.cut", { class: isOpen(ticket) ? "" : "closed", hidden: due.length > 5 && i > 3, style: { "--tone": isLate(ticket) ? "var(--late)" : TONES[ticket.status] }, "data-tip": `${ticket.number} ${ticket.title}\n${ticket.owner ? nameOf(ticket.owner) : "Nobody yet"}, ${isLate(ticket) ? "overdue" : LABELS[ticket.status].toLowerCase()}`, onclick: () => openTicket(ticket.id) }, ticket.title)),
          due.length > 5 && h("button.more", { onclick: (event) => { event.target.parentNode.querySelectorAll(".due").forEach((ticket) => (ticket.hidden = false)); event.target.remove(); } }, `${due.length - 4} more`));
      }))];
}

// --- team -------------------------------------------------------------------

let crew = null; // the last answer from /api/team
const typed = {}; // by stranger: what an admin has filled in but not sent, so an update doesn't wipe it

async function loadTeam() {
  const answer = await get("/api/team");
  if (!answer) return; // the next update asks again
  crew = answer;
  if (place().view === "team") update();
}

const typedFor = (stranger) => (typed[stranger.id] ??= { who: String(stranger.like || ""), name: stranger.name, role: "", picking: false });

const onList = (stranger) => crew.people.find((someone) => String(someone.id) === typedFor(stranger).who);

/** Everyone asking who would see no ticket yet. The others are approved one by one, because anybody can call themselves anything in Telegram. */
const crowd = () => crew.asking.filter((stranger) => {
  const someone = onList(stranger);
  return someone ? !someone.role && !someone.work : !typedFor(stranger).role && !typedFor(stranger).picking;
});

async function approveAll() {
  const all = crowd(), left = crew.asking.length - all.length;
  if (!(await sure(`Let ${all.length > 1 ? `these ${all.length} people` : "this person"} in as ${all.length > 1 ? "engineers" : "an engineer"}? They will only see their own tickets.\n\n${all.map((stranger) => `${stranger.name}${onList(stranger) ? ` (as ${onList(stranger).name})` : ""}`).join(", ")}${left ? `\n\n${left} more would see tickets straight away. Approve those one by one.` : ""}`, "Let them in"))) return;
  const answer = await send("/api/asking", "POST", all.map((stranger) => ({ id: stranger.id, person: Number(typedFor(stranger).who) || null, name: typedFor(stranger).name })));
  if (answer) say(answer.joined === all.length ? `${answer.joined > 1 ? `${answer.joined} people` : all[0].name} can use the bot now` : `${answer.joined} let in. Look at the others one by one.`);
}

/** Who a stranger is: a new person with a name and a level, or somebody on the list who hasn't joined yet. `free`: those. */
function whoIsIt(stranger, free) {
  const now = typedFor(stranger), someone = onList(stranger), known = (one) => (one.role ? `, ${ROLES[one.role].toLowerCase()}` : one.work ? ", has tickets" : "");
  const turn = (change, next) => () => (Object.assign(now, change), draw(), document.querySelector(`[data-id="${next}-${stranger.id}"]`)?.focus());
  if (someone) return [h("span.is", "Already on your list: ", h("b", someone.name), known(someone)), h("button.more", { type: "button", onclick: turn({ who: "" }, "name") }, "Not them")];
  if (now.picking) return [
    h("select", { name: "who", required: true, "data-id": `who-${stranger.id}`, "aria-label": `Who is ${stranger.name}`, onchange: (event) => turn({ who: event.target.value, picking: false }, "yes")() },
      h("option", { value: "" }, "Choose their name"), free.map((one) => personOption(one, false, known(one)))),
    h("button.more", { type: "button", onclick: turn({ picking: false }, "name") }, "They are new")];
  return [free.length > 0 && h("button.more", { type: "button", onclick: turn({ picking: true }, "who") }, "Already on your list?"),
    // the Telegram name stays the field's default through a redraw, so what was typed still counts as unsent
    Object.assign(h("input", { name: "name", "data-id": `name-${stranger.id}`, autocomplete: "off", required: true, minlength: 2, "aria-label": "Name on tickets", "data-tip": "Write it the way you say it in a voice note", value: stranger.name, maxlength: 80 }), { value: now.name }), roleSelect(now.role, undefined, "Level")];
}

function team() {
  if (!crew) return loadTeam(), [heading("Team"), h("p.empty", "Loading the team…")];
  const free = crew.people.filter((someone) => !someone.joined);
  return [heading("Team", h("button.btn", { onclick: () => openPerson() }, icon("plus"), "Add person")),
    crew.invite && h("section.box.rise.invite", h(".grow", h("h2", "One link for everyone"), h("p.soft", "Send it to the whole team. They open it and press Start, then you let them in here.")),
      h("code", crew.invite.replace("https://", "")), h("button.btn", { onclick: () => copy(crew.invite, "everyone") }, "Copy link")),
    crew.asking.length > 0 && h("section.box.rise", { style: { "margin-bottom": "16px" } }, h("header", h("h2", `Asking to join (${crew.asking.length})`), h("span.small.soft", "Only approve people you recognise"),
      crowd().length > 1 && h("button.btn", { onclick: approveAll }, "Approve all as engineers")),
      crew.asking.map((stranger) => {
        const now = typedFor(stranger);
        return h("form.asking", {
          oninput: (event) => (now[event.target.name] = event.target.value),
          onsubmit: async (event) => {
            event.preventDefault();
            const form = event.target;
            if (!(await send(`/api/asking/${stranger.id}`, "POST", { person: Number(now.who) || null, name: now.name, role: now.role }))) return;
            if (form.contains(document.activeElement)) document.activeElement.blur(); // or the form would stay as if nothing happened
            say(`${stranger.name} can use the bot now`);
          } },
          h(".grow", h("b", stranger.name), h(".small.soft", stranger.username && `@${stranger.username}, `, "asked ", since(stranger.at))),
          whoIsIt(stranger, free), h("button.btn.main", { "data-id": `yes-${stranger.id}` }, "Approve"), h("button.btn.danger", { type: "button", onclick: () => send(`/api/asking/${stranger.id}`, "DELETE", {}) }, "Decline"));
      })),
    h(".filters", crew.people.length > 12 && h(".search", icon("search"), h("input", { id: "search", name: "search", type: "search", placeholder: "Find a person", "aria-label": "Find a person", value: place().q || "", oninput: (event) => setFilter({ q: event.target.value }, true) }))),
    h(".box.sheet.crew.rise", h("table", h("thead", h("tr", ["Person", "Level", "Reports to", "Telegram", ""].map((label) => h("th", { style: { padding: "12px 10px" } }, label)))),
      h("tbody.plain", tree().filter(([someone]) => `${someone.name} ${someone.team} ${someone.also_called}`.toLowerCase().includes((place().q || "").toLowerCase())).map(([someone, depth]) => h("tr",
        h("td.a-name", { style: { "--deep": place().q ? 0 : depth } }, h(".row", face(someone.id), h("span", someone.name, h(".small.soft", [someone.team, (someone.role === "manager" && someone.reads === "all" && "Sees the whole board") || (someone.role === "admin" && someone.reads === "own" && "Sees only their team's tickets")].filter(Boolean).join(", "))))),
        h("td", roleSelect(someone.role, changed(someone, "role", () => ROLES[someone.role].toLowerCase()), `Role of ${someone.name}`)),
        h("td.wide", bossSelect(someone, changed(someone, "reports_to", () => (someone.reports_to ? `reports to ${crew.people.find((one) => one.id === someone.reports_to).name}` : "reports to nobody")))),
        h("td", someone.joined ? h("span.chip.done", icon("check"), "Connected") : h("span.soft", "Not joined yet")),
        h("td", h("button.btn", { onclick: () => openPerson(someone) }, icon("edit"), "Edit"))))))),
    h("p.small.soft", { style: { "margin-top": "12px", "max-width": "72ch" } }, "A super admin sees and changes everything, and manages this page. An admin sees the whole board, gives work to everyone who reports to them, and changes the tickets they raised or were given. They can also rename programs and change when the bot sends its messages. A project manager raises main tickets and sees how they are going; these go to whom they report to, unless they choose another admin. An engineer sees only their own tickets, and can add one for themselves when somebody gives them work directly. Under “Also called”, list nicknames and the ways a name gets misheard.")];
}

/** Saves a menu in the list as soon as it is changed, and puts it back if the server says no. */
const changed = (someone, key, words) => async ({ target }) => {
  const before = someone[key];
  someone[key] = key === "role" ? target.value : Number(target.value) || null; // at once, or a redraw before the server's answer shows the old one
  if (await savePerson(someone)) say(`${someone.name}: ${words()}`);
  else someone[key] = before;
  draw();
  target.blur();
};

const roleSelect = (role, onchange, label = "Role") => h("select", { name: "role", "aria-label": label, onchange }, Object.entries(ROLES).map(([value, text]) => h("option", { value, selected: role === value }, text)));

/** Everyone below this person in the tree, themselves included. */
const below = (id, seen = new Set()) => (seen.has(id) || (seen.add(id), crew.people.filter((one) => one.reports_to === id).forEach((one) => below(one.id, seen))), seen);
const bossSelect = (someone, onchange) => {
  const under = someone ? below(someone.id) : new Set();
  return h("select", { name: "reports_to", "aria-label": someone ? `${someone.name} reports to` : "Reports to", onchange }, h("option", { value: "" }, "Nobody"),
    crew.people.filter((one) => ["super", "admin"].includes(one.role) && !under.has(one.id)).map((one) => personOption(one, someone?.reports_to === one.id)));
};

/** The team as a tree: each admin with their people right below. Who reports to nobody comes last, unless others report to them. */
function tree() {
  const rows = [], add = (one, depth) => (rows.push([one, depth]), crew.people.filter((next) => next.reports_to === one.id).forEach((next) => add(next, depth + 1)));
  const tops = crew.people.filter((one) => !crew.people.some((boss) => boss.id === one.reports_to));
  tops.sort((a, b) => below(b.id).size - below(a.id).size).forEach((one) => add(one, 0));
  return rows;
}

const savePerson = ({ id, name, role, team, also_called, reports_to, reads }) =>
  send(id ? `/api/person/${id}` : "/api/person", id ? "PUT" : "POST", { name, role, team, also_called, reports_to: reports_to || null, reads: reads || "" });

function openPerson(someone) {
  const form = $("form"), field = (label, control) => h("label", label, control);
  const cut = (action, question, done) => async () => {
    if (!(await sure(question, action === "remove" ? "Remove" : "Disconnect", true)) || !(await send(`/api/person/${someone.id}/${action}`, "POST", {}))) return;
    form.close(), say(done);
  };
  present(form, someone ? someone.name : "Add person", h(".inside", h("form", { onsubmit: async (event) => {
    event.preventDefault();
    const { name, role, team, also_called, reports_to, reads } = event.target;
    if (await savePerson({ id: someone?.id, name: name.value, role: role.value, team: team.value, also_called: also_called.value, reports_to: Number(reports_to.value), reads: reads.value })) form.close(), say(`Saved ${name.value}`);
  } },
    h("h1", someone ? someone.name : "Add person"),
    field("Full name", h("input", { name: "name", autocomplete: "off", required: true, minlength: 2, maxlength: 80, value: someone?.name || "" })),
    field("Also called", h("input", { name: "also_called", maxlength: 300, value: someone?.also_called || "", placeholder: "GM, Ganesh" })),
    h(".pair", field("Level", roleSelect(someone?.role || "")), field("Reports to", bossSelect(someone))),
    h(".pair", field("Team", h("input", { name: "team", maxlength: 60, value: someone?.team || "", placeholder: "RTL design" })),
      field("Can look at", h("select", { name: "reads", "data-tip": "For admins and project managers.\nLooking at a ticket never lets them change it." }, Object.entries(READS).map(([value, text]) => h("option", { value, selected: (someone?.reads || "") === value }, text))))),
    h(".end", someone?.joined && h("button.btn", { type: "button", onclick: cut("relink", `Disconnect ${someone.name}'s phone and dashboard? To come back they open the bot, press Start and wait for your approval.`, "Disconnected") }, "Disconnect phone"),
      someone && h("button.btn.danger", { type: "button", onclick: cut("remove", `Remove ${someone.name} from the team? Their finished tickets stay.`, `${someone.name} removed`) }, "Remove"),
      someone?.link && h("button.btn", { type: "button", onclick: () => copy(someone.link, someone.name) }, "Copy personal link"),
      h("span.grow"), h("button.btn", { type: "button", onclick: () => form.close() }, "Close"), h("button.btn.main", "Save")))));
}

async function copy(text, name) {
  if (navigator.clipboard && (await navigator.clipboard.writeText(text).then(() => true, () => false))) return say(`Copied the link for ${name}`);
  // the clipboard API needs https, which an office address doesn't have
  const box = h("textarea", { style: { position: "fixed", opacity: 0 } });
  box.value = text;
  document.body.append(box);
  box.select();
  const done = document.execCommand("copy");
  box.remove();
  done ? say(`Copied the link for ${name}`) : prompt("Copy this link:", text);
}

// --- one ticket -------------------------------------------------------------

let wanted = null; // the ticket they asked for last, or null once they close it
const refreshPanel = () => $("panel").open && openTicket(Number($("panel").dataset.id));

async function openTicket(id) {
  wanted = id;
  const ticket = await get(`/api/ticket/${id}`), panel = $("panel");
  if (wanted !== id) return; // they closed it or opened another one meanwhile
  if (!ticket) return void (panel.open && panel.dataset.id === String(id) && !offline && panel.close()); // it went to someone else
  const same = panel.dataset.id === String(id), reading = same && panel.open, scrolled = panel.scrollTop, fresh = JSON.stringify(ticket);
  if (reading && (panel.dataset.shown === fresh || document.activeElement.closest("#panel dl :is(select, input)"))) return readOpen(); // nothing new, or a menu is open: don't disturb
  const talk = ticket.history.filter((line) => ["comment", "file"].includes(line.kind)), talked = reading ? panel.querySelectorAll(".message").length : talk.length;
  panel.dataset.shown = fresh;
  panel.dataset.id = id;
  const steps = ["assigned", "in_progress", "blocked", "done"];
  const local = data.tickets.find((one) => one.id === id) || ticket;
  const quick = ticket.may_edit && isOpen(ticket), set = (key, read = String) => async ({ target, type }) => {
    if (key === "due" && target.value && target.value < "1000" && type === "change") return; // still typing the year
    const value = target.value ? read(target.value) : null;
    if (await saveFields(id, { [key]: value })) say(key === "owner" ? `${ticket.number} is with ${nameOf(value)} now` : "Saved");
    else target.value = ticket[key] ?? ""; // refused, so it shows what is saved
    target.blur(); // or the panel would wait for them to finish; only now, because a menu that closes takes the keyboard back
    delete panel.dataset.shown; // what was refused goes back to what it was
    refreshPanel();
  };
  const inside = h(".inside", h(".head",
    h(".row", ticket.parent ? h("button.id.up", { onclick: () => openTicket(ticket.parent), "data-tip": "Open the main ticket" }, partOf(ticket)) : idOf(ticket), !ticket.may_write && h("span.chip", "Read only"), !quick && tag(ticket), ["cancelled", "new"].includes(ticket.status) && statusChip(ticket.status), h("span.grow"),
      ticket.may_edit && h("button.btn", { onclick: () => openForm(ticket) }, icon("edit"), "Edit"),
      ticket.may_edit && ticket.status !== "cancelled" && (ticket.status !== "done" || data.me.super) && h("button.btn.danger.icon", { "data-id": "delete", onclick: () => deleteTicket(ticket), "aria-label": `Delete ticket ${ticket.number}`, "data-tip": "Delete this ticket" }, icon("trash")),
      h("button.btn.icon", { onclick: () => panel.close(), "aria-label": "Close" }, icon("close"))),
    h("h1", ticket.title),
    ticket.status === "cancelled" ? h("p.note", "This ticket was deleted. ", ticket.may_edit && h("button.more", { onclick: () => bringBack(ticket).then(refreshPanel) }, "Bring it back"))
      : h(".steps", { role: "group", "aria-label": "Status" }, steps.map((status) => h("button", { "aria-pressed": String(ticket.status === status), disabled: ticket.status !== status && !mayMove(ticket, status), style: { "--tone": TONES[status] },
      onclick: () => ticket.status !== status && changeStatus(local, status).then(refreshPanel) }, LABELS[status])))),
    ticket.may_edit && ticket.owner && isOpen(ticket) && !moves(ticket) && h("p.small.soft", `Only ${nameOf(ticket.owner)} says how far this is. You can still change it, give it to someone else or delete it.`),
    data.me.directs && ticket.may_write && !ticket.may_edit && h("p.small.soft", `${nameOf(ticket.requester)} raised this, so you can look and write a message, but not change it.`),
    ready(ticket) && h("p.note.good", "Every subticket is done.", mayMove(ticket, "done") ? " Have a look, then move it to Done." : ""),
    ticket.status === "blocked" && h("p.note", ticket.stuck ? waitsOn(ticket) : ticket.reason ? `Waiting on: ${ticket.reason}` : "Blocked. No reason given yet."),
    ticket.undelivered && h("p.note", ticket.undelivered === "blocked" ? `Telegram refused this message, most likely because ${nameOf(ticket.owner)} has blocked the bot. Please tell them yourself.`
      : person(ticket.owner)?.joined ? "Telegram hasn't delivered this yet. The bot keeps trying." : `${nameOf(ticket.owner)} hasn't joined the bot, so they haven't seen this. ${data.me.super ? "The link to send them is on the Team page." : ""}`),
    h("dl", h("dt", "Owner"), h("dd.row", face(ticket.owner), quick ? h("select", { name: "owner", "aria-label": "Owner", onchange: set("owner", Number) }, !ticket.owner && h("option", { value: "" }, "Choose who does it"), ownerOptions(ticket)) : ticket.owner ? nameOf(ticket.owner) : "Nobody yet"),
      h("dt", "Priority"), h("dd", quick ? h("select", { name: "priority", "aria-label": "Priority", class: ticket.priority || "", onchange: set("priority") }, priorityOptions(ticket)) : tag({ priority: ticket.priority }) || h("span.soft", "Not set")),
      h("dt", "Due"), h("dd.row", quick && h("input", { name: "due", type: "date", "aria-label": "Due", min: firstDue(ticket), value: ticket.due || "", onchange: set("due"), onblur: (event) => event.target.value && event.target.value < "1000" && set("due")(event) }), quick ? isLate(ticket) && dueChip(ticket) : dueChip(ticket) || h("span.soft", "Not set")),
      h("dt", "Program"), h("dd", (ticket.project && h("span.code", ticket.project)) || h("span.soft", "Not set")), h("dt", "Raised by"), h("dd.row", face(ticket.requester), nameOf(ticket.requester), h("span.small.soft", since(ticket.created)), selfMark(ticket))),
    (ticket.parts || ticket.may_split) && h("section", h(".row", h("h2", "Subtickets"), progress(ticket), h("span.grow"),
      ticket.may_split && h("button.btn", { onclick: () => openForm(null, ticket) }, icon("plus"), "Add")),
      ticket.subtickets.length > 0 && h(".inner", ticket.subtickets.map((part) => ticketLine({ ...part, parent: null }, true)))),
    h("section", h("h2", "Details"), h("p.text", { style: { "margin-top": "6px" } }, ticket.details || "None")),
    h("details.table", h("summary", "What was said"), h("p.said", ticket.said)),
    h("details.table", h("summary", `History (${ticket.history.length})`), h("ul.past", ticket.history.filter((line) => !["comment", "file"].includes(line.kind)).map((line) =>
      h("li", face(line.who), h("div", h("b", nameOf(line.who)), " ", line.text, " ", h("span.small.soft", since(line.at))))))),
    discussion(ticket, talk));
  const label = `Ticket ${ticket.number}: ${ticket.title}`;
  if (!same || !ticket.may_write === !!panel.querySelector(".composer")) present(panel, label, inside, ticket.may_write ? composer(ticket) : "");
  else { // the message box stays as it is, so nobody loses their place while typing
    const old = panel.querySelector(".inside"), unfolded = [...old.querySelectorAll("details")].map((part) => part.open);
    if (reading) inside.querySelectorAll("details").forEach((part, i) => (part.open = unfolded[i]));
    old.replaceWith(inside);
    present(panel, label);
    if (ticket.may_write) $("tells").textContent = tellsText(ticket.tells);
  }
  readOpen();
  if (reading) panel.scrollTop = talked < talk.length ? panel.scrollHeight : scrolled;
  else panel.focus(), (panel.scrollTop = 0);
}

/** The thread, as a chat: mine on the right, everyone else on the left. Replies sent in Telegram land here too. */
function discussion(ticket, talk) {
  return h("section.talk", { "aria-label": "Discussion" }, h("h2", "Discussion"),
    !talk.length && h("p.soft.small", ticket.may_write ? "No messages yet. Ask a question or add a file." : "No messages yet."),
    talk.map((line) => h(".message", { class: line.who === data.me.id ? "mine" : "", "data-line": line.id }, line.who !== data.me.id && face(line.who),
      h("div", h(".small.soft", line.who === data.me.id ? "You" : nameOf(line.who), ", ", since(line.at)), line.file ? attachment(line) : h(".said", line.text)))));
}

function composer(ticket) {
  const submit = async (event) => {
    event.preventDefault();
    const box = event.target.words, text = box.value.trim();
    if (!text || box.readOnly) return; // a second tap while the first is still going would send it twice
    box.readOnly = true;
    if (await send(`/api/ticket/${ticket.id}/comment`, "POST", { text })) box.value = "", box.dispatchEvent(new Event("input", { bubbles: true }));
    box.readOnly = false;
    refreshPanel();
  };
  return h("form.composer", { onsubmit: submit },
    h("label.btn.icon", { "data-tip": "Attach files" }, h("input", { name: "files", type: "file", multiple: true, "aria-label": "Attach files", onchange: (event) => upload(ticket.id, event.target) }), icon("clip")),
    h("textarea", { name: "words", rows: 1, maxlength: 4000, "aria-label": "Message", "aria-describedby": "tells", placeholder: "Write a message",
      onkeydown: (event) => event.key === "Enter" && !event.shiftKey && matchMedia("(pointer: fine)").matches && (event.preventDefault(), event.target.form.requestSubmit()) }),
    h("button.btn.main.icon", { "aria-label": "Send message" }, icon("send")),
    h("p.small.soft", { id: "tells" }, tellsText(ticket.tells)));
}

const tellsText = (names) => names.length ? `${new Intl.ListFormat("en-GB").format(names)} ${names.length > 1 ? "get" : "gets"} this in Telegram` : "Nobody else gets this in Telegram";

function attachment(line) {
  const address = `/api/file/${line.file}`, picture = /\.(png|jpe?g|gif|webp)$/i.test(line.text);
  const show = (event) => (event.preventDefault(), present($("picture"), line.text, h("button", { "aria-label": "Close the picture", onclick: () => $("picture").close() }, h("img", { src: address, alt: line.text }))));
  return h("a.file", { href: address, target: "_blank", download: picture ? undefined : line.text, onclick: picture && show }, picture ? h("img", { src: address, alt: line.text, loading: "lazy" }) : icon("export"), h("span.cut", line.text));
}

async function upload(id, input) {
  for (const file of input.files) {
    if (file.size > 25e6) say(`${file.name} is over 25 MB`, true);
    else if (await request(`/api/ticket/${id}/file?name=${encodeURIComponent(file.name)}`, { method: "POST", headers: { "x-board": "1" }, body: file })) say(`Added ${file.name}`);
  }
  input.value = ""; // so the same file can be chosen again
  refreshPanel();
}

const ownerOptions = (ticket, project = ticket?.project) => data.people.filter((someone) => someone.active && (data.me.gives.includes(someone.id) || someone.id === ticket?.owner)).map((someone) => {
  const code = project?.toUpperCase(), finished = data.me.directs && data.done[someone.id]?.[code];
  const open = data.tickets.filter((one) => one.owner === someone.id && isOpen(one)).length;
  const load = someone.away ? `away till ${weekDate(someone.away)}` : data.me.directs && (open ? `${open} open` : "free");
  const more = [load, finished && `${finished} done on ${code}`].filter(Boolean).join(", ");
  return { place: [!!someone.away, someone.role === "manager", data.me.directs ? open : 0], option: personOption(someone, someone.id === (ticket ? ticket.owner : data.me.sends_to), more ? ` (${more})` : "") };
  // here before away, engineers and admins before project managers, then whoever has the least open
}).sort(({ place: a }, { place: b }) => a[0] - b[0] || a[1] - b[1] || a[2] - b[2]).map((one) => one.option);
const priorityOptions = (ticket) => [h("option", { value: "" }, "Not set"), ...Object.entries(PRIORITY).map(([code, text]) => h("option", { value: code, selected: ticket?.priority === code }, `${code} ${text}`))];

/** Save only what this person changed; the rest may have been changed by someone else meanwhile. */
async function saveFields(id, changed) {
  const latest = await get(`/api/ticket/${id}`);
  if (!latest) return null;
  const { title, details, owner, project, priority, due } = { ...latest, ...changed };
  // someone who left stays the owner of what they finished
  return send(`/api/ticket/${id}`, "PUT", { title, details, owner: person(owner)?.active ? owner : null, project, priority, due });
}

/** The programs there are, or a new one typed in. */
function programField(now) {
  const typed = () => h("input", { name: "project", maxlength: 40, autocomplete: "off", "aria-label": "Program", placeholder: "Name of the program" });
  const known = [...new Set([...data.projects, now].filter(Boolean))];
  if (!known.length) return typed();
  const menu = h("select", { name: "project", "aria-label": "Program", onchange: () => {
    if (menu.value !== "+") return;
    const box = typed();
    menu.replaceWith(box), box.focus();
  } }, h("option", { value: "" }, "No program"), known.map((code) => h("option", { value: code, selected: code === now }, code)), h("option", { value: "+" }, "New program…"));
  return menu;
}

/** A ticket for the same work as this title, open ones first. twin() in bot.py finds them the same way. */
function twin(title, project, main) {
  const gist = (text) => new Set((text.toLowerCase().match(/[a-z0-9]+/g) || []).filter((word) => !SMALL.has(word)));
  const fresh = gist(title), inside = (one, other) => [...one].every((word) => other.has(word));
  return fresh.size && [...new Map([...(older || []), ...data.tickets].map((ticket) => [ticket.id, ticket])).values()]
    .filter((ticket) => (isOpen(ticket) || ticket.status === "done") && (ticket.parent || null) === (main?.id || null) && (!project || !ticket.project || ticket.project === project))
    .sort((a, b) => (a.status === "done") - (b.status === "done") || b.id - a.id)
    .find((ticket) => {
      const old = gist(ticket.title), within = inside(old, fresh), around = inside(fresh, old);
      return (within && around) || (Math.min(old.size, fresh.size) > 2 && (within || around));
    });
}

/** Taken off the board for everybody. Whoever works on it is told, so it is asked once more. */
async function deleteTicket(ticket) {
  const left = ticket.parts ? ticket.parts.total - ticket.parts.done : 0;
  const told = left ? " Everyone working on them will be told." : ticket.owner && ticket.owner !== data.me.id && isOpen(ticket) ? ` ${nameOf(ticket.owner)} will be told.` : "";
  if (!(await sure(`Delete ${ticket.number}, “${ticket.title}”${left ? `, and its ${plural(left, "open subticket")}` : ""}?${told}`, "Delete ticket", true, "Keep ticket"))) return;
  const saved = await send(`/api/ticket/${ticket.id}/status`, "POST", { status: "cancelled" });
  felt(saved);
  if (!saved) return;
  $("panel").close();
  undoable(`${ticket.number} deleted`, () => bringBack(ticket));
}

async function bringBack(ticket) {
  const saved = await send(`/api/ticket/${ticket.id}/status`, "POST", { status: "assigned" });
  felt(saved);
  if (saved) say(`${ticket.number} is back`);
}

/** `ticket`: one to edit. `main`: the ticket to add a subticket to. Neither: a new ticket. */
function openForm(ticket, main) {
  const form = $("form"), team = ownerOptions(ticket, (ticket || main)?.project);
  const heading = ticket ? `Edit ${ticket.number}` : main ? `New subticket of ${main.number}` : "New ticket", only = !ticket && team.length === 1;
  const field = (label, control) => h("label", label, control);
  const read = () => {
    const { title, details, owner, project, priority, due } = form.querySelector("form").elements;
    return { title: title.value, details: details.value, owner: Number(owner.value) || null, project: project.value, priority: priority.value || null, due: due.value || null };
  };
  const changes = () => Object.fromEntries(Object.entries(read()).filter(([key, value]) => value !== first[key]));
  const leave = async () => (!Object.keys(changes()).length || (await sure("Close this without saving what you wrote?", "Throw it away", true, "Keep writing"))) && form.close();
  const note = h("p.note"), warn = (event) => {
    const { owner, project, due } = form.querySelector("form").elements;
    if (event?.target.name === "project" && project.value !== "+") { // the counts in the menu are for this program
      const chosen = owner.value, blank = [...owner.options].filter((one) => !one.value);
      owner.replaceChildren(...blank, ...ownerOptions(ticket, project.value));
      owner.value = chosen;
    }
    note.textContent = leaveNote(person(Number(owner.value)), due.value);
    note.hidden = !note.textContent;
  };
  const known = h("p.note", { hidden: true, role: "status" });
  const compare = () => {
    const { title, project } = read(), same = !ticket && twin(title, project, main);
    known.hidden = !same;
    same && known.replaceChildren(main ? same.number : h("button.more", { type: "button", onclick: () => openTicket(same.id), "data-tip": "Look at it, this form stays open" }, same.number), same.status === "done" ? ` looks the same and was finished${same.owner ? ` by ${nameOf(same.owner)}` : ""} on ${longDate(same.done)}.` : " looks the same and is still open.");
  };
  present(form, heading, h(".inside", h("form", { onchange: warn, oninput: compare, onsubmit: async (event) => {
    event.preventDefault();
    const save = event.submitter;
    save.disabled = true;
    const saved = await (ticket ? saveFields(ticket.id, changes()) : send("/api/ticket", "POST", { ...read(), parent: main?.id ?? null }));
    save.disabled = false;
    if (!saved) return;
    form.close();
    say(`${ticket ? "Saved" : "Raised"} ${saved.number}`);
    saved.later?.length && say(`Still due after it: ${saved.later.join(", ")}. Change their dates too.`, true);
  } },
    h("h1", heading), main && h("p.soft", main.title),
    !ticket && !data.me.raises && h("p.soft", "For work somebody gave you directly. It goes on your own list, and your admin can see it there. Say in the details who asked for it."),
    field("Title", h("input", { name: "title", required: true, maxlength: 200, value: ticket?.title || "", placeholder: "Close timing on the channelizer" })), known,
    field("Details", h("textarea", { name: "details", maxlength: 40000, rows: 6 }, ticket?.details || "")),
    h(".pair",
      Object.assign(field(data.me.role === "manager" ? "Send to" : "Owner", h("select", { name: "owner", required: data.me.role === "manager" || !!person(ticket?.owner)?.active }, !only && h("option", { value: "" }, "Nobody yet"), team)),
        { hidden: only && !data.me.raises }), // an engineer adds to their own list, so there is nothing to choose
      field("Priority", h("select", { name: "priority" }, priorityOptions(ticket || main)))),
    h(".pair",
      field("Due", h("input", { name: "due", type: "date", min: firstDue(ticket), value: ticket?.due || "" })),
      field("Program", ticket?.parent || main ? h("input", { name: "project", readonly: true, value: (ticket || main).project || "", placeholder: "None yet", "data-tip": "The same as the main ticket.\nChange it there, and all its subtickets follow." }) : programField(ticket?.project || ""))),
    note,
    h(".end", h("button.btn", { type: "button", onclick: leave }, "Close"), h("button.btn.main", ticket ? "Save changes" : main ? "Add subticket" : data.me.raises ? "Raise ticket" : "Add to my list")))));
  const first = read();
  form.oncancel = (event) => (event.preventDefault(), leave()); // Escape, or Back on a phone
  warn();
  ticket || older || loadOlder().then(() => form.open && compare());
  form.querySelector(ticket && !ticket.owner ? "[name=owner]" : "[name=title]").focus();
}

// --- news: what happened that they haven't seen ------------------------------

let announced = null; // ids of news that has had its message, or was there when the page opened

const unread = (id) => data.news.some((item) => item.ticket === id);
const newMark = (id) => unread(id) && h("span.chip.fresh", "New");
/** The ticket they are looking at right now. */
const watched = () => (!document.hidden && $("panel").open ? Number($("panel").dataset.id) : null);

/** `ticket` null: all of it. The page changes at once, and the server tells their other devices. */
function markRead(ticket) {
  data.news = ticket === null ? [] : data.news.filter((item) => item.ticket !== ticket);
  drawNews();
  update();
  send("/api/read", "POST", { ticket });
}

const readOpen = () => unread(watched()) && markRead(watched());

/** The bell, the tab's title and the list if it is open. */
function drawNews() {
  const count = data.news.length, bell = $("bell"), badge = bell.querySelector(".count");
  bell.hidden = false;
  bell.setAttribute("aria-label", count ? `Notifications, ${plural(count, "ticket")} with news` : "Notifications, nothing new");
  badge.hidden = !count;
  badge.textContent = count > 99 ? "99+" : String(count);
  retitle();
  if ($("news").open) fillNews();
}

const retitle = () => (document.title = `${data.news.length ? `(${data.news.length}) ` : ""}${viewName(place().view)} · ${COMPANY}`);

function fillNews() {
  const box = $("news"), had = box.contains(document.activeElement), on = document.activeElement.dataset.id;
  box.replaceChildren(h(".inside",
    h(".row", h("h2.grow", "Notifications"), data.news.length > 0 && h("button.btn", { onclick: () => markRead(null) }, "Mark all as read"),
      h("button.btn.icon", { onclick: () => box.close(), "aria-label": "Close" }, icon("close"))),
    data.news.length ? h("ul", data.news.map((item) => h("li", item.title === null
      ? h(".item", h("span.grow", item.line, h(".small.soft", since(item.at))), h("button.btn", { "data-id": `news-${item.ticket}`, onclick: () => markRead(item.ticket) }, "Mark read"))
      : h("button.item", { "data-id": `news-${item.ticket}`, onclick: () => openNews(item) }, h("span", { "aria-hidden": "true" }, face(item.who)),
        h("span.grow", h("span.gist", item.line), h("span.row.small.soft", h("span.cut.grow", item.title), since(item.at))))))
    ) : h("p.soft", "Nothing new. You're all caught up.")));
  if (had) (box.querySelector(`[data-id="${on}"]`) || box.querySelector("button")).focus(); // the list was rebuilt under them
}

async function openNews(item) {
  $("news").close();
  await openTicket(item.ticket);
  const panel = $("panel"), message = item.talk && panel.dataset.id === String(item.ticket) && panel.querySelector(`[data-line="${item.talk}"]`);
  if (!message) return;
  const show = () => message.isConnected && (panel.scrollTop = message.offsetTop - panel.clientHeight / 3); // not scrollIntoView: the panel is still sliding in
  show();
  // a picture gets its height only when it arrives, and would end up below the message box
  panel.querySelectorAll(".talk img").forEach((image) => image.complete || ((image.loading = "eager"), image.addEventListener("load", show, { once: true })));
}

/** A short message for news that arrives while they are on the page, once each. */
function announce() {
  if (document.hidden || $("form").open) return; // said when they are back
  const fresh = data.news.filter((item) => !announced.has(item.id));
  fresh.forEach((item) => announced.add(item.id));
  if ($("news").open) return;
  for (const item of fresh.filter((item) => item.ticket !== watched()).slice(0, 3)) {
    const words = [h("span.gist", item.line), item.title !== null && h("span.small.cut", item.title)];
    const toast = say(item.title === null ? h("div", words) : h("button", { onclick: () => { toast.remove(); openNews(item); } }, words), false, true);
    const leave = () => setTimeout(() => (toast.matches(":hover, :focus-within") ? leave() : toast.remove()), 8000);
    leave();
  }
}

$("bell").addEventListener("click", () => (present($("news"), "Notifications"), fillNews()));

// --- frame, live updates and movement ---------------------------------------

const VIEWS = {
  overview: ["Overview", overview, "Home"], board: ["Board", board, "Board"], list: ["Tickets", list, "Tickets"], finished: ["Finished", finished, "Done"],
  people: ["Workload", people, "Load"], calendar: ["Calendar", calendar, "Dates"], team: ["Team", team, "Team"],
};

const mayOpen = (view) => (view === "team" ? data.me.super : view === "people" ? data.me.reads_all || data.me.directs : view === "list" ? data.me.raises : true);
const viewName = (view, short) => (view === "overview" && !data.me.raises ? (short ? "Work" : "My work") : VIEWS[view][short ? 2 : 0]);

function sideBar(view) {
  const open = outer(data.tickets.filter((ticket) => isOpen(ticket) && chosen(ticket))).length;
  const waiting = data.asking > 0 && h("span.chip.count.num", { "data-tip": "Waiting for approval" }, String(data.asking));
  $("side").replaceChildren(...[
    h(".brand", h("img", { src: "/static/icon.svg", alt: "" }), h("span", COMPANY, h("small", "Work board"))),
    h("button.btn.main.new", { "data-id": "new", "aria-label": "New ticket", onclick: () => openForm() }, icon("plus"), h("span", "New ticket")),
    h("button.seek", { "data-id": "seek", "aria-label": "Find anything", onclick: openFind }, icon("search"), h("span", "Find anything"), h("kbd", "Ctrl K")),
    h("nav", { "aria-label": "Pages" }, pages().map((key) =>
      h("button.nav", { class: underThumb().includes(key) ? "" : "extra", "data-id": `nav-${key}`, "aria-current": view === key ? "page" : undefined, "aria-label": viewName(key) + (key === "board" ? `, ${open} open` : key === "team" && data.asking ? `, ${data.asking} waiting` : ""), onclick: () => go(key) }, icon(key), h("span.wide", viewName(key)), h("span.short", viewName(key, true)), key === "board" && h("span.count.num", String(open)), key === "team" && waiting)),
      h("button.btn.float", { "data-id": "plus", "aria-label": "New ticket", onclick: () => openForm() }, icon("plus")),
      h("button.nav.menu", { "data-id": "nav-more", "aria-haspopup": "dialog", "aria-current": underThumb().includes(view) ? undefined : "true", onclick: openMore }, icon("more"), h("span.short", "More"), waiting && waiting.cloneNode(true))),
    h(".who", face(data.me.id), h("div.grow", h(".cut", data.me.name), h("small", ROLES[data.me.role])), h("button", { "data-id": "colours", onclick: openMore, "aria-label": "Colours, light or dark, sign out", "data-tip": "Colours, sign out" }, icon("more")))]);
}

const pages = () => Object.keys(VIEWS).filter(mayOpen);
const underThumb = () => ["overview", "board", data.me.raises ? "list" : "calendar"]; // on a phone; the others are under More
const signOut = async () => (await send("/logout", "POST", {})) && location.reload();

// --- find anything: pages, tickets, programs and people, all from one box ----

/** What fits the words, the closest first. Only what this person may see is on this page at all. */
function hits(q) {
  const words = q.toLowerCase().split(/\s+/).filter(Boolean), fits = (text) => words.every((word) => text.toLowerCase().includes(word)), all = widely();
  const live = new Set(data.tickets.map((ticket) => ticket.id)), tickets = words.length ? [...data.tickets, ...(older || []).filter((ticket) => !live.has(ticket.id))].filter((ticket) => ticket.status !== "cancelled" && words.every((word) => textOf(ticket).includes(word))) : [];
  const far = (ticket) => ([String(ticket.id), ticket.number.toLowerCase()].includes(words.join(" ").replace("#", "")) ? 0 : fits(ticket.title) ? 1 : 2) + (isOpen(ticket) ? 0 : 0.5);
  return [
    ...tickets.sort((a, b) => far(a) - far(b) || byUrgency(a, b)).slice(0, 7).map((ticket) => ({ open: () => openTicket(ticket.id), show: [face(ticket.owner), h("span.grow.cut", ticket.title), idOf(ticket), statusChip(ticket.status)] })),
    ...(words.length ? data.projects.filter(fits).slice(0, 3).map((code) => ({ open: () => go("board", { project: code, ...all }), show: [icon("layers"), h("span.grow", code), h("span.small.soft", "Program")] })) : []),
    ...(words.length && data.me.raises ? data.people.filter((someone) => someone.active && fits(someone.name)).slice(0, 4).map((someone) => ({ open: () => go("board", { owner: someone.id, ...all }), show: [face(someone.id), h("span.grow", someone.name), h("span.small.soft", "Their tickets")] })) : []),
    ...pages().filter((key) => fits(viewName(key))).map((key) => ({ open: () => go(key), show: [icon(key), h("span.grow", viewName(key)), h("span.small.soft", "Page")] })),
    ...(data.me.directs && fits("Programs, add or rename") ? [{ open: () => openPrograms(), show: [icon("layers"), h("span.grow", "Programs"), h("span.small.soft", "Add or rename")] }] : []),
    ...(fits("New ticket") ? [{ open: () => openForm(), show: [icon("plus"), h("span.grow", "New ticket"), h("kbd", "C")] }] : []),
  ];
}

function openFind() {
  const box = $("find"), list = h(".hits", { id: "hits", role: "listbox", "aria-label": "Results" });
  let found = [], at = 0;
  const pick = (one) => (box.close(), one?.open());
  const mark = (to) => {
    at = Math.max(0, Math.min(found.length - 1, to));
    [...list.children].forEach((row, i) => row.setAttribute("aria-selected", String(i === at)));
    list.children[at]?.scrollIntoView({ block: "nearest" });
    input.setAttribute("aria-activedescendant", `hit-${at}`);
  };
  const fill = () => {
    found = hits(input.value);
    list.replaceChildren(...(found.length ? found.map((one, i) => h("button.hit", { id: `hit-${i}`, role: "option", tabindex: -1, onclick: () => pick(one), onpointermove: () => at !== i && mark(i) }, one.show)) : [h("p.empty", { style: { padding: "18px" } }, "Nothing matches that.")]));
    if (found.length) mark(0);
  };
  const input = h("input", { name: "find", type: "search", autocomplete: "off", placeholder: "A ticket, a number, a program or a person", "aria-label": "Find anything", role: "combobox", "aria-expanded": "true", "aria-controls": "hits", oninput: fill,
    onkeydown: (event) => {
      const by = { ArrowDown: 1, ArrowUp: -1 }[event.key];
      if (by) event.preventDefault(), mark(at + by);
      if (event.key === "Enter") event.preventDefault(), pick(found[at]);
      if (event.key === "Escape") event.preventDefault(), box.close(); // a search field would only empty itself
    } });
  present(box, "Find anything", h(".inside", h(".search", icon("search"), input), list));
  fill();
  input.focus();
  if (!older) loadOlder().then(() => box.open && fill());
}

// --- look: light or dark and the colours, kept on this device ---------------

const SCHEMES = { radar: ["Radar", "#35f0a1"], trace: ["Trace", "#ffe03d"], waterfall: ["Waterfall", "#5b93ff"], ice: ["Ice", "#22dcf2"] };

/** The first and last day someone is away. It ends by itself; "Back at work" ends it sooner. */
function openLeave(someone) {
  const form = $("form"), mine = someone.id === data.me.id, heading = mine ? "My leave" : `Leave for ${someone.name}`, [first, last] = someone.leave || [data.today, ""];
  const put = async (days, words) => (await send(`/api/away/${someone.id}`, "POST", days)) && (form.close(), say(words));
  const field = (label, name, value, min) => h("label", label, h("input", { name, type: "date", required: true, value, min }));
  present(form, heading, h(".inside", h("form", { onsubmit: (event) => {
    event.preventDefault();
    const { first, last } = event.target.elements;
    put({ first: first.value, last: last.value }, "Saved");
  } },
    h("h1", heading),
    h("p.soft", mine ? "No morning or evening message while you are away, and everything else arrives without sound." : "No morning or evening message while they are away, and everything else arrives without sound."),
    h(".pair", field("First day", "first", first), field("Last day", "last", last, data.today)),
    h(".end", h("button.btn", { type: "button", onclick: () => form.close() }, "Close"), someone.leave && h("button.btn", { type: "button", onclick: () => put({}, mine ? "Welcome back" : `${someone.name} is back`) }, "Back at work"), h("button.btn.main", "Save")))));
}

function openMore() {
  const light = (name, text) => h("button", { "aria-pressed": String(document.documentElement.dataset.theme === name), onclick: () => (keepTheme(name), openMore()) }, text);
  present($("more"), "More", h(".inside", h(".row", h("h1.grow", matchMedia("(max-width:860px)").matches ? "More" : "Look and feel"), h("button.btn.icon", { "aria-label": "Close", onclick: () => $("more").close() }, icon("close"))),
    h(".pages", pages().filter((key) => !underThumb().includes(key)).map((key) => h("button.btn", { "data-id": `go-${key}`, onclick: () => ($("more").close(), go(key)) }, icon(key), viewName(key), key === "team" && data.asking > 0 && h("span.chip.blocked", String(data.asking))))),
    h(".swatches", { role: "group", "aria-label": "Colours" }, Object.entries(SCHEMES).map(([key, [name, colour]]) =>
      h("button.swatch", { "aria-pressed": String(document.documentElement.dataset.scheme === key), style: { "--tone": colour }, onclick: () => (keepScheme(key), openMore()) }, h("i"), name))),
    h("button.btn", { "data-id": "my-leave", onclick: () => ($("more").close(), openLeave(person(data.me.id))) }, icon("calendar"), person(data.me.id).away ? awayTill(person(data.me.id)) : person(data.me.id).leave ? `Away from ${shortDate(person(data.me.id).leave[0])}` : "My leave"),
    h(".row", h(".pick", { role: "group", "aria-label": "Light or dark" }, light("light", "Light"), light("dark", "Dark")), h("span.grow"), h("button.btn", { onclick: signOut }, icon("out"), "Sign out"))));
}

const setScheme = (name) => (document.documentElement.dataset.scheme = SCHEMES[name] ? name : "radar");
const keepScheme = (name) => setScheme((localStorage.scheme = name));
const keepTheme = (name) => setTheme((localStorage.theme = name));
setScheme(localStorage.scheme);
const setTheme = (name) => (document.documentElement.dataset.theme = name);
setTheme(localStorage.theme || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light"));

/** What a person is on, so the redrawn page can put them back there. */
function focusKey() {
  const on = document.activeElement?.closest("select") || document.activeElement; // in an open menu they are on an option
  if (!on || on.closest("dialog")) return null;
  return on.dataset.id ? `[data-id="${on.dataset.id}"]` : on.id ? `#${on.id}` : on.name ? `[name="${on.name}"]` : null;
}

let stale = false; // an update is waiting until they finish with a menu or a field
const busy = () => $("main").contains(document.activeElement) && !!document.activeElement.closest("form select, form input, td select");

/** Redraw because of news, not because of something this person did. */
function update() {
  stale = busy();
  if (!stale) draw({ news: true });
}
// a moment later, because the press that takes them out of the field may be on a button that a redraw would replace
$("main").addEventListener("focusout", () => setTimeout(() => stale && update(), 400));

/** Redraw. `enter` plays the opening movement; `from` says where a dropped card is flying in from. */
function draw({ enter = false, from = null, news = false } = {}) {
  const { view } = place(), main = $("main");
  const was = {};
  main.querySelectorAll(".ticket[data-id]").forEach((one) => (was[one.dataset.id] = one.getBoundingClientRect()));
  const scroll = main.querySelector(".board")?.scrollLeft, focused = focusKey(), fresh = VIEWS[view][1]().flat().filter(Boolean);
  const at = fresh.findIndex((part) => part.matches(".filters")), inBar = !enter && at >= 0 && (focused === "#search" || (news && !!document.activeElement.closest(".filters")));
  sideBar(view);
  main.classList.toggle("enter", enter);
  if (inBar) { // keep the box they are typing in or the menu they have open: replacing it would close it
    const bar = main.querySelector(".filters");
    [...main.children].forEach((part) => part !== bar && part.remove());
    bar.before(...fresh.slice(0, at)), bar.after(...fresh.slice(at + 1));
    stale = true; // the bar itself catches up when they leave the box
  } else main.replaceChildren(...fresh);
  retitle();
  if (scroll && view === "board") main.querySelector(".board").scrollLeft = scroll;
  if (focused && !inBar) document.querySelector(focused)?.focus({ preventScroll: true });
  main.querySelector(".radar")?.getAnimations({ subtree: true }).forEach((one) => (one.startTime = 0)); // on the page's clock, so a redraw never makes the sweep jump
  hideTip();
  if (view === "board") markTab();
  if (enter) return countUp(main);
  // all places are read before anything moves, so the browser lays the page out once, not once for each card
  [...main.querySelectorAll(".ticket[data-id]")].map((card) => [card, from?.[card.dataset.id] || was[card.dataset.id], card.getBoundingClientRect()]).forEach((move) => glide(...move));
}

const inWindow = (box) => box.bottom > 0 && box.top < innerHeight && box.right > 0 && box.left < innerWidth;

/** Slide a card from where it was to where it is now, if either place can be seen: with hundreds of cards the rest would only cost time. */
function glide(card, old, now) {
  if (calm.matches || !(inWindow(now) || (old && inWindow(old)))) return;
  if (!old) return card.animate([{ opacity: 0, scale: 0.92 }, { opacity: 1, scale: 1 }], { duration: 320, easing: "cubic-bezier(.2,.8,.2,1)" });
  const x = old.left - now.left, y = old.top - now.top;
  if (Math.abs(x) + Math.abs(y) > 1) card.animate([{ translate: `${x}px ${y}px` }, { translate: "0 0" }], { duration: 420, easing: "cubic-bezier(.2,.8,.2,1)" });
}

/** A page's title settles letter by letter when the page opens. */
function settle(title) {
  const text = title.textContent, start = performance.now(), any = () => "01<>/=+#"[Math.floor(Math.random() * 8)];
  title.setAttribute("aria-label", text);
  const step = (now) => {
    const known = Math.floor((now - start) / 16);
    title.textContent = text.slice(0, known) + (known < text.length ? any() + any() : "");
    if (known < text.length && title.isConnected) requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}

function countUp(root) {
  if (calm.matches) return;
  root.querySelectorAll("h1").forEach(settle);
  root.querySelectorAll("[data-count]").forEach((element) => {
    const goal = Number(element.dataset.count), whole = Number.isInteger(goal), start = performance.now();
    const step = (now) => {
      const part = Math.min((now - start) / 700, 1), value = goal * (1 - (1 - part) ** 3);
      element.textContent = part === 1 ? String(goal) : whole ? String(Math.round(value)) : value.toFixed(1);
      if (part < 1 && element.isConnected) requestAnimationFrame(step);
    };
    if (goal) requestAnimationFrame(step);
  });
}

let lastView = null;
addEventListener("hashchange", () => {
  if (!data) return;
  const { view } = place(), opened = view !== lastView;
  lastView = view;
  if (opened) whole = false;
  // a quick second click skips the first animation; that is fine and not an error
  if (opened && document.startViewTransition && !calm.matches) document.startViewTransition(() => draw({ enter: true })).ready.catch(() => {});
  else draw({ enter: opened });
  if (opened) scrollTo(0, 0);
  if (view === "calendar" && opened && innerWidth <= 860) setTimeout(() => document.querySelector(".day.today")?.scrollIntoView(), 60); // today first on a phone
});

let offline = null; // the message on show while the server can't be reached

/** One request. Returns the answer, or null after telling the person what went wrong. */
async function request(path, options) {
  try {
    const answer = await fetch(path, options);
    if (answer.status === 401) return location.reload(), null;
    // 507: the disk is full, and the answer says so. A tunnel or proxy in trouble may answer the board question with anything
    if ((answer.status >= 500 && answer.status !== 507) || (!answer.ok && path.startsWith("/api/board"))) throw answer;
    const body = answer.status === 204 ? {} : answer.ok ? await answer.json() : await answer.json().catch(() => ({}));
    if (offline) offline.remove(), (offline = null), say("Back in touch with the server");
    if (answer.ok) return body;
    say(body.detail || "That couldn't be saved. Check the fields and try again.", true);
  } catch (problem) {
    if (problem === "awake") return {};
    if (!offline) (offline = say("Can't reach the server. Showing the last known state.", true, true)).classList.add("away");
  }
  return null;
}

const get = (path) => request(path, { signal: AbortSignal.timeout(10000) }); // one stuck request must not stop the page updating
const send = (path, method, body) => request(path, { method, headers: { "content-type": "application/json", "x-board": "1" }, body: JSON.stringify(body) });

const pause = (ms) => new Promise((done) => setTimeout(done, ms));
let question = null; // the request that is waiting for news

/** Keeps one request open that the server answers when something changes. */
async function follow() {
  for (;;) {
    // a hidden tab looks only once a minute, enough to keep the count in its title
    if (document.hidden) await new Promise((seen) => (document.addEventListener("visibilitychange", seen, { once: true }), setTimeout(seen, 60000)));
    question = new AbortController();
    const limit = setTimeout(() => question.abort(), 40000);
    const latest = await request(`/api/board?version=${encodeURIComponent(data?.version || "")}`, { signal: question.signal });
    clearTimeout(limit);
    while (dragging) await pause(200);
    if (latest?.version) show(latest);
    else if (!latest) await pause(3000);
  }
}

let built = null; // which build of the dashboard this page is

/** The dashboard itself was changed: load the new one, unless they are in the middle of something. Asked again every minute. */
function renew() {
  if (!data || data.build === built || offline || dragging || busy() || document.querySelector("dialog[open]") || (place().view === "team" && data.asking)) return false;
  location.reload();
  return true;
}

function show(latest) {
  const first = !data;
  if (data && (data.me.id !== latest.me.id || data.me.role !== latest.me.role || data.me.scope !== latest.me.scope)) return location.reload(); // other tickets are theirs to see now, so nothing of before may stay
  data = latest;
  built ??= data.build;
  if (renew()) return;
  announced ??= new Set(data.news.map((item) => item.id));
  readOpen(); // a reply to the ticket in front of them never counts as unread
  if (place().view === "team") loadTeam();
  else crew = null;
  if (first) (lastView = place().view), draw({ enter: true });
  else update();
  drawNews();
  announce();
  const asked = Number(new URLSearchParams(location.search).get("ticket")); // a link the bot made for one ticket
  if (first && asked) history.replaceState(null, "", `/${location.hash}`), openTicket(asked);
  if (!first && !$("form").open) refreshPanel();
}

// Inside Telegram: fill the window, don't close it when someone scrolls up, and let Back close a ticket before the whole page.
const telegram = window.TelegramWebviewProxy && ((event, values = {}) => window.TelegramWebviewProxy.postEvent(event, JSON.stringify(values)));
if (telegram) {
  telegram("web_app_ready"), telegram("web_app_expand"), telegram("web_app_setup_swipe_behavior", { allow_vertical_swipe: false });
  const back = () => telegram("web_app_setup_back_button", { is_visible: !!document.querySelector("dialog[open]") || place().view !== "overview" });
  const heard = (event) => {
    if (event !== "back_button_pressed") return;
    const open = [...document.querySelectorAll("dialog[open]")].pop();
    open ? open.close() : go("overview");
  };
  window.Telegram = { WebView: { receiveEvent: heard } }; // phones
  window.TelegramGameProxy = { receiveEvent: heard }; // computers
  new MutationObserver(back).observe(document.body, { attributes: true, attributeFilter: ["open"], subtree: true });
  addEventListener("hashchange", back);
  // header, background and bottom bar in the page's real colours; older Telegram ignores what it doesn't know
  const paint = () => {
    const colour = (element, name) => getComputedStyle(element).getPropertyValue(name).trim().replace(/^#(.)(.)(.)$/, "#$1$1$2$2$3$3");
    const bars = colour($("side"), "--side");
    telegram("web_app_set_header_color", { color: bars });
    telegram("web_app_set_background_color", { color: colour(document.documentElement, "--page") });
    telegram("web_app_set_bottom_bar_color", { color: bars });
  };
  paint();
  new MutationObserver(paint).observe(document.documentElement, { attributeFilter: ["data-theme"] });
  // closing asks first only while something typed into a form or a message box is unsent
  let asks = false;
  const unsent = () => {
    const typed = [...document.querySelectorAll("#form[open] :is(input:not([type]), textarea), #panel textarea, main form input")].some((field) => field.value !== field.defaultValue);
    if (typed !== asks) telegram("web_app_setup_closing_behavior", { need_confirmation: (asks = typed) });
  };
  document.addEventListener("input", unsent);
  document.addEventListener("close", unsent, true);
  const redrawn = new MutationObserver(unsent); // another ticket, or a saved form drawn anew
  for (const part of [$("main"), $("panel"), $("form")]) redrawn.observe(part, { childList: true, subtree: true }); // main: a join request that was approved
  // that window can't save files, so they open in the phone's browser
  document.addEventListener("click", async (event) => {
    const link = event.target.closest("a[href^='/api/file/'], a[href^='/export.csv']");
    if (!link || event.defaultPrevented) return;
    event.preventDefault();
    const answer = await send("/api/elsewhere", "POST", { to: link.getAttribute("href") });
    if (answer) telegram("web_app_open_link", { url: answer.link });
  });
}

// These two live on while the page around them is replaced, so they are looked up once.
const tip = $("tip"), toasts = $("toasts");

/** An open dialog covers everything outside it, so messages move into it. */
function lift() {
  const home = [...document.querySelectorAll("dialog[open]")].pop() || document.body;
  if (toasts.parentNode !== home) home.append(toasts);
}

/** Fill a dialog, or keep what is in it, and show it. */
function present(dialog, label, ...content) {
  dialog.setAttribute("aria-label", label);
  if (content.length) dialog.replaceChildren(...content);
  if (!dialog.open) dialog.showModal();
  lift();
}

/** A question before something that can't be taken back with one tap. */
function sure(question, yes, danger = false, no = "Go back") {
  return new Promise((resolve) => {
    let answer = false;
    const box = $("sure"), close = () => box.close();
    present(box, question, h(".inside", h("p.text", question), h(".end", h("button.btn", { onclick: close }, no), h("button.btn", { class: danger ? "danger" : "main", onclick: () => ((answer = true), close()) }, yes))));
    box.addEventListener("close", () => resolve(answer), { once: true });
  });
}

function say(text, bad = false, stay = false) {
  const toast = h(".toast", { class: bad ? "bad" : "" }, text);
  lift();
  toasts.append(toast);
  if (!stay) setTimeout(() => toast.remove(), bad ? 6000 : 3000);
  return toast;
}

// On a phone an open menu puts a shade over the page, so a tap there closes the menu and presses nothing underneath.
let shaded = false;
for (const kind of ["pointerdown", "pointerup", "mousedown", "click"]) addEventListener(kind, (event) => {
  if (kind === "pointerdown") {
    const on = document.activeElement; // on an option: that menu is open
    shaded = on?.tagName === "OPTION" && !on.closest("select").contains(event.target) && matchMedia("(max-width:860px)").matches;
  }
  if (shaded) event.preventDefault(), event.stopPropagation();
}, true);

// tooltips, for the mouse and for the keyboard
const hideTip = () => (tip.hidden = true);
function showTip(event) {
  const target = event.target.closest?.("[data-tip]");
  if (!target || dragging) return hideTip();
  tip.textContent = target.dataset.tip;
  (target.closest("dialog") || document.body).append(tip); // an open dialog covers everything outside it
  tip.hidden = false;
  const box = target.getBoundingClientRect(), size = tip.getBoundingClientRect();
  tip.style.left = `${Math.max(8, Math.min(innerWidth - size.width - 8, box.left + box.width / 2 - size.width / 2))}px`;
  tip.style.top = `${box.top > size.height + 12 ? box.top - size.height - 8 : box.bottom + 8}px`;
}
addEventListener("pointerover", showTip);
addEventListener("focusin", showTip);

/** Point at a ticket or a person in a list, and the radar shows where that is. */
function aim(event) {
  const ids = event.target.closest?.("[data-aim]")?.dataset.aim.split(" ") || [];
  document.querySelectorAll(".blip").forEach((blip) => blip.classList.toggle("aimed", ids.includes(blip.dataset.aim)));
}
addEventListener("pointerover", aim);
addEventListener("focusin", aim);
addEventListener("scroll", hideTip, true);

/** The edge of the card under the mouse lights up where the mouse is. */
document.addEventListener("pointermove", ({ target, clientX, clientY }) => {
  const card = target.closest?.(".box, .tile, .ticket"), at = card?.getBoundingClientRect();
  if (at) card.style.setProperty("--x", `${clientX - at.left}px`), card.style.setProperty("--y", `${clientY - at.top}px`);
}, { passive: true });
for (const dialog of document.querySelectorAll("dialog")) {
  // a click beside it closes a ticket, but never a form that may hold something typed
  dialog.addEventListener("click", (event) => event.target === dialog && !dialog.querySelector("form:not(.composer)") && dialog.close());
  dialog.addEventListener("close", () => (hideTip(), lift()));
}
$("panel").addEventListener("close", () => {
  wanted = null;
  // opening unread news redraws the card they came from, so the dialog has nothing to hand focus back to
  const on = document.activeElement; // the browser may not have moved it out of the closed panel yet
  if (on === document.body || $("panel").contains(on)) $("main").querySelector(`[data-id="${$("panel").dataset.id}"]`)?.focus({ preventScroll: true });
});
$("form").addEventListener("close", () => (($("form").oncancel = null), refreshPanel())); // it wasn't updated while the form was over it
$("panel").addEventListener("focusout", (event) => event.target.closest("dl :is(select, input)") && setTimeout(refreshPanel, 400)); // nor while they were in a menu
addEventListener("keydown", (event) => {
  if (event.key.toLowerCase() === "k" && (event.ctrlKey || event.metaKey) && data) return event.preventDefault(), void (document.querySelector("dialog[open]") || openFind());
  if (event.target.closest("input,textarea,select") || event.ctrlKey || event.metaKey || document.querySelector("dialog[open]")) return;
  if (event.key === "/") event.preventDefault(), $("search")?.focus();
  if (event.key === "c" && data) event.preventDefault(), openForm();
});

// a phone that wakes up holds a dead connection, so ask again at once
document.addEventListener("visibilitychange", () => {
  if (document.hidden) return;
  if (data) data.version = ""; // ask for everything, so nothing read on another device meanwhile is announced
  question?.abort("awake");
});
addEventListener("online", () => question?.abort("awake"));
setInterval(() => renew() || document.querySelectorAll("time").forEach((one) => (one.textContent = ago(one.dataset.at))), 60000); // asks the server nothing
follow();

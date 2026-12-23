"""Voice note -> transcript -> ticket -> check. Runs entirely on this PC; no Telegram code here."""

import logging
import os
import re
import sysconfig
from calendar import month_abbr, month_name
from datetime import date, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import BinaryIO, Callable, Iterable, Literal, NamedTuple
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel

log = logging.getLogger("ticket")
IST = ZoneInfo("Asia/Kolkata")
VOCAB_FILES = [Path(__file__).with_name(name) for name in ("vocab.private.txt", "vocab.txt")]  # the first is optional and never shared
WEEKDAYS = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()


class Ticket(BaseModel):
    # the model fills these in order; with details first it guesses the other fields far less
    title: str
    details: str
    owner: str | None
    project_code: str | None
    priority: Literal["P1", "P2", "P3"] | None
    due_date: date | None


# --- names and terms --------------------------------------------------------


class Words(NamedTuple):
    names: list[str]  # everyone in people.csv
    terms: list[str]  # the vocabulary files
    projects: list[str]  # the terms that are our own boards and programs
    listen: list[str]  # the hardest terms, which the speech model is told to expect
    heard_as: dict[str, str]  # nickname or mishearing -> the right word


def load_words(people: Iterable[tuple[str, str]]) -> Words:
    """Names with their nicknames, plus the vocabulary files, read fresh so edits work at once."""
    words = Words([], [], [], [], {})
    for name, nicknames in people:
        words.names.append(name)
        words.heard_as.update({nick.strip(): name for nick in (nicknames or "").split(",") if nick.strip()})
    for line in "\n".join(file.read_text(encoding="utf-8") for file in VOCAB_FILES if file.exists()).splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        term, _, wrong = line.partition("=")
        mark, term = term[0], term.strip("!@ ")
        if mark in "!@":
            words.listen.append(term)
        if mark == "@":
            words.projects.append(term)
        words.terms.append(term)
        words.heard_as.update({heard.strip(): term for heard in wrong.split(",") if heard.strip()})
    return words


def _spellings(term: str) -> str:
    """Match a term however it was spaced: 'System Verilog', 'DDR-4', 'U.V.M.'. Capitals stay strict: CAN is not 'can'."""
    if term.isalpha() and term.isupper():
        return r"[\s.-]?".join(term)
    parts = [re.escape(part) for part in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+|[^\w\s-]", term)]
    if re.search("[a-z]", term):
        return rf"(?i:{r'[\s-]?'.join(parts)})"
    return rf"(?i:{'-?'.join(parts)})|{r'[\s-]?'.join(parts)}"  # "do 254 tests" is not DO-254


def _letters(text: str) -> str:
    return re.sub(r"\W", "", text).lower()


SOUNDS = [("x", "ks"), ("ph", "f"), ("w", "v"), ("z", "s"), ("ee", "i"), ("oo", "u"), ("y", "i"), ("ch", "+"), ("c", "k"), ("q", "k"), ("+", "c"), ("h", "")]


def _sound(name: str) -> str:
    """Roughly how a name sounds, so 'Laxmi' = 'Lakshmi' and 'Prasant' = 'Prashanth'."""
    name = _letters(name)
    for spelling, sound in SOUNDS:
        name = name.replace(spelling, sound)
    return re.sub(r"(.)\1+", r"\1", name)


def _alike(a: str, b: str) -> float:
    """1.0 for the same sound, less for every letter added, dropped or swapped."""
    row = range(len(b) + 1)
    for i, x in enumerate(a, 1):
        above, row = row, [i]
        for j, y in enumerate(b, 1):
            row.append(min(above[j] + 1, row[-1] + 1, above[j - 1] + (x != y)))
    return 1 - row[-1] / max(len(a), len(b), 1)


def _closest(heard: str, names: Iterable[str]) -> list[tuple[float, str]]:
    """The two names that sound most like this word, best first."""
    sound = _sound(heard)
    scores = []
    for name in dict.fromkeys(names):
        short = heard.lower() == name.lower()[: len(heard)]  # Karthik for Karthikeyan
        scores.append((0.95 if short else _alike(sound, _sound(name)), name))
    return sorted(scores, reverse=True)[:2]


def _respell(heard: str, names: list[str]) -> str:
    """The employee's spelling, unless nothing is close enough or two people are equally close."""
    best = _closest(heard, names)
    # short words need a near-perfect match, or "When" becomes Venu and "Navy" becomes Naveen
    enough = 0.83 if len(_sound(heard)) < 6 else 0.75
    if len(heard) < 4 or not best or best[0][0] < enough or (len(best) == 2 and best[0][0] - best[1][0] < 0.06):
        return heard
    return best[0][1]


NAME = r"\b[A-Z][a-z]+\b"
ORDINARY = (  # not people, though a name on the team may sound the same
    r"(?:Many (?:of|more|times|other|boards|units|errors|failures|thanks)|Harsh (?:environment|condition|weather|temperature|vibration)"
    r"|Deep (?:sub-?micron|sleep|learning|dive|trench|power)|Same (?:as|for|goes|issue|problem|thing|board|here|with|applies))"
)


def _each_run(size: int, text: str, change: Callable[[re.Match], str]) -> str:
    """Apply `change` to every run of `size` capitalised words, overlapping ones too: "Ask Laxmi Narayan" holds two pairs."""
    at, run = 0, re.compile(" ".join([NAME] * size))
    while m := run.search(text, at):
        new = change(m)
        text = text[: m.start()] + new + text[m.end() :]
        at = m.start() + len(new if new != m[0] else m[0].split()[0])
    return text


def tidy(text: str, words: Words) -> tuple[str, list[str]]:
    """Spell names and terms the company way. Also returns each real change, so the lead can check it."""
    changed = []

    def fix(heard: str, right: str) -> str:
        if _letters(heard) != _letters(right):
            changed.append(f"{heard} → {right}")
        return right

    known = {heard: (rf"(?i:{re.escape(heard)})", right) for heard, right in words.heard_as.items()}
    known |= {term: (_spellings(term), term) for term in [*words.terms, *words.names]}
    order = sorted(known, key=len, reverse=True)
    exact = re.compile("|".join(f"({known[key][0]})" for key in order) or "(?!)")
    first_names = [name.split()[0] for name in words.names]
    settled = {part.lower() for name in words.names for part in name.split()} | {day.lower() for day in WEEKDAYS}

    def names_in(piece: str) -> str:
        """A misheard name still gets a capital. Longer names first, so "Laxmi Narayana" is taken whole."""
        for size in (3, 2, 1):
            names = first_names if size == 1 else [name for name in words.names if len(name.split()) == size]
            as_is = lambda m: all(part.lower() in settled for part in m[0].split()) or re.match(ORDINARY, m.string[m.start() :])
            piece = _each_run(size, piece, lambda m: m[0] if as_is(m) else fix(m[0], _respell(m[0], names)))
        return piece

    def one_name(m: re.Match) -> str:
        """Two words can be one name: "Malik Arjun" for Mallikarjun, even when there is also an Arjun."""
        first, second = m[0].split()
        best = _closest(m[0], first_names)
        known = [part.lower() in settled for part in (first, second)]
        # "Jana Dhana" for Janardhan: the first word starts the name, and the second is nobody else
        starts = len(first) > 3 and best and best[0][1].lower().startswith(first.lower()) and not any(known) and _respell(second, first_names) == second
        return fix(m[0], best[0][1]) if best and best[0][0] >= (0.75 if starts else 0.9) and not all(known) else m[0]

    text = _each_run(2, text, one_name)
    pieces, end = [], 0
    for m in re.finditer(rf"(?<![\w-])(?:{exact.pattern})(?!\w)", text):
        pieces += [names_in(text[end : m.start()]), fix(m[0], known[order[m.lastindex - 1]][1])]
        end = m.end()
    pieces.append(names_in(text[end:]))
    return "".join(pieces), list(dict.fromkeys(changed))


# --- speech to text ---------------------------------------------------------

HINT_TOKENS = 220  # the speech model reads only this many tokens of hints and ignores the rest
NAME_HINTS = 12  # leaves most of that room for the hard terms


@cache
def _whisper():
    # the pip-installed NVIDIA DLLs are only found on Windows if they are on PATH
    nvidia = Path(sysconfig.get_paths()["purelib"]) / "nvidia"
    os.environ["PATH"] = os.pathsep.join([*map(str, nvidia.glob("*/bin")), os.environ["PATH"]])
    from faster_whisper import WhisperModel

    return WhisperModel(os.getenv("WHISPER_MODEL", "large-v3"), device="cuda", compute_type="int8_float16")


def _batches(hints: list[str]) -> list[list[str]]:
    batches, room = [], 0
    for hint in hints:
        size = len(_whisper().hf_tokenizer.encode(f" {hint},", add_special_tokens=False).ids)
        if size > room:
            batches.append([])
            room = HINT_TOKENS
        batches[-1].append(hint)
        room -= size
    return batches


def transcribe(audio: BinaryIO, words: Words) -> tuple[str, list[str]]:
    """Listen once per batch of names to find who was mentioned, then again for those names and the hard terms."""
    from faster_whisper import decode_audio

    sound = decode_audio(audio)

    def listen(hints: list[str]) -> str:
        # no silence filter: it can cut quiet speech, and losing words is worse than a stray one
        segments, _ = _whisper().transcribe(
            sound, language="en", beam_size=5, hotwords=", ".join(hints), condition_on_previous_text=False
        )
        return " ".join(segment.text.strip() for segment in segments)

    likely = {}  # name -> how well something in the note matches it
    for batch in _batches(words.names):
        for word in set(re.findall(NAME, listen(batch))):
            for score, name in _closest(word, (name.split()[0] for name in words.names)):
                likely[name] = max(score, likely.get(name, 0))
    first = sorted((name for name in likely if likely[name] > 0.6), key=likely.get, reverse=True)[:NAME_HINTS]
    names = [name for some in first for name in words.names if name.split()[0] == some]
    hints = _batches([*names, *words.listen]) or [[]]
    return tidy(listen(hints[0]), words)


# --- text to ticket ---------------------------------------------------------

PROMPT = """You turn a team lead's spoken instructions into one professional engineering ticket at {about}.

Rules:
- Keep every fact: every board, pin, connector, part, number, unit, name, condition, reason, warning and step.
- Never add a fact, cause, number, step or requirement that was not said. Do not guess. Do not say what a document, test or design should contain unless the lead said it.
- Never spell out an abbreviation: write ICD, not what it stands for.
- Copy names, codes and numbers exactly as written in the transcript.
- title: one short line saying what to do.
- details: clear, complete, professional sentences. Drop only filler words and greetings. Do not repeat the owner, priority or due date here.
- owner: the person the lead gives the task to, or null if nobody is named. If several people must do it, write all their names joined with "and".
- The lead is {speaker}. Only if they give the task to themselves ("a ticket for me", "I will do it"), owner is {speaker}. "Send me the report" does not make them the owner.
- project_code: the program or board the work is for, or null. Our programs: {projects}. A tool, part, interface or document name is not a program.
- priority: P1 for urgent, high or critical; P2 for medium or normal; P3 for low; null if not said.
- due_date: take it from the calendar below, or null if not said.
- A message starting with "Correction:" comes from the lead and overrides what was said before it. Return the whole ticket again: change what the correction asks for and keep every other field and sentence word for word. If it says to remove or drop something, leave that part out.
- Most notes leave some fields out. If the lead did not say it, the value is null.
- If the note does not say what work to do, title is "No task heard" and details is exactly what the lead said. Asking for a ticket, or naming who it is for, is not work: "assign a ticket to Ravi" has no task.
- If the lead said little, write little. Do not add checks, advice or follow-up steps of your own.

Correct spelling of names and terms in this note: {vocab}

Calendar:
{calendar}"""


def calendar_days(source: str) -> int:
    """One week unless more was said: with two Mondays to choose from, the model can pick the wrong one."""
    return 15 if re.search(r"\b(?:next|days|weeks?)\b", source, re.I) else 7


def calendar_lines(today: date, days: int = 15) -> list[str]:
    notes = {0: " (today)", 1: " (tomorrow)", 2: " (day after tomorrow)"} | dict.fromkeys(range(7, 15), " (a week later, only if they said so)")
    return [f"{today + timedelta(n):%A %Y-%m-%d}{notes.get(n, '')}" for n in range(days)]


def _ask_model(timeout: int, **request) -> httpx.Response:
    options = {"temperature": 0, "num_ctx": 8192}
    # kept loaded for 30 minutes: loading takes longer than writing the ticket
    request |= {"model": os.getenv("LLM_MODEL", "qwen3:8b"), "keep_alive": "30m", "stream": False, "options": options}
    response = httpx.post(os.getenv("OLLAMA_URL", "http://localhost:11434") + "/api/chat", timeout=timeout, json=request)
    response.raise_for_status()
    return response


REMOVE = r"\b(?:remove|delete|drop|omit|skip|(?:take|leave|cut) (?:\w+ ){0,3}out|(?:do not|don't|no need to) (?:mention|include|say|add))\b"


def _written(messages: list[dict]) -> Ticket:
    response = _ask_model(180, think=False, format=Ticket.model_json_schema(), messages=messages)
    return Ticket.model_validate_json(response.json()["message"]["content"])


def warm_up() -> None:
    """Load the writing model while the speech model is still listening, so the first ticket isn't slow."""
    try:
        _ask_model(180, messages=[])
    except httpx.HTTPError as error:
        log.warning("The writing model (Ollama) isn't answering: %s", error)


def write_ticket(source: str, words: Words, today: date, speaker: str, before: Ticket | None = None, correction: str = "") -> Ticket:
    """A new ticket from what was said, or `before` with a correction applied to it."""
    said = f"{source}\n{correction}"
    # only the terms in this note: shown the whole glossary, the model works unspoken terms into the ticket
    vocab = [word for word in [*words.names, *words.terms] if _has(said, word)]
    messages = [
        {
            "role": "system",
            "content": PROMPT.format(
                about=os.getenv("ABOUT") or "a company that designs FPGA, VLSI and RTL hardware", speaker=speaker,
                vocab=", ".join(vocab) or "none", projects=", ".join(words.projects) or "not listed",
                calendar="\n".join(calendar_lines(today, calendar_days(said))),
            ),  # fmt: skip
        },
        {"role": "user", "content": source},
    ]
    if before:
        messages += [
            {"role": "assistant", "content": before.model_dump_json()},
            {"role": "user", "content": f"Correction: {correction}"},
        ]
    ticket = _written(messages)
    # it sometimes ignores "remove the part about..."; asked again after "okay, thanks" it would invent a change
    if ticket == before and re.search(REMOVE, correction, re.I):
        again = f"That is the same ticket, so the correction was not applied. Rewrite the title and details so that this is done: {correction}"
        ticket = _written([*messages, {"role": "assistant", "content": ticket.model_dump_json()}, {"role": "user", "content": again}])
    if ticket.owner:
        ticket.owner = tidy(ticket.owner, words)[0]
    if ticket.project_code and ticket.project_code in set(words.terms) - set(words.projects):
        ticket.project_code = None
    # the model knows whether a day is a deadline; code knows which date it is
    if ticket.due_date and (not before or ticket.due_date != before.due_date) and (due := spoken_date(correction if before else source, today)):
        ticket.due_date = due
    if priority := spoken_priority(correction if before else source):
        ticket.priority = priority
    ticket = drop_guesses(f"Correction: {correction}" if before else source, ticket, speaker, before)
    return ticket.model_copy(update={"details": settle(ticket, today)})


# --- priority and dates -----------------------------------------------------

# "critical path", "critical design review" and "high priority interrupt" are engineering words, not a deadline
CRITICAL = r"critical(?! (?:path|net|warning|design|dimension|section|component|item)s?\b)"
_PRIORITY_THING = r"(?![ -](?:interrupt|queue|encoder|arbiter|packet|thread|request|channel|traffic|level|inversion)s?\b)"
_LEVELS = {"P1": "high|highest|top|critical|urgent", "P2": "medium|normal|moderate", "P3": "low|lowest"}
PRIORITIES = {
    level: rf"(?<!not )(?<!not a )\b(?:{said})[ -]priority\b{_PRIORITY_THING}"
    rf"|(?<!interrupt )(?<!arbiter )(?<!queue )(?<!DMA )\bpriority(?: is| to| as| should be|:)? (?:{said}|{number}|{spelled})\b|\bP ?{number}\b"
    for (level, said), number, spelled in zip(_LEVELS.items(), "123", ("one", "two", "three"))
}
PRIORITIES["P1"] += r"|(?<!not )(?<!not very )(?<!not that )(?<!not so )(?<!n't )(?<!non-)(?<!non )(?<!no longer )\burgent(?:ly)?\b|\basap\b"
NO_HURRY = r"\bnot (?:very |that |so )?urgent\b|\bnon[- ]urgent\b|\bno (?:hurry|rush)\b"
PRIORITIES["P3"] += f"|{NO_HURRY}"


_PS = r"\bP ?[123](?:(?:,| and| or| to) P ?[123])*"
CONNECTORS = rf"\b(?:connector|header|port|pin)s? {_PS}\b|{_PS}[ -](?:connector|header|port|pin)s?\b"  # P1 is also a connector


def spoken_priority(said: str) -> str | None:
    """The priority that was said. None if nothing clear or two different ones were said; then the model decides."""
    said = re.sub(CONNECTORS, "", said, flags=re.I)
    found = [level for level, pattern in PRIORITIES.items() if re.search(pattern, said, re.I)]
    return found[0] if len(found) == 1 else None


COUNT = {word: n for n, word in enumerate("zero one two three four five six seven eight nine ten".split())} | {"a": 1}
MONTH_NUMBER = {name.lower(): n for names in (month_name, month_abbr) for n, name in enumerate(names) if name}
_MONTH = "|".join(sorted(MONTH_NUMBER, key=len, reverse=True)).replace("may", "(?-i:May)")  # "may 2 boards" is not a date
_DAY = "|".join(day.lower() for day in WEEKDAYS)
_COUNT = "|".join(COUNT) + r"|\d+"
DATE_PHRASES = re.compile(
    rf"(?P<after_tomorrow>day after tomorrow)|(?P<tomorrow>tomorrow)|(?P<today>\btoday|\btonight|\beod\b|end of the day)"
    rf"|\b(?P<next>next )?(?P<weekday>{_DAY})\b(?: (?P<week_after>next week))?"
    rf"|\b(?:in|within) (?P<count>{_COUNT}) (?P<unit>days?|weeks?)\b"
    rf"|(?P<end_week>end of (?:the|this) week)|(?P<next_week>next week)|(?P<end_month>end of (?:the|this) month|\bmonth[- ]end\b(?![ -](?:report|review|build|release|audit|meeting|summary)s?\b))"
    rf"|\b(?P<day>\d{{1,2}})(?:st|nd|rd|th)?(?: of)? (?P<month>{_MONTH})\b"
    rf"|\b(?P<month2>{_MONTH})\.? (?P<day2>\d{{1,2}})(?:st|nd|rd|th)?\b"
    # only a deadline: "on the 2nd channel" and "the 3rd stage" are hardware
    rf"|(?:(?<=\bby )|(?<=\bon )|(?<=\bbefore )|(?<=\buntil )|(?<=\btill )|(?<=\bthan )|(?<=\bpush it to )|(?<=\bmove it to )|(?<=\bchange it to )"
    rf"|(?<=\bdeadline is )|(?<=\bdate is )|(?<=\bdate )|(?<=\bdeadline )|(?<=\bmake it )|(?<=\bdue ))the (?P<day3>\d{{1,2}})(?:st|nd|rd|th)\b"
    rf"(?![ -](?:channel|stage|pipeline|pin|port|connector|board|card|chip|core|unit|bit|byte|register|revision|rev|layer|lane|bank|slot|clock|edge|cycle|pulse|harmonic|order|tap|interrupt|FPGA|ADC|DAC|DDR|one)s?\b)",
    re.I,
)


def _coming(today: date, day: int, month: int | None) -> date | None:
    """The next time this day comes round."""
    for ahead in range(366 * 4):
        when = today + timedelta(ahead)
        if when.day == day and month in (None, when.month):
            return when
    return None


def spoken_date(said: str, today: date) -> date | None:
    """The due date, worked out in code. None if no date or several different ones were said; then the model decides."""
    monday = today + timedelta(7 - today.weekday())
    dates = set()
    for m in DATE_PHRASES.finditer(said):
        if m["after_tomorrow"]:
            dates.add(today + timedelta(2))
        elif m["tomorrow"]:
            dates.add(today + timedelta(1))
        elif m["today"]:
            dates.add(today)
        elif m["weekday"]:
            day = [name.lower() for name in WEEKDAYS].index(m["weekday"].lower())
            # said on a Wednesday, "Wednesday" means the next one; "next Friday" means the Friday of next week
            dates.add(monday + timedelta(day) if m["next"] or m["week_after"] else today + timedelta((day - today.weekday() - 1) % 7 + 1))
        elif m["count"]:
            count = COUNT.get(m["count"].lower()) or int(m["count"])
            dates.add(today + timedelta(count * (7 if m["unit"].lower().startswith("week") else 1)))
        elif m["end_week"]:
            dates.add(today + timedelta(max(4 - today.weekday(), 0)))
        elif m["next_week"]:
            dates.add(monday + timedelta(4))
        elif m["end_month"]:
            dates.add((today.replace(day=1) + timedelta(32)).replace(day=1) - timedelta(1))
        else:
            month = m["month"] or m["month2"]
            dates.add(_coming(today, int(m["day"] or m["day2"] or m["day3"]), MONTH_NUMBER[month.lower()] if month else None))
    return dates.pop() if len(dates) == 1 else None


DAY_IN_TEXT = re.compile(rf"(?P<by>,? \b(?:by|before|until) )?(?P<when>{DATE_PHRASES.pattern})(?!['’\w])", re.I)
OUR_DATE = rf"\b(?:{_DAY}) \d{{1,2}} (?:{_MONTH})\b"  # what settle() writes
_ANY_LEVEL = "|".join(_LEVELS.values())
_LEVEL_IN_TEXT = re.compile(rf",?(?: and| with| at| as)?(?: an?)? (?:{_ANY_LEVEL})[ -]priority(?=[.!]|$)", re.I)
_ONLY_LEVEL = re.compile(rf"(?:(?:it|this) is (?:an? )?)?(?:(?:{_ANY_LEVEL})(?:[ -]priority)?|priority (?:is )?(?:{_ANY_LEVEL}|[1-3]|one|two|three)|P[1-3])[.!]?", re.I)
_NO_WORK_LEFT = re.compile(r"(?:please )?(?:finish|complete|do|close|submit|deliver|due)(?: (?:it|this|that))?[.!]?", re.I)


def settle(ticket: Ticket, today: date) -> str:
    """The details without the priority and deadline, which have their own fields and may be edited there later.
    Other days get their date, because "tomorrow" is wrong by tomorrow."""

    def day(m: re.Match) -> str:
        when, by = spoken_date(f"by {m['when']}", today), m["by"] or ""  # "the 30th" is a date only after a word like "by"
        if by.lower().split()[-1:] == ["by"] and when and when == ticket.due_date:  # "not before Monday" is an instruction, not the deadline
            return ""
        if when and (m["today"] or m["tomorrow"] or m["after_tomorrow"] or m["next"]):
            return f"{by or 'on '}{when:%A} {when.day} {when:%B}"
        return m[0]

    kept = []
    for sentence in re.split(r"(?<=[.!?])\s+", ticket.details):
        short = sentence
        if ticket.priority:
            short = "" if _ONLY_LEVEL.fullmatch(short) else _LEVEL_IN_TEXT.sub("", short)
        short = DAY_IN_TEXT.sub(day, short)
        if short == sentence or not _NO_WORK_LEFT.fullmatch(short):
            kept.append(short)
    return " ".join(filter(None, kept)) or ticket.details


# --- check that nothing was lost or invented --------------------------------

UNITS = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()
MEASURES = r"(?:milli|micro|nano|kilo|mega|giga)(?:second|volt|amp|watt|ohm|hertz|farad|henr|met|gram|byte|bit|sample|pixel|baud)\w*|volts?|amps?|watts?|ohms?|hertz|percent|[kMG]?Hz|[mkµu]?V|[mnuµ]s|dBm?"
NOT = r"\b(?:no|not|never|none|without|cannot)\b|n't\b"
NOT_IN_TICKET = NOT + r"|\b(?:fail\w*|unable|absent|missing|lack\w*)\b"


def _plain(text: str) -> str:
    """Write numbers and codes one way, so 'twenty four' = '24' and 'J 3' = 'J3'."""
    text = text.replace("’", "'")
    tens, units = "|".join(TENS), "|".join(UNITS[1:10])
    text = re.sub(
        rf"\b({tens})(?:[ -]({units}))?\b",
        lambda m: str(20 + 10 * TENS.index(m[1].lower()) + (UNITS.index(m[2].lower()) if m[2] else 0)),
        text,
        flags=re.I,
    )
    # a bare "one" is usually not a number ("this one"), so it counts only after a word like "pin"
    text = re.sub(r"\b(pin|port|channel|unit|slot|rev|version|phase|bank|lane) one\b", r"\1 1", text, flags=re.I)
    text = re.sub(rf"\bone(?=[ -](?:{MEASURES})\b)", "1", text, flags=re.I)
    text = re.sub(r"\b(\d+)V(\d+)\b", r"\1.\2 V", text)  # 3V3
    rest = [word for word in UNITS if word != "one"]
    text = re.sub(rf"\b({'|'.join(rest)})\b", lambda m: str(UNITS.index(m[1].lower())), text, flags=re.I)
    text = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text)
    text = re.sub(r"(^|\s)\.(?=\d)", r"\g<1>0.", text)
    text = re.sub(r"\bpriority (?=[123]\b)", "P", text, flags=re.I)
    return re.sub(r"\b([B-HJ-Z]) (?=\d)", r"\1", text)


def _numbers(text: str) -> dict[str, str]:
    """Numbers and codes in the text, as {comparable form: form to show}."""
    found = {}
    for token in re.findall(r"(?<![\w.])(?:[A-Z]{1,5}-(?=\d))?\w*\d\w*(?:\.\d+\w*)*", _plain(text)):
        key = token.replace("-", "").lower()
        if number := re.fullmatch(r"(\d+(?:\.\d+)*)[a-zµ]*", key):  # 10ms -> 10
            key = number[1]
            if key.count(".") == 1:
                key = key.rstrip("0").rstrip(".")
        found.setdefault(key, token)
    return found


def _has(text: str, word: str, any_case: bool = False) -> bool:
    """Terms in capitals must match exactly: "can" does not mention CAN."""
    pattern = r"[\s-]?".join(map(re.escape, re.split(r"[\s-]", word)))
    return bool(re.search(rf"(?<!\w){pattern}(?!\w)", text, re.I if any_case or not word.isupper() else 0))


MONTHS = "|".join(name for name in [*month_name[1:], *month_abbr[1:]] if name != "May")
SAID_PRIORITY = (
    rf"\bP ?[123]\b|\b(?:priority|urgent\w*|{CRITICAL}|asap|immediately|no hurry|no rush)\b|^Correction:.*\b(?:high|medium|normal|low)\b"
)
SAID_DATE = (
    rf"\b(?:{'|'.join(WEEKDAYS)}|{MONTHS}|(?-i:May)|today|tonight|tomorrow|weekend|eod|deadline|due(?! to\b))\b"
    r"|\b\d+(?:st|nd|rd|th)\b|\b\d+/\d+\b"
    r"|\b(?:this|next|in|within|end of|by|another|one more|extend\w*)(?: \w+){0,3} (?:hours?|days?|weeks?|months?)\b|\bend of (?:the|this|next) \w+\b"
    r"|\b(?:month[- ]end|day after|eow)\b"
)


SELF = r"\b(?:me|myself|mine|I|I'll)\b"


def drop_guesses(said: str, ticket: Ticket, speaker: str = "", before: Ticket | None = None) -> Ticket:
    """Undo every field nobody spoke about: blank in a new ticket, unchanged in an edited one."""
    keep = before or Ticket(title="", details="", owner=None, project_code=None, priority=None, due_date=None)
    code, undo = ticket.project_code or "", []
    numbers = _numbers(code).keys()
    if not (numbers <= _numbers(said).keys() if numbers else _has(said, code, any_case=True)):
        undo.append("project_code")
    named = any(_has(said, name, any_case=True) for name in (ticket.owner or "").split())
    if not named and not (ticket.owner == speaker and re.search(SELF, said)):
        undo.append("owner")
    if not re.search(SAID_PRIORITY, re.sub(CONNECTORS, "", said, flags=re.I), re.I | re.M):
        undo.append("priority")
    if not re.search(SAID_DATE, said, re.I):
        undo.append("due_date")
    return ticket.model_copy(update={name: getattr(keep, name) for name in undo})


def edit_gaps(before: Ticket, correction: str, after: Ticket, words: Words) -> tuple[list[str], list[str]]:
    """The same check for an edit: nothing else may vanish or appear, and the correction must be in."""
    old = f"{before.title}\n{before.details}"
    vanished, _ = find_gaps(old, after.model_copy(update={"due_date": None}), words)
    not_added, _ = find_gaps(correction, after, words)
    _, invented = find_gaps(f"{old}\n{correction}", after, words)
    said, was = _numbers(correction), _numbers(old)
    # "pin 40, not 14": the 14 is meant to go, and so is the "not"
    missing = [word for word in vanished if word.lower() not in said and not _has(correction, word) and word != "not"]
    missing += [word for word in not_added if word.lower() not in was and not _has(old, word) and word != "not"]
    return list(dict.fromkeys(missing)), invented


def changes(before: Ticket, after: Ticket) -> list[str]:
    """What an edit changed, in words, for the lead, the owner and the ticket's history."""
    lines = []
    for field, name in (("title", "Title"), ("owner", "Owner"), ("project_code", "Program"), ("priority", "Priority"), ("due_date", "Due")):
        old, new = getattr(before, field), getattr(after, field)
        if old != new:
            old, new = (f"{v:%a %d %b %Y}" if isinstance(v, date) else v or "none" for v in (old, new))
            lines.append(f"{name}: {old} → {new}")
    if before.details != after.details:
        lines.append("Details changed")
    return lines


def _made_up(source: str, details: str) -> list[str]:
    """Sentences, quoted, in which most of the meaningful words were never said."""
    stems = lambda text: [word[:4] for word in re.findall(r"[a-z]{4,}", text.lower())]
    said, made_up = set(stems(source)), []
    for sentence in re.split(r"(?<=[.!?])\s+", details):
        words = stems(sentence)
        if len(words) >= 2 and sum(word not in said for word in words) > 0.75 * len(words):
            made_up.append(f"“{sentence}”")
    return made_up


def find_gaps(source: str, ticket: Ticket, words: Words) -> tuple[list[str], list[str]]:
    """Return (heard but not in the ticket, in the ticket but never heard)."""
    written = f"{ticket.title}\n{ticket.details}"
    whole = f"{written}\n{ticket.project_code or ''} {ticket.owner or ''} {ticket.priority or ''}"
    heard = source
    if due := ticket.due_date:
        whole += f"\n{due:%A %B}"
        # the day number counts as covered only where it was spoken as a date, not as "pin 24"
        month = f"{due:%b}[a-z]*"
        heard = re.sub(rf"\b{due.day}(?:st|nd|rd|th)\b|\b{due.day} (?={month})|(?<={due:%b} ){due.day}\b", "", heard)
        heard = re.sub(rf"\b({due:%B}) {due.day}\b", r"\1", heard)
        heard = re.sub(r"\bin (?:\w+) (?:days?|weeks?)\b", "", heard)

    numbers_heard, numbers_written = _numbers(heard), _numbers(whole)
    missing = [shown for key, shown in numbers_heard.items() if key not in numbers_written]

    # terms with digits are compared as numbers above
    terms = [term for term in [*words.names, *words.terms] if not re.search(r"\d", term)]
    expected = terms + re.findall(r"\b[A-Z]{2,}\b", heard)  # acronyms
    expected += re.findall(r"(?<=[a-z,] )[A-Z][a-z]+\b", heard)  # names in mid-sentence
    expected += WEEKDAYS
    if not due and not re.search(OUR_DATE, written, re.I):
        expected += ["today", "tomorrow", "tonight"]

    for word in dict.fromkeys(expected):
        if word != "OK" and _has(heard, word) and not _has(whole, word):
            missing.append(word)
    count = lambda pattern, text: len(re.findall(pattern, text.replace("’", "'"), re.I))
    if count(NOT, re.sub(rf"{NO_HURRY}|(?<![\w,] )\bno,", "", heard, flags=re.I)) > count(NOT_IN_TICKET, written):
        missing.append("not")

    all_heard = _numbers(source)
    invented = [shown for key, shown in _numbers(re.sub(OUR_DATE, "", written, flags=re.I)).items() if key not in all_heard]
    for word in dict.fromkeys(terms + re.findall(r"\b[A-Z]{2,}\b", written)):
        if _has(written, word) and not _has(source, word):
            invented.append(word)
    return missing, invented + _made_up(source, ticket.details)


# --- layout -----------------------------------------------------------------


def render(ticket_id: int, ticket: Ticket, raised: datetime) -> str:
    clock = f"{raised:%I:%M %p}".lstrip("0")
    return "\n".join(
        [
            f"Ticket #{ticket_id}: {ticket.title}",
            "",
            f"Program: {ticket.project_code or 'not said'}",
            f"Owner: {ticket.owner or 'not said'}",
            f"Priority: {ticket.priority or 'not said'}",
            f"Due: {f'{ticket.due_date:%a %d %b %Y}' if ticket.due_date else 'not said'}",
            f"Raised: {raised:%a %d %b %Y}, {clock}",
            "",
            ticket.details,
        ]
    )

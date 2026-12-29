"""Voice note -> transcript -> ticket -> check. Runs entirely on this PC; no Telegram code here."""

import json
import logging
import os
import re
import sysconfig
from calendar import month_abbr, month_name
from datetime import date, datetime, timedelta
from functools import cache, lru_cache, partial
from pathlib import Path
from typing import BinaryIO, Callable, Iterable, Literal, NamedTuple
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, field_validator

log = logging.getLogger("ticket")
IST = ZoneInfo("Asia/Kolkata")
VOCAB_FILES = [Path(__file__).with_name(name) for name in ("vocab.private.txt", "vocab.txt")]  # the first is optional and never shared
WEEKDAYS = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()


def one_line(text: str) -> str:
    """Titles and names are one line, or a line break in one would look like a line of the bot's own."""
    return " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", " ", text).split())


class Ticket(BaseModel):
    # the model fills these in order; with details first it guesses the other fields far less
    title: str
    details: str
    owner: str | None
    project_code: str | None
    priority: Literal["P0", "P1", "P2", "P3"] | None
    due_date: date | None

    @field_validator("title", "project_code")
    @classmethod
    def _one_line(cls, value: str | None) -> str | None:
        return value and one_line(value)


# --- names and terms --------------------------------------------------------


class Words(NamedTuple):
    names: list[str]  # everyone in people.csv
    terms: list[str]  # the vocabulary files
    projects: list[str]  # the terms that are our own boards and programs
    listen: list[str]  # the hardest terms, which the speech model is told to expect
    heard_as: dict[str, str]  # nickname or mishearing -> the right word
    programs_as: dict[str, str] = {}  # how a program was misheard before -> the program. It decides the program only, never the text


def load_words(people: Iterable[tuple[str, str]]) -> Words:
    """Names with their nicknames, plus the vocabulary files, read fresh so edits work at once."""
    words = Words([], [], [], [], {})

    def heard(right: str, others: str) -> None:
        # a lone sign or letter would be found in every note: "-" for "no nickname"
        words.heard_as.update({other.strip(): right for other in others.split(",") if len(_letters(other)) > 1})

    for name, nicknames in people:
        words.names.append(name)
        heard(name, nicknames or "")
    # utf-8-sig, because Notepad can put a mark at the start of a file
    for line in "\n".join(file.read_text(encoding="utf-8-sig") for file in VOCAB_FILES if file.exists()).splitlines():
        term, _, wrong = line.partition("=")
        mark, term = line[:1], term.strip("!@ ")
        if mark == "#" or not term:
            continue
        if mark in "!@":
            words.listen.append(term)
        if mark == "@":
            words.projects.append(term)
        words.terms.append(term)
        heard(term, wrong)
    return words


def _spellings(term: str) -> str:
    """Match a term however it was spaced: 'System Verilog', 'DDR-4', 'U.V.M.'. Capitals stay strict: CAN is not 'can'."""
    if term.isalpha() and term.isupper():
        return r"[\s.-]?".join(term)
    parts = [re.escape(part) for part in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+|[^\w\s-]", term)]
    if not parts or not term.isascii():  # a name in another alphabet, or only signs: as written. No parts would fit everywhere
        return rf"(?i:{re.escape(term)})"
    if re.search("[a-z]", term):
        return rf"(?i:{r'[\s-]?'.join(parts)})"
    return rf"(?i:{'-?'.join(parts)})|{r'[\s-]?'.join(parts)}"  # "do 254 tests" is not DO-254


def _letters(text: str) -> str:
    return re.sub(r"\W", "", text).lower()


def _spoken_program(name: str) -> str:
    """Match a program like 4U 8CH however it was heard: "4U, eight channel". A shorter name is matched like any other term."""
    pieces = re.findall(r"\d+|[A-Za-z]+", name)
    if len(pieces) < 3 or not re.search(r"\d", name):
        return _spellings(name)  # "plan A, 12 volts" is not A12
    number = lambda digits: rf"(?:{digits}|{UNITS[int(digits)]})" if int(digits) < len(UNITS) else digits
    return rf"(?i:{r'[ .,-]*'.join('(?:ch|chan|channels?)' if piece.upper() == 'CH' else number(piece) if piece.isdigit() else piece for piece in pieces)})"


def _code(program: str) -> str:
    """One way to write a program, to compare two: "four U, 8 channel" and 4U 8CH are the same."""
    return re.sub(r"channels?", "ch", _letters(_plain(program)))


def near_programs(heard: str, words: Words) -> list[tuple[float, str]]:
    """Our programs, the one that sounds most like this first. Digits have to be right, or it counts half: 4U 8CH is not 4U 6CH."""
    digits = lambda text: re.sub(r"\D", "", _plain(text))
    spoken = lambda text: _sound(re.sub(r"\d", lambda digit: UNITS[int(digit[0])], _code(text)))  # "four you age channel" is near "four u eight channel"
    return sorted(((_alike(spoken(heard), spoken(program)) * (1 if digits(heard) == digits(program) else 0.5), program) for program in words.projects), key=lambda one: -one[0])


def known_program(heard: str | None, words: Words) -> str | None:
    """The program of our list that they mean, or nothing if that isn't clear."""
    codes = {_code(also): program for also, program in words.programs_as.items()} | {_code(program): program for program in words.projects}
    if not heard or not _code(heard) or _code(heard) in codes:
        return codes.get(_code(heard or "")) or None
    near = near_programs(heard, words)
    spelled_out = heard.isupper()  # "K D T R M" was said letter by letter, so it can be a new one that is almost like QDTRM
    return near[0][1] if near and near[0][0] >= 0.8 and not spelled_out and (len(near) < 2 or near[1][0] < near[0][0]) else None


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


_SUBTICKET_HEARD = r"\bsubt[aeiou]+[ck]\w*"  # "Subtica 2", "Subtacate two". Not a word to listen for, or "ticket" would be heard as it too


def tidy(text: str, words: Words) -> tuple[str, list[str]]:
    """Spell names and terms the company way. Also returns each real change, so the lead can check it."""
    changed = []

    def fix(heard: str, right: str) -> str:
        if _letters(heard) != _letters(right):
            changed.append(f"{heard} → {right}")
        return right

    known = {heard: (rf"(?i:{re.escape(heard)})", right) for heard, right in words.heard_as.items()}
    known |= {term: (_spellings(term), term) for term in [*words.terms, *words.names]} | {program: (_spoken_program(program), program) for program in words.projects}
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

    text = re.sub(_SUBTICKET_HEARD, lambda m: fix(m[0], "subticket" + "s" * m[0].endswith("s")), text, flags=re.I)
    text = _each_run(2, text, one_name)
    pieces, end = [], 0
    for m in re.finditer(rf"(?<![\w-])(?:{exact.pattern})(?!\w)", text):
        pieces += [names_in(text[end : m.start()]), fix(m[0], known[order[m.lastindex - 1]][1])]
        end = m.end()
    pieces.append(names_in(text[end:]))

    def someone(m: re.Match) -> str:
        """Only a person can follow "assign it to", so less likeness is enough there: "me rah" for Meera. It has to be nearer to one than to all others."""
        best = [] if {*m["who"].lower().split()} & settled or re.match(_NOBODY, m["who"], re.I) else _closest(m["who"], first_names)
        clear = best and len(m["who"]) > 3 and best[0][0] >= 0.6 and (len(best) < 2 or best[0][0] - best[1][0] >= 0.15)
        return m["to"] + (fix(m["who"], best[0][1]) if clear else m["who"])

    text = re.sub(r"(?P<to>\b(?:assign|give)(?:ed)? (?:it |this |that |(?:an? |the |this |that )?(?:sub[- ]?)?(?:ticket|task) )?to )(?P<who>[a-z]+(?: [a-z]+)?)(?=\W*$|[,.?!]| (?:and|with|by|to|he|she|priority)\b)", someone, "".join(pieces), flags=re.I)
    text = re.sub(r"(?P<to>\b(?:tell|ask) )(?P<who>[a-z]+)(?= to\b)", someone, text, flags=re.I)
    # "priority of E1", "priority is 1P": letters that rhyme with P. After "priority" it can only be a level
    level = lambda m: m[1] + fix(m[2], f"P{(re.search('[0-3]', m[2]) or '0')[0]}")
    text = re.sub(r"(\bpriority(?:'s| level)?(?: (?:is|of|to|as|at|should be|will be|now))*:? )([BCDEGTVZ][ -]?[0-3O]|[0-3] ?P)\b", level, text, flags=re.I)
    return text, list(dict.fromkeys(changed))


# --- speech to text ---------------------------------------------------------

HINT_TOKENS = 220  # the speech model reads only this many tokens of hints and ignores the rest
NAME_HINTS = 12  # leaves most of that room for the hard terms


@lru_cache(maxsize=1)  # the one on the processor needs 3 GB, so it goes when the graphics card works again
def _whisper(device: str = "cuda"):
    # the pip-installed NVIDIA DLLs are only found on Windows if they are on PATH
    nvidia = Path(sysconfig.get_paths()["purelib"]) / "nvidia"
    os.environ["PATH"] = os.pathsep.join([*map(str, nvidia.glob("*/bin")), os.environ["PATH"]])
    from faster_whisper import WhisperModel
    from huggingface_hub.errors import LocalEntryNotFoundError

    how = {"compute_type": "int8_float16"} if device == "cuda" else {"compute_type": "int8", "cpu_threads": 8}
    load = partial(WhisperModel, os.getenv("WHISPER_MODEL", "large-v3"), device=device, **how)
    try:
        return load(local_files_only=True)  # else each start asks huggingface.co for a newer one, and waits if that is slow
    except LocalEntryNotFoundError:
        return load()


def _batches(hints: list[str], whisper) -> list[list[str]]:
    batches, room = [], 0
    for hint in hints:
        size = len(whisper.hf_tokenizer.encode(f" {hint},", add_special_tokens=False).ids)
        if size > room:
            batches.append([])
            room = HINT_TOKENS
        batches[-1].append(hint)
        room -= size
    return batches


UNSURE = -0.5  # the average certainty of the words: clear speech is above -0.4, or a little less for one or two words; in noise it is below
# what the speech model writes when there is nothing to hear; it learned from videos
_NO_SPEECH = r"(?:(?:thanks?|thank you)(?: (?:so|very) much)? for (?:watching|listening)|(?:please )?(?:like and )?subscribe\b[^.!]*|subtitles? (?:by|provided)\b.*)"
_MAYBE_SPEECH = r"(?:thank you|thanks|you|bye(?:[ -]bye)?|okay|oh|so|the end)"


def _trouble(text: str, sure: float, silent: float, loudness: float, seconds: float, hints: list[str]) -> tuple[str, str]:
    """The text, or none if nobody said it, and what was wrong with the sound."""
    only = lambda phrase: re.fullmatch(rf"(?:{phrase}[\s.!,]*)+", text, re.I)
    listed = [part.strip(" .") for part in text.split(",")]
    echo = len(listed) > 4 and sum(part in hints for part in listed) > 0.6 * len(listed)  # it wrote down the words it was told to listen for
    if text and not only(_NO_SPEECH) and not echo and not (only(_MAYBE_SPEECH) and silent > 0.5):
        return text, "" if sure > (UNSURE if text.count(" ") > 2 else UNSURE - 0.3) else "The sound wasn't clear: a lot of noise, or a faint voice."
    if loudness < 0.0005:
        return "", "There was no sound in it."
    return "", "It was too short to hear a word." if seconds < 1 else "I could only hear noise, no clear words."


def transcribe(audio: BinaryIO, words: Words) -> tuple[str, list[str], str]:
    """The text, the spellings put right, and what was wrong with the sound, if anything."""
    from faster_whisper import decode_audio

    sound = decode_audio(audio)
    try:
        return _transcribe(sound, words, _whisper())
    except (RuntimeError, ValueError) as error:  # another program filled the graphics card, or its driver stopped
        log.warning("The graphics card failed, so the processor listens to this note, which takes longer: %s", error)
        return _transcribe(sound, words, _whisper("cpu"))  # this also forgets the one on the card, and the next note loads it again


def _transcribe(sound, words: Words, whisper) -> tuple[str, list[str], str]:
    """Listen once per batch of names to find who was mentioned, then again for those names and the hard terms."""
    sure = silent = 0.0

    def listen(hints: list[str]) -> str:
        nonlocal sure, silent
        # no silence filter: it can cut quiet speech, and losing words is worse than a stray one
        segments, _ = whisper.transcribe(
            sound, language="en", beam_size=5, hotwords=", ".join(hints), condition_on_previous_text=False
        )
        segments = list(segments)
        sure = sum(segment.avg_logprob * len(segment.text) for segment in segments) / max(sum(len(segment.text) for segment in segments), 1)
        silent = min((segment.no_speech_prob for segment in segments), default=1.0)
        return " ".join(segment.text.strip() for segment in segments)

    few = len(words.names) <= NAME_HINTS  # then all of them are hints, and listening once is enough
    likely = {name.split()[0]: 1 for name in words.names} if few else {}  # name -> how well something in the note matches it
    for batch in [] if few else _batches(words.names, whisper):
        for word in set(re.findall(NAME, listen(batch))):
            for score, name in _closest(word, (name.split()[0] for name in words.names)):
                likely[name] = max(score, likely.get(name, 0))
    first = sorted((name for name in likely if likely[name] > 0.6), key=likely.get, reverse=True)[:NAME_HINTS]
    names = [name for some in first for name in words.names if name.split()[0] == some]
    hints = _batches([*names, *words.listen], whisper) or [[]]
    text = listen(hints[0])
    loudness, seconds = float((sound**2).mean() ** 0.5) if len(sound) else 0.0, len(sound) / 16000
    text, trouble = _trouble(text, sure, silent, loudness, seconds, hints[0])
    return *tidy(text, words), trouble


# --- text to ticket ---------------------------------------------------------

PROMPT = """You turn a team lead's spoken instructions into one professional engineering ticket at {about}.

Rules:
- Keep every fact: every board, pin, connector, part, number, unit, name, condition, reason, warning and step.
- Never add a fact, cause, number, step or requirement that was not said. Do not guess. Do not say what a document, test or design should contain unless the lead said it.
- Use the lead's own words. You may fix the grammar, make full sentences, and drop filler words, greetings and repeats. Do not swap a word for another one, do not explain, and do not add a purpose or a result.
- Never spell out an abbreviation: write ICD, not what it stands for.
- Copy names, codes and numbers exactly as written in the transcript.
- title: a headline of at most 10 words saying what to do, made of the lead's own words.
- details: everything the lead said about the work, in clear and complete sentences. Do not repeat the owner, priority or due date here.
- owner: the person the lead gives the task to, or null if nobody is named. If several people must do it, write all their names joined with "and".
- The lead is {speaker}. Only if they give the task to themselves ("a ticket for me", "I will do it"), owner is {speaker}. "Send me the report" does not make them the owner.
- project_code: the program or board the work is for, or null. Our programs: {projects}. A tool, part, interface or document name is not a program.
- priority: P0 for critical, highest or top; P1 for urgent or high; P2 for medium or normal; P3 for low or not urgent; null if not said.
- due_date: take it from the calendar below, or null if not said.
- A message starting with "Correction:" comes from the lead and overrides what was said before it. Return the whole ticket again: change what the correction asks for and keep every other field and sentence word for word. If it says to remove or drop something, leave that part out.
- Most notes leave some fields out. If the lead did not say it, the value is null.
- If the note does not say what work to do, title is "{no_task}" and details is exactly what the lead said. Asking for a ticket, or naming who it is for, is not work: "assign a ticket to Ravi" has no task.
- If the lead said little, write little. Do not add checks, advice or follow-up steps of your own.

Correct spelling of names and terms in this note: {vocab}

Calendar:
{calendar}"""
NO_TASK = "No task heard"


def calendar_days(source: str) -> int:
    """One week unless more was said: with two Mondays to choose from, the model can pick the wrong one."""
    return 15 if re.search(r"\b(?:next|days|weeks?)\b", source, re.I) else 7


def calendar_lines(today: date, days: int = 15) -> list[str]:
    notes = {0: " (today)", 1: " (tomorrow)", 2: " (day after tomorrow)"} | dict.fromkeys(range(7, 15), " (a week later, only if they said so)")
    return [f"{today + timedelta(n):%A %Y-%m-%d}{notes.get(n, '')}" for n in range(days)]


def _ask_model(timeout: int, **request) -> httpx.Response:
    options = {"temperature": 0, "num_ctx": 8192}
    # always kept loaded: loading takes longer than writing the ticket
    request |= {"model": os.getenv("LLM_MODEL", "qwen3:8b"), "keep_alive": -1, "stream": False, "options": options}
    response = httpx.post(os.getenv("OLLAMA_URL", "http://127.0.0.1:11434") + "/api/chat", timeout=timeout, json=request)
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


# "the project is ...", as far as the name goes. A program that "is slow" is software, so a name has a capital or a digit
_PROGRAM_IS = re.compile(
    r"\b(?:program|project)(?:['’]s)?(?: name)?(?: is|:)(?: for| called| named)*(?: the)? (?P<name>[\w-]+(?:,? (?!(?:and|with|priority|due|by|on|in|to|for|from|which|that|who|it|is|has|please|high|low|medium|urgent|critical|P ?\d)\b)[\w-]+){0,3})",
    re.I,
)


def _program_said(said: str, words: Words) -> str | None:
    """The program they named in so many words, if the model left it out."""
    names = [m["name"] for m in _PROGRAM_IS.finditer(said) if re.search(r"[A-Z0-9]", m["name"])]
    return names[-1] if names and names[-1] not in words.terms else None


def write_ticket(source: str, words: Words, today: date, speaker: str, before: Ticket | None = None, correction: str = "") -> Ticket:
    """A new ticket from what was said, or `before` with a correction applied to it."""
    said = f"{source}\n{correction}"
    # only the terms in this note: shown the whole glossary, the model works unspoken terms into the ticket
    vocab = [word for word in [*words.names, *words.terms] if _has(said, word)]
    messages = [
        {
            "role": "system",
            "content": PROMPT.format(
                about=os.getenv("ABOUT") or "a company that designs FPGA, VLSI and RTL hardware", speaker=speaker, no_task=NO_TASK,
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
    if ticket.project_code and ticket.project_code in set(words.terms) - set(words.projects) - set(words.programs_as):
        ticket.project_code = None
    ticket = only_said(f"Correction: {correction}" if before else source, ticket, today, speaker, before)
    ticket = in_their_words(source, ticket, words, today, before, correction)
    if not ticket.project_code or before and ticket.project_code == before.project_code:
        ticket.project_code = _program_said(correction if before else source, words) or ticket.project_code
    ticket.project_code = known_program(ticket.project_code, words) or ticket.project_code
    if before and only_details(correction, words):  # not a word about the work, so its text stays as it is
        days, levels = spoken_dates(correction, today), spoken_priorities(correction) or _levels(correction, MAYBE)
        ticket.title, ticket.details = before.title, before.details
        ticket.due_date = min(days) if len(days) == 1 and not not_a_deadline(min(days), today) else ticket.due_date
        ticket.priority = min(levels) if len(levels) == 1 else ticket.priority
    # "Test the FIFO by Friday" would be wrong as soon as the date moves
    if (m := _ENDS_WITH_DATE.fullmatch(ticket.title)) and ticket.due_date and ticket.due_date in spoken_dates(f"by {m['date']}", today):
        ticket.title = m["work"]
    return ticket


# --- priority and dates -----------------------------------------------------

# "critical path", "critical design review" and "high priority interrupt" are engineering words, not a deadline
CRITICAL = r"critical(?! (?:path|net|warning|design|dimension|section|component|item)s?\b)"
_PRIORITY_THING = r"(?![ -](?:interrupt|queue|encoder|arbiter|packet|thread|request|channel|traffic|level|inversion)s?\b)"
_LEVELS = {"P0": "critical|highest|top", "P1": "high|urgent", "P2": "medium|normal|moderate", "P3": "low|lowest"}
_NUMBERS = {"P0": "0|O|zero|naught|nought", "P1": "1|one", "P2": "2|two", "P3": "3|three"}  # "priority is P0" can be heard as "PO"
PRIORITIES = {
    level: rf"(?<!not )(?<!not a )\b(?:{said})[ -]priority\b{_PRIORITY_THING}"
    rf"|(?<!interrupt )(?<!arbiter )(?<!queue )(?<!DMA )\bpriority(?: level| number)?(?: is| to| as| should be|:)? (?:{said}|(?:P[ -]?)?(?:{number}))\b"
    rf"|(?<!not )\bP[ -]?(?:{number.replace('|O', '')})\b(?!\.\d)"  # a "PO" alone is a purchase order, and P0.14 is a pin
    rf"|(?:^|(?<=[.!?,] ))(?:{said})(?=[.!]?$|[.!] )"  # just "Medium."
    for (level, said), number in zip(_LEVELS.items(), _NUMBERS.values())
}
NO_HURRY = r"\bnot (?:very |that |so )?urgent\b|\bnon[- ]urgent\b|\bno (?:hurry|rush)\b"
HURRY = {  # these count only when no level was said: "urgent, P0" is P0
    "P1": r"(?<!not )(?<!not very )(?<!not that )(?<!not so )(?<!n't )(?<!non-)(?<!non )(?<!no longer )\burgent(?:ly)?\b|\basap\b|\bas soon as possible\b",
    "P3": NO_HURRY,
}
MAYBE = {"P0": rf"(?<!not ){CRITICAL}", "P1": r"\bimmediately\b"}  # only if the model takes them for a priority too

_PS = r"\bP ?[0-3](?:(?:,| and| or| to) P ?[0-3])*"
CONNECTORS = rf"\b(?:connector|header|port|pin)s? {_PS}\b|{_PS}[ -](?:connector|header|port|pin)s?\b"  # P1 is also a connector


def _levels(said: str, patterns: dict[str, str]) -> set[str]:
    said = re.sub(CONNECTORS, "", said, flags=re.I)
    return {level for level, pattern in patterns.items() if re.search(pattern, said, re.I | re.M)}


def _spoken_as(level: str) -> str:
    """Every way to say this priority, to take it out of a sentence. "Urgent, P0" is all P0."""
    return "|".join([PRIORITIES[level], *HURRY.values(), MAYBE.get(level, "(?!)")])


def spoken_priorities(said: str) -> set[str]:
    return _levels(said, PRIORITIES) or _levels(said, HURRY)


COUNT = {word: n for n, word in enumerate("zero one two three four five six seven eight nine ten".split())} | {"a": 1}
_count = lambda said: COUNT[said.lower()] if said.lower() in COUNT else int(said)
MONTH_NUMBER = {name.lower(): n for names in (month_name, month_abbr) for n, name in enumerate(names) if name}
_MONTH = "|".join(sorted(MONTH_NUMBER, key=len, reverse=True)).replace("may", "(?-i:May)")  # "may 2 boards" is not a date
_DAY = "|".join(day.lower() for day in WEEKDAYS)
_COUNT = "|".join(COUNT) + r"|\d{1,3}"
_YEAR = r"(?:,? (?P<year{}>20\d\d|next year)\b)?"
_DATE_BY = r"(?:(?<=\bby )|(?<=\bbefore )|(?<=\bdue )|(?<=\bdue on ))"
# without "the" or a figure a day can be hardware ("by 2nd stage"), so only where the sentence clearly goes on to something else
_DATE_ENDS = (r"(?!\s*(?:,|and\b|or\b)\s*(?:(?:and|or) )?\d+(?:st|nd|rd|th)\b)"  # "by 5th and 7th harmonics"
              r"(?=\s*(?:$|[.,;:!?)\n])|\s+(?:and|or|please|with|at|for|so|as|if|but|then|is|priority|(?:high|low|medium)[ -]priority|urgent|critical(?![ -]path)|latest|morning|evening|noon|sir|without)\b)")
_ORDINALS = "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth thirteenth fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth twentieth".split()
_ORDINALS += [f"twenty {one}" for one in _ORDINALS[:9]] + ["thirtieth", "thirty first"]
_NTH_DAY = "|".join(word.replace(" ", "[ -]") for word in sorted(_ORDINALS, key=len, reverse=True))
# day/month in figures, only where it can't be read the other way round: "13/1", "1/13", "5/5"
_HIGH, _LOW = r"(?:1[3-9]|2\d|3[01])", r"(?:0?[1-9]|1[0-2])"
_FIGURES = (rf"(?!24/7\b)(?:(?P<day5>{_HIGH})/(?P<num5>{_LOW})|(?P<num6>{_LOW})/(?P<day6>{_HIGH})|(?P<day7>{_LOW})/(?P<num7>(?P=day7)))(?:/(?P<year5>20\d\d))?")
DATE_PHRASES = re.compile(
    rf"(?P<after_tomorrow>day after tomorrow)|(?P<tomorrow>tomorrow)|(?P<today>\btoday|\btonight|\beod\b|end of the day)"
    rf"|\b(?<!last )(?<!past )(?P<next>next )?(?P<weekday>{_DAY})\b(?: (?P<week_after>next week))?"
    rf"|\b(?:in|within) (?P<count>{_COUNT}) (?P<unit>days?|weeks?|months?)\b"
    rf"|(?P<end_week>end of (?:the|this) week)|(?P<next_week>next week)|(?P<end_month>end of (?:the|this) month|\bmonth[- ]end\b(?![ -](?:report|review|build|release|audit|meeting|summary)s?\b))"
    rf"|\b(?:the )?(?P<day>\d{{1,2}})(?:st|nd|rd|th)?(?: of)? (?P<month>{_MONTH})\b{_YEAR.format('')}"  # with "the", or "the 8th" alone would match below
    rf"|\b(?P<month2>{_MONTH})\.? (?P<day2>\d{{1,2}})(?:st|nd|rd|th)?\b{_YEAR.format(2)}"
    # only a deadline: "on the 2nd channel" and "the 3rd stage" are hardware
    rf"|(?:(?<=\bby )|(?<=\bon )|(?<=\bbefore )|(?<=\buntil )|(?<=\btill )|(?<=\bthan )|(?<=\bpush it to )|(?<=\bmove it to )|(?<=\bchange it to )"
    rf"|(?<=\bdeadline is )|(?<=\bdate is )|(?<=\bdate )|(?<=\bdeadline )|(?<=\bmake it )|(?<=\bdue ))the (?P<day3>\d{{1,2}})(?:st|nd|rd|th)\b(?: of (?P<which>this|next) month\b)?"
    rf"(?![ -](?:channel|stage|pipeline|pin|port|connector|board|card|chip|core|unit|bit|byte|register|revision|rev|layer|lane|bank|slot|clock|edge|cycle|pulse|harmonic|order|tap|interrupt|FPGA|ADC|DAC|DDR|one)s?\b)"
    rf"|{_DATE_BY}(?P<day4>\d{{1,2}})(?:st|nd|rd|th)\b(?: of (?P<which4>this|next) month\b)?{_DATE_ENDS}"
    rf"|{_DATE_BY}(?P<month8>{_MONTH})\.? (?:the )?(?P<nth>{_NTH_DAY})\b{_DATE_ENDS}"
    rf"|{_DATE_BY}{_FIGURES}{_DATE_ENDS}",
    re.I,
)


_ENDS_WITH_DATE = re.compile(rf"(?P<work>.*\w)[\s,–—-]+(?:due |to be done )?(?:by|before|until|on|due) (?P<date>(?:the )?(?:{DATE_PHRASES.pattern}))\.?", re.I)


def _coming(today: date, day: int, month: int | None, year: str = "") -> date | None:
    """The next time this day comes round. If it passed in the last three months it is that one: on 28 December,
    "20 December" is a slip and doesn't mean next year."""
    if year:
        try:
            return date(today.year + 1 if year.lower() == "next year" else int(year), month, day)
        except ValueError:
            return None
    for ahead in [*(range(0, -92, -1) if month else ()), *range(366 * 4)]:
        when = today + timedelta(ahead)
        if when.day == day and month in (None, when.month):
            return when
    return None


def not_a_deadline(day: date, today: date) -> str:
    """Why nothing can be due on this day, or nothing if it can."""
    named = f"{day.day} {day:%B} {day.year}"
    if day < today:
        return f"{named} is already over"
    return f"{named} is more than five years away" if day.year > today.year + 5 else ""


# only what sets a deadline: "it worked until yesterday" and "compare it to last week" don't
_BY = r"\b(?:by|due|deadline|date|(?:move|change|push|set|shift|postpone|extend)\b[^.]{0,30}? to)(?: (?:is|on|to|the|for))* "
_OVER = rf"{_BY}((?:day before )?yesterday|(?:last|past) (?:{_DAY}|week|month))\b(?!['’]| of\b)"


def _refused(said: str, today: date, due: date | None) -> tuple[str, str]:
    if m := re.search(_OVER, said, re.I):
        return f"“{m[1]}” is already over", m[0]
    for m in DATE_PHRASES.finditer(said):
        if by := re.search(f"{_BY}$", said[: m.start()], re.I):
            day = spoken_date(f"by {m[0]}", today)
            if why := not_a_deadline(day, today) if day else f"There is no {m[0]}":
                return why, by[0] + m[0]
    return next(filter(None, (not_a_deadline(day, today) for day in _moved(said, due))), "") if due else "", ""


def wrong_deadline(said: str, today: date, due: date | None = None) -> str:
    """What is wrong with the deadline they said: it is over, or there is no such day. `due`: the date the ticket has."""
    return _refused(said, today, due)[0]


def without_wrong_deadline(said: str, today: date, due: date | None) -> str:
    """It is answered with a question, so it must not end up in the text of the ticket."""
    why, words = _refused(said, today, due)
    return said.replace(words, "", 1) if words else re.sub(EXTEND, "", said, flags=re.I) if why else said


def _months_later(day: date, months: int) -> date:
    """The same day of a later month, or its last day: a month after 31 January is 28 February."""
    first = (day.replace(day=1) + timedelta(31 * months)).replace(day=1)
    return min(first + timedelta(day.day - 1), (first + timedelta(31)).replace(day=1) - timedelta(1))


def spoken_dates(said: str, today: date) -> set[date]:
    """Every date that was said, worked out in code: the model can count days wrong."""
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
            count, unit = _count(m["count"]), m["unit"].lower()
            dates.add(_months_later(today, count) if unit.startswith("month") else today + timedelta(count * (7 if unit.startswith("week") else 1)))
        elif m["end_week"]:
            dates.add(today + timedelta(max(4 - today.weekday(), 0)))
        elif m["next_week"]:
            dates.add(monday + timedelta(4))
        elif m["end_month"]:
            dates.add((today.replace(day=1) + timedelta(32)).replace(day=1) - timedelta(1))
        else:
            name, month = m["month"] or m["month2"] or m["month8"], None
            which, figures = m["which"] or m["which4"], m["num5"] or m["num6"] or m["num7"]
            if name:
                month = MONTH_NUMBER[name.lower()]
            elif figures:
                month = int(figures)
            elif which:
                month = today.month if which.lower() == "this" else today.month % 12 + 1
            day = _ORDINALS.index(m["nth"].lower().replace("-", " ")) + 1 if m["nth"] else int(m["day"] or m["day2"] or m["day3"] or m["day4"] or m["day5"] or m["day6"] or m["day7"])
            dates.add(_coming(today, day, month, m["year"] or m["year2"] or m["year5"] or ""))
    return dates - {None}


_SCALED = re.compile(r"\b(?:attenuat|divid|multipl|scal|reduc|increas|decreas|drop|rais|lower|shift|back(?:ed)? off)\w*\b[^.,;!?\n]{0,40}$", re.I)  # "attenuate it by 1/2"


def unclear_date(said: str) -> str:
    """"By 5/1" is 5 January to some and 1 May to others, so no date is read from it. What to tell them, or nothing."""
    for m in re.finditer(rf"\b(?:by|before|due(?: on)?) (\d{{1,2}})/(\d{{1,2}})(?:/(?:20)?\d\d)?(?![\w/%]|[.:]\d| ?(?:{MEASURES})\b)", said, re.I):
        one, other = int(m[1]), int(m[2])
        if 0 < one <= 12 and 0 < other <= 12 and one != other and not _SCALED.search(said[:m.start()]):
            return f"I heard “{m[0]}”. That can be {one} {month_name[other]} or {other} {month_name[one]}"
    return ""


def spoken_date(said: str, today: date) -> date | None:
    """The date that was said, or None if there was none or more than one."""
    dates = spoken_dates(said, today)
    return dates.pop() if len(dates) == 1 else None


def _moved(said: str, due: date) -> set[date]:
    """"Extend it by a week", "two more days", "a day earlier": counted from the date the ticket has."""
    back = -1 if re.search(r"\b(?:earlier|sooner|forward|prepone\w*|advance)\b", said, re.I) else 1
    pattern = rf"\b(by |another )?(?:({_COUNT}) )?(more |extra )?(day|week)s?( more| extra| earlier| later| sooner)?\b"
    steps = [(_count(count or "a"), unit) for by, count, more, unit, later in re.findall(pattern, said, re.I) if by or more or later]
    return {due + timedelta(back * count * (7 if unit.lower() == "week" else 1)) for count, unit in steps}


OTHER_DAY = r"\b(?:days?|weeks?) (?:before|after|prior)\b(?! tomorrow)"  # "two days before the audit"
EXTEND = rf"\b(?:extend|push|postpone|delay|prepone|bring|more|extra|another|earlier|later|sooner|forward|back|days?|weeks?|{_COUNT})\b"
_moves = lambda said, before, after: before.due_date and after.due_date != before.due_date and _moved(said, before.due_date)
DAY_IN_TEXT = re.compile(rf"(?P<by>,? \b(?:by|before|until) )?(?P<when>{DATE_PHRASES.pattern})(?!['’\w])", re.I)
OUR_DATE = rf"\b(?:{_DAY}) \d{{1,2}} (?:{_MONTH})\b"  # what settle() writes
_ANY_LEVEL = "|".join(_LEVELS.values())
_LEVEL_IN_TEXT = re.compile(rf",?(?: and| with| at| as)?(?: an?)? (?:{_ANY_LEVEL})[ -]priority(?=[.!]|$)", re.I)
_ONLY_LEVEL = re.compile(rf"(?:(?:it|this) is (?:an? )?)?(?:(?:{_ANY_LEVEL})(?:[ -]priority)?|priority (?:is )?(?:{_ANY_LEVEL}|P?[0-3]|zero|one|two|three)|P[0-3])[.!]?", re.I)
_NO_WORK_LEFT = re.compile(r"(?:please )?(?:finish|complete|do|close|submit|deliver|due)(?: (?:it|this|that))?[.!]?", re.I)


def settle(ticket: Ticket, today: date) -> str:
    """The details without the priority and deadline, which have their own fields and may be edited there later.
    Other days get their date, because "tomorrow" is wrong by tomorrow."""

    def day(m: re.Match) -> str:
        when, by = spoken_date(f"by {m['when']}", today), m["by"] or ""  # "the 30th" is a date only after a word like "by"
        time = re.match(r" (?:morning|noon|afternoon|evening|night|at|before|\d)", m.string[m.end() :])  # has no field, so it stays, with its day
        if by.lower().split()[-1:] == ["by"] and when and when == ticket.due_date and not time:  # "not before Monday" is an instruction, not the deadline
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


# --- one note, several tickets ----------------------------------------------
# An admin divides a ticket by saying who does what. The model only says which line belongs to which subticket, never what it
# says. Each subticket is then written from its own lines, with the same checks as any other ticket.

SUBTICKET = r"sub[- ]?(?:ticket|task)s?"
_THINGS = rf"(?:{SUBTICKET}|tickets?|tasks?|parts?|pieces?)"
_SPLIT_IT = r"\b(?:split|divide|break) (?:it|this|them|(?:this|the) (?:ticket|task|work|job))\b"
NTH = "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth".split()
_ANYNTH = rf"(?:{'|'.join(NTH)}|last)"
_SEVERAL = r"\d+|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|some|several|a few|a couple of"
# "the third one", "number 3", "subticket three": one that is in the list already
_POINTER = re.compile(
    rf"\b(?:the )?(?P<nth>{_ANYNTH}) (?:one\b|{_THINGS}\b|(?=(?:is|should|must|will|needs?|goes)\b))"
    rf"|\b(?:number|{SUBTICKET}|ticket) (?:number )?(?P<n>\d+|{'|'.join(name for name in COUNT if len(name) > 1)})\b",
    re.I,
)
# what only introduces a subticket: "The first one is for", "Add one more for", "Subticket for"
_OPENING = re.compile(
    rf"^(?:(?:please|also|now|okay|and|then) )*(?:(?:create|make|add|give) )?(?:(?:the|an?|one) )?(?:(?:{_ANYNTH}|next|other|another|new|separate|more)\b ?)?"
    rf"(?:one more|one|another(?= for\b)|{_THINGS})\b,? ?(?:(?:is|goes|will be|should be) )?(?:(?:for|to) )?[,:]? ?|^(?:{_ANYNTH}|next|then)(?:ly)?\b[,:]? ?",
    re.I,
)
# asking for subtickets, inside a line about the main ticket: "... with four subtickets"
_ASKED = re.compile(rf"(?:[,;]? ?\b(?:and|then|also))* ?{_SPLIT_IT}(?: (?:up|down))?(?: into (?:(?:{_SEVERAL}|separate|different|smaller) )*{_THINGS})?\b|[,;]?(?: ?\b(?:and|with|into|in|has|have|create|make|add|then|it|under|also))* ?\b(?:(?:{_SEVERAL}|the|these|following|separate|different)\b ?)*{SUBTICKET}\b(?: (?:for|under|of) (?:it|this|that|them)\b)?", re.I)
_TALK = rf"\b(?:{SUBTICKET}|tickets?|tasks?|split|divide|break|into|up|down|create|add|more|follow(?:s|ing)|here|there|them|detail(?:s|ed)?|separate|different|under|main|pieces?|parts?|{_SEVERAL})\b"
_EVERY = r"\b(?:all|each|every(?:one|body)?|both)\b(?: (?:one )?of (?:them|these|those|you)\b)?(?: (?:the )?(?:\w+ )?sub[- ]?tickets?\b)?"
_MAIN = rf"\b(?:main|whole|overall|entire|original|parent)\b"


# "create a subticket", "can you add two sub-tickets", "it needs a subticket", "a subticket for Meera". Not "the subticket page" or "subticket 2"
_NOT_ITS = rf"(?! (?:page|list|card|number|button|view|column|feature|screen|tab|count|system)s?\b)(?! (?:\d|(?:{'|'.join(name for name in COUNT if len(name) > 1)})\b))"
_MORE = rf"(?:an?|one|another|one more|new|next|separate|small|quick|single|more|these|following|different|{_SEVERAL})"
_ASKS = re.compile(
    rf"\b(?:(?:create|add|raise|open)\b(?: (?:the|me|us|it|that|this|also|here|under|for|in|to|on|of|ticket|main|please|now|then))*|(?:make|write|log|needs?|want|put)\b(?: (?:me|us|it|also|here|please|now))*)"
    rf"(?: {_MORE})* {SUBTICKET}\b{_NOT_ITS}"
    rf"|\b(?:(?:with|as|into) )?(?:an?|another|one(?: more)?|new)(?: {_MORE})* sub[- ]?(?:ticket|task)\b{_NOT_ITS}(?! (?:is|are|was|were|has|have) (?!for\b|to\b|needed|required))"
    rf"|^{SUBTICKET}\b,? (?:for|to)\b",
    re.I,
)
_LEADS = r"(?:\b(?:(?:give|get) (?:me|us)|hi|hello|hey|ok|okay|so|and|also|but|now|please|kindly|it|for|under|in|on|to|of|that|this|the|can|could|will|would|you|we|i|let's|need|want|should|must|tickets?|main|then|just|is|be|with|program(?:me)?|project)\b[\s,.:;]*)"
_ABOUT_SUBTICKET = re.compile(rf"\W*(?:(?:and|also|so|now|please|make|set|change|keep|mark|give|for|in|on) )*(?:the|this|that|his|her)(?: (?:new|other|last))? sub[- ]?(?:ticket|task)\b{_NOT_ITS}", re.I)
_ABOUT_MAIN = re.compile(rf"\W*(?:(?:and|also|but|so|now|please|for|in|on|make|set|change|keep|mark|give|move|leave|update) )*(?:the )?{_MAIN} (?:ticket|task|one|job)\b", re.I)
_LEAVE_MAIN = re.compile(rf"\b(?:do not|don't|no need to|without)\b[^.]*\b(?:chang|touch|edit|updat)\w*\b[^.]*{_MAIN}|{_MAIN}[^.]*\b(?:stays?|remains?|as it is|the same|unchanged)\b", re.I)
# "It is critical now", "change the priority to P0": said to a ticket that is there, before they ask for a subticket
_CHANGES_IT = re.compile(
    r"\W*(?:(?:and|also|so|now|please|ok|okay) )*(?:(?:it|this|(?:its |the |this )(?:ticket|priority|deadline|due date|title|owner))\b(?:'s)? (?:is|should|must|will|needs?|has|goes)\b"
    r"|(?:change|set|make|move|give|extend|push|postpone|update|mark|rename|assign|put) (?:it|its|this|the (?:ticket|priority|deadline|due date|title|owner|date))\b)", re.I)


class Part(BaseModel):
    """A subticket that is not sent yet."""

    said: str
    ticket: Ticket
    missing: list[str] = []
    invented: list[str] = []


class Divided(NamedTuple):
    main: str  # what was said about the ticket itself
    parts: list[Part]
    unclear: list[str]  # lines that belong to nothing in particular


_TOLD = r",? (?:will|should|must|shall|can|has to|needs to|have to|is going to|to)(?! not\b)(?: also)?"
_OBJECT = r"(?=(?:the|an?|its?|all|that|this|them|every|each|his|her|their|our)\b)"
_NOBODY = r"(?:someone|somebody|anyone|anybody|whoever)\b"


def _first_names(words: Words) -> str:
    names = {part for name in words.names for part in (name, name.split()[0])}
    return "|".join(sorted(map(re.escape, names), key=len, reverse=True)) or "(?!)"


def _told(line: str, names: str) -> str:
    """"Meera should close timing" and "Meera closes timing" as an instruction to her: "Meera, close timing"."""

    def verb(m: re.Match) -> str:
        does = m["does"]
        return m["before"] + (does[:-3] + "y" if re.search("[a-z]{2}ies$", does) else does[:-2] if re.search("(?:sh|ch|x|ss|zz|o)es$", does) else does[:-1])

    told = re.sub(rf"^({names}|{_NOBODY}){_TOLD} ", r"\1, ", line, flags=re.I)
    if told == line:
        told = re.sub(rf"^(?P<before>(?:{names}) )(?!(?:is|was|has|needs|wants|knows|says|thinks|always)\b)(?P<does>[a-z]+[^\Ws]s)(?= )", verb, line, flags=re.I)
        if told != line:
            told = re.sub(rf"(?P<before>\band )(?P<does>[a-z]+[^\Ws]s)(?= {_OBJECT})", verb, re.sub(rf"^({names}) ", r"\1, ", told, flags=re.I))
    return told


def _asks(text: str) -> list[re.Match]:
    """Every place where they ask for a subticket. "Don't make a subticket" and "remove a subticket" are none."""
    no = rf"(?:{REMOVE}|\b(?:cancel|close|don't|do not|no|not|never|without)\b)(?! forget)(?: \w+){{0,2}} ?$"
    return [m for m in _ASKS.finditer(text) if not re.search(no, text[: m.start()], re.I)]


_many = lambda asked: bool(re.search(rf"s$|\b(?:{_SEVERAL}|these|following|different)\b", asked[0], re.I))


def asks_subticket(said: str) -> bool:
    return any(_asks(sentence) for sentence in _sentences(said))


def without_order(said: str, words: Words) -> str:
    """"Create a ticket for the program Vega to build the GUI" -> "Build the GUI. The program is Vega": the order to the bot is no part of the ticket."""
    ours, rest = _our_programs(words), said
    if m := re.match(rf"\W*(?:(?:hi|hello|ok|okay|please|can you|could you|i want you to) )*(?:create|make|raise|open|write|add) (?:an?|the|one)(?: new| main)? ticket (?:for|to|about|under|in) (?:{ours}[\s,]*(?:to |and |for )?(?=\w))?", said, re.I):
        rest = _capital(said[m.end() :])
        if m["name"]:
            rest = f"{rest.rstrip()}{'' if rest.rstrip()[-1:] in tuple('.!?') else '.'} The program is {m['name']}."
    return rest


def before_asking(said: str, words: Words) -> str:
    """The work they told before they asked for a subticket: that is a ticket of its own."""
    told = []
    for line in spoken_lines(said, words):
        if _asks(line):
            break
        told.append(line)
    return " ".join(line for line in told if _task_words(line, words))


def _our_programs(words: Words, more: Iterable[str] = ()) -> str:
    """Any of our programs, with "for the program" around it."""
    names = "|".join(_spoken_program(name) for name in sorted({*words.projects, *more}, key=len, reverse=True)) or "(?!)"
    return rf"(?:the )?(?:program(?:me)? |project )?(?P<name>{names})(?: program(?:me)?| project)?(?!\w)"


def program_of_subticket(said: str, words: Words, programs: Iterable[str]) -> str:
    """The program they name along with the subticket: "a subticket for the program Vega and ticket 18". Not one that its work is about."""
    at = rf"(?:for|under|in|of|on) {_our_programs(words, programs)}(?=\W*$|[,.]| (?:and|ticket)\b)"
    for line in _sentences(said):
        for m in _asks(line):
            if found := re.match(rf"\W*{at}", line[m.end() :], re.I) or re.fullmatch(rf"\W*(?:{_LEADS})*{at}\W*(?:{_LEADS}|\d+[\s,]*)*", line[: m.start()], re.I):
                return found["name"]
    return ""


def _without_asking(line: str, words: Words) -> str:
    """"Can you add a subticket for Meera to test the LDO" -> "Meera to test the LDO"."""
    ours = _our_programs(words).replace("?P<name>", "?:")
    for m in reversed(_asks(line)):
        lead, rest = line[: m.start()], line[m.end() :]
        lead = "" if re.fullmatch(rf"\W*(?:{_LEADS}|{ours}[\s,.:;]*)*", lead, re.I) or not re.search(r"\w+\W+\w+", lead) else f"{lead.strip(' ,;:')}, "
        tail = (
            rf"(?:[\s,.:;?!]+|\b(?:and|also|then|please|now|which is|that is|saying)\b|\b(?:it )?is (?:needed|required)\b"
            rf"|\b(?:for|under|in|inside|of|to|on|from) (?:(?:the |this |that |my )?(?:same |main )*(?:ticket|task)\b|(?:it|this|that|them)\b(?! \w+ (?:to|should|must)\b))"
            rf"|(?:\b(?:for|under|in|of|to|on) )?{ours}(?=\W*$|[,.:]| (?:and|for|to|under|with|assign)\b))*(?:\b(?:for|to|with|about)\b\s*)?"
        )
        line = lead + re.sub(rf"^{tail}", "", rest, count=1, flags=re.I)
    return _capital(line.strip(" ,;:")) if re.search(r"\w", line) else ""


def _task_words(line: str, words: Words) -> list[str]:
    """What is left of a line without names, programs, dates, priorities and talk about tickets: the work itself."""
    return _work(_beyond_details(_without_asking(line, words), words))


def may_divide(said: str, words: Words, sent: bool) -> bool:
    """Worth asking the model. A new note must say "subtickets"; on a ticket that is there already, giving work to two people is enough."""
    if re.search(rf"\b{SUBTICKET}\b", said, re.I) or re.search(rf"{_SPLIT_IT}[^.]*\b(?:{_SEVERAL})\b", said, re.I):
        return True
    return sent and len({name.split()[0].lower() for name in re.findall(rf"\b(?:{_first_names(words)})\b", said, re.I)}) > 1


def spoken_lines(said: str, words: Words) -> list[str]:
    """Sentences, cut again wherever someone else or the next subticket begins. Cutting too often does no harm."""
    start = rf"(?:{_first_names(words)})\b|(?:the |a )?(?:{_ANYNTH}|next|another|one more) (?:one|{_THINGS})\b|(?:the |a )?{_ANYNTH} (?:is|should|must|will)\b|one (?:is )?(?:for|to)\b|(?:a )?{SUBTICKET}\b"
    start += rf"|(?:(?:make|set|change|keep|mark|give|move|leave|do not|don't|touch|edit|update) )*(?:the )?{_MAIN} (?:ticket|task|one|job)\b"
    cut = re.compile(rf"(?:[,;:]|\b(?:and|then|while|but)\b)[\s,]*(?:(?:and|then|also|while) )*(?={start})", re.I)
    lines, sentences = [], []
    for sentence in _sentences(said):  # speech has few full stops: "... P0 for that ticket create a subticket ..."
        at = 0
        for m in _asks(sentence):
            begins = m.start() - len(re.search(rf"(?:{_LEADS}|,\s*)*$", sentence[at : m.start()], re.I)[0])
            if len(re.findall(r"\w+", sentence[at:begins])) > 2 and not _many(m):
                sentences.append(sentence[at:begins])
                at = begins
        sentences.append(sentence[at:])
    for sentence in sentences:
        at = 0
        for m in cut.finditer(sentence):
            if len(re.findall(r"\w+", sentence[at : m.start()])) > 2:
                lines.append(sentence[at : m.start()])
                at = m.start()
        lines.append(sentence[at:])
    lines = [re.sub(r"^(?:[\s,;:]+|(?:and|then|while|but)\b)+", "", line, flags=re.I).strip(" ,;:") for line in lines]
    return [_capital(line) if line[-1] in ".!?" else f"{_capital(line)}." for line in lines if re.search(r"\w", line)]


SORT_NEW = """You sort the lines of a spoken note. A team lead divides one main ticket into subtickets, each done by one engineer. For every line, answer:
- "new": a piece of work starts here for an engineer who had none in this note yet, or the next item of a list of work. This starts a subticket.
- "same": it goes on about the work of the line before, for the same engineer: more detail, a reason, a condition, or "he", "she", "also".
- "all": it holds for every subticket: "all of them", "each", "everyone".
- "main": it describes the whole job, before it is divided: what it is, its program, priority or deadline.
- "talk": no work in it: a greeting, thanks, or only asking for subtickets.
A person who is only to be asked, told or helped does not start a subticket.

Example:
Line 1: We have to ship the radio by March, high priority.
Line 2: Split it up.
Line 3: Ravi tests the amplifier at 5 watts.
Line 4: He should ask Priya for the cable.
Line 5: Priya writes the boot code.
Line 6: Arjun lays out the board.
Line 7: It must fit the old case.
Line 8: Everyone reports on Fridays.
Line 9: Thank you.
Answer: 1 main, 2 talk, 3 new, 4 same, 5 new, 6 new, 7 same, 8 all, 9 talk"""
SORT_CHANGE = """A team lead divided a main ticket into the subtickets below. They are not sent yet, and the lead says what to change. For every line, answer:
- a number: the subticket it changes. Find it by its work or its engineer: "give the driver to Asha" is about the subticket whose work is the driver.
- "new": it adds a subticket for work that is not in the list.
- "same": it goes on about the subticket of the line before.
- "all": it holds for every subticket.
- "main": it is about the main ticket.
- "unclear": it fits none of these, or several subtickets at once.

Subtickets:
{parts}"""


# "Anand writes the report", said after Meera's work: his own work. What only helps with hers is left to the model
_HELPS = r"(?:know|help|give|bring|have|get|send|lend|show|tell|explain|join|support|need|provide|hand|want|say|think|like|be|ask|complain|leave|sit|return|come|arrive|call|expect|wait|own|keep|see|use|agree|work|go)(?:e?s)?"
_WORKS = re.compile(rf",? (?:(?:should|must|will|has to|needs to) (?!{_HELPS}\b)\w+|(?!(?:{_HELPS}|has|is|was|always|this|his)\b)\w+s)\b", re.I)


def _sorted(lines: list[str], parts: list[Part], words: Words, there: bool = False) -> list[str]:
    """For each line the number of its subticket, or "all", "main", "talk" or "unclear". `there`: the ticket itself exists already."""
    known: dict[int, str] = {}
    asks = [("many" if _many(found[0]) else "one") if (found := _asks(line)) else "" for line in lines]
    if there and not parts and not any(asks):  # "The subticket is for Meera", when there is none yet
        asks = ["one" if _ABOUT_SUBTICKET.match(line) else "" for line in lines]
    empty = [n for n, part in enumerate(parts, 1) if part.ticket.title == NO_TASK]
    for i, line in enumerate(lines):
        only_talk = not re.sub(rf"{_TALK}|{FIELD_WORDS}|{FILLER}|\W|_", "", line, flags=re.I)
        if re.search(_EVERY, line, re.I) and only_details(re.sub(_EVERY, "it", line, flags=re.I), words):  # "both are high priority"
            known[i] = "all"
            continue
        if not parts:
            if only_talk:
                known[i] = "talk"
            elif re.match(_NOBODY, line, re.I) or re.match(rf"(?:one|another(?: one)?|next)\b,? (?:is |goes )?(?:for|to)\b", line, re.I):  # "someone should prepare the ICD"
                known[i] = "new"
            continue
        if asks[i] or not _POINTER.search(line) and re.match(r"(?:(?:please|also|and) )*(?:add|create|make)\b.*\b(?:for|one|new|another|more)\b", line, re.I) or re.match(r"(?:one more|another)\b", line, re.I):
            known[i] = "new"
        elif m := _POINTER.search(line):
            said = (m["nth"] or m["n"]).lower()
            n = len(parts) if said == "last" else NTH.index(said) + 1 if said in NTH else _count(said)
            known[i] = str(n) if 0 < n <= len(parts) else "unclear"
        elif re.search(_MAIN, line, re.I):
            known[i] = "main"
        elif len(parts) == 1 and _ABOUT_SUBTICKET.match(line):
            known[i] = "1"
        elif m := re.match(rf"({_first_names(words)})(?:'s)?\b", line, re.I):  # "Nikhil should test at 300 MHz"
            named = m[1].split()[0].lower()
            theirs = [n for n, part in enumerate(parts, 1) if (part.ticket.owner or "").lower().split()[:1] == [named]]
            if len(theirs) == 1:
                known[i] = str(theirs[0])
        elif i == 0 and about_nobody(line, words):  # "high priority, by Friday": the model would pick one
            known[i] = "unclear"
        if i not in known and not re.search(_EVERY, line, re.I):  # "give the driver to Asha": the one whose work is the driver
            about = {word for word in _content(re.sub(rf"\b(?:{_first_names(words)})\b|{FIELD_WORDS}|{FILLER}", "", line, flags=re.I))}
            shared = [len(about & {*_content(f"{part.ticket.title} {part.ticket.details}")}) for part in parts]
            if max(shared) and shared.count(max(shared)) == 1:
                known[i] = str(shared.index(max(shared)) + 1)
        if i not in known and len(empty) == 1 and _task_words(line, words):  # that one still lacks its work
            known[i] = str(empty[0])
    sorted_: dict[int, str] = {}

    def model(i: int) -> str:
        """The model is asked once, and only if there is a line that the rules leave open."""
        if i in known:
            return known[i]
        if sorted_:
            return sorted_[i]
        choices = [*map(str, range(1, len(parts) + 1)), "new", "same", "all", "main", "unclear" if parts else "talk"]
        keys = [str(i) for i in range(1, len(lines) + 1)]
        listed = "\n".join(f"{n}. {part.ticket.owner or 'Nobody yet'}: {part.ticket.title}" for n, part in enumerate(parts, 1))
        response = _ask_model(
            180, think=False, format={"type": "object", "properties": {key: {"enum": choices} for key in keys}, "required": keys},
            messages=[
                {"role": "system", "content": SORT_CHANGE.format(parts=listed) if parts else SORT_NEW},
                {"role": "user", "content": "\n".join(f"Line {key}: {line}" for key, line in zip(keys, lines))},
            ],
        )  # fmt: skip
        sorted_.update(enumerate(json.loads(response.json()["message"]["content"]).values()))
        return sorted_[i]

    answers = _asked_for(lines, asks, model, words, there, bool(parts)) if "one" in asks else {i: model(i) for i in range(len(lines))}
    where, at, last, theirs = [], "unclear" if parts else "main", len(parts), {}
    begins = re.compile(rf"(?:(?:after that|also|later|meanwhile|finally),? )*({_first_names(words)})\b", re.I)
    for i, line in enumerate(lines):
        answer = answers[i]
        if answer == "main" and parts and i not in known and "one" not in asks:
            answer = "unclear"  # while the list is on the table, the main ticket has to be named
        if answer == "new":
            last += 1
            answer = str(last)
        elif answer == "same":
            answer = at
            if (m := begins.match(line)) and re.search(r"\b(?:also|after that|too|as well)\b", line, re.I):
                answer = theirs.get(m[1].split()[0].lower(), at)  # "after that Nikhil also ...", said while Meera's was the last
            elif m and not parts and "one" not in asks and m[1].split()[0].lower() not in theirs and _WORKS.match(line, m.end()):
                last += 1
                answer = str(last)
        if answer.isdigit() and (m := begins.match(_OPENING.sub("", line, count=1))):
            theirs.setdefault(m[1].split()[0].lower(), answer)
        if answer.isdigit() or answer in ("main", "unclear"):
            at = answer
        where.append(answer)
    if there and not parts and any(answer.isdigit() for answer in where):  # what else is said while dividing changes nothing on the ticket itself
        first = next(i for i, answer in enumerate(where) if answer.isdigit())
        for i, line in enumerate(lines):
            if where[i] == "main" and not (_ABOUT_MAIN.match(line) or i < first and _CHANGES_IT.match(line)):
                where[i] = "all" if about_nobody(line, words) else "unclear"
    return where


def _asked_for(lines: list[str], asks: list[str], model: Callable[[int], str], words: Words, there: bool, listed: bool) -> dict[int, str]:
    """They ask for "a subticket": from there on the note is about that one, and it never spills over to the ticket itself. That one gets only
    what was said before, or what names it. `there`: the ticket exists already. `listed`: it has a list on the table."""
    names, ours, answers = _first_names(words), _our_programs(words), {}
    first = asks.index("one")
    # "Meera tests it, Anand writes the report, and one more subticket for Rohith": then the first two may be subtickets too
    more = sum(bool(_task_words(line, words)) for line in lines[:first]) > 1 and any(re.search(r"\b(?:another|more)\b", m[0], re.I) for m in _asks(lines[first]))
    opened = asked = has_work = False
    who: set[str] = set()
    for i, line in enumerate(lines):
        rest = _without_asking(line, words)
        people = {name.split()[0].lower() for name in re.findall(rf"\b(?:{names})\b", rest, re.I)}
        work, nothing = _task_words(line, words), not people and not re.search(r"\w", re.sub(f"{ours}|{_TALK}|{FIELD_WORDS}|{FILLER}|{_AROUND_FIELDS}", "", rest, flags=re.I))
        begins = re.match(rf"({names})\b(?!')", line, re.I)
        if asks[i] == "one":
            answers[i] = "new" if not opened or asked and (who or has_work) else "same"
            if answers[i] == "new":
                who, has_work = set(), False
            opened = asked = True
        elif asks[i]:
            answers[i], opened = model(i), False
            continue
        elif _LEAVE_MAIN.search(line):
            answers[i] = "talk"
            continue
        elif _ABOUT_MAIN.match(line):
            answers[i] = "main"
            continue
        elif nothing and not there and re.search(ours, line, re.I):  # "The program is Orion": all of it has that program
            answers[i] = "main"
            continue
        elif nothing or re.match(r"\W*(?:thanks|thank you)\b[^.]{0,20}\W*$", line, re.I):
            answers[i] = "talk"
            continue
        elif not opened and (listed or more and not there):
            answers[i] = model(i)
            continue
        elif not opened and (not there or _CHANGES_IT.match(line)):
            answers[i] = "main"
            continue
        elif not opened:  # "For ATLAS-18, priority P1, create a subticket": theirs is the subticket
            answers[i], opened = "new", True
        elif re.search(_EVERY, line, re.I) or listed and _POINTER.search(line):
            answers[i] = model(i)
            continue
        elif re.match(rf"(?:(?:please|also|and|create|make|add) )*(?:one(?: more)?|another(?: one)?|next|(?:the )?{_ANYNTH}(?: one)?)\b,? (?:is |goes )?(?:for|to)\b", line, re.I):
            answers[i], who, has_work = "new", set(), False
        elif begins and (who or has_work) and begins[1].split()[0].lower() not in who and (_WORKS.match(line, begins.end()) or model(i) == "new"):
            answers[i], who, has_work = "new", set(), False  # someone else's work
        else:
            answers[i] = "same"
        who |= people
        has_work = has_work or bool(work)
    return answers


def _work(line: str) -> list[str]:
    return _content(re.sub(f"{_TALK}|{FIELD_WORDS}|{FILLER}", "", line, flags=re.I))


def still_open(lines: list[str], parts: list[Part]) -> list[str]:
    """Lines that fitted nowhere and that no subticket covers now either."""
    covered = " ".join(f"{part.ticket.title} {part.ticket.details}" for part in parts)
    return [line for line in lines if len(_unsaid(_work(line), covered)) > 1]


def _as_it(line: str, words: Words) -> str:
    """What is said about "the subticket", as its engineer would hear it: "Assign the subticket to Meera and tell her to test it" -> "Meera, test it"."""
    line = re.sub(rf"\b(?:the |this |that )?sub[- ]?(?:ticket|task)(?:'s)?(?= (?:priority|deadline|due|date|owner|title)\b)", "the", line, flags=re.I)
    line = re.sub(rf"\b(?:the|this|that) (?:new )?sub[- ]?(?:ticket|task)\b{_NOT_ITS}", "it", line, flags=re.I)
    names = _first_names(words)
    line = re.sub(rf"\b(?:assign|give) (?:it |this |that )?to ({names})(?:,? and|,)? (?:tell|ask) (?:him|her|them|\1) to ", r"\1, ", line, flags=re.I)
    return re.sub(rf"^(?:tell|ask) ({names}) to ", r"\1, ", line, flags=re.I)


def _for_each(line: str) -> str:
    """"All of them are due Friday" as one subticket would hear it. A real instruction stays as it was said."""
    alone = re.sub(_EVERY, "It", line, flags=re.I)
    levels = "|".join(map(_spoken_as, PRIORITIES))
    left = re.sub(rf"{levels}|{_ANY_LEVEL}", "", DATE_PHRASES.sub("", alone), flags=re.I)
    return line if re.search(r"\w", re.sub(FIELD_WORDS, "", left, flags=re.I)) else alone


def divide(said: str, words: Words, today: date, speaker: str, before: list[Part] = [], sent: bool = False) -> Divided:
    """What was said, taken apart: the ticket itself and its subtickets. `before`: those on the table, which this may change.
    `sent`: the ticket itself is there already. Without parts, nothing was to be divided."""
    lines = spoken_lines(said, words)
    where = _sorted(lines, before, words, sent)
    told = lambda at: [line for line, answer in zip(lines, where) if answer == at]
    everyone = told("all")
    parts, numbers = [], sorted({int(answer) for answer in where if answer.isdigit()} | set(range(1, len(before) + 1)))

    def written(own: list[str], old: Part | None = None) -> Part:
        shared = [_for_each(line) for line in everyone]
        own = [line for said in own if (line := _without_asking(said, words))]
        if old and old.ticket.title == NO_TASK and any(_task_words(line, words) for line in own):  # now they say what it is
            new = written([_POINTER.sub("it", line) for line in own])
            kept = {name: getattr(old.ticket, name) for name in ("owner", "priority", "due_date") if not getattr(new.ticket, name)}
            return new.model_copy(update={"said": f"{old.said}\nCorrection: {new.said}", "ticket": new.ticket.model_copy(update=kept)})
        if not own and not old:
            return Part(said=" ".join(everyone), ticket=Ticket(title=NO_TASK, details="", owner=None, project_code=None, priority=None, due_date=None))
        if old:
            own = [_capital(_POINTER.sub("it", line)) for line in own]
            correction = " ".join([*own, *shared])
            ticket = write_ticket(f"{old.ticket.title}. {old.ticket.details}", words, today, speaker, old.ticket, correction)
            missing, invented = edit_gaps(old.ticket, correction, ticket, words)
            return Part(said=f"{old.said}\nCorrection: {correction}", ticket=ticket, missing=missing, invented=invented)
        clear = [_told(_capital(_as_it(_OPENING.sub("", line, count=1), words)) or line, _first_names(words)) for line in own]
        clear[0] = _capital(re.sub(rf"^{_NOBODY},? ", "", clear[0], flags=re.I))
        source = " ".join([*clear, *shared])
        ticket = write_ticket(source, words, today, speaker)
        if not ticket.owner and (named := re.match(rf"({_first_names(words)})\b(?!'s)", clear[0], re.I)):
            ticket.owner = named[1]  # the line starts with who does it
        if only_details(source, words):  # who and when, but not what
            return Part(said=" ".join([*own, *everyone]), ticket=ticket.model_copy(update={"title": NO_TASK, "details": ""}))
        missing, invented = find_gaps(source, ticket, words)
        return Part(said=" ".join([*own, *everyone]), ticket=ticket, missing=missing, invented=invented)

    for n in numbers:
        old, own = before[n - 1] if n <= len(before) else None, told(str(n))
        if old and re.search(REMOVE + r"|\bcancel\b", " ".join(own), re.I) and not re.sub(
            rf"{REMOVE}|\bcancel\b|{_POINTER.pattern}|{_TALK}|{FIELD_WORDS}|{FILLER}|\b(?:{_first_names(words)})(?:'s)?\b|\W", "", " ".join(own), flags=re.I):  # fmt: skip
            continue
        parts.append(old if old and not own and not everyone else written(own, old))
    main = " ".join(told("main"))
    if before or sent:  # "The main ticket is due Friday" -> "It is due Friday"
        main = re.sub(rf"^(?:(?:for|in|on|and|also) )*(?:the )?{_MAIN}(?: (?:ticket|task|one|job))?(?:'s)?(?: ?[,:] ?)", "", main, flags=re.I)
        main = _capital(re.sub(rf"\b(?:the )?{_MAIN} (?:ticket|task|one|job)\b", "it", main, flags=re.I))
    if not before:
        main = without_order(re.sub(r"\s+([.,])", r"\1", _ASKED.sub("", main)), words) if parts else ""
        named = {part.ticket.owner for part in parts} - {None}
        plain = not re.search(rf"\b{SUBTICKET}\b|{_SPLIT_IT}", said, re.I)
        # "give it to Meera, Nikhil is on leave" names two people and divides nothing
        if sent and not parts and asks_subticket(said):  # who does what is not clear. The ticket itself is not what they mean
            return Divided("", [], lines)
        if not main and len(parts) == 1 and not sent or plain and (len(named) < 2 or any(part.ticket.title == NO_TASK for part in parts)):
            return Divided(said, [], [])
    unclear = told("unclear") + [line for line in told("talk") if len(_task_words(line, words)) > 1]
    return Divided(main if parts or before else said, parts, unclear)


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


_PREFIX = {"pico": "p", "nano": "n", "micro": "u", "milli": "m", "centi": "c", "kilo": "k", "mega": "M", "giga": "G"}
_UNIT = {"second": "s", "volt": "V", "ampere": "A", "amp": "A", "watt": "W", "ohm": "Ω", "hertz": "Hz", "farad": "F", "henry": "H", "meter": "m", "metre": "m",
    "gram": "g", "byte": "B", "bit": "b", "percent": "%", "decibel": "dB", "minute": "min", "hour": "h"}  # fmt: skip
MEASURE = re.compile(
    rf"(?<![\w.])(?P<number>\d+(?:\.\d+)?)[ -]?(?:(?i:(?P<prefix>{'|'.join(_PREFIX)})?[ -]?(?P<unit>{'|'.join(_UNIT)})(?:e?s)?)"
    r"|(?P<symbol>[pnuµμmckKMG]?(?:Hz|V|A|W|Ω|F|H|s|m|g|B|b)|dB[mci]?|min|h|%))(?!\w)"
)
MINUS = re.compile(r"(?:\b(?:minus|negative) |(?<![^\s(])[-−–])(\d+(?:\.\d+)?)", re.I)


def _values(text: str) -> dict[str, tuple[str, str]]:
    """Numbers with a unit or a minus sign, as {comparable form: (the number alone, form to show)}: 250 ms is not 250 µs."""
    found, text = {}, _plain(text)
    for m in MEASURE.finditer(text):
        unit = _PREFIX.get((m["prefix"] or "").lower(), "") + _UNIT[m["unit"].lower()] if m["unit"] else re.sub("[µμ]", "u", m["symbol"]).replace("K", "k")
        found[f"{float(m['number'])}{unit}"] = m["number"], m[0]
    return found | {f"-{float(m[1])}": (m[1], m[0]) for m in MINUS.finditer(text)}


def _has(text: str, word: str, any_case: bool = False) -> bool:
    """Terms in capitals must match exactly: "can" does not mention CAN."""
    pattern = r"[\s-]?".join(map(re.escape, re.split(r"[\s-]", word)))
    return bool(re.search(rf"(?<!\w){pattern}(?!\w)", text, re.I if any_case or not word.isupper() else 0))


SELF = r"\b(?:me|myself|mine|I|I'll)\b"


def only_said(said: str, ticket: Ticket, today: date, speaker: str = "", before: Ticket | None = None) -> Ticket:
    """The model may only choose among values that were said. Any other is undone: blank in a new ticket, unchanged in an edited one."""
    keep = before or Ticket(title="", details="", owner=None, project_code=None, priority=None, due_date=None)
    code, undo, right = ticket.project_code or "", [], {}
    numbers = _numbers(code).keys()
    if not (numbers <= _numbers(said).keys() if numbers else _has(said, code, any_case=True)):
        undo.append("project_code")
    named = any(_has(said, name, any_case=True) for name in (ticket.owner or "").split())
    if not named and not (ticket.owner == speaker and re.search(SELF, said)):
        undo.append("owner")
    levels = spoken_priorities(said)
    answer = {level: rf"^Correction:.*\b(?:{words})\b" for level, words in _LEVELS.items()}  # "high" is enough when asked for it
    if len(levels) == 1:
        right["priority"] = levels.pop()
    elif ticket.priority not in (levels or _levels(said, MAYBE) | _levels(said, answer)) and (ticket.priority or not re.search(r"\bpriority\b", said, re.I)):
        undo.append("priority")
    # the model knows whether a day is the deadline; code knows which date it is, and that a day in the past can't be one
    dates = spoken_dates(said, today) or (_moved(said, before.due_date) if before and before.due_date else set())
    dates = {day for day in dates if day >= today}
    if ticket.due_date and ticket.due_date != keep.due_date:
        if re.search(OTHER_DAY, said, re.I):
            undo.append("due_date")
        elif len(dates) == 1:
            right["due_date"] = dates.pop()
        elif ticket.due_date not in dates:
            undo.append("due_date")
    elif not ticket.due_date and (not re.search(r"\b(?:due|deadline|date)\b", said, re.I) or not dates and wrong_deadline(said, today)):
        undo.append("due_date")
    return ticket.model_copy(update=right | {name: getattr(keep, name) for name in undo})


def edit_gaps(before: Ticket, correction: str, after: Ticket, words: Words) -> tuple[list[str], list[str]]:
    """The same check for an edit: nothing else may vanish or appear, and the correction must be in."""
    old = f"{before.title}\n{before.details}"
    if _moves(correction, before, after):
        correction = re.sub(EXTEND, "", correction, flags=re.I)
    vanished, _ = find_gaps(old, after.model_copy(update={"due_date": None}), words)
    not_added, _ = find_gaps(correction, after if after.due_date != before.due_date else after.model_copy(update={"due_date": None}), words)
    if re.search(REMOVE, correction, re.I):
        vanished = [word for word in vanished if word[0] != "“"]
    # "make the title shorter" isn't something to write down, nor is the old priority in "it's not P1, it's P0"
    not_added = [word for word in not_added if word[0] != "“" and word != before.priority and word not in (before.owner or "").split()]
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


GRAMMAR = frozenset(  # may be added to make full sentences; every other word must have been said
    "the and for but with this that these those there then than from into onto are was were been being has have had having does did doing done must should"
    " shall will would can could need needs needed when while where which who whose what how its they them their you your our ours use uses used using"
    " also because since not nor please".split()
)
_sentences = lambda text: [sentence for sentence in re.split(r"(?<=[.!?])\s+|\n+", text) if sentence]


@cache
def _forms(word: str) -> frozenset[str]:
    """What the word may be built from, so "checked" = "check" and "verifies" = "verify"."""
    forms = {word}
    for ending in ("s", "es", "ed", "d", "ing", "er", "ers", "or", "ion", "ation", "ment", "ly", "ure"):
        if word.endswith(ending) and len(base := word.removesuffix(ending)) >= 3:
            forms |= {base, base + "e", base[:-1] if base[-1] == base[-2] else base}
    return frozenset(forms | {word.removesuffix(ending) + "y" for ending in ("ies", "ied", "ication") if word.endswith(ending)})


def _content(text: str) -> list[str]:
    """The words that carry meaning, without numbers and their units."""
    text = re.sub(r"n't\b|'\w+", " ", MEASURE.sub(" ", _plain(text)))
    return [word for word in re.findall(r"[a-z]{3,}", text.lower()) if word not in GRAMMAR]


def _unsaid(words: list[str], said: str) -> list[str]:
    known, joined = {form for word in re.findall(r"[a-z]{3,}", said.lower()) for form in _forms(word)}, _letters(said)
    return [word for word in dict.fromkeys(words) if not _forms(word) & known and not (len(word) > 4 and word in joined)]  # set-up = setup


FIELD_WORDS = (  # what people say around a priority, a date or a name
    r"\b(?:(?:this|that) one|and|so|the|an?|it|its|it's|this|that|is|are|be|to|by|on|for|of|with|as|at|in|make|set|change|move|mark|give|assign|put|keep|due|dates?|deadline|priority|level"
    r"|owner|should|must|will|needs?|do|done|finish(?:ed)?|completed?|please|instead|now|okay|ok|hi|hello|hey|good (?:morning|afternoon|evening)|thanks?|you|know|um+|uh+)\b"
)
# the model may leave these out, but only the model: "the receiver, no sorry, the transmitter" needs its "no sorry"
FILLER = r"\b(?:one|see|basically|actually|like|just|mean|well|right|sorry|yeah|yes|no|also|then|i|we|guess|think|thing|alright|want)\b"
_clauses = lambda sentence: re.split(r"(?<=,)\s+", sentence)


_AROUND_FIELDS = (
    r"\b(?:tickets?|tasks?|program(?:me)?|project|person|engineer|from|until|before|latest|morning|noon|afternoon|evening|add|update|goes|there|can|could|has|have|would|say|said|forgot|missed|not|instead"
    r"|last|yesterday|previous|earlier|later|sooner|more|extra|another|extend|push|postpone|delay|prepone|bring|forward|back|days?|weeks?|send|him|her|them|he|she|they)\b"
    r"|\b\d{1,2}(?::\d\d)? ?(?:am|pm|o'clock)\b"
)


# a program we have never heard of: "for Garuda", "the Garuda project", "GARUDA, high priority"
UNKNOWN_PROGRAM = re.compile(
    r"\b(?:[Ff]or|[Pp]rogram(?:me)?|[Pp]roject)(?: name)?(?: is)?(?: the)? (?P<a>[A-Z][\w-]+(?: [A-Z0-9][\w-]*)?)(?= [Pp]ro|\s*[,.;]|\s*$| (?:with|and|by|high|low|medium|urgent)\b)"
    r"|\b(?!(?:The|This|That|My|Our|Your|And|For|Its?)\b)(?P<b>[A-Z][\w-]+)(?= (?:[Pp]rogram(?:me)?|[Pp]roject)\b)|^\W*(?P<c>[A-Z][A-Z0-9-]{2,})(?=,)")


def _beyond_details(said: str, words: Words, programs: Iterable[str] = ()) -> str:
    """What was said without the person, the program, the priority and the date in it."""
    names = "|".join(map(_spellings, sorted({*programs, *words.projects}, key=len, reverse=True))) or "(?!)"
    left = re.sub(rf"\b(?:{_first_names(words)})(?:['’]s)?\b|(?<!\w)(?:{names})(?!\w)", " ", said, flags=re.I)
    if program := UNKNOWN_PROGRAM.search(left):
        left = left.replace(program[program.lastgroup], " ", 1)
    over = re.sub(rf"\b(?:yesterday|(?:last|past) (?:{_DAY}|week|month))\b|(?<=\w)['’]s\b", " ", left, flags=re.I)  # a date that is over is one too
    left = re.sub(rf"\b(?:{_COUNT}) (?:more |extra )?(?=(?:days?|weeks?|months?)\b)", " ", DATE_PHRASES.sub(" ", over), flags=re.I)
    left = re.sub("|".join([*map(_spoken_as, PRIORITIES), rf"\b(?:{_ANY_LEVEL})\b(?! (?:side|speed|voltage|current|power|frequency|pass|level)\b)"]), " ", left, flags=re.I)
    return left


def only_details(said: str, words: Words, programs: Iterable[str] = ()) -> bool:
    """They named a person, a program, a priority or a date, and no work: "high priority, for Meera, by Friday"."""
    left = _beyond_details(said, words, programs)
    return left != said and not re.search(r"\w", re.sub(f"{_AROUND_FIELDS}|{FIELD_WORDS}|{FILLER}", "", left, flags=re.I))


SUBTICKET_FIRST = re.compile(rf"\W*(?:(?:and|also|please|ok|okay|for|in|on|to|give|make|change|now)\W+)*(?:{_POINTER.pattern})", re.I)


def without_main(said: str) -> str:
    """"The main ticket is critical" -> "It is critical", or nothing if they don't name the main ticket."""
    rest = re.sub(rf"^(?:(?:for|in|on|and|also) )*(?:the )?{_MAIN} (?:ticket|task|one|job)(?:'s)? ?[,:] ?", "", said, flags=re.I)
    rest = re.sub(rf"\b(?:the )?{_MAIN} (?:ticket|task|one|job)\b", "it", rest, flags=re.I)
    return _capital(rest) if rest != said else ""


def without_pointer(said: str) -> str:
    """What is said about "the second one", or nothing if none is meant."""
    return _POINTER.sub("it", said) if _POINTER.search(said) else ""


def about_nobody(said: str, words: Words, programs: Iterable[str] = ()) -> bool:
    """Only details, and no word on which subticket: "high priority, by Friday"."""
    return only_details(said, words, programs) and not re.search(rf"\b(?:{_first_names(words)})\b|{_EVERY}|{_MAIN}", said, re.I)


def _only_fields(said: str, ticket: Ticket, today: date) -> bool:
    """True if nothing is left of it but the ticket's own owner, program, priority and due date."""
    if ticket.project_code:
        said = re.sub(rf"\b(?:program(?:me)?|project)(?:['’]s)?(?: name)?\b|(?<!\w){_spoken_program(ticket.project_code)}(?!\w)", "", said, flags=re.I)
    for name in (ticket.owner or "").split():
        said = re.sub(rf"\b{re.escape(name)}\b", "", said, flags=re.I)
    if ticket.priority:
        said = re.sub(f"{_spoken_as(ticket.priority)}|{_LEVELS[ticket.priority]}", "", said, flags=re.I)
    said = DATE_PHRASES.sub(lambda m: "" if ticket.due_date in spoken_dates(f"by {m[0]}", today) else m[0], said)
    return not re.search(r"\w", re.sub(FIELD_WORDS, "", said, flags=re.I))


def as_said(source: str, ticket: Ticket, today: date) -> str:
    """The speaker's own words, without greetings, "um" and what has its own field."""
    kept = []
    um = r"\b(?:um+|uh+|erm+|hmm+)\b,? ?"
    source = re.sub(rf"\b(and|or|but|so|the|a|an|to|of|is),? {um}", r"\1 ", source, flags=re.I)
    for sentence in _sentences(re.sub(um, "", source, flags=re.I)):
        parts = [part for part in _clauses(sentence) if not _only_fields(part, ticket, today)]
        if text := " ".join(parts).rstrip(", "):
            kept.append(_capital(text) if text[-1] in ".!?" else f"{_capital(text)}.")
    return " ".join(kept) or source


def _capital(text: str) -> str:
    return text[0].upper() + text[1:] if re.match(r"[a-z]+\b", text) else text  # but nRESET stays nRESET


def in_their_words(source: str, ticket: Ticket, words: Words, today: date, before: Ticket | None = None, correction: str = "") -> Ticket:
    """The last word on the text: if the model lost or added anything, the ticket says what the speaker said instead."""
    if before:
        correction = without_wrong_deadline(correction, today, before.due_date)
        fields = re.sub(EXTEND, "", correction, flags=re.I) if _moves(correction, before, ticket) else correction
        if before.owner and ticket.owner != before.owner:  # "for Lavanya, not Rohith"
            fields = re.sub(rf",? ?\b(?:not|instead of|rather than|from) (?:{'|'.join(map(re.escape, [before.owner, *before.owner.split()]))})\b", "", fields, flags=re.I)
        if _only_fields(fields, ticket, today):
            return ticket.model_copy(update={"title": before.title, "details": before.details})
    if not before:
        ticket = ticket.model_copy(update={"details": as_said(ticket.details, ticket, today), "title": _capital(ticket.title)})
    ticket = ticket.model_copy(update={"details": settle(ticket, today)})
    said = f"{before.title}\n{before.details}\n{correction}" if before else source
    # checked without the title: the details must be complete on their own
    missing, invented = edit_gaps(before, correction, ticket, words) if before else find_gaps(source, ticket.model_copy(update={"title": ""}), words)
    if before:
        # "make it pin 40" is meant to push out one number, and "remove..." anything
        new = _numbers(correction).keys() - _numbers(f"{before.title}\n{before.details}").keys()
        lost = [word for word in missing if _numbers(word).keys() & new]
        missing = [] if re.search(REMOVE, correction, re.I) else lost + [word for word in missing if word not in lost][len(new) :]
    if missing or invented:
        own = as_said(correction if before else source, ticket, today)
        own = settle(ticket.model_copy(update={"details": own, "priority": None if before else ticket.priority}), today)
        ticket = ticket.model_copy(update={"details": f"{before.details} {own}" if before else own})
    title = Ticket(title=ticket.title, details="", owner=None, project_code=None, priority=None, due_date=None)
    no_task = ticket.title == NO_TASK and len(set(_content(re.sub(FIELD_WORDS, "", source, flags=re.I)))) < 5  # it says so of real work too
    if not no_task and find_gaps(said, title, words)[1]:
        first = before.title if before else _sentences(ticket.details)[0].rstrip(".")
        ticket = ticket.model_copy(update={"title": first if len(first) <= 90 else first[:90].rsplit(" ", 1)[0] + "…"})
    return ticket


def find_gaps(source: str, ticket: Ticket, words: Words) -> tuple[list[str], list[str]]:
    """Return (heard but not in the ticket, in the ticket but never heard)."""
    written = f"{ticket.title}\n{ticket.details}"
    whole = f"{written}\n{ticket.project_code or ''} {ticket.owner or ''}"
    heard = source
    if ticket.priority:
        heard = re.sub(f"({CONNECTORS})|{_spoken_as(ticket.priority)}", lambda m: m[1] or "", heard, flags=re.I)
    if due := ticket.due_date:
        whole += f"\n{due:%A %B} {due.year}"
        # the day number counts as covered only where it was spoken as a date, not as "pin 24"
        month = f"{due:%b}[a-z]*"
        heard = re.sub(rf"\b{due.day}(?:st|nd|rd|th)\b|\b{due.day} (?={month})|(?<={due:%b} ){due.day}\b", "", heard)
        heard = re.sub(rf"\b({due:%B}) {due.day}\b", r"\1", heard)
        heard = re.sub(rf"(?<![\w/])(?:0?{due.day}/0?{due.month}|0?{due.month}/0?{due.day})(?:/{due.year})?(?![\w/])", "", heard)
        heard = re.sub(r"\bin (?:\w+) (?:days?|weeks?|months?)\b", "", heard)

    also = " ".join(also for also, program in words.programs_as.items() if program == ticket.project_code)  # said, and in the program field
    is_program = lambda word: ticket.project_code and (_has(also, word, any_case=True) or known_program(word, words) == ticket.project_code)
    numbers_heard, numbers_written = _numbers(heard), _numbers(f"{whole} {also}")
    missing = [shown for key, shown in numbers_heard.items() if key not in numbers_written]
    values_heard, values_written = _values(source), _values(written)
    missing += [shown for key, (number, shown) in values_heard.items() if key not in values_written and _numbers(number).keys() <= numbers_written.keys()]
    sentences = _sentences(heard)
    # the same unit may be written as "gigahertz" or "GHz", so it is not looked for as a word
    heard, written, whole = (MEASURE.sub(" ", _plain(text)) for text in (heard, written, whole))

    # terms with digits are compared as numbers above
    terms = [term for term in [*words.names, *words.terms] if not re.search(r"\d", term)]
    expected = terms + re.findall(r"\b[A-Z]{2,}\b", heard)  # acronyms
    expected += re.findall(r"(?<=[a-z,] )[A-Z][a-z]+\b", heard)  # names in mid-sentence
    expected += WEEKDAYS
    if not due:
        expected += ["weekend", "week", "weeks", "month", "months", "days", "hours"]
        if not re.search(OUR_DATE, written, re.I):
            expected += ["today", "tomorrow", "tonight"]

    for word in dict.fromkeys(expected):
        if word != "OK" and _has(heard, word) and not _has(whole, word) and not is_program(word):
            missing.append(word)
    count = lambda pattern, text: len(re.findall(pattern, text.replace("’", "'"), re.I))
    if count(NOT, re.sub(rf"{NO_HURRY}|(?<![\w,] )\bno,", "", heard, flags=re.I)) > count(NOT_IN_TICKET, written):
        missing.append("not")
    in_ticket = f"{whole}\n{ticket.title}"
    for part in (part for sentence in sentences for part in _clauses(sentence)):
        plain = MEASURE.sub(" ", _plain(DATE_PHRASES.sub("", part)))  # dates and numbers are checked above
        if ticket.project_code:
            plain = re.sub(r"\b(?:program(?:me)?|project)(?:['’]s)?(?: name)?\b", "", plain, flags=re.I)
        meant = _content(re.sub(f"{FIELD_WORDS}|{FILLER}", "", plain, flags=re.I))
        if meant and not any(_has(part, lost) for lost in missing) and len(_unsaid(meant, in_ticket)) >= len(meant) / 2:
            missing.append(f"“{part.strip(' ,.')}”")

    text = re.sub(rf"(?:\bon )?{OUR_DATE}", "", f"{ticket.title}\n{ticket.details}", flags=re.I)
    all_heard = _numbers(source)
    invented = [shown for key, shown in _numbers(text).items() if key not in all_heard]
    invented += [shown for key, (number, shown) in values_written.items() if key not in values_heard and _numbers(number).keys() <= all_heard.keys()]
    if max(count(NOT, ticket.title), count(NOT, ticket.details)) > count(NOT_IN_TICKET, source):
        invented.append("not")
    text = MEASURE.sub(" ", _plain(text))
    for word in dict.fromkeys(terms + re.findall(r"\b[A-Z]{2,}\b", text)):
        if _has(text, word) and not _has(source, word):
            invented.append(word)
    known = " ".join(invented).lower()
    return missing, invented + [word for word in _unsaid(_content(text), source) if word not in known]

"""What someone said about how far tickets are: "15 is done, 16 is blocked, the board is missing". Plain rules and no model:
whatever isn't clearly about the status of a ticket is left alone, so it can still be a comment or a new ticket."""

import re
from collections.abc import Iterable
from datetime import date, timedelta
from typing import NamedTuple

from ticket import _MONTH, MEASURES, TENS, UNITS, WEEKDAYS, _capital, _coming, _plain, _spellings, spoken_date


class Move(NamedTuple):
    status: str  # a key of store.LABELS
    ids: list[int] = []  # the numbers they said
    about: str = ""  # or how they named it: "the clock ticket"
    note: str = ""  # what else they said. For a blocked one, why
    order: bool = False  # "move it to done", which can't be meant for anyone but the bot
    programs: dict[int, str] = {}  # the program they said with a number: {15: "ATLAS"} for "ATLAS 15"


DONE = r"done|finished|completed?|closed|resolved|solved"
GOING = r"(?:in|under)[ -]progress|started|on ?going|under ?way|being worked on|unblocked|no longer (?:blocked|stuck)|not (?:blocked|stuck) any ?more"
STUCK = r"blocked|stuck|on hold|held up"
TODO = r"to[ -]?do|not (?:yet )?started(?: yet)?"
STATUSES = {"done": DONE, "in_progress": rf"{GOING}|progress", "blocked": rf"{STUCK}|hold|block", "assigned": TODO}

_NAMED = "\ue000"  # stands behind a number that was said with its program, while we look
_ONE = rf"(?:the )?(?:(?:sub[- ]?)?(?:tickets?|tasks?|items?) ?)?(?:numbers? ?)?#? ?\d{{1,9}}{_NAMED}?(?: (?:ticket|task))?"
_WORK = r"(?:sub[- ]?)?(?:ticket|task|item|one|work|job)"
SUBJECT = rf"(?P<ids>{_ONE}(?:(?:,| and|, and| &) {_ONE})*)|(?:it|this|that|(?:this|that|the|my) {_WORK})|(?:the|my|that|this) (?P<about>[\w/.-]+(?: [\w/.-]+){{0,6}}) (?:ticket|task|item|one)"
_IS = r"(?:is|are|was|were|has been|have been|has|have|got|'s|'re|'ve)"
_ADVERB = r"(?:(?:now|already|just|all|also|completely|fully|currently|finally|still|again) )*"
_AFTER = r"(?: (?:now|already|today|too|also|as well|again|please|thanks?|thank you|sir|from (?:my|our) (?:side|end)|(?:column|list|state|status|section|stage)))*"
_WHY = r"(?P<why>[ ,:-].*)?"

CLAUSES = [
    # "15 is done", "this ticket is blocked because ...", "done"
    (rf"(?:(?:{SUBJECT}) ?)?(?:{_IS} )?{_ADVERB}(?:(?P<done>{DONE})|(?P<in_progress>{GOING})|(?P<assigned>{TODO})){_AFTER}", False),
    (rf"(?:(?:{SUBJECT}) ?)?(?:{_IS} )?{_ADVERB}(?:(?P<blocked>{STUCK}){_WHY}|(?P<waits>waiting (?:for|on) .+))", False),
    # "I have finished 15", "still working on it", "we are stuck with 16, ..."
    (rf"(?:(?:i|we)(?: ?'(?:m|ve|re)| am| have| are)? )?{_ADVERB}(?:(?P<done>(?:{DONE})(?: with)?)|(?P<in_progress>started(?: working)?(?: on| with)?|(?:working )?on|starting|began)) (?:{SUBJECT}){_AFTER}", False),
    (rf"(?:i|we)(?: ?'(?:m|ve|re)| am| have| are) {_ADVERB}(?P<done>done|finished){_AFTER}", False),
    (rf"(?:i|we)(?: ?'(?:m|re)| am| are) {_ADVERB}(?:(?P<blocked>{STUCK})(?: (?:with|on|at|in) (?:{SUBJECT}))?{_WHY}|(?P<waits>waiting (?:for|on) .+))", False),
    # "move ticket 15 to in progress", "close 15"
    (rf"(?:(?:please|kindly|can you|could you|you can|just) )*(?:move|mark|set|change|put|update|shift|make|turn|push|keep)(?: the)?(?: stat(?:us|e) of)? (?:{SUBJECT})(?: ?'s)?(?: stat(?:us|e))?(?: back)?(?: to| as| in| into| under| on)?(?: the)? "
     rf"(?:(?P<done>{DONE})|(?P<in_progress>{GOING}|progress)|(?P<assigned>{TODO})){_AFTER}", True),
    (rf"(?:(?:please|kindly|can you|could you|you can|just) )*(?:move|mark|set|change|put|update|shift|make|turn|push|keep)(?: the)?(?: stat(?:us|e) of)? (?:{SUBJECT})(?: ?'s)?(?: stat(?:us|e))?(?: to| as| in| into| under| on)?(?: the)? (?P<blocked>{STUCK}|hold){_WHY}", True),
    (rf"(?:(?:please|kindly|can you|could you|just) )*(?:(?P<done>close|resolve)|(?P<in_progress>start|begin|reopen|unblock)|(?P<blocked>block)) (?:{SUBJECT}){_AFTER}", False),
]  # fmt: skip
CLAUSES = [(re.compile(pattern, re.I), order) for pattern, order in CLAUSES]
_CUT = re.compile(r"\s*(?:[.;!?\n]+(?=\s|$)|,|\b(?:and|but|then|while|also)\b)[\s,.]*(?:(?:and|but|then|also|so)\b[\s,]*)*", re.I)
_NOTHING = re.compile(r"(?:(?:hi|hello|hey|ok|okay|yes|yeah|so|please|thanks?|thank you|sir|good (?:morning|afternoon|evening)|um+|uh+|update|an update|for today|today)\b[\s,:]*)*", re.I)
# said along with "done", these mean it may not be
_DOUBT = re.compile(r"\b(?:but|except|still|not|only|remaining|pending|left|fail(?:s|ed|ing)?|almost|nearly|half|until|once|when|if|after|however|though|no|never|yet|need(?:s|ed)?|wrong)\b|n't\b", re.I)


# --- a ticket called by its number ------------------------------------------


class Named(NamedTuple):
    """A ticket called the way the bot writes it: "ATLAS-19", or "ticket 19"."""

    id: int
    program: str  # in capitals. Empty if they said only the number
    alone: bool  # just "19" or "number 19", which can also be a line in a list of subtickets
    start: int
    end: int
    sure: bool  # it opens the sentence, so the rest is for that ticket: "ATLAS-19, by Friday" and not "the same as on ATLAS-19"


_COUNTED = rf"\d{{1,9}}|(?:{'|'.join(TENS)})(?:[ -](?:{'|'.join(UNITS[1:10])}))?|{'|'.join(sorted(UNITS[2:], key=len, reverse=True))}"
# "ATLAS 19 V" and "ATLAS 15 boards" are no tickets
_NUMBER_ENDS = (
    rf"(?![\w%]|-\w|[.,:/]\d| ?(?:{MEASURES})\b| (?:of )?(?:{_MONTH})\b"
    r"| (?:more |new |other )?(?:days?|weeks?|months?|hours?|times?|boards|units|cards|modules|pieces|pcs|pins|channels|samples|connectors|tickets|tasks|people|things|points)\b)"
)
_LEAD_IN = re.compile(
    r"\W*(?:(?:hi|hello|hey|ok|okay|yes|so|and|also|now|please|sir|for|in|into|on|to|about|regarding|update|change|edit|correct|correction|add|put|this|that|it|is|the|my|main|ticket)\b\W*)*", re.I)
_LINK = re.compile(
    r"\s*(?:[,.:;!–—-]|$)|\s+(?:is|are|it|its|should|must|needs?|has|have|will|can|goes|for|to|by|with|at|as|on|due|also|and|not|make|set|change|move|add|remove|the|p ?[0-3]"
    r"|high|highest|low|lowest|medium|normal|critical|urgent|top|priority|deadline|today|tomorrow|next|please|give|assign|subtickets?|sub[ -]tickets?)\b", re.I)


def named(words: str, programs: Iterable[str] = ()) -> list[Named]:
    """Every ticket they call by its number, in order. `programs`: what can stand before one."""
    ways = [(program, rf"(?<!\w)(?:{_spellings(program)})[\s-]*(?:(?:ticket|task|number|no\.?)\s*)*#?\s*(?P<n>{_COUNTED}){_NUMBER_ENDS}") for program in sorted(programs, key=len, reverse=True)]
    ways.append(("", rf"(?<!\w)(?<!sub[ -])(?:(?:ticket|task)\s*(?:(?:number|no\.?)\s*)?#?|#)\s*(?P<n>{_COUNTED}|one(?=\W*$|[,:]| is\b)){_NUMBER_ENDS}"))
    ways.append(("", rf"\bsub[- ]?(?:ticket|task)s? (?:for|under|of|in|to|on) (?P<all>(?:(?:number|no\.?)\s*)?(?P<n>{_COUNTED})){_NUMBER_ENDS}(?={_LINK.pattern})"))
    ways.append((None, rf"^{_LEAD_IN.pattern}(?P<all>(?:(?:number|no\.?)\s*)?(?P<n>{_COUNTED})){_NUMBER_ENDS}(?={_LINK.pattern})"))
    found: list[Named] = []
    for program, way in ways:
        for m in re.finditer(way, words, re.I):
            start, end = m.span("all") if "all" in m.groupdict() else m.span()
            if not any(start < one.end and one.start < end for one in found):
                ticket_id = 1 if m["n"].lower() == "one" else int(_plain(m["n"]))
                sure = bool(_LEAD_IN.fullmatch(words[:start]) and _LINK.match(words, end))
                found.append(Named(ticket_id, (program or "").upper(), program is None, start, end, sure))
    return sorted(found, key=lambda one: one.start)


def without(words: str, one: Named, instead: str = "") -> str:
    """What they said about that ticket, without its number: "ATLAS-19 is for Meera" -> "It is for Meera"."""
    before, after = words[: one.start], words[one.end :]
    if not _LEAD_IN.fullmatch(before):
        return _capital(f"{before}{instead or 'it'}{after}")
    after = re.sub(r"^[\s,.:;!–—-]+", "", after)
    if instead:
        return f"{instead}, {after}" if after else instead
    return _capital(f"It {after}" if re.match(r"(?:is|are|should|must|needs?|has|have|will|can|goes)\b", after, re.I) else after)


LAST_ONE = re.compile(r"\b(?:the|that|my) (?:last|previous|same|earlier) (?:ticket|task|one)\b", re.I)
# it may go on about the ticket before: "also check the supply", "sorry, pin 40", "pin 40, not 14"
GOES_ON = re.compile(
    r"^\W*(?:(?:ok|okay|oh|and|so|please|wait|hi|hello)\W+)*(?:also|and|plus|sorry|no(?=[,.])|actually|wait|instead|i (?:also )?(?:meant?|forgot)|correction|one more thing|in addition|add (?:that|it|this))\b"
    r"|,\s*not\s|\b(?:to|in|for|with|on) (?:it|that|the same)\W*$|\b(?:this|that) (?:ticket|task)\b", re.I)
ONLY_BUTTONS = re.compile(r"\W*(?:(?:please|ok|okay|now|yes|and|just|can you|go ahead)\W+)*(?:(?:send|confirm|cancel|delete|discard|save|open|show)(?: me)?(?: (?:it|that|this|the (?:last |same )?(?:ticket|one)))?(?: now| please| to \w+)*)?\W*", re.I)


_HOW = (r"\W*(?:(?:hi|hello|hey|ok|okay|please|sir|so|and|can you|could you)\W+)*(?:how(?:['’]s| is| are) {0} (?:going|doing|coming along)"
        r"|(?:(?:what(?:['’]s| is) )?(?:the )?(?:status|progress|update) (?:of|on|for)|any (?:update|news|progress) (?:on|about|of|for)"
        r"|what(?:['’]s| is) happening (?:with|on|to)) {0})(?: (?:now|today|please|sir))*\W*")
# "delete ATLAS-19, it was a mistake" takes back a ticket that was sent. The number is read as "it" first
ASKS_DELETE = re.compile(
    r"\W*(?:(?:hi|hello|please|ok|okay|sorry|sir|now|just|can you|could you|and)\W+)*(?:delete|cancel|remove|withdraw|discard|scrap) "
    r"(?:(?:the |this |that )?(?:ticket|task|one)(?: it)?|it|this|that)(?: (?:now|please|sir|for me))*"
    r"(?:[\s,.;:]+(?:(?:it|this|that)(?:['’]s| is| was)|because|as|since|sorry)\b.*)?\W*", re.I | re.S)  # fmt: skip
# "status of ATLAS-19" asks to see it. The number is read as "it" first
ASKS_HOW = re.compile(_HOW.format(r"(?:(?:the )?(?:ticket |task ))?(?:the )?it"), re.I)
ASKS_HOW_ALL = re.compile(_HOW.format(r"(?:all )?(?:of )?(?:my|our) (?:requests?|tickets?|tasks?|work)"), re.I)


_SMALL = {"the", "a", "an", "of", "on", "in", "for", "to", "and", "is", "it", "its", "at", "with", "my"}


def by_title(words: str, titles: dict[int, str]) -> tuple[int, Move] | None:
    """"I finished the loopback test": a status clearly said of exactly one of these titles, named by two of its words, or its only one."""
    found = []
    for ticket_id, title in titles.items():
        own = set(re.findall(r"\w+", title.lower())) - _SMALL
        one = "|".join(map(re.escape, own | _SMALL))
        for run in re.finditer(rf"(?<!\w)(?:{one})(?:[ -](?:{one}))*(?!\w)", words, re.I):
            named = [word for word in re.finditer(r"\w+", run[0]) if word[0].lower() in own]
            if not own or len({word[0].lower() for word in named}) < min(2, len(own)):
                continue
            before = re.sub(r"(?:\b(?:the|my|that|this) )+$", "", words[: run.start() + named[0].start()], flags=re.I)
            after = re.sub(r"^ (?:ticket|task|work|job)\b", "", words[run.start() + named[-1].end() :], flags=re.I)
            moves = said(f"{before}the zzz ticket{after}")  # it has to be what the status is said of
            if len(moves) == 1 and moves[0].about == "zzz":
                found.append((ticket_id, moves[0]))
    return found[0] if len(found) == 1 else None


# --- a new ticket -----------------------------------------------------------

_AGAIN = r"(?:new|sudden|quick|urgent|small|extra|separate|own)"
_NEW = re.compile(
    rf"^\W*(?:(?:a|an|one|another|hi|hello|hey|ok|okay|please|sir|also|and|so)\W+)*{_AGAIN} (?:ticket|task|job)\b(?! ?(?:number |no\.? ?)?#?\d)"
    rf"|\b(?:create|add|make|raise|log|write|set up|need|want|got)\b(?: \w+){{0,3}}? (?:a|an|one|another|my)(?: {_AGAIN})* (?:ticket|task|job)\b(?! ?(?:number |no\.? ?)?#?\d)"
    r"|\b(?:add|put)\b[^.?!]{0,80}? (?:to|in|on|into) my (?:own )?(?:to[ -]?do|list|tickets|tasks)\b",
    re.I,
)


_OPENING = re.compile(rf"^\W*(?:(?:a|an|one|another|hi|hello|hey|ok|okay|please|sir|also|and|so)\W+)*{_AGAIN} (?:ticket|task|job)(?: for (?:me|myself))?\s*[,.:;-]+\s*(?=\w)", re.I)


def without_opening(words: str) -> str:
    """"New ticket, check pin 14" -> "Check pin 14". It is said to the bot and has no place in the ticket."""
    rest = _OPENING.sub("", words, count=1)
    return rest[:1].upper() + rest[1:]


def asks_new(words: str) -> bool:
    """They say themselves that this is a new ticket: "New ticket, Ravi asked me to ..." or "add this to my list"."""
    return bool(_NEW.search(words))


# --- away on leave -----------------------------------------------------------
# Only when the whole message says that and nothing else. With anything more in it, it goes the way it always does.


class Leave(NamedTuple):
    who: str = ""  # the name they said. Empty: themselves
    first: date | None = None
    last: date | None = None  # empty: which days isn't clear
    back: bool = False


_ME = r"(?:i ?am|i'm|im|i will be|i'll be|i shall be)"
_WHO = r"(?P<who>[a-z][a-z.']*(?: [a-z][a-z.']*){0,2})"
_WEEKDAY = rf"(?:{'|'.join(WEEKDAYS)}|mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)"
_NTH = r"(?:the )?\d{1,2}(?:st|nd|rd|th)"
_A_DAY = (rf"(?:day after tomorrow|tomorrow|today|(?:(?:next|this|coming) )?{_WEEKDAY}\b(?: next week)?"
          rf"|(?:the )?\d{{1,2}}(?:st|nd|rd|th)?(?: of)? (?:{_MONTH})\b\.?(?:,? 20\d\d\b)?|(?:{_MONTH})\b\.? \d{{1,2}}(?:st|nd|rd|th)?\b(?:,? 20\d\d\b)?|{_NTH}\b|\d{{1,2}}\b)")  # fmt: skip
_DAYS = re.compile(
    rf"(?:(?P<till>till|until|upto|up to) (?P<end>{_A_DAY})|(?:(?:on|from|for|between) )?(?P<first>{_A_DAY})"
    rf"(?:(?P<to> (?:to|till|until|through|upto|up to) | ?[-–] ?| (?P<and>and) )(?P<last>{_A_DAY}))?)", re.I)
# nothing but words about when: then they mean leave, and which days is asked
_VAGUE = re.compile(
    rf"(?:(?:{_WEEKDAY}|{_MONTH}|from|to|till|until|upto|up|through|on|for|and|between|next|this|coming|week|weeks|month|months|day|days|a|an|the|few|some|couple|of|while|end"
    rf"|soon|after|before|morning|afternoon|evening|half|today|tomorrow|one|two|three|four|five|six|seven|eight|nine|ten|\d+(?:st|nd|rd|th)?)\b[ ,./–-]*)*", re.I)
_HI = r"(?:(?:hi|hello|hey|ok|okay|sir|fyi|please note|good (?:morning|afternoon|evening))\b[\s,.!:-]*)*"
_BYE = re.compile(r"(?:[\s,.!;-]+(?:thanks?(?: you)?|please|sir|all|guys|fyi))*[\s.!]*$", re.I)
_ON_LEAVE = r"on (?:(?:sick|casual|annual) )?(?:leave|holiday|vacation)\b"
_AWAY = re.compile(
    rf"{_HI}(?P<lead>(?:from )?{_A_DAY}(?: (?:to|till|until) {_A_DAY})?[, ]+)?"
    rf"(?:(?:{_ME}|{_WHO} (?:is|will be)) (?:also )?(?:(?:going to be|going) )?(?:away\b(?: {_ON_LEAVE})?|{_ON_LEAVE})|{_ON_LEAVE})(?P<when>.*)", re.I)
_BACK = re.compile(rf"{_HI}(?:{_ME}|{_WHO} is) back(?: (?:now|today))?(?: (?:at work|in (?:the )?office|from (?:my )?(?:leave|holiday|vacation)))?", re.I)


def _day(said: str, today: date, after: date) -> date | None:
    """`after`: the first day of the leave when this is its last one, so "Monday to Wednesday" is that week's Wednesday."""
    said = re.sub(r"^(?:the|this|coming) ", "", said, flags=re.I).title()
    said = re.sub(rf"\b(Mon|Tue|Tues|Wed|Thu|Thur|Thurs|Fri|Sat|Sun)\b", lambda m: next(day for day in WEEKDAYS if day.startswith(m[1][:3])), said)
    if re.fullmatch(r"\d+(?:st|nd|rd|th)?", said, re.I):
        return _coming(after, int(re.match(r"\d+", said)[0]), None)
    if re.match(r"(?:next|today|tomorrow|day after)\b", said, re.I):
        return spoken_date(f"by {said}", today)
    weekday = said.split()[0] in WEEKDAYS
    return spoken_date(f"by {said}", after - timedelta(1) if weekday and after != today else after)


def _days(when: str, today: date) -> tuple[date | None, date | None]:
    """The first and last day that were said, as far as they are clear."""
    m = _DAYS.fullmatch(when)
    if not m:
        return None, None
    bare = lambda day: re.fullmatch(r"\d{1,2}", day)
    if m["till"]:  # "till 5" may be five o'clock
        return today, None if bare(m["end"]) else _day(m["end"], today, today)
    first, last = m["first"], m["last"]
    if not last:
        starts = re.match(r"from\b", when, re.I)  # "from Monday": the end is still to be said
        return (None, None) if bare(first) else (_day(first, today, today), None if starts else _day(first, today, today))
    if bare(first) and not bare(last):  # "2 to 5 January": the month of the last day, or the one before it
        end = _day(last, today, today)
        if not end or not re.search(_MONTH, last, re.I):
            return None, None
        month = end.replace(day=1)
        if int(first) > end.day:
            month = (month - timedelta(1)).replace(day=1)
        try:
            return month.replace(day=int(first)), end
        except ValueError:
            return None, None
    if bare(first):
        return None, None
    start = _day(first, today, today)
    end = start and _day(last, today, start)
    if not end or end < start or m["and"] and (end - start).days != 1 and not re.match(r"between\b", when, re.I):
        return start, None
    return start, end


def leave(words: str, today: date) -> Leave | None:
    """"I'm on leave tomorrow", "Ravi is away from 2 to 5 January", "I'm back". None if the message says anything else too."""
    text = _BYE.sub("", " ".join(words.replace("’", "'").split()))
    if back := _BACK.fullmatch(text):
        return Leave(back["who"] or "", back=True)
    m = _AWAY.fullmatch(text)
    if not m or "?" in text:
        return None
    when = " ".join(filter(None, [(m["lead"] or "").strip(" ,"), m["when"].strip(" ,:")]))
    first, last = _days(when, today)
    if not first and not _VAGUE.fullmatch(when):
        return None
    return Leave(m["who"] or "", first, last)


def _clause(text: str) -> Move | None:
    for pattern, order in CLAUSES:
        if m := pattern.fullmatch(text):
            found = m.groupdict()
            ids = [int(number) for number in re.findall(r"\d+", found.get("ids") or "")]
            status = next((name for name in STATUSES if found.get(name)), "blocked")
            why = (found.get("why") or "").strip(" ,:-")
            why = re.sub(r"^(?:because(?: of)?|as|since|due to|by|on|with|at)\b ", "", why, flags=re.I) or found.get("waits") or ""
            return Move(status, ids, found.get("about") or "", why, order)
    return None


def said(words: str, programs: Iterable[str] = ()) -> list[Move]:
    """Every ticket they gave a status, in order. Empty unless it is clear. `programs`: what can stand before a number."""
    text = re.sub(r"\bno\.? ?(?=\d)", "number ", _plain(re.sub(r"\b(ticket|task|number|no\.?) one\b", r"\1 1", words, flags=re.I)), flags=re.I)
    named, spoken = {}, {}
    for program in sorted(programs, key=len, reverse=True):  # "MK 2" before "MK"

        def alone(found: re.Match) -> str:
            ticket_id = int(found["id"]) if found["id"].isdigit() else 1
            named[ticket_id], spoken[str(ticket_id)] = program, found[0]
            return f"{ticket_id}{_NAMED}"

        text = re.sub(rf"(?<!\w)(?:{_spellings(program)})[\s-]*(?:(?:ticket|task|number)\s*)*#?\s*(?P<id>\d{{1,9}}|one)(?!\w)", alone, text, flags=re.I)
    pieces, at = [], 0  # each with what stood before it and what comes after it
    joiner = ""
    for cut in [*_CUT.finditer(text), None]:
        piece = text[at : cut.start() if cut else len(text)].strip()
        if piece:
            pieces.append((joiner, piece, cut[0] if cut else ""))
        elif pieces and cut:
            pieces[-1] = (*pieces[-1][:2], pieces[-1][2] + cut[0])
        if cut:
            joiner, at = cut[0], cut.end()
    moves, early, i = [], [], 0
    while i < len(pieces):
        found, taken = None, 1
        for taken in range(1, min(len(pieces) - i, 5) + 1):  # "15, 16 and 17 are done" was cut in three
            whole = "".join((piece[0] if n else "") + piece[1] for n, piece in enumerate(pieces[i : i + taken]))
            if (found := _clause(_NOTHING.sub("", re.sub(r"\s+", " ", whole), count=1))) or not re.fullmatch(rf"(?:.* )?(?:{_ONE})", whole, re.I):
                break
        if found:
            if "?" in pieces[i + taken - 1][2]:  # "15 is done?" asks
                return []
            if moves and found.status == moves[-1].status and not found.ids and not found.about:  # "blocked, waiting for the vendor"
                moves[-1] = moves[-1]._replace(note=", ".join(filter(None, [moves[-1].note, found.note])))
            else:
                moves.append(found)
            i += taken
            continue
        joined, piece, _ = pieces[i]
        i += 1
        if _NOTHING.fullmatch(piece):
            continue
        if moves and re.fullmatch(_ONE, piece, re.I) and moves[-1].ids:  # "I finished 15 and 16"
            moves[-1].ids.append(int(re.search(r"\d+", piece)[0]))
        elif moves:
            last = moves[-1]
            if last.status == "done" and _DOUBT.search(f"{joined} {piece}"):
                return []
            glue = "" if not last.note else " " if joined.strip()[:1] in "" else joined.rstrip() + " "
            moves[-1] = last._replace(note=last.note + glue + piece)
        else:
            early.append(piece)
    if moves and early:
        if moves[0].status == "done" and _DOUBT.search(" ".join(early)):
            return []
        moves[0] = moves[0]._replace(note=". ".join([*early, *filter(None, [moves[0].note])]))
    as_said = lambda note: re.sub(rf"(\d+){_NAMED}", lambda m: spoken[m[1]], note)
    return [move._replace(note=as_said(move.note[:1].upper() + move.note[1:]), programs=named) for move in moves]

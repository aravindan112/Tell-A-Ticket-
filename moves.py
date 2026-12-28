"""What someone said about how far tickets are: "15 is done, 16 is blocked, the board is missing". Plain rules and no model:
whatever isn't clearly about the status of a ticket is left alone, so it can still be a comment or a new ticket."""

import re
from collections.abc import Iterable
from typing import NamedTuple

from ticket import _plain, _spellings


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

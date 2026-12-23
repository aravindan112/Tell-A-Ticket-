# Voice note to ticket: design and plan

Status: approach A approved 22 Dec 2026. Roles, spoken edits of sent tickets, comments, files and the full dashboard added 23 Dec 2026.

## Goal

A team lead sends the Telegram bot an English voice note and gets back a professional ticket with nothing lost, then confirms it.

## In scope

- One-to-one chat with the bot, registered people only.
- Voice note → transcript → ticket (title, program, owner if named, priority P1–P3, due date, details, time raised).
- Confirm, Edit and Cancel. Edit is a typed or spoken correction.
- If priority or due date was not spoken, the bot asks. It never guesses.
- The confirmed ticket and its transcript are saved on the PC.
- Two roles. Admins raise tickets and see everything; employees see only tickets they raised or own. Checked on every request.
- Comments and files on a ticket, from Telegram or the dashboard, passed to the other person.

## Not in scope yet

Suggesting an owner from skills and workload, the 9 AM and 5 PM messages, and the Ubuntu/Docker/PostgreSQL setup from the guide.

## Privacy

- Transcription and ticket writing run on this PC only.
- Audio is held in memory while it is transcribed and is never written to disk.
- After Confirm the bot deletes the voice note from the chat. Copies on Telegram's own servers are outside our control.

## How messages survive a bad connection

Every tap is saved before anything is sent. Messages to other people wait in the `outbox` table and are retried every 3 seconds until Telegram accepts them.

## Approaches considered

| Approach | Trade-off |
|---|---|
| **A. Transcribe, write, then check (chosen)** | Two models, but the ticket can be checked against the transcript |
| B. Transcribe only | Loses the least, but reads like speech |
| C. One model from audio to ticket | Fewer parts, but no transcript to check against |

## How "nothing lost" is enforced

1. The transcript is shown to the lead and saved with the ticket.
2. Names and terms are respelled from the people list and `vocab.txt`, and every respelling is shown to the lead.
3. Code, not AI, works out dates and priority. The model is wrong too often ("next Wednesday" became today).
4. Code, not AI, compares transcript and ticket. It flags any number, pin, board name, known term, weekday or "not" that was heard but is missing, and any number, term or sentence in the ticket that was never said.
5. Nothing is final until the lead taps Confirm.

A misheard word looks the same in both texts, so only the lead can catch it.

## Files

| File | Job |
|---|---|
| `ticket.py` | Transcribe, write the ticket, check it. No Telegram code |
| `store.py` | People and tickets in SQLite |
| `web.py` | Dashboard server: sign-in, permissions, data |
| `templates/app.html`, `static/` | Dashboard page, no build step |
| `bot.py` | Telegram messages and buttons |
| `people.csv`, `vocab.txt`, `vocab.private.txt` | The team; general terms; board names and confidential terms, never committed |
| `test_*.py` | Tests, no models or network needed |

## Steps

- [x] Check function and ticket layout, tests first
- [x] Transcription and ticket writing, tried on generated speech
- [x] Bot flow: draft, edit, confirm, cancel, unregistered user
- [x] Private ping to the owner with Start, Blocked and Done; join links
- [x] Dashboard: board, list, workload, calendar, team, comments and files
- [x] Names, terms and spoken edits checked with the real models on generated Indian-English speech
- [ ] Spoken edit, reply and progress buttons on two real phones (needs the owner)

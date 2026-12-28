# Tel-a-Ticket

Say a task into Telegram. A properly written ticket comes back, you check it, and one tap sends it to the person who will do it. A live dashboard shows who is working on what, on a phone or a computer.

Speech recognition and ticket writing run on your own PC. No cloud AI service is used.

![The overview in dark mode: a radar with every open ticket, five totals, what to do next, and each person's workload](docs/images/overview.png)

## What was built

- **A Telegram bot** that turns a voice note into a ticket with an owner, a priority, a due date and a program. It also takes corrections, progress, subtickets, comments, photos and files.
- **A live dashboard** with seven pages. A change made in Telegram shows up there within seconds, and the other way round.
- **Checks in ordinary code** around the AI model, so nothing is added to what you said and nothing gets lost unnoticed.
- **Three levels of access**: admin, project manager and engineer, each with its own start page.
- **A daily rhythm**: what to do first in the morning, "how far are these?" in the evening, and a recap for those who lead.

## From voice note to ticket

You say:

> "Meera, on the ORION board J3 pin 14 is not giving any output at 3.3 volts. Please check it and update the self-test script by Thursday, high priority."

The bot answers with one message:

```
Ticket ORION-12: Check J3 pin 14 and update self-test script
Meera · 🟠 P1 High · due Thu 24 Dec

J3 pin 14 on the ORION board is not giving any output at 3.3 V.
Find the cause, then update the self-test script.

Meera has 2 open tickets right now.
What I heard: (tap to open)

[Send to Meera]
[Edit]  [Cancel]
```

Tap **Send** and Meera gets it privately, with four buttons: **To do**, **In progress**, **Blocked** and **Done**. To change something first, tap **Edit** and say it: "pin 40, not 14", or "give it to Ravi".

```mermaid
flowchart LR
    V[Voice note] --> W[Whisper<br>speech to text]
    W --> N[Fix names<br>and terms]
    N --> Q[Qwen3 8B<br>writes the ticket]
    Q --> C[Code sets dates and priority,<br>flags what was lost or added]
    C --> S{You check<br>and send}
    S --> O[Owner's Telegram]
    S --> D[Dashboard]
    O & D ~~~ room[" "]
    style room fill:none,stroke:none
```

- **It hears technical speech.** It knows about 170 electronics terms and your team's names, and learns new ones from a text file. Names are matched by sound, so "Laxmi" finds Lakshmi. If a name fits two people, it asks which one.
- **It never adds anything.** Every value and every word in the ticket has to be in what you said; only small grammar words may be added. If the AI model changes or invents something, ordinary code puts your own words back. Without a priority (P0 to P3) or a clear due date, the field stays empty and the bot asks.
- **It checks itself.** Code, not the AI model, works out dates and priorities and compares the ticket with what you said. A number, name or "not" that got lost is flagged with ⚠️ before you send.
- **It says what is wrong.** If a voice note has no sound, is too short or is mostly noise, the bot tells you which.

## The dashboard

### The radar

Every open ticket with a due date is a blip on the radar. The centre is today and the rim is two weeks away or more, so whatever drifts to the middle needs attention. In the standard colours red is late and amber is blocked; a bigger blip is critical (P0). The sweep lights up each one as it passes. Point at a blip to read what it is and click it to open the ticket.

The bars under the numbers work the same way: one cell for each ticket, not a percentage.

### The pages

| Page | What it shows |
|---|---|
| **Overview** | The radar, five totals, what to do next, workload, programs, and eight weeks of raised and finished tickets |
| **Board** | A column for each status. Drag a card to move it; moving it to **Blocked** asks what you are waiting for |
| **All tickets** | A list to search and filter, with an export for Excel |
| **Finished** | Everything that was ever finished, by program, with who did it and how long it took |
| **Workload** | What each person has open, late, blocked and finished in the last 30 days, and who is free now |
| **Calendar** | What is due on which day |
| **Team** | Join requests, levels, names and nicknames. Admins only |

`Ctrl K` finds any ticket, person, program or page. `C` starts a new ticket. A bell collects what you haven't seen yet.

| Board | A ticket with its subtickets and messages |
|---|---|
| ![Board with one column for each status](docs/images/board.png) | ![A ticket with status buttons, subtickets, details and messages](docs/images/ticket.png) |
| **Workload** | **Calendar** |
| ![A table with each person's open, overdue, blocked and finished tickets](docs/images/workload.png) | ![A month with the tickets due on each day](docs/images/calendar.png) |

### A start page for each level

Admins see what needs a decision (the picture at the top), project managers how far their requests are, and engineers what to do first.

| Project manager | Engineer |
|---|---|
| ![A project manager's own requests by program, with the next seven days](docs/images/manager.png) | ![An engineer's three tickets in the order to do them](docs/images/engineer.png) |

### Light, dark and four colours

Everyone picks their own look, and it stays on that device. Dark mode is black in every colour; the colour is only on what moves or can be pressed.

| The overview in light mode | Radar, Trace, Waterfall and Ice |
|---|---|
| ![The overview in light mode](docs/images/overview-light.png) | ![The same page in green, yellow, blue and cyan](docs/images/colours.png) |

On a phone the pages sit under your thumb:

![The start page on a phone for an admin, a project manager and an engineer](docs/images/phone.png)

## In Telegram

- **Say how far you are.** "12 is done, 14 is blocked because the board is missing" moves both tickets, by voice or by text. If it could mean two tickets, or the sound was poor, the bot asks and changes nothing. "Almost done" or "is 12 done?" moves nothing either.
- **One message per ticket.** However much happens to a ticket, it stays one message in your chat. When there is news, that message moves to the bottom and your phone rings; the old copy goes away.
- **Everyone stays informed.** A comment reaches the person who raised the ticket, its owner, and anyone else who joined the conversation.
- **Bad connections don't matter.** Every tap is saved before anything is sent, and unsent messages are retried until they arrive.

### The day

The bot writes by itself three times on a working day, and only to people it has something to tell. Times are Indian time. It also reminds you of a ticket you forgot to send.

| When | Who | What |
|---|---|---|
| 09:00 | Everyone with open tickets | The five to do first with their buttons, then the titles of ten more |
| 17:00 | Engineers with anything open that isn't blocked. Admins only for what is started or due | "How far are these?" with **Still on it**, **Blocked** and **Done** for each. Tap, or answer by voice. Not asked if they already said something that day |
| 18:00 | Admins and project managers | A recap: finished, blocked, late, started, without an owner, and without news for two days. To know more, ask in the ticket's messages on the dashboard; the engineer gets it in Telegram |
| 30 minutes later, and at 17:00 | Whoever wrote a ticket and didn't send it | The same ticket again, with its buttons. It stops after the next working day |

The order is: late, due today, P0, blocked, in progress, new, and the rest by priority and due date. A main ticket that waits for its parts is left out. So a new ticket is in the list from the first day, and nobody is reminded of all their tickets at once.

![The messages an admin, a project manager and an engineer get](docs/images/telegram.png)

`/today` and `/recap` give the same at any time. An admin sees and changes the times with `/reminders`:

```
/reminders morning 9:30
/reminders evening off
/reminders days mon-sat
/reminders holiday 26 Jan
```

## Who can do what

| | Sees | Raises tickets | Gives them to |
|---|---|---|---|
| **Admin** | Everything, and manages the team | Yes, and splits them into subtickets | Anyone |
| **Project manager** | Their own requests first; everything else to read only | Yes, main tickets | An admin |
| **Engineer** | Their own tickets | Only for work somebody gave them directly | Themselves |

Only the person who does a ticket, or an admin, can start, block or finish it. Whoever raised it can change or cancel it, or put a finished one back. An engineer's own ticket is out of their hands once an admin gives it to someone else. The people on a ticket, and admins, can comment on it and add files. Project managers switch between **My requests** and **Everyone's**, where their own are marked. Only admins see the Team page and can change anyone's level. There, an admin also chooses who gets the project managers' tickets. If a project manager names someone in a voice note, that name goes along as a suggestion.

These rules are checked on the server for every request, and a test tries every page of the server as each level and as a stranger.

### Finished work

A finished ticket stays on the board for 7 days. After that it is on the **Finished** page only, with everything else that was ever finished: by program, who did it, when, and how long it took from raised to finished. You can search it and export it for Excel. A program leaves the start page when all its tickets are done and nothing new has come for 14 days. The dashboard loads the last 60 days, and older tickets when you open a list that needs them, so it stays quick after years. Nothing is deleted: put a finished ticket back to **To do** and it is on the board again, and so is its program.

![Finished tickets by program, with who did each one, when, and how long it took](docs/images/finished.png)

### Subtickets

An admin can split a ticket: open it on the dashboard and use **Add** under Subtickets. To the engineer it is an ordinary ticket. The main ticket shows how many parts are done and whether one is blocked, and whoever handles it hears about each finished part and what is left. It can be marked done only after all of them; until then its message in Telegram has no **Done** button, and its owner gets one when the last part is finished. Cancelled parts don't count, and reopening a part reopens the main ticket. The board shows main tickets, and a part only while it is blocked; open a main ticket to see all its parts.

## Only work

Every ticket, change, comment, reason, name and file is checked before anyone else can see it, in Telegram and on the dashboard:

- Sexual or insulting text is refused, by a word list (`blocked.txt`) and by the writing model, which also knows other languages. A new ticket that is clearly private is refused too.
- A long text is checked piece by piece, so an insult can't hide between ordinary sentences.
- Pictures are looked at by a small model on this PC. Nudity is refused, and so is a picture it can't read.
- Videos, moving pictures, sound files, programs and web pages can't be attached, and nobody can fill the disk: 300 MB a day for each person.
- Nobody can send the bot more than 40 messages or taps a minute.
- If the writing model isn't answering, nothing new is let through. It asks you to try again in a minute.

No filter catches everything. It doesn't look inside PDF, Office or zip files, and an insult in a language written in English letters can get through. An admin can cancel a ticket, and each entry shows who wrote it.

## How it is made

About 5,000 lines of Python and 1,400 of plain JavaScript, with no build step and no web framework in the browser. Tickets live in one SQLite file. The dashboard page keeps one request open that the server answers as soon as something changes, so it never has to be reloaded.

| File | Job |
|---|---|
| `ticket.py` | Speech to text, ticket writing and all the checks |
| `bot.py` | Telegram messages and buttons |
| `moves.py` | Understands "12 is done", with plain rules and no AI |
| `daily.py` | The morning list, the evening question and the recap |
| `guard.py`, `blocked.txt` | What may not get onto the board |
| `store.py` | People, tickets, history, permissions and unsent messages in SQLite |
| `web.py` | Dashboard server: sign-in, live updates |
| `static/`, `templates/` | Dashboard page in plain JavaScript and CSS, no build step |
| `vocab.txt` | Technical terms it should spell correctly |

The reasons behind the design are in [docs/2026-12-22-voice-to-ticket.md](docs/2026-12-22-voice-to-ticket.md).

## Set it up

You need a Windows PC that stays on, with an NVIDIA graphics card. It was built on an RTX 3060 with 12 GB; the two models together use about 9 GB.

1. Install [uv](https://docs.astral.sh/uv/) and [Ollama](https://ollama.com/download), then fetch the writing model:
   ```
   ollama pull qwen3:8b
   ```
2. In Telegram, open **@BotFather**, send `/newbot` and follow the questions. It gives you a token. Then send `/setjoingroups`, choose your bot and tap **Disable**.
3. Copy `.env.example` to `.env` and paste the token after `TELEGRAM_BOT_TOKEN=`. Never share this file.
4. Copy `people.example.csv` to `people.csv` and list your team. Give at least one person, yourself, the role `admin`. A project manager has the role `manager`. Leave it empty for an engineer.
5. Start it:
   ```
   uv run bot.py
   ```
   The first start downloads the speech model, about 3 GB, and the picture checker, 88 MB, with the first picture. Then it prints a personal link for each person. Open yours and press **Start**.
6. If Windows asks whether Python may use the network, allow it. Otherwise phones can't open the dashboard.

### Keep it running

`powershell -ExecutionPolicy Bypass -File autostart.ps1` makes Windows start the bot when you sign in, with no window, and start it again within a minute if it ever stops or hangs. Run it again to restart the bot, or add `-Off` to stop it for good.

The PC must stay on and signed in; locking the screen is fine. After a restart or a power cut, someone has to sign in to Windows once. Messages sent while it was off are picked up when it starts, for up to 24 hours. Problems and join links are written to `bot.log`.

## Use it

**Raise a ticket.** Send the bot a voice note about one task. Say who should do it, what to do, how urgent it is and when it's due. Always read the numbers before you send: if "14" was heard as "40", both texts say 40 and no warning appears.

**Change a ticket after sending.** Tap **Edit** under the bot's message and say or type the change. Or open it on the dashboard, where the owner, priority and date can be changed with one tap. The owner is told what changed.

**Ticket numbers.** A ticket is called by its program and its own number, such as ORION-12, or #12 without a program. There is only one 12, so the number alone is enough when you speak. If the program is corrected later, ORION changes and 12 stays.

**Divide a ticket.** An admin taps **Edit** under it and says who does what: "Meera tests the FIFO at 250 MHz, Rohith writes the UART driver, that one is critical." The bot answers with one numbered list of subtickets, each with its engineer and how much they have open. Correct it by number ("the second one is for Ravi"), then send them all with one tap. They get the main ticket's priority unless you say another, and nobody hears of them before that tap. Each engineer gets an ordinary ticket. In a new note, say "subtickets" and the main ticket and its subtickets are made together. A line that fits no subticket is shown with ⚠️, not dropped.

**Work that came without a ticket.** An engineer who is told directly to do something says or types "new ticket, Ravi asked me to check the clock", or taps **New ticket** on the dashboard. It goes on their own list and nobody is messaged. Admins and project managers see it marked **Self-added**, can filter for these, and it is in the admins' recap.

**Do a ticket.** Tap how far it is under the ticket, or say it: "12 is done" or "ORION 12 is done", or reply to the ticket with "this is done". For **Blocked** the bot asks what you are waiting for. To ask something, reply to the message by text, voice, photo or file.

**Open the dashboard.** Send `/dashboard` to the bot. The link is yours only and works for 10 minutes; that phone or computer then stays signed in for 30 days. **Sign out** ends your sign-in on all your devices.

**Add people.** Send everyone the same link, the one at the top of the Team page. They open it and press **Start**, and an admin approves them there. **Approve all as engineers** lets a crowd in at once; whoever is on the list as an admin or project manager, or has tickets waiting already, is approved one by one, because anybody can call themselves anything in Telegram. Everyone is known by their own Telegram account number, not by the link, so sharing one link causes no mix-ups. They keep their Telegram name until you change it, so write each name on the Team page the way you say it out loud; voice notes are matched to it. The admins get one message, not one per person. If someone is on the list already, the page suggests who it is. To prepare a whole team, add lines to `people.csv`. After that, change people on the Team page, because edits to existing lines in the file are ignored.

**Set someone's level.** On the Team page, choose it next to their name. It works at once, and you can change it back the same way.

**Someone lost their phone.** Open that person on the Team page and tap **Disconnect phone**. The old phone and browser stop working at once.

**Teach it words.** Add parts and terms to `vocab.txt`. Put board names, customers and anything confidential in a file named `vocab.private.txt`, written the same way; git ignores it. Put nicknames under **Also called** on the Team page.

## Open it from anywhere

By default the dashboard works on your office network only. To open it from home or on the road, put a tunnel with HTTPS in front of it. The PC then connects outwards to the tunnel, and no port of your router is opened. The code for this is there and has automated tests, but it has not been in daily use yet. With [Tailscale Funnel](https://tailscale.com/kb/1223/funnel):

1. Install Tailscale on this PC and sign in. Its free plan is for personal use; a company needs a paid one. Give the PC a neutral name first, because the address becomes public.
2. Run `tailscale set --unattended=true`, so it keeps working while nobody is signed in to Windows, and `tailscale funnel --bg 8000`. It prints an address that starts with `https://`.
3. Put that address into `.env` as `DASHBOARD_URL=`, and run `autostart.ps1` again.

The bot then gets a **Dashboard** button next to the message box. It opens the dashboard inside Telegram, signed in, with no link and no password. Colleagues install nothing. The ticket numbers in the messages become links too, which open in the phone's browser. To have them open inside Telegram, set the bot's Main Mini App in @BotFather to the same address with `/telegram` at the end, and restart the bot.

To switch it off, run `tailscale funnel reset` and empty `DASHBOARD_URL`.

What a stranger who finds the address can see: a page that says to open the dashboard from Telegram. No name, no ticket, not even whether a page exists. There is no password to guess: sign-in links are signed by this PC and end after 10 minutes, and the button is signed by Telegram for that one person.

## Settings in `.env`

| Name | For |
|---|---|
| `TELEGRAM_BOT_TOKEN` | Required. From @BotFather |
| `COMPANY` | Name shown on the dashboard |
| `ABOUT` | One line about your work, given to the writing model |
| `DASHBOARD_URL` | The dashboard's address, if the bot prints the wrong one. With an `https://` address the server accepts connections only from this PC, for use behind a tunnel or proxy |
| `WHISPER_MODEL`, `LLM_MODEL` | Other models, for example smaller ones for a smaller card |

## Privacy and safety

- Voice notes are transcribed in memory and never written to disk. When a ticket is sent, the bot deletes the voice note from the chat.
- Voice notes, messages and ticket text do pass through Telegram's servers. Bot chats are not end-to-end encrypted.
- By default the dashboard is plain HTTP for a trusted office network. Never forward its port in your router; use a tunnel as in [Open it from anywhere](#open-it-from-anywhere).
- One person can't slow it down for the others: changes, uploads and open pages are limited for each of them.
- `.env` and `.secret` hold the bot's token and the key behind sign-ins. Anyone who has them can act as the bot or sign in as anyone.
- `tickets.db` holds everything, and `files/` holds attachments. `backups/` keeps a daily copy of the database for 14 days on the same disk, without the attachments, so copy both somewhere else regularly.

All of these files are in `.gitignore`.

## Limits

- Voice notes have to be in English, and times are Indian time (`IST` in `ticket.py`).
- A misheard word looks the same in the text and in the ticket, so only the person who said it can catch it. Read before you send.
- The dashboard was tested in Chrome on a computer and at phone sizes. In Safari and Firefox it is meant to look slightly simpler; neither has been tested, and neither has an iPhone.
- It runs on one PC. If that PC is off, so are the bot and the dashboard.

## Tests

```
uv run pytest -q
```

704 tests. They need no graphics card, models or Telegram account.

The pictures show made-up people and tickets. The fonts are Red Hat Display, Text and Mono, under the [SIL Open Font License](static/font-license.txt).

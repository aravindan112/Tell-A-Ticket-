# Tel-a-Ticket

Say a task into Telegram. Get back a properly written ticket, check it, and send it to the person who will do it. A live dashboard shows who is working on what, on a phone or a computer.

Speech recognition and ticket writing run on your own PC. No cloud AI service is used.

![Dashboard overview with open, blocked and overdue tickets, and each person's workload](docs/images/overview.png)

## An example

You send a voice note:

> "Meera, on the ORION board J3 pin 14 is not giving any output at 3.3 volts. Please check it and update the self-test script by Thursday, high priority."

The bot answers with one message:

```
Ticket #12: Check J3 pin 14 and update self-test script
Meera · P1 · due Thu 24 Dec · ORION

J3 pin 14 on the ORION board is not giving any output at 3.3 V.
Find the cause, then update the self-test script.

Meera has 2 open tickets right now.
What I heard: (tap to open)

[Send to Meera]  [Edit]  [Reassign]  [Cancel]
```

Tap **Send** and Meera gets it privately, with **Start**, **Blocked** and **Done** buttons. To change something first, tap **Edit** and say it: "pin 40, not 14".

## What it does

- **Hears technical speech.** It knows about 170 electronics terms and your team's names, and learns new ones from a text file. Names are matched by sound, so "Laxmi" finds Lakshmi.
- **Never adds anything.** Every value and every word in the ticket has to be in what you said; only small grammar words may be added. If the AI model changes or invents something, ordinary code puts your own words back. If you didn't say a priority (P0 to P3) or a clear due date, it stays empty and the bot asks. If a name fits two people, it asks which one.
- **Checks itself.** Ordinary code, not the AI model, works out dates and priorities and compares the ticket with what you said. A number, name or "not" that got lost is flagged with ⚠️ before you send.
- **Keeps the chat short.** Each ticket is one message in your chat, however much happens to it. When there is news, that message moves to the bottom and your phone rings; the old copy goes away.
- **Keeps everyone informed.** Status changes, comments, photos and files travel between Telegram and the dashboard within seconds. A comment reaches the person who raised the ticket, its owner, and anyone else who joined the conversation. The dashboard has a bell with what you haven't seen yet.
- **Survives bad connections.** Every tap is saved before anything is sent, and unsent messages are retried until they arrive.

| Board | Ticket and discussion |
|---|---|
| ![Board with cards in five columns, dark theme](docs/images/board.png) | ![One ticket with status buttons, details and a chat](docs/images/ticket.png) |

![The dashboard on a phone: overview, board and ticket list](docs/images/phone.png)

## Who can do what

| | Sees | Raises tickets | Gives them to |
|---|---|---|---|
| **Department head**, **Admin** | Everything, and manages the team | Yes | Anyone |
| **Project manager** | The tickets they raised and how far they are | Yes | The department head only |
| **Team lead** | Their own tickets and their team's | Subtickets of their own tickets | People who report to them |
| **Engineer** | Their own tickets | No | Nobody |

Everyone can start, block and finish their own tickets, and comment on and add files to any ticket they see. If a project manager names someone in a voice note, the ticket still goes to the department head, with that name as a suggestion. An admin differs from a department head in one way: project managers' tickets don't go to them.

These rules are checked on the server for every request.

### Subtickets

A team lead can split a ticket: tap **Split** in Telegram and say one part and who should do it, or use **Add** on the dashboard. To the engineer it is an ordinary ticket. The main ticket shows how many parts are done and whether one is blocked. It can be marked done only after all of them, and its owner gets a message with a **Done** button when the last one is finished. Cancelled parts don't count, and reopening a part reopens the main ticket. The board shows main tickets only; open one to see its parts.

## How it works

```mermaid
flowchart LR
    V[Voice note] --> W[Whisper<br>speech to text]
    W --> N[Fix names<br>and terms]
    N --> Q[Qwen3 8B<br>writes the ticket]
    Q --> C[Code sets dates and priority,<br>flags what was lost or added]
    C --> S{You check<br>and send}
    S --> O[Owner's Telegram]
    S --> D[Dashboard]
```

| File | Job |
|---|---|
| `ticket.py` | Speech to text, ticket writing and all the checks |
| `bot.py` | Telegram messages and buttons |
| `store.py` | People, tickets, history and unsent messages in SQLite |
| `web.py` | Dashboard server: sign-in, permissions, live updates |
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
4. Copy `people.example.csv` to `people.csv` and list your team. Give at least one person, yourself, the role `admin`. The other roles are `head`, `manager` and `lead`; leave it empty for an engineer.
5. Start it:
   ```
   uv run bot.py
   ```
   The first start downloads the speech model, about 3 GB. Then it prints a personal link for each person. Open yours and press **Start**.
6. If Windows asks whether Python may use the network, allow it. Otherwise phones can't open the dashboard.

### Keep it running

`powershell -ExecutionPolicy Bypass -File autostart.ps1` makes Windows start the bot when you sign in, with no window, and start it again within a minute if it ever stops. Run it again to restart the bot, or add `-Off` to stop it for good.

The PC must stay on and signed in; locking the screen is fine. After a restart or a power cut, someone has to sign in to Windows once. Messages sent while it was off are picked up when it starts, for up to 24 hours. Problems and join links are written to `bot.log`.

## Use it

**Raise a ticket.** Send the bot a voice note about one task. Say who should do it, what to do, how urgent it is and when it's due. Always read the numbers before you send: if "14" was heard as "40", both texts say 40 and no warning appears.

**Change a ticket after sending.** Tap **Edit** under the bot's message and say or type the change, or use the dashboard. The owner is told what changed.

**Do a ticket.** Tap **Start**, **Blocked** or **Done** under it. To ask something, reply to the message by text, voice, photo or file.

**Open the dashboard.** Send `/dashboard` to the bot. The link is yours only and works for 10 minutes; that phone or computer then stays signed in for 30 days. **Sign out** ends your sign-in on all your devices.

**Add people.** They open the bot and press **Start**, and an admin approves them on the Team page. Or an admin adds them there and sends them their one-time link. For many at once, add lines to `people.csv`. After that, change people on the Team page, because edits to existing lines in the file are ignored.

**Set someone's role.** On the Team page, choose their role. It works at once, and you can change it back the same way. For a team lead, open each person in their team, tap **Edit** and choose the lead under **Reports to**.

**Someone lost their phone.** Open that person on the Team page and tap **Disconnect phone**. The old phone and browser stop working at once.

**Teach it words.** Add parts and terms to `vocab.txt`. Put board names, customers and anything confidential in a file named `vocab.private.txt`, written the same way; git ignores it. Put nicknames under **Also called** on the Team page.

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
- By default the dashboard is plain HTTP for a trusted office network. Don't open its port to the internet; put it behind HTTPS.
- `.env` and `.secret` hold the bot's token and the key behind sign-ins. Anyone who has them can act as the bot or sign in as anyone.
- `tickets.db` holds everything, and `files/` holds attachments. `backups/` keeps a daily copy of the database for 14 days on the same disk, without the attachments, so copy both somewhere else regularly.

All of these files are in `.gitignore`.

## Tests

```
uv run pytest -q
```

They need no graphics card, models or Telegram account.

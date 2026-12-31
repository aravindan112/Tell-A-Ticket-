# Tel-a-Ticket

Tel-a-Ticket turns a voice note into a work ticket. A team lead says a task into Telegram, gets a written ticket back, and sends it to the right person with one tap. A live dashboard shows who is working on what.

Speech recognition and ticket writing run on the team's own PC. No cloud AI is used.

![The overview: a radar with every open ticket, five totals, what to do next, and each person's workload](docs/images/overview.png)

## How it works

![A voice note goes through Whisper, name and term matching, Qwen3 8B and a check in code. The sender checks and sends it, and it reaches the owner's Telegram and the dashboard, which stay in step](docs/images/flow.svg)

1. **The lead says it.** "Meera, J3 pin 14 on the ORION board gives no output. Please check it by Thursday, high priority."
2. **The bot writes it.** The lead gets a finished ticket to check: title, owner, priority, due date and program. The bot adds nothing that wasn't said. It warns the lead if a number or name got lost, or if the due date is already over.
3. **The lead sends it.** Meera gets it in Telegram, and taps **In progress** or **Done**, or just says "12 is done".

## What it can do

- **Tickets by voice:** create, correct, divide into subtickets and update them.
- **Live dashboard:** board, workload, calendar, finished tickets and an Excel export, on a phone or a computer.
- **Radar:** every open ticket is a blip. The closer to the centre, the sooner it is due. Pointing at a ticket or a person in a list marks them on the radar.
- **Daily messages:** what to do first at 9:00, "how far are these?" at 17:00, and a recap at 18:00.
- **Messages and files** on each ticket, in Telegram and on the dashboard.
- **Work only:** insults and NSFW content are filtered out before anyone else sees them.

| Board | One ticket |
|---|---|
| ![Board with one column for each status](docs/images/board.png) | ![A ticket with status buttons, edit, delete, subtickets and messages](docs/images/ticket.png) |
| **Workload** | **Four colours, light or dark** |
| ![Each person's open, overdue, blocked and finished tickets, and who is away](docs/images/workload.png) | ![The overview in green, yellow, blue and cyan](docs/images/colours.png) |

![The start page on a phone for a super admin, an admin, a project manager and an engineer](docs/images/phone.png)

## Who can do what

| | Sees | Can give tickets to |
|---|---|---|
| **Super admin** | Everything, and manages the team | Anyone |
| **Admin** | Their own team's tickets first, and the whole board; changes only what they raised or were given | Their own team |
| **Project manager** | Only the tickets they raised, and how far they are | The admin they choose |
| **Engineer** | Only their own tickets | Themselves |

## Minimum requirements

One PC runs everything. The rest of the team only needs Telegram and a browser.

| | Minimum |
|---|---|
| **System** | Windows 10 (22H2) or Windows 11, 64-bit |
| **Graphics card** | NVIDIA with 10 GB of memory, driver 551.61 or newer. The two AI models use about 9 GB |
| **Memory** | 16 GB |
| **Free disk space** | 20 GB |
| **Software** | [uv](https://docs.astral.sh/uv/) and [Ollama](https://ollama.com/download) |

Voice notes don't work without an NVIDIA card.

## Setup

One person does this once, on that PC:

1. Get the writing model: `ollama pull qwen3:8b`
2. Make a bot with **@BotFather** in Telegram and copy its token.
3. Copy `.env.example` to `.env` and paste the token there.
4. Copy `people.example.csv` to `people.csv` and list the team, with at least one `super` (super admin).
5. Run `uv run bot.py`. It prints a personal link for each person, which connects them to the bot.

To keep it running after a restart, with a Telegram message if it ever stops: `powershell -ExecutionPolicy Bypass -File autostart.ps1`

## Good to know

- `.env`, `.secret`, `people.csv` and `tickets.db` are private. Git ignores them; never share them.
- Voice notes and messages pass through Telegram's servers.
- The dashboard is for a trusted office network. Don't open its port to the internet.
- Voice notes have to be in English, and times are Indian time.

Everything else is in the **[guide](docs/guide.md)**. Tests: `uv run pytest -q`. The pictures show made-up people and tickets.

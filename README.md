# Tel-a-Ticket

Say a task into Telegram, get a written ticket back, and send it with one tap. A live dashboard shows who is working on what.

Speech recognition and ticket writing run on your own PC. No cloud AI is used.

![The overview: a radar with every open ticket, five totals, what to do next, and each person's workload](docs/images/overview.png)

## How it works

![A voice note goes through Whisper, name and term matching, Qwen3 8B and a check in code. You check and send it, and it reaches the owner's Telegram and the dashboard, which stay in step](docs/images/flow.svg)

1. **Say it.** "Meera, J3 pin 14 on the ORION board gives no output. Please check it by Thursday, high priority."
2. **Check it.** The bot answers with a finished ticket: title, owner, priority, due date and program. It adds nothing you didn't say, and warns you if a number or name got lost.
3. **Send it.** Meera gets it in Telegram, and taps **In progress** or **Done**, or just says "12 is done".

## What it can do

- **Tickets by voice:** create, correct, divide into subtickets and update them.
- **Live dashboard:** board, workload, calendar, finished tickets and an Excel export, on a phone or a computer.
- **Radar:** every open ticket is a blip. The closer to the centre, the sooner it is due. Point at a ticket or a person in a list, and the radar marks where they are.
- **Daily messages:** what to do first at 9:00, "how far are these?" at 17:00, and a recap at 18:00.
- **Messages and files** on each ticket, in Telegram and on the dashboard.
- **Work only:** Any NSFW content will be filtered out and not show to anyone.

| Board | One ticket |
|---|---|
| ![Board with one column for each status](docs/images/board.png) | ![A ticket with status buttons, subtickets and messages](docs/images/ticket.png) |
| **Workload** | **Four colours, light or dark** |
| ![Each person's open, overdue, blocked and finished tickets](docs/images/workload.png) | ![The overview in green, yellow, blue and cyan](docs/images/colours.png) |

![The start page on a phone for an admin, a project manager and an engineer](docs/images/phone.png)

## Who can do what

| | Sees | Can give tickets to |
|---|---|---|
| **Admin** | Everything, and manages the team | Anyone |
| **Project manager** | Everything, but changes only their own requests | An admin |
| **Engineer** | Only their own tickets | Themselves |

## Start it

You need a Windows PC with an NVIDIA graphics card (built on an RTX 3060, 12 GB), [uv](https://docs.astral.sh/uv/) and [Ollama](https://ollama.com/download).

1. Get the writing model: `ollama pull qwen3:8b`
2. Make a bot with **@BotFather** in Telegram and copy its token.
3. Copy `.env.example` to `.env` and paste the token there.
4. Copy `people.example.csv` to `people.csv` and add your team, yourself as `admin`.
5. Run `uv run bot.py` and open the link it prints for you.

To keep it running after a restart: `powershell -ExecutionPolicy Bypass -File autostart.ps1`

## Good to know

- `.env`, `.secret`, `people.csv` and `tickets.db` are private. Git ignores them; never share them.
- Voice notes and messages pass through Telegram's servers.
- The dashboard is for a trusted office network. Don't open its port to the internet.
- Voice notes have to be in English, and times are Indian time.

Everything else is in the **[guide](docs/guide.md)**. Tests: `uv run pytest -q`. The pictures show made-up people and tickets.

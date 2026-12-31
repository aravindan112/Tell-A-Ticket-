# Guide

The details behind the [README](../README.md).

## Use it

**Raise a ticket.** Send the bot a voice note about one task. Say who should do it, what to do, how urgent it is and when it's due. Always read the numbers before you send: if "14" was heard as "40", both texts say 40 and no warning appears.

**Due dates.** A day that is already over can't be a due date. If you say "by 20 December" on the 28th, the bot tells you and asks for a new day, and the dashboard refuses it. For a day next year, say the year too. “By 5th”, “due 31st”, “by January first” and “by 13/1” are read after “by”, “before” or “due”. “By 5/1” can mean 5 January or 1 May, so the bot sets no date and asks for the month in words. A ticket that is late already can still be changed and finished.

**Add what was missing.** No button is needed. Say it in the next message, with the number the bot wrote: "ATLAS-19, high priority, by Friday". The same ticket is updated and no new one is made. While a ticket is not sent yet, the details alone are enough. If the bot can't tell whether something is an addition or new work, it asks with two buttons.

**Change a ticket after sending.** Say its number and the change, then tap **Save changes**. **Edit** under the bot's message works too. Or open it on the dashboard, where the owner, priority and date can be changed with one tap. The owner is told what changed.

**Ticket numbers.** A ticket is called by its program and its own number, such as ORION-12, or #12 without a program. There is only one 12, so the number alone is enough when you speak. If the program is corrected later, ORION changes and 12 stays.

**Add a subticket.** An admin says it with the main ticket's number: "Create a subticket for ticket 18, Meera has to update the manual, P1". Without a number the bot asks which ticket it belongs to. Everything said after "create a subticket" is about the subticket; the main ticket changes only if they say "the main ticket". If the work is missing, the bot asks for it before anything is sent.

**Programs.** The bot knows every program that a sent ticket has had, in any spelling. If it hears one that it doesn't know, or none, it shows the three likeliest as buttons. One tap puts it right, and the bot remembers what it had misheard. A new program needs no setup: send the ticket and it is known. An admin can also add one before it has a ticket, or change a name: **Overview**, **Programs**, **Add or rename**. All tickets of that program then have the new name in their numbers, the message in Telegram changes silently, and whoever still says the old name means the new one. If the new name is another program's, the dashboard asks a super admin before it makes them one; only a super admin can do that.

**Divide a ticket.** An admin taps **Edit** under it and says who does what: "Meera tests the FIFO at 250 MHz, Rohith writes the UART driver, that one is critical." The bot answers with one numbered list of subtickets, each with its engineer and how much they have open. Correct it by its line ("the second one is for Ravi"), or say "the main ticket is critical", then send them all with one tap. They get the main ticket's priority unless you say another, and nobody hears of them before that tap. Each engineer gets an ordinary ticket. In a new note, say "subtickets" and the main ticket and its subtickets are made together. A line that fits no subticket is shown with ⚠️, not dropped.

**Work that came without a ticket.** An engineer who is told directly to do something says or types "new ticket, Ravi asked me to check the clock", or taps **New ticket** on the dashboard. It goes on their own list and nobody is messaged. Admins see it marked **Self-added**, can filter for these, and it is in their recap.

**Ask how it is doing.** “status of ATLAS-19”, “any update on ATLAS-19?” or “how is ticket 19 going?” shows the ticket's card. “How are my requests doing?” gives what `/recap` gives, or `/today` for an engineer. A reply to a ticket's message is still a comment.

**Do a ticket.** Tap how far it is under the ticket, or say it: "12 is done" or "ORION 12 is done", or reply to the ticket with "this is done". For **Blocked** the bot asks what you are waiting for. From the next working day on, the recap, the morning list and the dashboard also say for how many working days a ticket has been blocked, counted from when it was moved there. To ask something, reply to the message by text, voice, photo or file. A sentence without a number is not lost: the bot asks which ticket, and one tap adds your words to it as a message. If it says done, started or blocked and names one of your tickets by its title, as in "I finished the loopback test", the bot asks you to confirm with one tap. Nothing moves without it.

**Waiting for another ticket.** Put its number in the reason, such as "waiting for ORION-12", "#12" or "ticket 12". When that one is done, whoever waits gets their ticket again with its buttons: "ORION-12 is done. ORION-7 was waiting for it." If they may not see the finished ticket, their admin gets it instead, if the admin may see both. The status stays as it is until somebody taps.

**Delete a ticket.** For one that was sent by mistake or says the wrong thing. Say or type "delete ATLAS-19", or reply "delete it" to its message, and tap **Delete**. On the dashboard, open the ticket and tap the bin beside **Edit**. Whoever may change a ticket may delete it: a super admin any, an admin those they raised, were given or handed on, a project manager their own, and an engineer what they put on their own list. The bot always asks once, names the ticket, and tells everyone who was working on it. Its open subtickets go with it. **Undo** is there for eight seconds, and after that **Tickets** has a link to the deleted ones, where **Bring it back** returns the ticket with the subtickets that went with it. If only a detail is missing, change the ticket instead: say "ATLAS-19, it is for the second board". What is finished stays in the log; only a super admin can delete it.

**Open the dashboard.** Send `/dashboard` to the bot. The link is yours only and works once, within 10 minutes; that phone or computer then stays signed in for 30 days. Send `/dashboard` again for another device. **Sign out** ends your sign-in on all your devices.

**Add people.** Send everyone the same link, the one at the top of the Team page. They open it and press **Start**, and a super admin approves them there. **Approve all as engineers** lets a crowd in at once; whoever is on the list as an admin or project manager, or has tickets waiting already, is approved one by one, because anybody can call themselves anything in Telegram. Everyone is known by their own Telegram account number, not by the link, so sharing one link causes no mix-ups. They keep their Telegram name until you change it, so write each name on the Team page the way you say it out loud; voice notes are matched to it. The admins get one message, not one per person. If someone is on the list already, the page suggests who it is. To prepare a whole team, add lines to `people.csv`. After that, change people on the Team page, because edits to existing lines in the file are ignored.

**Set someone's level.** On the Team page, choose it next to their name. It works at once, and you can change it back the same way.

**Build the team tree.** Next to the level, choose who each person **reports to**. An admin then gives work to everyone below them and starts on that team's tickets. They change what they raised or were given to hand out, and can only look at the rest. A project manager's tickets go to whom they report to, unless they choose another admin. Under **Edit**, a super admin can also show an admin only their own team, or a project manager the whole board.

**Someone lost their phone.** Open that person on the Team page and tap **Disconnect phone**. The old phone and browser stop working at once.

**Teach it words.** Add parts and terms to `vocab.txt`. Put board names, customers and anything confidential in a file named `vocab.private.txt`, written the same way; git ignores it. Put nicknames under **Also called** on the Team page.

## The dashboard

| Page | What it shows |
|---|---|
| **Overview** | The radar, five totals, what to do next, workload, programs, and eight weeks of raised and finished tickets |
| **Board** | A column for each status. Drag a card to move it; moving it to **Blocked** asks what you are waiting for |
| **All tickets** | A list to search and filter, with an export for Excel |
| **Finished** | Everything that was ever finished, by program, with who did it and how long it took |
| **Workload** | What each person has open, late, blocked and finished in the last 30 days, and who is free now |
| **Calendar** | What is due on which day |
| **Team** | Join requests, levels, who reports to whom, names and nicknames. Super admins only |

`Ctrl K` finds any ticket, person, program or page. `C` starts a new ticket. A bell collects what you haven't seen yet; news of a message or a file opens the ticket at that message.

| Project manager | Engineer |
|---|---|
| ![A project manager's own requests by program, with the next seven days](images/manager.png) | ![An engineer's three tickets in the order to do them](images/engineer.png) |

![A month with the tickets due on each day](images/calendar.png)

![The overview in light mode](images/overview-light.png)

## The day

The bot writes by itself three times on a working day, and only to people it has something to tell. Times are Indian time. It also reminds you of a ticket you forgot to send.

| When | Who | What |
|---|---|---|
| 09:00 | Everyone with open tickets | The five to do first with their buttons, then the titles of ten more |
| 17:00 | Engineers with anything open that isn't blocked. Admins only for what is started or due | "How far are these?" with **Still on it**, **Blocked** and **Done** for each. Tap, or answer by voice. Not asked if they already said something that day |
| 18:00 | Super admins (everything), admins (their own team) and project managers (their own tickets) | A recap: finished, blocked, late, started, without an owner, without news for two days, and not started for two days. A project manager also gets a line for each other open request: who has it, how far it is and the parts done, ready to pass on. The last recap of the week also says how many were finished in it, and names them. To know more, ask in the ticket's messages on the dashboard; the engineer gets it in Telegram. A super admin's recap also says when there is no backup from yesterday or today, or the disk is nearly full |
| 30 minutes later, and at 17:00 | Whoever wrote a ticket and didn't send it | The same ticket again, with its buttons. It stops after the next working day. After that the morning message names it under **Not sent yet**, three at most, for a week or until you send or cancel it |
| 12 days later, between 9:00 and 18:00 | The same person | The ticket once more: since when nobody has it, for which program, and buttons to give it to someone, change it or delete it. Without an answer it is deleted after two more working days; days on leave don't count. A ticket that was sent is never deleted by itself, even if nobody has it |

The order is: late, due today, P0, blocked, in progress, new, and the rest by priority and due date. A main ticket that waits for its parts is left out. So a new ticket is in the list from the first day, and nobody is reminded of all their tickets at once.

![The messages a super admin, an admin, a project manager and an engineer get](images/telegram.png)

`/today` and `/recap` give the same at any time. An admin sees and changes the times with `/reminders`. They are the same for everyone, and the list says who changed them last and when:

```
/reminders morning 9:30
/reminders evening off
/reminders days mon-sat
/reminders holiday 26 Jan
```

**On leave.** Say or type, with nothing else in the message, “I'm on leave tomorrow”, “I'm away from 2 to 5 January” or “on leave till Friday”, or send `/away 2 Jan to 5 Jan`. An admin can say it for their own people and a super admin for anyone (“Ravi is on leave from Monday to Wednesday”), and that person is told once. The bot repeats the days with an **Undo** button, and asks when the last day isn't clear. “I'm back” or `/away off` ends it; otherwise it ends by itself after the last day. No reason is kept. While someone is away they get no morning and no evening message, everything else arrives without sound, and they come last wherever a person is chosen, marked “away till Mon 5 Jan”. You can still give them a ticket. A draft for them says they are away, also when the leave starts later and the ticket is due during it. The recap of an admin or super admin names who is away today. On the dashboard everybody sets their own under **My leave** in the menu with the colours, an admin or super admin sets it for their people with **Leave** on the Workload page, and Workload says “Away till 5 Jan” instead of Free.

## Who can do what

| | Sees | Raises tickets | Gives them to |
|---|---|---|---|
| **Super admin** | Everything, and manages the team | Yes, and splits them into subtickets | Anyone |
| **Admin** | Their own team's tickets first, and the whole board. Changes only what they raised or were given, with its subtickets | Yes, and splits them into subtickets | Their own team |
| **Project manager** | Their own tickets, with every subticket | Yes, main tickets | The admin they choose |
| **Engineer** | Their own tickets | Only for work somebody gave them directly | Themselves |

Only the person who does a ticket, or a super admin, can start, block or finish it. Whoever raised it or handed it out can change it, delete it, give it to someone else, or put a finished one back on To do, but not say how far the work is. An engineer's own ticket is out of their hands once an admin gives it to someone else, and once others work on subtickets of it, only an admin can delete it or change its program. The people on a ticket, their admin and super admins can comment on it and add files. What is written there also reaches the admin above whoever does the ticket, without sound if that admin neither raised it, handed it on nor wrote there. What an admin writes also reaches whoever had given them the ticket, even after they passed it on, so “this is for another team” gets to the person who can move it. When a super admin gives work straight to an engineer, their admin hears of it without sound. Super admins start with **Mine**, what they raised, do or passed on, and switch to **Everyone's** with one tap. Admins have **My team's** in between and start there. An admin can look at a ticket that somebody else gave to their engineer and write on it, but not change it. **To hand out** lists what still needs a person, with a menu that names whoever is free first. In that menu whoever is on leave comes last, project managers come after engineers and admins, and for a ticket with a program it also says how many tickets of that program each person has finished (“free, 4 done on ORION”), counting only tickets you can see. Admins can also add or rename programs. Only super admins see the Team page and change anyone's level. If a project manager names someone in a voice note, that name goes along as a suggestion.

These rules are checked on the server for every request, and a test tries every page of the server as each level and as a stranger.

## Finished work

A finished ticket stays on the board for 7 days. After that it is on the **Finished** page only, with everything else that was ever finished: by program, who did it, when, and how long it took from raised to finished. You can search it and export it for Excel. A program leaves the start page when all its tickets are done and nothing new has come for 14 days. The dashboard loads the last 60 days, and older tickets when you open a list that needs them, so it stays quick after years. Nothing is deleted: put a finished ticket back to **To do** and it is on the board again, and so is its program. On **Workload**, the number under **Finished in 30 days** opens everything that person has ever finished. A new ticket for the same work as one that is open or finished says so before it is sent, on the dashboard and in Telegram, with its number, who did it and when. It is a hint and stops nobody.

![Finished tickets by program, with who did each one, when, and how long it took](images/finished.png)

## What the bot refuses

- A due date that is over, or a subticket that is due after its main ticket.
- Finishing a main ticket while a subticket is open, or a ticket that nobody has.
- Giving a finished ticket to someone else, or changing a deleted one. Bring it back first.
- Changing a ticket that isn't yours, or two tickets in one message.
- A subticket under another subticket, under a closed ticket, or under a ticket of another program than the one named. An old **Send** button under a subticket sends nothing once the main ticket is finished, cancelled or no longer yours to divide.

It also points out a new ticket with the same title as an open one. When work in progress is given to someone else, it starts at **To do** for them.

## Subtickets

An admin can split a ticket: open it on the dashboard and use **Add** under Subtickets. To the engineer it is an ordinary ticket. The main ticket shows how many parts are done and whether one is blocked, and whoever handles it hears about each finished part and what is left. When the whole ticket is done, everyone who raised it, handed it on or is in charge of it gets one message. The admin of whoever finished it, if they had nothing else to do with it, gets theirs without sound. It can be marked done only after all of them. If an admin has it, it closes by itself when the last engineer finishes; if an engineer has it, they get a **Done** button at that moment. Cancelled parts don't count, and reopening a part reopens the main ticket. A subticket always has the program of its main ticket, and moves along if that changes. It can't be due after its main ticket. The board shows main tickets, and a part only while it is blocked; open a main ticket to see all its parts.

Titles, program names, people's names and teams are one line: a line break typed or sent into one becomes a space.

## Only work

Every ticket, change, comment, reason, name and file is checked before anyone else can see it, in Telegram and on the dashboard:

- Sexual or insulting text is refused, by a word list (`blocked.txt`) and by the writing model, which also knows other languages. A new ticket that is clearly private is refused too.
- A long text is checked piece by piece, so an insult can't hide between ordinary sentences.
- Pictures are looked at by a small model on this PC. Nudity is refused, and so is a picture it can't read.
- Videos, moving pictures, sound files, programs, scripts, shortcuts, Office files with macros and web pages can't be attached, and nobody can fill the disk: 300 MB a day for each person.
- Nobody can send the bot more than 40 messages or taps a minute.
- If the writing model isn't answering, nothing new is let through. It asks you to try again in a minute.

No filter catches everything. It doesn't look inside PDF, Office or zip files, and an insult in a language written in English letters can get through. An admin can delete a ticket, and each entry shows who wrote it.

## Set it up

You need a Windows PC that stays on and meets the [minimum requirements](../README.md#minimum-requirements). The two models together use about 9 GB of the graphics card.

1. Install [uv](https://docs.astral.sh/uv/) and [Ollama](https://ollama.com/download), then fetch the writing model:
   ```
   ollama pull qwen3:8b
   ```
2. In Telegram, open **@BotFather**, send `/newbot` and follow the questions. It gives you a token. Then send `/setjoingroups`, choose your bot and tap **Disable**.
3. Copy `.env.example` to `.env` and paste the token after `TELEGRAM_BOT_TOKEN=`. Never share this file.
4. Copy `people.example.csv` to `people.csv` and list your team. Give at least one person, yourself, the role `super`, for super admin. The others are `admin` and `manager`. Leave it empty for an engineer.
5. Start it:
   ```
   uv run bot.py
   ```
   The first start downloads the speech model, about 3 GB, and the picture checker, 88 MB, with the first picture. Then it prints a personal link for each person. Open yours and press **Start**.
6. If Windows asks whether Python may use the network, allow it. Otherwise phones can't open the dashboard.

## Keep it running

`powershell -ExecutionPolicy Bypass -File autostart.ps1` makes Windows start the bot when you sign in, with no window, and start it again within a minute if it ever stops or hangs. Run it again to restart the bot, or add `-Off` to stop it for good.

It also starts `alive.py` every three minutes. That looks whether the bot, the dashboard, Telegram, Ollama and the address outside the office answer, and sends a Telegram message when something has stopped, and another when it works again. It goes to the super admins, or only to the names in `ALERTS_TO=` in `.env`. While the PC is off nothing can be sent; the message with the times comes when it is back.

The PC must stay on and signed in; locking the screen is fine. After a restart or a power cut, someone has to sign in to Windows once. Messages sent while it was off are picked up when it starts, for up to 24 hours. A voice note, text or file that the bot was still working on when it stopped is answered after the start, as a reply to that message: it asks you to send it again, and nothing is done a second time by itself. After five such answers, one line covers the rest. Problems and join links are written to `bot.log`.

**Getting the data back from a backup.** For when `tickets.db` is damaged or something went badly wrong. Do this in the bot's folder:

1. Stop the bot: `powershell -ExecutionPolicy Bypass -File autostart.ps1 -Off`
2. Make a folder called `broken` and move `tickets.db`, `tickets.db-wal` and `tickets.db-shm` into it. The last two may not be there. None of the three may stay: an old `-wal` file beside a restored copy damages it.
3. Copy the newest `.db` file in `backups/` that isn't empty into the bot's folder, and rename the copy to `tickets.db`.
4. Start the bot: `powershell -ExecutionPolicy Bypass -File autostart.ps1`

What happened after that backup is gone, and `files/` isn't in it, so attachments added since no longer show. Anyone removed or disconnected since that day is back, so do that again on the Team page.

## Open it from anywhere

By default the dashboard works on your office network only. To open it from home or on the road, put a tunnel with HTTPS in front of it. The PC then connects outwards to the tunnel, and no port of your router is opened. With [Tailscale Funnel](https://tailscale.com/kb/1223/funnel):

1. Install Tailscale on this PC and sign in. Its free plan is for personal use; a company needs a paid one. Give the PC a neutral name first, because the address becomes public.
2. Run `tailscale set --unattended=true`, so it keeps working while nobody is signed in to Windows. Turn off key expiry for this PC in Tailscale's admin console.
3. Put the PC's address, `https://name.tailnet.ts.net`, into `.env` as `DASHBOARD_URL=`, and run `autostart.ps1` again. From now on the server accepts connections only from this PC, so the old office address stops working.
4. Run `tailscale funnel --bg 8000`. It stays on after a restart. Everybody opens the dashboard once from the bot, because old sign-ins end here.

Whoever gets into that Tailscale account gets close to this PC, so protect it with two-step sign-in.

The bot then gets a **Dashboard** button next to the message box. It opens the dashboard inside Telegram, signed in, with no link and no password. There the bars around it take its own colours, closing asks first only while something you typed isn't sent, and a saved status change is felt as a light tap. Colleagues install nothing. The ticket numbers in the messages become links too, which open in the phone's browser. To have them open inside Telegram, set the bot's Main Mini App in @BotFather to the same address with `/telegram` at the end, and restart the bot.

To switch it off, run `tailscale funnel reset` and empty `DASHBOARD_URL`.

What a stranger who finds the address can see: a page that says to open the dashboard from Telegram. No name, no ticket, not even whether a page exists. There is no password to guess: sign-in links are signed by this PC, let in one device and end after 10 minutes, and the button is signed by Telegram for that one person.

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
- One person can't slow it down for the others: changes, uploads, open pages and texts being checked (two at a time) are limited for each of them.
- `.env` and `.secret` hold the bot's token and the key behind sign-ins. Anyone who has them can act as the bot or sign in as anyone.
- `tickets.db` holds everything, and `files/` holds attachments. `backups/` keeps a daily copy of the database for 14 days on the same disk, without the attachments (only a complete copy counts, and one that fails is tried again after an hour), so copy both somewhere else regularly.

All of these files are in `.gitignore`.

## Limits

- Voice notes have to be in English, and times are Indian time (`IST` in `ticket.py`).
- A misheard word looks the same in the text and in the ticket, so only the person who said it can catch it. Read before you send.
- The dashboard was tested in Chrome on a computer and at phone sizes. In Safari and Firefox it is meant to look slightly simpler; neither has been tested, and neither has an iPhone.
- It runs on one PC. If that PC is off, so are the bot and the dashboard.

## The files

| File | Job |
|---|---|
| `ticket.py` | Speech to text, ticket writing and all the checks |
| `bot.py` | Telegram messages and buttons |
| `moves.py` | Understands "12 is done", with plain rules and no AI |
| `daily.py` | The morning list, the evening question and the recap |
| `alive.py` | Looks whether the bot still works, and raises the alarm |
| `guard.py`, `blocked.txt` | What may not get onto the board |
| `store.py` | People, tickets, history, permissions and unsent messages in SQLite |
| `web.py` | Dashboard server: sign-in, live updates |
| `static/`, `templates/` | Dashboard page in plain JavaScript and CSS, no build step |
| `vocab.txt` | Technical terms it should spell correctly |

The reasons behind the design are in [2026-12-22-voice-to-ticket.md](2026-12-22-voice-to-ticket.md). The fonts are Red Hat Display, Text and Mono, under the [SIL Open Font License](../static/font-license.txt).

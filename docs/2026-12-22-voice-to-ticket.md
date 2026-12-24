# Voice note to ticket: the reasons behind the design

## Goal

A team lead sends the Telegram bot an English voice note and gets back a professional ticket with nothing lost, then confirms it.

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
5. Nothing is sent until the lead taps Send.

A misheard word looks the same in both texts, so only the lead can catch it.

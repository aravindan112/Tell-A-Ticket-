"""For every test: no real models, and nobody is slowed down by what another test did."""

from datetime import date

import pytest

import daily
import guard
import store
import ticket


@pytest.fixture(autouse=True)
def without_models(monkeypatch):
    monkeypatch.setattr(guard, "judge", lambda text: "offensive" if guard.bad_words(text) else "work")
    monkeypatch.setattr(guard, "nakedness", lambda contents: 0.0)
    monkeypatch.setattr(ticket, "VOCAB_FILES", ticket.VOCAB_FILES[1:])  # not the private one, so the tests pass on any PC
    monkeypatch.setattr(daily, "due", lambda db, now: [])  # or the result would depend on the time of day
    # the tickets in the tests are due in December 2026, whatever day it really is
    monkeypatch.setattr(store, "not_a_deadline", lambda day, today: ticket.not_a_deadline(day, date(2026, 12, 1)))
    guard._recent.clear()

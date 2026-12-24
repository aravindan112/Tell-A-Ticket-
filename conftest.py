"""For every test: no real models, and nobody is slowed down by what another test did."""

import pytest

import daily
import guard


@pytest.fixture(autouse=True)
def without_models(monkeypatch):
    monkeypatch.setattr(guard, "judge", lambda text: "offensive" if guard.bad_words(text) else "work")
    monkeypatch.setattr(guard, "nakedness", lambda contents: 0.0)
    monkeypatch.setattr(daily, "due", lambda db, now: [])  # or the result would depend on the time of day
    guard._recent.clear()

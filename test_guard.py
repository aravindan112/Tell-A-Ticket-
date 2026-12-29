"""What may be on the board, and what is stopped."""

import io
import struct
import time
import zlib

import httpx
import pytest

import guard

REAL_JUDGE, REAL_EYE = guard.judge, guard.nakedness


@pytest.mark.parametrize("text", ["what the fuck", "f.u.c.k this", "FUCKING board", "phuck p0rn", "send nudes", "Sexy!", "fu\u200bck", "fück", "tu chutiya hai", "s l u t", "you_asshole", "fu\u0441k"])
def test_bad_words_are_found_however_they_are_written(text):
    assert guard.bad_words(text)


@pytest.mark.parametrize(
    "text",
    ["Strip the wire and grease the nipple.", "Male to female SMA adapter", "Dick Smith sent the cocktail sort", "Retard the ignition by 2 degrees", "R12 R34 and A55 on U7",
     "Analog titration, Essex and Scunthorpe", "The master kills the slave process", "T I T A N board", "Classic assembly, analysis of the class", "This damn board is dead",
     "Map it to the 5LUT in the slice", "Pundarikaksha and Pornima have the key", "Poornima, Harshit and Dikshit test the A55 core"],
)  # fmt: skip
def test_ordinary_engineering_words_pass(text):
    assert not guard.bad_words(text)


def test_nothing_passes_unread_when_the_model_does_not_answer(monkeypatch):
    def down(*_, **__):
        raise httpx.ConnectError("off")

    monkeypatch.setattr(guard.tk, "_ask_model", down)
    assert REAL_JUDGE("Check pin 14") == "unchecked" and REAL_JUDGE("you slut") == "offensive" and REAL_JUDGE("👍") == "work"


def test_an_insult_cannot_hide_in_a_long_text(monkeypatch):
    read = []

    def model(_, messages, **__):
        text = messages[1]["content"]
        read.append(text)
        return httpx.Response(200, json={"message": {"content": f'{{"kind": "{"offensive" if "ugly" in text and len(text) < 300 else "work"}"}}'}})

    monkeypatch.setattr(guard.tk, "_ask_model", model)
    work = "Measure the insertion loss of the cable at 10 GHz and write it down. "
    assert REAL_JUDGE(work * 120) == "work" and any(len(text) > 5000 for text in read), "the whole of it is read too"
    assert REAL_JUDGE(work * 120 + "Asha is ugly.") == "offensive", "also after the 6,000 letters the model gets at once"
    assert REAL_JUDGE("x " * 900 + "Asha is ugly " + "y " * 900) == "offensive", "also without a full stop"
    assert "".join(guard._pieces("One. Two!\nThree")) == "One. Two! Three"


def test_the_models_answer_counts_and_its_nonsense_does_not(monkeypatch):
    answer = {"message": {"content": '{"kind": "personal"}'}}
    monkeypatch.setattr(guard.tk, "_ask_model", lambda *_, **__: httpx.Response(200, json=answer))
    assert REAL_JUDGE("Did you watch the match?") == "personal"
    answer["message"]["content"] = "sure!"
    assert REAL_JUDGE("Did you watch the match?") == "unchecked"


def png(width, height, claimed=None):
    chunk = lambda kind, data: struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    head = struct.pack(">IIBBBBB", *(claimed or (width, height)), 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(bytes((1 + width * 3) * height))) + chunk(b"IEND", b"")


@pytest.mark.parametrize("score, name, problem", [(0.1, "board.png", None), (0.9, "board.png", guard.OFFENSIVE), (0.9, "report.pdf", guard.OFFENSIVE), (0.9, "notes", guard.OFFENSIVE)])
def test_a_picture_is_looked_at_whatever_its_name_says(monkeypatch, score, name, problem):
    monkeypatch.setattr(guard, "nakedness", lambda contents: score)
    assert guard.file_problem(name, png(8, 8)) == problem


def test_nothing_unchecked_gets_through(monkeypatch):
    def broken(contents):
        raise OSError("no model")

    monkeypatch.setattr(guard, "nakedness", broken)
    assert guard.file_problem("board.png", png(8, 8)) == guard.UNCHECKED and guard.file_problem("a.jpg", b"not a picture") == guard.UNCHECKED


def test_a_small_file_that_unpacks_to_a_huge_picture_is_not_opened():
    with pytest.raises(Exception):
        REAL_EYE(png(8, 8, claimed=(60000, 60000)))
    assert guard.file_problem("board.png", png(8, 8)) is None


def test_a_video_stream_dressed_up_as_a_picture_is_not_waited_for():
    stream = b"v=0\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\nm=video 40404 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\n"
    began = time.monotonic()
    for contents in (stream, b"\x89PNG\r\n" + stream, b"BM1234\0\0\0\0\r\n" + stream):
        with pytest.raises(Exception):
            REAL_EYE(contents)
    assert time.monotonic() - began < 3


def test_a_moving_picture_is_refused_like_a_video():
    """It could hide one frame among many."""
    still = png(8, 8)
    moving = still.replace(b"IDAT", b"acTL....IDAT", 1)
    for name, contents in (("a.gif", b"GIF89a"), ("a.png", moving), ("a.webp", b"RIFF....WEBPVP8X\x0a\0\0\0\x02..."), ("a.avif", b"\0\0\0\x20ftypavis"), ("board.jpg", b"GIF87a")):
        assert guard.file_problem(name, contents) == guard.VIDEO, name
    assert guard.file_problem("a.png", still) is None and guard.file_problem("a.png", still + b"acTL") is None
    assert guard.file_problem("a.webp", b"RIFF....WEBPVP8X\x0a\0\0\0\x10...") is None


@pytest.mark.parametrize(
    "name, contents, problem",
    [("setup.exe", b"", guard.PROGRAM), ("update.bat.", b"", guard.PROGRAM), ("setup.ps1 ", b"", guard.PROGRAM), ("run.vbs .", b"", guard.PROGRAM), ("report.pdf", b"MZ\x90", guard.PROGRAM), ("page.HTML", b"", guard.PROGRAM), ("logo.svg", b"<svg>", guard.PROGRAM),
     ("clip.mp4", b"", guard.VIDEO), ("clip.pdf", b"\0\0\0\x18ftypisom", guard.VIDEO), ("sexy_pic.pdf", b"%PDF", guard.OFFENSIVE),
     ("spec.pdf", b"%PDF-1.7", None), ("filter.s2p", b"# GHz S MA", None), ("top.v", b"module top;", None), ("gerber.zip", b"PK\3\4", None), ("BM notes.txt", b"BM notes about it", None)],
)  # fmt: skip
def test_files_are_judged_by_kind(name, contents, problem):
    assert guard.file_problem(name, contents) == problem


@pytest.mark.parametrize("end", ["chm", "msc", "wsc", "sct", "wsh", "ws", "scf", "settingcontent-ms", "appref-ms", "docm", "dotm", "xlsm", "xltm", "xlam", "pptm", "potm", "ppam", "ppsm"])
def test_windows_scripts_shortcuts_and_macro_files_are_refused(end):
    assert guard.file_problem(f"run.{end}", b"PK\3\4") == guard.PROGRAM


def test_too_many_counts_for_each_person_alone():
    assert [guard.too_many("a", 3) for _ in range(5)] == [False, False, False, True, True] and not guard.too_many("b", 3)

"""Tests for app.remux, with a small script standing in for mkvmerge."""
from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

from app import remux


@pytest.fixture
def run(tmp_path, monkeypatch):
    """run(script) remuxes film.mkv; the script sees out and src."""
    film = tmp_path / "Größe.mkv"
    film.write_bytes(b"original")
    real_popen = remux.subprocess.Popen

    def go(script: str, cancel: threading.Event | None = None):
        code = ("import sys, time, pathlib\n"
                "out, src = map(pathlib.Path, sys.argv[-2:])\n" + script)
        monkeypatch.setattr(remux.subprocess, "Popen", lambda args, **kw: real_popen(
            [sys.executable, "-c", code, *args[1:]], **kw))
        events: list[dict] = []
        try:
            remux.remux("mkvmerge", film, events.append, cancel or threading.Event())
        finally:
            assert [p.name for p in tmp_path.iterdir()] == [film.name]
        return film.read_bytes(), events

    go.film = film
    return go


@pytest.mark.parametrize("code", [0, 1])  # 1 = written, with warnings
def test_replaces_the_file_and_reports_progress(run, code):
    data, events = run("out.write_bytes(src.read_bytes() + b'!')\n"
                       f"print('#GUI#progress 40%'); sys.exit({code})")
    assert data == b"original!"
    assert [e["percent"] for e in events] == [40.0]


@pytest.mark.parametrize("script, message", [
    ("out.write_bytes(b'half'); print('#GUI#error disk full'); sys.exit(2)", "disk full"),
    ("sys.exit(0)", "no file"),
])
def test_failure_leaves_the_encode_alone(run, script, message):
    with pytest.raises(remux.RemuxError, match=message):
        run(script)
    assert run.film.read_bytes() == b"original"


def test_cancel_stops_mkvmerge(run):
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(remux.RemuxError, match="Cancelled"):
        run("print('#GUI#progress 1%', flush=True); time.sleep(60)", cancel)
    assert run.film.read_bytes() == b"original"


def test_missing_program_is_reported(tmp_path: Path):
    film = tmp_path / "f.mkv"
    film.write_bytes(b"x")
    with pytest.raises(remux.RemuxError, match="Could not start"):
        remux.remux(str(tmp_path / "nope"), film, lambda e: None, threading.Event())

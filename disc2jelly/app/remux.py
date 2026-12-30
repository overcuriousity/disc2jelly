"""Rewrite HandBrake's MKV with mkvmerge before it is saved.

HandBrake muxes through libavformat. For some DVDs the seek index it writes is
present but wrong, and Jellyfin hangs when jumping to a late point (issue #2).
mkvmerge copies the streams into a fresh container: seconds, no re-encode.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
from collections import deque
from pathlib import Path
from typing import Callable

from .handbrake import NO_WINDOW, terminate

PROGRESS_RE = re.compile(r"#GUI#progress (\d+)%")
WARNINGS_ONLY = 1  # mkvmerge exit code: the file was written, with warnings

HINT = (
    "mkvmerge is not installed. It is needed so that jumping within a film "
    "works in Jellyfin. {how}"
)
LINUX_HOW = ("Install the package mkvtoolnix (Fedora: sudo dnf install mkvtoolnix; "
             "Debian/Ubuntu: sudo apt install mkvtoolnix), then reload this page.")
WINDOWS_HOW = ("The installer normally brings it: run the Disc2Jelly setup again, "
               "or install MKVToolNix.")


class RemuxError(Exception):
    """Raised when mkvmerge fails or is cancelled."""


def hint() -> str:
    return HINT.format(how=WINDOWS_HOW if os.name == "nt" else LINUX_HOW)


def remux(mkvmerge_path: str, path: Path, emit: Callable[[dict], None],
          cancel: threading.Event) -> Path:
    """Replace `path` with a remuxed copy of itself. `path` survives a failure."""
    path = Path(path)
    tmp = path.with_name(path.stem + ".remux.mkv")
    # C.UTF-8, not C: mkvmerge decodes file names on its command line by locale.
    env = {**os.environ, "LC_ALL": "C.UTF-8"}
    tail: deque[str] = deque(maxlen=5)
    try:
        try:
            proc = subprocess.Popen(
                [mkvmerge_path, "--gui-mode", "-o", str(tmp), str(path)],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                errors="replace", env=env, creationflags=NO_WINDOW)
        except OSError as exc:
            raise RemuxError(f"Could not start mkvmerge: {exc}") from exc
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                if cancel.is_set():
                    raise RemuxError("Cancelled")
                match = PROGRESS_RE.search(line)
                if match:
                    emit({"status": "running", "percent": float(match.group(1)),
                          "detail": "Preparing the file for Jellyfin"})
                elif line.strip() and not line.startswith("#GUI#begin"):
                    tail.append(line.strip())
            code = proc.wait()
        finally:
            terminate(proc)
            if proc.stdout is not None:
                proc.stdout.close()
        if code not in (0, WARNINGS_ONLY):
            raise RemuxError(f"mkvmerge failed (exit code {code}): " + " ".join(tail))
        if not tmp.is_file() or tmp.stat().st_size == 0:
            raise RemuxError("mkvmerge produced no file")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path

"""HandBrakeCLI wrapper + progress parser.

Verified formats (info.md §2):
  Encoding: task 1 of 2, 5.84 %
  Encoding: task 1 of 2, 68.13 % (59.39 fps, avg 65.74 fps, ETA 00h00m02s)
  Muxing:   task 2 of 2, 100.00 %          (treat as finalizing, >= 99%)
  Scanning title 1 of 1, preview 2, 20.00 %  (scan phase, indeterminate)

Progress updates arrive separated by \r on a tty and by \n when piped —
split the stdout buffer on BOTH. Stats suffix (fps/avg/ETA) is optional.
"""

from __future__ import annotations

import os
import queue
import re
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable, Sequence

from . import config, dvdcss

PROGRESS_RE = re.compile(
    r"(Encoding|Muxing): task (\d+) of (\d+), (\d+\.?\d*) %"
    r"( \(([\d.]+) fps, avg ([\d.]+) fps, ETA ([\dhms]+)\))?"
)
SCAN_RE = re.compile(r"Scanning title \d+ of \d+")

# The windowed Windows build has no console, so every console child would open
# its own black window — and closing that window kills the encode.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

STEREO_KBPS = "192"
ERROR_TAIL_LINES = 20  # HandBrake log lines surfaced when an encode fails


class EncodeError(Exception):
    """Raised when a HandBrake encode fails or is cancelled."""


def parse_progress(line: str) -> dict | None:
    """Parse one HandBrake progress line; None if it isn't one.

    Returns {"task": "Encoding"|"Muxing", "n", "total", "percent",
             "fps", "avg_fps", "eta"} with stats keys None when absent.
    """
    m = PROGRESS_RE.search(line)
    if not m:
        return None
    return {
        "task": m.group(1),
        "n": int(m.group(2)),
        "total": int(m.group(3)),
        "percent": float(m.group(4)),
        "fps": float(m.group(6)) if m.group(6) is not None else None,
        "avg_fps": float(m.group(7)) if m.group(7) is not None else None,
        "eta": m.group(8) if m.group(8) is not None else None,
    }


def child_env() -> dict:
    """Environment for HandBrakeCLI, used for scanning and encoding."""
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    if sys.platform.startswith("win"):
        # HandBrake loads libdvdcss-2.dll by bare name. The user puts it beside
        # Disc2Jelly.exe, HandBrakeCLI.exe lives in _internal.
        env["PATH"] = os.pathsep.join(
            [*map(str, config.bundled_dirs()), env.get("PATH", "")])
    return env


def disc_source(handbrake_path: str, device: str | Path) -> str:
    """What to pass to HandBrakeCLI's -i for `device`.

    On Windows only libdvdcss can open a bare drive ("E:\\"). Without it
    HandBrake finds no titles, not even on an unencrypted disc, while the
    folder on the drive works. With it the drive has to stay a drive: a folder
    cannot be decrypted.
    """
    source = str(device)
    if not sys.platform.startswith("win") or not re.fullmatch(r"[A-Za-z]:[\\/]?", source):
        return source
    search = [Path(handbrake_path).parent, *config.bundled_dirs(),
              *filter(None, os.environ.get("PATH", "").split(os.pathsep))]
    if dvdcss.is_available(extra_dirs=search):
        return source
    return source[:2] + "\\VIDEO_TS"


def terminate(proc: subprocess.Popen, grace_s: float = 5.0) -> None:
    """Cross-platform terminate with kill fallback (no fcntl/signals)."""
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            pass


def audio_args(channels: Sequence[int]) -> list[str]:
    """Arguments for a title whose audio tracks have these channel counts.

    Every track is passed through. A surround track also gets a stereo mix,
    placed before it: left to a stereo TV or a player, the downmix often sounds
    poor. The first track of the file is its default.
    """
    out: list[tuple[int, str, str, str]] = []
    for number, count in enumerate(channels, start=1):
        if count > 2:
            out.append((number, "av_aac", "stereo", STEREO_KBPS))
        out.append((number, "copy", "none", "auto"))
    if not out:
        return ["--all-audio", "--aencoder", "copy"]
    tracks, encoders, mixdowns, rates = zip(*out)
    return ["--audio", ",".join(map(str, tracks)), "--aencoder", ",".join(encoders),
            "--mixdown", ",".join(mixdowns), "--ab", ",".join(rates)]


def encode(
    handbrake_path: str,
    source: str | Path,
    title_index: int,
    dst: Path,
    profile: str,
    quality: int,
    emit: Callable[[dict], None],
    cancel: threading.Event,
    audio_channels: Sequence[int] = (),
) -> Path:
    """Encode one title of `source` to `dst` (MKV). Returns dst on success.

    `source` is an optical device — "/dev/sr0" or "D:\\\\" — read directly by
    HandBrake with libdvdcss handling CSS. There is no separate rip stage, so
    this single pass covers what MakeMKV + HandBrake used to do in two.

    profile: "hevc" (x265) | "h264" (x264). Emits stage "ENCODE" events:
    indeterminate "Analyzing source" during scan, then percent/fps/eta
    from progress lines, "Finalizing" for Muxing. Raises EncodeError on
    non-zero exit, missing output, or cancel.

    audio_channels: see audio_args() and scan.audio_channels().
    """
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    encoder = "x264" if profile == "h264" else "x265"
    args = [
        handbrake_path,
        "-i",
        disc_source(handbrake_path, source),
        "--title",
        str(title_index),
        "-o",
        str(dst),
        "--format",
        "av_mkv",
        "--encoder",
        encoder,
        "--quality",
        str(quality),
        # Explicit encoders: otherwise HandBrakeCLI falls back to its "CLI
        # Default" preset and keeps nothing but a lossy stereo downmix.
        *audio_args(audio_channels),
        # DVD LPCM cannot be passed through; FLAC keeps it lossless.
        "--audio-fallback",
        "flac16",
        "--all-subtitles",
        "--markers",
        # Most TV material on DVD is interlaced. The output is flagged
        # progressive, so players never deinterlace it themselves. Only frames
        # detected as combed are filtered.
        "--comb-detect",
        "--decomb",
        # Never crop. Fedora's HandBrake 1.12.0 cuts to the right size but from
        # the top left corner: the bar stays and picture is lost on the other
        # side. Uncropped, black bars stay in the file as on the disc.
        "--crop",
        "0:0:0:0",
    ]
    try:
        proc = subprocess.Popen(
            args,
            # HandBrakeCLI reads single-key commands (q = quit) from stdin.
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=child_env(),
            creationflags=NO_WINDOW,
        )
    except OSError as exc:
        raise EncodeError(f"failed to start HandBrakeCLI: {exc}") from exc

    segments: queue.Queue[str | None] = queue.Queue()

    def _reader() -> None:
        """Push stdout segments split on BOTH \\r and \\n."""
        buf = ""
        try:
            assert proc.stdout is not None
            while True:
                chunk = proc.stdout.read(1024)
                if not chunk:
                    break
                buf += chunk
                # Split on \r and \n; keep trailing partial segment buffered.
                parts = re.split(r"[\r\n]", buf)
                buf = parts.pop()
                for part in parts:
                    if part:
                        segments.put(part)
        finally:
            if buf.strip():
                segments.put(buf.strip())
            segments.put(None)

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()

    def _event(
        status: str,
        percent: float | None,
        detail: str,
        log: str | None = None,
        fps: float | None = None,
        eta: str | None = None,
    ) -> dict:
        ev: dict = {
            "stage": "ENCODE",
            "status": status,
            "percent": percent,
            "detail": detail,
            "ts": time.time(),
        }
        if log is not None:
            ev["log"] = log
        if fps is not None:
            ev["fps"] = fps
        if eta is not None:
            ev["eta"] = eta
        return ev

    cancelled = False
    tail: deque[str] = deque(maxlen=ERROR_TAIL_LINES)
    emit(_event("running", None, "Analyzing source"))
    while True:
        if cancel.is_set():
            cancelled = True
            terminate(proc, grace_s=5.0)
            break
        try:
            seg = segments.get(timeout=0.1)
        except queue.Empty:
            if proc.poll() is not None and not reader.is_alive():
                break
            continue
        if seg is None:
            break
        prog = parse_progress(seg)
        if prog is not None:
            if prog["task"] == "Muxing":
                percent = max(99.0, prog["percent"])
                emit(_event("running", percent, "Finalizing", log=seg))
            else:
                emit(
                    _event(
                        "running",
                        prog["percent"],
                        "Encoding",
                        log=seg,
                        fps=prog["fps"],
                        eta=prog["eta"],
                    )
                )
        elif SCAN_RE.search(seg):
            emit(_event("running", None, "Analyzing source", log=seg))
        else:
            tail.append(seg)
    reader.join(timeout=5.0)
    rc = proc.wait()

    if cancelled:
        emit(_event("cancelled", None, "Encode cancelled"))
        raise EncodeError("encode cancelled")
    if rc != 0:
        emit(_event("error", None, f"HandBrakeCLI exited with code {rc}",
                    log="\n".join(tail) or None))
        raise EncodeError(f"HandBrakeCLI exited with code {rc}")
    if not dst.is_file():
        emit(_event("error", None, "no output file produced",
                    log="\n".join(tail) or None))
        raise EncodeError("encode exited 0 but output file is missing")
    emit(_event("done", 100.0, f"Encoded {dst.name}"))
    return dst

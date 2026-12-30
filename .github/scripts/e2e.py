#!/usr/bin/env python3
"""Drive a running Disc2Jelly through a whole rip of the CI test disc.

    e2e.py --output <empty folder> [--drive <device or image>]

Without --drive the disc has to turn up in /api/drives, as a mounted image
does on Windows. Stdlib only; exits non-zero on the first broken expectation.
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = "http://127.0.0.1:8642"
LABEL = "TEST_SHOW_S01_D1"


def call(path: str, body: dict | None = None, method: str = "GET"):
    req = urllib.request.Request(
        BASE + path, method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"{method} {path}: {exc.code} {exc.read().decode()}") from exc


def wait_until_up() -> dict:
    for _ in range(90):
        try:
            return call("/api/health")
        except OSError:
            time.sleep(1)
    raise SystemExit("the app never answered")


def expect(ok: object, what: str) -> None:
    print(("ok    " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--drive")
    parser.add_argument("--require-dvdcss", action="store_true")
    args = parser.parse_args()

    health = wait_until_up()
    print("health:", health)
    expect(health["binaries"]["handbrake"], "HandBrakeCLI is found")
    expect(health["binaries"]["mkvmerge"], "mkvmerge is found")
    if args.require_dvdcss:
        expect(health["dvdcss_ok"], "libdvdcss is found")

    drive = args.drive
    if not drive:
        drives = call("/api/drives")
        print("drives:", drives)
        found = [d for d in drives if d["has_disc"] and d["label"] == LABEL]
        expect(found, f"/api/drives lists the disc {LABEL}")
        drive = found[0]["device"]

    call("/api/config", {"destination_kind": "local", "local_path": str(args.output),
                         "min_title_seconds": 1}, "PUT")

    hint = call("/api/disc/hint?label=" + LABEL)
    expect((hint["kind"], hint["season"]) == ("series", 1), "the label reads as season 1")
    titles = call("/api/titles?device=" + urllib.parse.quote(drive))
    print("titles:", titles)
    expect([t["duration_s"] for t in titles] == [14, 11], "both titles are scanned")

    job = call("/api/jobs", {
        "drive": drive, "kind": "series", "title": "Tëst Shöw", "year": 2020,
        "episodes": [{"title_index": t["index"], "season": 1, "episode": i, "name": "Größe"}
                     for i, t in enumerate(titles, start=1)],
    }, "POST")
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        state = next(j for j in call("/api/jobs") if j["id"] == job["id"])
        if state["status"] in ("DONE", "ERROR", "CANCELLED"):
            break
        time.sleep(1)
    print("job:", state)
    expect(state["status"] == "DONE", "the job finishes")

    season = args.output / "Shows" / "Tëst Shöw (2020)" / "Season 01"
    names = [f"Tëst Shöw S01E0{n} - Größe.mkv" for n in (1, 2)]
    expect(sorted(p.name for p in season.iterdir()) == names,
           "the episodes, and nothing else, are in the library")
    head = (season / names[0]).read_bytes()[:65536]
    # Matroska PixelWidth and PixelHeight, two bytes each
    expect(b"\xb0\x82" + (720).to_bytes(2, "big") in head
           and b"\xba\x82" + (576).to_bytes(2, "big") in head,
           "the picture is complete, black bars included")
    for codec, what in ((b"V_MPEGH/ISO/HEVC", "video is HEVC"),
                        (b"A_AC3", "AC-3 audio is passed through"),
                        (b"A_AAC", "surround has a stereo version"),
                        (b"A_FLAC", "LPCM audio becomes FLAC"),
                        (b"S_VOBSUB", "subtitles are kept"),
                        (b"mkvmerge", "the file was rewritten by mkvmerge")):
        expect(codec in head, what)
    expect(head.index(b"A_AAC") < head.index(b"A_AC3"), "stereo comes first")


if __name__ == "__main__":
    main()

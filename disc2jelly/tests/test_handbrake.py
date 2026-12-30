"""Tests for disc2jelly.app.handbrake (pure parser + wrapper with mocked Popen)."""

from __future__ import annotations

import io
import os
import threading
from pathlib import Path

import pytest

from app import handbrake

FIXTURES = Path(__file__).parent / "fixtures"


# --- parse_progress ----------------------------------------------------------


def test_parse_progress_with_stats() -> None:
    p = handbrake.parse_progress(
        "Encoding: task 1 of 2, 68.13 % (59.39 fps, avg 65.74 fps, ETA 00h00m02s)"
    )
    assert p == {
        "task": "Encoding",
        "n": 1,
        "total": 2,
        "percent": 68.13,
        "fps": 59.39,
        "avg_fps": 65.74,
        "eta": "00h00m02s",
    }


def test_parse_progress_early_line_without_stats() -> None:
    p = handbrake.parse_progress("Encoding: task 1 of 2, 5.84 %")
    assert p is not None
    assert p["percent"] == 5.84
    assert p["fps"] is None and p["avg_fps"] is None and p["eta"] is None


def test_parse_progress_muxing() -> None:
    p = handbrake.parse_progress("Muxing: task 1 of 1, 100.00 %")
    assert p is not None
    assert p["task"] == "Muxing" and p["percent"] == 100.0


def test_parse_progress_rejects_other_lines() -> None:
    assert handbrake.parse_progress("Scanning title 1 of 1, preview 2, 20.00 %") is None
    assert handbrake.parse_progress("[18:41:57] libhb: scan thread found 1 valid title(s)") is None
    assert handbrake.parse_progress("Encode done!") is None
    assert handbrake.parse_progress("") is None


def test_parse_progress_embedded_in_buffer_chunk() -> None:
    # search (not match) so trailing junk on the same segment still parses
    p = handbrake.parse_progress("Encoding: task 1 of 1, 12.40 % (71.22 fps, avg 69.10 fps, ETA 00h11m42s)\x00")
    assert p is not None and p["eta"] == "00h11m42s"


# --- encode() with mocked Popen ----------------------------------------------


class FakePopen:
    def __init__(self, args, stdout_text: str, returncode: int = 0, **kwargs) -> None:
        self.args = args
        self.kwargs = kwargs
        self.stdout = io.StringIO(stdout_text)
        self._returncode = returncode
        self.terminated = False
        self.killed = False

    def poll(self):  # noqa: ANN201
        return self._returncode if (self.terminated or self.killed) else None

    def wait(self, timeout=None):  # noqa: ANN201
        return self._returncode

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True


def _patch_popen(monkeypatch: pytest.MonkeyPatch, text: str, rc: int = 0) -> list[FakePopen]:
    made: list[FakePopen] = []

    def factory(args, **kwargs):  # noqa: ANN001, ANN202
        proc = FakePopen(args, stdout_text=text, returncode=rc, **kwargs)
        made.append(proc)
        return proc

    monkeypatch.setattr(handbrake.subprocess, "Popen", factory)
    return made


def _fixture_text() -> str:
    return (FIXTURES / "handbrake_encode_output.txt").read_text(encoding="utf-8")


def test_encode_success_newline_separated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    made = _patch_popen(monkeypatch, _fixture_text())
    src = tmp_path / "rip.mkv"
    src.write_bytes(b"in")
    dst = tmp_path / "out" / "Movie (2020).mkv"
    dst.parent.mkdir()
    dst.write_bytes(b"out")

    events: list[dict] = []
    result = handbrake.encode(
        "HandBrakeCLI", src, 1, dst, "hevc", 22, events.append, threading.Event()
    )
    assert result == dst

    args = made[0].args
    assert args[0] == "HandBrakeCLI"
    assert "--encoder" in args and args[args.index("--encoder") + 1] == "x265"
    assert args[args.index("--quality") + 1] == "22"
    assert args[args.index("--crop") + 1] == "0:0:0:0"
    assert "--format" in args and args[args.index("--format") + 1] == "av_mkv"
    for flag in ("--all-audio", "--all-subtitles", "--markers"):
        assert flag in args
    assert made[0].kwargs["env"]["LC_ALL"] == "C"

    # scan phase produced indeterminate "Analyzing source" events
    assert any(
        e["percent"] is None and e["detail"] == "Analyzing source" for e in events
    )
    # encoding events carry percent; stats present only when the line had them
    enc = [e for e in events if e["detail"] == "Encoding"]
    assert any(abs(e["percent"] - 68.13) < 0.001 for e in enc)
    with_stats = [e for e in enc if "fps" in e]
    assert with_stats and with_stats[0]["fps"] == 71.22
    assert with_stats[0]["eta"] == "00h11m42s"
    without_stats = [e for e in enc if "fps" not in e]
    assert any(abs(e["percent"] - 5.84) < 0.001 for e in without_stats)
    # muxing -> Finalizing, >= 99%
    fin = [e for e in events if e["detail"] == "Finalizing"]
    assert fin and fin[-1]["percent"] >= 99.0
    assert events[-1]["status"] == "done" and events[-1]["percent"] == 100.0


def test_encode_success_carriage_return_separated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # tty mode: progress updates separated by \r, no \n
    text = (
        "Scanning title 1 of 1, preview 10, 100.00 %\r"
        "Encoding: task 1 of 1, 0.00 %\r"
        "Encoding: task 1 of 1, 5.84 %\r"
        "Encoding: task 1 of 1, 68.13 % (59.39 fps, avg 65.74 fps, ETA 00h00m02s)\r"
        "Muxing: task 1 of 1, 100.00 %\r"
    )
    _patch_popen(monkeypatch, text)
    src = tmp_path / "in.mkv"
    src.write_bytes(b"x")
    dst = tmp_path / "out.mkv"
    dst.write_bytes(b"y")
    events: list[dict] = []
    handbrake.encode("HandBrakeCLI", src, 1, dst, "h264", 20, events.append, threading.Event())
    enc = [e for e in events if e["detail"] == "Encoding"]
    assert [e["percent"] for e in enc] == [0.0, 5.84, 68.13]
    assert any(e["detail"] == "Finalizing" and e["percent"] >= 99.0 for e in events)


def test_encode_h264_profile_args(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    made = _patch_popen(monkeypatch, "Encoding: task 1 of 1, 100.00 %\n")
    src = tmp_path / "in.mkv"
    src.write_bytes(b"x")
    dst = tmp_path / "out.mkv"
    dst.write_bytes(b"y")
    handbrake.encode("HandBrakeCLI", src, 1, dst, "h264", 20, lambda e: None, threading.Event())
    args = made[0].args
    assert args[args.index("--encoder") + 1] == "x264"
    assert args[args.index("--quality") + 1] == "20"


def test_encode_nonzero_exit_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_popen(monkeypatch, "Encoding: task 1 of 1, 10.00 %\n", rc=1)
    src = tmp_path / "in.mkv"
    src.write_bytes(b"x")
    with pytest.raises(handbrake.EncodeError, match="exited with code 1"):
        handbrake.encode(
            "HandBrakeCLI", src, 1, tmp_path / "out.mkv", "hevc", 22,
            lambda e: None, threading.Event(),
        )


def test_encode_missing_output_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_popen(monkeypatch, "Encode done!\n", rc=0)
    src = tmp_path / "in.mkv"
    src.write_bytes(b"x")
    with pytest.raises(handbrake.EncodeError, match="output file is missing"):
        handbrake.encode(
            "HandBrakeCLI", src, 1, tmp_path / "out.mkv", "hevc", 22,
            lambda e: None, threading.Event(),
        )


def test_encode_cancel_terminates(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    made = _patch_popen(monkeypatch, _fixture_text())
    src = tmp_path / "in.mkv"
    src.write_bytes(b"x")
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(handbrake.EncodeError, match="cancelled"):
        handbrake.encode(
            "HandBrakeCLI", src, 1, tmp_path / "out.mkv", "hevc", 22,
            lambda e: None, cancel,
        )
    assert made[0].terminated or made[0].killed


def test_encode_missing_binary_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def boom(*a, **k):  # noqa: ANN002, ANN003, ANN202
        raise OSError("file not found")

    monkeypatch.setattr(handbrake.subprocess, "Popen", boom)
    with pytest.raises(handbrake.EncodeError, match="failed to start"):
        handbrake.encode(
            "/nope", tmp_path / "in.mkv", 1, tmp_path / "out.mkv", "hevc", 22,
            lambda e: None, threading.Event(),
        )


def test_event_schema_keys(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_popen(monkeypatch, _fixture_text())
    src = tmp_path / "in.mkv"
    src.write_bytes(b"x")
    dst = tmp_path / "out.mkv"
    dst.write_bytes(b"y")
    events: list[dict] = []
    handbrake.encode("HandBrakeCLI", src, 1, dst, "hevc", 22, events.append, threading.Event())
    allowed = {"job_id", "stage", "status", "percent", "detail", "fps", "eta", "log", "ts"}
    for e in events:
        assert set(e) <= allowed
        assert e["stage"] == "ENCODE"
        assert {"stage", "status", "percent", "detail", "ts"} <= set(e)


# --- direct-from-disc input (MakeMKV rip stage removed) ----------------------


def _patch_popen_producing_output(
    monkeypatch: pytest.MonkeyPatch, dst: Path
) -> list[FakePopen]:
    """Like _patch_popen, but the fake HandBrake also writes its output file."""
    made: list[FakePopen] = []

    def factory(args, **kwargs):  # noqa: ANN001, ANN202
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"encoded")
        proc = FakePopen(args, stdout_text=_fixture_text(), returncode=0, **kwargs)
        made.append(proc)
        return proc

    monkeypatch.setattr(handbrake.subprocess, "Popen", factory)
    return made


def test_encode_reads_the_disc_device_directly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No intermediate rip: -i is the optical device, not a ripped MKV."""
    dst = tmp_path / "out" / "Movie (2020).mkv"
    made = _patch_popen_producing_output(monkeypatch, dst)

    handbrake.encode(
        "HandBrakeCLI", "/dev/sr0", 3, dst, "hevc", 22,
        lambda e: None, threading.Event(),
    )

    args = made[0].args
    assert args[args.index("-i") + 1] == "/dev/sr0"
    assert args[args.index("--title") + 1] == "3"


def test_encode_accepts_a_windows_drive_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dst = tmp_path / "out.mkv"
    made = _patch_popen_producing_output(monkeypatch, dst)

    monkeypatch.setattr(handbrake.dvdcss, "is_available", lambda **_: True)
    handbrake.encode(
        "HandBrakeCLI", "D:\\", 1, dst, "h264", 20,
        lambda e: None, threading.Event(),
    )

    assert made[0].args[made[0].args.index("-i") + 1] == "D:\\"


def test_encode_creates_the_destination_parent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dst = tmp_path / "deep" / "nested" / "out.mkv"
    _patch_popen(monkeypatch, _fixture_text())

    # FakePopen writes no output file, so the encode fails — but the parent
    # directory must have been created before HandBrake was ever started.
    with pytest.raises(handbrake.EncodeError):
        handbrake.encode(
            "HandBrakeCLI", "/dev/sr0", 1, dst, "hevc", 22,
            lambda e: None, threading.Event(),
        )

    assert dst.parent.is_dir()


def _encode(tmp_path: Path, events: list[dict]) -> Path:
    dst = tmp_path / "out.mkv"
    dst.write_bytes(b"out")
    return handbrake.encode(
        "HandBrakeCLI", "/dev/sr0", 1, dst, "hevc", 18, events.append, threading.Event()
    )


def test_encode_keeps_the_original_audio(monkeypatch, tmp_path: Path) -> None:
    """HandBrakeCLI's own default is a lossy stereo downmix, even of 5.1."""
    made = _patch_popen(monkeypatch, _fixture_text())
    _encode(tmp_path, [])
    args = made[0].args
    assert args[args.index("--aencoder") + 1] == "copy"
    assert args[args.index("--audio-fallback") + 1] == "flac16"


def test_encode_deinterlaces_combed_frames(monkeypatch, tmp_path: Path) -> None:
    made = _patch_popen(monkeypatch, _fixture_text())
    _encode(tmp_path, [])
    assert "--comb-detect" in made[0].args and "--decomb" in made[0].args


def test_encode_child_has_no_stdin_and_no_console(monkeypatch, tmp_path: Path) -> None:
    made = _patch_popen(monkeypatch, _fixture_text())
    _encode(tmp_path, [])
    assert made[0].kwargs["stdin"] == handbrake.subprocess.DEVNULL
    assert made[0].kwargs["creationflags"] == getattr(
        handbrake.subprocess, "CREATE_NO_WINDOW", 0)


def test_failed_encode_reports_what_handbrake_said(monkeypatch, tmp_path: Path) -> None:
    _patch_popen(monkeypatch, "Encoding: task 1 of 1, 1.00 %\nlibdvdread: read error\n", rc=3)
    events: list[dict] = []
    with pytest.raises(handbrake.EncodeError, match="code 3"):
        _encode(tmp_path, events)
    assert events[-1]["status"] == "error"
    assert events[-1]["log"] == "libdvdread: read error"


# --- Windows drives -----------------------------------------------------------


@pytest.fixture
def windows(monkeypatch, tmp_path):
    """Pretend to be the installed Windows app: HandBrakeCLI in _internal."""
    internal = tmp_path / "_internal"
    internal.mkdir()
    monkeypatch.setattr(handbrake.sys, "platform", "win32")
    monkeypatch.setattr(handbrake.config, "bundled_dirs", lambda: [tmp_path, internal])
    monkeypatch.setenv("PATH", str(tmp_path / "elsewhere"))
    return tmp_path


@pytest.mark.parametrize("drive", ["E:\\", "E:", "e:/"])
def test_windows_drive_without_libdvdcss_is_read_as_a_folder(windows, drive):
    """HandBrake cannot open a bare drive there: it reports no titles at all."""
    hb = str(windows / "_internal" / "HandBrakeCLI.exe")
    assert handbrake.disc_source(hb, drive).upper() == "E:\\VIDEO_TS"


@pytest.mark.parametrize("where", [".", "_internal", "elsewhere", "own"])
def test_windows_drive_with_libdvdcss_stays_a_drive(windows, where):
    """libdvdcss can only unlock the drive itself, never a folder on it."""
    (windows / where).mkdir(exist_ok=True)
    (windows / where / "libdvdcss-2.dll").touch()
    hb = str(windows / "own" / "HandBrakeCLI.exe")
    assert handbrake.disc_source(hb, "E:\\") == "E:\\"


def test_other_sources_are_left_alone(windows, monkeypatch):
    assert handbrake.disc_source("hb", "C:\\discs\\film.iso") == "C:\\discs\\film.iso"
    monkeypatch.setattr(handbrake.sys, "platform", "linux")
    assert handbrake.disc_source("hb", "/dev/sr0") == "/dev/sr0"


def test_windows_child_finds_the_dll_beside_the_app(windows):
    """The user puts the DLL beside Disc2Jelly.exe, HandBrakeCLI is in _internal."""
    dirs = handbrake.child_env()["PATH"].split(os.pathsep)
    assert dirs[0] == str(windows)
    assert dirs[-1] == str(windows / "elsewhere")


def test_surround_tracks_also_get_a_stereo_version_in_front() -> None:
    args = handbrake.audio_args([6, 2, 6])
    assert dict(zip(args[::2], args[1::2])) == {
        "--audio": "1,1,2,3,3",
        "--aencoder": "av_aac,copy,copy,av_aac,copy",
        "--mixdown": "stereo,none,none,stereo,none",
        "--ab": "192,auto,auto,192,auto",
    }


def test_a_title_without_known_audio_keeps_everything() -> None:
    assert handbrake.audio_args([]) == ["--all-audio", "--aencoder", "copy"]

"""Tests for app.main review fixes: SSE lifecycle, config coercion, 503/409."""
from __future__ import annotations

import asyncio
import json
import queue
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config, jobs as jobs_mod, main

BASE_URL = f"http://{main.HOST}:{main.PORT}"  # other Host headers are refused


# ------------------------------------------------------------------ SSE (#5)


class _FakeRequest:
    """Scripted is_disconnected(): returns False `false_count` times, then True."""

    def __init__(self, false_count: int) -> None:
        self._false_count = false_count

    async def is_disconnected(self) -> bool:
        if self._false_count > 0:
            self._false_count -= 1
            return False
        return True


@pytest.fixture(autouse=True)
def _mkvmerge_installed(monkeypatch):
    monkeypatch.setattr(main, "_find_mkvmerge", lambda cfg: "/usr/bin/mkvmerge")


def _fresh_manager(monkeypatch) -> jobs_mod.JobManager:
    mgr = jobs_mod.JobManager(cfg_getter=lambda: None)
    monkeypatch.setattr(main, "manager", mgr)
    return mgr


def test_sse_replay_live_then_disconnect_unsubscribes(monkeypatch):
    mgr = _fresh_manager(monkeypatch)
    mgr.publish({"job_id": "j1", "stage": "RIP", "status": "running",
                 "percent": 5.0, "detail": "ripping"})

    async def collect():
        resp = await main.events(_FakeRequest(false_count=1))
        chunks = []
        async for chunk in resp.body_iterator:
            chunks.append(chunk)
            if len(chunks) == 1:
                # Live event after the replay chunk went out.
                mgr.publish({"job_id": "j1", "stage": "ENCODE",
                             "status": "running", "percent": 10.0,
                             "detail": "encoding"})
        return chunks

    chunks = asyncio.run(collect())

    assert len(chunks) == 2
    first = json.loads(chunks[0].removeprefix("data: "))
    second = json.loads(chunks[1].removeprefix("data: "))
    assert first["stage"] == "RIP"      # replayed last-event
    assert second["stage"] == "ENCODE"  # live event
    assert mgr._subscribers == []       # promptly unsubscribed on disconnect


def test_sse_heartbeat_when_idle_then_disconnect(monkeypatch):
    mgr = _fresh_manager(monkeypatch)

    class EmptyQueue:
        def get(self, block=True, timeout=None):
            raise queue.Empty

    monkeypatch.setattr(mgr, "subscribe", lambda: EmptyQueue())

    async def collect():
        resp = await main.events(_FakeRequest(false_count=main.HEARTBEAT_S))
        chunks = []
        async for chunk in resp.body_iterator:
            chunks.append(chunk)
        return chunks

    chunks = asyncio.run(collect())
    assert chunks == [": heartbeat\n\n"]


# ----------------------------------------------------------- config PUT (#12)


def test_config_put_coerces_int_like_strings(monkeypatch):
    saved = {}
    monkeypatch.setattr(main, "_load_config", lambda: config.Config())
    monkeypatch.setattr(config, "save",
                        lambda cfg, path=None: saved.update(cfg=cfg))
    client = TestClient(main.app, base_url=BASE_URL)

    resp = client.put("/api/config", json={
        "hevc_quality": "25",
        "h264_quality": "21",
        "min_title_seconds": "700",
    })
    assert resp.status_code == 200, resp.text
    cfg = saved["cfg"]
    assert cfg.hevc_quality == 25 and type(cfg.hevc_quality) is int
    assert cfg.h264_quality == 21 and type(cfg.h264_quality) is int
    assert cfg.min_title_seconds == 700 and type(cfg.min_title_seconds) is int


def test_config_put_rejects_non_numeric_quality(monkeypatch):
    monkeypatch.setattr(main, "_load_config", lambda: config.Config())
    client = TestClient(main.app, base_url=BASE_URL)
    resp = client.put("/api/config", json={"hevc_quality": "banana"})
    assert resp.status_code == 400
    assert resp.json()["ok"] is False


def test_config_put_rejects_a_blank_destination_kind(monkeypatch):
    """An empty kind reads as "local" downstream — never accept it silently."""
    saved = {}
    monkeypatch.setattr(main, "_load_config",
                        lambda: config.Config(destination_kind="webdav"))
    monkeypatch.setattr(config, "save",
                        lambda cfg, path=None: saved.update(cfg=cfg))
    client = TestClient(main.app, base_url=BASE_URL)

    resp = client.put("/api/config", json={"destination_kind": ""})
    assert resp.status_code == 400
    assert "destination_kind" in resp.json()["error"]
    assert not saved, "a rejected save must not reach disk"


def test_config_put_rejects_an_unusable_library_root(monkeypatch):
    """A root that sanitises to nothing would silently fall back to the default."""
    monkeypatch.setattr(main, "_load_config", lambda: config.Config())
    client = TestClient(main.app, base_url=BASE_URL)

    resp = client.put("/api/config", json={"movies_root": "  "})
    assert resp.status_code == 400
    assert "movies_root" in resp.json()["error"]

    resp = client.put("/api/config", json={"naming_style": "fancy"})
    assert resp.status_code == 400
    assert "naming_style" in resp.json()["error"]


def test_config_put_accepts_a_nested_root(monkeypatch):
    saved = {}
    monkeypatch.setattr(main, "_load_config", lambda: config.Config())
    monkeypatch.setattr(config, "save",
                        lambda cfg, path=None: saved.update(cfg=cfg))
    client = TestClient(main.app, base_url=BASE_URL)

    resp = client.put("/api/config", json={
        "movies_root": "movies", "shows_root": "series", "naming_style": "plain",
    })
    assert resp.status_code == 200, resp.text
    assert saved["cfg"].shows_root == "series"
    assert saved["cfg"].naming_style == "plain"


def test_build_targets_uses_the_configured_layout(monkeypatch):
    """The settings must reach the path builder, not just the config file."""
    monkeypatch.setattr(main, "_load_config", lambda: config.Config(
        movies_root="movies", shows_root="series", naming_style="plain"))

    body = main.JobCreate(
        drive="/dev/sr0", kind="series", title="Dr. House", year=2004,
        tmdb_id=1408, profile="hevc", titles=[],
        episodes=[main.EpisodeAssignment(
            title_index=1, season=1, episode=5, name="Damned If You Do")],
    )
    targets = main._build_targets(body)
    assert targets[0].relpath == (
        "series/Dr. House (2004)/Season 01/Dr. House (2004) - S01E05.mkv")

    movie = main.JobCreate(drive="/dev/sr0", kind="movie", title="The Matrix",
                           year=1999, tmdb_id=603, profile="hevc", titles=[15])
    assert main._build_targets(movie)[0].relpath == (
        "movies/The Matrix (1999)/The Matrix (1999).mkv")


def test_config_put_400_states_the_reason(monkeypatch):
    """A rejected save must say what was wrong, not just fail.

    The UI showed a bare "Request failed (400)" because the validation
    response carried only "errors" while the client read "error".
    """
    monkeypatch.setattr(main, "_load_config", lambda: config.Config())
    client = TestClient(main.app, base_url=BASE_URL)
    resp = client.put("/api/config", json={"encoder": "", "hevc_quality": 99})
    assert resp.status_code == 400
    body = resp.json()
    assert "encoder" in body["error"] and "hevc_quality" in body["error"]
    assert body["errors"] == body["error"].split("; ")


# ------------------------------------------------------- duplicate 409 (#15)


def test_duplicate_job_rejected_409(monkeypatch):
    mgr = _fresh_manager(monkeypatch)
    monkeypatch.setattr(mgr, "has_active_duplicate", lambda d, t: True)
    client = TestClient(main.app, base_url=BASE_URL)
    resp = client.post("/api/jobs", json={
        "drive": "disc:0", "titles": [1], "title": "Some Movie",
    })
    assert resp.status_code == 409
    assert resp.json()["error"] == "This disc is already being ripped"


# ------------------------------------------------------- DVD-only API surface


def _cfg(**kw):
    return config.Config(**kw)


def test_drives_needs_no_makemkv(monkeypatch):
    """Drive enumeration is OS-level now; HandBrake is not even required."""
    from app import drives as drives_mod

    monkeypatch.setattr(main, "_load_config", lambda: _cfg())
    monkeypatch.setattr(
        drives_mod, "list_drives",
        lambda: [drives_mod.Drive(device="/dev/sr0", label="THE_MATRIX", has_disc=True)],
    )
    resp = TestClient(main.app, base_url=BASE_URL).get("/api/drives")
    assert resp.status_code == 200
    assert resp.json() == [
        {"device": "/dev/sr0", "label": "THE_MATRIX", "has_disc": True}
    ]


def test_titles_503_when_handbrake_missing(monkeypatch):
    monkeypatch.setattr(main, "_load_config", lambda: _cfg())
    monkeypatch.setattr(main, "_find_handbrake", lambda cfg: None)
    resp = TestClient(main.app, base_url=BASE_URL).get("/api/titles", params={"device": "/dev/sr0"})
    assert resp.status_code == 503
    assert "HandBrake" in resp.json()["error"]


def test_titles_scans_the_named_device(monkeypatch):
    from app import scan as scan_mod

    seen = {}

    def fake_scan(hb, device, min_seconds):
        seen["device"] = device
        seen["min_seconds"] = min_seconds
        return [scan_mod.Title(1, "T", 3486, 7, None, None)]

    monkeypatch.setattr(main, "_load_config", lambda: _cfg(min_title_seconds=300))
    monkeypatch.setattr(main, "_find_handbrake", lambda cfg: "/usr/bin/HandBrakeCLI")
    monkeypatch.setattr(scan_mod, "scan_titles", fake_scan)

    resp = TestClient(main.app, base_url=BASE_URL).get("/api/titles", params={"device": "/dev/sr0"})
    assert resp.status_code == 200
    assert seen == {"device": "/dev/sr0", "min_seconds": 300}
    assert resp.json()[0]["duration_s"] == 3486


def test_disc_hint_classifies_a_series_label(monkeypatch):
    monkeypatch.setattr(main, "_load_config", lambda: _cfg())
    resp = TestClient(main.app, base_url=BASE_URL).get(
        "/api/disc/hint", params={"label": "Breaking Bad: Season 1: Disc 1"}
    )
    assert resp.json() == {
        "kind": "series", "title": "Breaking Bad", "season": 1, "disc": 1
    }


def test_tmdb_search_tv(monkeypatch):
    from app import metadata as md

    monkeypatch.setattr(main, "_load_config", lambda: _cfg(tmdb_api_key="k"))
    monkeypatch.setattr(
        md, "search_shows",
        lambda key, q: [md.ShowMatch(1396, "Breaking Bad", "Breaking Bad", 2008, "")],
    )
    resp = TestClient(main.app, base_url=BASE_URL).get("/api/tmdb/search", params={"q": "bb", "kind": "tv"})
    assert resp.status_code == 200
    assert resp.json()[0]["name"] == "Breaking Bad"


def test_tmdb_season_episodes(monkeypatch):
    from app import metadata as md

    monkeypatch.setattr(main, "_load_config", lambda: _cfg(tmdb_api_key="k"))
    monkeypatch.setattr(
        md, "season_episodes",
        lambda key, tid, season: [md.EpisodeInfo(1, 1, "Pilot")],
    )
    resp = TestClient(main.app, base_url=BASE_URL).get("/api/tmdb/tv/1396/season/1")
    assert resp.status_code == 200
    assert resp.json() == [{"season": 1, "episode": 1, "name": "Pilot"}]


def test_tmdb_uses_the_baked_key_when_none_is_configured(monkeypatch):
    from app import metadata as md

    monkeypatch.setattr(main, "_load_config", lambda: _cfg(tmdb_api_key=""))
    monkeypatch.setattr(md, "DEFAULT_TMDB_API_KEY", "baked")
    monkeypatch.setattr(md, "search_movies", lambda key, q: [] if key == "baked" else 1 / 0)
    resp = TestClient(main.app, base_url=BASE_URL).get("/api/tmdb/search", params={"q": "x"})
    assert resp.status_code == 200


def test_movie_job_builds_a_movie_relpath(monkeypatch):
    mgr = _fresh_manager(monkeypatch)
    monkeypatch.setattr(main, "_load_config", lambda: _cfg())
    resp = TestClient(main.app, base_url=BASE_URL).post("/api/jobs", json={
        "drive": "/dev/sr0", "kind": "movie", "titles": [1],
        "title": "The Matrix", "year": 1999, "tmdb_id": 603,
    })
    assert resp.status_code == 201
    assert resp.json()["targets"] == [{
        "title_index": 1,
        "relpath": "Movies/The Matrix (1999) [tmdbid-603]/"
                   "The Matrix (1999) [tmdbid-603].mkv",
    }]


def test_extra_movie_titles_are_disambiguated(monkeypatch):
    _fresh_manager(monkeypatch)
    monkeypatch.setattr(main, "_load_config", lambda: _cfg())
    resp = TestClient(main.app, base_url=BASE_URL).post("/api/jobs", json={
        "drive": "/dev/sr0", "kind": "movie", "titles": [1, 5],
        "title": "Two Part", "year": None,
    })
    rels = [t["relpath"] for t in resp.json()["targets"]]
    assert rels == [
        "Movies/Two Part/Two Part.mkv",
        "Movies/Two Part/Two Part - Title 2.mkv",
    ]


def test_series_job_builds_episode_relpaths(monkeypatch):
    _fresh_manager(monkeypatch)
    monkeypatch.setattr(main, "_load_config", lambda: _cfg())
    resp = TestClient(main.app, base_url=BASE_URL).post("/api/jobs", json={
        "drive": "/dev/sr0", "kind": "series", "title": "Breaking Bad",
        "year": 2008, "tmdb_id": 1396,
        "episodes": [
            {"title_index": 1, "season": 1, "episode": 1, "name": "Pilot"},
            {"title_index": 2, "season": 1, "episode": 2, "name": "Cat's in the Bag..."},
        ],
    })
    assert resp.status_code == 201
    rels = [t["relpath"] for t in resp.json()["targets"]]
    assert rels == [
        "Shows/Breaking Bad (2008) [tmdbid-1396]/Season 01/Breaking Bad S01E01 - Pilot.mkv",
        "Shows/Breaking Bad (2008) [tmdbid-1396]/Season 01/"
        "Breaking Bad S01E02 - Cat's in the Bag....mkv",
    ]


def test_series_job_requires_episodes(monkeypatch):
    _fresh_manager(monkeypatch)
    monkeypatch.setattr(main, "_load_config", lambda: _cfg())
    resp = TestClient(main.app, base_url=BASE_URL).post("/api/jobs", json={
        "drive": "/dev/sr0", "kind": "series", "title": "Breaking Bad",
        "episodes": [],
    })
    assert resp.status_code == 400


def test_series_job_rejects_a_repeated_episode_number(monkeypatch):
    """Two titles on the same slot would silently overwrite each other."""
    _fresh_manager(monkeypatch)
    monkeypatch.setattr(main, "_load_config", lambda: _cfg())
    resp = TestClient(main.app, base_url=BASE_URL).post("/api/jobs", json={
        "drive": "/dev/sr0", "kind": "series", "title": "Breaking Bad",
        "year": 2008, "tmdb_id": 1396,
        "episodes": [
            {"title_index": 1, "season": 1, "episode": 3, "name": "A"},
            {"title_index": 2, "season": 1, "episode": 3, "name": "B"},
        ],
    })
    assert resp.status_code == 400
    assert "assigned twice" in resp.json()["error"]


def test_series_job_allows_one_title_in_two_episode_slots(monkeypatch):
    """A double-length title legitimately covers two episodes."""
    _fresh_manager(monkeypatch)
    monkeypatch.setattr(main, "_load_config", lambda: _cfg())
    resp = TestClient(main.app, base_url=BASE_URL).post("/api/jobs", json={
        "drive": "/dev/sr0", "kind": "series", "title": "Breaking Bad",
        "year": 2008, "tmdb_id": 1396,
        "episodes": [
            {"title_index": 4, "season": 1, "episode": 1, "name": "A"},
            {"title_index": 4, "season": 1, "episode": 2, "name": "B"},
        ],
    })
    assert resp.status_code == 201


def test_series_job_allows_the_same_number_in_different_seasons(monkeypatch):
    _fresh_manager(monkeypatch)
    monkeypatch.setattr(main, "_load_config", lambda: _cfg())
    resp = TestClient(main.app, base_url=BASE_URL).post("/api/jobs", json={
        "drive": "/dev/sr0", "kind": "series", "title": "Breaking Bad",
        "year": 2008, "tmdb_id": 1396,
        "episodes": [
            {"title_index": 1, "season": 1, "episode": 1, "name": "A"},
            {"title_index": 2, "season": 2, "episode": 1, "name": "B"},
        ],
    })
    assert resp.status_code == 201


def test_health_reports_handbrake_and_destination(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "_load_config",
                        lambda: _cfg(destination_kind="local", local_path=str(tmp_path)))
    monkeypatch.setattr(main, "_find_handbrake", lambda cfg: "/usr/bin/HandBrakeCLI")
    body = TestClient(main.app, base_url=BASE_URL).get("/api/health").json()
    assert body["binaries"] == {"handbrake": True, "mkvmerge": True}
    assert body["mkvmerge_hint"] == ""
    assert "makemkv" not in body["binaries"]
    assert body["destination_ok"] is True


# ------------------------------------------------------------------ libdvdcss


def test_health_reports_libdvdcss_presence(monkeypatch):
    monkeypatch.setattr(main, "_load_config", lambda: _cfg())
    monkeypatch.setattr(main, "_find_handbrake", lambda cfg: "/usr/bin/HandBrakeCLI")
    monkeypatch.setattr(main, "_dvdcss_state", lambda: (False, "put the DLL in X"))
    body = TestClient(main.app, base_url=BASE_URL).get("/api/health").json()
    assert body["dvdcss_ok"] is False
    assert body["dvdcss_hint"] == "put the DLL in X"
    assert body["ok"] is False  # encrypted DVDs cannot be read without it


def test_health_carries_no_hint_when_libdvdcss_is_present(monkeypatch):
    monkeypatch.setattr(main, "_load_config", lambda: _cfg())
    monkeypatch.setattr(main, "_find_handbrake", lambda cfg: "/usr/bin/HandBrakeCLI")
    monkeypatch.setattr(main, "_dvdcss_state", lambda: (True, ""))
    body = TestClient(main.app, base_url=BASE_URL).get("/api/health").json()
    assert body["dvdcss_ok"] is True
    assert body["dvdcss_hint"] == ""


def test_there_is_no_libdvdcss_install_endpoint():
    """VideoLAN ships source only, so the app can never fetch it."""
    resp = TestClient(main.app, base_url=BASE_URL).post("/api/setup/libdvdcss")
    assert resp.status_code == 404


def test_dvdcss_state_detects_the_system_library(monkeypatch):
    """Regression: _dvdcss_state must not swallow a NameError and report False."""
    from app import dvdcss

    monkeypatch.setattr(dvdcss, "is_available", lambda bundled=None, extra_dirs=None: True)
    assert main._dvdcss_state() == (True, "")


def test_dvdcss_state_passes_the_bundled_dir_into_the_hint(monkeypatch):
    from app import config, dvdcss

    monkeypatch.setattr(config, "bundled_dir", lambda: Path("/opt/disc2jelly"))
    monkeypatch.setattr(dvdcss, "is_available", lambda bundled=None, extra_dirs=None: False)
    monkeypatch.setattr(dvdcss, "hint", lambda bundled=None: f"folder={bundled}")
    ok, hint = main._dvdcss_state()
    assert ok is False
    # str(Path(...)) is "\opt\disc2jelly" on Windows: compare against the
    # platform's own rendering, not a POSIX literal.
    assert hint == f"folder={Path('/opt/disc2jelly')}"


def test_dvdcss_state_survives_a_broken_backend(monkeypatch):
    from app import dvdcss

    def boom(*_a, **_k):
        raise RuntimeError("no ctypes")

    monkeypatch.setattr(dvdcss, "is_available", boom)
    ok, hint = main._dvdcss_state()
    assert ok is False
    assert "no ctypes" in hint


# ------------------------------------------------- drive in use, host header


def test_titles_is_refused_while_the_drive_is_encoding(monkeypatch):
    mgr = _fresh_manager(monkeypatch)
    monkeypatch.setattr(mgr, "is_reading", lambda device: device == "/dev/sr0")
    resp = TestClient(main.app, base_url=BASE_URL).get(
        "/api/titles", params={"device": "/dev/sr0"})
    assert resp.status_code == 409


def test_foreign_host_header_is_refused():
    """DNS rebinding: a web page pointing its own name at 127.0.0.1."""
    client = TestClient(main.app, base_url="http://evil.example:8642")
    assert client.get("/api/config").status_code == 400


# ------------------------------------------------------------- TMDb queries


@pytest.mark.parametrize(("typed", "hits", "expected"), [
    # A person's text goes out untouched ...
    ("Blade Runner 2049", {"Blade Runner 2049"}, ["Blade Runner 2049"]),
    # ... and falls back to the cleaned form only when that finds nothing.
    ("Breaking Bad: Season 1", set(), ["Breaking Bad: Season 1", "Breaking Bad"]),
    # Disc labels are cleaned right away.
    ("THE_MATRIX_16X9", set(), ["The Matrix"]),
])
def test_tmdb_search_query_cleaning(monkeypatch, typed, hits, expected):
    from app import metadata as md

    asked: list[str] = []

    def search(key, q):
        asked.append(q)
        return [md.MovieMatch(1, q, q, None, "")] if q in hits else []

    monkeypatch.setattr(main, "_load_config", lambda: _cfg(tmdb_api_key="k"))
    monkeypatch.setattr(md, "search_movies", search)
    TestClient(main.app, base_url=BASE_URL).get("/api/tmdb/search", params={"q": typed})
    assert asked == expected


# ------------------------------------------------- mkvmerge, retry, discard


def test_no_rip_starts_without_mkvmerge(monkeypatch):
    mgr = _fresh_manager(monkeypatch)
    monkeypatch.setattr(main, "_find_mkvmerge", lambda cfg: None)
    client = TestClient(main.app, base_url=BASE_URL)
    resp = client.post("/api/jobs", json={"drive": "/dev/sr0", "title": "X", "titles": [1]})
    assert resp.status_code == 503
    assert "mkvmerge" in resp.json()["error"]
    assert mgr.list_jobs() == []
    health = client.get("/api/health").json()
    assert health["ok"] is False
    assert "mkvmerge" in health["mkvmerge_hint"]


@pytest.mark.parametrize("action", ["retry", "discard"])
def test_retry_and_discard_routes(monkeypatch, action):
    mgr = _fresh_manager(monkeypatch)
    client = TestClient(main.app, base_url=BASE_URL)
    assert client.post(f"/api/jobs/nope/{action}").status_code == 404
    job = mgr.create_job("/dev/sr0", [], None, "X", None, "hevc")
    assert client.post(f"/api/jobs/{job.id}/{action}").json() == {"ok": False}


def test_second_start_opens_the_running_app(monkeypatch):
    """It must not touch the work folder the first one is encoding into."""
    mgr = _fresh_manager(monkeypatch)
    opened = []
    monkeypatch.setattr(main, "_already_running", lambda: True)
    monkeypatch.setattr(main.webbrowser, "open", opened.append)
    monkeypatch.setattr(mgr, "start", lambda: pytest.fail("must not start"))
    main.main()
    assert opened == [f"{BASE_URL}/"]

"""Guards for the frozen Windows build.

These failures only surface after a full PyInstaller + Inno Setup run on a
Windows machine, which is far too slow a feedback loop — so pin the two
things that broke: the entry script, and the wizard defaults plumbing.
"""

from __future__ import annotations

import importlib.util
import os
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
BUILD = REPO / "build"
SPEC = (BUILD / "disc2jelly.spec").read_text(encoding="utf-8")
ISS = (BUILD / "disc2jelly.iss").read_text(encoding="utf-8")
PS1 = (BUILD / "build_windows.ps1").read_text(encoding="utf-8")
GEN = (BUILD / "gen_wizard_defaults.py").read_text(encoding="utf-8")


def _load_run_app():
    path = REPO / "disc2jelly" / "run_app.py"
    spec = importlib.util.spec_from_file_location("run_app", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_run_app_exposes_main():
    assert callable(_load_run_app().main)


def test_missing_std_streams_are_replaced(monkeypatch):
    """console=False builds start with sys.stdout/stderr None (isatty crash)."""
    run_app = _load_run_app()
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    run_app._ensure_std_streams()

    try:
        # The point is that isatty() answers at all — uvicorn's log formatter
        # calls it and died on None. What it answers is the platform's
        # business: NUL on Windows is a character device and reports True,
        # /dev/null reports False.
        assert isinstance(sys.stdout.isatty(), bool)
        assert isinstance(sys.stderr.isatty(), bool)
        print("writable")  # what a bare print in the frozen app would do
    finally:
        for stream in (sys.stdout, sys.stderr):
            stream.close()


def test_entry_script_is_the_launcher_not_the_package_module():
    """app/main.py as entry script runs as __main__: its relative imports die."""
    assert '"run_app.py"' in SPEC
    assert '"app" / "main.py"' not in SPEC


def test_lazily_imported_app_modules_are_hidden_imports():
    for module in ("app.config", "app.jobs", "app.metadata", "app.webdav",
                   "app.destination", "app.drives", "app.dvdcss",
                   "app.handbrake", "app.remux", "app.scan"):
        assert f'"{module}"' in SPEC, f"{module} missing from hiddenimports"


def test_uvicorn_is_handed_the_app_object():
    """An import string re-imports the module, orphaning the started manager."""
    main_py = (REPO / "disc2jelly" / "app" / "main.py").read_text(encoding="utf-8")
    assert "uvicorn.Config(app," in main_py
    assert 'uvicorn.run("' not in main_py


def test_installer_honours_the_configured_destination_kind():
    assert "DefaultDestinationKind" in ISS
    assert "DefaultDestinationKind" in GEN


def test_missing_build_config_is_reported():
    assert "No build_config.toml" in PS1


def test_installer_omits_empty_values_from_install_defaults():
    """A blank wizard box must not overwrite a baked-in default with ""."""
    assert "procedure AddPair" in ISS
    assert "if Value = '' then" in ISS
    # the old unconditional JSON literal, which always emitted every key
    assert '\'  "webdav_url": "\'' not in ISS


def test_wizard_skips_pages_that_have_nothing_left_to_ask():
    assert "CredentialsAreComplete" in ISS
    assert "FullyConfigured" in ISS
    for page in ("DestPage.ID", "LocalPage.ID", "WebdavPage.ID"):
        assert page in ISS


def test_wizard_defaults_come_from_a_file_not_the_command_line():
    """A /D switch would put the WebDAV password in the process list."""
    assert "wizard_defaults.isi" in ISS
    assert "gen_wizard_defaults.py" in PS1
    assert "/DDefault" not in PS1


def test_generated_wizard_defaults_are_gitignored():
    """It can hold a password; it must never be committed."""
    ignored = (REPO / ".gitignore").read_text(encoding="utf-8")
    assert "build/wizard_defaults.isi" in ignored


def test_linux_launcher_is_executable_and_windows_launcher_is_crlf():
    """README says ./start_linux.sh; cmd.exe misparses LF-only batch files."""
    if sys.platform != "win32":
        assert os.access(REPO / "disc2jelly" / "start_linux.sh", os.X_OK)
    assert "*.bat text eol=crlf" in (REPO / ".gitattributes").read_text()


def test_installer_comments_contain_no_braces():
    """Pascal comments do not nest: "{ see {userdocs} }" ends at the first "}"."""
    code = ISS.split("[Code]", 1)[1]
    without_strings = re.sub(r"'[^'\n]*'", "''", code)
    without_comments = re.sub(r"\{[^}]*\}", "", without_strings)
    assert "{" not in without_comments and "}" not in without_comments

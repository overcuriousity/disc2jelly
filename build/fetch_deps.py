#!/usr/bin/env python3
"""Download the third-party binaries the Windows installer bundles.

HandBrakeCLI and mkvmerge (MKVToolNix): GPLv2, redistributable, and invoked as
separate processes so there is no linking concern with Disc2Jelly's own GPL-3.0.
Their licence texts are shipped alongside.

libdvdcss is deliberately NOT fetched here, and cannot be: VideoLAN publishes
it as source only. The user installs it themselves; the app detects it and
explains how (see disc2jelly/app/dvdcss.py).

Downloads are refused unless the archive matches a pinned SHA-256. To pin a
new release, bump VERSION and run:

    python build/fetch_deps.py --print-hashes

then paste the printed digests into the *_SHA256 constants below.
"""

from __future__ import annotations

import argparse
import hashlib
import ssl
import sys
import urllib.error
import urllib.request
import zipfile
from io import BytesIO
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
VENDOR_DIR = REPO_ROOT / "disc2jelly" / "vendor"

HANDBRAKE_VERSION = "1.12.0"
HANDBRAKE_URL = (
    f"https://github.com/HandBrake/HandBrake/releases/download/"
    f"{HANDBRAKE_VERSION}/HandBrakeCLI-{HANDBRAKE_VERSION}-win-x86_64.zip"
)
# Re-pin after a version bump: python build/fetch_deps.py --print-hashes
HANDBRAKE_SHA256 = "1b2e6b7dbd78e434d681a5171f779358ea0b4b73392fc182804c146bd37af4b7"

MKVTOOLNIX_VERSION = "99.0"
MKVTOOLNIX_URL = (
    f"https://mkvtoolnix.download/windows/releases/{MKVTOOLNIX_VERSION}/"
    f"mkvtoolnix-64-bit-{MKVTOOLNIX_VERSION}.zip"
)
# Upstream publishes sha256sums.txt next to the archive.
MKVTOOLNIX_SHA256 = "9929554403e1ed920baa708a0f77967816f5f1c02de0b44ae320d6f8c367e876"

# GPLv2 licence texts inside the archive. HandBrakeCLI is redistributed by the
# installer, so these have to travel with it. disc2jelly.spec collects them
# from the vendor directory by these names.
LICENCE_MEMBERS = {"doc/COPYING": "COPYING", "doc/LICENSE": "LICENSE"}

TIMEOUT_S = 300


def _ssl_context() -> ssl.SSLContext:
    """Verified TLS context, preferring certifi's CA bundle.

    Python on Windows verifies against the Windows ROOT store, which on a
    fresh or locked-down machine can lack the issuing chain — the download
    then dies with CERTIFICATE_VERIFY_FAILED. certifi arrives with requests
    (requirements.txt) and carries the roots itself. Verification is never
    disabled: the pinned SHA-256 guards content, not transport.
    """
    try:
        import certifi
    except ImportError:
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


def fetch(url: str) -> bytes:
    print(f"downloading {url}")
    try:
        with urllib.request.urlopen(
            url, timeout=TIMEOUT_S, context=_ssl_context()
        ) as resp:
            return resp.read()
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, ssl.SSLCertVerificationError):
            raise SystemExit(
                f"TLS verification failed for {url}: {reason}\n"
                f"Install certifi (`python -m pip install certifi`) so this "
                f"script uses its CA bundle. If it is already installed, a "
                f"TLS-inspecting proxy or antivirus is rewriting the "
                f"connection — export SSL_CERT_FILE pointing at its root "
                f"certificate, or download the archive in a browser and pass "
                f"it to this script with --archive or "
                f"--mkvtoolnix-archive <path> (the pinned checksum is still "
                f"enforced)."
            ) from exc
        raise SystemExit(f"download failed for {url}: {reason}") from exc


def verify(payload: bytes, expected: str, what: str, allow_unpinned: bool) -> None:
    digest = hashlib.sha256(payload).hexdigest()
    if not expected:
        message = (
            f"{what} is not pinned to a checksum. Run "
            f"`python build/fetch_deps.py --print-hashes` and paste the digest "
            f"into fetch_deps.py, or pass --allow-unpinned to skip this check."
        )
        if not allow_unpinned:
            raise SystemExit(f"refusing to build: {message}")
        print(f"WARNING: {message}")
        return
    if digest != expected:
        raise SystemExit(
            f"{what} checksum mismatch:\n  expected {expected}\n  got      {digest}"
        )
    print(f"{what} checksum OK")


def install_handbrake(payload: bytes, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(BytesIO(payload)) as zf:
        members = {n.lower(): n for n in zf.namelist()}
        names = [n for n in zf.namelist() if n.lower().endswith("handbrakecli.exe")]
        if not names:
            raise SystemExit("HandBrakeCLI.exe not found in the downloaded archive")
        target = dest / "HandBrakeCLI.exe"
        target.write_bytes(zf.read(names[0]))
        print(f"installed {target}")

        # Shipping a GPLv2 binary without its licence is not an option.
        found = False
        for member, filename in LICENCE_MEMBERS.items():
            actual = members.get(member.lower())
            if actual is None:
                continue
            (dest / filename).write_bytes(zf.read(actual))
            print(f"installed {dest / filename}")
            found = True
        if not found:
            raise SystemExit(
                "no licence file found in the HandBrakeCLI archive; refusing to "
                "redistribute a GPLv2 binary without one"
            )


def install_mkvmerge(payload: bytes, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(BytesIO(payload)) as zf:
        by_name = {n.lower().rsplit("/", 1)[-1]: n for n in zf.namelist()}
        if "mkvmerge.exe" not in by_name:
            raise SystemExit("mkvmerge.exe not found in the downloaded archive")
        licence = by_name.get("copying.txt") or by_name.get("copying")
        if licence is None:
            raise SystemExit(
                "no licence file found in the MKVToolNix archive; refusing to "
                "redistribute a GPLv2 binary without one"
            )
        for member, filename in ((by_name["mkvmerge.exe"], "mkvmerge.exe"),
                                 (licence, "MKVToolNix-COPYING.txt")):
            (dest / filename).write_bytes(zf.read(member))
            print(f"installed {dest / filename}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vendor-dir", type=Path, default=VENDOR_DIR)
    parser.add_argument("--print-hashes", action="store_true",
                        help="download and print digests, install nothing")
    parser.add_argument("--allow-unpinned", action="store_true",
                        help="proceed without a pinned checksum (not for release)")
    parser.add_argument("--archive", type=Path,
                        help="use this already-downloaded HandBrakeCLI zip "
                             "instead of downloading (still checksum-verified)")
    parser.add_argument("--mkvtoolnix-archive", type=Path,
                        help="the same for the MKVToolNix zip")
    args = parser.parse_args(argv)

    deps = [
        ("HandBrakeCLI", "HANDBRAKE_SHA256", HANDBRAKE_SHA256, HANDBRAKE_URL,
         args.archive, install_handbrake),
        ("MKVToolNix", "MKVTOOLNIX_SHA256", MKVTOOLNIX_SHA256, MKVTOOLNIX_URL,
         args.mkvtoolnix_archive, install_mkvmerge),
    ]
    for what, constant, expected, url, archive, install in deps:
        if archive:
            if not archive.is_file():
                raise SystemExit(f"archive not found: {archive}")
            print(f"using local archive {archive}")
            payload = archive.read_bytes()
        else:
            payload = fetch(url)
        if args.print_hashes:
            print(f"\n{constant} = \"{hashlib.sha256(payload).hexdigest()}\"")
            continue
        verify(payload, expected, f"{what} archive", args.allow_unpinned)
        install(payload, args.vendor_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())

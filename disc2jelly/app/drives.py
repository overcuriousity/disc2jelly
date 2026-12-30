"""Optical drive detection using OS facilities only — no external binary.

Replaces the MakeMKV ``DRV`` enumeration that used to live in disc.py.

Windows: kernel32 ``GetLogicalDrives`` / ``GetDriveTypeW`` (DRIVE_CDROM = 5) /
``GetVolumeInformationW``. The volume label doubles as the disc label, which is
what feeds the TMDb query.

Linux: ``/dev/sr*`` for the nodes, the ``CDROM_DRIVE_STATUS`` ioctl for media
presence (``/sys/block/<name>/size`` when the node cannot be opened),
``/dev/disk/by-label/`` symlinks for the label.

``list_drives`` never raises — a broken backend yields [] and the caller emits
the error event, matching the old disc.py contract.
"""

from __future__ import annotations

import ctypes
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

DRIVE_CDROM = 5
_LABEL_BUF_LEN = 261  # MAX_PATH + 1, per GetVolumeInformationW docs

DEV_ROOT = Path("/dev")
SYS_BLOCK = Path("/sys/block")
BY_LABEL = Path("/dev/disk/by-label")

# <linux/cdrom.h>
CDROM_DRIVE_STATUS = 0x5326
CDSL_CURRENT = 0x7FFFFFFF
CDS_NO_DISC, CDS_TRAY_OPEN, CDS_DRIVE_NOT_READY, CDS_DISC_OK = 1, 2, 3, 4

# Capacity the kernel's sr driver assumes when it cannot read one, i.e. when
# the tray is empty (drivers/scsi/sr.c). lsblk shows it as "1024M".
SR_PLACEHOLDER_SECTORS = 0x1FFFFF

SEM_FAILCRITICALERRORS = 0x0001


@dataclass
class Drive:
    device: str    # "D:\\" on Windows, "/dev/sr0" on Linux — passed to HandBrake -i
    label: str     # volume label of the inserted disc, "" if none
    has_disc: bool


# --- Linux -----------------------------------------------------------------


def _decode_udev_name(name: str) -> str:
    """Undo udev's \\xNN escaping ("BREAKING\\x20BAD" -> "BREAKING BAD")."""
    raw = re.sub(rb"\\x([0-9a-fA-F]{2})",
                 lambda m: bytes([int(m.group(1), 16)]), os.fsencode(name))
    return raw.decode("utf-8", errors="replace")


def _linux_labels(by_label: Path, devices: set[str]) -> dict[str, str]:
    """Reverse the by-label symlink farm into {resolved device path: label}."""
    out: dict[str, str] = {}
    try:
        entries = list(by_label.iterdir())
    except OSError:
        return out
    for entry in entries:
        try:
            target = str(entry.resolve())
        except OSError:
            continue
        if target in devices:
            out[target] = _decode_udev_name(entry.name)
    return out


def _linux_drive_status(node: Path) -> int | None:
    """CDROM_DRIVE_STATUS for `node`, None when it cannot be asked."""
    try:
        import fcntl  # POSIX only

        # O_NONBLOCK opens the drive even without a disc in it.
        fd = os.open(node, os.O_RDONLY | os.O_NONBLOCK)
    except (ImportError, OSError):
        return None
    try:
        return fcntl.ioctl(fd, CDROM_DRIVE_STATUS, CDSL_CURRENT)
    except OSError:
        return None
    finally:
        os.close(fd)


def _linux_has_media(sys_block: Path, node: Path) -> bool:
    status = _linux_drive_status(node)
    # "Not ready" means a disc is spinning up; an empty tray says NO_DISC.
    if status in (CDS_DISC_OK, CDS_DRIVE_NOT_READY):
        return True
    if status in (CDS_NO_DISC, CDS_TRAY_OPEN):
        return False
    try:
        size = int((sys_block / node.name / "size").read_text().strip())
    except (OSError, ValueError):
        return False
    return size > 0 and size != SR_PLACEHOLDER_SECTORS


def _list_drives_linux(
    dev_root: Path = DEV_ROOT,
    sys_block: Path = SYS_BLOCK,
    by_label: Path = BY_LABEL,
) -> list[Drive]:
    try:
        nodes = [p for p in dev_root.glob("sr*") if p.name[2:].isdigit()]
    except OSError:
        return []
    nodes.sort(key=lambda p: int(p.name[2:]))

    labels = _linux_labels(by_label, {str(p) for p in nodes})
    found: list[Drive] = []
    for node in nodes:
        has_disc = _linux_has_media(sys_block, node)
        found.append(
            Drive(
                device=str(node),
                label=labels.get(str(node), "") if has_disc else "",
                has_disc=has_disc,
            )
        )
    return found


# --- Windows ---------------------------------------------------------------


def _list_drives_windows(kernel32: object) -> list[Drive]:
    bits = kernel32.GetLogicalDrives()
    found: list[Drive] = []
    for i in range(26):
        if not bits & (1 << i):
            continue
        root = f"{chr(ord('A') + i)}:\\"
        if kernel32.GetDriveTypeW(root) != DRIVE_CDROM:
            continue
        name_buf = ctypes.create_unicode_buffer(_LABEL_BUF_LEN)
        fs_buf = ctypes.create_unicode_buffer(_LABEL_BUF_LEN)
        # Fails with ERROR_NOT_READY when the tray is empty — that is the
        # media-presence probe, not an error worth reporting.
        ok = kernel32.GetVolumeInformationW(
            root,
            name_buf,
            _LABEL_BUF_LEN,
            None,
            None,
            None,
            fs_buf,
            _LABEL_BUF_LEN,
        )
        found.append(
            Drive(
                device=root,
                label=name_buf.value if ok else "",
                has_disc=bool(ok),
            )
        )
    return found


def _windows_drives() -> list[Drive]:
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    # GetVolumeInformationW on an empty CD drive otherwise pops up a system
    # "insert a disc" message box.
    previous = ctypes.c_uint(0)
    kernel32.SetThreadErrorMode(SEM_FAILCRITICALERRORS, ctypes.byref(previous))
    try:
        return _list_drives_windows(kernel32)
    finally:
        kernel32.SetThreadErrorMode(previous.value, None)


# --- dispatch ---------------------------------------------------------------


def list_drives() -> list[Drive]:
    """Enumerate optical drives. Returns [] rather than raising."""
    try:
        if sys.platform == "win32":
            return _windows_drives()
        return _list_drives_linux()
    except OSError:
        return []

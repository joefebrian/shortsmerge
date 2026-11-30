"""Find input clips in one directory, non-recursive."""

from __future__ import annotations

import re
from pathlib import Path

VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi"}
_TEMP_SUFFIXES = (".tmp", ".temp", ".partial", ".part", ".crdownload")


def is_ignored_name(name: str) -> bool:
    """Hidden files, editor temp files, and this tool's in-progress outputs."""
    if not name or name.startswith(".") or name.startswith("~"):
        return True
    lower = name.lower()
    if lower.endswith(_TEMP_SUFFIXES):
        return True
    if ".shortsmerge." in lower:
        return True
    return False


def natural_key(path: Path) -> tuple:
    """Sort key that orders clip2 before clip10. Case-insensitive, unicode-aware."""
    name = path.name.casefold()
    pieces: list[tuple] = []
    for part in re.split(r"(\d+)", name):
        if part.isdigit():
            pieces.append((0, int(part)))
        else:
            pieces.append((1, part))
    return (tuple(pieces), name)


def discover(directory: Path, exclude: set[Path] | None = None) -> list[Path]:
    """Return video files directly inside directory. Does not recurse."""
    skipped = {p.resolve() for p in (exclude or set())}
    found: list[Path] = []
    for entry in directory.iterdir():
        if not entry.is_file():
            continue
        if is_ignored_name(entry.name):
            continue
        if entry.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        resolved = entry.resolve()
        if resolved in skipped:
            continue
        found.append(resolved)
    return found


def list_subfolders(directory: Path, exclude: set[Path] | None = None) -> list[Path]:
    """Immediate subfolders, skipping hidden ones and any excluded directory."""
    skipped = {p.resolve() for p in (exclude or set())}
    found: list[Path] = []
    for entry in directory.iterdir():
        if not entry.is_dir():
            continue
        if is_ignored_name(entry.name):
            continue
        resolved = entry.resolve()
        if resolved in skipped:
            continue
        found.append(resolved)
    found.sort(key=natural_key)
    return found

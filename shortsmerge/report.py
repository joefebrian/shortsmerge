"""report.json and chapters.txt written next to the output."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path


def chapter_timestamp(seconds: float) -> str:
    """Whole seconds. MM:SS under one hour, HH:MM:SS at and above one hour."""
    total = int(math.floor(max(0.0, seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if total >= 3600:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def chapters_text(rows: list[tuple[float, str]]) -> str:
    """rows are (start seconds, filename stem)."""
    lines = [f"{chapter_timestamp(start)} {stem}" for start, stem in rows]
    return "\n".join(lines) + ("\n" if lines else "")


def write_chapters(path: Path, rows: list[tuple[float, str]]) -> None:
    _atomic_write(path, chapters_text(rows))


def write_report(path: Path, payload: dict) -> None:
    _atomic_write(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def _atomic_write(path: Path, text: str) -> None:
    partial = Path(str(path) + ".partial")
    partial.write_text(text, encoding="utf-8")
    os.replace(partial, path)


def report_path_for(output: Path) -> Path:
    return Path(str(output) + ".report.json")


def chapters_path_for(output: Path) -> Path:
    return Path(str(output) + ".chapters.txt")

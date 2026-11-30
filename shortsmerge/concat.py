"""Concatenate normalized intermediates. Video is stream-copied."""

from __future__ import annotations

from pathlib import Path

from shortsmerge.ffmpeg_util import loglevel, run_command


def escape_concat_path(path: Path) -> str:
    """Escape a path for an ffconcat single-quoted file line."""
    text = path.resolve().as_posix()
    return text.replace("'", r"'\''")


def concat_list_body(paths: list[Path]) -> str:
    lines = ["ffconcat version 1.0"]
    for path in paths:
        lines.append("file '" + escape_concat_path(path) + "'")
    return "\n".join(lines) + "\n"


def write_concat_list(paths: list[Path], dest: Path) -> None:
    dest.write_text(concat_list_body(paths), encoding="utf-8")


def concat_to(list_path: Path, dest: Path, *, verbose: bool, timeout: float) -> None:
    """One ffmpeg pass: copy video, encode audio to AAC once, faststart."""
    args = [
        "ffmpeg", "-hide_banner", "-nostdin", "-y",
        "-loglevel", loglevel(verbose),
        "-f", "concat", "-safe", "0",
        "-i", str(list_path),
        "-map", "0:v:0", "-map", "0:a:0",
        "-c:v", "copy",
        "-af", "aresample=async=1:first_pts=0",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
        "-movflags", "+faststart",
        "-sn", "-dn",
        "-f", "mp4",
        str(dest),
    ]
    run_command(args, verbose=verbose, timeout=timeout)

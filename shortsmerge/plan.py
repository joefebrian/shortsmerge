"""Order clips, choose the output frame rate, and apply --max-duration."""

from __future__ import annotations

import random
from dataclasses import dataclass
from pathlib import Path

from shortsmerge.discover import natural_key
from shortsmerge.probe import ProbeInfo

FPS_CANDIDATES = (24, 25, 30, 50, 60)


@dataclass
class PlannedClip:
    probe: ProbeInfo
    start: float

    @property
    def duration(self) -> float:
        return self.probe.duration

    @property
    def end(self) -> float:
        return self.start + self.duration


def apply_order(paths: list[Path], order: str, seed: int | None) -> tuple[list[Path], int | None]:
    """Return paths in the requested order, and the seed actually used for random."""
    items = list(paths)
    if order == "mtime":
        items.sort(key=lambda path: (path.stat().st_mtime_ns, natural_key(path)))
        return items, None
    items.sort(key=natural_key)
    if order == "random":
        used = seed if seed is not None else random.SystemRandom().randrange(1, 2**31)
        random.Random(used).shuffle(items)
        return items, used
    return items, None


def snap_fps(fps: float) -> int:
    """Snap to the nearest of 24, 25, 30, 50, 60. Ties go to the higher rate."""
    return min(FPS_CANDIDATES, key=lambda candidate: (abs(candidate - fps), -candidate))


def choose_fps(clips: list[ProbeInfo]) -> int:
    """Pick the snapped rate that covers the most source duration.

    Ties go to the lower rate. Clips with an unknown frame rate do not vote.
    When nobody votes, the rate is 30.
    """
    totals = {candidate: 0.0 for candidate in FPS_CANDIDATES}
    voted = 0.0
    for clip in clips:
        if not clip.fps:
            continue
        totals[snap_fps(clip.fps)] += clip.duration
        voted += clip.duration
    if voted <= 0:
        return 30
    return min(FPS_CANDIDATES, key=lambda candidate: (-totals[candidate], candidate))


def limit_duration(clips: list[ProbeInfo], max_duration: float | None) -> tuple[list[ProbeInfo], int]:
    """Drop clips that would push the running total past max_duration.

    A clip is never trimmed. Returns the kept clips and how many were left out.
    """
    if max_duration is None:
        return list(clips), 0
    kept: list[ProbeInfo] = []
    total = 0.0
    for clip in clips:
        if total + clip.duration > max_duration + 1e-6:
            break
        kept.append(clip)
        total += clip.duration
    return kept, len(clips) - len(kept)


def with_start_times(clips: list[ProbeInfo]) -> list[PlannedClip]:
    planned: list[PlannedClip] = []
    start = 0.0
    for clip in clips:
        planned.append(PlannedClip(probe=clip, start=start))
        start += clip.duration
    return planned


def format_clock(seconds: float) -> str:
    """Plan-table timestamp. Hours appear only once the value reaches one hour."""
    if seconds < 0:
        seconds = 0.0
    hundredths = int(round(seconds * 100))
    total, centiseconds = divmod(hundredths, 100)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}.{centiseconds:02d}"


def print_plan(
    planned: list[PlannedClip],
    skipped: list[tuple[Path, str]],
    *,
    width: int,
    height: int,
    fps: float,
    fps_auto: bool,
    fit: str,
    encoder: str | None,
    jobs: int | None,
    omitted: int,
    seed: int | None,
) -> None:
    fps_label = f"{_num(fps)}" + (" (auto)" if fps_auto else "")
    enc = encoder or "auto"
    job_label = str(jobs) if jobs is not None else "auto"
    print(
        f"target {width}x{height}  fps {fps_label}  fit {fit}  encoder {enc}  jobs {job_label}",
        flush=True,
    )
    if seed is not None:
        print(f"seed {seed}", flush=True)
    print(f"{'#':>3}  {'start':>11}  {'dur':>8}  {'fps':>7}  {'size':>11}  {'audio':>5}  file", flush=True)
    for index, clip in enumerate(planned, start=1):
        probe = clip.probe
        rate = f"{probe.fps:.2f}" if probe.fps else "n/a"
        audio = "yes" if probe.has_audio else "no"
        size = f"{probe.width}x{probe.height}"
        print(
            f"{index:3d}  {format_clock(clip.start):>11}  {probe.duration:7.2f}s  {rate:>7}  "
            f"{size:>11}  {audio:>5}  {probe.path.name}",
            flush=True,
        )
    total = sum(clip.duration for clip in planned)
    print(
        f"included {len(planned)}  skipped {len(skipped)}  duration {total:.2f}s",
        flush=True,
    )
    if omitted:
        print(f"note: {omitted} clip(s) left out by --max-duration", flush=True)
    for path, reason in skipped:
        print(f"skipped  {path.name}  {reason}", flush=True)
    for clip in planned:
        for warning in clip.probe.warnings:
            print(f"warning: {clip.probe.path.name}: {warning}", flush=True)


def _num(value: float) -> str:
    if abs(value - round(value)) < 1e-6:
        return str(int(round(value)))
    return f"{value:.3f}"

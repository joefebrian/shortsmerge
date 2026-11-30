"""Normalize one clip to the shared intermediate format.

Audio stays PCM so AAC is applied once, at concat. -t DUR is used instead of
-shortest: -shortest cut the audio by up to 41 ms in testing.
"""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from shortsmerge.cache import cache_key, intermediate_path, partial_path
from shortsmerge.errors import AppError
from shortsmerge.ffmpeg_util import (
    FFmpegError,
    cancel_event,
    encoder_names,
    kill_children,
    loglevel,
    run_command,
)
from shortsmerge.probe import ProbeInfo, probe_durations

_encoder_choice: dict[str, str] = {}


@dataclass
class NormResult:
    intermediate: Path
    cache_hit: bool
    video_duration: float
    audio_duration: float


def format_fps(fps: float) -> str:
    if abs(fps - round(fps)) < 1e-6:
        return str(int(round(fps)))
    return f"{fps:.3f}".rstrip("0").rstrip(".")


def seconds_text(value: float) -> str:
    return f"{value:.6f}"


def gop_size(fps: float) -> int:
    """Closed GOP of 2 seconds."""
    return max(1, int(round(fps * 2)))


def video_filter(width: int, height: int, fps: float, fit: str) -> str:
    """Fit the (already autorotated) frame to the canvas, then force CFR yuv420p BT.709.

    The leading scale bakes sample aspect ratio. scale's force_original_aspect_ratio
    ignores SAR, and the filter `sar` variable is the post-autorotate value.
    """
    tail = (
        "setsar=1,fps="
        + format_fps(fps)
        + ",format=yuv420p,setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709"
    )
    prefix = "scale=trunc(iw*sar/2)*2:trunc(ih/2)*2,setsar=1"
    if fit == "pad":
        body = (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black"
        )
        return f"{prefix},{body},{tail}"
    if fit == "crop":
        body = (
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height}"
        )
        return f"{prefix},{body},{tail}"
    if fit == "blur":
        radius = max(1, min(30, min(width, height) // 8))
        return (
            f"{prefix},split[fg][bg];"
            f"[bg]scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},boxblur={radius}:2,eq=brightness=-0.08[bg];"
            f"[fg]scale={width}:{height}:force_original_aspect_ratio=decrease[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2,{tail}"
        )
    raise AppError(f"unknown fit mode {fit!r}", code=2)


def video_encoder_args(encoder: str, quality: int, gop: int) -> list[str]:
    if encoder == "libx264":
        return [
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", str(quality),
            "-g", str(gop),
            "-keyint_min", str(gop),
            "-sc_threshold", "0",
            "-pix_fmt", "yuv420p",
        ]
    if encoder == "h264_nvenc":
        return [
            "-c:v", "h264_nvenc",
            "-preset", "p4",
            "-tune", "hq",
            "-rc", "vbr",
            "-cq", str(quality),
            "-b:v", "0",
            "-g", str(gop),
            "-bf", "0",
            "-pix_fmt", "yuv420p",
        ]
    raise AppError(f"unknown encoder {encoder!r}", code=2)


def build_normalize_args(
    source: Path,
    dest: Path,
    *,
    width: int,
    height: int,
    fps: float,
    fit: str,
    duration: float,
    has_audio: bool,
    quality: int,
    encoder: str,
    verbose: bool,
) -> list[str]:
    dur = seconds_text(duration)
    args = [
        "ffmpeg", "-hide_banner", "-nostdin", "-y",
        "-loglevel", loglevel(verbose),
        "-i", str(source),
    ]
    if not has_audio:
        args += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
    args += [
        "-map", "0:v:0",
        "-map", "0:a:0" if has_audio else "1:a:0",
        "-vf", video_filter(width, height, fps, fit),
        "-af", f"aresample=48000,apad=whole_dur={dur}",
        "-t", dur,
    ]
    args += video_encoder_args(encoder, quality, gop_size(fps))
    args += [
        "-c:a", "pcm_s16le",
        "-ar", "48000",
        "-ac", "2",
        "-video_track_timescale", "90000",
        "-map_metadata", "-1",
        "-sn", "-dn",
        "-f", "mov",
        str(dest),
    ]
    return args


def resolve_encoder(choice: str, *, verbose: bool = False) -> str:
    """Pick one encoder for the whole process. auto falls back to libx264."""
    cached = _encoder_choice.get(choice)
    if cached:
        return cached
    names = encoder_names(verbose=verbose)
    if choice == "x264":
        if "libx264" not in names:
            raise AppError("libx264 is not available in this ffmpeg build.", code=2)
        chosen = "libx264"
    elif choice == "nvenc":
        if not _nvenc_works(names, verbose=verbose, announce=False):
            raise AppError(
                "h264_nvenc is not usable on this machine. Use --encoder x264 or --encoder auto.",
                code=2,
            )
        chosen = "h264_nvenc"
    elif choice == "auto":
        if _nvenc_works(names, verbose=verbose, announce=True):
            chosen = "h264_nvenc"
        elif "libx264" not in names:
            raise AppError("Neither h264_nvenc nor libx264 is available in this ffmpeg build.", code=2)
        else:
            chosen = "libx264"
    else:
        raise AppError(f"unknown encoder {choice!r}", code=2)
    _encoder_choice[choice] = chosen
    return chosen


def resolve_jobs(jobs: int | str, encoder: str) -> int:
    if jobs != "auto":
        count = int(jobs)
        if count < 1:
            raise AppError("--jobs must be a positive integer", code=2)
        return count
    if encoder == "h264_nvenc":
        return 2
    return max(1, (os.cpu_count() or 1) // 4)


def _nvenc_works(names: set[str], *, verbose: bool, announce: bool) -> bool:
    if "h264_nvenc" not in names:
        return False
    gop = gop_size(30)
    args = [
        "ffmpeg", "-hide_banner", "-nostdin", "-y",
        "-loglevel", loglevel(verbose),
        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=1",
        "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
        "-map", "0:v:0", "-map", "1:a:0",
        "-t", "1",
        *video_encoder_args("h264_nvenc", 20, gop),
        "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2",
        "-f", "null", "-",
    ]
    try:
        run_command(args, verbose=verbose, timeout=30)
    except FFmpegError:
        if announce:
            print(
                "note: h264_nvenc is listed but a 1-second test encode failed; using libx264",
                flush=True,
            )
        return False
    return True


def normalize_one(
    probe: ProbeInfo,
    dest: Path,
    *,
    width: int,
    height: int,
    fps: float,
    fit: str,
    quality: int,
    encoder: str,
    verbose: bool = False,
) -> NormResult:
    """Encode probe to dest, or return the cached file. Writes via a temp name."""
    if cancel_event.is_set():
        raise KeyboardInterrupt
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and dest.stat().st_size > 0:
        try:
            video, audio = probe_durations(dest, verbose=verbose)
        except FFmpegError:
            dest.unlink(missing_ok=True)
        else:
            return NormResult(dest, True, video, audio)

    partial = partial_path(dest)
    partial.unlink(missing_ok=True)
    args = build_normalize_args(
        probe.path,
        partial,
        width=width,
        height=height,
        fps=fps,
        fit=fit,
        duration=probe.duration,
        has_audio=probe.has_audio,
        quality=quality,
        encoder=encoder,
        verbose=verbose,
    )
    timeout = max(120.0, probe.duration * 60.0)
    try:
        run_command(args, verbose=verbose, timeout=timeout)
        os.replace(partial, dest)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    _test_delay()
    try:
        video, audio = probe_durations(dest, verbose=verbose)
    except FFmpegError:
        dest.unlink(missing_ok=True)
        raise
    return NormResult(dest, False, video, audio)


def _test_delay() -> None:
    """SHORTSMERGE_CLIP_DELAY sleeps after a successful encode so tests can interrupt."""
    raw = os.environ.get("SHORTSMERGE_CLIP_DELAY")
    if not raw:
        return
    try:
        seconds = float(raw)
    except ValueError as exc:
        raise AppError(f"SHORTSMERGE_CLIP_DELAY must be a number, got {raw!r}", code=2) from exc
    seconds = min(max(seconds, 0.0), 30.0)
    if seconds and cancel_event.wait(seconds):
        raise KeyboardInterrupt


def normalize_many(
    clips: list[ProbeInfo],
    cache: Path,
    *,
    width: int,
    height: int,
    fps: float,
    fit: str,
    quality: int,
    encoder: str,
    jobs: int,
    strict: bool,
    verbose: bool,
) -> tuple[list[tuple[ProbeInfo, NormResult, bool]], list[tuple[Path, str]]]:
    """Normalize clips in parallel. Repeats share one encode. Returns rows and encode skips.

    The bool on each row is the report cache_hit: a later repeat of a clip encoded
    earlier in this run counts as a hit.
    """
    cache.mkdir(parents=True, exist_ok=True)
    keys: list[str] = []
    for clip in clips:
        keys.append(
            cache_key(
                clip,
                width=width,
                height=height,
                fps=fps,
                fit=fit,
                quality=quality,
                encoder=encoder,
            )
        )
    unique: list[str] = []
    seen: set[str] = set()
    for key in keys:
        if key not in seen:
            seen.add(key)
            unique.append(key)
    probe_for = {}
    for clip, key in zip(clips, keys):
        probe_for.setdefault(key, clip)

    results: dict[str, NormResult] = {}
    failures: dict[str, str] = {}
    stop = threading.Event()
    print_lock = threading.Lock()
    total = len(clips)

    def work(key: str) -> None:
        if stop.is_set() or cancel_event.is_set():
            return
        probe = probe_for[key]
        index = keys.index(key) + 1
        try:
            result = normalize_one(
                probe,
                intermediate_path(cache, key),
                width=width,
                height=height,
                fps=fps,
                fit=fit,
                quality=quality,
                encoder=encoder,
                verbose=verbose,
            )
        except FFmpegError as exc:
            failures[key] = str(exc) or "encode failed"
            if strict:
                stop.set()
                kill_children()
            return
        except KeyboardInterrupt:
            return
        results[key] = result
        status = "cached" if result.cache_hit else "encoded"
        line = f"[{index}/{total}] {probe.path.name}  {result.video_duration:.1f}s  {status}"
        with print_lock:
            print(line, flush=True)

    workers = max(1, jobs)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(work, key) for key in unique]
        try:
            for future in as_completed(futures):
                if cancel_event.is_set():
                    raise KeyboardInterrupt
                future.result()
        except KeyboardInterrupt:
            stop.set()
            for future in futures:
                future.cancel()
            kill_children()
            raise

    if cancel_event.is_set():
        raise KeyboardInterrupt
    if strict and failures:
        key, reason = next(iter(failures.items()))
        raise AppError(f"strict: {probe_for[key].path.name}: {reason}", code=3)

    done: list[tuple[ProbeInfo, NormResult, bool]] = []
    skipped: list[tuple[Path, str]] = []
    used: set[str] = set()
    for clip, key in zip(clips, keys):
        if key not in results:
            reason = failures.get(key, "encode failed")
            skipped.append((clip.path, reason))
            print(f"skipped  {clip.path.name}  encode failed", flush=True)
            if reason:
                print(reason, flush=True)
            continue
        hit = results[key].cache_hit or key in used
        used.add(key)
        done.append((clip, results[key], hit))
    return done, skipped

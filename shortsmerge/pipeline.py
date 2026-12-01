"""Discover, probe, plan, normalize, concat, verify, report."""

from __future__ import annotations

import os
import shutil
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from shortsmerge import __version__
from shortsmerge.cache import CACHE_DIR_NAME, partial_path
from shortsmerge.concat import concat_to, write_concat_list
from shortsmerge.discover import discover, list_subfolders
from shortsmerge.errors import AppError
from shortsmerge.ffmpeg_util import FFmpegError, cancel_event
from shortsmerge.normalize import normalize_many, resolve_encoder, resolve_jobs
from shortsmerge.plan import (
    apply_order,
    choose_fps,
    limit_duration,
    print_plan,
    with_start_times,
)
from shortsmerge.probe import BadClip, ProbeInfo, probe_file
from shortsmerge.report import chapters_path_for, report_path_for, write_chapters, write_report
from shortsmerge.verify import verify_output


@dataclass
class Options:
    order: str = "name"
    seed: int | None = None
    manifest: Path | None = None
    width: int = 1080
    height: int = 1920
    fit: str = "pad"
    fps: float | None = None
    max_duration: float | None = None
    quality: int = 20
    encoder: str = "auto"
    jobs: int | str = "auto"
    strict: bool = False
    dry_run: bool = False
    overwrite: bool = False
    keep_cache: bool = False
    verbose: bool = False
    batch: bool = False


@dataclass
class RunResult:
    code: int
    output: Path | None
    included: int
    skipped: int
    duration: float
    size: int
    elapsed: float
    folder: str


def run_batch(input_dir: Path, output_dir: Path, options: Options) -> int:
    """Compile each immediate subfolder. A failed folder does not stop the others."""
    if options.manifest is not None:
        raise AppError("--batch and --manifest cannot be used together", code=2)
    if output_dir.suffix.lower() == ".mp4":
        raise AppError("--batch expects -o to be a directory, not an .mp4 file", code=2)
    if output_dir.exists() and not output_dir.is_dir():
        raise AppError(f"batch output path is not a directory: {output_dir}", code=2)
    folders = list_subfolders(input_dir, exclude={output_dir.resolve()})
    if not folders:
        raise AppError(f"no subfolders to compile in {input_dir}", code=2)
    worst = 0
    results: list[RunResult] = []
    for folder in folders:
        if cancel_event.is_set():
            raise KeyboardInterrupt
        print(f"\n== {folder.name} ==", flush=True)
        output = output_dir / f"{folder.name}.mp4"
        result = run_single(folder, output, options, report_summary=False)
        results.append(result)
        _print_batch_row(result)
        worst = _worse(worst, result.code)
    print("\nbatch summary", flush=True)
    for result in results:
        _print_batch_row(result)
    return worst


def run_single(
    input_dir: Path,
    output: Path,
    options: Options,
    *,
    report_summary: bool = True,
) -> RunResult:
    started = time.monotonic()
    folder = input_dir.name
    try:
        return _run_single(input_dir, output, options, started, report_summary=report_summary)
    except KeyboardInterrupt:
        partial_path(output).unlink(missing_ok=True)
        raise
    except AppError as exc:
        print(f"error: {exc}", file=sys.stderr, flush=True)
        partial_path(output).unlink(missing_ok=True)
        return _empty(exc.code, folder, started)
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr, flush=True)
        partial_path(output).unlink(missing_ok=True)
        return _empty(2, folder, started)
    except FFmpegError as exc:
        print("error: ffmpeg failed", file=sys.stderr, flush=True)
        print(str(exc), file=sys.stderr, flush=True)
        partial_path(output).unlink(missing_ok=True)
        return _empty(3, folder, started)


def _run_single(
    input_dir: Path,
    output: Path,
    options: Options,
    started: float,
    *,
    report_summary: bool,
) -> RunResult:
    folder = input_dir.name
    if not input_dir.is_dir():
        raise AppError(f"input directory not found: {input_dir}", code=2)
    output = output.resolve()
    if output.exists() and output.is_dir():
        raise AppError(f"output path is a directory: {output}", code=2)

    if options.manifest is not None:
        paths = _load_manifest(options.manifest, input_dir, output)
        seed = None
    else:
        paths = discover(input_dir, exclude={output})
        paths, seed = apply_order(paths, options.order, options.seed)

    probes: list[ProbeInfo] = []
    skipped: list[tuple[Path, str]] = []
    for path in paths:
        if cancel_event.is_set():
            raise KeyboardInterrupt
        try:
            probes.append(probe_file(path, verbose=options.verbose))
        except BadClip as exc:
            if options.strict:
                raise AppError(f"strict: {exc.path.name}: {exc.reason}", code=2) from exc
            skipped.append((exc.path, exc.reason))

    kept, omitted_count = limit_duration(probes, options.max_duration)
    if omitted_count:
        for probe in probes[len(kept):]:
            skipped.append((probe.path, "left out by --max-duration"))

    fps_auto = options.fps is None
    fps = float(options.fps) if options.fps is not None else float(choose_fps(kept))
    encoder_name: str | None = None
    jobs: int | None = None
    if len(kept) >= 2:
        encoder_name = resolve_encoder(options.encoder, verbose=options.verbose)
        jobs = resolve_jobs(options.jobs, encoder_name)

    planned = with_start_times(kept)
    print_plan(
        planned,
        skipped,
        width=options.width,
        height=options.height,
        fps=fps,
        fps_auto=fps_auto,
        fit=options.fit,
        encoder=encoder_name,
        jobs=jobs,
        omitted=omitted_count,
        seed=seed,
    )
    if len(kept) < 2:
        raise AppError(f"need at least 2 valid clips, found {len(kept)}", code=2)
    if options.dry_run:
        print("dry-run: no files written", flush=True)
        return _empty(0, folder, started, included=len(kept), skipped=len(skipped))

    if output.exists() and not options.overwrite:
        raise AppError(
            f"output already exists: {output} (pass --overwrite to replace it)",
            code=2,
        )

    cache = Path.cwd() / CACHE_DIR_NAME
    try:
        cache.mkdir(parents=True, exist_ok=True)
        output.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise AppError(f"cannot create output directories: {exc}", code=2) from exc
    _warn_disk(cache, output.parent, kept)

    assert encoder_name is not None and jobs is not None
    rows, encode_skips = normalize_many(
        kept,
        cache,
        width=options.width,
        height=options.height,
        fps=fps,
        fit=options.fit,
        quality=options.quality,
        encoder=encoder_name,
        jobs=jobs,
        strict=options.strict,
        verbose=options.verbose,
    )
    for path, reason in encode_skips:
        skipped.append((path, reason))
    if len(rows) < 2:
        raise AppError(f"need at least 2 valid clips, found {len(rows)}", code=2)

    start = 0.0
    timed: list[tuple[ProbeInfo, object, bool, float]] = []
    intermediates: list[Path] = []
    for probe, result, hit in rows:
        timed.append((probe, result, hit, start))
        intermediates.append(result.intermediate)
        start += result.video_duration
    expected = start

    if cancel_event.is_set():
        raise KeyboardInterrupt
    list_path = cache / f"concat-{uuid.uuid4().hex}.txt"
    partial_out = partial_path(output)
    partial_out.unlink(missing_ok=True)
    try:
        write_concat_list(intermediates, list_path)
        timeout = max(180.0, expected * 30.0)
        concat_to(list_path, partial_out, verbose=options.verbose, timeout=timeout)
        video_duration, _audio = verify_output(
            partial_out,
            width=options.width,
            height=options.height,
            fps=fps,
            expected_duration=expected,
            clip_count=len(intermediates),
            verbose=options.verbose,
        )
        os.replace(partial_out, output)
    except BaseException:
        partial_out.unlink(missing_ok=True)
        raise
    finally:
        list_path.unlink(missing_ok=True)

    clip_rows = []
    chapter_rows: list[tuple[float, str]] = []
    cursor = 0.0
    for index, (probe, result, hit, _start) in enumerate(timed, start=1):
        duration = result.video_duration
        clip_rows.append(
            {
                "index": index,
                "source": str(probe.path),
                "start": cursor,
                "end": cursor + duration,
                "duration": duration,
                "source_width": probe.width,
                "source_height": probe.height,
                "source_fps": probe.fps,
                "source_codec": probe.codec,
                "had_audio": probe.has_audio,
                "cache_hit": hit,
                "warnings": list(probe.warnings),
            }
        )
        chapter_rows.append((cursor, probe.path.stem))
        cursor += duration

    payload = {
        "tool_version": __version__,
        "arguments": _arguments(input_dir, output, options, seed),
        "target": {
            "width": options.width,
            "height": options.height,
            "fps": fps,
            "fit": options.fit,
            "pix_fmt": "yuv420p",
            "audio": "aac 192k 48kHz stereo",
        },
        "encoder": encoder_name,
        "clips": clip_rows,
        "skipped": [{"path": str(path), "reason": reason} for path, reason in skipped],
        "totals": {
            "clip_count": len(clip_rows),
            "duration": video_duration,
            "output_bytes": output.stat().st_size,
            "elapsed_seconds": round(time.monotonic() - started, 3),
        },
    }
    write_report(report_path_for(output), payload)
    write_chapters(chapters_path_for(output), chapter_rows)

    if not options.keep_cache:
        for path in dict.fromkeys(intermediates):
            path.unlink(missing_ok=True)
            partial_path(path).unlink(missing_ok=True)

    elapsed = time.monotonic() - started
    result = RunResult(
        code=0,
        output=output,
        included=len(clip_rows),
        skipped=len(skipped),
        duration=video_duration,
        size=output.stat().st_size,
        elapsed=elapsed,
        folder=folder,
    )
    if report_summary:
        _print_summary(result)
    return result


def _load_manifest(manifest: Path, input_dir: Path, output: Path) -> list[Path]:
    if not manifest.is_file():
        raise AppError(f"manifest not found: {manifest}", code=2)
    try:
        text = manifest.read_text(encoding="utf-8")
    except OSError as exc:
        raise AppError(f"cannot read manifest {manifest}: {exc}", code=2) from exc
    paths: list[Path] = []
    output_resolved = output.resolve()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        found = _resolve_manifest_path(Path(stripped), input_dir, manifest.parent)
        if found.resolve() == output_resolved:
            continue
        paths.append(found)
    return paths


def _resolve_manifest_path(raw: Path, input_dir: Path, manifest_dir: Path) -> Path:
    if raw.is_absolute():
        return raw
    for base in (input_dir, manifest_dir, Path.cwd()):
        candidate = base / raw
        if candidate.exists():
            return candidate.resolve()
    return (input_dir / raw).resolve()


def _warn_disk(cache: Path, output_dir: Path, clips: list[ProbeInfo]) -> None:
    total = 0
    for clip in clips:
        try:
            total += clip.path.stat().st_size
        except OSError:
            continue
    if total <= 0:
        return
    need = total * 3
    seen: set[Path] = set()
    for path in (cache, output_dir):
        check = path
        while not check.exists() and check.parent != check:
            check = check.parent
        if check in seen:
            continue
        seen.add(check)
        try:
            free = shutil.disk_usage(check).free
        except OSError:
            continue
        if free < need:
            print(
                f"warning: free space at {check} is {_format_size(free)}, "
                f"below 3x the input size ({_format_size(need)})",
                file=sys.stderr,
                flush=True,
            )


def _arguments(input_dir: Path, output: Path, options: Options, seed: int | None) -> dict:
    return {
        "input_dir": str(input_dir),
        "output": str(output),
        "batch": options.batch,
        "order": options.order,
        "seed": seed,
        "manifest": str(options.manifest) if options.manifest else None,
        "canvas": f"{options.width}x{options.height}",
        "fit": options.fit,
        "fps": "auto" if options.fps is None else options.fps,
        "max_duration": options.max_duration,
        "quality": options.quality,
        "encoder": options.encoder,
        "jobs": options.jobs,
        "strict": options.strict,
        "dry_run": options.dry_run,
        "overwrite": options.overwrite,
        "keep_cache": options.keep_cache,
        "verbose": options.verbose,
    }


def _print_summary(result: RunResult) -> None:
    print(
        f"included {result.included}  skipped {result.skipped}  "
        f"output {result.output}  duration {result.duration:.2f}s  "
        f"size {_format_size(result.size)}  elapsed {result.elapsed:.1f}s",
        flush=True,
    )


def _print_batch_row(result: RunResult) -> None:
    output = str(result.output) if result.output else "-"
    print(
        f"batch {result.folder}  code {result.code}  included {result.included}  "
        f"skipped {result.skipped}  output {output}  duration {result.duration:.2f}s  "
        f"size {_format_size(result.size)}  elapsed {result.elapsed:.1f}s",
        flush=True,
    )


def _format_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _empty(
    code: int,
    folder: str,
    started: float,
    *,
    included: int = 0,
    skipped: int = 0,
) -> RunResult:
    return RunResult(
        code=code,
        output=None,
        included=included,
        skipped=skipped,
        duration=0.0,
        size=0,
        elapsed=time.monotonic() - started,
        folder=folder,
    )


def _worse(left: int, right: int) -> int:
    rank = {0: 0, 2: 1, 3: 2}
    if rank.get(right, 0) > rank.get(left, 0):
        return right
    return left

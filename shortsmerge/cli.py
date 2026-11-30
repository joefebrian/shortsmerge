"""Argument parsing and the console entrypoint."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from shortsmerge import __version__
from shortsmerge.errors import AppError
from shortsmerge.ffmpeg_util import install_signal_handlers, interrupt_exit_code, kill_children, require_ffmpeg, reset_cancel
from shortsmerge.pipeline import Options, run_batch, run_single


def parse_canvas(text: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d+)x(\d+)", text.strip())
    if not match:
        raise AppError(f"invalid --canvas {text!r}; expected WxH, for example 1080x1920", code=2)
    width, height = int(match.group(1)), int(match.group(2))
    if width < 2 or height < 2 or width % 2 or height % 2:
        raise AppError(
            f"canvas {width}x{height} must use even dimensions of at least 2 (yuv420p)",
            code=2,
        )
    return width, height


def parse_fps(text: str) -> float | None:
    if text == "auto":
        return None
    try:
        fps = float(text)
    except ValueError as exc:
        raise AppError(f"invalid --fps {text!r}; expected 'auto' or a positive number", code=2) from exc
    if fps <= 0:
        raise AppError(f"invalid --fps {text!r}; expected a positive number", code=2)
    return fps


def parse_jobs(text: str) -> int | str:
    if text == "auto":
        return "auto"
    try:
        jobs = int(text)
    except ValueError as exc:
        raise AppError("--jobs must be 'auto' or a positive integer", code=2) from exc
    if jobs < 1:
        raise AppError("--jobs must be a positive integer", code=2)
    return jobs


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="shortsmerge",
        description=f"Compile a folder of short videos into one MP4. v{__version__}",
    )
    parser.add_argument("input_dir", type=Path, help="Folder of clips, or the parent folder with --batch")
    parser.add_argument("-o", "--output", type=Path, default=None, help="Output MP4, or a directory with --batch")
    parser.add_argument("--batch", action="store_true", help="Compile each immediate subfolder")
    parser.add_argument("--order", choices=("name", "mtime", "random"), default="name")
    parser.add_argument("--seed", type=int, default=None, help="Seed for --order random")
    parser.add_argument("--manifest", type=Path, default=None, help="Text file of clip paths, one per line")
    parser.add_argument("--canvas", default="1080x1920", help="Output frame size, WxH")
    parser.add_argument("--fit", choices=("pad", "crop", "blur"), default="pad")
    parser.add_argument("--fps", default="auto", help="'auto' or a number")
    parser.add_argument("--max-duration", dest="max_duration", type=float, default=None)
    parser.add_argument("--quality", type=int, default=20, help="x264 CRF or NVENC CQ. Lower is better")
    parser.add_argument("--encoder", choices=("auto", "nvenc", "x264"), default="auto")
    parser.add_argument("--jobs", default="auto", help="'auto' or a worker count")
    parser.add_argument("--strict", action="store_true", help="Abort on the first bad clip")
    parser.add_argument("--dry-run", action="store_true", help="Print the plan and write nothing")
    parser.add_argument("--overwrite", action="store_true", help="Replace an existing output")
    parser.add_argument("--keep-cache", action="store_true", help="Keep intermediates after success")
    parser.add_argument("--verbose", action="store_true", help="Show ffmpeg commands and stderr")
    return parser


def main(argv: list[str] | None = None) -> int:
    if sys.version_info < (3, 10):
        print("Python 3.10 or newer is required.", file=sys.stderr)
        return 2
    install_signal_handlers()
    reset_cancel()
    try:
        return _main(argv)
    except KeyboardInterrupt:
        kill_children()
        print("interrupted", file=sys.stderr, flush=True)
        return interrupt_exit_code()


def _main(argv: list[str] | None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else 2
    try:
        width, height = parse_canvas(args.canvas)
        fps = parse_fps(str(args.fps))
        jobs = parse_jobs(str(args.jobs))
        if not 0 <= args.quality <= 51:
            raise AppError("--quality must be between 0 and 51", code=2)
        if args.max_duration is not None and args.max_duration <= 0:
            raise AppError("--max-duration must be a positive number of seconds", code=2)
        if args.batch and args.manifest is not None:
            raise AppError("--batch and --manifest cannot be used together", code=2)
        if args.batch and args.output is not None and args.output.suffix.lower() == ".mp4":
            raise AppError("--batch expects -o to be a directory, not an .mp4 file", code=2)
        input_dir = args.input_dir.expanduser().resolve()
        output = _output_path(args.output, input_dir, args.batch)
        options = Options(
            order=args.order,
            seed=args.seed,
            manifest=args.manifest.expanduser().resolve() if args.manifest else None,
            width=width,
            height=height,
            fit=args.fit,
            fps=fps,
            max_duration=args.max_duration,
            quality=args.quality,
            encoder=args.encoder,
            jobs=jobs,
            strict=args.strict,
            dry_run=args.dry_run,
            overwrite=args.overwrite,
            keep_cache=args.keep_cache,
            verbose=args.verbose,
            batch=args.batch,
        )
        require_ffmpeg()
        if args.batch:
            return run_batch(input_dir, output, options)
        return run_single(input_dir, output, options).code
    except AppError as exc:
        print(f"error: {exc}", file=sys.stderr, flush=True)
        return exc.code


def _output_path(given: Path | None, input_dir: Path, batch: bool) -> Path:
    if given is None:
        if batch:
            return (Path.cwd() / "output").resolve()
        return (Path.cwd() / "output" / f"{input_dir.name}.mp4").resolve()
    path = given.expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve()


def entrypoint() -> None:
    sys.exit(main())

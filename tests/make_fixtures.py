#!/usr/bin/env python3
"""Synthetic clips for the shortsmerge tests. Uses ffmpeg lavfi sources only."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

STAMP = "v1"
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"

EXPECTED = [
    "clip2_baseline.mp4",
    "clip3_small.mp4",
    "clip10_landscape.mp4",
    "clip11_noaudio.mp4",
    "clip12_mono.mp4",
    "clip13_rotation.mp4",
    "clip14_short_audio.mp4",
    "clip15_tiny.mp4",
    "clip16_long_audio.mp4",
    "clip17_sar.mp4",
    "clip it's café 🎬.mp4",
    "clip18_hdr.mkv",
    "zzz_corrupt.mp4",
    "notes.txt",
    ".secret.mp4",
    "~tilde.mp4",
]


def _run(args: list[str]) -> None:
    proc = subprocess.run(args, capture_output=True, text=True)
    if proc.returncode != 0:
        tail = (proc.stderr or "")[-2000:]
        raise RuntimeError(f"command failed ({proc.returncode}): {args}\n{tail}")


def ffprobe(path: Path) -> dict:
    proc = subprocess.run(
        [
            "ffprobe", "-hide_banner", "-loglevel", "error",
            "-print_format", "json", "-show_format", "-show_streams",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(f"ffprobe failed for {path.name}: {proc.stderr[-500:]}")
    return json.loads(proc.stdout)


def _duration(stream: dict, fmt: dict) -> float:
    for source in (stream.get("duration"), fmt.get("duration")):
        try:
            value = float(source)
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    raise RuntimeError(f"no duration in {stream.get('codec_type')}")


def synth(
    dest: Path,
    *,
    width: int,
    height: int,
    fps: int,
    duration: float,
    audio: str = "stereo",
    sar: str | None = None,
    codec: str = "libx264",
    pix_fmt: str = "yuv420p",
) -> None:
    """Write one synthetic clip. audio is stereo, mono, none, short, or long."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    video = f"testsrc2=size={width}x{height}:rate={fps}:duration={duration}"
    args = ["ffmpeg", "-hide_banner", "-y", "-loglevel", "error", "-f", "lavfi", "-i", video]
    rate = 48000
    channels = 2
    if audio != "none":
        if audio == "stereo":
            audio_duration = duration
        elif audio == "mono":
            audio_duration, rate, channels = duration, 44100, 1
        elif audio == "short":
            audio_duration = max(0.3, duration - 1)
        elif audio == "long":
            audio_duration = duration + 2
        else:
            raise ValueError(audio)
        sine = f"sine=frequency=440:sample_rate={rate}:duration={audio_duration}"
        args += ["-f", "lavfi", "-i", sine, "-map", "0:v:0", "-map", "1:a:0"]
    else:
        args += ["-map", "0:v:0", "-an"]
    if sar:
        args += ["-vf", f"setsar={sar}"]
    args += ["-c:v", codec, "-pix_fmt", pix_fmt]
    if codec == "libx264":
        args += ["-preset", "ultrafast", "-crf", "30"]
    if audio != "none":
        args += ["-c:a", "aac", "-b:a", "96k", "-ar", str(rate), "-ac", str(channels)]
        if audio in {"stereo", "mono"}:
            args.append("-shortest")
    args.append(str(dest))
    _run(args)


def with_rotation(dest: Path, *, angle: int = 90) -> None:
    """Landscape pixels plus a display-matrix rotation. -display_rotation is an input option."""
    with tempfile.TemporaryDirectory() as raw:
        src = Path(raw) / "wide.mp4"
        synth(src, width=1920, height=1080, fps=30, duration=3.0)
        _run(
            [
                "ffmpeg", "-hide_banner", "-y", "-loglevel", "error",
                "-display_rotation", str(angle),
                "-i", str(src),
                "-c", "copy",
                str(dest),
            ]
        )


def _generate(dest: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    jobs = [
        lambda: synth(dest / "clip2_baseline.mp4", width=1080, height=1920, fps=30, duration=3.0),
        lambda: synth(dest / "clip3_small.mp4", width=720, height=1280, fps=24, duration=3.0),
        lambda: synth(dest / "clip10_landscape.mp4", width=1920, height=1080, fps=60, duration=2.0),
        lambda: synth(
            dest / "clip11_noaudio.mp4", width=1080, height=1920, fps=30, duration=3.0, audio="none"
        ),
        lambda: synth(
            dest / "clip12_mono.mp4", width=720, height=1280, fps=30, duration=3.0, audio="mono"
        ),
        lambda: with_rotation(dest / "clip13_rotation.mp4"),
        lambda: synth(
            dest / "clip14_short_audio.mp4",
            width=720, height=1280, fps=30, duration=3.0, audio="short",
        ),
        lambda: synth(dest / "clip15_tiny.mp4", width=720, height=1280, fps=30, duration=0.4),
        lambda: synth(
            dest / "clip16_long_audio.mp4",
            width=720, height=1280, fps=30, duration=2.0, audio="long",
        ),
        lambda: synth(
            dest / "clip17_sar.mp4",
            width=720, height=1280, fps=30, duration=2.0, sar="2",
        ),
        lambda: synth(
            dest / "clip it's café 🎬.mp4", width=720, height=1280, fps=25, duration=2.0
        ),
        lambda: synth(
            dest / "clip18_hdr.mkv",
            width=64, height=64, fps=30, duration=0.5,
            audio="none", codec="ffv1", pix_fmt="yuv420p10le",
        ),
    ]
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda fn: fn(), jobs))
    (dest / "zzz_corrupt.mp4").write_bytes(__import__("os").urandom(4096))
    (dest / "notes.txt").write_text("not a video\n", encoding="utf-8")
    (dest / ".secret.mp4").write_bytes(b"hidden")
    (dest / "~tilde.mp4").write_bytes(b"hidden")


def _assert_fixtures(dest: Path) -> None:
    def streams(name: str) -> tuple[dict, dict | None, dict]:
        data = ffprobe(dest / name)
        fmt = data["format"]
        videos = [s for s in data["streams"] if s.get("codec_type") == "video"]
        audios = [s for s in data["streams"] if s.get("codec_type") == "audio"]
        if len(videos) != 1:
            raise RuntimeError(f"{name} expected one video stream")
        return videos[0], (audios[0] if audios else None), fmt

    video, audio, fmt = streams("clip2_baseline.mp4")
    if abs(_duration(video, fmt) - 3.0) > 0.15 or audio is None or int(audio["channels"]) != 2:
        raise RuntimeError("baseline clip has unexpected streams")

    video, audio, fmt = streams("clip14_short_audio.mp4")
    if audio is None or abs(_duration(video, fmt) - 3.0) > 0.2 or abs(_duration(audio, fmt) - 2.0) > 0.2:
        raise RuntimeError(
            f"short-audio clip expected video~3 audio~2, got "
            f"{_duration(video, fmt):.3f} / {None if audio is None else _duration(audio, fmt):.3f}"
        )

    video, audio, fmt = streams("clip16_long_audio.mp4")
    if audio is None or abs(_duration(video, fmt) - 2.0) > 0.2 or abs(_duration(audio, fmt) - 4.0) > 0.2:
        raise RuntimeError("long-audio clip expected video~2 audio~4")

    video, audio, _fmt = streams("clip11_noaudio.mp4")
    if audio is not None:
        raise RuntimeError("no-audio clip still has an audio stream")

    video, audio, _fmt = streams("clip12_mono.mp4")
    if audio is None or int(audio["channels"]) != 1 or int(audio["sample_rate"]) != 44100:
        raise RuntimeError("mono clip is not 1 channel at 44100 Hz")

    video, _audio, fmt = streams("clip15_tiny.mp4")
    tiny = _duration(video, fmt)
    if not 0.2 < tiny < 0.5:
        raise RuntimeError(f"tiny clip duration {tiny} is not under 0.5s")

    video, _audio, _fmt = streams("clip13_rotation.mp4")
    rotations = [
        side.get("rotation")
        for side in (video.get("side_data_list") or [])
        if "rotation" in side
    ]
    if not rotations:
        raise RuntimeError("rotation fixture has no display-matrix rotation; -display_rotation did not stick")
    if int(video["width"]) != 1920 or int(video["height"]) != 1080:
        raise RuntimeError("rotation fixture stored pixels are not landscape")

    video, _audio, _fmt = streams("clip17_sar.mp4")
    if video.get("sample_aspect_ratio") not in {"2:1", "2:1"}:
        raise RuntimeError(f"SAR fixture sample_aspect_ratio is {video.get('sample_aspect_ratio')}")

    video, _audio, fmt = streams("clip18_hdr.mkv")
    if "10" not in str(video.get("pix_fmt")):
        raise RuntimeError(f"hdr fixture pix_fmt is {video.get('pix_fmt')}")
    if _duration(video, fmt) <= 0:
        raise RuntimeError("hdr fixture has no duration")

    proc = subprocess.run(
        ["ffprobe", "-hide_banner", "-loglevel", "error", "-print_format", "json",
         "-show_format", str(dest / "zzz_corrupt.mp4")],
        capture_output=True, text=True,
    )
    if proc.returncode == 0 and proc.stdout.strip().startswith("{"):
        # Random bytes should not parse as a playable video. A zero exit with no streams is still bad.
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError:
            data = {}
        if any(s.get("codec_type") == "video" for s in data.get("streams") or []):
            raise RuntimeError("corrupt fixture unexpectedly has a video stream")


def ensure_fixtures(force: bool = False) -> Path:
    """Create tests/fixtures once. Regeneration is skipped while the stamp matches."""
    dest = FIXTURE_DIR
    stamp = dest / ".stamp"
    if not force and stamp.is_file() and stamp.read_text(encoding="utf-8").strip() == STAMP:
        missing = [name for name in EXPECTED if not (dest / name).exists()]
        if not missing:
            return dest
    dest.mkdir(parents=True, exist_ok=True)
    stamp.unlink(missing_ok=True)
    _generate(dest)
    _assert_fixtures(dest)
    stamp.write_text(STAMP + "\n", encoding="utf-8")
    return dest


if __name__ == "__main__":
    path = ensure_fixtures()
    print(path)

"""Check the finished MP4 against the output spec."""

from __future__ import annotations

from pathlib import Path

from shortsmerge.errors import AppError
from shortsmerge.ffmpeg_util import ffprobe_json
from shortsmerge.probe import _ratio, _stream_duration


def duration_tolerance(clip_count: int, fps: float) -> float:
    """Allow 0.25s plus one frame at each cut.

    Stream-copy concat can extend the timeline by one frame per junction.
    A flat 0.25s rejects a correct long compilation. A missing clip is still
    far outside this limit.
    """
    if clip_count < 2 or fps <= 0:
        return 0.25
    return 0.25 + (clip_count - 1) / fps


def verify_output(
    path: Path,
    *,
    width: int,
    height: int,
    fps: float,
    expected_duration: float,
    clip_count: int,
    verbose: bool = False,
) -> tuple[float, float]:
    """Raise AppError(code=3) naming the failed check. Returns (video duration, audio duration)."""
    data = ffprobe_json(str(path), verbose=verbose)
    streams = data.get("streams") or []
    if not isinstance(streams, list):
        _fail("streams", "ffprobe returned no stream list")
    videos = [stream for stream in streams if stream.get("codec_type") == "video"]
    audios = [stream for stream in streams if stream.get("codec_type") == "audio"]
    others = [stream for stream in streams if stream.get("codec_type") not in {"video", "audio"}]
    if len(videos) != 1 or len(audios) != 1 or others:
        _fail(
            "streams",
            f"expected one video and one audio stream, found {len(videos)} video, "
            f"{len(audios)} audio, {len(others)} other",
        )
    video = videos[0]
    audio = audios[0]
    if video.get("codec_name") != "h264":
        _fail("video codec", f"expected h264, found {video.get('codec_name')}")
    got_w = _as_int(video.get("width"))
    got_h = _as_int(video.get("height"))
    if got_w != width or got_h != height:
        _fail("resolution", f"expected {width}x{height}, found {got_w}x{got_h}")
    got_fps = _ratio(video.get("avg_frame_rate")) or _ratio(video.get("r_frame_rate"))
    if got_fps is None or abs(got_fps - fps) > 0.02:
        _fail("frame rate", f"expected {fps}, found {got_fps}")
    if video.get("pix_fmt") != "yuv420p":
        _fail("pixel format", f"expected yuv420p, found {video.get('pix_fmt')}")
    if audio.get("codec_name") != "aac":
        _fail("audio codec", f"expected aac, found {audio.get('codec_name')}")
    if _as_int(audio.get("sample_rate")) != 48000:
        _fail("audio rate", f"expected 48000 Hz, found {audio.get('sample_rate')}")
    if _as_int(audio.get("channels")) != 2:
        _fail("audio channels", f"expected stereo, found {audio.get('channels')} channels")
    video_duration = _stream_duration(video)
    audio_duration = _stream_duration(audio)
    if video_duration is None or audio_duration is None:
        _fail("duration", "missing stream duration")
    if abs(video_duration - audio_duration) >= 0.25:
        _fail(
            "av sync",
            f"video {video_duration:.3f}s and audio {audio_duration:.3f}s differ by "
            f"{abs(video_duration - audio_duration):.3f}s",
        )
    tolerance = duration_tolerance(clip_count, fps)
    if abs(video_duration - expected_duration) > tolerance:
        _fail(
            "duration",
            f"output {video_duration:.3f}s differs from the sum of intermediates "
            f"{expected_duration:.3f}s by {abs(video_duration - expected_duration):.3f}s "
            f"(limit {tolerance:.3f}s)",
        )
    return video_duration, audio_duration


def _fail(check: str, detail: str) -> None:
    raise AppError(f"verification failed: {check}: {detail}", code=3)


def _as_int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None

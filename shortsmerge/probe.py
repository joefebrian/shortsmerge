"""Read clip metadata with ffprobe."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from shortsmerge.ffmpeg_util import FFmpegError, ffprobe_json

_HDR_TRANSFERS = {"smpte2084", "arib-std-b67", "smpte428", "smpte2086"}
_HIGH_BIT_TOKENS = ("10le", "10be", "12le", "12be", "14le", "14be", "16le", "16be", "p10", "p12", "p14", "p16")


@dataclass
class ProbeInfo:
    path: Path
    codec: str
    width: int
    height: int
    rotation: int
    sar_num: int
    sar_den: int
    fps: float | None
    pix_fmt: str
    color_transfer: str | None
    duration: float
    has_audio: bool
    sample_rate: int | None
    channels: int | None
    warnings: list[str] = field(default_factory=list)

    @property
    def sar_is_square(self) -> bool:
        return self.sar_num == self.sar_den


class BadClip(Exception):
    def __init__(self, path: Path, reason: str) -> None:
        super().__init__(reason)
        self.path = path
        self.reason = reason


def probe_file(path: Path, *, verbose: bool = False) -> ProbeInfo:
    """Probe one file. Raises BadClip when the file cannot be compiled."""
    if not path.is_file():
        raise BadClip(path, "file not found")
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise BadClip(path, f"cannot read file: {exc}") from exc
    if size <= 0:
        raise BadClip(path, "empty file")
    if "\n" in path.name or "\r" in path.name:
        raise BadClip(path, "filename contains a newline")
    try:
        data = ffprobe_json(str(path), verbose=verbose)
    except FFmpegError as exc:
        detail = str(exc).splitlines()[-1] if str(exc).strip() else "probe failed"
        raise BadClip(path, f"probe failed: {detail}") from exc

    streams = data.get("streams") or []
    if not isinstance(streams, list):
        raise BadClip(path, "probe failed: no streams")
    videos = [s for s in streams if s.get("codec_type") == "video" and not _attached_pic(s)]
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    if not videos:
        raise BadClip(path, "no video stream")
    video = videos[0]
    width = _positive_int(video.get("width"))
    height = _positive_int(video.get("height"))
    if not width or not height:
        raise BadClip(path, "no video stream")
    duration = _stream_duration(video)
    if duration is None:
        duration = _format_duration(data.get("format") or {})
    if duration is None or duration <= 0:
        raise BadClip(path, "unknown or zero duration")

    fps = _frame_rate(video)
    if fps is None and video.get("nb_frames") not in (None, "N/A", "0"):
        try:
            frames = float(video["nb_frames"])
        except (TypeError, ValueError):
            frames = 0
        if frames > 0:
            fps = frames / duration

    audio = audios[0] if audios else None
    sar_num, sar_den = _parse_sar(video.get("sample_aspect_ratio"))
    rotation = _rotation(video)
    pix_fmt = str(video.get("pix_fmt") or "")
    color_transfer = _clean(video.get("color_transfer"))
    warnings: list[str] = []
    if duration < 0.5:
        warnings.append(f"clip shorter than 0.5s ({duration:.3f}s)")
    if fps is None:
        warnings.append("unknown frame rate; frames will be retimed to the target fps")
    hdr = _hdr_warning(video, pix_fmt, color_transfer, path.name)
    if hdr:
        warnings.append(hdr)

    return ProbeInfo(
        path=path,
        codec=str(video.get("codec_name") or "unknown"),
        width=width,
        height=height,
        rotation=rotation,
        sar_num=sar_num,
        sar_den=sar_den,
        fps=fps,
        pix_fmt=pix_fmt,
        color_transfer=color_transfer,
        duration=duration,
        has_audio=audio is not None,
        sample_rate=_positive_int(audio.get("sample_rate")) if audio else None,
        channels=_positive_int(audio.get("channels")) if audio else None,
        warnings=warnings,
    )


def probe_durations(path: Path, *, verbose: bool = False) -> tuple[float, float]:
    """Return (video duration, audio duration) for an intermediate or final file."""
    data = ffprobe_json(str(path), verbose=verbose)
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if video is None or audio is None:
        raise FFmpegError(["ffprobe", str(path)], 1, "expected one video stream and one audio stream")
    vdur = _stream_duration(video)
    adur = _stream_duration(audio)
    if vdur is None or adur is None:
        raise FFmpegError(["ffprobe", str(path)], 1, "missing stream duration")
    return vdur, adur


def _attached_pic(stream: dict) -> bool:
    disposition = stream.get("disposition") or {}
    return bool(disposition.get("attached_pic"))


def _rotation(stream: dict) -> int:
    for side in stream.get("side_data_list") or []:
        if "rotation" in side:
            return _snap_angle(side.get("rotation"))
    tags = stream.get("tags") or {}
    if "rotate" in tags:
        return _snap_angle(tags.get("rotate"))
    return 0


def _snap_angle(value: object) -> int:
    try:
        angle = int(round(float(value))) % 360
    except (TypeError, ValueError):
        return 0
    snapped = ((angle + 45) // 90 * 90) % 360
    return snapped


def _parse_sar(value: object) -> tuple[int, int]:
    text = str(value or "")
    if ":" not in text or text in {"N/A", "0:1", "0:0"}:
        return (1, 1)
    left, right = text.split(":", 1)
    try:
        num, den = int(left), int(right)
    except ValueError:
        return (1, 1)
    if num <= 0 or den <= 0:
        return (1, 1)
    return (num, den)


def _frame_rate(stream: dict) -> float | None:
    for key in ("avg_frame_rate", "r_frame_rate"):
        rate = _ratio(stream.get(key))
        if rate and rate > 1:
            return rate
    return None


def _stream_duration(stream: dict) -> float | None:
    duration = _positive_float(stream.get("duration"))
    if duration is not None:
        return duration
    time_base = _ratio(stream.get("time_base"))
    try:
        ticks = int(stream.get("duration_ts"))
    except (TypeError, ValueError):
        ticks = 0
    if time_base and ticks > 0:
        return ticks * time_base
    return None


def _format_duration(fmt: dict) -> float | None:
    return _positive_float(fmt.get("duration"))


def _ratio(value: object) -> float | None:
    if value in (None, "", "N/A", "0/0"):
        return None
    text = str(value)
    try:
        if "/" in text:
            num, den = text.split("/", 1)
            den_f = float(den)
            if den_f == 0:
                return None
            return float(num) / den_f
        return float(text)
    except (TypeError, ValueError):
        return None


def _positive_float(value: object) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return number


def _positive_int(value: object) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return number


def _clean(value: object) -> str | None:
    if value in (None, "", "unknown", "N/A"):
        return None
    return str(value)


def _hdr_warning(stream: dict, pix_fmt: str, transfer: str | None, name: str) -> str | None:
    high = False
    bits = stream.get("bits_per_raw_sample")
    try:
        if int(bits) >= 10:
            high = True
    except (TypeError, ValueError):
        pass
    pix = pix_fmt.lower()
    if any(token in pix for token in _HIGH_BIT_TOKENS):
        high = True
    hdr = (transfer or "").lower() in _HDR_TRANSFERS
    if high or hdr:
        return f"10-bit/HDR source converted to 8-bit yuv420p without tone mapping: {name}"
    return None

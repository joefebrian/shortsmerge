"""Content-addressed intermediates in .shortsmerge_cache/."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from shortsmerge import __version__
from shortsmerge.probe import ProbeInfo

CACHE_DIR_NAME = ".shortsmerge_cache"
# Bump when the filter graph or mux options change so old intermediates miss.
FILTER_REV = "1"


def cache_directory(cwd: Path | None = None) -> Path:
    return (cwd or Path.cwd()) / CACHE_DIR_NAME


def cache_key(
    probe: ProbeInfo,
    *,
    width: int,
    height: int,
    fps: float,
    fit: str,
    quality: int,
    encoder: str,
) -> str:
    """Hash the source identity together with every parameter that changes the encode."""
    stat = probe.path.stat()
    payload = {
        "version": __version__,
        "filter": FILTER_REV,
        "path": os.path.normcase(str(probe.path.resolve())),
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "width": width,
        "height": height,
        "fps": _fps_token(fps),
        "fit": fit,
        "quality": quality,
        "encoder": encoder,
        "duration": round(probe.duration, 6),
        "has_audio": probe.has_audio,
        "sar": f"{probe.sar_num}:{probe.sar_den}",
        "rotation": probe.rotation,
        "pix_fmt": probe.pix_fmt,
    }
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def intermediate_path(cache: Path, key: str) -> Path:
    return cache / f"{key}.mov"


def partial_path(path: Path) -> Path:
    """Temp name beside the final file. with_suffix() would drop '.mov'."""
    return Path(str(path) + ".partial")


def _fps_token(fps: float) -> str:
    if abs(fps - round(fps)) < 1e-6:
        return str(int(round(fps)))
    return f"{fps:.6f}"

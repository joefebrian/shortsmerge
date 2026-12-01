"""shortsmerge tests. Integration checks use ffprobe, not visual review."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shortsmerge.cache import cache_key  # noqa: E402
from shortsmerge.concat import concat_list_body, escape_concat_path  # noqa: E402
from shortsmerge.discover import discover, is_ignored_name, natural_key  # noqa: E402
from shortsmerge.errors import AppError  # noqa: E402
from shortsmerge.ffmpeg_util import encoder_names  # noqa: E402
from shortsmerge.normalize import (  # noqa: E402
    build_normalize_args,
    gop_size,
    normalize_one,
    resolve_encoder,
    resolve_jobs,
    video_filter,
)
from shortsmerge.plan import (  # noqa: E402
    apply_order,
    choose_fps,
    format_clock,
    limit_duration,
    snap_fps,
)
from shortsmerge.probe import ProbeInfo, _hdr_warning, probe_durations, probe_file  # noqa: E402
from shortsmerge.verify import duration_tolerance  # noqa: E402
from shortsmerge.report import chapter_timestamp, chapters_text  # noqa: E402
from shortsmerge.cli import parse_canvas, parse_fps, parse_jobs  # noqa: E402
from tests.make_fixtures import ensure_fixtures, synth  # noqa: E402


def _fake(duration: float, fps: float | None, name: str = "c.mp4") -> ProbeInfo:
    return ProbeInfo(
        path=Path(name),
        codec="h264",
        width=1080,
        height=1920,
        rotation=0,
        sar_num=1,
        sar_den=1,
        fps=fps,
        pix_fmt="yuv420p",
        color_transfer=None,
        duration=duration,
        has_audio=True,
        sample_rate=48000,
        channels=2,
    )


def run_cli(args: list[str], cwd: Path, extra_env: dict | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    env.pop("SHORTSMERGE_CLIP_DELAY", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "shortsmerge", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        errors="replace",
    )


def plan_files(stdout: str) -> list[str]:
    found = []
    for line in stdout.splitlines():
        match = re.match(
            r"^\s*\d+\s+\S+\s+\d+\.\d+s\s+\S+\s+\S+\s+(?:yes|no)\s{2}(.*)$",
            line,
        )
        if match:
            found.append(match.group(1))
    return found


def ffprobe_json(path: Path) -> dict:
    proc = subprocess.run(
        [
            "ffprobe", "-hide_banner", "-loglevel", "error",
            "-print_format", "json", "-show_format", "-show_streams",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def video_audio(path: Path) -> tuple[dict, dict, dict]:
    data = ffprobe_json(path)
    videos = [s for s in data["streams"] if s.get("codec_type") == "video"]
    audios = [s for s in data["streams"] if s.get("codec_type") == "audio"]
    return videos[0], audios[0], data["format"]


class TestPure(unittest.TestCase):
    def test_natural_sort_orders_clip2_before_clip10(self) -> None:
        names = [Path("clip10.mp4"), Path("clip2.mp4"), Path("clip3.mp4")]
        ordered = [path.name for path in sorted(names, key=natural_key)]
        self.assertEqual(ordered, ["clip2.mp4", "clip3.mp4", "clip10.mp4"])

    def test_snap_and_choose_fps(self) -> None:
        self.assertEqual(snap_fps(24), 24)
        self.assertEqual(snap_fps(27), 25)
        self.assertEqual(snap_fps(27.5), 30)
        self.assertEqual(snap_fps(40), 50)
        self.assertEqual(choose_fps([_fake(10, 24), _fake(3, 60)]), 24)
        self.assertEqual(choose_fps([_fake(5, 24), _fake(5, 30)]), 24)
        self.assertEqual(choose_fps([_fake(1, None)]), 30)
        self.assertEqual(choose_fps([_fake(4, 40)]), 50)

    def test_limit_duration_does_not_trim(self) -> None:
        clips = [_fake(3, 30), _fake(3, 30), _fake(3, 30)]
        kept, omitted = limit_duration(clips, 5)
        self.assertEqual(len(kept), 1)
        self.assertEqual(omitted, 2)
        kept_all, omitted_none = limit_duration(clips, None)
        self.assertEqual(len(kept_all), 3)
        self.assertEqual(omitted_none, 0)

    def test_duration_tolerance_covers_one_frame_per_cut(self) -> None:
        self.assertAlmostEqual(duration_tolerance(2, 30), 0.25 + 1 / 30)
        self.assertAlmostEqual(duration_tolerance(1, 30), 0.25)
        self.assertGreater(duration_tolerance(80, 24), 0.588)
        self.assertGreater(duration_tolerance(58, 25), 2.280)
        self.assertGreater(duration_tolerance(200, 25), 7.960)
        self.assertLess(duration_tolerance(200, 25), 8.3)

    def test_clocks(self) -> None:
        self.assertEqual(format_clock(0), "00:00.00")
        self.assertEqual(format_clock(1.999), "00:02.00")
        self.assertEqual(format_clock(65), "01:05.00")
        self.assertEqual(chapter_timestamp(0), "00:00")
        self.assertEqual(chapter_timestamp(65), "01:05")
        self.assertEqual(chapter_timestamp(3599.9), "59:59")
        self.assertEqual(chapter_timestamp(3600), "01:00:00")
        text = chapters_text([(0, "intro"), (65.9, "next")])
        self.assertEqual(text.splitlines(), ["00:00 intro", "01:05 next"])

    def test_order_is_stable_for_a_seed(self) -> None:
        paths = [Path(f"clip{i}.mp4") for i in (10, 2, 3, 1)]
        first, seed = apply_order(paths, "random", 7)
        second, _ = apply_order(paths, "random", 7)
        self.assertEqual(seed, 7)
        self.assertEqual(first, second)
        named, unused = apply_order(paths, "name", 7)
        self.assertIsNone(unused)
        self.assertEqual(named, sorted(paths, key=natural_key))

    def test_mtime_order(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            folder = Path(raw)
            paths = []
            for name, when in (("a.mp4", 3000), ("b.mp4", 1000), ("c.mp4", 2000)):
                path = folder / name
                path.write_bytes(b"x")
                os.utime(path, (when, when))
                paths.append(path)
            ordered, seed = apply_order(paths, "mtime", None)
            self.assertIsNone(seed)
            self.assertEqual([path.name for path in ordered], ["b.mp4", "c.mp4", "a.mp4"])

    def test_discover_ignores_hidden_and_non_video(self) -> None:
        self.assertTrue(is_ignored_name(".secret.mp4"))
        self.assertTrue(is_ignored_name("~tilde.mp4"))
        self.assertTrue(is_ignored_name("clip.mp4.partial"))
        self.assertFalse(is_ignored_name("temp.mp4"))
        self.assertFalse(is_ignored_name("clip it's café.mp4"))
        with tempfile.TemporaryDirectory() as raw:
            folder = Path(raw)
            (folder / "a.MP4").write_bytes(b"x")
            (folder / "b.mov").write_bytes(b"x")
            (folder / "notes.txt").write_text("no", encoding="utf-8")
            (folder / ".secret.mp4").write_bytes(b"x")
            (folder / "~tilde.mp4").write_bytes(b"x")
            (folder / "nested").mkdir()
            (folder / "nested" / "c.mp4").write_bytes(b"x")
            output = folder / "out.mp4"
            output.write_bytes(b"x")
            found = {path.name for path in discover(folder, exclude={output.resolve()})}
            self.assertEqual(found, {"a.MP4", "b.mov"})

    def test_concat_escapes_quotes(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "clip it's.mp4"
            path.write_bytes(b"x")
            escaped = escape_concat_path(path)
            self.assertIn(r"'\''", escaped)
            body = concat_list_body([path])
            self.assertTrue(body.startswith("ffconcat version 1.0\n"))
            self.assertIn("file '", body)

    def test_filters_and_args(self) -> None:
        pad = video_filter(1080, 1920, 30, "pad")
        self.assertIn("force_original_aspect_ratio=decrease", pad)
        self.assertIn("pad=1080:1920", pad)
        self.assertIn("trunc(iw*sar/2)*2", pad)
        self.assertIn("colorspace=bt709", pad)
        crop = video_filter(1920, 1080, 30, "crop")
        self.assertIn("force_original_aspect_ratio=increase", crop)
        self.assertIn("crop=1920:1080", crop)
        blur = video_filter(1920, 1080, 24, "blur")
        self.assertIn("boxblur=", blur)
        self.assertIn("eq=brightness=-0.08", blur)
        self.assertIn("overlay=(W-w)/2:(H-h)/2", blur)
        with self.assertRaises(AppError):
            video_filter(10, 10, 30, "slide")
        self.assertEqual(gop_size(30), 60)
        with tempfile.TemporaryDirectory() as raw:
            source = Path(raw) / "in.mp4"
            dest = Path(raw) / "out.mov"
            source.write_bytes(b"x")
            silent = build_normalize_args(
                source, dest, width=1080, height=1920, fps=30, fit="pad",
                duration=3, has_audio=False, quality=20, encoder="libx264", verbose=False,
            )
            self.assertIn("anullsrc=channel_layout=stereo:sample_rate=48000", silent)
            self.assertIn("1:a:0", silent)
            self.assertNotIn("-shortest", silent)
            audible = build_normalize_args(
                source, dest, width=1080, height=1920, fps=30, fit="pad",
                duration=3, has_audio=True, quality=20, encoder="libx264", verbose=False,
            )
            self.assertIn("0:a:0", audible)
            self.assertIn("aresample=48000,apad=whole_dur=3.000000", audible)
            self.assertIn("pcm_s16le", audible)
            self.assertIn("90000", audible)
            self.assertNotIn("anullsrc=channel_layout=stereo:sample_rate=48000", audible)

    def test_cache_key_tracks_parameters(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "a.mp4"
            path.write_bytes(b"hello")
            probe = _fake(1.5, 30)
            probe.path = path.resolve()
            base = dict(width=1080, height=1920, fps=30, fit="pad", quality=20, encoder="libx264")
            self.assertEqual(cache_key(probe, **base), cache_key(probe, **base))
            self.assertNotEqual(cache_key(probe, **base), cache_key(probe, **{**base, "quality": 21}))
            self.assertNotEqual(cache_key(probe, **base), cache_key(probe, **{**base, "fit": "crop"}))

    def test_canvas_fps_jobs_parsing(self) -> None:
        self.assertEqual(parse_canvas("1080x1920"), (1080, 1920))
        with self.assertRaises(AppError):
            parse_canvas("1081x1920")
        with self.assertRaises(AppError):
            parse_canvas("1080")
        self.assertIsNone(parse_fps("auto"))
        self.assertEqual(parse_fps("29.97"), 29.97)
        with self.assertRaises(AppError):
            parse_fps("0")
        self.assertEqual(parse_jobs("auto"), "auto")
        self.assertEqual(parse_jobs("4"), 4)
        with self.assertRaises(AppError):
            parse_jobs("0")
        self.assertEqual(resolve_jobs("auto", "h264_nvenc"), 2)
        self.assertEqual(resolve_jobs("auto", "libx264"), max(1, (os.cpu_count() or 1) // 4))
        self.assertEqual(resolve_jobs(3, "libx264"), 3)

    def test_hdr_warning_names_the_file(self) -> None:
        message = _hdr_warning({"bits_per_raw_sample": "10"}, "yuv420p10le", "smpte2084", "phone.mp4")
        self.assertIsNotNone(message)
        assert message is not None
        self.assertIn("phone.mp4", message)
        self.assertIn("tone mapping", message)
        self.assertIsNone(_hdr_warning({}, "yuv420p", "bt709", "a.mp4"))

    def test_help_and_usage_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cwd = Path(raw)
            help_run = run_cli(["--help"], cwd)
            self.assertEqual(help_run.returncode, 0, help_run.stderr)
            self.assertIn("--dry-run", help_run.stdout)
            self.assertIn("--manifest", help_run.stdout)
            self.assertEqual(run_cli(["--canvas", "1081x1920", str(cwd)], cwd).returncode, 2)
            self.assertEqual(run_cli(["--quality", "99", str(cwd)], cwd).returncode, 2)
            self.assertEqual(run_cli(["--max-duration", "0", str(cwd)], cwd).returncode, 2)
            self.assertEqual(run_cli(["--jobs", "0", str(cwd)], cwd).returncode, 2)
            self.assertEqual(run_cli(["--fps", "-1", str(cwd)], cwd).returncode, 2)
            both = run_cli(["--batch", "--manifest", "m.txt", str(cwd)], cwd)
            self.assertEqual(both.returncode, 2)
            self.assertIn("manifest", both.stderr)
            mp4 = run_cli(["--batch", "-o", "out.mp4", str(cwd)], cwd)
            self.assertEqual(mp4.returncode, 2)
            self.assertIn("directory", mp4.stderr)
            missing = run_cli([str(cwd / "nope")], cwd)
            self.assertEqual(missing.returncode, 2)


class TestDryRun(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.fixtures = ensure_fixtures()

    def test_dry_run_writes_nothing_and_plans(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cwd = Path(raw)
            before = {path.name for path in self.fixtures.iterdir()}
            proc = run_cli([str(self.fixtures), "--dry-run", "--encoder", "x264"], cwd)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertIn("dry-run: no files written", proc.stdout)
            self.assertEqual(list(cwd.iterdir()), [])
            self.assertEqual({path.name for path in self.fixtures.iterdir()}, before)
            self.assertIn("fps 30 (auto)", proc.stdout)
            self.assertIn("encoder libx264", proc.stdout)
            self.assertRegex(proc.stdout, r"jobs \d+")
            files = plan_files(proc.stdout)
            self.assertIn("clip2_baseline.mp4", files)
            self.assertLess(files.index("clip2_baseline.mp4"), files.index("clip10_landscape.mp4"))
            self.assertTrue(any(name.startswith("clip it's") for name in files))
            self.assertTrue(any("zzz_corrupt.mp4" in line and line.startswith("skipped") for line in proc.stdout.splitlines()))
            self.assertNotIn(".secret", proc.stdout)
            self.assertNotIn("tilde", proc.stdout)
            self.assertNotIn("notes.txt", proc.stdout)
            self.assertIn("clip15_tiny.mp4: clip shorter than 0.5s", proc.stdout)
            self.assertIn("clip18_hdr.mkv:", proc.stdout)
            self.assertIn("tone mapping", proc.stdout)
            self.assertNotIn("\nseed ", "\n" + proc.stdout)
            self.assertNotIn("-hide_banner", proc.stdout)

    def test_strict_exits_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cwd = Path(raw)
            proc = run_cli([str(self.fixtures), "--strict", "--dry-run", "--encoder", "x264"], cwd)
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("zzz_corrupt.mp4", proc.stderr)
            self.assertEqual(list(cwd.iterdir()), [])

    def test_fewer_than_two_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cwd = Path(raw)
            empty = cwd / "empty"
            empty.mkdir()
            proc = run_cli([str(empty), "--dry-run"], cwd)
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("at least 2", proc.stderr)
            self.assertEqual(list(cwd.iterdir()), [empty])

    def test_max_duration_and_random_seed(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cwd = Path(raw)
            limited = run_cli(
                [str(self.fixtures), "--dry-run", "--encoder", "x264", "--max-duration", "7"],
                cwd,
            )
            self.assertEqual(limited.returncode, 0, limited.stderr + limited.stdout)
            self.assertIn("included 2", limited.stdout)
            self.assertIn("left out by --max-duration", limited.stdout)
            first = run_cli(
                [str(self.fixtures), "--dry-run", "--order", "random", "--seed", "7", "--encoder", "x264"],
                cwd,
            )
            second = run_cli(
                [str(self.fixtures), "--dry-run", "--order", "random", "--seed", "7", "--encoder", "x264"],
                cwd,
            )
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertEqual(plan_files(first.stdout), plan_files(second.stdout))
            self.assertIn("seed 7", first.stdout)
            named = run_cli([str(self.fixtures), "--dry-run", "--order", "name", "--encoder", "x264"], cwd)
            self.assertNotEqual(plan_files(first.stdout), plan_files(named.stdout))

    def test_mtime_order_on_real_clips(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cwd = Path(raw)
            folder = cwd / "clips"
            folder.mkdir()
            names = ["a.mp4", "b.mp4", "c.mp4"]
            for name in names:
                synth(folder / name, width=160, height=90, fps=30, duration=0.5)
            times = {"a.mp4": 3000, "b.mp4": 1000, "c.mp4": 2000}
            for name, when in times.items():
                os.utime(folder / name, (when, when))
            proc = run_cli([str(folder), "--dry-run", "--order", "mtime", "--encoder", "x264"], cwd)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertEqual(plan_files(proc.stdout), ["b.mp4", "c.mp4", "a.mp4"])


class TestNormalize(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.fixtures = ensure_fixtures()

    def _normalize(self, name: str, dest: Path, **overrides: object):
        probe = probe_file(self.fixtures / name)
        settings = dict(width=320, height=180, fps=30, fit="pad", quality=32, encoder="libx264")
        settings.update(overrides)
        result = normalize_one(probe, dest, **settings)  # type: ignore[arg-type]
        return probe, result

    def _assert_frame(self, path: Path, width: int, height: int, fps: float) -> tuple[float, float]:
        video, audio, _fmt = video_audio(path)
        self.assertEqual(int(video["width"]), width)
        self.assertEqual(int(video["height"]), height)
        self.assertEqual(video.get("pix_fmt"), "yuv420p")
        self.assertEqual(video.get("codec_name"), "h264")
        self.assertEqual(audio.get("codec_name"), "pcm_s16le")
        self.assertEqual(int(audio["sample_rate"]), 48000)
        self.assertEqual(int(audio["channels"]), 2)
        self.assertEqual(video.get("sample_aspect_ratio", "1:1"), "1:1")
        vdur = float(video["duration"])
        adur = float(audio["duration"])
        self.assertLessEqual(abs(vdur - adur), (1.0 / fps) + 0.002)
        return vdur, adur

    def test_fit_modes_silent_audio_and_cache(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            folder = Path(raw)
            _probe, result = self._normalize("clip11_noaudio.mp4", folder / "silent.mov", fit="pad")
            self.assertFalse(result.cache_hit)
            self._assert_frame(folder / "silent.mov", 320, 180, 30)
            again = normalize_one(
                probe_file(self.fixtures / "clip11_noaudio.mp4"),
                folder / "silent.mov",
                width=320, height=180, fps=30, fit="pad", quality=32, encoder="libx264",
            )
            self.assertTrue(again.cache_hit)
            self._normalize("clip10_landscape.mp4", folder / "crop.mov", fit="crop", width=640, height=360)
            self._assert_frame(folder / "crop.mov", 640, 360, 30)
            self._normalize(
                "clip15_tiny.mp4", folder / "blur.mov",
                fit="blur", width=1920, height=1080, fps=30,
            )
            self._assert_frame(folder / "blur.mov", 1920, 1080, 30)

    def test_audio_padding_trimming_sar_and_hdr(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            folder = Path(raw)
            _probe, short = self._normalize("clip14_short_audio.mp4", folder / "short.mov")
            vdur, _adur = self._assert_frame(folder / "short.mov", 320, 180, 30)
            self.assertAlmostEqual(vdur, 3.0, delta=0.15)
            _probe, long = self._normalize("clip16_long_audio.mp4", folder / "long.mov")
            vdur, _adur = self._assert_frame(folder / "long.mov", 320, 180, 30)
            self.assertAlmostEqual(vdur, 2.0, delta=0.15)
            self.assertLess(vdur, 3.0)
            mono = probe_file(self.fixtures / "clip12_mono.mp4")
            self.assertEqual(mono.channels, 1)
            self.assertEqual(mono.sample_rate, 44100)
            self._normalize("clip12_mono.mp4", folder / "mono.mov")
            self._assert_frame(folder / "mono.mov", 320, 180, 30)
            sar = probe_file(self.fixtures / "clip17_sar.mp4")
            self.assertEqual((sar.sar_num, sar.sar_den), (2, 1))
            self._normalize("clip17_sar.mp4", folder / "sar.mov")
            self._assert_frame(folder / "sar.mov", 320, 180, 30)
            hdr = probe_file(self.fixtures / "clip18_hdr.mkv")
            self.assertTrue(any("clip18_hdr.mkv" in warning and "tone mapping" in warning for warning in hdr.warnings))
            rotated = probe_file(self.fixtures / "clip13_rotation.mp4")
            self.assertEqual(rotated.rotation, 90)
            self.assertEqual((rotated.width, rotated.height), (1920, 1080))

    def test_encoder_detection(self) -> None:
        names = encoder_names()
        self.assertIn("libx264", names)
        chosen = resolve_encoder("auto")
        self.assertIn(chosen, {"libx264", "h264_nvenc"})
        if "h264_nvenc" not in names:
            self.assertEqual(chosen, "libx264")
        self.assertEqual(resolve_encoder("x264"), "libx264")
        if "h264_nvenc" not in names:
            with self.assertRaises(AppError) as caught:
                resolve_encoder("nvenc")
            self.assertEqual(caught.exception.code, 2)


class TestEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.fixtures = ensure_fixtures()

    def test_full_folder_verifies_and_second_run_is_cached(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cwd = Path(raw)
            output = cwd / "out.mp4"
            common = [
                str(self.fixtures), "-o", str(output),
                "--encoder", "x264", "--quality", "30", "--jobs", "4", "--keep-cache",
            ]
            first = run_cli(common, cwd)
            self.assertEqual(first.returncode, 0, first.stdout + "\n" + first.stderr)
            self.assertTrue(output.is_file())
            self.assertRegex(first.stdout, r"\[\d+/\d+\] .+  \d+\.\ds  encoded")
            report_path = Path(str(output) + ".report.json")
            chapters_path = Path(str(output) + ".chapters.txt")
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["tool_version"], "1.0.0")
            self.assertEqual(report["encoder"], "libx264")
            self.assertEqual(report["arguments"]["encoder"], "x264")
            self.assertEqual(report["target"]["width"], 1080)
            self.assertEqual(report["target"]["height"], 1920)
            self.assertEqual(report["target"]["fps"], 30)
            self.assertEqual(report["totals"]["clip_count"], len(report["clips"]))
            self.assertGreaterEqual(len(report["clips"]), 2)
            skipped_names = [Path(item["path"]).name for item in report["skipped"]]
            self.assertIn("zzz_corrupt.mp4", skipped_names)
            self.assertFalse(any(name.startswith(".") or name.startswith("~") for name in skipped_names))
            self.assertNotIn(".secret.mp4", report_path.read_text(encoding="utf-8"))
            text = report_path.read_text(encoding="utf-8")
            self.assertIn("🎬", text)
            long_clip = next(clip for clip in report["clips"] if clip["source"].endswith("clip16_long_audio.mp4"))
            self.assertAlmostEqual(long_clip["duration"], 2.0, delta=0.2)
            self.assertLess(long_clip["duration"], 3.0)
            tiny = next(clip for clip in report["clips"] if clip["source"].endswith("clip15_tiny.mp4"))
            self.assertTrue(any("shorter than 0.5s" in warning for warning in tiny["warnings"]))
            hdr = next(clip for clip in report["clips"] if clip["source"].endswith("clip18_hdr.mkv"))
            self.assertTrue(any("clip18_hdr.mkv" in warning for warning in hdr["warnings"]))
            chapters = chapters_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(chapters), len(report["clips"]))
            self.assertTrue(chapters[0].startswith("00:00 "))
            self.assertIn("🎬", chapters_path.read_text(encoding="utf-8"))
            cache = cwd / ".shortsmerge_cache"
            movs = list(cache.glob("*.mov"))
            self.assertEqual(len(movs), len(report["clips"]))
            total = 0.0
            for mov in movs:
                video, audio, _fmt = video_audio(mov)
                vdur = float(video["duration"])
                adur = float(audio["duration"])
                self.assertLessEqual(abs(vdur - adur), (1.0 / 30) + 0.002, mov.name)
                total += vdur
            out_video, out_audio, out_fmt = video_audio(output)
            self.assertEqual(len([s for s in ffprobe_json(output)["streams"]]), 2)
            self.assertEqual(out_video["codec_name"], "h264")
            self.assertEqual(int(out_video["width"]), 1080)
            self.assertEqual(int(out_video["height"]), 1920)
            self.assertEqual(out_video["pix_fmt"], "yuv420p")
            self.assertEqual(out_audio["codec_name"], "aac")
            self.assertEqual(int(out_audio["sample_rate"]), 48000)
            self.assertEqual(int(out_audio["channels"]), 2)
            ov = float(out_video["duration"])
            oa = float(out_audio["duration"])
            self.assertLess(abs(ov - oa), 0.25)
            self.assertLessEqual(abs(ov - total), 0.25)
            self.assertAlmostEqual(report["totals"]["duration"], ov, delta=0.05)
            blob = output.read_bytes()
            self.assertLess(blob.find(b"moov"), blob.find(b"mdat"))
            rotations = [
                side.get("rotation")
                for side in (out_video.get("side_data_list") or [])
                if "rotation" in side
            ]
            self.assertTrue(all(abs(float(value)) % 360 < 1 for value in rotations))
            decode = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(output), "-f", "null", "-"],
                capture_output=True, text=True,
            )
            self.assertEqual(decode.returncode, 0, decode.stderr[-1000:])
            self._assert_orientation(output, report)
            second = run_cli(common + ["--overwrite"], cwd)
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            encoded = [line for line in second.stdout.splitlines() if re.search(r"  encoded$", line)]
            self.assertEqual(encoded, [], second.stdout)
            self.assertIn("cached", second.stdout)
            second_report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertTrue(all(clip["cache_hit"] for clip in second_report["clips"]))

    def _assert_orientation(self, output: Path, report: dict) -> None:
        landscape = next(clip for clip in report["clips"] if clip["source"].endswith("clip10_landscape.mp4"))
        rotated = next(clip for clip in report["clips"] if clip["source"].endswith("clip13_rotation.mp4"))
        land_crop = _crop_at(output, landscape["start"] + 0.3)
        rot_crop = _crop_at(output, rotated["start"] + 0.3)
        self.assertIsNotNone(land_crop, "landscape cropdetect")
        self.assertIsNotNone(rot_crop, "rotation cropdetect")
        assert land_crop is not None and rot_crop is not None
        self.assertLess(int(land_crop[1]), 1400)
        self.assertGreater(int(rot_crop[1]), 1800)
        self.assertGreater(int(rot_crop[0]), 1000)

    def test_fit_modes_via_cli(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cwd = Path(raw)
            folder = cwd / "clips"
            folder.mkdir()
            synth(folder / "a.mp4", width=320, height=240, fps=30, duration=0.5)
            synth(folder / "b.mp4", width=240, height=320, fps=24, duration=0.5, audio="none")
            for fit, canvas, width, height in (
                ("crop", "1080x1920", 1080, 1920),
                ("blur", "1920x1080", 1920, 1080),
                ("pad", "640x360", 640, 360),
            ):
                output = cwd / f"{fit}.mp4"
                proc = run_cli(
                    [
                        str(folder), "-o", str(output), "--fit", fit, "--canvas", canvas,
                        "--encoder", "x264", "--quality", "32", "--fps", "30", "--jobs", "2",
                    ],
                    cwd,
                )
                self.assertEqual(proc.returncode, 0, f"{fit}\n{proc.stdout}\n{proc.stderr}")
                video, _audio, _fmt = video_audio(output)
                self.assertEqual((int(video["width"]), int(video["height"])), (width, height), fit)

    def test_existing_output_and_output_inside_input(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cwd = Path(raw)
            folder = cwd / "clips"
            folder.mkdir()
            synth(folder / "a.mp4", width=160, height=90, fps=30, duration=0.5)
            synth(folder / "b.mp4", width=160, height=90, fps=30, duration=0.5)
            output = folder / "compilation.mp4"
            first = run_cli(
                [str(folder), "-o", str(output), "--encoder", "x264", "--quality", "34", "--fps", "30", "--canvas", "160x90"],
                cwd,
            )
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            stamp = output.stat().st_mtime_ns
            again = run_cli(
                [str(folder), "-o", str(output), "--encoder", "x264", "--quality", "34", "--fps", "30", "--canvas", "160x90"],
                cwd,
            )
            self.assertEqual(again.returncode, 2, again.stdout + again.stderr)
            self.assertIn("already exists", again.stderr)
            self.assertEqual(output.stat().st_mtime_ns, stamp)
            self.assertFalse(Path(str(output) + ".partial").exists())
            replaced = run_cli(
                [
                    str(folder), "-o", str(output), "--overwrite",
                    "--encoder", "x264", "--quality", "34", "--fps", "30", "--canvas", "160x90",
                ],
                cwd,
            )
            self.assertEqual(replaced.returncode, 0, replaced.stdout + replaced.stderr)
            report = json.loads(Path(str(output) + ".report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["totals"]["clip_count"], 2)


class TestCacheAndInterrupt(unittest.TestCase):
    def test_interrupt_keeps_finished_intermediates_and_resumes(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cwd = Path(raw)
            folder = cwd / "clips"
            folder.mkdir()
            synth(folder / "a.mp4", width=160, height=90, fps=30, duration=0.8)
            synth(folder / "b.mp4", width=160, height=90, fps=30, duration=0.8)
            output = cwd / "out.mp4"
            args = [
                sys.executable, "-m", "shortsmerge", str(folder), "-o", str(output),
                "--encoder", "x264", "--quality", "32", "--fps", "30",
                "--canvas", "160x90", "--jobs", "1",
            ]
            env = os.environ.copy()
            env["PYTHONPATH"] = str(ROOT)
            env["PYTHONUNBUFFERED"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            env["SHORTSMERGE_CLIP_DELAY"] = "8"
            stdout_path = cwd / "stdout.txt"
            stderr_path = cwd / "stderr.txt"
            with stdout_path.open("w", encoding="utf-8") as stdout, stderr_path.open("w", encoding="utf-8") as stderr:
                proc = subprocess.Popen(
                    args,
                    cwd=cwd,
                    env=env,
                    stdout=stdout,
                    stderr=stderr,
                    start_new_session=True,
                )
                deadline = time.time() + 60
                movs: list[Path] = []
                while time.time() < deadline:
                    movs = list((cwd / ".shortsmerge_cache").glob("*.mov"))
                    if movs:
                        break
                    if proc.poll() is not None:
                        break
                    time.sleep(0.05)
                self.assertTrue(movs, f"no intermediate appeared\n{stdout_path.read_text()}\n{stderr_path.read_text()}")
                os.kill(proc.pid, signal.SIGINT)
                try:
                    code = proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    code = proc.wait(timeout=10)
                finished = list(movs)
            self.assertEqual(code, 130, stderr_path.read_text() + stdout_path.read_text())
            self.assertIn("interrupted", stderr_path.read_text())
            self.assertFalse(output.exists())
            self.assertFalse(Path(str(output) + ".partial").exists())
            self.assertTrue(all(path.is_file() and path.stat().st_size > 0 for path in finished))
            resumed = run_cli(
                [
                    str(folder), "-o", str(output), "--encoder", "x264", "--quality", "32",
                    "--fps", "30", "--canvas", "160x90", "--jobs", "1", "--keep-cache",
                ],
                cwd,
            )
            self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
            self.assertIn("cached", resumed.stdout)
            report = json.loads(Path(str(output) + ".report.json").read_text(encoding="utf-8"))
            self.assertTrue(any(clip["cache_hit"] for clip in report["clips"]))


class TestReportBatchManifest(unittest.TestCase):
    def _tiny_tree(self, root: Path, count: int) -> None:
        root.mkdir(parents=True, exist_ok=True)
        for index in range(count):
            synth(root / f"c{index}.mp4", width=160, height=90, fps=30, duration=0.5)

    def test_manifest_order_and_repeats(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cwd = Path(raw)
            folder = cwd / "clips"
            self._tiny_tree(folder, 3)
            manifest = cwd / "order.txt"
            manifest.write_text("# comment\n\nc2.mp4\nc0.mp4\nc0.mp4\n", encoding="utf-8")
            output = cwd / "out.mp4"
            proc = run_cli(
                [
                    str(folder), "-o", str(output), "--manifest", str(manifest),
                    "--order", "random", "--seed", "1",
                    "--encoder", "x264", "--quality", "34", "--fps", "30", "--canvas", "160x90",
                ],
                cwd,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            report = json.loads(Path(str(output) + ".report.json").read_text(encoding="utf-8"))
            names = [Path(clip["source"]).name for clip in report["clips"]]
            self.assertEqual(names, ["c2.mp4", "c0.mp4", "c0.mp4"])
            chapters = Path(str(output) + ".chapters.txt").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(chapters), 3)
            self.assertTrue(chapters[0].startswith("00:00 "))
            self.assertIsNone(report["arguments"]["seed"])

    def test_batch_continues_after_a_failed_folder(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cwd = Path(raw)
            root = cwd / "projects"
            self._tiny_tree(root / "a_good", 2)
            self._tiny_tree(root / "b_bad", 1)
            self._tiny_tree(root / "c_good", 2)
            out_dir = cwd / "outs"
            proc = run_cli(
                [
                    str(root), "--batch", "-o", str(out_dir),
                    "--encoder", "x264", "--quality", "34", "--fps", "30", "--canvas", "160x90", "--jobs", "2",
                ],
                cwd,
            )
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertTrue((out_dir / "a_good.mp4").is_file())
            self.assertTrue((out_dir / "c_good.mp4").is_file())
            self.assertFalse((out_dir / "b_bad.mp4").exists())
            self.assertIn("batch summary", proc.stdout)
            self.assertIn("== a_good ==", proc.stdout)
            self.assertIn("== c_good ==", proc.stdout)
            self.assertIn("at least 2", proc.stderr)


def _crop_at(path: Path, seconds: float) -> tuple[str, str, str, str] | None:
    # -ss before -i. After -i, this ffmpeg build decodes from t=0 and cropdetect's
    # "limit:24" is easy to mistake for a timestamp.
    proc = subprocess.run(
        [
            "ffmpeg", "-hide_banner",
            "-ss", f"{seconds:.3f}",
            "-i", str(path),
            "-frames:v", "8",
            "-vf", "cropdetect=limit=24:round=2",
            "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
    )
    crops = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", proc.stderr)
    if not crops:
        return None
    return crops[-1]  # type: ignore[return-value]


class TestStress(unittest.TestCase):
    def test_one_hundred_clips_stay_within_a_flat_rss(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cwd = Path(raw)
            folder = cwd / "many"
            folder.mkdir()
            specs = (
                (160, 90, "stereo"),
                (90, 160, "stereo"),
                (128, 96, "none"),
                (160, 160, "mono"),
            )

            def make(index: int) -> None:
                width, height, audio = specs[index % len(specs)]
                synth(
                    folder / f"clip{index:03d}.mp4",
                    width=width, height=height, fps=30, duration=0.5, audio=audio,
                )

            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(make, range(100)))
            peak10 = _run_measured(
                self,
                cwd,
                [str(folder), "-o", str(cwd / "ten.mp4"), "--manifest", str(_manifest(folder, 10)),
                 "--encoder", "x264", "--quality", "35", "--fps", "30", "--canvas", "160x90", "--jobs", "2"],
            )
            peak100 = _run_measured(
                self,
                cwd,
                [str(folder), "-o", str(cwd / "hundred.mp4"),
                 "--encoder", "x264", "--quality", "35", "--fps", "30", "--canvas", "160x90", "--jobs", "2"],
            )
            if peak10 is None or peak100 is None:
                print("RSS was not verified (ps unavailable)", flush=True)
                return
            limit = max(peak10 * 3, peak10 + 150 * 1024)
            self.assertLess(peak100, limit, f"peak10={peak10}KB peak100={peak100}KB")
            self.assertLess(peak100, 250 * 1024, f"peak100={peak100}KB")


def _manifest(folder: Path, count: int) -> Path:
    path = folder.parent / f"first_{count}.txt"
    lines = [f"clip{index:03d}.mp4" for index in range(count)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _run_measured(case: unittest.TestCase, cwd: Path, args: list[str]) -> int | None:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("SHORTSMERGE_CLIP_DELAY", None)
    proc = subprocess.Popen(
        [sys.executable, "-m", "shortsmerge", *args],
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    peaks: list[int] = []
    while proc.poll() is None:
        measurement = _rss_kb(proc.pid)
        if measurement is not None:
            peaks.append(measurement)
        time.sleep(0.2)
    stdout, stderr = proc.communicate()
    case.assertEqual(proc.returncode, 0, stdout + "\n" + stderr)
    if not peaks:
        return None
    return max(peaks)


def _rss_kb(pid: int) -> int | None:
    try:
        out = subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)], text=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    text = out.strip()
    if not text:
        return None
    try:
        return int(text.split()[0])
    except ValueError:
        return None


if __name__ == "__main__":
    unittest.main()

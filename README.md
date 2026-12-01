# shortsmerge

Compile a folder of short clips into one upload-ready MP4. Hard cuts only. Each clip is normalized to the same H.264 + PCM intermediate, then the intermediates are concatenated with the video stream copied. Audio is encoded to AAC once, at the end.

Python 3.10+ and FFmpeg 6.0+ (with ffprobe) on `PATH`. No third-party Python packages.

## Install

```bash
python3 -m pip install -e .
shortsmerge --help
```

Homebrew Python on macOS refuses a system-wide install (PEP 668). Use a virtualenv:

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/shortsmerge --help
```

From this directory, without installing:

```bash
python3 -m shortsmerge --help
```

### Linux

Ubuntu 24.04's `ffmpeg` package is 6.1 and works. Ubuntu 22.04's package is 4.4, and this tool rejects anything older than 6.0. Python must be 3.10 or newer. Use a virtualenv. System pip is blocked on current Debian and Ubuntu.

```bash
sudo apt update
sudo apt install -y git ffmpeg python3 python3-venv python3-pip
ffmpeg -version
git clone https://github.com/joefebrian/shortsmerge.git
cd shortsmerge
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/shortsmerge --help
```

Compile one folder, or every immediate subfolder:

```bash
.venv/bin/shortsmerge ./clips
.venv/bin/shortsmerge /path/to/ReelFren --batch -o ~/compiled
```

Run the command from a local disk, not from a Drive mount. The cache directory `.shortsmerge_cache/` is created in the working directory.

If `ffmpeg` or `ffprobe` is missing or older than 6.0, the tool exits 2 and prints an install command for the detected OS:

| OS | Command |
| --- | --- |
| macOS | `brew install ffmpeg` |
| Windows | `winget install Gyan.FFmpeg` |
| Linux | `sudo apt install ffmpeg` |

## Usage

```bash
shortsmerge ./clips
shortsmerge ./clips --dry-run
shortsmerge ./clips -o ./out/compilation_01.mp4 --order random --seed 7 --max-duration 600
shortsmerge ./clips --canvas 1920x1080 --fit blur
shortsmerge ./projects --batch
```

`./clips` is a folder of videos. `./projects` is a folder of those folders. Default output is `./output/<input_dir_name>.mp4`. With `--batch`, `-o` is a directory (default `./output`) and each subfolder becomes `<name>.mp4`.

## Flags

| Flag | Default | Behavior |
| --- | --- | --- |
| `-o`, `--output PATH` | `./output/<input_dir_name>.mp4` | Output file. With `--batch`, a directory. |
| `--batch` | off | Each immediate subfolder is its own compilation. |
| `--order name\|mtime\|random` | `name` | `name` is a natural sort (`clip2` before `clip10`). |
| `--seed INT` | none | Makes `--order random` reproducible. Printed when random order picks one. |
| `--manifest FILE` | none | One clip path per line. Sets the order and overrides `--order`. Repeats allowed. `#` comments and blank lines ignored. |
| `--canvas WxH` | `1080x1920` | Even width and height, at least 2. |
| `--fit pad\|crop\|blur` | `pad` | How a different aspect ratio fills the canvas. |
| `--fps auto\|N` | `auto` | Output frame rate. |
| `--max-duration SECONDS` | none | Stop before the next whole clip would exceed this. Clips are not trimmed. |
| `--quality N` | `20` | x264 CRF or NVENC CQ, 0–51. Lower is better and bigger. |
| `--encoder auto\|nvenc\|x264` | `auto` | One encoder for the whole run. |
| `--jobs N` | `auto` | Parallel normalize workers. `auto` is 2 with NVENC, otherwise `max(1, cpu_count // 4)`. |
| `--strict` | off | Abort on the first bad clip. |
| `--dry-run` | off | Print the plan and write nothing. Exit 0. |
| `--overwrite` | off | Replace an existing output. |
| `--keep-cache` | off | Keep intermediates after a successful run. |
| `--verbose` | off | Print ffmpeg commands and stderr. |

## What it accepts

Non-recursive. Extensions: `.mp4` `.mov` `.m4v` `.mkv` `.webm` `.avi` (any case). Hidden files, names starting with `~`, and `*.tmp` `*.temp` `*.partial` `*.part` `*.crdownload` are ignored. The output file and `.shortsmerge_cache/` are never picked up as inputs, even when they sit inside the input folder.

A clip with no video stream, an empty file, an unknown or zero duration, or a probe error is skipped. `--strict` turns that skip into exit 2. Fewer than 2 valid clips exits 2.

## Fit and frame rate

- `pad`: scale to fit, center, black bars.
- `crop`: scale to cover, center-crop.
- `blur`: same clip scaled to cover, blurred and darkened, with the fitted clip centered on top.
- A clip that already matches the canvas aspect is only scaled.

`--fps auto` snaps each clip to the nearest of 24, 25, 30, 50, 60 (a tie picks the higher rate) and chooses the rate that covers the most included duration (a tie picks the lower rate). The chosen rate is printed. Clips with an unknown frame rate are included and do not vote. If nobody votes, the rate is 30.

## Encoder

`auto` uses `h264_nvenc` only when ffmpeg lists it and a 1-second test encode succeeds. Otherwise `libx264` preset `veryfast`. `--encoder nvenc` exits 2 when that test fails. `auto` does not fail just because NVENC is absent. If NVENC is listed but the test encode fails, one note is printed and the run uses libx264.

## Cache

`.shortsmerge_cache/` in the working directory. The key hashes the absolute path, size, mtime, target parameters, encoder settings, and tool version. A hit skips the encode. A successful run deletes that run's intermediates unless `--keep-cache`. A failed or interrupted run keeps finished intermediates so the next run resumes. Encodes write `*.partial` and rename into place.

## Files next to the output

- `<output>.report.json` — version, arguments, target, encoder, per-clip timing and warnings, skipped clips, totals.
- `<output>.chapters.txt` — one line per included clip: timestamp then the filename stem. First line is `00:00`. `MM:SS` under one hour, `HH:MM:SS` at and above one hour.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Success. Skipped clips are still listed. |
| 2 | Usage or input error (missing ffmpeg, bad flags, too few clips, output exists, bad clip under `--strict`). |
| 3 | Render or verification failure. The cache is kept. |
| 130 | Interrupted (Ctrl+C). No partial output file. Finished cache entries stay. |

In `--batch`, one failed folder does not stop the others. The process exit code is the worst code, and the summary has one row per folder.

## Troubleshooting

**Broken or drifting output from a hand-rolled concat.** Mixed frame rates, time bases, and missing audio tracks cannot be stream-copied. This tool re-encodes every clip to one intermediate first. Do not point ffmpeg at the originals yourself and expect the same result.

**`output already exists`.** Pass `--overwrite`, or pick another `-o`.

**A clip was skipped.** The plan and the report name the file and the reason (probe error, no video, empty, unknown duration). `--strict` stops on the first one. `--verbose` shows the ffmpeg command and stderr. On an ffmpeg failure the last 20 stderr lines are printed anyway.

**Verification failed (exit 3).** The output did not match the target resolution, frame rate, pixel format, or stream count. Audio and video must stay within 0.25 s of each other. The output may run longer than the sum of the clips by 0.25 s plus one frame per cut, because stream-copy concat extends each junction. The cache is left in place. Delete the bad output and rerun; finished intermediates are reused.

**`h264_nvenc` failed.** Use `--encoder x264` or `--encoder auto`. A machine without an NVIDIA encoder is expected to take the x264 path.

**10-bit or HDR source.** Converted to 8-bit yuv420p with no tone mapping. The warning names the file. Colors can look flat. Tone mapping is out of scope for v1.

**Free space warning.** Printed when free space at the cache or the output directory is below 3× the total input size. The run still starts.

**Interrupted run.** Exit 130. The final MP4 is not left half-written. Run the same command again to resume from finished intermediates.

**Second run still encodes.** The cache key includes path, size, mtime, canvas, fps, fit, quality, and encoder. Any of those changing is a miss. The cache lives in the current working directory, so a different cwd is also a miss.

## Assumptions

- The PRD's OS placeholder was filled from this machine: macOS, Python 3.12, FFmpeg 8.x. The code stays cross-platform. NVENC flags (`p4`, `hq`, `vbr`, `cq`, `bf 0`) are selected only after a successful 1-second test encode. This Mac has no `h264_nvenc`, so they were not exercised on a GPU here.
- Phone rotation is applied by ffmpeg's default autorotate (display matrix or a `rotate` tag). The tool does not add a transpose and does not pass `-noautorotate`. The probed angle is snapped to the nearest 90 degrees.
- Duration comes from the video stream, then `duration_ts × time_base`, then the container duration. Some 10-bit files only have a container duration.
- An unknown frame rate is a warning, not a bad clip.
- Sample aspect ratio is baked with `scale=trunc(iw*sar/2)*2` before the fit. `setsar=1` follows.
- BT.709 tags are set with `setparams` inside the video filter. Standalone ffmpeg color flags did not stick on FFmpeg 8.
- Silent clips get `anullsrc` as a second input. Audio is `aresample=48000,apad=whole_dur=DUR` and cut with `-t DUR` (the probed video duration). `-shortest` is not used; it cut audio short by up to 41 ms in testing.
- Blur uses `boxblur` with radius `max(1, min(30, min(W,H)//8))` and `eq=brightness=-0.08`.
- Intermediates are `.mov` (H.264 + PCM s16le, timescale 90000). The concat output is `.mp4`. Both temp files end in `.partial`, so ffmpeg is told `-f mov` or `-f mp4` explicitly. FFmpeg 8 will not guess the muxer from that suffix.
- The first video stream and the first audio stream are used. Cover art (`attached_pic`) is ignored. Subtitle and data streams are dropped.
- A filename that contains a newline is a bad clip, because the concat list is line-oriented.
- `--batch` cannot be combined with `--manifest`. With `--batch`, `-o` must not be an `.mp4` path.
- Manifest paths are resolved against the input directory, then the manifest's directory, then the working directory.
- `--order random` without `--seed` draws a seed, prints it, and stores it in the report.
- `--quality` must be 0–51. `--max-duration` must be positive. Canvas dimensions must be even.
- Cache files live in `./.shortsmerge_cache` (the process working directory), not inside the input folder.
- Ctrl+C and SIGTERM set a cancel flag and kill ffmpeg children. They do not raise from the signal handler. A second identical signal uses the default action. SIGTERM exits 143.
- There is no `--version` flag. The version is in `--help` and in `report.json`.
- No transitions, loudness normalization, captions, downloads, GUI, or in-clip trimming.

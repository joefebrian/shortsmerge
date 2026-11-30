# AGENTS.md

Conventions for later sessions. Be concise. Match the surrounding code. Do not add the non-goals (transitions, music, loudness, captions, overlays, URL download, GUI, trimming inside a clip).

## Run

- Python 3.10+. On this machine use `/opt/homebrew/bin/python3.12`. System `python3` is 3.9 and is too old.
- Tests: `python3.12 -m unittest` from the repo root. `tests/make_fixtures.py` is not a test module. Fixtures regenerate when the stamp in that file changes.
- CLI: `python3.12 -m shortsmerge` or the `shortsmerge` console script from `pyproject.toml`.
- FFmpeg and ffprobe 6+ must be on `PATH`. Call them with argument lists. Never `shell=True`.

## Architecture

Normalize every clip to one identical intermediate, then concat with the video stream copied. Do not build a `filter_complex` concat over the inputs. Do not stream-copy the original clips.

| Module | Role |
| --- | --- |
| `cli.py` | argparse, exit codes, `entrypoint` |
| `discover.py` | non-recursive scan, natural sort |
| `probe.py` | ffprobe JSON → `ProbeInfo` |
| `plan.py` | order, fps, max-duration, plan table |
| `ffmpeg_util.py` | subprocess wrapper, signals, version check |
| `normalize.py` | fit filters, encoder, parallel workers |
| `cache.py` | `.shortsmerge_cache/` keys |
| `concat.py` | ffconcat list and the final pass |
| `verify.py` | output checks (failure → exit 3, cache kept) |
| `report.py` | `report.json`, `chapters.txt` |
| `pipeline.py` | one folder, and `--batch` |
| `errors.py` | `AppError` (`.code`), `BadClip` |

## Encode rules

- GOP = `max(1, round(fps * 2))`. x264: `veryfast`, `sc_threshold 0`, `keyint_min` = GOP. NVENC: `p4`, `hq`, `vbr`, `cq`, `b:v 0`, `bf 0`. One encoder per run.
- Video filter always starts with `scale=trunc(iw*sar/2)*2:trunc(ih/2)*2,setsar=1`, then pad / crop / blur, then `setsar=1,fps,format=yuv420p,setparams=range=tv:...bt709`. Color flags outside the filter do not persist on FFmpeg 8.
- Rotation: default ffmpeg autorotate. Do not also transpose, and do not pass `-noautorotate`.
- Audio: PCM s16le, 48 kHz, stereo, `aresample=48000,apad=whole_dur=DUR` and `-t DUR`. No `-shortest`. AAC 192k happens only in `concat.py`.
- No-audio clips add `-f lavfi -i anullsrc=channel_layout=stereo:sample_rate=48000` and map `1:a:0`.
- Duration for `-t` is the probed video duration: stream duration, else `duration_ts * time_base`, else format duration.
- Temp outputs are `str(path) + ".partial"` (not `with_suffix`). Pass `-f mov` on normalize and `-f mp4` on concat. FFmpeg 8 cannot guess the muxer from `.partial`.
- stdin is `DEVNULL`. `-sn -dn -nostdin -map_metadata -1 -video_track_timescale 90000`.

## Signals and cache

- The signal handler sets `cancel_event` and kills child process groups. It does not raise. A second identical signal restores `SIG_DFL` and re-sends.
- Strict mode stops workers with its own event. Do not reuse `cancel_event` for a bad clip, or a later run in the same process looks interrupted.
- `FFmpegError` stores `.command`, not `.args`.
- `SHORTSMERGE_CLIP_DELAY` (seconds) sleeps after a successful `os.replace` of an intermediate and before the duration probe, via `cancel_event.wait`. Test seam only. Cap is 30s. Unset it in normal runs.
- Bump `FILTER_REV` in `cache.py` when the filter graph or mux options change.

## Tests

Assert with ffprobe. Cropdetect on a concatenated file must put `-ss` before `-i`. Output seeking on FFmpeg 8 stayed at t=0, and cropdetect's `limit:24` looks like a timestamp.

`tests/test_shortsmerge.py` drives the CLI in a subprocess so signal handlers do not hit the unittest process. The interrupt test sends `SIGINT` to the child pid, expects exit 130, no final mp4, and a cache hit on resume.

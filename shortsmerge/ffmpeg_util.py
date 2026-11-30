"""Subprocess wrapper for ffmpeg and ffprobe.

Commands are argument lists. shell=True is never used. Child processes are
tracked so Ctrl+C can kill them.
"""

from __future__ import annotations

import os
import platform
import shutil
import signal
import subprocess
import threading
from dataclasses import dataclass

from shortsmerge.errors import AppError

cancel_event = threading.Event()
_children_lock = threading.Lock()
_children: set[subprocess.Popen[bytes]] = set()
_installed = False
_interrupt_signal = signal.SIGINT


@dataclass
class CommandResult:
    returncode: int
    stdout: str
    stderr: str
    args: list[str]


class FFmpegError(Exception):
    def __init__(self, command: list[str], returncode: int, stderr: str) -> None:
        self.command = list(command)
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(stderr_tail(stderr) or f"exited {returncode}")


def stderr_tail(stderr: str, lines: int = 20) -> str:
    kept = [line for line in stderr.splitlines() if line.strip()]
    return "\n".join(kept[-lines:])


def reset_cancel() -> None:
    cancel_event.clear()


def request_cancel() -> None:
    cancel_event.set()
    kill_children()


def kill_children() -> None:
    with _children_lock:
        procs = list(_children)
    for proc in procs:
        _kill(proc)


def _kill(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            proc.kill()
            return
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except (ProcessLookupError, PermissionError, OSError):
            pass


def install_signal_handlers() -> None:
    global _installed
    if _installed:
        return
    _installed = True

    def handle(signum: int, _frame: object) -> None:
        global _interrupt_signal
        # A second signal falls through to the default action so a stuck process can still die.
        if cancel_event.is_set() and _interrupt_signal == signum:
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)
            return
        _interrupt_signal = signum
        request_cancel()

    signal.signal(signal.SIGINT, handle)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, handle)


def interrupt_exit_code() -> int:
    if _interrupt_signal == getattr(signal, "SIGTERM", None):
        return 143
    return 130


def _popen_kwargs() -> dict[str, object]:
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return {"creationflags": flags}
    return {"start_new_session": True}


def run_command(
    args: list[str],
    *,
    verbose: bool = False,
    timeout: float | None = None,
    check: bool = True,
) -> CommandResult:
    """Run a command. Raises FFmpegError when check is set and the exit code is non-zero."""
    if cancel_event.is_set():
        raise KeyboardInterrupt
    if verbose:
        import shlex

        print(shlex.join(args), flush=True)
    proc = subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **_popen_kwargs(),
    )
    with _children_lock:
        _children.add(proc)
    try:
        try:
            out_b, err_b = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            _kill(proc)
            out_b, err_b = proc.communicate()
            stderr = _decode(err_b) + f"\ncommand timed out after {timeout:.0f}s"
            raise FFmpegError(args, proc.returncode or -1, stderr) from exc
        except KeyboardInterrupt:
            _kill(proc)
            try:
                proc.communicate(timeout=2)
            except (subprocess.TimeoutExpired, OSError):
                pass
            raise
    finally:
        with _children_lock:
            _children.discard(proc)
    stdout = _decode(out_b)
    stderr = _decode(err_b)
    if len(stderr) > 200_000:
        stderr = stderr[-200_000:]
    if verbose and stderr.strip():
        print(stderr, file=_stderr(), end="" if stderr.endswith("\n") else "\n")
    if cancel_event.is_set() and proc.returncode != 0:
        raise KeyboardInterrupt
    if check and proc.returncode != 0:
        raise FFmpegError(args, proc.returncode or 1, stderr)
    return CommandResult(proc.returncode or 0, stdout, stderr, args)


def _decode(data: bytes | None) -> str:
    return (data or b"").decode("utf-8", "replace")


def _stderr():
    import sys

    return sys.stderr


def require_ffmpeg() -> None:
    missing = [name for name in ("ffmpeg", "ffprobe") if shutil.which(name) is None]
    if missing:
        raise AppError(_install_message(missing), code=2)
    for name in ("ffmpeg", "ffprobe"):
        major = _major_version(name)
        if major is None or major < 6:
            raise AppError(
                f"{name} 6.0 or newer is required. Found: {_version_line(name) or 'unknown version'}.\n"
                + _install_message([name]),
                code=2,
            )


def _major_version(binary: str) -> int | None:
    line = _version_line(binary)
    if not line:
        return None
    import re

    match = re.search(r"(\d+)\.\d+", line)
    if not match:
        return None
    return int(match.group(1))


def _version_line(binary: str) -> str:
    try:
        result = run_command([binary, "-version"], check=False, timeout=20)
    except FFmpegError as exc:
        return exc.stderr
    text = result.stdout or result.stderr
    return text.splitlines()[0] if text else ""


def _install_message(missing: list[str]) -> str:
    system = platform.system()
    if system == "Darwin":
        hint = "brew install ffmpeg"
    elif system == "Windows":
        hint = "winget install Gyan.FFmpeg"
    else:
        hint = "sudo apt install ffmpeg"
    names = ", ".join(missing)
    return (
        f"{names} not found on PATH, or older than 6.0.\n"
        f"Install FFmpeg 6.0 or newer (the package includes ffprobe) and open a new terminal.\n"
        f"Detected OS: {system}. Suggested command: {hint}"
    )


def ffprobe_json(path: str, *, verbose: bool = False, timeout: float = 60) -> dict:
    import json

    result = run_command(
        [
            "ffprobe",
            "-hide_banner",
            "-loglevel",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            path,
        ],
        verbose=verbose,
        timeout=timeout,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        detail = stderr_tail(result.stderr, 5) or f"ffprobe exited {result.returncode}"
        raise FFmpegError(result.args, result.returncode, detail)
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise FFmpegError(result.args, result.returncode, f"ffprobe returned invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise FFmpegError(result.args, result.returncode, "ffprobe returned unexpected JSON")
    return data


def encoder_names(*, verbose: bool = False) -> set[str]:
    result = run_command(
        ["ffmpeg", "-hide_banner", "-encoders"],
        verbose=verbose,
        timeout=30,
        check=True,
    )
    names: set[str] = set()
    for line in (result.stdout + "\n" + result.stderr).splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].startswith(("V", "A", ".")):
            # Lines look like " V....D libx264  description".
            if parts[0][0] in "VAS" or parts[0].startswith("."):
                names.add(parts[1])
    return names


def loglevel(verbose: bool) -> str:
    return "info" if verbose else "error"

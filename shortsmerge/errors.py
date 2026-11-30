"""Errors that map onto the CLI exit codes."""

from __future__ import annotations


class AppError(Exception):
    """A failure the CLI can report without a traceback.

    code 2 is a usage or input error. code 3 is a render or verification failure.
    """

    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code

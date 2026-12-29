"""Subprocess implementation of the CommandRunner port."""

from __future__ import annotations

import subprocess
from pathlib import Path

from pythonlint.repository import CommandResult, CommandRunner


class SubprocessRunner(CommandRunner):
    def run(self, args: list[str], cwd: Path, input_bytes: bytes | None = None) -> CommandResult:
        try:
            proc = subprocess.run(
                args,
                cwd=cwd,
                input=input_bytes,
                capture_output=True,
                timeout=60,
            )
        except subprocess.TimeoutExpired as exc:
            return CommandResult(returncode=124, stderr=str(exc).encode("utf-8", errors="replace"))
        except OSError as exc:
            return CommandResult(returncode=1, stderr=str(exc).encode("utf-8", errors="replace"))
        return CommandResult(
            returncode=proc.returncode,
            stdout=proc.stdout or b"",
            stderr=proc.stderr or b"",
        )

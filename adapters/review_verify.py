"""Outer adapters for target-repo native verification files and process execution."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from collections.abc import Mapping, Sequence

from review.model import VerificationProcessResult


class LocalVerificationFiles:
    """Reads top-level verification declaration files without modifying anything."""

    def __init__(self, max_bytes: int = 2 * 1024 * 1024) -> None:
        self.max_bytes = max_bytes

    def read_text(self, root: Path, rel_path: str) -> str | None:
        if Path(rel_path).is_absolute() or ".." in Path(rel_path).parts:
            return None
        candidate = (root / rel_path).resolve()
        try:
            candidate.relative_to(root.resolve())
        except ValueError:
            return None
        if not candidate.is_file():
            return None
        try:
            if candidate.stat().st_size > self.max_bytes:
                return None
            return candidate.read_bytes().decode("utf-8", errors="replace")
        except OSError:
            return None


class LocalVerificationProcess:
    """Runs native verification argv arrays without shell, stdin closed, bounded timeout."""

    def run(
        self,
        argv: Sequence[str],
        cwd: Path,
        extra_env: Mapping[str, str],
        timeout_seconds: float,
    ) -> VerificationProcessResult:
        env = dict(os.environ)
        env.update({str(k): str(v) for k, v in extra_env.items()})
        timeout = max(0.05, float(timeout_seconds))
        try:
            proc = subprocess.run(
                [str(a) for a in argv],
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout if isinstance(exc.stdout, bytes) else b""
            err = exc.stderr if isinstance(exc.stderr, bytes) else b""
            return VerificationProcessResult(
                returncode=124,
                stdout=out.decode("utf-8", errors="replace"),
                stderr=(err.decode("utf-8", errors="replace") + f"\n[timeout after {timeout:.1f}s]").strip(),
                timed_out=True,
            )
        except OSError as exc:
            return VerificationProcessResult(
                returncode=127,
                stdout="",
                stderr=f"无法启动原生验证命令: {exc}",
            )
        return VerificationProcessResult(
            returncode=proc.returncode,
            stdout=proc.stdout.decode("utf-8", errors="replace") if proc.stdout else "",
            stderr=proc.stderr.decode("utf-8", errors="replace") if proc.stderr else "",
        )

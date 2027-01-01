"""Outer adapters for target-repo native verification files and process execution."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import tomllib
from pathlib import Path
from collections.abc import Mapping, Sequence
from typing import Any

from review.model import ReviewUsageError, VerificationInputs, VerificationPolicy, VerificationProcessResult
from adapters.redaction import SecretRedactor


class EnvironmentVerificationPolicyLoader:
    """Loads verification time budgets from environment variables with strict validation."""

    def __init__(self, environ: Mapping[str, str] | None = None) -> None:
        self.environ = os.environ if environ is None else environ

    def load(self) -> VerificationPolicy:
        return VerificationPolicy(
            per_command_timeout_seconds=self._budget_seconds(
                VerificationPolicy.PER_COMMAND_TIMEOUT_ENV,
                VerificationPolicy.DEFAULT_PER_COMMAND_TIMEOUT_SECONDS,
            ),
            total_timeout_seconds=self._budget_seconds(
                VerificationPolicy.TOTAL_TIMEOUT_ENV,
                VerificationPolicy.DEFAULT_TOTAL_TIMEOUT_SECONDS,
            ),
        )

    def _budget_seconds(self, name: str, default: float) -> float:
        raw = self.environ.get(name)
        if raw is None or not raw.strip():
            return default
        text = raw.strip()
        try:
            value = float(text)
        except ValueError:
            raise ReviewUsageError(
                f"环境变量 {name} 的值 {raw!r} 不是数字；验证预算须为正数秒（有限且大于 0，例如 300）"
            ) from None
        if not math.isfinite(value) or value <= 0:
            raise ReviewUsageError(
                f"环境变量 {name} 的值 {raw!r} 非法；验证预算须为正数秒（有限且大于 0，例如 300）"
            )
        return value


class VerificationTailSummarizer:
    """Combines, redacts, and truncates verification stdout/stderr into a bounded tail summary."""

    def __init__(
        self,
        redactor: SecretRedactor | None = None,
        max_chars: int = 2000,
    ) -> None:
        self.redactor = redactor or SecretRedactor()
        self.max_chars = max_chars

    def summarize(self, stdout: str, stderr: str) -> str:
        return self.summarize_with_limit(stdout, stderr, None)

    def summarize_with_limit(self, stdout: str, stderr: str, max_chars: int | None) -> str:
        limit = self.max_chars if max_chars is None else max_chars
        parts: list[str] = []
        clean_out = (stdout or "").strip("\n")
        clean_err = (stderr or "").strip("\n")
        if clean_out:
            parts.append(clean_out)
        if clean_err:
            parts.append(clean_err)
        combined = "\n".join(parts)
        combined = self.redactor.redact(combined)
        if len(combined) > limit:
            return "…（尾部截断）…\n" + combined[-max(0, limit - 20) :]
        return combined


class LocalVerificationDeclarationParser:
    """Parses Makefile, package.json, and pyproject.toml text into domain facts."""

    MAKEFILE_TARGET_RE = re.compile(
        r"^([A-Za-z0-9][A-Za-z0-9_.-]*(?:[ \t]+[A-Za-z0-9][A-Za-z0-9_.-]*)*)[ \t]*::?(?![=])"
    )

    def build_inputs(
        self,
        makefile: str | None = None,
        package_json: str | None = None,
        pyproject: str | None = None,
        present_files: Sequence[str] = (),
        changed_paths: Sequence[str] = (),
    ) -> VerificationInputs:
        tool_names, requirements = self.pyproject_facts(pyproject)
        return VerificationInputs(
            make_targets=self.makefile_targets(makefile),
            pyproject_tool_names=tool_names,
            python_requirements=requirements,
            package_scripts=self.package_script_items(package_json),
            present_files=tuple(present_files),
            changed_paths=tuple(changed_paths),
            make_prerequisites=self.makefile_prerequisites(makefile),
        )

    def makefile_targets(self, text: str | None) -> tuple[str, ...]:
        if text is None:
            return ()
        found: list[str] = []
        for raw_line in text.splitlines():
            if raw_line.startswith("\t") or raw_line.lstrip().startswith("#"):
                continue
            match = self.MAKEFILE_TARGET_RE.match(raw_line)
            if not match:
                continue
            for token in match.group(1).split():
                if token.startswith(".") or "%" in token or "$" in token:
                    continue
                if token not in found:
                    found.append(token)
        return tuple(found)

    def makefile_prerequisites(self, text: str | None) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """Parse rule-line prerequisites per Makefile target, merged in order without duplicates."""
        if text is None:
            return ()
        merged: dict[str, list[str]] = {}
        for raw_line in text.splitlines():
            if raw_line.startswith("\t") or raw_line.lstrip().startswith("#"):
                continue
            match = self.MAKEFILE_TARGET_RE.match(raw_line)
            if not match:
                continue
            rest = raw_line[match.end():]
            comment_at = rest.find("#")
            if comment_at >= 0:
                rest = rest[:comment_at]
            prerequisites = [
                token
                for token in rest.split()
                if not (
                    token.startswith(".")
                    or "$" in token
                    or "=" in token
                    or "%" in token
                    or "|" in token
                )
            ]
            for token in match.group(1).split():
                if token.startswith(".") or "%" in token or "$" in token:
                    continue
                bucket = merged.setdefault(token, [])
                for prerequisite in prerequisites:
                    if prerequisite not in bucket:
                        bucket.append(prerequisite)
        return tuple((target, tuple(deps)) for target, deps in merged.items())

    def pyproject_facts(self, text: str | None) -> tuple[tuple[str, ...], tuple[str, ...]]:
        if not text:
            return (), ()
        try:
            parsed: Any = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return (), ()
        if not isinstance(parsed, dict):
            return (), ()
        tool_table = parsed.get("tool") if isinstance(parsed.get("tool"), dict) else {}
        tool_names = tuple(str(k) for k in tool_table.keys())
        deps: list[str] = []
        project = parsed.get("project") if isinstance(parsed.get("project"), dict) else {}
        raw_deps = project.get("dependencies") if isinstance(project.get("dependencies"), list) else []
        deps.extend(str(d) for d in raw_deps)
        opt_deps = project.get("optional-dependencies")
        if isinstance(opt_deps, dict):
            for group in opt_deps.values():
                if isinstance(group, list):
                    deps.extend(str(d) for d in group)
        groups = parsed.get("dependency-groups")
        if isinstance(groups, dict):
            for group in groups.values():
                if isinstance(group, list):
                    deps.extend(str(d) for d in group)
        return tool_names, tuple(deps)

    def package_script_items(self, text: str | None) -> tuple[tuple[str, str], ...]:
        if not text:
            return ()
        try:
            parsed: Any = json.loads(text)
        except ValueError:
            return ()
        if not isinstance(parsed, dict):
            return ()
        scripts = parsed.get("scripts")
        if not isinstance(scripts, dict):
            return ()
        return tuple((str(k), v) for k, v in scripts.items() if isinstance(v, str))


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

    def __init__(self, summarizer: VerificationTailSummarizer | None = None) -> None:
        self.summarizer = summarizer or VerificationTailSummarizer()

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
            out_text = out.decode("utf-8", errors="replace")
            err_text = (err.decode("utf-8", errors="replace") + f"\n[timeout after {timeout:.1f}s]").strip()
            return VerificationProcessResult(
                returncode=124,
                stdout=out_text,
                stderr=err_text,
                timed_out=True,
                output_tail=self.summarizer.summarize(out_text, err_text),
            )
        except OSError as exc:
            err_text = f"无法启动原生验证命令: {exc}"
            return VerificationProcessResult(
                returncode=127,
                stdout="",
                stderr=err_text,
                output_tail=self.summarizer.summarize("", err_text),
            )
        out_text = proc.stdout.decode("utf-8", errors="replace") if proc.stdout else ""
        err_text = proc.stderr.decode("utf-8", errors="replace") if proc.stderr else ""
        return VerificationProcessResult(
            returncode=proc.returncode,
            stdout=out_text,
            stderr=err_text,
            output_tail=self.summarizer.summarize(out_text, err_text),
        )

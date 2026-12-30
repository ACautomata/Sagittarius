"""Outer adapter enforcing Conventional Commit and PreToolUse git gates for publish."""

from __future__ import annotations

import shlex
from pathlib import Path

from adapters.config import GitFlowConfigLoader, PythonRulesLoader
from adapters.files import LocalFileStore
from adapters.gitflow_git import LocalGitFlowGateway
from adapters.pretooluse import PreToolUseGate
from adapters.workspace import GitWorkspace
from gitflow.model import GitFlowRules
from pythonlint.repository import CommandRunner


class ReviewCommitPushGate:
    """Implements PublishGatePort via bundled GitFlowRules and the PreToolUseGate."""

    def __init__(self, runner: CommandRunner) -> None:
        gf_config = GitFlowConfigLoader().load()
        self.rules = GitFlowRules(gf_config)
        self.gate = PreToolUseGate(
            LocalGitFlowGateway(runner),
            GitWorkspace(runner, LocalFileStore()),
            gf_config,
            PythonRulesLoader().load(),
        )

    def message_violations(self, root: Path, message: str) -> tuple[str, ...]:
        del root
        out = [v.format() for v in self.rules.check_message(message)]
        lines = self.rules.clean_message_lines(message)
        header = lines[0] if lines else ""
        if (
            self.rules.patterns.merge.match(header)
            or self.rules.patterns.revert.match(header)
        ):
            out.append(
                "GF201 review publish 只创建显式 Conventional Commits（如 fix/refactor），"
                "不接受自动 Merge/Revert 提交消息模板"
            )
        return tuple(dict.fromkeys(out))

    def commit_gate_violations(self, root: Path, message: str) -> tuple[str, ...]:
        command = f"git commit -m {shlex.quote(message)}"
        return tuple(self.gate.evaluate(command, cwd=root))

    def push_gate_violations(self, root: Path, refspec: str) -> tuple[str, ...]:
        command = f"git push origin {shlex.quote(refspec)}"
        return tuple(self.gate.evaluate(command, cwd=root))

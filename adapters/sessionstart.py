"""SessionStart hook adapter: architecture rules, Git Flow guards, and local init guidance."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Iterable, Mapping

from adapters.gitflow_git import LocalGitFlowGateway
from adapters.init_files import LocalRepoFiles
from adapters.init_git import LocalInitGit
from adapters.process import SubprocessRunner
from adapters.rule_context import (
    BundledRuleAssets,
    HookContextCodec,
    RuleContextCodec,
    SessionContextInjector,
    SessionStartInjection,
)
from adapters.session_init import InitGuidePort, ReadOnlyGitRunner, SessionInitGuide
from bootstrap.use_case import LocalInitProbe


class SessionStartHook:
    """Runs SessionStart rule injection against raw hook stdin and returns stdout text."""

    def __init__(
        self,
        injection: SessionContextInjector,
        codec: HookContextCodec,
        init_guide: InitGuidePort | None = None,
    ) -> None:
        self.injection = injection
        self.codec = codec
        self.init_guide = init_guide

    def guidance_section(self, payload: Mapping[str, Any]) -> str | None:
        if self.init_guide is None:
            return None
        raw_cwd = payload.get("cwd")
        cwd = (
            Path(raw_cwd).expanduser()
            if isinstance(raw_cwd, str) and raw_cwd.strip()
            else Path.cwd()
        )
        try:
            return self.init_guide.section_for(cwd)
        except Exception:
            return None

    def run(self, raw_stdin: str, extra_sections: Iterable[str] = ()) -> str:
        payload = self.codec.decode(raw_stdin)
        if payload is None:
            return ""
        sections = list(extra_sections)
        guidance = self.guidance_section(payload)
        if guidance:
            sections.append(guidance)
        result = self.injection.run(extra_sections=sections)
        if not result.context:
            return ""
        return self.codec.context_payload("SessionStart", result.context)


def main(argv: list[str] | None = None) -> int:
    del argv
    try:
        safe_runner = ReadOnlyGitRunner(SubprocessRunner())
        local_git = LocalInitGit(safe_runner, reader=LocalGitFlowGateway(safe_runner))
        probe = LocalInitProbe(local_git, LocalRepoFiles())
        hook = SessionStartHook(
            SessionStartInjection(BundledRuleAssets()),
            RuleContextCodec(),
            init_guide=SessionInitGuide(probe),
        )
        output = hook.run(sys.stdin.read())
        if output:
            sys.stdout.write(output)
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())

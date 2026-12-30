"""SessionStart hook adapter: architecture rules, Git Flow guards, and local init guidance."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Iterable, Mapping, Protocol

from adapters.gitflow_git import LocalGitFlowGateway
from adapters.init_files import LocalRepoFiles
from adapters.init_git import LocalInitGit
from adapters.process import SubprocessRunner
from adapters.review_git import LocalReviewGit
from adapters.review_session import ReviewSessionResumeGuide
from adapters.review_store import FileLoopStateStore
from adapters.rule_context import (
    BundledRuleAssets,
    HookContextCodec,
    RuleContextCodec,
    SessionContextInjector,
    SessionStartInjection,
)
from adapters.session_init import InitGuidePort, ReadOnlyGitRunner, SessionInitGuide
from bootstrap.use_case import LocalInitProbe


class ReviewSessionGuidePort(Protocol):
    """Pure local review session guidance provider for SessionStart."""

    def section_for(self, session_id: str, cwd: Path) -> str | None: ...


class SessionStartHook:
    """Runs SessionStart rule injection against raw hook stdin and returns stdout text."""

    def __init__(
        self,
        injection: SessionContextInjector,
        codec: HookContextCodec,
        init_guide: InitGuidePort | None = None,
        review_guide: ReviewSessionGuidePort | None = None,
    ) -> None:
        self.injection = injection
        self.codec = codec
        self.init_guide = init_guide
        self.review_guide = review_guide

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

    def review_guide_section(self, payload: Mapping[str, Any]) -> str | None:
        if self.review_guide is None:
            return None
        raw_session = payload.get("session_id")
        session_id = raw_session.strip() if isinstance(raw_session, str) else ""
        raw_cwd = payload.get("cwd")
        cwd = (
            Path(raw_cwd).expanduser()
            if isinstance(raw_cwd, str) and raw_cwd.strip()
            else Path.cwd()
        )
        try:
            return self.review_guide.section_for(session_id, cwd)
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
        review_guide = self.review_guide_section(payload)
        if review_guide:
            sections.append(review_guide)
        result = self.injection.run(extra_sections=sections)
        if not result.context:
            return ""
        context = result.context
        if len(context) >= 10_000:
            context = context[:9800]
        return self.codec.context_payload("SessionStart", context)


def main(argv: list[str] | None = None) -> int:
    del argv
    try:
        safe_runner = ReadOnlyGitRunner(SubprocessRunner())
        local_git = LocalInitGit(safe_runner, reader=LocalGitFlowGateway(safe_runner))
        probe = LocalInitProbe(local_git, LocalRepoFiles())
        runner = SubprocessRunner()
        hook = SessionStartHook(
            SessionStartInjection(BundledRuleAssets()),
            RuleContextCodec(),
            init_guide=SessionInitGuide(probe),
            review_guide=ReviewSessionResumeGuide(
                store=FileLoopStateStore.from_environment(),
                git=LocalReviewGit(runner),
            ),
        )
        output = hook.run(sys.stdin.read())
        if output:
            sys.stdout.write(output)
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())

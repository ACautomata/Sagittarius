"""Outer adapters for local review readiness probing and review asset constants."""

from __future__ import annotations

import re
from pathlib import Path

from adapters.ci_assets import (
    AI_REVIEW_ASSET_VERSION,
    DEFAULT_REVIEW_MODEL,
    REVIEW_MODEL_VARIABLE,
    CiAssetCatalog,
)
from adapters.gitflow_git import LocalGitFlowGateway
from adapters.init_files import LocalRepoFiles
from adapters.init_git import LocalInitGit
from adapters.session_init import ReadOnlyGitRunner
from bootstrap.model import AI_REVIEW_WORKFLOW_REL
from bootstrap.use_case import LocalInitProbe
from pythonlint.repository import CommandRunner
from review.model import LocalReadiness, ReviewAssetInfo


class LocalReviewReadiness:
    """Probes Git Flow and AI review readiness via bootstrap LocalInitProbe (local read-only)."""

    def __init__(self, runner: CommandRunner) -> None:
        safe_runner = ReadOnlyGitRunner(runner)
        local_git = LocalInitGit(safe_runner, reader=LocalGitFlowGateway(safe_runner))
        self.probe = LocalInitProbe(local_git, LocalRepoFiles())

    def inspect_local(self, root: Path) -> LocalReadiness:
        snapshot = self.probe.inspect(root)
        detail = (
            f"本地 develop={snapshot.has_develop}, git-flow-lint={snapshot.has_lint_workflow}, "
            f"issue-branch-lifecycle={snapshot.has_lifecycle_workflow}"
        )
        return LocalReadiness(
            is_git_repo=snapshot.is_git_repo,
            git_flow_ready=snapshot.is_git_repo and snapshot.is_ready,
            has_develop=snapshot.has_develop,
            ai_workflow_present=snapshot.has_ai_review_workflow,
            git_flow_detail=detail,
            ai_asset_version=snapshot.ai_review_asset_version or "",
            workflow_rel_path=AI_REVIEW_WORKFLOW_REL,
        )


class CiReviewAssets:
    """Supplies ReviewAssetInfo from the central CiAssetCatalog (mirror-switch seam)."""

    WORKFLOW_USES_RE = re.compile(r"^[ \t]*(?:-[ \t]*)?uses:[ \t]*['\"]?([^'\"\s#]+)['\"]?", re.MULTILINE)

    def __init__(self, catalog: CiAssetCatalog | None = None) -> None:
        self.catalog = catalog or CiAssetCatalog()

    def info(self) -> ReviewAssetInfo:
        return ReviewAssetInfo(
            action_repo=self.catalog.action_repo,
            action_sha=self.catalog.action_sha,
            default_review_model=DEFAULT_REVIEW_MODEL,
            review_model_variable=REVIEW_MODEL_VARIABLE,
        )

    def action_pin_from_workflow(self, workflow_text: str | None, action_repo: str) -> str | None:
        if not workflow_text:
            return None
        candidates: list[tuple[str, str]] = []
        for raw_coord in self.WORKFLOW_USES_RE.findall(workflow_text):
            coord = raw_coord.strip().strip("'\"")
            if "@" not in coord:
                continue
            coord_repo, pin = coord.rsplit("@", 1)
            parts = [seg for seg in coord_repo.split("/") if seg]
            if len(parts) < 2 or not pin:
                continue
            owner_repo = f"{parts[0]}/{parts[1]}"
            if owner_repo.lower() == "actions/checkout":
                continue
            candidates.append((owner_repo, pin))
        for owner_repo, pin in candidates:
            if owner_repo.lower() == action_repo.lower():
                return pin
        return candidates[0][1] if candidates else None

"""Outer adapters for local review readiness probing and review asset constants."""

from __future__ import annotations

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
    """Probes Git Flow readiness and AI review workflow presence locally and read-only."""

    def __init__(self, runner: CommandRunner, ai_asset_version: str = AI_REVIEW_ASSET_VERSION) -> None:
        safe_runner = ReadOnlyGitRunner(runner)
        self.local_git = LocalInitGit(safe_runner, reader=LocalGitFlowGateway(safe_runner))
        self.files = LocalRepoFiles()
        self.probe = LocalInitProbe(self.local_git, self.files)
        self.ai_asset_version = ai_asset_version

    def inspect_local(self, root: Path) -> LocalReadiness:
        snapshot = self.probe.inspect(root)
        top = self.local_git.top_level(root) or root
        ai_present = False
        if snapshot.is_git_repo:
            ai_present = (
                self.files.exists(top, AI_REVIEW_WORKFLOW_REL)
                or (snapshot.has_develop and self.local_git.ref_file_exists(top, "refs/heads/develop", AI_REVIEW_WORKFLOW_REL))
                or self.local_git.ref_file_exists(top, "HEAD", AI_REVIEW_WORKFLOW_REL)
            )
        detail = f"本地 develop={snapshot.has_develop}, git-flow-lint={snapshot.has_lint_workflow}, issue-branch-lifecycle={snapshot.has_lifecycle_workflow}"
        return LocalReadiness(
            is_git_repo=snapshot.is_git_repo,
            git_flow_ready=snapshot.is_git_repo and snapshot.is_ready,
            has_develop=snapshot.has_develop,
            ai_workflow_present=ai_present,
            git_flow_detail=detail,
            ai_asset_version=self.ai_asset_version,
            workflow_rel_path=AI_REVIEW_WORKFLOW_REL,
        )


class CiReviewAssets:
    """Supplies ReviewAssetInfo from the central CiAssetCatalog (mirror-switch seam)."""

    def __init__(self, catalog: CiAssetCatalog | None = None) -> None:
        self.catalog = catalog or CiAssetCatalog()

    def info(self) -> ReviewAssetInfo:
        return ReviewAssetInfo(
            action_repo=self.catalog.action_repo,
            action_sha=self.catalog.action_sha,
            default_review_model=DEFAULT_REVIEW_MODEL,
            review_model_variable=REVIEW_MODEL_VARIABLE,
        )

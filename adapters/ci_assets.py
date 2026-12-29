"""Catalog of Sagittarius CI assets rendered into target repositories or applied via API."""

from __future__ import annotations

from pathlib import Path

ASSETS_ROOT = Path(__file__).resolve().parents[1] / "assets"
WORKFLOW_NAMES = ("git-flow-lint.yml", "issue-branch-lifecycle.yml")
RULESET_NAMES = ("protect-main-develop", "restrict-branch-creation")
TARGET_RUNNER_DIR = ".github/sagittarius"


class CiAssetCatalog:
    """Supplies CI workflow, runner and ruleset templates without plugin cache coupling."""

    def __init__(self, assets_root: Path | None = None) -> None:
        self.assets_root = assets_root if assets_root is not None else ASSETS_ROOT

    def target_files(self) -> dict[str, str]:
        """Maps target-repo relative paths to contents for workflows and runner bundle only."""
        files: dict[str, str] = {}
        for name in WORKFLOW_NAMES:
            source = self.assets_root / "workflows" / name
            files[f".github/workflows/{name}"] = source.read_text(encoding="utf-8")
        runner_dir = self.assets_root / "runner"
        for source in sorted(runner_dir.iterdir()):
            if source.is_file() and (source.name == "gitflow.toml" or source.suffix == ".py"):
                files[f"{TARGET_RUNNER_DIR}/{source.name}"] = source.read_text(encoding="utf-8")
        return files

    def rulesets(self) -> dict[str, str]:
        """Maps GitHub ruleset names to their JSON request bodies for gh api POST/PUT."""
        bodies: dict[str, str] = {}
        for name in RULESET_NAMES:
            source = self.assets_root / "rulesets" / f"{name}.json"
            bodies[name] = source.read_text(encoding="utf-8")
        return bodies

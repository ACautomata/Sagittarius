"""Catalog of Sagittarius CI assets rendered into target repositories or applied via API."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

ASSETS_ROOT = Path(__file__).resolve().parents[1] / "assets"
WORKFLOW_NAMES = ("git-flow-lint.yml", "issue-branch-lifecycle.yml")
RULESET_NAMES = ("protect-main-develop", "restrict-branch-creation")
TARGET_RUNNER_DIR = ".github/sagittarius"
SAFE_BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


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

    def rulesets(self, main_branch: str = "main") -> dict[str, str]:
        """Maps GitHub ruleset names to JSON request bodies; default output is byte-identical."""
        bodies: dict[str, str] = {}
        for name in RULESET_NAMES:
            source = self.assets_root / "rulesets" / f"{name}.json"
            if main_branch == "main":
                bodies[name] = source.read_text(encoding="utf-8")
        if main_branch == "main":
            return bodies
        for name, mapping in self.ruleset_mappings(main_branch).items():
            bodies[name] = json.dumps(mapping, ensure_ascii=False, indent=2) + "\n"
        return bodies

    def ruleset_mappings(self, main_branch: str = "main") -> dict[str, dict[str, Any]]:
        """Returns parsed ruleset bodies (outer JSON decoding) mapped for the main-role branch."""
        if not SAFE_BRANCH_NAME_RE.fullmatch(main_branch):
            raise ValueError(f"invalid main branch name: {main_branch!r}")
        result: dict[str, dict[str, Any]] = {}
        for name in RULESET_NAMES:
            source = self.assets_root / "rulesets" / f"{name}.json"
            parsed = json.loads(source.read_text(encoding="utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError(f"ruleset template must be a JSON object: {source}")
            if main_branch != "main":
                self._replace_main_ref_entry(parsed, main_branch)
            result[name] = parsed
        return result

    def _replace_main_ref_entry(self, body: dict[str, Any], main_branch: str) -> None:
        ref_name = body.get("conditions", {}).get("ref_name", {})
        target_ref = f"refs/heads/{main_branch}"
        for key in ("include", "exclude"):
            entries = ref_name.get(key)
            if isinstance(entries, list):
                ref_name[key] = [target_ref if item == "refs/heads/main" else item for item in entries]

"""Catalog of Sagittarius CI assets rendered into target repositories or applied via API."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

ASSETS_ROOT = Path(__file__).resolve().parents[1] / "assets"
WORKFLOW_NAMES = ("git-flow-lint.yml", "issue-branch-lifecycle.yml")
AI_REVIEW_WORKFLOW_NAME = "claude-review.yml"
AI_REVIEW_ASSET_VERSION = "5"
AI_REVIEW_ACTION_REPO = "ACautomata/claude-code-action"
AI_REVIEW_ACTION_SHA = "fb9c25445318639cc4eb251e68a7f5ce141b6766"
CHECKOUT_ACTION_REPO = "actions/checkout"
CHECKOUT_ACTION_SHA = "de0fac2e4500dabe0009e67214ff5f5447ce83dd"
DEFAULT_REVIEW_MODEL = "glm-5.4[1m]"
FAST_REVIEW_MODEL = "glm-5.3-flash[1m]"
DEFAULT_ANTHROPIC_BASE_URL = "https://open.bigmodel.cn/api/anthropic"
DEFAULT_REVIEW_MAX_TURNS = "100"
DEFAULT_REVIEW_RATE_LIMIT_MAX_WAIT_SECONDS = "300"
REVIEW_MODEL_VARIABLE = "SAGITTARIUS_REVIEW_MODEL"
RULESET_NAMES = ("protect-main-develop", "restrict-branch-creation")
TARGET_RUNNER_DIR = ".github/sagittarius"
SAFE_BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


class CiAssetCatalog:
    """Supplies CI workflow, runner and ruleset templates without plugin cache coupling."""

    def __init__(
        self,
        assets_root: Path | None = None,
        action_repo: str = AI_REVIEW_ACTION_REPO,
        action_sha: str = AI_REVIEW_ACTION_SHA,
    ) -> None:
        self.assets_root = assets_root if assets_root is not None else ASSETS_ROOT
        self.action_repo = action_repo
        self.action_sha = action_sha

    def target_files(self) -> dict[str, str]:
        """Maps target-repo relative paths to contents for workflows and runner bundle only."""
        files: dict[str, str] = {}
        for name in WORKFLOW_NAMES:
            source = self.assets_root / "workflows" / name
            files[f".github/workflows/{name}"] = source.read_text(encoding="utf-8")
        files[f".github/workflows/{AI_REVIEW_WORKFLOW_NAME}"] = self.render_ai_review_workflow()
        runner_dir = self.assets_root / "runner"
        for source in sorted(runner_dir.iterdir()):
            if source.is_file() and (source.name == "gitflow.toml" or source.suffix == ".py"):
                files[f"{TARGET_RUNNER_DIR}/{source.name}"] = source.read_text(encoding="utf-8")
        return files

    def render_ai_review_workflow(self) -> str:
        """Renders the read-only AI review workflow from centralized supply-chain constants."""
        template = (self.assets_root / "workflows" / AI_REVIEW_WORKFLOW_NAME).read_text(encoding="utf-8")
        replacements = {
            "__ASSET_VERSION__": AI_REVIEW_ASSET_VERSION,
            "__ACTION_REPO__": self.action_repo,
            "__ACTION_SHA__": self.action_sha,
            "__CHECKOUT_REPO__": CHECKOUT_ACTION_REPO,
            "__CHECKOUT_SHA__": CHECKOUT_ACTION_SHA,
            "__REVIEW_MODEL__": DEFAULT_REVIEW_MODEL,
            "__FAST_REVIEW_MODEL__": FAST_REVIEW_MODEL,
            "__ANTHROPIC_BASE_URL__": DEFAULT_ANTHROPIC_BASE_URL,
            "__REVIEW_MAX_TURNS__": DEFAULT_REVIEW_MAX_TURNS,
            "__REVIEW_RATE_LIMIT_MAX_WAIT_SECONDS__": DEFAULT_REVIEW_RATE_LIMIT_MAX_WAIT_SECONDS,
        }
        rendered = template
        for token, value in replacements.items():
            rendered = rendered.replace(token, value)
        return rendered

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

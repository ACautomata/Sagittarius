"""GitHub adapter implementing GitHubPort via gh CLI argv lists (never shell strings)."""

from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

from bootstrap.model import (
    BootstrapPortError,
    CheckResult,
    CheckState,
    IssueInfo,
    PermissionReport,
    PortErrorKind,
    PullRequestInfo,
    PullRequestState,
    RulesetDetails,
    RulesetSummary,
)
from pythonlint.repository import CommandResult, CommandRunner

GITHUB_REMOTE_RE = re.compile(
    r"^(?:https?://github\.com[:/]|ssh://(?:[^@/]+@)?github\.com[:/]|git@github\.com:)([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$",
    re.IGNORECASE,
)
HTTP_STATUS_RE = re.compile(r"\bHTTP(?:/[\d.]+)?\s+(\d{3})\b", re.IGNORECASE)
CHECK_FAIL_BUCKETS = frozenset({"fail", "cancel"})
CHECK_FAIL_STATES = frozenset({
    "FAILURE",
    "CANCELLED",
    "TIMED_OUT",
    "ACTION_REQUIRED",
    "STARTUP_FAILURE",
})
MERGE_FLAGS = {"squash": "--squash", "merge": "--merge", "rebase": "--rebase"}
ISSUE_LIST_FIELDS = "number,title,body,state,url"
PR_LIST_FIELDS = "number,state,url,mergedAt,headRefName,baseRefName"
PR_VIEW_FIELDS = "number,state,url,mergedAt,headRefName,baseRefName"


class GhInitGateway:
    """Runs gh auth/api/issue/pr/checks commands with argv arrays and --input JSON."""

    def __init__(self, runner: CommandRunner, cwd: Path | None = None) -> None:
        self.runner = runner
        self.cwd = cwd if cwd is not None else Path.cwd()

    def resolve_repo(self, remote_urls: Sequence[str]) -> str | None:
        for url in remote_urls:
            match = GITHUB_REMOTE_RE.match(url.strip())
            if match:
                return f"{match.group(1)}/{match.group(2)}"
        return None

    def check_auth(self) -> None:
        self._run_ok(["auth", "status"], "gh auth status")

    def permissions(self, repo: str) -> PermissionReport:
        result = self._gh(["api", "-i", f"repos/{repo}"])
        self._require_ok(result, "gh api repo permissions")
        raw = result.stdout.decode("utf-8", errors="replace")
        headers, body_text = self._split_headers(raw)
        scopes: tuple[str, ...] = ()
        for key, value in headers:
            if key.lower() == "x-oauth-scopes":
                scopes = tuple(s.strip() for s in value.split(",") if s.strip())
        body = self._json_object(body_text, "gh api repo permissions")
        perms = body.get("permissions") or {}
        push = bool(perms.get("push") or perms.get("admin") or perms.get("maintain"))
        detail = f"permissions={json.dumps(perms, sort_keys=True)}"
        return PermissionReport(
            push=push,
            admin=bool(perms.get("admin")),
            maintain=bool(perms.get("maintain")),
            scopes=scopes,
            detail=detail,
        )

    def default_branch(self, repo: str) -> tuple[str, str]:
        body = self._api_get(f"repos/{repo}", "gh api default branch")
        name = str(body.get("default_branch") or "").strip()
        if not name:
            raise BootstrapPortError("gh api default branch", f"empty default_branch for {repo}")
        sha = self.remote_branch_sha(repo, name)
        if sha is None:
            raise BootstrapPortError("gh api default branch", f"default branch ref {name} missing on {repo}")
        return name, sha

    def remote_branch_sha(self, repo: str, branch: str) -> str | None:
        encoded = quote(branch, safe="/")
        result = self._gh(["api", f"repos/{repo}/git/ref/heads/{encoded}"])
        if result.returncode != 0:
            err = self._port_error("gh api git ref", result)
            if err.kind == PortErrorKind.NOT_FOUND or err.status_code == 404:
                return None
            raise err
        body = self._json_object(result.stdout.decode("utf-8", errors="replace"), "gh api git ref")
        obj = body.get("object") or {}
        sha = str(obj.get("sha") or "").strip()
        return sha or None

    def default_branch_file_exists(self, repo: str, branch: str, rel_path: str) -> bool:
        endpoint = f"repos/{repo}/contents/{quote(rel_path, safe='/')}?ref={quote(branch, safe='')}"
        result = self._gh(["api", endpoint])
        if result.returncode == 0:
            return True
        err = self._port_error("gh api contents", result)
        if err.kind == PortErrorKind.NOT_FOUND or err.status_code == 404:
            return False
        raise err

    def branch_file_content(self, repo: str, branch: str, rel_path: str) -> str | None:
        """Reads file body via read-only contents API; returns None on HTTP 404."""
        endpoint = f"repos/{repo}/contents/{quote(rel_path, safe='/')}?ref={quote(branch, safe='')}"
        result = self._gh(["api", endpoint])
        if result.returncode != 0:
            err = self._port_error("gh api contents", result)
            if err.kind == PortErrorKind.NOT_FOUND or err.status_code == 404:
                return None
            raise err
        body = self._json_object(result.stdout.decode("utf-8", errors="replace"), "gh api contents")
        raw_content = body.get("content")
        encoding = str(body.get("encoding") or "").lower()
        if isinstance(raw_content, str):
            if encoding == "base64":
                try:
                    decoded = base64.b64decode(raw_content, validate=False)
                    return decoded.decode("utf-8")
                except (ValueError, UnicodeDecodeError) as exc:
                    raise BootstrapPortError("gh api contents", f"invalid base64 file body: {exc}") from exc
            return raw_content
        raise BootstrapPortError(
            "gh api contents",
            f"contents response for {branch}:{rel_path} has no file content field",
        )

    def has_actions_secret(self, repo: str, name: str) -> bool:
        raw = self._run_ok(
            ["secret", "list", "--repo", repo, "--json", "name", "--limit", "1000"],
            "gh secret list",
        )
        items = self._json_list(raw, "gh secret list")
        return any(str(item.get("name") or "") == name for item in items)

    def create_remote_ref(self, repo: str, ref: str, sha: str) -> None:
        payload = json.dumps({"ref": ref, "sha": sha}).encode("utf-8")
        result = self._gh(
            ["api", "-X", "POST", f"repos/{repo}/git/refs", "--input", "-"], input_bytes=payload
        )
        if result.returncode != 0:
            err = self._port_error("gh api create ref", result)
            if err.kind == PortErrorKind.CONFLICT or err.status_code in (409, 422):
                branch = ref.removeprefix("refs/heads/")
                if self.remote_branch_sha(repo, branch):
                    return
            raise err

    def issue_candidates(self, repo: str, marker: str) -> list[IssueInfo]:
        raw = self._run_ok(
            ["issue", "list", "--repo", repo, "--state", "all", "--limit", "200", "--json", ISSUE_LIST_FIELDS],
            "gh issue list",
        )
        items = self._json_list(raw, "gh issue list")
        return [
            IssueInfo(
                number=int(it["number"]),
                state=str(it.get("state", "OPEN")).upper(),
                url=str(it.get("url") or ""),
            )
            for it in items
            if marker in str(it.get("body") or "")
        ]

    def create_issue(self, repo: str, title: str, body: str) -> IssueInfo:
        out = self._run_ok(
            ["issue", "create", "--repo", repo, "--title", title, "--body", body], "gh issue create"
        )
        urls = re.findall(r"https?://\S+/issues/(\d+)", out)
        if not urls:
            nums = re.findall(r"(\d+)", out.strip().splitlines()[-1] if out.strip() else "")
            if not nums:
                raise BootstrapPortError("gh issue create", f"cannot parse issue number from output: {out!r}")
            number = int(nums[-1])
        else:
            number = int(urls[-1])
        url = out.strip().splitlines()[-1].strip() if out.strip() else ""
        return IssueInfo(number=number, state="OPEN", url=url)

    def issue_info(self, repo: str, number: int) -> IssueInfo:
        raw = self._run_ok(
            ["issue", "view", str(number), "--repo", repo, "--json", ISSUE_LIST_FIELDS],
            "gh issue view",
        )
        data = self._json_object(raw, "gh issue view")
        return IssueInfo(
            number=int(data.get("number") or number),
            state=str(data.get("state") or "OPEN").upper(),
            url=str(data.get("url") or ""),
        )

    def pull_request_candidates(self, repo: str, head: str, base: str) -> list[PullRequestInfo]:
        raw = self._run_ok(
            ["pr", "list", "--repo", repo, "--head", head, "--state", "all", "--limit", "100", "--json", PR_LIST_FIELDS],
            "gh pr list",
        )
        items = self._json_list(raw, "gh pr list")
        return [
            self._pr_from_mapping(it, head, base)
            for it in items
            if str(it.get("headRefName") or head) == head and str(it.get("baseRefName") or base) == base
        ]

    def create_pull_request(
        self, repo: str, head: str, base: str, title: str, body: str
    ) -> PullRequestInfo:
        out = self._run_ok(
            [
                "pr", "create",
                "--base", base,
                "--head", head,
                "--title", title,
                "--body", body,
                "--repo", repo,
            ],
            "gh pr create",
        )
        url = out.strip().splitlines()[-1].strip() if out.strip() else ""
        match = re.search(r"/pull/(\d+)", url)
        if match:
            return PullRequestInfo(
                number=int(match.group(1)), state=PullRequestState.OPEN, head=head, base=base, url=url
            )
        candidates = self.pull_request_candidates(repo, head, base)
        if candidates:
            return max(candidates, key=lambda item: item.number)
        raise BootstrapPortError("gh pr create", f"cannot parse PR URL from output: {out!r}")

    def pull_request_info(self, repo: str, number: int) -> PullRequestInfo:
        raw = self._run_ok(
            ["pr", "view", str(number), "--repo", repo, "--json", PR_VIEW_FIELDS],
            "gh pr view",
        )
        data = self._json_object(raw, "gh pr view")
        return self._pr_from_mapping(data, "", "")

    def wait_for_check(
        self,
        repo: str,
        pr_number: int,
        check_name: str,
        timeout_seconds: int,
        poll_interval_seconds: float,
    ) -> CheckResult:
        deadline = time.monotonic() + max(0, timeout_seconds)
        while True:
            result = self._gh(
                ["pr", "checks", str(pr_number), "--repo", repo, "--json", "name,bucket,state"]
            )
            entry = self._find_check_entry(result, check_name)
            if entry is not None:
                bucket = str(entry.get("bucket") or "")
                state = str(entry.get("state") or "")
                if bucket == "pass" or state == "SUCCESS":
                    return CheckResult(CheckState.SUCCESS, f"{check_name} pass (bucket={bucket}, state={state})")
                if bucket in CHECK_FAIL_BUCKETS or state in CHECK_FAIL_STATES:
                    return CheckResult(CheckState.FAILURE, f"{check_name} failed (bucket={bucket}, state={state})")
            now = time.monotonic()
            if now >= deadline:
                return CheckResult(
                    CheckState.PENDING,
                    f"timed out after {timeout_seconds}s waiting for check {check_name!r}",
                )
            nap = min(max(poll_interval_seconds, 0.05), deadline - now)
            time.sleep(max(0.0, nap))

    def merge_pull_request(
        self, repo: str, number: int, method: str, cwd: Path | None = None
    ) -> None:
        flag = MERGE_FLAGS.get(method)
        if flag is None:
            raise BootstrapPortError("gh pr merge", f"unsupported merge method {method!r}")
        self._run_ok(
            ["pr", "merge", str(number), flag, "--repo", repo],
            "gh pr merge",
            cwd=cwd if cwd is not None else self.cwd,
        )

    def set_delete_branch_on_merge(self, repo: str, enabled: bool) -> None:
        payload = json.dumps({"delete_branch_on_merge": bool(enabled)}).encode("utf-8")
        self._run_ok(
            ["api", "-X", "PATCH", f"repos/{repo}", "--input", "-"],
            "gh api patch delete_branch_on_merge",
            input_bytes=payload,
        )

    def list_rulesets(self, repo: str) -> list[RulesetSummary]:
        items = self._api_get_list(f"repos/{repo}/rulesets?per_page=100", "gh api list rulesets")
        return [RulesetSummary(ruleset_id=int(it["id"]), name=str(it["name"])) for it in items]

    def get_ruleset(self, repo: str, ruleset_id: int) -> RulesetDetails:
        body = self._api_get(f"repos/{repo}/rulesets/{ruleset_id}", "gh api get ruleset")
        return RulesetDetails(ruleset_id=int(body["id"]), name=str(body["name"]), body=body)

    def create_ruleset(self, repo: str, body: Mapping[str, Any]) -> None:
        payload = json.dumps(dict(body), ensure_ascii=False).encode("utf-8")
        self._run_ok(
            ["api", "-X", "POST", f"repos/{repo}/rulesets", "--input", "-"],
            "gh api create ruleset",
            input_bytes=payload,
        )

    def update_ruleset(self, repo: str, ruleset_id: int, body: Mapping[str, Any]) -> None:
        payload = json.dumps(dict(body), ensure_ascii=False).encode("utf-8")
        self._run_ok(
            ["api", "-X", "PUT", f"repos/{repo}/rulesets/{ruleset_id}", "--input", "-"],
            "gh api update ruleset",
            input_bytes=payload,
        )

    def _pr_from_mapping(self, data: Mapping[str, Any], head: str, base: str) -> PullRequestInfo:
        raw_state = str(data.get("state") or "OPEN").upper()
        if data.get("mergedAt") or raw_state == "MERGED":
            state = PullRequestState.MERGED
        elif raw_state == "CLOSED":
            state = PullRequestState.CLOSED
        else:
            state = PullRequestState.OPEN
        return PullRequestInfo(
            number=int(data["number"]),
            state=state,
            head=str(data.get("headRefName") or head),
            base=str(data.get("baseRefName") or base),
            url=str(data.get("url") or ""),
        )

    def _find_check_entry(self, result: CommandResult, check_name: str) -> Mapping[str, Any] | None:
        stdout = result.stdout.decode("utf-8", errors="replace").strip()
        if result.returncode not in (0, 1, 8):
            raise self._port_error("gh pr checks", result)
        if not stdout:
            return None
        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError:
            return None
        if not isinstance(parsed, list):
            return None
        for item in parsed:
            if isinstance(item, Mapping) and item.get("name") == check_name:
                return item
        return None

    def _api_get(self, endpoint: str, operation: str) -> dict[str, Any]:
        raw = self._run_ok(["api", endpoint], operation)
        return self._json_object(raw, operation)

    def _api_get_list(self, endpoint: str, operation: str) -> list[dict[str, Any]]:
        raw = self._run_ok(["api", endpoint], operation)
        return self._json_list(raw, operation)

    def _gh(
        self, args: list[str], input_bytes: bytes | None = None, cwd: Path | None = None
    ) -> CommandResult:
        return self.runner.run(["gh", *args], cwd=cwd if cwd is not None else self.cwd, input_bytes=input_bytes)

    def _run_ok(
        self,
        args: list[str],
        operation: str,
        cwd: Path | None = None,
        input_bytes: bytes | None = None,
    ) -> str:
        result = self._gh(args, input_bytes=input_bytes, cwd=cwd)
        self._require_ok(result, operation)
        return result.stdout.decode("utf-8", errors="replace")

    def _require_ok(self, result: CommandResult, operation: str) -> None:
        if result.returncode != 0:
            raise self._port_error(operation, result)

    def _port_error(self, operation: str, result: CommandResult) -> BootstrapPortError:
        detail = (
            result.stderr.decode("utf-8", errors="replace").strip()
            or result.stdout.decode("utf-8", errors="replace").strip()
        )
        match = HTTP_STATUS_RE.search(detail)
        status_code = int(match.group(1)) if match else None
        kind = self._classify_failure_kind(detail, status_code)
        return BootstrapPortError(
            operation, detail or f"exit code {result.returncode}", status_code, kind=kind
        )

    def _classify_failure_kind(self, detail: str, status_code: int | None) -> PortErrorKind:
        low = detail.lower()
        if status_code == 429 or "rate limit" in low:
            return PortErrorKind.RATE_LIMIT
        if status_code == 401 or "not logged in" in low or "bad credentials" in low or "gh auth login" in low:
            return PortErrorKind.AUTH_REQUIRED
        if status_code == 403 or "permission denied" in low or "resource not accessible" in low:
            return PortErrorKind.PERMISSION_DENIED
        if status_code == 404 or "not found" in low:
            return PortErrorKind.NOT_FOUND
        if status_code in (409, 422) or "already exists" in low:
            return PortErrorKind.CONFLICT
        return PortErrorKind.from_status(status_code)

    def _split_headers(self, raw: str) -> tuple[list[tuple[str, str]], str]:
        stripped = raw.lstrip()
        if stripped.startswith("{"):
            return [], raw
        for sep in ("\r\n\r\n", "\n\n"):
            idx = raw.find(sep)
            if idx != -1:
                head_block = raw[:idx]
                body = raw[idx + len(sep):]
                headers: list[tuple[str, str]] = []
                for line in head_block.splitlines()[1:]:
                    if ":" in line:
                        key, val = line.split(":", 1)
                        headers.append((key.strip(), val.strip()))
                return headers, body
        return [], raw

    def _json_object(self, raw: str, operation: str) -> dict[str, Any]:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise BootstrapPortError(operation, f"invalid JSON response: {raw[:500]!r}") from exc
        if not isinstance(parsed, dict):
            raise BootstrapPortError(operation, f"expected JSON object, got {type(parsed).__name__}")
        return parsed

    def _json_list(self, raw: str, operation: str) -> list[dict[str, Any]]:
        try:
            parsed = json.loads(raw or "[]")
        except json.JSONDecodeError as exc:
            raise BootstrapPortError(operation, f"invalid JSON array response: {raw[:500]!r}") from exc
        if not isinstance(parsed, list):
            raise BootstrapPortError(operation, f"expected JSON array, got {type(parsed).__name__}")
        return [item for item in parsed if isinstance(item, dict)]

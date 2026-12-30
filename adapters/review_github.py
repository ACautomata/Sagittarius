"""Read-only GitHub CLI adapter for the `review` inner domain's ReviewGitHubPort."""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote

from pythonlint.repository import CommandResult, CommandRunner
from review.model import (
    CheckItem,
    DEFAULT_BOT_LOGIN,
    IssueComment,
    ReviewComment,
    ReviewIdentity,
    ReviewPortError,
    ReviewPortErrorKind,
    ReviewPr,
    ReviewSummary,
    ReviewThread,
)

PR_VIEW_FIELDS = (
    "number,url,state,isDraft,headRefName,headRefOid,baseRefName,"
    "headRepositoryNameWithOwner,headRepository,headRepositoryOwner,isCrossRepository,labels,mergeable,mergeStateStatus,"
    "reviewDecision,reviews,body"
)

THREADS_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) { "
    "repository(owner: $owner, name: $name) { "
    "pullRequest(number: $number) { "
    "reviewThreads(first: 100) { "
    "nodes { id isResolved isOutdated path url comments(first: 50) { nodes { author { login } body url } } } "
    "pageInfo { hasNextPage endCursor } "
    "} } } }"
)


class GhReviewGateway:
    """Implements ReviewGitHubPort; `status` only calls read methods, attach/stop own explicit writes."""

    def __init__(self, runner: CommandRunner, bot_login: str = DEFAULT_BOT_LOGIN, cwd: Path | None = None) -> None:
        self.runner = runner
        self.bot_login = bot_login
        self.cwd = cwd if cwd is not None else Path.cwd()

    def review_identity(self, repo: str) -> ReviewIdentity:
        result = self._gh(["api", "user"], f"gh api user ({repo})")
        if result.returncode != 0:
            return ReviewIdentity(viewer_login="", bot_login=self.bot_login)
        try:
            data = json.loads(result.stdout.decode("utf-8", errors="replace") or "{}")
        except ValueError:
            return ReviewIdentity(viewer_login="", bot_login=self.bot_login)
        login = str(data.get("login") or "") if isinstance(data, dict) else ""
        viewer_type = str(data.get("type") or "") if isinstance(data, dict) else ""
        return ReviewIdentity(viewer_login=login, bot_login=self.bot_login, viewer_type=viewer_type)

    def pull_request(self, repo: str, target: str) -> ReviewPr:
        result = self._gh(
            ["pr", "view", target, "--repo", repo, "--json", PR_VIEW_FIELDS],
            "gh pr view",
        )
        if result.returncode != 0:
            raise self._error("gh pr view", result)
        data = self._json_dict(result.stdout, "gh pr view")
        labels_raw = data.get("labels") if isinstance(data.get("labels"), list) else []
        labels = tuple(
            str(item.get("name", "")) if isinstance(item, dict) else str(item)
            for item in labels_raw
            if (isinstance(item, dict) and item.get("name")) or isinstance(item, str)
        )
        reviews_raw = data.get("reviews") if isinstance(data.get("reviews"), list) else []
        reviews = tuple(self._review_summary(r) for r in reviews_raw if isinstance(r, dict))
        head_repo = self._head_repo_slug(data, repo)
        number_raw = data.get("number")
        number = int(number_raw) if type(number_raw) is int else 0
        return ReviewPr(
            number=number,
            url=str(data.get("url") or f"https://github.com/{repo}/pull/{number}"),
            repo=repo,
            state=str(data.get("state") or "OPEN"),
            is_draft=data.get("isDraft") is True,
            head_branch=str(data.get("headRefName") or ""),
            base_branch=str(data.get("baseRefName") or ""),
            head_sha=str(data.get("headRefOid") or ""),
            head_repo=head_repo,
            is_cross_repository=data.get("isCrossRepository") is True,
            labels=labels,
            mergeable=str(data.get("mergeable") or ""),
            merge_state_status=str(data.get("mergeStateStatus") or ""),
            review_decision=str(data.get("reviewDecision") or ""),
            body=str(data.get("body") or ""),
            reviews=reviews,
        )

    def issue_comments(self, repo: str, pr_number: int) -> list[IssueComment]:
        endpoint = f"repos/{repo}/issues/{pr_number}/comments?per_page=100"
        result = self._gh(["api", endpoint], "gh api issue comments")
        if result.returncode != 0:
            raise self._error("gh api issue comments", result)
        raw = self._json_list(result.stdout, "gh api issue comments")
        out: list[IssueComment] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            author = self._login_of(item.get("user")) or self._login_of(item.get("author"))
            cid_raw = item.get("id", 0)
            cid = int(cid_raw) if type(cid_raw) is int or str(cid_raw).isdigit() else 0
            out.append(
                IssueComment(
                    id=cid,
                    author=author,
                    body=str(item.get("body") or ""),
                    url=str(item.get("html_url") or item.get("url") or ""),
                    created_at=str(item.get("created_at") or ""),
                    updated_at=str(item.get("updated_at") or ""),
                )
            )
        return out

    def pr_checks(self, repo: str, pr_number: int) -> list[CheckItem]:
        result = self._gh(
            ["pr", "checks", str(pr_number), "--repo", repo, "--json", "name,bucket,state,link"],
            "gh pr checks",
        )
        # `gh pr checks` exits 8 while checks are pending and 1 when any check fails;
        # both still emit JSON and are pure diagnostics here.
        if result.returncode not in (0, 1, 8):
            raise self._error("gh pr checks", result)
        raw = self._json_list(result.stdout, "gh pr checks", allow_empty=True)
        out: list[CheckItem] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            out.append(
                CheckItem(
                    name=str(item.get("name") or ""),
                    state=str(item.get("state") or ""),
                    bucket=str(item.get("bucket") or ""),
                    conclusion=str(item.get("conclusion") or ""),
                    url=str(item.get("link") or item.get("url") or ""),
                )
            )
        return out

    def review_threads(self, repo: str, pr_number: int) -> list[ReviewThread]:
        owner, _, name = repo.partition("/")
        result = self._gh(
            [
                "api",
                "graphql",
                "-f",
                f"query={THREADS_QUERY}",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
                "-F",
                f"number={pr_number}",
            ],
            "gh api graphql reviewThreads",
        )
        if result.returncode != 0:
            raise self._error("gh api graphql reviewThreads", result)
        data = self._json_dict(result.stdout, "gh api graphql reviewThreads")
        repo_obj = ((data.get("data") or {}).get("repository") or {}) if isinstance(data.get("data"), dict) else {}
        pr_obj = repo_obj.get("pullRequest") or {}
        rt_obj = pr_obj.get("reviewThreads") or {} if isinstance(pr_obj, dict) else {}
        nodes = rt_obj.get("nodes") if isinstance(rt_obj, dict) and isinstance(rt_obj.get("nodes"), list) else []
        out: list[ReviewThread] = []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            comments = node.get("comments") if isinstance(node.get("comments"), dict) else {}
            c_nodes = comments.get("nodes") if isinstance(comments.get("nodes"), list) else []
            first = c_nodes[0] if c_nodes and isinstance(c_nodes[0], dict) else {}
            author = self._login_of(first.get("author")) if isinstance(first, dict) else ""
            replies = tuple(
                ReviewComment(
                    author=self._login_of(c.get("author")),
                    body=str(c.get("body") or ""),
                    url=str(c.get("url") or ""),
                )
                for c in c_nodes[1:]
                if isinstance(c, dict)
            )
            out.append(
                ReviewThread(
                    id=str(node.get("id") or ""),
                    is_resolved=node.get("isResolved") is True,
                    author=author,
                    path=str(node.get("path") or ""),
                    url=str(first.get("url") or node.get("url") or "") if isinstance(first, dict) else "",
                    body=str(first.get("body") or "") if isinstance(first, dict) else "",
                    is_outdated=node.get("isOutdated") is True,
                    replies=replies,
                )
            )
        return out

    def file_text(self, repo: str, ref: str, rel_path: str) -> str | None:
        endpoint = f"repos/{repo}/contents/{quote(rel_path, safe='/')}?ref={quote(ref, safe='')}"
        result = self._gh(["api", endpoint], "gh api contents")
        if result.returncode != 0:
            err = self._error("gh api contents", result)
            if err.status_code == 404:
                return None
            raise err
        data = self._json_dict(result.stdout, "gh api contents")
        content = data.get("content")
        if not isinstance(content, str):
            return None
        if data.get("encoding") == "base64":
            raw_bytes = base64.b64decode("".join(content.split()), validate=False)
            return raw_bytes.decode("utf-8", errors="replace")
        return content

    def repo_variable(self, repo: str, name: str) -> str | None:
        endpoint = f"repos/{repo}/actions/variables/{quote(name, safe='')}"
        result = self._gh(["api", endpoint], "gh api actions variable")
        if result.returncode != 0:
            return None
        try:
            data = json.loads(result.stdout.decode("utf-8", errors="replace") or "{}")
        except ValueError:
            return None
        value = data.get("value") if isinstance(data, dict) else None
        return value.strip() if isinstance(value, str) and value.strip() else None

    def default_branch(self, repo: str) -> str:
        result = self._gh(["api", f"repos/{repo}"], "gh api repo default branch")
        if result.returncode != 0:
            raise self._error("gh api repo", result)
        data = self._json_dict(result.stdout, "gh api repo")
        branch = data.get("default_branch") or data.get("defaultBranchRef")
        if isinstance(branch, dict):
            branch = branch.get("name")
        return str(branch or "main")

    def check_auth(self) -> ReviewIdentity:
        status = self._gh(["auth", "status"], "gh auth status")
        if status.returncode != 0:
            err = self._error("gh auth status", status)
            raise ReviewPortError(
                "gh auth status",
                err.detail or "gh 未认证",
                status_code=401,
                kind=ReviewPortErrorKind.AUTH_REQUIRED,
            )
        result = self._gh(["api", "user"], "gh api user (auth identity)")
        if result.returncode != 0:
            raise self._error("gh api user", result)
        data = self._json_dict(result.stdout, "gh api user")
        login = str(data.get("login") or "").strip()
        if not login:
            raise ReviewPortError("gh api user", "gh 认证身份 login 为空", status_code=401)
        return ReviewIdentity(viewer_login=login, bot_login=self.bot_login)

    def viewer_permission(self, repo: str, login: str) -> str:
        endpoint = f"repos/{repo}/collaborators/{quote(login, safe='')}/permission"
        result = self._gh(["api", endpoint], "gh api collaborator permission")
        if result.returncode != 0:
            raise self._error("gh api collaborator permission", result)
        data = self._json_dict(result.stdout, "gh api collaborator permission")
        perm = data.get("permission")
        if not isinstance(perm, str) or not perm.strip():
            raise ReviewPortError("gh api collaborator permission", "响应缺少 permission 字段")
        return perm.strip().lower()

    def post_comment(self, repo: str, pr_number: int, body: str) -> None:
        result = self._gh(
            ["pr", "comment", str(pr_number), "--repo", repo, "--body", body],
            "gh pr comment",
        )
        if result.returncode != 0:
            raise self._error("gh pr comment", result)

    def add_label(self, repo: str, pr_number: int, label: str) -> None:
        endpoint = f"repos/{repo}/issues/{pr_number}/labels"
        payload = json.dumps({"labels": [label]}).encode("utf-8")
        result = self._gh(
            ["api", "-X", "POST", "--input", "-", endpoint],
            "gh api add label",
            input_bytes=payload,
        )
        if result.returncode != 0:
            raise self._error("gh api add label", result)

    def remove_label(self, repo: str, pr_number: int, label: str) -> None:
        endpoint = f"repos/{repo}/issues/{pr_number}/labels/{quote(label, safe='')}"
        result = self._gh(["api", "-X", "DELETE", endpoint], "gh api remove label")
        if result.returncode != 0:
            err = self._error("gh api remove label", result)
            if err.status_code == 404:
                return
            raise err

    def _gh(
        self, args: list[str], label: str, input_bytes: bytes | None = None
    ) -> CommandResult:
        return self.runner.run(["gh", *args], cwd=self.cwd, input_bytes=input_bytes)

    def _error(self, operation: str, result: CommandResult) -> ReviewPortError:
        stderr = result.stderr.decode("utf-8", errors="replace") if isinstance(result.stderr, bytes) else str(result.stderr)
        lowered = stderr.lower()
        detail_text = stderr.strip()[:400] or f"exit code {result.returncode}"
        http_match = re.search(r"http\s*(\d{3})", lowered)
        if http_match:
            code = int(http_match.group(1))
            if code == 404:
                return ReviewPortError(operation, f"{operation}: 目标 PR 或资源不存在（{stderr.strip()[:200]}）", status_code=404)
            return ReviewPortError(operation, detail_text, status_code=code)
        if result.returncode == 124 or "timed out" in lowered or "timeout" in lowered or "deadline exceeded" in lowered:
            return ReviewPortError(operation, detail_text, status_code=408, kind=ReviewPortErrorKind.TRANSIENT)
        transient_phrases = (
            "connection reset",
            "connection closed",
            "connection refused",
            "broken pipe",
            "network is unreachable",
            "could not resolve host",
            "tls handshake",
        )
        if any(phrase in lowered for phrase in transient_phrases):
            return ReviewPortError(operation, detail_text, kind=ReviewPortErrorKind.TRANSIENT)
        if "not found" in lowered or "could not resolve to" in lowered:
            return ReviewPortError(operation, f"{operation}: 目标 PR 或资源不存在（{stderr.strip()[:200]}）", status_code=404)
        if "bad credentials" in lowered or "authentication" in lowered or "not logged in" in lowered:
            return ReviewPortError(operation, detail_text, status_code=401)
        if "resource not accessible" in lowered:
            return ReviewPortError(operation, detail_text, status_code=403)
        return ReviewPortError(operation, detail_text, status_code=None)

    @staticmethod
    def _head_repo_slug(data: dict[str, Any], default_repo: str) -> str:
        candidates: list[str] = []
        hr_obj = data.get("headRepository")
        ho_obj = data.get("headRepositoryOwner")
        if isinstance(ho_obj, dict) and isinstance(hr_obj, dict):
            login = ho_obj.get("login")
            name = hr_obj.get("name")
            if isinstance(login, str) and login and isinstance(name, str) and name:
                candidates.append(f"{login}/{name}")
        for raw in (
            data.get("headRepositoryNameWithOwner"),
            hr_obj.get("nameWithOwner") if isinstance(hr_obj, dict) else None,
        ):
            if isinstance(raw, str) and raw:
                candidates.append(raw)
        if candidates:
            first = candidates[0]
            return first if all(c.lower() == first.lower() for c in candidates) else ""
        return default_repo

    @staticmethod
    def _review_summary(item: dict[str, Any]) -> ReviewSummary:
        return ReviewSummary(
            author=GhReviewGateway._login_of(item.get("author")) or "",
            state=str(item.get("state") or ""),
            body=str(item.get("body") or ""),
            url=str(item.get("url") or ""),
        )

    @staticmethod
    def _login_of(value: object) -> str:
        if isinstance(value, dict):
            login = value.get("login")
            return str(login) if login else ""
        if isinstance(value, str):
            return value
        return ""

    @staticmethod
    def _json_dict(stdout: bytes, op: str) -> dict[str, Any]:
        try:
            data = json.loads(stdout.decode("utf-8", errors="replace") or "{}")
        except ValueError as exc:
            raise ReviewPortError(op, f"invalid JSON response: {exc}") from exc
        if not isinstance(data, dict):
            raise ReviewPortError(op, "expected JSON object response")
        return data

    @staticmethod
    def _json_list(stdout: bytes, op: str, allow_empty: bool = False) -> list[Any]:
        text = stdout.decode("utf-8", errors="replace").strip()
        if not text and allow_empty:
            return []
        try:
            data = json.loads(text or "[]")
        except ValueError as exc:
            raise ReviewPortError(op, f"invalid JSON list response: {exc}") from exc
        if not isinstance(data, list):
            raise ReviewPortError(op, "expected JSON array response")
        return data

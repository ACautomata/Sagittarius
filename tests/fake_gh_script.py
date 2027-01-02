#!/usr/bin/env python3
"""Stateful fake `gh` CLI used by end-to-end init tests (no network access).

Backed by a JSON state file and a real local bare git repository so git fetch/push
and the real lifecycle runner script observe consistent refs and branch SHAs.
Records every invocation argv and --input stdin body as JSONL for assertions.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote

VALUE_FLAGS = ("-X", "--method", "--input", "-H", "--header", "--jq", "-q", "--repo", "-R")
LEDGER_MARKER_PATTERN = re.compile(r"(<!--\s*claude-review-ledger:v1:)([A-Za-z0-9_-]+={0,2})(\s*-->)")
PR_VIEW_JSON_FIELDS = frozenset({
    "additions", "assignees", "author", "autoMergeRequest", "baseRefName", "baseRefOid", "body",
    "changedFiles", "closed", "closedAt", "closingIssuesReferences", "comments", "commits",
    "createdAt", "deletions", "files", "fullDatabaseId", "headRefName", "headRefOid",
    "headRepository", "headRepositoryOwner", "id", "isCrossRepository", "isDraft", "labels",
    "latestReviews", "maintainerCanModify", "mergeCommit", "mergeStateStatus", "mergeable",
    "mergedAt", "mergedBy", "milestone", "number", "potentialMergeCommit", "projectCards",
    "projectItems", "reactionGroups", "reviewDecision", "reviewRequests", "reviews", "state",
    "statusCheckRollup", "title", "updatedAt", "url",
})


class FakeGhCli:
    def __init__(self) -> None:
        self.state_path = Path(os.environ["FAKE_GH_STATE"])
        self.log_path = Path(os.environ["FAKE_GH_LOG"])
        self.bare = os.environ["FAKE_GH_BARE"]
        self.doc = json.loads(self.state_path.read_text(encoding="utf-8"))

    def save(self) -> None:
        self.state_path.write_text(json.dumps(self.doc, indent=2), encoding="utf-8")

    def bare_git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "--git-dir", self.bare, *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def branch_sha(self, branch: str) -> str | None:
        proc = self.bare_git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
        return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None

    def emit_json(self, payload: object, jq: str | None) -> tuple[int, str, str]:
        data = payload
        if jq:
            if jq in (".[].body", ".[].name"):
                key = jq[3:]
                lines = [str(item.get(key, "")) for item in data if isinstance(item, dict)] if isinstance(data, list) else []
                return 0, ("\n".join(lines) + "\n" if lines else ""), ""
            if jq.startswith(".") and "[" not in jq:
                key = jq[1:]
                value = data.get(key) if isinstance(data, dict) else None
                if value is None:
                    return 0, "null\n", ""
                return 0, (value if isinstance(value, str) else json.dumps(value)) + "\n", ""
        return 0, json.dumps(data) + "\n", ""

    def issue_key(self, number: int) -> str:
        return str(number)

    def wait_pr_view_barrier(self) -> None:
        barrier_dir = self.doc.get("pr_view_barrier_dir")
        if not barrier_dir:
            return
        directory = Path(str(barrier_dir))
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"started-{os.getpid()}.marker").write_text("started", encoding="utf-8")
        release = directory / "release"
        for _ in range(500):
            if release.exists():
                return
            time.sleep(0.02)

    def get_pr(self, number: int) -> dict | None:
        pr = self.doc["pulls"].get(str(number))
        if pr is not None:
            head_overrides = self.doc.get("pr_head_overrides", {})
            if str(number) in head_overrides:
                pr["headRefOid"] = head_overrides[str(number)]
            else:
                sha = self.branch_sha(pr.get("headRefName", ""))
                if sha:
                    pr["headRefOid"] = sha
        return pr

    def run(self, argv: list[str]) -> tuple[int, str, str]:
        stdin_text = ""
        if "--input" in argv:
            stdin_text = sys.stdin.read()
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"args": argv, "stdin": stdin_text}) + "\n")

        if not argv:
            return 2, "", "missing gh subcommand"
        jq: str | None = None
        if "--jq" in argv:
            idx = argv.index("--jq")
            if idx + 1 < len(argv):
                jq = argv[idx + 1]

        if argv[0] == "auth" and len(argv) >= 2 and argv[1] == "status":
            if self.doc.get("auth_ok", True):
                return 0, "Logged in to github.com\n", ""
            return 1, "", "not logged into any GitHub hosts"

        failure = self.consume_transient_failure(argv)
        if failure is not None:
            return failure

        if argv[0] == "api":
            return self.handle_api(argv[1:], stdin_text, jq)

        if argv[0] == "issue":
            return self.handle_issue(argv[1:], jq)

        if argv[0] == "pr":
            return self.handle_pr(argv[1:])

        if argv[0] == "secret":
            return self.handle_secret(argv[1:])

        return 1, "", f"unsupported fake gh command: {argv}"

    def consume_transient_failure(self, argv: list[str]) -> tuple[int, str, str] | None:
        raw = self.doc.get("transient_failures")
        if not raw:
            return None
        rules = [raw] if isinstance(raw, dict) else list(raw)
        joined = " ".join(argv)
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            remaining = int(rule.get("remaining", 0))
            if remaining == 0:
                continue
            needle = str(rule.get("match", ""))
            if needle and needle not in joined:
                continue
            status_raw = rule.get("status")
            status = int(status_raw) if isinstance(status_raw, int) and not isinstance(status_raw, bool) else None
            rc = int(rule.get("returncode", 1))
            default_err = f"gh: HTTP {status} Service Unavailable" if status else "gh: request timed out / connection reset"
            err_text = str(rule.get("stderr") or default_err)
            if remaining > 0:
                rule["remaining"] = remaining - 1
                self.save()
            return rc, "", err_text
        return None

    def handle_secret(self, args: list[str]) -> tuple[int, str, str]:
        if not args or args[0] != "list":
            return 1, "", f"fake gh refuses non-read-only secret subcommand: {args}"
        flag_vals: dict[str, str] = {}
        i = 1
        while i < len(args):
            token = args[i]
            if token.startswith("--") and "=" in token:
                k, v = token.split("=", 1)
                flag_vals[k] = v
                i += 1
            elif token.startswith("-") and i + 1 < len(args) and not args[i + 1].startswith("-"):
                flag_vals[token] = args[i + 1]
                i += 2
            elif token.startswith("-"):
                flag_vals[token] = "true"
                i += 1
            else:
                i += 1
        if self.doc.get("secrets_403"):
            return 1, "", "gh: Resource not accessible by integration (HTTP 403)"
        raw_items = self.doc.get("secrets", [])
        names = [
            str(item.get("name") if isinstance(item, dict) else item)
            for item in raw_items
        ]
        fields = [f.strip() for f in flag_vals.get("--json", "name").split(",") if f.strip()]
        payload = [{field: name if field == "name" else None for field in fields} for name in names]
        return self.emit_json(payload, None)

    def handle_api(self, args: list[str], stdin_text: str, jq: str | None) -> tuple[int, str, str]:
        method = "GET"
        endpoint = ""
        include_headers = False
        fields: dict[str, str] = {}
        i = 0
        while i < len(args):
            token = args[i]
            if token in ("-X", "--method") and i + 1 < len(args):
                method = args[i + 1].upper()
                i += 2
                continue
            if token in ("--input", "-H", "--header") and i + 1 < len(args):
                i += 2
                continue
            if token in ("-f", "--raw-field", "-F", "--field") and i + 1 < len(args):
                kv = args[i + 1]
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    fields[k] = v
                i += 2
                continue
            if token.startswith("--field=") or token.startswith("--raw-field="):
                kv = token.split("=", 1)[1]
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    fields[k] = v
                i += 1
                continue
            if token in ("--jq", "-q") and i + 1 < len(args):
                i += 2
                continue
            if token in ("-i", "--include"):
                include_headers = True
                i += 1
                continue
            if token.startswith("-"):
                i += 1
                continue
            if not endpoint:
                endpoint = token
            i += 1

        query = endpoint.partition("?")[2]
        path = unquote(endpoint.partition("?")[0]).lstrip("/")
        if path == "graphql":
            return self.handle_graphql(method, fields, stdin_text, jq)
        if path == "user" and method == "GET":
            if self.doc.get("user_403"):
                return 1, "", "gh: Resource not accessible (HTTP 403)"
            return self.emit_json({"login": self.doc.get("viewer_login", "github-actions[bot]")}, jq)

        prefix = "repos/"
        repo_slug = ""
        rest = ""
        if path.startswith(prefix):
            parts = path[len(prefix):].split("/", 2)
            if len(parts) >= 2:
                repo_slug = f"{parts[0]}/{parts[1]}"
                rest = parts[2] if len(parts) == 3 else ""

        rc, out, err = self.route_repo_api(repo_slug, rest, method, stdin_text, jq, query)
        if include_headers and rc == 0 and rest == "" and method == "GET":
            scopes = self.doc.get("scopes")
            header_lines = ["HTTP/2.0 200 OK"]
            if scopes is not None:
                header_lines.append("X-OAuth-Scopes: " + ", ".join(scopes))
            out = "\r\n".join(header_lines) + "\r\n\r\n" + out
        return rc, out, err

    def route_repo_api(
        self,
        repo_slug: str,
        rest: str,
        method: str,
        stdin_text: str,
        jq: str | None,
        query: str = "",
    ) -> tuple[int, str, str]:
        if not repo_slug:
            return 1, "", "unsupported endpoint"
        slug = self.doc.get("repo", repo_slug)

        if rest == "":
            if method == "GET" and self.doc.get("repo_403"):
                return 1, "", "gh: Resource not accessible by integration (HTTP 403)"
            if method == "PATCH":
                payload = json.loads(stdin_text or "{}")
                if "delete_branch_on_merge" in payload:
                    self.doc["delete_branch_on_merge"] = payload["delete_branch_on_merge"]
                self.save()
            body = {
                "name_with_owner": slug,
                "nameWithOwner": slug,
                "default_branch": self.doc.get("default_branch", "main"),
                "permissions": self.doc.get("permissions", {"push": True, "admin": True}),
                "delete_branch_on_merge": self.doc.get("delete_branch_on_merge", True),
            }
            return self.emit_json(body, jq)

        if rest.startswith("git/ref/heads/") and method == "GET":
            branch = rest.removeprefix("git/ref/heads/")
            sha = self.branch_sha(branch)
            if sha is None:
                return 1, "", "gh: Not Found (HTTP 404)"
            return self.emit_json({"ref": f"refs/heads/{branch}", "object": {"sha": sha}}, jq)

        if rest == "git/refs" and method == "POST":
            payload = json.loads(stdin_text or "{}")
            ref = payload.get("ref", "")
            sha = payload.get("sha", "")
            proc = self.bare_git("update-ref", ref, sha)
            if proc.returncode != 0:
                return 1, "", f"update-ref failed: {proc.stderr} (HTTP 422)"
            return self.emit_json({"ref": ref, "object": {"sha": sha}}, jq)

        if rest == "rulesets":
            if self.doc.get("rulesets_403"):
                return 1, "", "gh: Resource not accessible by integration (HTTP 403)"
            if method == "GET":
                items = sorted(self.doc["rulesets"].values(), key=lambda r: r["id"])
                return self.emit_json(items, jq)
            if method == "POST":
                payload = json.loads(stdin_text or "{}")
                rid = int(self.doc.get("next_ruleset_id", 900))
                self.doc["next_ruleset_id"] = rid + 1
                stored = dict(payload)
                stored["id"] = rid
                stored["created_at"] = "2026-12-30T00:00:00Z"
                stored["updated_at"] = "2026-12-30T00:00:00Z"
                self.doc["rulesets"][str(rid)] = stored
                self.save()
                return self.emit_json(stored, jq)

        if rest.startswith("rulesets/"):
            rid = rest.split("/", 1)[1]
            entry = self.doc["rulesets"].get(rid)
            if entry is None:
                return 1, "", "gh: Not Found (HTTP 404)"
            if method == "GET":
                return self.emit_json(entry, jq)
            if method in ("PUT", "PATCH"):
                if self.doc.get("rulesets_403"):
                    return 1, "", "gh: Resource not accessible by integration (HTTP 403)"
                payload = json.loads(stdin_text or "{}")
                stored = dict(payload)
                stored["id"] = int(rid)
                stored["created_at"] = entry.get("created_at", "2026-12-30T00:00:00Z")
                stored["updated_at"] = "2026-12-30T00:00:01Z"
                self.doc["rulesets"][str(int(rid))] = stored
                self.save()
                return self.emit_json(stored, jq)

        if rest.startswith("branches/") and method == "GET":
            branch = rest.removeprefix("branches/")
            sha = self.branch_sha(branch)
            if sha is None:
                return 1, "", "gh: Branch not found (HTTP 404)"
            return self.emit_json({"name": branch, "commit": {"sha": sha}}, jq)

        if rest.startswith("commits/") and method == "GET":
            ref_name = rest.removeprefix("commits/")
            sha = self.branch_sha(ref_name) or (ref_name if len(ref_name) >= 40 else None)
            if sha is None:
                return 1, "", "gh: Commit not found (HTTP 404)"
            return self.emit_json({"sha": sha}, jq)

        if rest.startswith("contents/") and method == "GET":
            rel_path = unquote(rest.removeprefix("contents/"))
            ref = parse_qs(query).get("ref", [self.doc.get("default_branch", "main")])[0]
            overrides = self.doc.get("remote_file_overrides", {})
            key = f"{ref}:{rel_path}"
            if key in overrides:
                override = overrides[key]
                if override is False:
                    return 1, "", "gh: Not Found (HTTP 404)"
                if isinstance(override, str):
                    data = override.encode("utf-8")
                else:
                    blob = self.bare_blob_bytes(ref, rel_path)
                    data = blob if blob is not None else b""
                return self.emit_json(self.file_payload(rel_path, data), jq)
            blob = self.bare_blob_bytes(ref, rel_path)
            if blob is None:
                return 1, "", "gh: Not Found (HTTP 404)"
            return self.emit_json(self.file_payload(rel_path, blob), jq)

        if rest.startswith("actions/variables/") and method == "GET":
            var_name = rest.removeprefix("actions/variables/")
            variables = self.doc.get("variables", {})
            if var_name not in variables:
                return 1, "", "gh: Not Found (HTTP 404)"
            val = variables[var_name]
            value = val.get("value", "") if isinstance(val, dict) else str(val)
            return self.emit_json({"name": var_name, "value": value}, jq)

        if rest == "branches" and method == "GET":
            proc = self.bare_git("for-each-ref", "--format=%(refname:short)", "refs/heads/")
            names = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
            return self.emit_json([{"name": n} for n in names], jq)

        if rest.startswith("git/refs/heads/") and method == "DELETE":
            branch = rest.removeprefix("git/refs/heads/")
            proc = self.bare_git("update-ref", "-d", f"refs/heads/{branch}")
            if proc.returncode != 0:
                return 1, "", f"delete ref failed: {proc.stderr} (HTTP 500)"
            self.doc.setdefault("deleted_remote_branches", []).append(branch)
            self.save()
            return 0, "", ""

        if rest.startswith("collaborators/") and rest.endswith("/permission") and method == "GET":
            if self.doc.get("permission_query_403"):
                return 1, "", "gh: Resource not accessible by integration (HTTP 403)"
            login = rest.split("/", 2)[1]
            perm_map = self.doc.get("collaborator_permissions", {})
            if login in perm_map:
                perm = str(perm_map[login]).lower()
            elif self.doc.get("viewer_permission"):
                perm = str(self.doc["viewer_permission"]).lower()
            else:
                perms = self.doc.get("permissions", {"push": True, "admin": True})
                if perms.get("admin"):
                    perm = "admin"
                elif perms.get("maintain"):
                    perm = "maintain"
                elif perms.get("push"):
                    perm = "write"
                else:
                    perm = "read"
            return self.emit_json({"permission": perm, "role_name": perm, "user": {"login": login}}, jq)

        if rest.startswith("issues/") and "/comments" in rest:
            number = str(int(rest.split("/")[1]))
            pr = self.doc.get("pulls", {}).get(number)
            issue = self.doc.get("issues", {}).get(number)
            if pr is not None:
                owner_entry = pr
            elif issue is not None:
                owner_entry = issue
            else:
                owner_entry = None
            if method == "GET":
                raw_comments = owner_entry.get("comments", []) if owner_entry is not None else []
                comments = self.normalize_comments(raw_comments)
                return self.emit_json(comments, jq)
            if method == "POST" and owner_entry is not None:
                if self.doc.get("comment_write_403"):
                    return 1, "", "gh: Resource not accessible by integration (HTTP 403)"
                payload = json.loads(stdin_text or "{}")
                items = owner_entry.setdefault("comments", [])
                cid = 1000 + len(items) + 1
                comment = self.comment_dict(
                    {
                        "id": cid,
                        "body": str(payload.get("body", "")),
                        "author": self.doc.get("viewer_login", "github-actions[bot]"),
                    },
                    cid,
                )
                items.append(comment)
                self.apply_command_workflow(pr if pr is not None else owner_entry, str(comment.get("body", "")))
                self.save()
                return self.emit_json(comment, jq)

        if rest.startswith("issues/") and "/labels" in rest:
            number = str(int(rest.split("/")[1]))
            pr = self.doc.get("pulls", {}).get(number)
            if pr is not None:
                if method == "GET":
                    self.tick_pending_label_effects()
                    return self.emit_json(self.label_objects(pr.get("labels", [])), jq)
                if method == "POST":
                    if self.doc.get("label_write_403"):
                        return 1, "", "gh: Resource not accessible by integration (HTTP 403)"
                    payload = json.loads(stdin_text or "{}")
                    incoming = payload.get("labels", payload if isinstance(payload, list) else [])
                    names = self.label_names(pr.get("labels", []))
                    for item in incoming:
                        nm = str(item.get("name")) if isinstance(item, dict) else str(item)
                        if nm and nm not in names:
                            names.append(nm)
                    pr["labels"] = names
                    self.save()
                    return self.emit_json(self.label_objects(names), jq)
                if method == "DELETE" and "/labels/" in rest:
                    if self.doc.get("label_write_403"):
                        return 1, "", "gh: Resource not accessible by integration (HTTP 403)"
                    target_name = unquote(rest.split("/labels/", 1)[1])
                    names = [n for n in self.label_names(pr.get("labels", [])) if n != target_name]
                    pr["labels"] = names
                    self.save()
                    return self.emit_json(self.label_objects(names), jq)

        return 1, "", f"unhandled api route {method} {rest} (HTTP 400)"

    def label_names(self, labels: list) -> list[str]:
        out: list[str] = []
        for item in labels:
            name = str(item.get("name", "")) if isinstance(item, dict) else str(item)
            if name:
                out.append(name)
        return out

    def label_objects(self, labels: list) -> list[dict]:
        return [{"name": n} for n in self.label_names(labels)]

    def comment_author_login(self, item: dict) -> str:
        raw_user = item.get("user", item.get("author"))
        if isinstance(raw_user, dict):
            login = raw_user.get("login")
            return str(login) if login else ""
        if isinstance(raw_user, str):
            return raw_user
        author_login = item.get("author_login")
        return str(author_login) if isinstance(author_login, str) else ""

    def comment_dict(self, item: dict, fallback_id: int) -> dict:
        author = self.comment_author_login(item)
        cid_raw = item.get("id", fallback_id)
        cid = int(cid_raw) if isinstance(cid_raw, (int, str)) and str(cid_raw).isdigit() else fallback_id
        url = str(item.get("html_url") or item.get("url") or "")
        return {
            "id": cid,
            "body": str(item.get("body", "")),
            "user": {"login": author, "type": item.get("user_type", "Bot" if author.endswith("[bot]") else "User")},
            "author": {"login": author},
            "html_url": url or f"https://github.com/{self.doc.get('repo', 'acme/demo')}/issues/comments/{cid}",
            "created_at": str(item.get("created_at") or item.get("createdAt") or "2026-12-30T00:00:00Z"),
            "updated_at": str(item.get("updated_at") or item.get("updatedAt") or "2026-12-30T00:00:00Z"),
        }

    def normalize_comments(self, comments: list) -> list[dict]:
        out: list[dict] = []
        for idx, item in enumerate(comments):
            if isinstance(item, str):
                out.append(self.comment_dict({"body": item}, 100 + idx + 1))
            elif isinstance(item, dict):
                out.append(self.comment_dict(item, 100 + idx + 1))
        return out

    def project_pr_fields(self, pr: dict, fields: list[str]) -> dict:
        repo = self.doc.get("repo", "acme/demo")
        owner, repo_name = repo.split("/", 1)
        ho_raw = pr.get("headRepositoryOwner")
        hr_raw = pr.get("headRepository")
        head_repo_full = pr.get("headRepositoryNameWithOwner", repo)
        if "headRepositoryNameWithOwner" not in pr:
            hr_full = hr_raw.get("nameWithOwner") if isinstance(hr_raw, dict) else None
            if isinstance(hr_full, str) and "/" in hr_full:
                head_repo_full = hr_full
            elif isinstance(ho_raw, dict) and ho_raw.get("login") and isinstance(hr_raw, dict) and hr_raw.get("name"):
                head_repo_full = f"{ho_raw['login']}/{hr_raw['name']}"
        head_owner_login = owner
        if "/" in str(head_repo_full):
            head_owner_login = str(head_repo_full).split("/", 1)[0]
        head_repo_name = str(head_repo_full).split("/")[-1] if head_repo_full else repo_name
        ho_obj = ho_raw if isinstance(ho_raw, dict) else {"login": str(ho_raw) if ho_raw else head_owner_login}
        hr_obj = hr_raw if isinstance(hr_raw, dict) else {"name": head_repo_name, "nameWithOwner": head_repo_full}

        reviews: list[dict] = []
        for r in pr.get("reviews", []):
            if not isinstance(r, dict):
                continue
            ra = r.get("author")
            rlogin = str(ra.get("login", "")) if isinstance(ra, dict) else str(ra or "")
            reviews.append({
                "author": {"login": rlogin},
                "state": str(r.get("state", "COMMENTED")),
                "body": str(r.get("body", "")),
                "url": str(r.get("url") or ""),
            })

        defaults = {
            "state": "OPEN",
            "isDraft": False,
            "labels": [],
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "reviewDecision": "",
            "body": "",
            "reviews": [],
            "comments": [],
            "isCrossRepository": False,
        }
        result: dict = {}
        for key in fields:
            if key == "labels":
                result[key] = self.label_objects(pr.get("labels", []))
            elif key == "reviews":
                result[key] = reviews
            elif key == "comments":
                result[key] = self.normalize_comments(pr.get("comments", []))
            elif key == "headRepositoryOwner":
                result[key] = ho_obj
            elif key == "headRepository":
                result[key] = hr_obj
            else:
                result[key] = pr.get(key, defaults.get(key))
        return result

    def thread_level_fields(self, query: str) -> set[str]:
        tokens = re.findall(r"[{}()]|[A-Za-z_][A-Za-z0-9_]*", query)
        brace_depth = 0
        paren_depth = 0
        rt_depth: int | None = None
        nodes_depth: int | None = None
        fields: set[str] = set()
        for tok in tokens:
            if tok == "(":
                paren_depth += 1
            elif tok == ")":
                paren_depth = max(0, paren_depth - 1)
            elif tok == "{":
                brace_depth += 1
            elif tok == "}":
                if nodes_depth is not None and brace_depth == nodes_depth:
                    return fields
                if rt_depth is not None and brace_depth == rt_depth:
                    rt_depth = None
                brace_depth = max(0, brace_depth - 1)
            elif paren_depth == 0:
                if nodes_depth is not None and brace_depth == nodes_depth:
                    fields.add(tok)
                elif tok == "nodes" and rt_depth is not None and brace_depth == rt_depth:
                    nodes_depth = brace_depth + 1
                elif tok == "reviewThreads" and rt_depth is None:
                    rt_depth = brace_depth + 1
        return fields

    def handle_graphql(self, method: str, fields: dict[str, str], stdin_text: str, jq: str | None) -> tuple[int, str, str]:
        if method != "POST" and not method == "GET":
            return 1, "", f"unsupported graphql method {method}"
        if self.doc.get("graphql_403"):
            return 1, "", "gh: Resource not accessible by integration (HTTP 403)"
        query = fields.get("query", "")
        if query and "url" in self.thread_level_fields(query):
            return 1, "", "gh: Field 'url' doesn't exist on type 'PullRequestReviewThread'\n"
        number_str = fields.get("number", "")
        pr = None
        if number_str.isdigit():
            pr = self.get_pr(int(number_str))
        threads_raw = pr.get("review_threads", self.doc.get("review_threads", [])) if pr is not None else []
        nodes: list[dict] = []
        for idx, t in enumerate(threads_raw):
            if not isinstance(t, dict):
                continue
            if "comments" in t and isinstance(t["comments"], dict):
                nodes.append(t)
                continue
            author = str(t.get("author", ""))
            body = str(t.get("body", ""))
            nodes.append({
                "id": str(t.get("id", f"thread-{idx + 1}")),
                "isResolved": bool(t.get("isResolved", t.get("resolved", False))),
                "isOutdated": bool(t.get("isOutdated", False)),
                "path": str(t.get("path", "")),
                "comments": {
                    "nodes": [
                        {
                            "author": {"login": author} if author else None,
                            "body": body,
                            "url": str(t.get("url", "")),
                        }
                    ]
                },
            })
        payload = {
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {
                            "nodes": nodes,
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        }
                    }
                }
            }
        }
        return self.emit_json(payload, jq)


    def bare_blob_bytes(self, ref: str, rel_path: str) -> bytes | None:
        proc = subprocess.run(
            ["git", "--git-dir", self.bare, "cat-file", "blob", f"{ref}:{rel_path}"],
            capture_output=True,
            check=False,
        )
        return proc.stdout if proc.returncode == 0 else None

    def file_payload(self, rel_path: str, data: bytes) -> dict:
        return {
            "path": rel_path,
            "type": "file",
            "encoding": "base64",
            "content": base64.b64encode(data).decode("ascii"),
        }

    def handle_issue(self, args: list[str], jq: str | None) -> tuple[int, str, str]:
        if not args:
            return 2, "", "issue subcommand required"
        sub = args[0]
        flag_vals: dict[str, str] = {}
        positionals: list[str] = []
        i = 1
        while i < len(args):
            token = args[i]
            if token.startswith("--") and "=" in token:
                k, v = token.split("=", 1)
                flag_vals[k] = v
                i += 1
            elif token.startswith("-") and i + 1 < len(args) and not args[i + 1].startswith("-"):
                flag_vals[token] = args[i + 1]
                i += 2
            elif token.startswith("-"):
                flag_vals[token] = "true"
                i += 1
            else:
                positionals.append(token)
                i += 1

        if sub == "list":
            issues = list(self.doc["issues"].values())
            state_filter = flag_vals.get("--state", "all").upper()
            if state_filter in ("OPEN", "CLOSED"):
                issues = [it for it in issues if it.get("state", "").upper() == state_filter]
            return self.emit_json(issues, jq)

        if sub == "create":
            number = int(self.doc.get("next_issue", 1))
            self.doc["next_issue"] = number + 1
            repo = self.doc.get("repo", "acme/demo")
            url = f"https://github.com/{repo}/issues/{number}"
            issue = {
                "number": number,
                "title": flag_vals.get("--title", ""),
                "body": flag_vals.get("--body", ""),
                "state": "OPEN",
                "url": url,
                "comments": [],
            }
            self.doc["issues"][str(number)] = issue
            self.save()
            return 0, url + "\n", ""

        if not positionals or not positionals[0].isdigit():
            return 2, "", "issue number required"
        number = int(positionals[0])
        issue = self.doc["issues"].get(str(number))
        if issue is None and sub in ("comment", "view"):
            pr_entry = self.doc.get("pulls", {}).get(str(number))
            if pr_entry is not None:
                if sub == "view":
                    return self.emit_json(pr_entry, jq)
                items = pr_entry.setdefault("comments", [])
                cid = 1000 + len(items) + 1
                body_text = flag_vals.get("--body", "")
                items.append(self.comment_dict({
                    "id": cid,
                    "body": body_text,
                    "author": self.doc.get("viewer_login", "github-actions[bot]"),
                }, cid))
                self.save()
                return 0, f"{pr_entry['url']}#issuecomment-{cid}\n", ""
        if issue is None:
            return 1, "", "issue not found (HTTP 404)"

        if sub == "view":
            return self.emit_json(issue, jq)
        if sub == "close":
            issue["state"] = "CLOSED"
            if "comments" not in issue:
                issue["comments"] = []
            comment = flag_vals.get("--comment", "")
            if comment:
                issue["comments"].append(comment)
            self.doc.setdefault("closed_issues", [])
            if number not in self.doc["closed_issues"]:
                self.doc["closed_issues"].append(number)
            self.save()
            return 0, "", ""
        if sub == "comment":
            issue.setdefault("comments", []).append(flag_vals.get("--body", ""))
            self.save()
            return 0, f"{issue['url']}#issuecomment-1\n", ""
        return 1, "", f"unsupported issue subcommand {sub}"

    def handle_pr(self, args: list[str]) -> tuple[int, str, str]:
        if not args:
            return 2, "", "pr subcommand required"
        sub = args[0]
        flag_vals: dict[str, str] = {}
        positionals: list[str] = []
        i = 1
        while i < len(args):
            token = args[i]
            if token.startswith("--") and "=" in token:
                k, v = token.split("=", 1)
                flag_vals[k] = v
                i += 1
            elif token.startswith("-") and i + 1 < len(args) and not args[i + 1].startswith("-"):
                flag_vals[token] = args[i + 1]
                i += 2
            elif token.startswith("-"):
                flag_vals[token] = "true"
                i += 1
            else:
                positionals.append(token)
                i += 1

        if sub == "list":
            pulls = list(self.doc["pulls"].values())
            state_filter = flag_vals.get("--state", "open").upper()
            if state_filter in ("OPEN", "CLOSED", "MERGED"):
                pulls = [p for p in pulls if self.pr_state_label(p) == state_filter]
            head = flag_vals.get("--head")
            if head:
                pulls = [p for p in pulls if p.get("headRefName") == head]
            limit = int(flag_vals.get("--limit", "30"))
            return self.emit_json(pulls[:limit], None)

        if sub == "create":
            number = int(self.doc.get("next_pull", 1))
            self.doc["next_pull"] = number + 1
            raw_repo = flag_vals.get("--repo") or flag_vals.get("-R") or self.doc.get("repo", "acme/demo")
            repo = str(raw_repo).strip()
            for prefix in ("https://github.com/", "http://github.com/", "github.com/", "git@github.com:"):
                if repo.lower().startswith(prefix):
                    repo = repo[len(prefix):]
                    break
            repo = repo.removesuffix(".git").strip("/")
            if "/" not in repo:
                return 1, "", f"invalid --repo value {raw_repo!r}"
            repo_owner, repo_name = repo.split("/", 1)
            head = flag_vals.get("--head") or flag_vals.get("-H") or ""
            if not head:
                proc = subprocess.run(
                    ["git", "symbolic-ref", "--short", "-q", "HEAD"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                head = proc.stdout.strip() if proc.returncode == 0 else ""
            head_repo_full = repo
            cross = False
            if ":" in head:
                head_owner, _, head_branch = head.partition(":")
                head = head_branch
                head_repo_full = f"{head_owner}/{repo_name}"
                cross = head_owner.lower() != repo_owner.lower()
            base = flag_vals.get("--base") or flag_vals.get("-B") or "develop"
            url = f"https://github.com/{repo}/pull/{number}"
            sha = self.branch_sha(head) or ""
            draft = flag_vals.get("--draft") == "true" or flag_vals.get("-d") == "true"
            pr = {
                "number": number,
                "state": "OPEN",
                "url": url,
                "title": flag_vals.get("--title") or flag_vals.get("-t") or "",
                "body": flag_vals.get("--body") or flag_vals.get("-b") or "",
                "mergedAt": None,
                "headRefName": head,
                "headRefOid": sha,
                "baseRefName": base,
                "headRepositoryNameWithOwner": head_repo_full,
                "headRepositoryOwner": {"login": head_repo_full.split("/", 1)[0]},
                "headRepository": {"name": repo_name, "nameWithOwner": head_repo_full},
                "isCrossRepository": cross,
                "isDraft": draft,
                "labels": [],
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "reviewDecision": "",
                "reviews": [],
                "comments": [],
            }
            self.doc["pulls"][str(number)] = pr
            self.save()
            return 0, url + "\n", ""

        if sub == "checks" and positionals:
            pr_obj = self.find_pr_for_target(positionals[0])
            pr_num_str = str(pr_obj["number"]) if pr_obj is not None else positionals[0]
            if "pr_checks" in self.doc:
                spec = self.doc["pr_checks"]
                if isinstance(spec, dict):
                    entries = spec.get(pr_num_str, spec.get("default", []))
                else:
                    entries = spec
                code_raw = self.doc.get("pr_checks_exit_code")
                if code_raw is not None:
                    code = int(code_raw)
                else:
                    states = [str(e.get("state", "")).upper() for e in entries if isinstance(e, dict)]
                    buckets = [str(e.get("bucket", "")) for e in entries if isinstance(e, dict)]
                    if any(b in ("fail", "cancel") for b in buckets) or any(
                        s in ("FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED") for s in states
                    ):
                        code = 1
                    elif any(b == "pending" for b in buckets) or any(
                        s in ("IN_PROGRESS", "QUEUED", "PENDING") for s in states
                    ):
                        code = 8
                    else:
                        code = 0
                fields = self._json_fields(args) if "--json" in args else []
                payload = (
                    [{k: e.get(k) for k in fields} for e in entries if isinstance(e, dict)]
                    if fields
                    else entries
                )
                return code, json.dumps(payload), ""
            mode = self.doc.get("pr_checks_mode", "pass")
            remaining = int(self.doc.get("check_failures_remaining", 0))
            if remaining > 0:
                self.doc["check_failures_remaining"] = remaining - 1
                self.save()
                mode = "fail"
            required_names = ("git-flow", "AI review")
            if mode == "pass":
                return 0, json.dumps([
                    {"name": name, "bucket": "pass", "state": "SUCCESS"} for name in required_names
                ]), ""
            if mode == "pending":
                return 8, json.dumps([
                    {"name": name, "bucket": "pending", "state": "IN_PROGRESS"} for name in required_names
                ]), ""
            return 1, json.dumps([
                {"name": name, "bucket": "fail", "state": "FAILURE"} for name in required_names
            ]), ""

        if sub == "view":
            fields = self._json_fields(args) if "--json" in args else []
            unknown = [f for f in fields if f not in PR_VIEW_JSON_FIELDS]
            if unknown:
                available = "\n".join(f"  {name}" for name in sorted(PR_VIEW_JSON_FIELDS))
                return 1, "", f'Unknown JSON field: "{unknown[0]}"\nAvailable fields:\n{available}\n'
            if self.doc.get("pr_view_auth_401"):
                return 1, "", "gh: Bad credentials token=super-secret-gh-token (HTTP 401)"
            if self.doc.get("pr_view_perm_403"):
                return 1, "", "gh: Resource not accessible by integration token=super-secret-gh-token (HTTP 403)"
            if self.doc.get("pr_view_rate_limit_429"):
                return 1, "", "gh: API rate limit exceeded token=super-secret-gh-token (HTTP 429)"
            target = positionals[0] if positionals else ""
            pr = self.find_pr_for_target(target)
            if pr is None:
                return 1, "", "PR not found (HTTP 404)"
            self.tick_pending_label_effects()
            self.wait_pr_view_barrier()
            if "--json" in args:
                return self.emit_json(self.project_pr_fields(pr, fields), None)
            return self.emit_json(pr, None)

        if sub == "comment" and positionals and positionals[0].isdigit():
            pr = self.get_pr(int(positionals[0]))
            if pr is None:
                return 1, "", "PR not found (HTTP 404)"
            if self.doc.get("comment_write_403"):
                return 1, "", "gh: Resource not accessible by integration (HTTP 403)"
            items = pr.setdefault("comments", [])
            cid = 1000 + len(items) + 1
            body_text = flag_vals.get("--body", "")
            items.append(self.comment_dict({
                "id": cid,
                "body": body_text,
                "author": self.doc.get("viewer_login", "github-actions[bot]"),
            }, cid))
            self.apply_command_workflow(pr, body_text)
            self.save()
            return 0, f"{pr['url']}#issuecomment-{cid}\n", ""

        if not positionals or not positionals[0].isdigit():
            return 2, "", "pr number required"
        pr = self.get_pr(int(positionals[0]))
        if pr is None:
            return 1, "", "PR not found (HTTP 404)"
        if sub == "merge":
            head_branch = pr.get("headRefName", "")
            base_branch = pr.get("baseRefName", "develop")
            sha = self.branch_sha(head_branch)
            if not sha:
                return 1, "", "head branch missing on remote (HTTP 404)"
            proc = self.bare_git("update-ref", f"refs/heads/{base_branch}", sha)
            if proc.returncode != 0:
                return 1, "", f"cannot update base ref: {proc.stderr} (HTTP 500)"
            pr["state"] = "MERGED"
            pr["mergedAt"] = "2026-12-30T00:00:00Z"
            pr["headRefOid"] = sha
            self.save()
            return 0, "", ""
        return 1, "", f"unsupported pr subcommand {sub}"

    def _json_fields(self, args: list[str]) -> list[str]:
        idx = args.index("--json")
        if idx + 1 < len(args):
            return [f.strip() for f in args[idx + 1].split(",") if f.strip()]
        return []

    def find_pr_for_target(self, target: str) -> dict | None:
        if target.isdigit():
            return self.get_pr(int(target))
        if "/pull/" in target:
            tail = target.rstrip("/").rsplit("/pull/", 1)[1]
            if tail.isdigit():
                return self.get_pr(int(tail))
            return None
        for pr in self.doc["pulls"].values():
            if pr.get("headRefName") == target:
                return self.get_pr(int(pr["number"]))
        return None

    def pr_state_label(self, pr: dict) -> str:
        if pr.get("mergedAt") or str(pr.get("state")).upper() == "MERGED":
            return "MERGED"
        return str(pr.get("state", "OPEN")).upper()

    def tick_pending_label_effects(self) -> None:
        pending = self.doc.get("pending_label_adds", [])
        if not isinstance(pending, list) or not pending:
            return
        keep = []
        changed = False
        for item in pending:
            remaining = int(item.get("remaining_reads", 1)) - 1
            item["remaining_reads"] = remaining
            if remaining <= 0:
                pr = self.doc.get("pulls", {}).get(str(item.get("pr_number")))
                label = str(item.get("label", "claude-review:auto"))
                if pr is not None and label not in self.label_names(pr.get("labels", [])):
                    pr.setdefault("labels", []).append(label)
            else:
                keep.append(item)
            changed = True
        self.doc["pending_label_adds"] = keep
        if changed:
            self.save()

    def apply_command_workflow(self, pr: dict, body: str) -> None:
        wf = self.doc.get("command_workflow")
        if not isinstance(wf, dict) or not wf:
            return
        lines = body.splitlines()
        first_line = lines[0].strip() if lines else ""
        if first_line == "@claude review always" and wf.get("on_always_add_label"):
            label = "claude-review:auto"
            delay = int(wf.get("always_label_delay_reads", 0))
            if delay > 0:
                self.doc.setdefault("pending_label_adds", []).append(
                    {"pr_number": pr["number"], "label": label, "remaining_reads": delay}
                )
            elif label not in self.label_names(pr.get("labels", [])):
                pr.setdefault("labels", []).append(label)
        if first_line == "@claude review stop":
            if wf.get("on_stop_remove_label"):
                pr["labels"] = [
                    n for n in self.label_names(pr.get("labels", [])) if n != "claude-review:auto"
                ]
            if wf.get("on_stop_sync_ledger"):
                self.mark_sticky_unsubscribed(pr)
        if body == "@claude review" and wf.get("on_review_run_ledger"):
            self.apply_review_ledger_transition(pr, wf)

    def apply_review_ledger_transition(self, pr: dict, wf: dict) -> None:
        items = pr.get("comments", [])
        for item in reversed(items):
            if not isinstance(item, dict):
                continue
            body = str(item.get("body", ""))
            if not body.startswith("<!-- claude-review-summary:v1 -->"):
                continue
            matches = list(LEDGER_MARKER_PATTERN.finditer(body))
            if not matches:
                return
            last = matches[-1]
            token = last.group(2)
            padded = token + ("=" * (-len(token) % 4))
            try:
                data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
            except ValueError:
                return
            if not isinstance(data, dict):
                return
            prior_status = data.get("status")
            data["status"] = "active"
            if prior_status == "escalated":
                data["round"] = 1
            else:
                data["round"] = int(data.get("round", 1))
            data["last_reviewed_head_sha"] = pr.get("headRefOid", data.get("last_reviewed_head_sha", ""))
            if "review_command_findings" in wf:
                data["findings"] = wf["review_command_findings"]
            new_token = base64.urlsafe_b64encode(
                json.dumps(data, separators=(",", ":")).encode("utf-8")
            ).decode("ascii").rstrip("=")
            item["body"] = body[: last.start()] + last.group(1) + new_token + last.group(3) + body[last.end():]
            return

    def mark_sticky_unsubscribed(self, pr: dict) -> None:
        items = pr.get("comments", [])
        for item in reversed(items):
            if not isinstance(item, dict):
                continue
            body = str(item.get("body", ""))
            if not body.startswith("<!-- claude-review-summary:v1 -->"):
                continue
            matches = list(LEDGER_MARKER_PATTERN.finditer(body))
            if not matches:
                return
            last = matches[-1]
            token = last.group(2)
            padded = token + ("=" * (-len(token) % 4))
            try:
                data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
            except ValueError:
                return
            if not isinstance(data, dict):
                return
            data["status"] = "unsubscribed"
            new_token = base64.urlsafe_b64encode(
                json.dumps(data, separators=(",", ":")).encode("utf-8")
            ).decode("ascii").rstrip("=")
            item["body"] = body[: last.start()] + last.group(1) + new_token + last.group(3) + body[last.end():]
            return


def main() -> int:
    code, out, err = FakeGhCli().run(sys.argv[1:])
    if out:
        sys.stdout.write(out)
    if err:
        sys.stderr.write(err + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())

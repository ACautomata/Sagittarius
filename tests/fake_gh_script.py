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
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, unquote

VALUE_FLAGS = ("-X", "--method", "--input", "-H", "--header", "--jq", "-q", "--repo", "-R")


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

    def get_pr(self, number: int) -> dict | None:
        pr = self.doc["pulls"].get(str(number))
        if pr is not None:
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

        if argv[0] == "api":
            return self.handle_api(argv[1:], stdin_text, jq)

        if argv[0] == "issue":
            return self.handle_issue(argv[1:], jq)

        if argv[0] == "pr":
            return self.handle_pr(argv[1:])

        if argv[0] == "secret":
            return self.handle_secret(argv[1:])

        return 1, "", f"unsupported fake gh command: {argv}"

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
            if token == "--jq" and i + 1 < len(args):
                i += 2
                continue
            if token in ("-i", "--include"):
                include_headers = True
                i += 1
                continue
            if token.startswith("-"):
                i += 1
                continue
            endpoint = token
            break

        query = endpoint.partition("?")[2]
        path = unquote(endpoint.partition("?")[0]).lstrip("/")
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

        if rest.startswith("issues/") and "/comments" in rest and method == "GET":
            number = rest.split("/")[1]
            issue = self.doc["issues"].get(str(int(number)))
            comments = [{"body": c} for c in (issue.get("comments", []) if issue else [])]
            return self.emit_json(comments, jq)

        return 1, "", f"unhandled api route {method} {rest} (HTTP 400)"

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
            repo = self.doc.get("repo", "acme/demo")
            head = flag_vals.get("--head", "")
            base = flag_vals.get("--base", "develop")
            url = f"https://github.com/{repo}/pull/{number}"
            sha = self.branch_sha(head) or ""
            pr = {
                "number": number,
                "state": "OPEN",
                "url": url,
                "title": flag_vals.get("--title", ""),
                "body": flag_vals.get("--body", ""),
                "mergedAt": None,
                "headRefName": head,
                "headRefOid": sha,
                "baseRefName": base,
                "isCrossRepository": False,
            }
            self.doc["pulls"][str(number)] = pr
            self.save()
            return 0, url + "\n", ""

        if sub == "checks" and positionals and positionals[0].isdigit():
            mode = self.doc.get("pr_checks_mode", "pass")
            remaining = int(self.doc.get("check_failures_remaining", 0))
            if remaining > 0:
                self.doc["check_failures_remaining"] = remaining - 1
                self.save()
                mode = "fail"
            if mode == "pass":
                return 0, json.dumps([{"name": "git-flow", "bucket": "pass", "state": "SUCCESS"}]), ""
            if mode == "pending":
                return 8, json.dumps([{"name": "git-flow", "bucket": "pending", "state": "IN_PROGRESS"}]), ""
            return 1, json.dumps([{"name": "git-flow", "bucket": "fail", "state": "FAILURE"}]), ""

        if sub == "view":
            target = positionals[0] if positionals else ""
            pr = self.find_pr_for_target(target)
            if pr is None:
                return 1, "", "PR not found (HTTP 404)"
            if "--json" in args and "headRefName,baseRefName" in " ".join(args):
                fields = self._json_fields(args)
                return self.emit_json({k: pr.get(k) for k in fields}, None)
            return self.emit_json(pr, None)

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


def main() -> int:
    code, out, err = FakeGhCli().run(sys.argv[1:])
    if out:
        sys.stdout.write(out)
    if err:
        sys.stderr.write(err + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())

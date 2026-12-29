"""Offline unit tests for `code-mower doctor --fleet` (#1159)."""

from __future__ import annotations

import base64
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from urllib import error as url_error, parse as url_parse

from code_mower import cli, doctor, doctor_fleet, fleet_gh_api, fleet_health_checks, fleet_legacy_scan, fleet_repo_checks, fleet_thin_upgrade, worker, worker_service
from code_mower.package_manifest import PACKAGE_FILES
from code_mower.doctor_checks.models import STATUS_FAIL, STATUS_PASS, STATUS_SKIP, STATUS_WARN

SHA_LATEST, SHA_OLD, SHA_MERGE = "a" * 40, "b" * 40, "c" * 40
_OK_RULES = lambda: ({"drifted_count": 0, "results": []}, 0)  # noqa: E731
def _b64(text: str) -> dict[str, str]:
    raw = text.encode("utf-8")
    return {"encoding": "base64", "content": base64.b64encode(raw).decode("ascii"), "sha": hashlib.sha1(raw).hexdigest()}
def _cmap(report: doctor_fleet.FleetReport) -> dict[str, doctor_fleet.DoctorCheck]:
    return {c.name: c for c in report.checks}

class FakeFleetEnv:
    def __init__(self, *, latest_ver: str = "1.14.0", latest_sha: str | None = SHA_LATEST, gh_host: str = "github.com") -> None:
        self.latest_ver, self.latest_sha, self.gh_host, self.repos, self.pruned, self.calls, self.mutations, self.open_prs_truncated, self.vars_truncated, self.prune_errors, self.file_errors, self.live_open_prs, self.create_ref_errors, self.tree_errors, self.label_errors, self.upstream_missing, self.upstream_workflows = latest_ver, latest_sha, gh_host, {}, [], [], [], set(), set(), {}, {}, {}, {}, {}, {}, set(), {}
        self.apps: dict[str, dict | tuple[int, str]] = {doctor_fleet.DEFAULT_GATE_APP_SLUG: {"id": 99001, "slug": doctor_fleet.DEFAULT_GATE_APP_SLUG, "permissions": {"issues": "write", "statuses": "write", "pull_requests": "write", "checks": "read", "metadata": "read"}}}
        self.org_installations: dict[str, list[dict] | tuple[int, str]] = {}
    def add_repo(self, slug: str, *, default_branch: str = "main", owner_type: str = "User", files: dict[str, str] | None = None, variables: dict[str, str] | None = None, secrets: list[str] | tuple[int, str] | None = None, org_secrets: list[str] | tuple[int, str] | None = None, branches: list[dict] | None = None, open_prs: list[dict] | None = None, closed_prs: list[dict] | tuple[int, str] | None = None, compares: dict[str, dict | tuple[int, str]] | None = None, clone_host: str | None = None, parent: str | None = None, forks_count: int = 0, protection: dict | tuple[int, str] | None = None, rules: list[dict] | tuple[int, str] | None = None) -> None:
        self.repos[slug] = {"default_branch": default_branch, "owner_type": owner_type, "clone_url": f"https://{clone_host or self.gh_host}/{slug}.git", "fork": bool(parent), "forks_count": forks_count, "parent": {"full_name": parent} if parent else None, "files": dict(files or {}), "variables": dict(variables or {}), "secrets": ["CODE_MOWER_APP_ID", "CODE_MOWER_APP_PRIVATE_KEY"] if secrets is None else secrets, "org_secrets": (404, "HTTP 404") if org_secrets is None else org_secrets, "branches": list(branches or [{"name": default_branch, "protected": True, "commit": {"sha": "1" * 40}}]), "open_prs": list(open_prs or []), "closed_prs": closed_prs if isinstance(closed_prs, tuple) else list(closed_prs or []), "compares": dict(compares or {}), "protection": protection if protection is not None else {"allow_force_pushes": {"enabled": False}, "allow_deletions": {"enabled": False}, "enforce_admins": {"enabled": True}}, "rules": [] if rules is None else rules}
    def prune_branch(self, repo: str, branch: str, expected_sha: str, _timeout: float, gh_host: str) -> str | None:
        return err if (err := self.prune_errors.get((repo, branch))) else (self.pruned.append((repo, branch, expected_sha, gh_host)) or None)
    def gh_api(self, endpoint: str, *, method: str = "GET", timeout: float, body=None, **_kw):
        self.calls.append((method, endpoint))
        if method != "GET":
            self.mutations.append((method, endpoint, body))
        if endpoint == f"repos/{doctor_fleet.UPSTREAM_REPO}/releases/latest":
            return {"tag_name": f"v{self.latest_ver}"}, 200, None
        if endpoint.startswith(f"repos/{doctor_fleet.UPSTREAM_REPO}/commits/"):
            return (None, 404, "HTTP 404") if endpoint in self.upstream_missing else (({"sha": self.latest_sha}, 200, None) if self.latest_sha else (None, 500, "HTTP 500"))
        if endpoint.startswith(f"repos/{doctor_fleet.UPSTREAM_REPO}/contents/.github/workflows/"):
            ep_path = endpoint.split("?", 1)[0]
            if ep_path in self.upstream_missing: return None, 404, "HTTP 404"  # noqa: E701
            wf_yaml = self.upstream_workflows.get(ep_path, "on:\n  workflow_call:\n    inputs:\n      runtime_ref: {type: string}\n      lane_profile: {type: string}\n    secrets:\n      CODE_MOWER_APP_ID: {}\n      CODE_MOWER_APP_PRIVATE_KEY: {}\n      DISPATCH_TOKEN: {}\n")
            return _b64(wf_yaml), 200, None
        parts = endpoint.split("?", 1)[0].split("/")
        if len(parts) == 2 and parts[0] == "apps":
            app = self.apps.get(parts[1])
            return (None, 404, "HTTP 404") if app is None else ((None, *app) if isinstance(app, tuple) else (app, 200, None))
        if len(parts) == 3 and parts[0] == "orgs" and parts[2] == "installations":
            inst = self.org_installations.get(parts[1], (404, "HTTP 404"))
            return (None, *inst) if isinstance(inst, tuple) else ({"installations": inst}, 200, None)
        if len(parts) < 3 or parts[0] != "repos" or (slug := f"{parts[1]}/{parts[2]}") not in self.repos:
            return None, 404, "HTTP 404"
        repo, tail = self.repos[slug], "/".join(parts[3:])
        if tail == "":
            return {"default_branch": repo["default_branch"], "owner": {"login": slug.split("/", 1)[0], "type": repo["owner_type"]}, "clone_url": repo["clone_url"], "fork": repo["fork"], "forks_count": repo["forks_count"], "parent": repo["parent"]}, 200, None
        if tail.startswith("contents/"):
            fpath = tail[len("contents/"):]
            if fpath == ".github/workflows":
                return (wfs, 200, None) if (wfs := [{"type": "file", "path": p} for p in sorted(repo["files"]) if p.startswith(".github/workflows/")]) else (None, 404, "HTTP 404")
            if (slug, fpath) in self.file_errors: return None, *self.file_errors[(slug, fpath)]  # noqa: E701
            if fpath in repo["files"]:
                val = repo["files"][fpath]
                return (val if isinstance(val, dict) else _b64(val)), 200, None
            return None, 404, "HTTP 404"
        if tail in {"actions/secrets", "actions/organization-secrets"}:
            sec = repo["secrets"] if tail == "actions/secrets" else repo["org_secrets"]
            if isinstance(sec, tuple): return None, *sec  # noqa: E701
            qs = url_parse.parse_qs(endpoint.split("?", 1)[1] if "?" in endpoint else "")
            page, per_page = int(qs.get("page", ["1"])[0]), int(qs.get("per_page", ["100"])[0])
            start = (page - 1) * per_page
            return {"secrets": [{"name": n} for n in sec[start : start + per_page]]}, 200, None
        if tail.startswith("git/ref/heads/"):
            bname = url_parse.unquote(tail[len("git/ref/heads/"):])
            br = next((b for b in repo["branches"] if b.get("name") == bname), None)
            return ({"object": {"sha": br["commit"]["sha"]}}, 200, None) if br else (None, 404, "HTTP 404")
        if tail.startswith("git/commits/") and method == "GET":
            return {"sha": tail[len("git/commits/"):], "tree": {"sha": "2" * 40}}, 200, None
        if tail.startswith("git/trees/") and method == "GET":
            req_sha = tail[len("git/trees/"):]
            trees: dict[str, list[dict[str, str]]] = {"2" * 40: []}
            dir_shas: dict[str, str] = {"": "2" * 40}
            for fpath, fval in sorted(repo["files"].items()):
                parts_f = fpath.split("/")
                for idx in range(len(parts_f) - 1):
                    par, cur = "/".join(parts_f[:idx]), "/".join(parts_f[: idx + 1])
                    if cur not in dir_shas:
                        dsha = hashlib.sha1(cur.encode()).hexdigest()
                        dir_shas[cur] = dsha
                        trees.setdefault(dsha, [])
                        is_sym_d = cur in repo.get("symlink_dirs", ())
                        trees[dir_shas[par]].append({"path": parts_f[idx], "mode": "120000" if is_sym_d else "040000", "type": "blob" if is_sym_d else "tree", "sha": dsha})
                par = "/".join(parts_f[:-1])
                fmode = fval.get("mode", "120000" if fval.get("type") == "symlink" else "100644") if isinstance(fval, dict) else "100644"
                trees[dir_shas[par]].append({"path": parts_f[-1], "mode": fmode, "type": "blob", "sha": "5" * 40})
            return ({"sha": req_sha, "tree": trees[req_sha], "truncated": False}, 200, None) if req_sha in trees else (None, 404, "HTTP 404")
        if tail == "git/trees" and method == "POST":
            return (None, *self.tree_errors[slug]) if slug in self.tree_errors else ({"sha": "3" * 40}, 201, None)
        if tail == "git/commits" and method == "POST":
            return {"sha": "4" * 40}, 201, None
        if tail == "git/refs" and method == "POST":
            return (None, *self.create_ref_errors[slug]) if slug in self.create_ref_errors else ({"ref": (body or {}).get("ref")}, 201, None)
        if tail == "pulls" and method == "POST":
            return {"number": 42, "html_url": f"https://github.com/{slug}/pull/42"}, 201, None
        if tail.startswith("issues/") and tail.endswith("/labels") and method == "POST":
            return (None, *self.label_errors[slug]) if slug in self.label_errors else ([], 200, None)
        if tail == "actions/variables":
            return ({"variables": [{"name": f"V{i}", "value": "x"} for i in range(100)]} if slug in self.vars_truncated else {"variables": [{"name": k, "value": v} for k, v in repo["variables"].items()]}), 200, None
        if tail.startswith("rules/branches/"):
            rs = repo["rules"]
            return (None, *rs) if isinstance(rs, tuple) else (rs, 200, None)
        if tail == "branches" or tail.startswith("branches/"):
            if tail.endswith("/protection"):
                prot = repo["protection"]
                return (None, *prot) if isinstance(prot, tuple) else (prot, 200, None)
            return (repo["branches"], 200, None) if tail == "branches" else ((m, 200, None) if (m := next((b for b in repo["branches"] if b.get("name") == url_parse.unquote(tail[len("branches/"):])), None)) else (None, 404, "HTTP 404"))
        if tail == "pulls":
            query = endpoint.split("?", 1)[1] if "?" in endpoint else ""
            qs = url_parse.parse_qs(query)
            if qs.get("state", ["open"])[0] == "open":
                if "head" in qs or "base" in qs:
                    return self.live_open_prs.get((slug, query), []), 200, None
                return ([{"number": i, "head": {"ref": f"pr-{i}"}, "base": {"ref": "main"}} for i in range(100)] if slug in self.open_prs_truncated else repo["open_prs"]), 200, None
            if isinstance(repo["closed_prs"], tuple):
                return None, *repo["closed_prs"]
            prs = list(repo["closed_prs"])
            if "head" in qs:
                head_filter = qs["head"][0]
                if ":" in head_filter:
                    h_owner, h_ref = head_filter.split(":", 1)
                    prs = [p for p in prs if isinstance(p, dict) and isinstance(hd := p.get("head"), dict) and hd.get("ref") == h_ref and (str(hd["repo"].get("full_name") or "").split("/", 1)[0].lower() == h_owner.lower() if isinstance(hd.get("repo"), dict) else slug.split("/", 1)[0].lower() == h_owner.lower())]
                else:
                    prs = [p for p in prs if isinstance(p, dict) and isinstance(hd := p.get("head"), dict) and hd.get("ref") == head_filter]
            if "base" in qs:
                base_filter = qs["base"][0]
                prs = [p for p in prs if isinstance(p, dict) and isinstance(bs := p.get("base"), dict) and bs.get("ref") == base_filter]
            page, per_page = int(qs.get("page", ["1"])[0]), int(qs.get("per_page", ["100"])[0])
            start = (page - 1) * per_page
            return prs[start : start + per_page], 200, None
        if tail.startswith("compare/"):
            val = repo["compares"].get(tail[len("compare/"):], {"status": "ahead", "ahead_by": 1, "behind_by": 0})
            return (None, *val) if isinstance(val, tuple) else (val, 200, None)
        return None, 404, "HTTP 404"

class DoctorFleetTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp_home = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_home.cleanup)
        for p in (
            patch.object(Path, "home", return_value=Path(tmp_home.name)),
            patch.dict(os.environ, {k: "" for k in ("CODE_MOWER_CONFIG_DIR", "XDG_CONFIG_HOME", "CODE_MOWER_FLEET_WORKER_HOST", "CODE_MOWER_FLEET_RUNNERS_HOST")}),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_clean_fleet_all_pass_and_json_shape(self) -> None:
        env = FakeFleetEnv()
        thin_wf = f"jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@{SHA_LATEST} # v1.14.0 release pin\n    with:\n      runtime_ref: \"v1.14.0\"\n  other:\n    uses: other/repo/.github/workflows/ci.yml@v1\n    with:\n      runtime_ref: \"main\" # v1.11.0\n  doc:\n    steps:\n      - run: |\n          echo \"CODE_MOWER_STANDALONE_REF=v1.0.0\"\n          echo \"CODE_MOWER_STANDALONE_REPO_URL=https://evil.example/repo.git\"\n"
        env.add_repo("owner/repo-a", owner_type="Organization", files={".github/workflows/code-mower.yml": thin_wf, ".github/workflows/other.yml": "  runtime_ref: \"main\"\n", ".github/workflows/builder-lineage-producer.yml": "jobs:\n  attribute:\n    steps:\n      - name: Install released Code Mower\n        run: python -m pip install 'code-mower==1.4.1'\n      - run: installed_record(os.environ)\n"}, variables={"CODE_MOWER_DECISION_AUTHORITIES": "alice, bob", "CODE_MOWER_OWNER_LOGIN": "alice"})
        env.add_repo("owner/web-repo", owner_type="Organization", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.14.0\n", "package.json": json.dumps({"codemower": {"publicClient": {"version": "1.14.0"}}}), "src/data/release-facts.json": json.dumps({"latestVersion": "1.14.0"})}, variables={"CODE_MOWER_DECISION_AUTHORITIES": "bob,alice", "CODE_MOWER_OWNER_LOGIN": "ALICE"})
        env.org_installations["owner"] = [{"id": 1, "app_id": 99001, "app_slug": "code-mower-gate", "repository_selection": "all", "permissions": {"issues": "write", "statuses": "write", "pull_requests": "write", "checks": "read", "metadata": "read"}}]
        rep = doctor_fleet.run_fleet_doctor(fleet_repos=["owner/repo-a,OWNER/REPO-A,owner/web-repo"], runners_host="runner.example.internal", cloud_gate_url="https://gate.example.com", gh_api=env.gh_api, prune_branch_fn=env.prune_branch, pypi_fetcher=lambda _t: "1.14.0", rules_check_fn=_OK_RULES, runner_status_fn=lambda h, _v, _t: {"ok": True, "healthy": False, "host": h, "venv_version": "1.14.0", "runner_count": 2, "issues": ["runner venv version (1.14.0) differs from CLI version (1.13.0)"]}, http_probe=lambda _u, _t: (200, json.dumps({"schema": "code_mower.githubAppHealth.v1", "status": "ok"}), None), env={})
        self.assertEqual((rep.status, rep.failures, rep.warnings, rep.repos), (STATUS_PASS, 0, 0, ("owner/repo-a", "owner/web-repo")))
        cm = _cmap(rep)
        for name in ("fleet.repo.owner/repo-a.version_pin", "fleet.repo.owner/web-repo.web_metadata", "fleet.vars.CODE_MOWER_DECISION_AUTHORITIES", "fleet.vars.CODE_MOWER_OWNER_LOGIN", "fleet.vars.retired", "fleet.agent_rules", "fleet.runners", "fleet.cloud_gate.livez", "fleet.cloud_gate.readyz"):
            self.assertEqual(cm[name].status, STATUS_PASS, name)
        self.assertIn("PASS fleet.cloud_gate.readyz", doctor_fleet.render_fleet_text(rep))

    def test_pin_pip_malformed_pkg_missing_sha_and_truncated_vars(self) -> None:
        env = FakeFleetEnv()
        env.add_repo("owner/repo-a", files={".github/workflows/custom-caller.yml": f"jobs:\n  yes:\n    uses: CodeMower-AI/Code-Mower/.github/workflows/code-mower-gate-reusable.yml@{SHA_LATEST} # v1.14.0\n    with:\n      runtime_ref: {SHA_LATEST} # v1.13.0\n  other:\n    uses: other/repo/.github/workflows/ci.yml@v1\n    with:\n      runtime_ref: v1.14.0 # v1.11.0\n", "package.json": json.dumps({"codemower": {"publicClient": {"version": "token:s3cr3t_web"}}})}, variables={"CODE_MOWER_DECISION_AUTHORITIES": "alice", "CODE_MOWER_OWNER_LOGIN": "alice", "CODE_MOWER_CANDIDATE_RUN_ID": "999"})
        env.add_repo("owner/repo-b", files={".github/workflows/bad.yml": ": [unclosed\n", ".github/workflows/missing-rr.yml": f"jobs:\n  g:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@{SHA_LATEST}\n", "tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_COMMAND=\"/usr/local/bin/my code-mower\"\nCODE_MOWER_STANDALONE_REPO_URL=https://user:s3cr3t@other.example/fork.git\nCODE_MOWER_STANDALONE_REF=1234_s3cr3t_pin\n", "package.json": json.dumps({"codemower": {}})})
        env.vars_truncated.add("owner/repo-b")
        rep_err = doctor_fleet.run_fleet_doctor(fleet_repos=["owner/repo-a", "owner/repo-b"], gh_api=env.gh_api, prune_branch_fn=env.prune_branch, pypi_fetcher=lambda _t: "1.14.0", rules_check_fn=lambda: ({"drifted_count": 0, "results": [{"tool": "claude", "kind": "local", "status": "skipped"}, {"tool": "devin", "kind": "hosted", "status": "unchanged"}]}, 0), env={})
        cm = _cmap(rep_err)
        self.assertEqual((cm["fleet.repo.owner/repo-a.version_pin"].status, cm["fleet.repo.owner/repo-a.web_metadata"].status, cm["fleet.repo.owner/repo-b.version_pin"].status, cm["fleet.repo.owner/repo-b.web_metadata"].status, cm["fleet.vars.fetch"].status, cm["fleet.vars.retired"].status, cm["fleet.agent_rules"].status), (STATUS_FAIL, STATUS_FAIL, STATUS_FAIL, STATUS_FAIL, STATUS_FAIL, STATUS_FAIL, STATUS_WARN))
        self.assertTrue("# v1.13.0" in cm["fleet.repo.owner/repo-a.version_pin"].message and "s3cr3t" not in json.dumps(rep_err.as_dict()) and "missing required runtime_ref" in cm["fleet.repo.owner/repo-b.version_pin"].message and "unpinned standalone command/path override" in cm["fleet.repo.owner/repo-b.version_pin"].message)
        env_nosha = FakeFleetEnv(latest_sha=None)
        env_nosha.add_repo("owner/repo-c", files={".github/workflows/code-mower.yml": f"  uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@{SHA_OLD} # v1.14.0\n", "package.json": f'{{"x": {"9" * 4500}}}'})
        cm_ns = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=["owner/repo-c"], gh_api=env_nosha.gh_api, pypi_fetcher=lambda _t: "1.14.0", rules_check_fn=_OK_RULES, env={}))
        self.assertEqual((cm_ns["fleet.release_target"].status, cm_ns["fleet.repo.owner/repo-c.version_pin"].status, cm_ns["fleet.repo.owner/repo-c.web_metadata"].status), (STATUS_WARN, STATUS_WARN, STATUS_FAIL))

    def test_orphan_branch_ancestor_only_prune_squash_report_and_fork_refusal(self) -> None:
        env = FakeFleetEnv()
        env.add_repo(
            "owner/repo-a", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.14.0\n"}, variables={"CODE_MOWER_DECISION_AUTHORITIES": "alice", "CODE_MOWER_OWNER_LOGIN": "alice"},
            branches=[{"name": "main", "protected": True, "commit": {"sha": "1" * 40}}, {"name": "staging", "protected": False, "commit": {"sha": "2" * 40}}, {"name": "feat/squash", "protected": False, "commit": {"sha": "3" * 40}}, {"name": "feat/merged-anc", "protected": False, "commit": {"sha": "4" * 40}}, {"name": "feat/live-pr", "protected": False, "commit": {"sha": "7" * 40}}],
            closed_prs=[{"number": 10, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": SHA_MERGE, "base": {"ref": "main"}, "head": {"ref": "feat/squash", "sha": "3" * 40, "repo": {"full_name": "owner/repo-a"}}}, {"number": 11, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "4" * 40, "base": {"ref": "main"}, "head": {"ref": "feat/merged-anc", "sha": "4" * 40, "repo": {"full_name": "owner/repo-a"}}}, {"number": 12, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "7" * 40, "base": {"ref": "main"}, "head": {"ref": "feat/live-pr", "sha": "7" * 40, "repo": {"full_name": "owner/repo-a"}}}],
            compares={f"main...{'2' * 40}": {"status": "behind", "ahead_by": 0}, f"main...{SHA_MERGE}": {"status": "behind", "ahead_by": 0}, f"main...{'4' * 40}": {"status": "identical", "ahead_by": 0}, f"{'1' * 40}...{'4' * 40}": {"status": "identical", "ahead_by": 0}, f"main...{'7' * 40}": {"status": "behind", "ahead_by": 0}, f"{'1' * 40}...{'7' * 40}": {"status": "behind", "ahead_by": 0}},
        )
        env.add_repo("owner/fork-a", parent="upstream/repo-a", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.14.0\n"}, branches=[{"name": "main", "protected": True, "commit": {"sha": "1" * 40}}, {"name": "feat/fork-br", "protected": False, "commit": {"sha": "8" * 40}}], closed_prs=[{"number": 1, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "8" * 40, "base": {"ref": "main"}, "head": {"ref": "feat/fork-br", "sha": "8" * 40, "repo": {"full_name": "owner/fork-a"}}}], compares={f"main...{'8' * 40}": {"status": "behind", "ahead_by": 0}})
        env.add_repo("owner/parent-a", forks_count=2, files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.14.0\n"}, branches=[{"name": "main", "protected": True, "commit": {"sha": "1" * 40}}, {"name": "feat/parent-br", "protected": False, "commit": {"sha": "9" * 40}}], closed_prs=[{"number": 2, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "9" * 40, "base": {"ref": "main"}, "head": {"ref": "feat/parent-br", "sha": "9" * 40, "repo": {"full_name": "owner/parent-a"}}}], compares={f"main...{'9' * 40}": {"status": "behind", "ahead_by": 0}})
        env.live_open_prs[("owner/repo-a", "state=open&head=owner%3Afeat%2Flive-pr&per_page=1")] = [{"number": 99}]
        cm = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=["owner/repo-a", "owner/fork-a", "owner/parent-a"], prune_merged_branches=True, gh_api=env.gh_api, prune_branch_fn=env.prune_branch, pypi_fetcher=lambda _t: "1.14.0", rules_check_fn=_OK_RULES, env={}))
        self.assertEqual((env.pruned, cm["fleet.repo.owner/repo-a.orphan_branches"].detail["squash_merged"], set(cm["fleet.repo.owner/repo-a.orphan_branches"].detail["prune_errors"]), set(cm["fleet.repo.owner/fork-a.orphan_branches"].detail["prune_errors"]), set(cm["fleet.repo.owner/parent-a.orphan_branches"].detail["prune_errors"])), ([("owner/repo-a", "feat/merged-anc", "4" * 40, "github.com")], ["feat/squash"], {"feat/live-pr"}, {"feat/fork-br"}, {"feat/parent-br"}))

    def test_offline_nan_creds_schema_empty_fleet_and_cli(self) -> None:
        env = FakeFleetEnv()
        with self.assertRaises(ValueError):
            doctor_fleet.run_fleet_doctor(timeout=float("nan"), offline=True, rules_check_fn=_OK_RULES, env={})
        off = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=["owner/repo-a"], offline=True, runners_host="runner.example.internal", cloud_gate_url="https://gate.example.com", gh_api=env.gh_api, rules_check_fn=_OK_RULES, env={}))
        self.assertEqual((env.calls, off["fleet.repos"].status, off["fleet.runners"].status, off["fleet.cloud_gate"].status), ([], STATUS_SKIP, STATUS_SKIP, STATUS_SKIP))
        cred = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=[], target_version="1.14.0", cloud_gate_url="https://user:s3cr3t@gate.example.com", gh_api=env.gh_api, rules_check_fn=_OK_RULES, env={}))["fleet.cloud_gate"]
        self.assertTrue(cred.status == STATUS_FAIL and "s3cr3t" not in cred.message)
        wrong_svc = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=[], target_version="1.14.0", cloud_gate_url="https://gate.example.com", gh_api=env.gh_api, rules_check_fn=_OK_RULES, http_probe=lambda _u, _t: (200, '{"status":"ok"}', None), env={}))
        self.assertEqual((wrong_svc["fleet.cloud_gate.livez"].status, wrong_svc["fleet.cloud_gate.readyz"].status), (STATUS_FAIL, STATUS_FAIL))
        self.assertIsNone(doctor_fleet._NoRedirect().redirect_request(None, None, 302, "", {}, "https://other.example"))
        broken_fp = type("_BrokenFp", (), {"read": lambda self, _n=-1: (_ for _ in ()).throw(TimeoutError("boom")), "close": lambda self: None})()
        opener = type("_Opener", (), {"open": lambda self, _r, timeout=1.0: (_ for _ in ()).throw(url_error.HTTPError("https://gate.example.com/readyz", 503, "err", {}, broken_fp))})()  # type: ignore[arg-type]
        with patch.object(doctor_fleet.url_request, "build_opener", return_value=opener):
            self.assertEqual(doctor_fleet._default_http_probe("https://gate.example.com/readyz", 1.0)[0], 503)
        with tempfile.TemporaryDirectory() as tmp:
            (cfg := Path(tmp) / "fleet.json").write_text('{"repos":["owner/repo-a"]}', encoding="utf-8")
            with patch.object(doctor_fleet, "detect_repo_slug", return_value="owner/cwd-repo"):
                rep = doctor_fleet.run_fleet_doctor(fleet_config=cfg, prune_merged_branches=True, target_version="1.14.0", gh_api=env.gh_api, prune_branch_fn=env.prune_branch, rules_check_fn=_OK_RULES, env={"CODE_MOWER_FLEET_REPOS": ""}, cwd=Path(tmp))
            self.assertEqual((rep.repos, env.pruned), ((), []))
        local_drift = doctor_fleet._check_runners("local", target_ver="1.14.0", timeout=2.0, offline=False, runner_status_fn=lambda h, _v, _t: {"ok": True, "host": h, "venv_version": "1.13.0"}, env={}, home=None)
        self.assertTrue(local_drift.status == STATUS_FAIL and local_drift.remediation and "--host local" not in local_drift.remediation)
        fake = doctor_fleet.FleetReport("1.14.0", SHA_LATEST, ("owner/repo-a",), (doctor_fleet.DoctorCheck("fleet.repos", STATUS_WARN, "warn"),), 12)
        with patch.object(doctor_fleet, "run_fleet_doctor", return_value=fake), redirect_stdout(buf := io.StringIO()):
            self.assertEqual((doctor.main(["--fleet", "--json"]), doctor.main(["--fleet", "--strict", "--json"])), (0, 1))
        self.assertIn('"mode": "doctor-fleet"', buf.getvalue())

    def test_default_gh_api_subprocess_timeout(self) -> None:
        self.assertEqual((doctor_fleet.DEFAULT_TIMEOUT, doctor_fleet.MAX_TIMEOUT), (15.0, 60.0))
        with patch.object(doctor_fleet.shutil, "which", return_value="gh"), patch.object(doctor_fleet.subprocess, "run") as run:
            run.return_value = Mock(returncode=0, stdout="{}")
            doctor_fleet._default_gh_api("repos/owner/repo")
            doctor_fleet._default_gh_api("repos/owner/repo", timeout=7.5)
            self.assertEqual([call.kwargs["timeout"] for call in run.call_args_list], [15.0, 7.5])

    def test_fleet_timeout_reaches_closed_pr_pages_and_compares(self) -> None:
        env = FakeFleetEnv()
        head = {"ref": "topic", "sha": SHA_OLD, "repo": {"full_name": "owner/repo"}}
        merged = {"merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": SHA_MERGE, "base": {"ref": "main"}, "head": head}
        env.add_repo("owner/repo", branches=[{"name": "topic", "commit": {"sha": SHA_OLD}}], closed_prs=[{}] * 499 + [merged])
        for kwargs, expected in (({}, 15.0), ({"timeout": 7.5}, 7.5)):
            with self.subTest(timeout=expected), tempfile.TemporaryDirectory() as home:
                api = Mock(wraps=env.gh_api)
                doctor_fleet.run_fleet_doctor(
                    fleet_repos=["owner/repo"], target_version="1.14.0", gh_api=api,
                    rules_check_fn=_OK_RULES, env={}, home=Path(home), **kwargs,
                )
                endpoints = [call.args[0] for call in api.call_args_list]
                self.assertEqual(sum("/pulls?state=closed" in ep for ep in endpoints), 1)
                self.assertIn("repos/owner/repo/pulls?state=closed&head=owner%3Atopic&base=main&per_page=10", endpoints)
                self.assertIn(f"repos/owner/repo/compare/main...{SHA_OLD}", endpoints)
                self.assertIn(f"repos/owner/repo/compare/main...{SHA_MERGE}", endpoints)
                self.assertEqual({call.kwargs["timeout"] for call in api.call_args_list}, {expected})

    def test_fleet_timeout_cli_and_upgrade(self) -> None:
        env = FakeFleetEnv()
        env.add_repo("owner/repo")
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(doctor_fleet, "_load_fleet_config", return_value=({}, None)),
            patch.object(doctor_fleet.agent_sync_rules, "run_sync_rules", return_value=_OK_RULES()),
            patch.object(doctor_fleet, "_default_gh_api", wraps=env.gh_api) as api,
            redirect_stdout(io.StringIO()),
        ):
            doctor_fleet.run_fleet_upgrade(fleet_repos=["owner/repo"])
            self.assertEqual({call.kwargs["timeout"] for call in api.call_args_list}, {15.0})
            for flags, expected in (([], 15.0), (["--timeout", "7.5"], 7.5), (["--http-timeout", "60"], 60.0)):
                with self.subTest(flags=flags):
                    args = [*flags, "--fleet-repos", "owner/repo"]
                    api.reset_mock()
                    self.assertEqual(doctor_fleet.main([*args, "--target-version", "1.14.0"]), 0)
                    self.assertEqual({call.kwargs["timeout"] for call in api.call_args_list}, {expected})
                    api.reset_mock()
                    self.assertEqual(doctor_fleet.main_fleet(["upgrade", *args]), 0)
                    self.assertEqual({call.kwargs["timeout"] for call in api.call_args_list}, {expected})

    def test_fleet_timeout_bounds(self) -> None:
        for timeout in (0, -1, 61):
            with self.subTest(timeout=timeout), redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(ValueError, "--timeout"):
                    doctor_fleet.run_fleet_doctor(timeout=timeout, offline=True)
                self.assertNotEqual(doctor_fleet.main(["--timeout", str(timeout), "--offline", "--json"]), 0)

    def test_js_release_facts_and_bounded_closed_pr_orphan_scan(self) -> None:
        env = FakeFleetEnv(latest_ver="1.15.0")
        js_aligned = (
            "\ufeff// Generated by scripts/render-current-facts.mjs. Do not edit.\r\n"
            "\r\n"
            'export const CODE_MOWER_CLOUD_RELEASE = "v1.3.5";\r\n'
            "export const CODE_MOWER_SCHEMA_VERSION = 1;\r\n"
            '// export const CODE_MOWER_CLIENT_VERSION = "0.1.0";\r\n'
            "export const CODE_MOWER_CLIENT_VERSION = '1.15.0'\r\n"
            'export const CODE_MOWER_CLIENT_RELEASE_TAG = "v1.15.0" as const;\r\n'
            'export const CODE_MOWER_CLIENT_PACKAGE_SPEC = "code-mower==1.15.0";\r\n'
        )
        js_drifted = '// Generated\nexport const CODE_MOWER_CLIENT_VERSION = "1.14.0";\nexport const CODE_MOWER_CLIENT_PACKAGE_SPEC = "code-mower==1.14.0";\n'
        js_malformed_spec, js_unparsed = 'export const CODE_MOWER_CLIENT_VERSION = "1.15.0";\nexport const CODE_MOWER_CLIENT_PACKAGE_SPEC = "code-mower[a,,b]==1.15.0";\n', 'export const CODE_MOWER_CLIENT_VERSION = "1.15.0";\nexport const CODE_MOWER_CLIENT_RELEASE_TAG = `v1.14.0`;\n'
        for slug, js_txt in (("owner/web-js-ok", js_aligned), ("owner/web-js-drift", js_drifted), ("owner/web-js-badspec", js_malformed_spec), ("owner/web-js-unparsed", js_unparsed), ("owner/web-js-empty", 'export const OTHER = "1.0.0";\n')):
            env.add_repo(slug, files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.15.0\n", "package.json": json.dumps({"codemower": {"publicClient": {"version": "1.15.0"}}}), "src/lib/release-facts.generated.js": js_txt}, variables={"CODE_MOWER_DECISION_AUTHORITIES": "alice", "CODE_MOWER_OWNER_LOGIN": "alice"})
        page2_prs = [{"number": i, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "d" * 40, "base": {"ref": "main"}, "head": {"ref": f"old-{i}", "sha": "e" * 40, "repo": {"full_name": "owner/page2-repo"}}} for i in range(600)] + [{"number": 700, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "5" * 40, "base": {"ref": "main"}, "head": {"ref": "feat/page2-orphan", "sha": "5" * 40, "repo": {"full_name": "owner/page2-repo"}}}] + [{"number": 800 + i, "merged_at": None, "base": {"ref": "main"}, "head": {"ref": f"filler-{i}", "sha": "f" * 40, "repo": {"full_name": "owner/page2-repo"}}} for i in range(150)]
        env.add_repo("owner/page2-repo", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.15.0\n"}, branches=[{"name": "main", "protected": True, "commit": {"sha": "1" * 40}}, {"name": "feat/page2-orphan", "protected": False, "commit": {"sha": "5" * 40}}], closed_prs=page2_prs, compares={f"main...{'5' * 40}": {"status": "behind", "ahead_by": 0}}, variables={"CODE_MOWER_DECISION_AUTHORITIES": "alice", "CODE_MOWER_OWNER_LOGIN": "alice"})
        capped_branches = [{"name": "main", "protected": True, "commit": {"sha": "1" * 40}}, {"name": "feat/00-prunable", "protected": False, "commit": {"sha": "7" * 40}}] + [{"name": f"feat/{i + 1:02d}-extra", "protected": False, "commit": {"sha": "6" * 40}} for i in range(doctor_fleet.MAX_BRANCH_PR_LOOKUPS + 1)]
        capped_prs = [{"number": 1, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "7" * 40, "base": {"ref": "main"}, "head": {"ref": "feat/00-prunable", "sha": "7" * 40, "repo": {"full_name": "owner/capped-repo"}}}]
        env.add_repo("owner/capped-repo", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.15.0\n"}, branches=capped_branches, closed_prs=capped_prs, compares={f"main...{'7' * 40}": {"status": "behind", "ahead_by": 0}}, variables={"CODE_MOWER_DECISION_AUTHORITIES": "alice", "CODE_MOWER_OWNER_LOGIN": "alice"})
        cm = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=["owner/web-js-ok", "owner/web-js-drift", "owner/web-js-badspec", "owner/web-js-unparsed", "owner/web-js-empty", "owner/page2-repo", "owner/capped-repo"], gh_api=env.gh_api, prune_branch_fn=env.prune_branch, pypi_fetcher=lambda _t: "1.15.0", rules_check_fn=_OK_RULES, env={}))
        web_ok, web_drift, web_badspec, web_unparsed, web_empty = (cm[f"fleet.repo.owner/web-js-{k}.web_metadata"] for k in ("ok", "drift", "badspec", "unparsed", "empty"))
        self.assertEqual((web_ok.status, web_ok.detail["release_facts_found"], web_ok.detail["release_facts_path"], web_drift.status, web_badspec.status, web_unparsed.status, web_empty.status), (STATUS_PASS, True, "src/lib/release-facts.generated.js", STATUS_FAIL, STATUS_FAIL, STATUS_FAIL, STATUS_FAIL))
        self.assertTrue("CODE_MOWER_CLIENT_VERSION (1.14.0 != v1.15.0)" in web_drift.message and "CODE_MOWER_CLIENT_PACKAGE_SPEC (<redacted> != v1.15.0)" in web_badspec.message and "unparsed CODE_MOWER_CLIENT_RELEASE_TAG declaration" in web_unparsed.message and "missing version field" in web_empty.message)
        self.assertEqual([doctor_fleet._extract_release_fact_items("src/lib/release-facts.generated.js", s)[1] for s in ('// x\u2028export const CODE_MOWER_CLIENT_VERSION = "1.14.0";', '/* block */', 'export const A = "1"; export const CODE_MOWER_CLIENT_VERSION = "1.14.0";', 'export const CODE_MOWER_CLIENT_VERSION = 1;', 'export const CODE_MOWER_CLIENT_VERSION = "1.15.0";\nexport const CODE_MOWER_CLIENT_VERSION = "1.14.0";')], ["unsupported JS release-facts syntax", "unsupported JS release-facts syntax", "unparsed A declaration", "unparsed CODE_MOWER_CLIENT_VERSION declaration", "duplicate JS export: CODE_MOWER_CLIENT_VERSION"])
        self.assertFalse(any("owner/web-js-ok/pulls?state=closed" in ep for _, ep in env.calls))
        p2_chk, cap_chk = cm["fleet.repo.owner/page2-repo.orphan_branches"], cm["fleet.repo.owner/capped-repo.orphan_branches"]
        cap_note = f"closed PR lookup capped at {doctor_fleet.MAX_BRANCH_PR_LOOKUPS} branch(es); 2 candidate branch(es) skipped"
        self.assertEqual((p2_chk.status, p2_chk.detail["confirmed_merged"], p2_chk.detail["closed_pr_pages_scanned"], p2_chk.detail["closed_pr_history_truncated"], cap_chk.status, cap_chk.detail["closed_pr_pages_scanned"], cap_chk.detail["closed_prs_scanned"], cap_chk.detail["closed_pr_history_truncated"], cap_chk.detail["unconfirmed_branches"]), (STATUS_WARN, ["feat/page2-orphan"], 1, False, STATUS_WARN, doctor_fleet.MAX_BRANCH_PR_LOOKUPS, 1, True, doctor_fleet.MAX_BRANCH_PR_LOOKUPS + 1))
        prune_chk = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=["owner/capped-repo"], prune_merged_branches=True, gh_api=env.gh_api, prune_branch_fn=env.prune_branch, pypi_fetcher=lambda _t: "1.15.0", rules_check_fn=_OK_RULES, env={}))["fleet.repo.owner/capped-repo.orphan_branches"]
        self.assertTrue(cap_note in cap_chk.message and cap_note in prune_chk.message and (prune_chk.status, prune_chk.detail["pruned"]) == (STATUS_WARN, ["feat/00-prunable"]))

    def test_per_branch_closed_pr_lookup_cases(self) -> None:
        env = FakeFleetEnv(latest_ver="1.15.0")
        pin = {"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.15.0\n"}
        base_vars = {"CODE_MOWER_DECISION_AUTHORITIES": "alice", "CODE_MOWER_OWNER_LOGIN": "alice"}
        noise_prs = [{"number": i, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "d" * 40, "base": {"ref": "main"}, "head": {"ref": f"hist-{i}", "sha": "e" * 40, "repo": {"full_name": "owner/busy"}}} for i in range(600)]

        # 1. Zero candidate branches (default + protected + open-PR branch) makes zero closed-PR API calls.
        env.add_repo("owner/zero-cands", files=pin, variables=base_vars, branches=[{"name": "main", "protected": True, "commit": {"sha": "1" * 40}}, {"name": "release", "protected": True, "commit": {"sha": "2" * 40}}, {"name": "feat/open", "protected": False, "commit": {"sha": "3" * 40}}], open_prs=[{"number": 5, "head": {"ref": "feat/open"}, "base": {"ref": "main"}}])
        # 2. Active/WIP branch with 0 closed PRs on a busy (>500 PR) repo passes cleanly with zero truncation warning.
        env.add_repo("owner/busy-wip", files=pin, variables=base_vars, branches=[{"name": "main", "protected": True, "commit": {"sha": "1" * 40}}, {"name": "feat/wip", "protected": False, "commit": {"sha": "4" * 40}}], closed_prs=noise_prs)
        # 3. Special chars (feat/foo+bar, feat/a#1&b=c) are URL-encoded safely and matched even after 600+ newer PRs.
        special_prs = [
            *noise_prs,
            {"number": 604, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "5" * 40, "base": {"ref": "main"}, "head": {"ref": "feat/foo+bar", "sha": "5" * 40, "repo": {"full_name": "owner/special"}}},
            {"number": 605, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "6" * 40, "base": {"ref": "main"}, "head": {"ref": "feat/a#1&b=c", "sha": "6" * 40, "repo": {"full_name": "owner/special"}}},
        ]
        env.add_repo("owner/special", files=pin, variables=base_vars, branches=[{"name": "main", "protected": True, "commit": {"sha": "1" * 40}}, {"name": "feat/foo+bar", "protected": False, "commit": {"sha": "5" * 40}}, {"name": "feat/a#1&b=c", "protected": False, "commit": {"sha": "6" * 40}}], closed_prs=special_prs, compares={f"main...{'5' * 40}": {"status": "behind", "ahead_by": 0}, f"main...{'6' * 40}": {"status": "behind", "ahead_by": 0}})
        # 4. Excess candidates beyond MAX_BRANCH_PR_LOOKUPS fail closed: skipped branches are never queried or pruned even if merged.
        excess_branches = [{"name": "main", "protected": True, "commit": {"sha": "1" * 40}}] + [{"name": f"b/{i:02d}", "protected": False, "commit": {"sha": "7" * 40}} for i in range(doctor_fleet.MAX_BRANCH_PR_LOOKUPS)] + [{"name": "zz/skipped-merged", "protected": False, "commit": {"sha": "8" * 40}}]
        excess_prs = [{"number": 900, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "8" * 40, "base": {"ref": "main"}, "head": {"ref": "zz/skipped-merged", "sha": "8" * 40, "repo": {"full_name": "owner/excess"}}}]
        env.add_repo("owner/excess", files=pin, variables=base_vars, branches=excess_branches, closed_prs=excess_prs, compares={f"main...{'8' * 40}": {"status": "behind", "ahead_by": 0}})
        # 5. Per-branch 10-PR history cap fails closed when unmatched, but stays clean when matched.
        reused_prs = [{"number": i, "merged_at": None, "base": {"ref": "main"}, "head": {"ref": "feat/reused", "sha": "9" * 40, "repo": {"full_name": "owner/per-br-cap"}}} for i in range(doctor_fleet.CLOSED_PR_LOOKUP_PER_PAGE)]
        env.add_repo("owner/per-br-cap", files=pin, variables=base_vars, branches=[{"name": "main", "protected": True, "commit": {"sha": "1" * 40}}, {"name": "feat/reused", "protected": False, "commit": {"sha": "9" * 40}}], closed_prs=reused_prs)
        # 6. API error fails closed (STATUS_FAIL).
        env.add_repo("owner/api-err", files=pin, variables=base_vars, branches=[{"name": "main", "protected": True, "commit": {"sha": "1" * 40}}, {"name": "feat/err", "protected": False, "commit": {"sha": "a" * 40}}], closed_prs=(500, "HTTP 500"))

        cm = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=["owner/zero-cands", "owner/busy-wip", "owner/special", "owner/excess", "owner/per-br-cap", "owner/api-err"], prune_merged_branches=True, gh_api=env.gh_api, prune_branch_fn=env.prune_branch, pypi_fetcher=lambda _t: "1.15.0", rules_check_fn=_OK_RULES, env={}))
        self.assertFalse(any("owner/zero-cands/pulls?state=closed" in ep for _, ep in env.calls))
        self.assertEqual((cm["fleet.repo.owner/zero-cands.orphan_branches"].status, cm["fleet.repo.owner/zero-cands.orphan_branches"].detail["closed_pr_pages_scanned"]), (STATUS_PASS, 0))
        wip_chk = cm["fleet.repo.owner/busy-wip.orphan_branches"]
        self.assertEqual((wip_chk.status, wip_chk.detail["closed_pr_pages_scanned"], wip_chk.detail["closed_pr_history_truncated"], wip_chk.detail["incomplete"]), (STATUS_PASS, 1, False, []))
        spec_chk = cm["fleet.repo.owner/special.orphan_branches"]
        self.assertEqual((spec_chk.status, sorted(spec_chk.detail["confirmed_merged"]), spec_chk.detail["closed_pr_history_truncated"], spec_chk.detail["incomplete"]), (STATUS_PASS, ["feat/a#1&b=c", "feat/foo+bar"], False, []))
        self.assertIn(("GET", "repos/owner/special/pulls?state=closed&head=owner%3Afeat%2Ffoo%2Bbar&base=main&per_page=10"), env.calls)
        self.assertIn(("GET", "repos/owner/special/pulls?state=closed&head=owner%3Afeat%2Fa%231%26b%3Dc&base=main&per_page=10"), env.calls)
        exc_chk = cm["fleet.repo.owner/excess.orphan_branches"]
        self.assertEqual((exc_chk.status, exc_chk.detail["confirmed_merged"], exc_chk.detail["pruned"], exc_chk.detail["closed_pr_pages_scanned"], exc_chk.detail["closed_pr_history_truncated"]), (STATUS_WARN, [], [], doctor_fleet.MAX_BRANCH_PR_LOOKUPS, True))
        self.assertIn(f"closed PR lookup capped at {doctor_fleet.MAX_BRANCH_PR_LOOKUPS} branch(es); 1 candidate branch(es) skipped", exc_chk.detail["incomplete"])
        self.assertFalse(any("zz%2Fskipped-merged" in ep for _, ep in env.calls))
        pbr_chk = cm["fleet.repo.owner/per-br-cap.orphan_branches"]
        self.assertEqual((pbr_chk.status, pbr_chk.detail["closed_pr_history_truncated"]), (STATUS_WARN, True))
        self.assertIn(f"closed PR lookup capped at {doctor_fleet.CLOSED_PR_LOOKUP_PER_PAGE} PR(s) per branch; 1 candidate branch(es) unmatched", pbr_chk.detail["incomplete"])
        err_chk = cm["fleet.repo.owner/api-err.orphan_branches"]
        self.assertEqual((err_chk.status, err_chk.detail["pruned"]), (STATUS_FAIL, []))
        self.assertIn("closed PR lookup failed (HTTP 500)", err_chk.detail["incomplete"])

        # 7. Strict PR validation directly rejects unmerged, fork-repo, wrong-base, wrong-ref, wrong-sha, and bad-merge-sha PRs.
        invalid_prs = [
            {"number": 1, "merged_at": None, "merge_commit_sha": "5" * 40, "base": {"ref": "main"}, "head": {"ref": "feat/x", "sha": "5" * 40, "repo": {"full_name": "owner/repo"}}},
            {"number": 2, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "5" * 40, "base": {"ref": "main"}, "head": {"ref": "feat/x", "sha": "5" * 40, "repo": {"full_name": "fork/repo"}}},
            {"number": 3, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "5" * 40, "base": {"ref": "develop"}, "head": {"ref": "feat/x", "sha": "5" * 40, "repo": {"full_name": "owner/repo"}}},
            {"number": 4, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "5" * 40, "base": {"ref": "main"}, "head": {"ref": "feat/other", "sha": "5" * 40, "repo": {"full_name": "owner/repo"}}},
            {"number": 5, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "5" * 40, "base": {"ref": "main"}, "head": {"ref": "feat/x", "sha": "6" * 40, "repo": {"full_name": "owner/repo"}}},
            {"number": 6, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "not-a-sha", "base": {"ref": "main"}, "head": {"ref": "feat/x", "sha": "5" * 40, "repo": {"full_name": "owner/repo"}}},
        ]
        self.assertEqual(
            doctor_fleet._scan_closed_prs_for_branches(lambda *_a, **_kw: (invalid_prs, 200, None), "owner/repo", "main", [("feat/x", "5" * 40)], timeout=5.0),
            ({}, len(invalid_prs), 1, 0, 0, None),
        )

        # 8. Partial API failure refuses to prune ANY branch and preserves already-known truncation flags.
        env2 = FakeFleetEnv(latest_ver="1.15.0")
        part_branches = [{"name": "main", "protected": True, "commit": {"sha": "1" * 40}}, {"name": "a/ok", "protected": False, "commit": {"sha": "5" * 40}}, {"name": "b/cap", "protected": False, "commit": {"sha": "9" * 40}}, {"name": "c/boom", "protected": False, "commit": {"sha": "6" * 40}}] + [{"name": f"d/{i:02d}", "protected": False, "commit": {"sha": "7" * 40}} for i in range(doctor_fleet.MAX_BRANCH_PR_LOOKUPS)]
        part_prs = [{"number": 1, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "5" * 40, "base": {"ref": "main"}, "head": {"ref": "a/ok", "sha": "5" * 40, "repo": {"full_name": "owner/partial-err"}}}] + [{"number": 10 + i, "merged_at": None, "base": {"ref": "main"}, "head": {"ref": "b/cap", "sha": "9" * 40, "repo": {"full_name": "owner/partial-err"}}} for i in range(doctor_fleet.CLOSED_PR_LOOKUP_PER_PAGE)]
        env2.add_repo("owner/partial-err", files=pin, variables=base_vars, branches=part_branches, closed_prs=part_prs, compares={f"main...{'5' * 40}": {"status": "behind", "ahead_by": 0}})
        def _fail_third_branch(ep: str, **kw):
            if "head=owner%3Ac%2Fboom" in ep:
                return None, 500, "HTTP 500"
            return env2.gh_api(ep, **kw)
        part_chk = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=["owner/partial-err"], prune_merged_branches=True, gh_api=_fail_third_branch, prune_branch_fn=env2.prune_branch, pypi_fetcher=lambda _t: "1.15.0", rules_check_fn=_OK_RULES, env={}))["fleet.repo.owner/partial-err.orphan_branches"]
        self.assertEqual((part_chk.status, env2.pruned, part_chk.detail["closed_pr_history_truncated"]), (STATUS_FAIL, [], True))
        self.assertIn("refusing to prune branches because closed PR lookup failed (HTTP 500)", part_chk.message)
        self.assertIn(f"closed PR lookup capped at {doctor_fleet.MAX_BRANCH_PR_LOOKUPS} branch(es); 3 candidate branch(es) skipped", part_chk.detail["incomplete"])
        self.assertIn(f"closed PR lookup capped at {doctor_fleet.CLOSED_PR_LOOKUP_PER_PAGE} PR(s) per branch; 1 candidate branch(es) unmatched", part_chk.detail["incomplete"])

    def test_fleet_branch_protection_visibility(self) -> None:
        env = FakeFleetEnv()
        pin = {"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.14.0\n"}
        env.add_repo("owner/unprotected", files=pin, protection=(404, "HTTP 404"))
        env.add_repo("owner/force-push", files=pin, protection={"allow_force_pushes": {"enabled": True}, "allow_deletions": {"enabled": False}})
        env.add_repo("owner/deadlock", files=pin, protection={"allow_force_pushes": {"enabled": True}, "required_status_checks": {"strict": False, "checks": [{"context": "code-mower/gate", "app_id": 15368}]}}, rules=(403, "HTTP 403"))
        env.add_repo("owner/unreadable", files=pin, protection=(403, "HTTP 403"))
        env.add_repo("owner/healthy", files=pin, protection={"allow_force_pushes": {"enabled": False}, "required_status_checks": {"strict": False, "checks": [{"context": "ci", "app_id": 15368}, {"context": "code-mower/gate", "app_id": None}]}})
        env.add_repo("owner/ruleset-ok", files=pin, protection=(404, "HTTP 404"), rules=[{"type": "non_fast_forward"}])
        env.add_repo("owner/both-deadlock", files=pin, protection=(403, "HTTP 403"), rules=[{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "code-mower/gate", "integration_id": 15368}]}}])
        cm = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=["owner/unprotected", "owner/force-push", "owner/deadlock", "owner/unreadable", "owner/healthy", "owner/ruleset-ok", "owner/both-deadlock"], gh_api=env.gh_api, pypi_fetcher=lambda _t: "1.14.0", rules_check_fn=_OK_RULES, env={}))
        self.assertEqual((cm["fleet.repo.owner/unprotected.branch_protection"].status, cm["fleet.repo.owner/unprotected.branch_protection"].detail["protected"], cm["fleet.repo.owner/force-push.branch_protection"].status, cm["fleet.repo.owner/force-push.branch_protection"].detail["allow_force_pushes"], cm["fleet.repo.owner/deadlock.branch_protection"].status, cm["fleet.repo.owner/deadlock.branch_protection"].detail["gate_app_id_15368_deadlock"], cm["fleet.repo.owner/unreadable.branch_protection"].status, cm["fleet.repo.owner/healthy.branch_protection"].status, cm["fleet.repo.owner/ruleset-ok.branch_protection"].status, cm["fleet.repo.owner/both-deadlock.branch_protection"].status, cm["fleet.repo.owner/both-deadlock.branch_protection"].detail["gate_app_id_15368_deadlock"]), (STATUS_FAIL, False, STATUS_FAIL, True, STATUS_FAIL, True, STATUS_WARN, STATUS_PASS, STATUS_PASS, STATUS_FAIL, True))
        self.assertTrue("--fix-branch-protection --dry-run" in str(cm["fleet.repo.owner/unprotected.branch_protection"].remediation) and "Manually disable `allow_force_pushes`" in str(cm["fleet.repo.owner/force-push.branch_protection"].remediation) and "--fix-branch-protection" in str(cm["fleet.repo.owner/deadlock.branch_protection"].remediation))

    def test_fleet_credential_readiness_matrix(self) -> None:
        env = FakeFleetEnv()
        wf = {".github/workflows/code-mower.yml": f"jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@{SHA_LATEST}\n    with:\n      runtime_ref: \"v1.14.0\"\n"}
        wf_legacy_lbl = {**wf, ".github/workflows/code-mower-agent-pr-labeler.yaml": "jobs:\n  label:\n    steps:\n      - env:\n          GH_TOKEN: ${{ secrets.DISPATCH_TOKEN }} # ${{ secrets.CODE_MOWER_APP_ID }} ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n"}
        env.add_repo("owner/app-only", files=wf, secrets=[f"EXTRA_{i}" for i in range(105)] + ["CODE_MOWER_APP_ID", "CODE_MOWER_APP_PRIVATE_KEY"])
        env.add_repo("owner/org-app", files=wf, secrets=[], org_secrets=["CODE_MOWER_APP_ID", "CODE_MOWER_APP_PRIVATE_KEY"])
        env.add_repo("owner/pat-only", files=wf, secrets=["DISPATCH_TOKEN", "UNRELATED_SECRET"])
        env.add_repo("owner/both", files=wf, secrets=["CODE_MOWER_APP_ID", "CODE_MOWER_APP_PRIVATE_KEY", "DISPATCH_TOKEN"])
        env.add_repo("owner/partial-id", files=wf, secrets=["CODE_MOWER_APP_ID"])
        env.add_repo("owner/partial-key-pat", files=wf, secrets=["CODE_MOWER_APP_PRIVATE_KEY", "DISPATCH_TOKEN"])
        env.add_repo("owner/neither", files=wf, secrets=["OTHER_SECRET"])
        env.add_repo("owner/forbidden", files=wf, secrets=(403, "HTTP 403"))
        env.add_repo("owner/org-forbidden", files=wf, secrets=[], org_secrets=(403, "HTTP 403"))
        env.add_repo("owner/truncated", files=wf, secrets=[f"S{i}" for i in range(doctor_fleet.MAX_API_PAGES * 100)])
        env.add_repo("owner/no-cm-wf", files={".github/workflows/code-mower-ci.yml": "jobs:\n  t:\n    runs-on: ubuntu-latest\n"}, secrets=[])
        env.add_repo("owner/custom-wf", files={".github/workflows/custom-gate.yml": wf[".github/workflows/code-mower.yml"]}, secrets=[])
        env.add_repo("owner/legacy-lbl-app", files=wf_legacy_lbl, secrets=["CODE_MOWER_APP_ID", "CODE_MOWER_APP_PRIVATE_KEY"])
        rep = doctor_fleet.run_fleet_doctor(fleet_repos=["owner/app-only", "owner/org-app", "owner/pat-only", "owner/both", "owner/partial-id", "owner/partial-key-pat", "owner/neither", "owner/forbidden", "owner/org-forbidden", "owner/truncated", "owner/no-cm-wf", "owner/custom-wf", "owner/legacy-lbl-app"], gh_api=env.gh_api, pypi_fetcher=lambda _t: "1.14.0", rules_check_fn=_OK_RULES, env={})
        cm = _cmap(rep)
        expected = {"owner/app-only": (STATUS_PASS, "github_app"), "owner/org-app": (STATUS_PASS, "github_app"), "owner/pat-only": (STATUS_PASS, "dispatch_token_pat"), "owner/both": (STATUS_PASS, "both"), "owner/partial-id": (STATUS_FAIL, "partial_github_app"), "owner/partial-key-pat": (STATUS_FAIL, "partial_github_app"), "owner/neither": (STATUS_FAIL, "none"), "owner/forbidden": (STATUS_WARN, "unreadable"), "owner/org-forbidden": (STATUS_WARN, "unreadable"), "owner/truncated": (STATUS_WARN, "truncated"), "owner/no-cm-wf": (STATUS_SKIP, "not_applicable"), "owner/custom-wf": (STATUS_FAIL, "none"), "owner/legacy-lbl-app": (STATUS_FAIL, "incompatible_legacy_labeler")}
        for slug, (st, mode) in expected.items():
            self.assertEqual((cm[f"fleet.credentials.{slug}"].status, cm[f"fleet.credentials.{slug}"].detail["mode"]), (st, mode), slug)
        raw_json = json.dumps(rep.as_dict())
        self.assertTrue("UNRELATED_SECRET" not in raw_json and "OTHER_SECRET" not in raw_json)

    def test_personal_repo_organization_secrets_unavailable(self) -> None:
        app = ["CODE_MOWER_APP_ID", "CODE_MOWER_APP_PRIVATE_KEY"]
        for secrets, legacy, status, mode in (
            ([], False, STATUS_FAIL, "none"),
            (app[:1], False, STATUS_FAIL, "partial_github_app"),
            (["DISPATCH_TOKEN"], False, STATUS_PASS, "dispatch_token_pat"),
            (app, False, STATUS_PASS, "github_app"),
            (app, True, STATUS_FAIL, "incompatible_legacy_labeler"),
        ):
            with self.subTest(mode=mode):
                env = FakeFleetEnv()
                env.add_repo("owner/repo", secrets=secrets, org_secrets=(422, "HTTP 422"))
                check = doctor_fleet._check_repo_credentials(env.gh_api, "owner/repo", timeout=15.0, legacy_pat_labeler=legacy)
                self.assertEqual((check.status, check.detail["mode"]), (status, mode))

    def test_only_org_secrets_allow_missing_first_page(self) -> None:
        for status, error in ((422, "Unprocessable Entity"), (None, "HTTP 422"), (None, "HTTP 404")):
            with self.subTest(error=error):
                failure = (None, status, error)
                api = Mock(side_effect=[failure, ({"secrets": []}, 200, None), failure])
                repo = doctor_fleet._check_repo_credentials(api, "owner/repo", timeout=15.0)
                org = doctor_fleet._check_repo_credentials(api, "owner/repo", timeout=15.0)
                self.assertEqual((repo.status, repo.detail["mode"]), (STATUS_WARN, "unreadable"))
                self.assertEqual((org.status, org.detail["mode"]), (STATUS_FAIL, "none"))

    def test_org_secret_errors_are_unreadable(self) -> None:
        for status, error in (
            (403, "HTTP 403"), (500, "HTTP 500"), (None, "TimeoutExpired"),
            (None, "HTTP 4220"), (None, "HTTP 4040"),
        ):
            with self.subTest(error=error):
                api = Mock(side_effect=[({"secrets": []}, 200, None), (None, status, error)])
                check = doctor_fleet._check_repo_credentials(api, "owner/repo", timeout=15.0)
                self.assertEqual((check.status, check.detail["mode"]), (STATUS_WARN, "unreadable"))

    def test_org_secret_403_preserves_repo_credential_readiness(self) -> None:
        app = ["CODE_MOWER_APP_ID", "CODE_MOWER_APP_PRIVATE_KEY"]
        for secrets, legacy, status, mode in (
            (app, False, STATUS_PASS, "github_app"),
            (["DISPATCH_TOKEN"], False, STATUS_PASS, "dispatch_token_pat"),
            (app, True, STATUS_WARN, "unreadable"),
            (["CODE_MOWER_APP_ID", "DISPATCH_TOKEN"], False, STATUS_WARN, "unreadable"),
        ):
            with self.subTest(secrets=secrets, legacy=legacy):
                env = FakeFleetEnv()
                env.add_repo("owner/repo", secrets=secrets, org_secrets=(403, "HTTP 403"))
                check = doctor_fleet._check_repo_credentials(env.gh_api, "owner/repo", timeout=15.0, legacy_pat_labeler=legacy)
                self.assertEqual((check.status, check.detail["mode"]), (status, mode))

    def test_org_secret_errors_after_first_page_are_unreadable(self) -> None:
        for status in (404, 422, 500):
            with self.subTest(status=status):
                api = Mock(side_effect=[
                    ({"secrets": []}, 200, None),
                    ({"secrets": [{}] * 100}, 200, None),
                    (None, status, f"HTTP {status}"),
                ])
                check = doctor_fleet._check_repo_credentials(api, "owner/repo", timeout=15.0)
                self.assertEqual((check.status, check.detail["mode"]), (STATUS_WARN, "unreadable"))

    def test_fix_orphans_alias_and_fleet_init_config_zero_flag_dx(self) -> None:
        env = FakeFleetEnv()
        env.add_repo("owner/repo-a", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.14.0\n"}, variables={"CODE_MOWER_DECISION_AUTHORITIES": "alice", "CODE_MOWER_OWNER_LOGIN": "alice"}, branches=[{"name": "main", "protected": True, "commit": {"sha": "1" * 40}}, {"name": "feat/old", "protected": False, "commit": {"sha": "4" * 40}}], closed_prs=[{"number": 11, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "4" * 40, "base": {"ref": "main"}, "head": {"ref": "feat/old", "sha": "4" * 40, "repo": {"full_name": "owner/repo-a"}}}], compares={f"main...{'4' * 40}": {"status": "identical", "ahead_by": 0}})
        fake_rep = doctor_fleet.FleetReport("1.14.0", SHA_LATEST, ("owner/repo-a",), (), 5)
        with patch.object(doctor_fleet, "run_fleet_doctor", return_value=fake_rep) as mock_run, redirect_stdout(io.StringIO()):
            self.assertEqual(doctor.main(["--fleet", "--fix-orphans", "--json"]), 0)
            self.assertTrue(mock_run.call_args.kwargs["prune_merged_branches"])
            mock_run.reset_mock()
            self.assertEqual(cli.main(["fleet", "doctor", "--fix-orphans", "--json"]), 0)
            self.assertTrue(mock_run.call_args.kwargs["prune_merged_branches"])
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg_path, cfg = doctor_fleet.init_fleet_config(repos=["owner/repo-a"], runners_host="runner.example.internal", cloud_gate_url="https://gate.example.com", home=home, env={})
            self.assertEqual(cfg_path, home / ".config" / "code-mower" / "fleet.json")
            self.assertEqual(stat.S_IMODE(os.lstat(cfg_path).st_mode), 0o600)
            self.assertEqual(cfg, {"repos": ["owner/repo-a"], "runners_host": "runner.example.internal", "cloud_gate_url": "https://gate.example.com"})
            with self.assertRaises(ValueError):
                doctor_fleet.init_fleet_config(repos=["owner/repo-a"], home=home, env={})
            doctor_fleet.init_fleet_config(repos=["owner/repo-a"], force=True, home=home, env={})
            rep = doctor_fleet.run_fleet_doctor(prune_merged_branches=True, gh_api=env.gh_api, prune_branch_fn=env.prune_branch, pypi_fetcher=lambda _t: "1.14.0", rules_check_fn=_OK_RULES, home=home, env={})
            self.assertEqual((rep.repos, rep.status, env.pruned), (("owner/repo-a",), STATUS_PASS, [("owner/repo-a", "feat/old", "4" * 40, "github.com")]))
            sym_target = home / "real.json"
            sym_target.write_text("{}", encoding="utf-8")
            sym_cfg = home / "sym-fleet.json"
            sym_cfg.symlink_to(sym_target)
            with self.assertRaisesRegex(ValueError, "symlink"):
                doctor_fleet.init_fleet_config(repos=["owner/repo-a"], fleet_config=sym_cfg, force=True, env={})
            with redirect_stdout(buf := io.StringIO()):
                self.assertEqual(cli.main(["fleet", "init-config", "--repos", "owner/repo-a", "--fleet-config", str(home / "cli-fleet.json"), "--json"]), 0)
            self.assertEqual(json.loads(buf.getvalue())["status"], STATUS_PASS)

    def test_fleet_upgrade_dry_run_apply_and_fail_closed(self) -> None:
        env = FakeFleetEnv(latest_ver="1.16.0")
        wf_old = "name: Code Mower\njobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.15.0 # v1.15.0 release pin\n    with:\n      runtime_ref: \"v1.15.0\"\n      lane_profile: \"recommended\"\n"
        wf_props_old = "name: PR Ops\njobs:\n  pr-ops:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-pr-ops-reusable.yml@v1.15.0\n    with:\n      runtime_ref: \"v1.15.0\"\n"
        wf_cur = "name: Code Mower\njobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.17.0\n    with:\n      runtime_ref: \"v1.17.0\"\n"
        wf_multi = "jobs:\n  a:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.15.0\n  b:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-pr-ops-reusable.yml@v1.15.0\n"
        env.add_repo("owner/needs-up", files={".github/workflows/code-mower.yml": wf_old, ".github/workflows/code-mower-pr-ops.yml": wf_props_old})
        env.add_repo("owner/up-to-date", files={".github/workflows/code-mower.yml": wf_cur})
        env.add_repo("owner/non-thin", files={".github/workflows/ci.yml": "jobs:\n  t:\n    runs-on: ubuntu-latest\n"})
        env.add_repo("owner/multi-bad", files={".github/workflows/code-mower.yml": wf_multi})
        env.add_repo("owner/missing-rr", files={".github/workflows/code-mower.yml": "jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.15.0\n"})
        env.add_repo("owner/bad-yaml", files={".github/workflows/code-mower.yml": ": [unclosed\n"})
        env.add_repo("owner/sha-pin", files={".github/workflows/code-mower.yml": f"jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@{SHA_OLD}\n    with:\n      runtime_ref: \"{SHA_OLD}\"\n"})
        env.add_repo("owner/yaml-alias", files={".github/workflows/code-mower.yml": "x-ref: &r \"v1.15.0\"\njobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.15.0\n    with:\n      runtime_ref: *r\n"})
        for bad_ref in ("main", "1.17.0", "v1.17.0rc1", "A" * 40):
            with self.assertRaises(ValueError):
                doctor_fleet.run_fleet_upgrade(target_ref=bad_ref, fleet_repos=["owner/needs-up"], gh_api=env.gh_api, env={})
        with self.assertRaisesRegex(ValueError, "--builder"):
            doctor_fleet.run_fleet_upgrade(target_ref="v1.17.0", fleet_repos=["owner/needs-up"], apply=True, gh_api=env.gh_api, env={})
        with tempfile.TemporaryDirectory() as tmp, patch.object(doctor_fleet, "detect_repo_slug", return_value="owner/needs-up"):
            empty_apply = doctor_fleet.run_fleet_upgrade(target_ref="v1.17.0", apply=True, builder="codex", gh_api=env.gh_api, home=Path(tmp), cwd=Path(tmp), env={})
            self.assertEqual((empty_apply["repos"], env.mutations), ([], []))
        dry = doctor_fleet.run_fleet_upgrade(target_ref="v1.17.0", fleet_repos=["owner/needs-up", "owner/up-to-date", "owner/non-thin", "owner/multi-bad", "owner/missing-rr", "owner/bad-yaml", "owner/sha-pin", "owner/yaml-alias"], apply=False, gh_api=env.gh_api, env={})
        by_repo = {r["repo"]: r for r in dry["repos"]}
        self.assertEqual((dry["mode"], env.mutations, by_repo["owner/needs-up"]["status"], by_repo["owner/up-to-date"]["status"], by_repo["owner/non-thin"]["status"], by_repo["owner/multi-bad"]["status"], by_repo["owner/missing-rr"]["status"], by_repo["owner/bad-yaml"]["status"], by_repo["owner/sha-pin"]["status"], by_repo["owner/yaml-alias"]["status"]), ("dry_run", [], "needs_upgrade", "up_to_date", "non_thin_or_missing", "error", "error", "error", "error", "error"))
        self.assertIn("sha_pin_requires_sha_target", by_repo["owner/sha-pin"]["error"])
        self.assertIn("anchors/aliases", by_repo["owner/yaml-alias"]["error"])
        self.assertIn("needs_upgrade owner/needs-up", doctor_fleet.render_fleet_upgrade_text(dry))
        applied = doctor_fleet.run_fleet_upgrade(target_ref="v1.17.0", fleet_repos=["owner/needs-up", "owner/up-to-date", "owner/non-thin"], apply=True, builder="codex", gh_api=env.gh_api, env={})
        row = applied["repos"][0]
        self.assertEqual((applied["mode"], row["applied"], row["branch"], row["pr_number"], applied["summary"]["applied"], applied["summary"]["errors"]), ("apply", True, "codex/fleet-upgrade-v1.17.0", 42, 1, 0))
        tree_post = next(b for m, ep, b in env.mutations if m == "POST" and ep == "repos/owner/needs-up/git/trees")
        commit_post = next(b for m, ep, b in env.mutations if m == "POST" and ep == "repos/owner/needs-up/git/commits")
        self.assertTrue(commit_post["message"].endswith("\n\nCODE_MOWER_BUILDER:codex") and len(tree_post["tree"]) == 2)
        self.assertIn("@v1.17.0 # v1.17.0 release pin", tree_post["tree"][0]["content"])
        self.assertIn('runtime_ref: "v1.17.0"', tree_post["tree"][0]["content"])
        self.assertIn('lane_profile: "recommended"', tree_post["tree"][0]["content"])
        self.assertTrue(any(m == "POST" and ep == "repos/owner/needs-up/issues/42/labels" and b == {"labels": ["builder:codex"]} for m, ep, b in env.mutations))
        env.mutations.clear()
        env.tree_errors["owner/needs-up"] = (500, "HTTP 500")
        rb = doctor_fleet.run_fleet_upgrade(target_ref="v1.17.0", fleet_repos=["owner/needs-up"], apply=True, builder="antigravity", gh_api=env.gh_api, env={})
        self.assertTrue((rb["repos"][0]["status"], rb["repos"][0]["applied"]) == ("error", False) and not any(ep.endswith("git/refs") or m == "DELETE" for m, ep, _ in env.mutations))
        env.tree_errors.clear()
        env.label_errors["owner/needs-up"] = (422, "HTTP 422")
        lbl_fail = doctor_fleet.run_fleet_upgrade(target_ref="v1.17.0", fleet_repos=["owner/needs-up"], apply=True, builder="antigravity", gh_api=env.gh_api, env={})
        self.assertTrue(lbl_fail["repos"][0]["status"] == "error" and "builder:antigravity" in lbl_fail["repos"][0]["error"])
        env.label_errors.clear()
        env.upstream_workflows[f"repos/{doctor_fleet.UPSTREAM_REPO}/contents/.github/workflows/code-mower-gate-reusable.yml"] = "on:\n  workflow_call:\n    inputs:\n      runtime_ref: {type: string}\n"
        with self.assertRaisesRegex(ValueError, "incompatible.*input:lane_profile"):
            doctor_fleet.run_fleet_upgrade(target_ref="v1.17.0", fleet_repos=["owner/needs-up"], apply=True, builder="antigravity", gh_api=env.gh_api, env={})
        env.upstream_workflows[f"repos/{doctor_fleet.UPSTREAM_REPO}/contents/.github/workflows/code-mower-gate-reusable.yml"] = "on:\n  workflow_call:\n    inputs:\n      runtime_ref: {type: string, required: true}\n      lane_profile: {type: string, required: true}\n      opt_with_def: {type: string, required: true, default: ok}\n    secrets:\n      REQ_TOKEN: {required: true}\n"
        env.add_repo("owner/inherit-ok", files={".github/workflows/code-mower-gate.yml": wf_old + "    secrets: inherit\n"})
        env.add_repo("owner/missing-req-in", files={".github/workflows/code-mower.yml": "jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.15.0\n    with:\n      runtime_ref: \"v1.15.0\"\n    secrets: inherit\n"})
        env.add_repo("owner/bad-type", files={".github/workflows/code-mower.yml": "jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.15.0\n    with:\n      runtime_ref: \"v1.15.0\"\n      lane_profile: {nested: 1}\n      opt_with_def: \"${{ vars.FLAG }}\"\n    secrets:\n      REQ_TOKEN: \"${{ false && secrets.REQ_TOKEN || '' }}\"\n"})
        env.add_repo("owner/literal-ok", files={".github/workflows/code-mower.yml": "jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.15.0\n    with:\n      runtime_ref: null\n      lane_profile: \"recommended\"\n      opt_with_def: true\n    secrets:\n      REQ_TOKEN: \"${{ secrets.REQ_TOKEN }}\"\n"})
        with self.assertRaisesRegex(ValueError, "unverifiable_required_secret:REQ_TOKEN"):
            doctor_fleet.run_fleet_upgrade(target_ref="v1.17.0", fleet_repos=["owner/inherit-ok"], apply=True, builder="antigravity", gh_api=env.gh_api, env={})
        with self.assertRaisesRegex(ValueError, "missing_secret:REQ_TOKEN"):
            doctor_fleet.run_fleet_upgrade(target_ref="v1.17.0", fleet_repos=["owner/needs-up"], apply=True, builder="antigravity", gh_api=env.gh_api, env={})
        env.upstream_workflows[f"repos/{doctor_fleet.UPSTREAM_REPO}/contents/.github/workflows/code-mower-gate-reusable.yml"] = "on:\n  workflow_call:\n    inputs:\n      runtime_ref: {type: string, required: true}\n      lane_profile: {type: string, required: true}\n      opt_with_def: {type: boolean, required: true, default: false}\n    secrets:\n      REQ_TOKEN: {required: true}\n"
        with self.assertRaisesRegex(ValueError, "input_type:lane_profile, input_type:opt_with_def, missing_secret:REQ_TOKEN"):
            doctor_fleet.run_fleet_upgrade(target_ref="v1.17.0", fleet_repos=["owner/bad-type"], apply=True, builder="antigravity", gh_api=env.gh_api, env={})
        lit_ok = doctor_fleet.run_fleet_upgrade(target_ref="v1.17.0", fleet_repos=["owner/literal-ok"], apply=True, builder="antigravity", gh_api=env.gh_api, env={})
        self.assertEqual((lit_ok["summary"]["applied"], lit_ok["summary"]["errors"]), (1, 0))
        env.upstream_workflows[f"repos/{doctor_fleet.UPSTREAM_REPO}/contents/.github/workflows/code-mower-gate-reusable.yml"] = "on:\n  workflow_call:\n    inputs:\n      runtime_ref: {type: string, required: true}\n      lane_profile: {type: string, required: true}\n    secrets:\n      OPT_TOKEN: {required: false}\n"
        with self.assertRaisesRegex(ValueError, "owner/missing-req-in.*missing_input:lane_profile"):
            doctor_fleet.run_fleet_upgrade(target_ref="v1.17.0", fleet_repos=["owner/inherit-ok", "owner/missing-req-in"], apply=True, builder="antigravity", gh_api=env.gh_api, env={})
        inherit_ok = doctor_fleet.run_fleet_upgrade(target_ref="v1.17.0", fleet_repos=["owner/inherit-ok"], apply=True, builder="antigravity", gh_api=env.gh_api, env={})
        self.assertEqual((inherit_ok["summary"]["applied"], inherit_ok["summary"]["errors"]), (1, 0))
        with patch.object(doctor_fleet, "run_fleet_upgrade", return_value=applied), redirect_stdout(ubuf := io.StringIO()):
            self.assertEqual(cli.main(["fleet", "upgrade", "--target-ref", "v1.17.0", "--json"]), 0)
        self.assertEqual(json.loads(ubuf.getvalue())["schema_version"], doctor_fleet.FLEET_UPGRADE_SCHEMA)

    def test_cloud_gate_app_permissions_and_profile_matrix(self) -> None:
        def _probe(profile: str | None):
            payload = {"schema": "code_mower.githubAppHealth.v1", "status": "ok", **({"profile": profile} if profile else {})}
            return lambda _u, _t: (200, json.dumps(payload), None)
        full_perms = {"issues": "write", "statuses": "write", "pull_requests": "write", "checks": "read", "metadata": "read"}
        active_read_issues = {"issues": "read", "statuses": "write", "pull_requests": "write", "checks": "read", "metadata": "read"}
        active_read_prs = {"issues": "write", "statuses": "write", "pull_requests": "read", "checks": "read", "metadata": "read"}
        active_read_both = {"issues": "read", "statuses": "write", "pull_requests": "read", "checks": "read", "metadata": "read"}
        shadow_perms = {"issues": "read", "statuses": "read", "pull_requests": "read", "checks": "read", "metadata": "read"}
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            env = FakeFleetEnv()
            env.add_repo("org-a/repo-1", owner_type="Organization", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.14.0\n"})
            env.add_repo("owner/personal-1", owner_type="User", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.14.0\n"})
            env.org_installations["org-a"] = [{"id": 1, "app_id": 99001, "app_slug": "code-mower-gate", "repository_selection": "all", "permissions": full_perms}]
            # All 5 scopes granted on verified org fleet -> PASS, profile echoed in readyz
            rep = doctor_fleet.run_fleet_doctor(fleet_repos=["org-a/repo-1"], cloud_gate_url="https://gate.example.com", target_version="1.14.0", gh_api=env.gh_api, http_probe=_probe("active_pr_ops"), rules_check_fn=_OK_RULES, env={}, home=home)
            cm = _cmap(rep)
            self.assertEqual((cm["fleet.cloud_gate.readyz"].status, cm["fleet.cloud_gate.readyz"].detail["profile"], cm["fleet.cloud_gate.app_permissions"].status), (STATUS_PASS, "active_pr_ops", STATUS_PASS))
            self.assertIn("profile=active_pr_ops", cm["fleet.cloud_gate.readyz"].message)
            # Suspended org installation -> FAIL with unsuspend remediation
            env.org_installations["org-a"] = [{"id": 1, "app_id": 99001, "app_slug": "code-mower-gate", "repository_selection": "all", "suspended_at": "2026-06-01T00:00:00Z", "permissions": full_perms}]
            cm_susp = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=["org-a/repo-1"], cloud_gate_url="https://gate.example.com", target_version="1.14.0", gh_api=env.gh_api, http_probe=_probe("active_pr_ops"), rules_check_fn=_OK_RULES, env={}, home=home))
            self.assertEqual((cm_susp["fleet.cloud_gate.app_permissions"].status, cm_susp["fleet.cloud_gate.app_permissions"].detail["suspended_orgs"]), (STATUS_FAIL, ["org-a"]))
            self.assertIn("Unsuspend", str(cm_susp["fleet.cloud_gate.app_permissions"].remediation))
            # Selected-repository org installation -> WARN (never false PASS)
            env.org_installations["org-a"] = [{"id": 1, "app_id": 99001, "app_slug": "code-mower-gate", "repository_selection": "selected", "permissions": full_perms}]
            cm_sel = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=["org-a/repo-1"], cloud_gate_url="https://gate.example.com", target_version="1.14.0", gh_api=env.gh_api, http_probe=_probe("active_pr_ops"), rules_check_fn=_OK_RULES, env={}, home=home))
            self.assertEqual(cm_sel["fleet.cloud_gate.app_permissions"].status, STATUS_WARN)
            self.assertIn("repository_selection=selected", cm_sel["fleet.cloud_gate.app_permissions"].detail["org_errors"]["org-a"])
            env.org_installations["org-a"] = [{"id": 1, "app_id": 99001, "app_slug": "code-mower-gate", "repository_selection": "all", "permissions": full_perms}]
            # Mixed org + personal fleet never falsely reports PASS (personal installation acceptance is unverified via user PAT)
            cm_mix = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=["org-a/repo-1", "owner/personal-1"], cloud_gate_url="https://gate.example.com", target_version="1.14.0", gh_api=env.gh_api, http_probe=_probe("active_pr_ops"), rules_check_fn=_OK_RULES, env={}, home=home))
            self.assertEqual((cm_mix["fleet.cloud_gate.app_permissions"].status, cm_mix["fleet.cloud_gate.app_permissions"].detail["personal_owners"]), (STATUS_WARN, ["owner"]))
            self.assertIn("https://github.com/settings/installations", str(cm_mix["fleet.cloud_gate.app_permissions"].remediation))
            # shadow profile is strictly read-only -> PASS with read scopes, FAIL when checks:read missing
            env.apps["code-mower-gate"] = {"id": 99001, "slug": "code-mower-gate", "permissions": shadow_perms}
            env.org_installations["org-a"] = [{"id": 1, "app_id": 99001, "app_slug": "code-mower-gate", "repository_selection": "all", "permissions": shadow_perms}]
            cm_sh = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=["org-a/repo-1"], cloud_gate_url="https://gate.example.com", target_version="1.14.0", gh_api=env.gh_api, http_probe=_probe("shadow"), rules_check_fn=_OK_RULES, env={}, home=home))
            self.assertEqual(cm_sh["fleet.cloud_gate.app_permissions"].status, STATUS_PASS)
            env.apps["code-mower-gate"] = {"id": 99001, "slug": "code-mower-gate", "permissions": {k: v for k, v in shadow_perms.items() if k != "checks"}}
            cm_sh_fail = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=["org-a/repo-1"], cloud_gate_url="https://gate.example.com", target_version="1.14.0", gh_api=env.gh_api, http_probe=_probe("shadow"), rules_check_fn=_OK_RULES, env={}, home=home))
            self.assertEqual(cm_sh_fail["fleet.cloud_gate.app_permissions"].status, STATUS_FAIL)
            self.assertIn("checks:read", cm_sh_fail["fleet.cloud_gate.app_permissions"].message)
            # active_pr_ops missing issues:write or pull_requests:write (or both) -> FAIL with remediation
            for incomplete_perms, expected_missing in (
                (active_read_issues, ["issues:write"]),
                (active_read_prs, ["pull_requests:write"]),
                (active_read_both, ["issues:write", "pull_requests:write"]),
            ):
                env.apps["code-mower-gate"] = {"id": 99001, "slug": "code-mower-gate", "permissions": incomplete_perms}
                env.org_installations["org-a"] = [{"id": 1, "app_id": 99001, "app_slug": "code-mower-gate", "repository_selection": "all", "permissions": incomplete_perms}]
                cm_fail = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=["org-a/repo-1"], cloud_gate_url="https://gate.example.com", target_version="1.14.0", gh_api=env.gh_api, http_probe=_probe("active_pr_ops"), rules_check_fn=_OK_RULES, env={}, home=home))
                self.assertEqual((cm_fail["fleet.cloud_gate.app_permissions"].status, cm_fail["fleet.cloud_gate.app_permissions"].detail["missing"]), (STATUS_FAIL, expected_missing))
                for miss_item in expected_missing:
                    self.assertIn(miss_item, cm_fail["fleet.cloud_gate.app_permissions"].message)
                    self.assertIn(miss_item, str(cm_fail["fleet.cloud_gate.app_permissions"].remediation))
                self.assertIn("/settings/apps/code-mower-gate/permissions", str(cm_fail["fleet.cloud_gate.app_permissions"].remediation))
                # active (or unknown) missing issues:write and/or pull_requests:write -> pre-activation WARN
                for prof in ("active", None):
                    cm_w = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=["org-a/repo-1"], cloud_gate_url="https://gate.example.com", target_version="1.14.0", gh_api=env.gh_api, http_probe=_probe(prof), rules_check_fn=_OK_RULES, env={}, home=home))
                    self.assertEqual((cm_w["fleet.cloud_gate.app_permissions"].status, cm_w["fleet.cloud_gate.app_permissions"].detail["missing_for_active_pr_ops"]), (STATUS_WARN, expected_missing))
                    self.assertIn("active_pr_ops", cm_w["fleet.cloud_gate.app_permissions"].message)
                    for miss_item in expected_missing:
                        self.assertIn(miss_item, cm_w["fleet.cloud_gate.app_permissions"].message)
                        self.assertIn(miss_item, str(cm_w["fleet.cloud_gate.app_permissions"].remediation))
            env.apps["code-mower-gate"] = {"id": 99001, "slug": "code-mower-gate", "permissions": {k: v for k, v in full_perms.items() if k != "statuses"}}
            cm_core = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=["org-a/repo-1"], cloud_gate_url="https://gate.example.com", target_version="1.14.0", gh_api=env.gh_api, http_probe=_probe("active"), rules_check_fn=_OK_RULES, env={}, home=home))
            self.assertEqual(cm_core["fleet.cloud_gate.app_permissions"].status, STATUS_FAIL)
            self.assertIn("statuses:write", cm_core["fleet.cloud_gate.app_permissions"].message)
            # Org installation lagging behind updated App manifest on pull_requests:write -> FAIL on active_pr_ops, WARN on active
            env.apps["code-mower-gate"] = {"id": 99001, "slug": "code-mower-gate", "permissions": full_perms}
            env.org_installations["org-a"] = [{"id": 1, "app_id": 99001, "app_slug": "code-mower-gate", "repository_selection": "all", "permissions": active_read_prs}]
            cm_lag = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=["org-a/repo-1"], cloud_gate_url="https://gate.example.com", target_version="1.14.0", gh_api=env.gh_api, http_probe=_probe("active_pr_ops"), rules_check_fn=_OK_RULES, env={}, home=home))
            self.assertEqual((cm_lag["fleet.cloud_gate.app_permissions"].status, cm_lag["fleet.cloud_gate.app_permissions"].detail["missing"]), (STATUS_FAIL, ["pull_requests:write"]))
            self.assertIn("org-a", cm_lag["fleet.cloud_gate.app_permissions"].message)
            cm_lag_warn = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=["org-a/repo-1"], cloud_gate_url="https://gate.example.com", target_version="1.14.0", gh_api=env.gh_api, http_probe=_probe("active"), rules_check_fn=_OK_RULES, env={}, home=home))
            self.assertEqual((cm_lag_warn["fleet.cloud_gate.app_permissions"].status, cm_lag_warn["fleet.cloud_gate.app_permissions"].detail["missing_for_active_pr_ops"]), (STATUS_WARN, ["pull_requests:write"]))
            self.assertIn("org-a", cm_lag_warn["fleet.cloud_gate.app_permissions"].message)
            # Inaccessible or incomplete org inspection (403/404/500/not installed) must not produce fleet-wide PASS
            for org_resp in ((403, "HTTP 403"), (404, "HTTP 404"), (500, "HTTP 500"), [{"id": 2, "app_id": 77, "app_slug": "other-app", "repository_selection": "all", "permissions": full_perms}]):
                env.org_installations["org-a"] = org_resp
                cm_inc = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=["org-a/repo-1"], cloud_gate_url="https://gate.example.com", target_version="1.14.0", gh_api=env.gh_api, http_probe=_probe("active_pr_ops"), rules_check_fn=_OK_RULES, env={}, home=home))
                self.assertEqual(cm_inc["fleet.cloud_gate.app_permissions"].status, STATUS_WARN)
                self.assertIn("org-a", cm_inc["fleet.cloud_gate.app_permissions"].detail["org_errors"])
            # Private app 404 + org installation 200 -> PASS; both 404/403 -> WARN
            env.apps.clear()
            env.org_installations["org-a"] = [{"id": 1, "app_id": 99001, "app_slug": "custom-gate", "repository_selection": "all", "permissions": full_perms}]
            cfg = home / "fleet.json"
            cfg.write_text(json.dumps({"repos": ["org-a/repo-1"], "cloud_gate_url": "https://gate.example.com", "gate_app_slug": "custom-gate"}), encoding="utf-8")
            cm_priv = _cmap(doctor_fleet.run_fleet_doctor(fleet_config=cfg, target_version="1.14.0", gh_api=env.gh_api, http_probe=_probe("active_pr_ops"), rules_check_fn=_OK_RULES, env={}, home=home))
            self.assertEqual((cm_priv["fleet.cloud_gate.app_permissions"].status, cm_priv["fleet.cloud_gate.app_permissions"].detail["source"]), (STATUS_PASS, "org_installations"))
            env.org_installations["org-a"] = (403, "HTTP 403")
            cm_unr = _cmap(doctor_fleet.run_fleet_doctor(fleet_config=cfg, target_version="1.14.0", gh_api=env.gh_api, http_probe=_probe("active_pr_ops"), rules_check_fn=_OK_RULES, env={}, home=home))
            self.assertEqual(cm_unr["fleet.cloud_gate.app_permissions"].status, STATUS_WARN)
            # CLI --gate-app-slug forwarding + invalid slug fail-closed
            cm_bad = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=[], cloud_gate_url="https://gate.example.com", gate_app_slug="../evil", target_version="1.14.0", gh_api=env.gh_api, http_probe=_probe("active"), rules_check_fn=_OK_RULES, env={}, home=home))
            self.assertEqual(cm_bad["fleet.cloud_gate.app_permissions"].status, STATUS_FAIL)
            fake_rep = doctor_fleet.FleetReport("1.14.0", SHA_LATEST, (), (), 1)
            with patch.object(doctor_fleet, "run_fleet_doctor", return_value=fake_rep) as mock_run, redirect_stdout(io.StringIO()):
                self.assertEqual(doctor.main(["--fleet", "--gate-app-slug", "my-gate-app", "--json"]), 0)
                self.assertEqual(mock_run.call_args.kwargs["gate_app_slug"], "my-gate-app")

    def test_claude_oauth_expiry_parsing_sources_and_thresholds(self) -> None:
        now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
        # Strict parser valid formats
        self.assertEqual(doctor_fleet._parse_expiry_timestamp("1893456000000"), datetime(2030, 1, 1, 0, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(doctor_fleet._parse_expiry_timestamp("1893456000"), datetime(2030, 1, 1, 0, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(doctor_fleet._parse_expiry_timestamp("2026-07-15"), datetime(2026, 7, 15, 0, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(doctor_fleet._parse_expiry_timestamp("2026-07-15T14:30:00+02:00"), datetime(2026, 7, 15, 12, 30, 0, tzinfo=timezone.utc))
        self.assertEqual(doctor_fleet._parse_expiry_timestamp("2026-07-15T12:30:00Z"), datetime(2026, 7, 15, 12, 30, 0, tzinfo=timezone.utc))
        for bad in ("", "   ", "garbage", "12345", "0123456789", "123456789012345", "-1893456000", "2026-02-30", "2026-07-15T12:00:00", "2026-07-15\n2026-07-16", "2026-07-15T12:00:00+02:60", "2026-07-15T12:00:00+02:99", "2026-07-15T12:00:00+14:30", "2026-07-15T12:00:00+23:59", "2026-07-15T12:00:00-15:00", "9999-12-31T23:59:59-01:00", "0001-01-01T00:00:00+01:00", "tok-secret"):
            self.assertIsNone(doctor_fleet._parse_expiry_timestamp(bad), bad)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg_dir = home / ".config" / "code-mower"
            cfg_dir.mkdir(parents=True)
            # Not configured -> SKIP
            skip_chk = doctor_fleet._check_claude_oauth_expiry(env={}, home=home, now=now)
            self.assertEqual((skip_chk.status, skip_chk.detail["source"]), (STATUS_SKIP, None))
            # Exact 30-day boundary & thresholds via env
            pass30s_chk = doctor_fleet._check_claude_oauth_expiry(env={"CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT": (now + timedelta(days=30, seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")}, home=home, now=now)
            warn30_chk = doctor_fleet._check_claude_oauth_expiry(env={"CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT": (now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")}, home=home, now=now)
            warn15_chk = doctor_fleet._check_claude_oauth_expiry(env={"CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT": (now + timedelta(days=15)).strftime("%Y-%m-%dT%H:%M:%SZ")}, home=home, now=now)
            warn12h_chk = doctor_fleet._check_claude_oauth_expiry(env={"CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT": (now + timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ")}, home=home, now=now)
            exp0_chk = doctor_fleet._check_claude_oauth_expiry(env={"CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT": now.strftime("%Y-%m-%dT%H:%M:%SZ")}, home=home, now=now)
            bad_chk = doctor_fleet._check_claude_oauth_expiry(env={"CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT": "tok-leakme"}, home=home, now=now)
            self.assertEqual((pass30s_chk.status, pass30s_chk.detail["days_remaining"], warn30_chk.status, warn30_chk.detail["days_remaining"], warn15_chk.status, warn12h_chk.status, warn12h_chk.detail["days_remaining"], exp0_chk.status, bad_chk.status), (STATUS_PASS, 31, STATUS_WARN, 30, STATUS_WARN, STATUS_WARN, 1, STATUS_FAIL, STATUS_FAIL))
            self.assertIn("expires in 15 days; refresh before expiry", warn15_chk.message)
            self.assertNotIn("tok-leakme", json.dumps(bad_chk.as_dict()))
            # runner-shared.env refuses symlinks and FIFOs (no hang) and never leaks sibling tokens
            shared_env = cfg_dir / "runner-shared.env"
            real_env = home / "real.env"
            real_env.write_text("CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT=2026-06-10T12:00:00Z\n", encoding="utf-8")
            shared_env.symlink_to(real_env)
            sym_chk = doctor_fleet._check_claude_oauth_expiry(env={"CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT": "2026-09-01"}, home=home, now=now)
            self.assertEqual((sym_chk.status, sym_chk.detail["source"]), (STATUS_PASS, "env"))
            shared_env.unlink()
            if hasattr(os, "mkfifo"):
                os.mkfifo(shared_env)
                fifo_chk = doctor_fleet._check_claude_oauth_expiry(env={"CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT": "2026-09-01"}, home=home, now=now)
                self.assertEqual((fifo_chk.status, fifo_chk.detail["source"]), (STATUS_PASS, "env"))
                shared_env.unlink()
            shared_env.write_text('CLAUDE_CODE_OAUTH_TOKEN="tok-sibling"\nexport CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT="2026-06-20T12:00:00Z" # renewal\n', encoding="utf-8")
            file_chk = doctor_fleet._check_claude_oauth_expiry(env={"CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT": "2026-09-01"}, home=home, now=now)
            self.assertEqual((file_chk.status, file_chk.detail["source"], file_chk.detail["days_remaining"]), (STATUS_WARN, "runner_shared_env", 19))
            self.assertNotIn("tok-sibling", json.dumps(file_chk.as_dict()))
            # runners_status overrides runner-shared.env; remote runner never falls back to local laptop expiry
            rs_chk = doctor_fleet._check_claude_oauth_expiry(runners_status={"claude_oauth_expires_at": int((now + timedelta(days=60)).timestamp() * 1000)}, env={"CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT": "2020-01-01"}, home=home, now=now)
            self.assertEqual((rs_chk.status, rs_chk.detail["source"], rs_chk.detail["days_remaining"]), (STATUS_PASS, "runners_status", 60))
            rem_err = doctor_fleet._check_claude_oauth_expiry(runners_status={"ok": False, "host": "runner.example.internal", "error": "ssh failed"}, runners_host="runner.example.internal", env={"CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT": "2026-09-01"}, home=home, now=now)
            rem_unset = doctor_fleet._check_claude_oauth_expiry(runners_status={"ok": True, "host": "runner.example.internal"}, runners_host="runner.example.internal", env={"CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT": "2026-09-01"}, home=home, now=now)
            rem_off = doctor_fleet._check_claude_oauth_expiry(runners_status=None, runners_host="runner.example.internal", offline=True, env={"CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT": "2026-09-01"}, home=home, now=now)
            self.assertEqual((rem_err.status, rem_unset.status, rem_off.status), (STATUS_WARN, STATUS_SKIP, STATUS_SKIP))
            # End-to-end wiring via run_fleet_doctor (mocked remote + real runners.run_runners_status, strictly offline)
            stub_gh = FakeFleetEnv().gh_api
            rep = doctor_fleet.run_fleet_doctor(fleet_repos=[], target_version="1.14.0", runners_host="runner.example.internal", gh_api=stub_gh, runner_status_fn=lambda h, _v, _t: {"ok": True, "host": h, "venv_version": "1.14.0", "runner_count": 1, "claude_oauth_expires_at": "2020-01-01T00:00:00Z"}, rules_check_fn=_OK_RULES, env={}, home=home)
            self.assertEqual((_cmap(rep)["fleet.claude_oauth_expiry"].status, _cmap(rep)["fleet.claude_oauth_expiry"].detail["source"]), (STATUS_FAIL, "runners_status"))
            self.assertNotIn("tok-sibling", json.dumps(rep.as_dict()))
            shared_env.write_text("CLAUDE_CODE_OAUTH_TOKEN=tok-sibling\nCLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT=1893456000000\n", encoding="utf-8")
            shared_env.chmod(0o600)
            rep_live = doctor_fleet.run_fleet_doctor(fleet_repos=[], target_version="1.14.0", runners_host="local", gh_api=stub_gh, rules_check_fn=_OK_RULES, env={}, home=home)
            live_exp = _cmap(rep_live)["fleet.claude_oauth_expiry"]
            self.assertEqual((live_exp.status, live_exp.detail["source"], live_exp.detail["expires_at"]), (STATUS_PASS, "runners_status", "2030-01-01T00:00:00Z"))
            self.assertNotIn("tok-sibling", json.dumps(rep_live.as_dict()))

    def test_js_release_facts_linear_time_parser(self) -> None:
        long_bad = 'export const CODE_MOWER_CLIENT_VERSION = ' + ('"a"' + ' as const' * 5000) + ' ' * 50000 + ';\n'
        t0 = time.monotonic()
        items, err = doctor_fleet._parse_js_release_facts("src/lib/release-facts.generated.js", long_bad)
        elapsed = time.monotonic() - t0
        self.assertEqual((items, err), ([], "unparsed CODE_MOWER_CLIENT_VERSION declaration"))
        self.assertLess(elapsed, 0.5)
        for bad_line, expected_err in (
            ('export const FOO = ;', "unsupported JS release-facts syntax"),
            ('export const FOO = "1" as const as const;', "unparsed FOO declaration"),
            ('export const FOO = "1";;', "unparsed FOO declaration"),
            ('export const 1BAD = "1";', "unsupported JS release-facts syntax"),
        ):
            self.assertEqual(doctor_fleet._parse_js_release_facts("f.js", bad_line)[1], expected_err, bad_line)
        ok_items, ok_err = doctor_fleet._parse_js_release_facts("f.js", 'export const CODE_MOWER_CLIENT_VERSION = "2.1.0"   as   const  ;\nexport const NOTE = " as const";\n')
        self.assertEqual((ok_items, ok_err), ([("f.js:CODE_MOWER_CLIENT_VERSION", "2.1.0")], None))

    def test_fleet_upgrade_standalone_pin_and_antigravity_builder_identity(self) -> None:
        env = FakeFleetEnv(latest_ver="1.17.0", latest_sha=SHA_LATEST)
        wf_old = 'jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.15.0\n    with:\n      runtime_ref: "v1.15.0"\n'
        wf_sha_old = f'jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@{SHA_OLD} # v1.15.0\n    with:\n      runtime_ref: "{SHA_OLD}"\n'
        ex_cfg = (Path(__file__).resolve().parents[1] / "src/code_mower/templates/code-mower.example.yml").read_text(encoding="utf-8")
        legacy_cfg = "\n".join(ln for ln in ex_cfg.splitlines() if not any(k in ln for k in ("builder:antigravity:", "antigravity/:", "CODE_MOWER_BUILDER:antigravity:"))).replace("builder:codex: codex", "builder:codex: codex  # keep comment", 1) + "\n"
        flow_cfg = "version: 1\nbuilder_identity:\n  labels: {builder:codex: codex}\n"
        env.add_repo("owner/full-sync", files={".github/workflows/code-mower.yml": wf_old, "tools/code_mower_standalone_pin.env": '# pin\nCODE_MOWER_STANDALONE_REPO_URL="https://github.com/codemower-ai/code-mower.git"\nCODE_MOWER_STANDALONE_REF="v1.15.0" # v1.15.0 release pin\n', "code-mower.yml": legacy_cfg})
        env.add_repo("owner/embedded-skip", files={".github/workflows/code-mower.yml": wf_old, ".github/workflows/claude-audit-labeler.yml": "env:\n  CODE_MOWER_AUTHOR_EXCLUSION_JSON: '{}'\n", "code-mower.yml": legacy_cfg})
        env.add_repo("owner/custom-cfg-skip", files={".github/workflows/code-mower.yml": wf_old + '      config_path: "custom/code-mower.yml"\n', "code-mower.yml": legacy_cfg})
        env.add_repo("owner/pin-symlink", files={".github/workflows/code-mower.yml": wf_old, "tools/code_mower_standalone_pin.env": {**_b64("CODE_MOWER_STANDALONE_REF=v1.15.0\n"), "type": "file", "mode": "120000"}})
        env.add_repo("owner/pin-dir-symlink", files={".github/workflows/code-mower.yml": wf_old, "tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.15.0\n"})
        env.repos["owner/pin-dir-symlink"]["symlink_dirs"] = {"tools"}
        env.add_repo("owner/cfg-symlink", files={".github/workflows/code-mower.yml": wf_old, "code-mower.yml": {**_b64(legacy_cfg), "type": "file", "mode": "120000"}})
        env.add_repo("owner/pin-nonutf8", files={"tools/code_mower_standalone_pin.env": {"encoding": "base64", "content": base64.b64encode(b"CODE_MOWER_STANDALONE_REF=v1.15.0 # \xff\xfe\n").decode("ascii"), "sha": "6" * 40}})
        env.add_repo("owner/pin-wf-conflict", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.15.0\n", ".github/workflows/local-cli-audit.yml": "env:\n  CODE_MOWER_STANDALONE_REF: v1.15.0\n"})
        env.add_repo("owner/pin-shell-conflict", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.15.0\n", ".github/workflows/ci.yml": "jobs:\n  t:\n    steps:\n      - run: CODE_MOWER_STANDALONE_REF=v1.2.3 ./script.sh\n"})
        env.add_repo("owner/pin-pip-conflict", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.15.0\n", ".github/workflows/ci.yml": "jobs:\n  t:\n    steps:\n      - run: pip install code-mower==1.15.0\n"})
        env.add_repo("owner/sha-sync", files={".github/workflows/code-mower.yml": wf_sha_old, "tools/code_mower_standalone_pin.env": f'export CODE_MOWER_STANDALONE_REF="{SHA_OLD}" # v1.15.0\n'})
        env.add_repo("owner/pin-up-to-date", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.17.0\n", "code-mower.yml": flow_cfg})
        env.add_repo("owner/pin-only", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.15.0\n"})
        env.add_repo("owner/pin-bad-shell", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=$(evil)\n"})
        env.add_repo("owner/pin-missing-ref", files={"tools/code_mower_standalone_pin.env": 'CODE_MOWER_STANDALONE_REPO_URL="https://github.com/codemower-ai/code-mower.git"\n'})
        env.add_repo("owner/pin-dup-ref", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.15.0\nCODE_MOWER_STANDALONE_REF=v1.16.0\n"})
        env.add_repo("owner/pin-bad-url", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REPO_URL=https://evil.example/fork.git\nCODE_MOWER_STANDALONE_REF=v1.15.0\n"})
        env.add_repo("owner/pin-override", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.15.0\nCODE_MOWER_STANDALONE_VENV=/tmp/custom\n"})
        env.add_repo("owner/pin-unreadable", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.15.0\n"})
        env.file_errors[("owner/pin-unreadable", "tools/code_mower_standalone_pin.env")] = (500, "HTTP 500")

        dry = doctor_fleet.run_fleet_upgrade(target_ref="v1.17.0", fleet_repos=["owner/full-sync", "owner/embedded-skip", "owner/custom-cfg-skip", "owner/pin-symlink", "owner/pin-dir-symlink", "owner/cfg-symlink", "owner/pin-nonutf8", "owner/pin-wf-conflict", "owner/pin-shell-conflict", "owner/pin-pip-conflict", "owner/sha-sync", "owner/pin-up-to-date", "owner/pin-only", "owner/pin-bad-shell", "owner/pin-missing-ref", "owner/pin-dup-ref", "owner/pin-bad-url", "owner/pin-override", "owner/pin-unreadable"], apply=False, gh_api=env.gh_api, env={})
        by_repo = {r["repo"]: r for r in dry["repos"]}
        self.assertEqual((by_repo["owner/full-sync"]["status"], by_repo["owner/embedded-skip"]["status"], by_repo["owner/custom-cfg-skip"]["status"], by_repo["owner/pin-up-to-date"]["status"], by_repo["owner/pin-only"]["status"], env.mutations), ("needs_upgrade", "needs_upgrade", "needs_upgrade", "up_to_date", "needs_upgrade", []))
        self.assertEqual({f["path"] for f in by_repo["owner/full-sync"]["files"]}, {".github/workflows/code-mower.yml", "tools/code_mower_standalone_pin.env", "code-mower.yml"})
        self.assertEqual({f["path"] for f in by_repo["owner/embedded-skip"]["files"]}, {".github/workflows/code-mower.yml"})
        self.assertEqual({f["path"] for f in by_repo["owner/custom-cfg-skip"]["files"]}, {".github/workflows/code-mower.yml"})
        for bad_repo, token in (("owner/pin-symlink", "non-regular file mode 120000"), ("owner/pin-dir-symlink", "non-directory parent 'tools'"), ("owner/cfg-symlink", "non-regular file mode 120000"), ("owner/pin-nonutf8", "invalid UTF-8 content"), ("owner/pin-wf-conflict", "conflicting CODE_MOWER_STANDALONE_REF"), ("owner/pin-shell-conflict", "workflow shell pin/override"), ("owner/pin-pip-conflict", "workflow shell pin/override"), ("owner/sha-sync", "sha_pin_requires_sha_target"), ("owner/pin-bad-shell", "unsupported shell syntax"), ("owner/pin-missing-ref", "missing CODE_MOWER_STANDALONE_REF"), ("owner/pin-dup-ref", "duplicate CODE_MOWER_STANDALONE_REF"), ("owner/pin-bad-url", "unexpected standalone repo URL"), ("owner/pin-override", "unsupported override key"), ("owner/pin-unreadable", "HTTP 500")):
            self.assertEqual(by_repo[bad_repo]["status"], "error")
            self.assertIn(token, by_repo[bad_repo]["error"])

        applied = doctor_fleet.run_fleet_upgrade(target_ref="v1.17.0", fleet_repos=["owner/full-sync", "owner/pin-up-to-date"], apply=True, builder="antigravity", gh_api=env.gh_api, env={})
        self.assertEqual((applied["summary"]["applied"], applied["summary"]["errors"]), (1, 0))
        tree_items = {e["path"]: e["content"] for e in next(b for m, ep, b in env.mutations if m == "POST" and ep == "repos/owner/full-sync/git/trees")["tree"]}
        self.assertEqual(set(tree_items), {".github/workflows/code-mower.yml", "tools/code_mower_standalone_pin.env", "code-mower.yml"})
        self.assertIn('CODE_MOWER_STANDALONE_REF="v1.17.0" # v1.17.0 release pin\n', tree_items["tools/code_mower_standalone_pin.env"])
        self.assertTrue(all(tok in tree_items["code-mower.yml"] for tok in ("builder:codex: codex  # keep comment", "builder:antigravity: antigravity", "antigravity/: antigravity", "CODE_MOWER_BUILDER:antigravity: antigravity")))

        env.mutations.clear()
        sha_applied = doctor_fleet.run_fleet_upgrade(target_ref=SHA_LATEST, fleet_repos=["owner/sha-sync"], apply=True, builder="antigravity", gh_api=env.gh_api, env={})
        self.assertEqual((sha_applied["summary"]["applied"], sha_applied["summary"]["errors"]), (1, 0))
        sha_tree = {e["path"]: e["content"] for e in next(b for m, ep, b in env.mutations if m == "POST" and ep == "repos/owner/sha-sync/git/trees")["tree"]}
        self.assertEqual(sha_tree["tools/code_mower_standalone_pin.env"], f'CODE_MOWER_STANDALONE_REF="{SHA_LATEST}"\nexport CODE_MOWER_STANDALONE_REF\n')

        env.upstream_missing.add(f"repos/{doctor_fleet.UPSTREAM_REPO}/commits/refs/tags/v1.17.0")
        with self.assertRaisesRegex(ValueError, "cannot verify target ref"):
            doctor_fleet.run_fleet_upgrade(target_ref="v1.17.0", fleet_repos=["owner/pin-only"], apply=True, builder="antigravity", gh_api=env.gh_api, env={})

    def test_worker_pool_readyz_online_version_drift_and_skip_when_absent(self) -> None:
        env = FakeFleetEnv()
        def _probe(readyz_extra: dict[str, object]):
            def _fn(url: str, _t: float) -> tuple[int, str, None]:
                body: dict[str, object] = {"schema": "code_mower.githubAppHealth.v1", "status": "ok"}
                if url.endswith("/readyz"):
                    body.update(readyz_extra)
                return 200, json.dumps(body), None
            return _fn

        # Absent worker_pool skips gracefully.
        cm_skip = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=[], target_version="2.2.0", cloud_gate_url="https://gate.example.com", gh_api=env.gh_api, http_probe=_probe({}), rules_check_fn=_OK_RULES, env={}))
        self.assertEqual((cm_skip["fleet.worker_online"].status, cm_skip["fleet.worker_version"].status), (STATUS_SKIP, STATUS_SKIP))

        # Online worker matching target version + mocked smoke passes.
        cm_ok = _cmap(doctor_fleet.run_fleet_doctor(
            fleet_repos=[], target_version="2.2.0", cloud_gate_url="https://gate.example.com", gh_api=env.gh_api,
            http_probe=_probe({"worker_pool": {"online_workers": 1, "versions": ["2.2.0"]}}),
            worker_smoke_fn=lambda _h, _t: {"ok": True, "status": "ok", "checks": [{"provider": "codex", "ok": True, "status": "ok"}, {"provider": "claude", "ok": True, "status": "ok"}]},
            rules_check_fn=_OK_RULES, env={},
        ))
        self.assertEqual((cm_ok["fleet.worker_online"].status, cm_ok["fleet.worker_version"].status, cm_ok["fleet.worker_smoke"].status), (STATUS_PASS, STATUS_PASS, STATUS_PASS))

        # 0 online workers and version drift fail; --skip-smoke skips smoke check.
        cm_fail = _cmap(doctor_fleet.run_fleet_doctor(
            fleet_repos=[], target_version="2.2.0", cloud_gate_url="https://gate.example.com", skip_smoke=True, gh_api=env.gh_api,
            http_probe=_probe({"worker_pool": {"online_workers": 0, "versions": ["2.1.0"]}}),
            rules_check_fn=_OK_RULES, env={},
        ))
        self.assertEqual((cm_fail["fleet.worker_online"].status, cm_fail["fleet.worker_version"].status, cm_fail["fleet.worker_smoke"].status), (STATUS_FAIL, STATUS_FAIL, STATUS_SKIP))
        # Local worker service status without running=True runtime evidence must fail fleet.worker_online.
        with tempfile.TemporaryDirectory() as tmp:
            (cfg := Path(tmp) / "fleet.json").write_text(json.dumps({"worker_enabled": True}), encoding="utf-8")
            cm_unv = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=[], fleet_config=cfg, target_version="2.2.0", skip_smoke=True, gh_api=env.gh_api, worker_status_fn=lambda _h, _t: {"ok": True, "healthy": True, "running": None, "version": "2.2.0"}, rules_check_fn=_OK_RULES, env={}))
            self.assertEqual((cm_unv["fleet.worker_online"].status, cm_unv["fleet.worker_version"].status), (STATUS_FAIL, STATUS_PASS))

    def test_zero_workflow_cloud_gate_policy_doctor_and_fail_closed(self) -> None:
        env = FakeFleetEnv(latest_ver="2.3.0")
        valid_policy = "version: 2\npreset: team\nlanes: [codex, claude]\ngate_publisher: cloud_app\n"
        actions_policy = "version: 2\npreset: team\nlanes: [codex, claude]\ngate_publisher: github_actions\n"
        ci_wf = "# Managed by Code Mower Cloud Gate\nname: CI (verified by Code Mower)\nenv:\n  APP_NAME: code-mower\n  REPO_REF: codemower-ai/code-mower\n  PKG: code-mower>2.0\n  CODE_MOWER_CLOUD_TOKEN: ${{ secrets.CODE_MOWER_CLOUD_TOKEN }}\njobs:\n  test:\n    runs-on: ubuntu-latest\n    env:\n      DESC: code-mower\n    steps:\n      - uses: actions/checkout@v4\n      - uses: some-org/notify@v1\n        with:\n          message: \"Checked by codemower-ai/code-mower\"\n      - run: |\n          # Removed tools/code_mower_standalone_pin.env in v2.3.0\n          python -m pip install \"code-mower==2.3.0\"\n          echo \"removed code_mower_standalone_pin.env\" >> \"$GITHUB_STEP_SUMMARY\"\n          printf \"note: tools/code_mower\\n\" | cat\n          echo \"Step 1; my_run_codex_audit_pr.sh.bak\" >> \"$GITHUB_STEP_SUMMARY\"\n          npm test # removed tools/code_mower and code_mower_standalone_pin.env\n"
        dogfood_wf = "name: Code Mower Cloud Dogfood\nenv:\n  CODE_MOWER_PACKAGE: code-mower==2.3.0\njobs:\n  upload:\n    runs-on: ubuntu-latest\n    steps:\n      - run: code-mower cloud dogfood --json\n"
        deploy_wf = "name: Deploy Cloud Gate\nenv:\n  CODE_MOWER_REF: v2.3.0\n  APP_ID: ${{ vars.CODE_MOWER_CLOUD_GATE_APP_ID }}\njobs:\n  deploy:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/checkout@v4\n        with:\n          repository: codemower-ai/code-mower\n          path: code-mower-src\n      - run: docker build -f code-mower-src/docker/gate.Dockerfile code-mower-src\n"
        base_vars = {"CODE_MOWER_DECISION_AUTHORITIES": "alice", "CODE_MOWER_OWNER_LOGIN": "alice"}

        # 1. Pure zero-workflow Cloud Gate repo (no workflows, no pin, no pyproject.toml, no Actions secrets) passes with 0 failures/warnings.
        env.add_repo("owner/zero-clean", files={".code-mower/policy.yml": valid_policy}, variables=base_vars, secrets=[])
        # 2. Pure zero-workflow Cloud Gate repo with unrelated CI / informational env values / non-audit workflows (e.g. codemower.com) also passes cleanly (#1431).
        env.add_repo(
            "owner/zero-with-ci",
            files={
                ".code-mower/policy.yml": valid_policy,
                ".github/workflows/ci.yml": ci_wf,
                ".github/workflows/code-mower-cloud-dogfood.yml": dogfood_wf,
                ".github/workflows/code-mower-cloud-gateway.yml": dogfood_wf,
                ".github/workflows/deploy-cloud-gate.yml": deploy_wf,
                ".github/workflows/security-audit-bridge.yml": ci_wf,
            },
            variables=base_vars,
            secrets=[],
        )
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            rep_ok = doctor_fleet.run_fleet_doctor(
                fleet_repos=["owner/zero-clean", "owner/zero-with-ci"],
                gh_api=env.gh_api, prune_branch_fn=env.prune_branch, pypi_fetcher=lambda _t: "2.3.0", rules_check_fn=_OK_RULES, env={}, home=home,
            )
            self.assertEqual((rep_ok.status, rep_ok.failures, rep_ok.warnings), (STATUS_PASS, 0, 0))
            cm_ok = _cmap(rep_ok)
            for slug in ("owner/zero-clean", "owner/zero-with-ci"):
                vp, cr = cm_ok[f"fleet.repo.{slug}.version_pin"], cm_ok[f"fleet.credentials.{slug}"]
                self.assertEqual((vp.status, vp.detail["mode"], vp.detail["policy_preset"]), (STATUS_PASS, "cloud_zero_workflow", "team"), slug)
                self.assertIn(".code-mower/policy.yml", vp.message)
                self.assertEqual((cr.status, cr.detail["mode"]), (STATUS_SKIP, "cloud_zero_workflow"), slug)
                self.assertFalse(any(ep == f"repos/{slug}/contents/pyproject.toml" for _, ep in env.calls), slug)

            # 3. Malformed YAML, invalid schema (never leaking raw values), unreadable HTTP 500, symlinked policy/dir, and conflicting code-mower.yml all fail closed.
            env.add_repo("owner/bad-yaml", files={".code-mower/policy.yml": "token: [s3cr3t_yaml\n"}, variables=base_vars, secrets=[])
            env.add_repo("owner/bad-schema", files={".code-mower/policy.yml": "version: 2\npreset: s3cr3t_preset\n"}, variables=base_vars, secrets=[])
            env.add_repo("owner/http-err", files={".code-mower/policy.yml": valid_policy}, variables=base_vars, secrets=[])
            env.file_errors[("owner/http-err", ".code-mower/policy.yml")] = (500, "HTTP 500")
            env.add_repo("owner/sym-policy", files={".code-mower/policy.yml": {"type": "symlink", "target": "../other.yml"}}, variables=base_vars, secrets=[])
            env.add_repo("owner/sym-deref-file", files={".code-mower/policy.yml": {**_b64(valid_policy), "type": "file", "mode": "120000"}}, variables=base_vars, secrets=[])
            env.add_repo("owner/sym-deref-dir", files={".code-mower/policy.yml": valid_policy}, variables=base_vars, secrets=[])
            env.repos["owner/sym-deref-dir"]["symlink_dirs"] = {".code-mower"}
            env.add_repo("owner/conflict-legacy-cfg", files={".code-mower/policy.yml": valid_policy, "code-mower.yml": "version: 1\n"}, variables=base_vars, secrets=[])
            # 4. gate_publisher: github_actions with zero workflows is NOT a Cloud Gate zero-workflow repo (warns on missing pin).
            env.add_repo("owner/actions-no-wf", files={".code-mower/policy.yml": actions_policy}, variables=base_vars, secrets=[])
            # 5. Hybrid repos (policy.yml + standalone pin, managed legacy workflow names, reusable uses:, or legacy env keys) enforce pin checks strictly.
            env.add_repo("owner/hybrid-pin-drift", files={".code-mower/policy.yml": valid_policy, "tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v2.2.0\n"}, variables=base_vars, secrets=[])
            env.add_repo("owner/hybrid-pin-ok", files={".code-mower/policy.yml": valid_policy, "tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v2.3.0\n"}, variables=base_vars, secrets=[])
            env.add_repo("owner/hybrid-wf-drift", files={".code-mower/policy.yml": valid_policy, ".github/workflows/code-mower.yml": 'jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v2.2.0\n    with:\n      runtime_ref: "v2.2.0"\n'}, variables=base_vars, secrets=["CODE_MOWER_APP_ID", "CODE_MOWER_APP_PRIVATE_KEY"])
            env.add_repo("owner/hybrid-legacy-wf", files={".code-mower/policy.yml": valid_policy, ".github/workflows/local-cli-audit.yml": ci_wf}, variables=base_vars, secrets=[])
            env.add_repo("owner/hybrid-codex-wf", files={".code-mower/policy.yml": valid_policy, ".github/workflows/codex-audit-labeler.yml": ci_wf}, variables=base_vars, secrets=[])
            env.add_repo("owner/hybrid-shadow-wf", files={".code-mower/policy.yml": valid_policy, ".github/workflows/antigravity-shadow-audit.yml": ci_wf}, variables=base_vars, secrets=[])
            env.add_repo("owner/hybrid-dispatch-wf", files={".code-mower/policy.yml": valid_policy, ".github/workflows/dispatch-lanes.yml": ci_wf}, variables=base_vars, secrets=[])
            env.add_repo("owner/hybrid-cloud-audit-wf", files={".code-mower/policy.yml": valid_policy, ".github/workflows/cloud-audit-ubuntu.yml": ci_wf}, variables=base_vars, secrets=[])
            env.add_repo("owner/hybrid-step-uses", files={".code-mower/policy.yml": valid_policy, ".github/workflows/ci.yml": "jobs:\n  t:\n    steps:\n      - uses: codemower-ai/code-mower@v2.2.0\n"}, variables=base_vars, secrets=[])
            env.add_repo("owner/hybrid-env-standalone", files={".code-mower/policy.yml": valid_policy, ".github/workflows/ci.yml": "jobs:\n  t:\n    env:\n      CODE_MOWER_STANDALONE_VENV: /opt/cm-venv\n"}, variables=base_vars, secrets=[])
            env.add_repo("owner/hybrid-env-embedded", files={".code-mower/policy.yml": valid_policy, ".github/workflows/ci.yml": "env:\n  CODE_MOWER_EMBEDDED_GATE: '1'\njobs:\n  t:\n    steps:\n      - run: echo ok\n"}, variables=base_vars, secrets=[])
            env.add_repo("owner/hybrid-custom-gate-name", files={".code-mower/policy.yml": valid_policy, ".github/workflows/custom-gate.yml": "name: Code Mower gate\njobs:\n  g:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo gate\n"}, variables=base_vars, secrets=[])
            env.add_repo("owner/hybrid-custom-gate-job", files={".code-mower/policy.yml": valid_policy, ".github/workflows/my-checks.yml": "jobs:\n  g:\n    name: code-mower/gate\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo gate\n"}, variables=base_vars, secrets=[])
            env.add_repo("owner/hybrid-custom-runner", files={".code-mower/policy.yml": valid_policy, ".github/workflows/my-audit.yml": "jobs:\n  a:\n    runs-on: [self-hosted, code-mower-audit]\n    steps:\n      - run: echo audit\n"}, variables=base_vars, secrets=[])
            env.add_repo("owner/hybrid-custom-runner-map", files={".code-mower/policy.yml": valid_policy, ".github/workflows/my-lane.yml": "jobs:\n  a:\n    runs-on:\n      labels: [self-hosted, code-mower-lane]\n    steps:\n      - run: echo lane\n"}, variables=base_vars, secrets=[])
            env.add_repo("owner/hybrid-renamed-dispatch-title", files={".code-mower/policy.yml": valid_policy, ".github/workflows/my-dispatch.yml": "name: Dispatch lanes\njobs:\n  d:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo dispatch\n"}, variables=base_vars, secrets=[])
            env.add_repo("owner/hybrid-renamed-dispatch-env", files={".code-mower/policy.yml": valid_policy, ".github/workflows/my-scheduler.yml": "name: Custom Scheduler\njobs:\n  d:\n    runs-on: ubuntu-latest\n    env:\n      CODE_MOWER_BUILDER_LANES_JSON: '[]'\n    steps:\n      - run: echo dispatch\n"}, variables=base_vars, secrets=[])
            env.add_repo("owner/hybrid-hosted-bridge-wf", files={".code-mower/policy.yml": valid_policy, ".github/workflows/devin-audit-bridge.yml": ci_wf}, variables=base_vars, secrets=[])
            env.add_repo("owner/hybrid-hosted-bridge-renamed", files={".code-mower/policy.yml": valid_policy, ".github/workflows/requeue-review.yml": "name: Custom Requeue\njobs:\n  requeue:\n    runs-on: ubuntu-latest\n    steps:\n      - name: Requeue Devin hosted review\n        env:\n          PR_NUMBER: '1'\n          EXPECTED_HEAD_SHA: ''\n          NEEDS_LABEL: needs-devin-audit\n        run: echo ok\n"}, variables=base_vars, secrets=[])
            env.add_repo("owner/hybrid-inline-standalone-pin", files={".code-mower/policy.yml": valid_policy, ".github/workflows/ci.yml": "jobs:\n  t:\n    steps:\n      - run: CODE_MOWER_STANDALONE_REF=v2.2.0 ./run.sh\n"}, variables=base_vars, secrets=[])
            env.add_repo(
                "owner/hybrid-many-wf",
                files={
                    ".code-mower/policy.yml": valid_policy,
                    ".github/workflows/dispatch-lanes.yml": ci_wf,
                    ".github/workflows/lane-mac-runner.yml": ci_wf,
                    ".github/workflows/local-cli-audit.yml": ci_wf,
                    ".github/workflows/codex-audit-labeler.yml": ci_wf,
                    ".github/workflows/cloud-audit-ubuntu.yml": ci_wf,
                },
                variables=base_vars,
                secrets=[],
            )
            env.add_repo("owner/no-policy-no-wf", files={".github/workflows/ci.yml": ci_wf}, variables=base_vars, secrets=[])

            rep_mix = doctor_fleet.run_fleet_doctor(
                fleet_repos=[
                    "owner/bad-yaml", "owner/bad-schema", "owner/http-err", "owner/sym-policy", "owner/sym-deref-file", "owner/sym-deref-dir", "owner/conflict-legacy-cfg",
                    "owner/actions-no-wf", "owner/hybrid-pin-drift", "owner/hybrid-pin-ok", "owner/hybrid-wf-drift",
                    "owner/hybrid-legacy-wf", "owner/hybrid-codex-wf", "owner/hybrid-shadow-wf", "owner/hybrid-dispatch-wf", "owner/hybrid-cloud-audit-wf",
                    "owner/hybrid-step-uses", "owner/hybrid-env-standalone", "owner/hybrid-env-embedded",
                    "owner/hybrid-custom-gate-name", "owner/hybrid-custom-gate-job", "owner/hybrid-custom-runner", "owner/hybrid-custom-runner-map",
                    "owner/hybrid-renamed-dispatch-title", "owner/hybrid-renamed-dispatch-env",
                    "owner/hybrid-hosted-bridge-wf", "owner/hybrid-hosted-bridge-renamed", "owner/hybrid-inline-standalone-pin",
                    "owner/hybrid-many-wf", "owner/no-policy-no-wf",
                ],
                gh_api=env.gh_api, prune_branch_fn=env.prune_branch, pypi_fetcher=lambda _t: "2.3.0", rules_check_fn=_OK_RULES, env={}, home=home,
            )
            # 6. Snapshot consistency: a legacy workflow introduced at the policy commit SHA must fail closed (never false PASS).
            env.add_repo("owner/race-wf", files={".code-mower/policy.yml": valid_policy}, variables=base_vars, secrets=[])
            def _racing_gh_api(endpoint: str, **kw):
                if endpoint == f"repos/owner/race-wf/contents/.github/workflows?ref={'1' * 40}":
                    return [{"type": "file", "path": ".github/workflows/local-cli-audit.yml"}], 200, None
                return env.gh_api(endpoint, **kw)
            cm_race = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=["owner/race-wf"], gh_api=_racing_gh_api, prune_branch_fn=env.prune_branch, pypi_fetcher=lambda _t: "2.3.0", rules_check_fn=_OK_RULES, env={}, home=home))
            self.assertEqual(cm_race["fleet.repo.owner/race-wf.version_pin"].status, STATUS_FAIL)
            self.assertIn("changed during inspection", cm_race["fleet.repo.owner/race-wf.version_pin"].message)
        self.assertNotIn("s3cr3t", json.dumps(rep_mix.as_dict()))
        cm = _cmap(rep_mix)
        for bad in ("owner/bad-yaml", "owner/bad-schema", "owner/http-err", "owner/sym-policy", "owner/sym-deref-file", "owner/sym-deref-dir", "owner/conflict-legacy-cfg"):
            self.assertEqual(cm[f"fleet.repo.{bad}.version_pin"].status, STATUS_FAIL, bad)
            self.assertIn(".code-mower/policy.yml", cm[f"fleet.repo.{bad}.version_pin"].message, bad)
        self.assertIn("ambiguous repo configuration", cm["fleet.repo.owner/conflict-legacy-cfg.version_pin"].message)
        actions_vp = cm["fleet.repo.owner/actions-no-wf.version_pin"]
        self.assertEqual((actions_vp.status, actions_vp.detail["mode"], actions_vp.detail["gate_publisher"]), (STATUS_WARN, "policy_v2_unpinned", "github_actions"))
        self.assertIn("gate_publisher=github_actions", actions_vp.message)
        self.assertEqual(cm["fleet.repo.owner/hybrid-pin-drift.version_pin"].status, STATUS_FAIL)
        self.assertIn("drift", cm["fleet.repo.owner/hybrid-pin-drift.version_pin"].message)
        self.assertEqual(cm["fleet.repo.owner/hybrid-pin-ok.version_pin"].status, STATUS_PASS)
        self.assertNotEqual(cm["fleet.repo.owner/hybrid-pin-ok.version_pin"].detail.get("mode"), "cloud_zero_workflow")
        self.assertEqual(cm["fleet.repo.owner/hybrid-wf-drift.version_pin"].status, STATUS_FAIL)
        leg_vp = cm["fleet.repo.owner/hybrid-legacy-wf.version_pin"]
        self.assertEqual((leg_vp.status, leg_vp.detail["mode"], leg_vp.detail["policy_preset"], leg_vp.detail["gate_publisher"]), (STATUS_WARN, "cloud_hybrid_legacy_workflows", "team", "cloud_app"))
        self.assertEqual(leg_vp.detail["legacy_workflows"], [".github/workflows/local-cli-audit.yml"])
        self.assertIn("local-cli-audit.yml", leg_vp.message)
        self.assertIn("manually", leg_vp.remediation or "")
        self.assertNotIn("--to-zero-workflow", leg_vp.remediation or "")
        self.assertIn("code-mower upgrade --to-zero-workflow --apply", cm["fleet.repo.owner/hybrid-codex-wf.version_pin"].remediation or "")
        self.assertEqual(cm["fleet.credentials.owner/hybrid-legacy-wf"].status, STATUS_FAIL)
        for warn_slug in (
            "owner/hybrid-codex-wf", "owner/hybrid-shadow-wf", "owner/hybrid-dispatch-wf", "owner/hybrid-cloud-audit-wf",
            "owner/hybrid-step-uses", "owner/hybrid-env-standalone", "owner/hybrid-env-embedded",
            "owner/hybrid-custom-gate-name", "owner/hybrid-custom-gate-job", "owner/hybrid-custom-runner", "owner/hybrid-custom-runner-map",
            "owner/hybrid-renamed-dispatch-title", "owner/hybrid-renamed-dispatch-env",
            "owner/hybrid-hosted-bridge-wf", "owner/hybrid-hosted-bridge-renamed", "owner/hybrid-inline-standalone-pin",
        ):
            wchk = cm[f"fleet.repo.{warn_slug}.version_pin"]
            self.assertEqual((wchk.status, wchk.detail.get("mode")), (STATUS_WARN, "cloud_hybrid_legacy_workflows"), warn_slug)
            self.assertTrue(wchk.detail.get("legacy_workflows"), warn_slug)
        many_vp = cm["fleet.repo.owner/hybrid-many-wf.version_pin"]
        self.assertEqual((many_vp.status, many_vp.detail["mode"]), (STATUS_WARN, "cloud_hybrid_legacy_workflows"))
        self.assertIn("(+1 more)", many_vp.message)
        self.assertIn("--to-zero-workflow --apply", many_vp.remediation or "")
        self.assertIn("manually", many_vp.remediation or "")
        self.assertEqual(len(many_vp.detail["legacy_workflows"]), 5)
        ctrl_vp = doctor_fleet._evaluate_pins("owner/ctrl", [], {}, "2.3.0", SHA_LATEST, policy_spec_obj=doctor_fleet.policy_spec.load_policy_spec_text(valid_policy), legacy_workflows=[".github/workflows/bad\x1bname\n.yml"])
        self.assertEqual(ctrl_vp.detail["legacy_workflows"], [".github/workflows/badname.yml"])
        plain_vp = cm["fleet.repo.owner/no-policy-no-wf.version_pin"]
        self.assertEqual((plain_vp.status, plain_vp.message), (STATUS_WARN, "no Code Mower workflow or standalone pin found"))
        deep_runs_on: dict[str, object] = {"labels": "code-mower-audit"}
        for _ in range(1500):
            deep_runs_on = {"labels": deep_runs_on}
        self.assertFalse(doctor_fleet._runs_on_has_cm_label(deep_runs_on))

    def test_fleet_upgrade_zero_workflow_cloud_gate_repos(self) -> None:
        env = FakeFleetEnv(latest_ver="2.3.0")
        valid_policy = "version: 2\npreset: solo\nlanes: [codex, claude]\n"
        actions_policy = "version: 2\npreset: team\nlanes: [codex, claude]\ngate_publisher: github_actions\n"
        ci_wf = "jobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/checkout@v4\n"

        env.add_repo("owner/zero-bare", files={".code-mower/policy.yml": valid_policy})
        env.add_repo("owner/zero-ci", files={".code-mower/policy.yml": valid_policy, ".github/workflows/ci.yml": ci_wf})
        env.add_repo("owner/zero-bad-policy", files={".code-mower/policy.yml": "version: 1\n"})
        env.add_repo("owner/zero-sym-policy", files={".code-mower/policy.yml": {**_b64(valid_policy), "type": "file", "mode": "120000"}})
        env.add_repo("owner/zero-conflict-cfg", files={".code-mower/policy.yml": valid_policy, "code-mower.yml": "version: 1\n"})
        env.add_repo("owner/zero-actions-pub", files={".code-mower/policy.yml": actions_policy})
        env.add_repo("owner/zero-plus-legacy", files={".code-mower/policy.yml": valid_policy, ".github/workflows/local-cli-audit.yml": ci_wf})
        env.add_repo("owner/zero-plus-shell-pin", files={".code-mower/policy.yml": valid_policy, ".github/workflows/ci.yml": "jobs:\n  t:\n    steps:\n      - run: CODE_MOWER_STANDALONE_REF=v2.2.0 ./run.sh\n"})
        env.add_repo("owner/hybrid-pin", files={".code-mower/policy.yml": valid_policy, "tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v2.2.0\n"})

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            dry = doctor_fleet.run_fleet_upgrade(
                target_ref="v2.3.0",
                fleet_repos=[
                    "owner/zero-bare", "owner/zero-ci", "owner/zero-bad-policy", "owner/zero-sym-policy",
                    "owner/zero-conflict-cfg", "owner/zero-actions-pub", "owner/zero-plus-legacy",
                    "owner/zero-plus-shell-pin", "owner/hybrid-pin",
                ],
                apply=False, gh_api=env.gh_api, env={}, home=home,
            )
            by_repo = {r["repo"]: r for r in dry["repos"]}
            for slug in ("owner/zero-bare", "owner/zero-ci"):
                self.assertEqual((by_repo[slug]["status"], by_repo[slug].get("mode"), by_repo[slug]["applied"]), ("up_to_date", "cloud_zero_workflow", False), slug)
            self.assertIn("up_to_date owner/zero-bare (zero-workflow Cloud Gate)", doctor_fleet.render_fleet_upgrade_text(dry))
            self.assertEqual(by_repo["owner/zero-bad-policy"]["status"], "error")
            self.assertIn("invalid policy spec", by_repo["owner/zero-bad-policy"]["error"])
            self.assertEqual(by_repo["owner/zero-sym-policy"]["status"], "error")
            self.assertIn("non-regular file mode 120000", by_repo["owner/zero-sym-policy"]["error"])
            self.assertEqual(by_repo["owner/zero-conflict-cfg"]["status"], "error")
            self.assertIn("ambiguous repo configuration", by_repo["owner/zero-conflict-cfg"]["error"])
            for non_thin in ("owner/zero-actions-pub", "owner/zero-plus-legacy", "owner/zero-plus-shell-pin"):
                self.assertEqual(by_repo[non_thin]["status"], "non_thin_or_missing", non_thin)
            self.assertEqual(by_repo["owner/hybrid-pin"]["status"], "needs_upgrade")

            # Apply mode on pure zero-workflow repos makes zero git mutations and exits cleanly as up_to_date.
            applied = doctor_fleet.run_fleet_upgrade(
                target_ref="v2.3.0", fleet_repos=["owner/zero-bare", "owner/zero-ci"],
                apply=True, builder="antigravity", gh_api=env.gh_api, env={}, home=home,
            )
            self.assertEqual((applied["summary"]["up_to_date"], applied["summary"]["applied"], applied["summary"]["errors"], env.mutations), (2, 0, 0, []))

    def test_custom_workflow_direct_audit_commands_and_separator_standalone_assigns(self) -> None:
        def _wf(run_cmd: str) -> dict[str, object]:
            return {"jobs": {"t": {"runs-on": "ubuntu-latest", "steps": [{"run": run_cmd}]}}}
        for positive in (
            "set -euo pipefail; CODE_MOWER_STANDALONE_REF=v2.2.0 ./run.sh",
            "x=${FOO#bar}; CODE_MOWER_STANDALONE_REF=v2.2.0 ./run.sh",
            "x=${#FOO} && export CODE_MOWER_STANDALONE_REF=v2.2.0",
            "echo $((1 << 2)); code-mower codex-audit --pr 1",
            "((a = 1 << 2))\nCODE_MOWER_STANDALONE_REF=v2.2.0 ./run.sh",
            "FOO=${{ github.sha }} CODE_MOWER_STANDALONE_REF=v2.2.0 ./run.sh",
            "PR=${{ inputs.pr || '1' }} code-mower codex-audit --pr \"$PR\"",
            "bash <<'EOF'\ncode-mower codex-audit --pr 1\nEOF",
            "env FOO=1 /bin/bash -eu <<EOF\nCODE_MOWER_STANDALONE_REF=v2.2.0 ./run.sh\nEOF",
            'bash -c "code-mower codex-audit --pr 1"',
            'sh -ec "CODE_MOWER_STANDALONE_REF=v2.2.0 ./run.sh"',
            "CODE_MOWER_STANDALONE_ARGS=(a b)",
            "args=($(code-mower codex-audit --pr 1))",
            'echo "$(code-mower codex-audit --pr 1)"',
            "PR=$(git rev-parse HEAD) code-mower codex-audit --pr 1",
            "cat <<'EOF' | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<EOF | sed 's/a|b/c/' | sh -eu\nCODE_MOWER_STANDALONE_REF=v2.2.0 ./run.sh\nEOF",
            'echo "$((1 << 2))" && code-mower codex-audit --pr 1',
            "{ code-mower codex-audit --pr 1; }",
            "timeout 300 env FOO=1 code-mower claude-audit --pr 1",
            "timeout 300 CODE_MOWER_STANDALONE_REF=v2.2.0 ./run.sh",
            "cat <<EOF\nResult: $(code-mower codex-audit --pr 1)\nEOF",
            "out=`code-mower codex-audit --pr 1`",
            'echo "`code-mower claude-audit --pr 1`"',
            "code-mower >out.log codex-audit --pr 1",
            "code-mower>out.log codex-audit --pr 1",
            "code-mower &>out.log codex-audit --pr 1",
            "code-mower&>>out.log codex-audit --pr 1",
            "cat <<'DATA'; cat <<'EXEC' | bash\nhello\nDATA\ncode-mower codex-audit --pr 1\nEXEC",
            "cat <<'EOF' |\ncode-mower codex-audit --pr 1\nEOF\n  bash",
            "cat <<'EOF' \\\n  | bash\ncode-mower codex-audit --pr 1\nEOF",
            "<<'EOF' bash\ncode-mower codex-audit --pr 1\nEOF",
            "while code-mower codex-audit --pr 1; do break; done",
            "until CODE_MOWER_STANDALONE_REF=v2.2.0 ./run.sh; do sleep 1; done",
            ">out.log code-mower codex-audit --pr 1",
            "cat <<EOF\n$(\n  code-mower codex-audit --pr 1\n)\nEOF",
            "bash -s arg1 <<'EOF'\ncode-mower codex-audit --pr 1\nEOF",
            "cd subdir && export CODE_MOWER_STANDALONE_REF=v2.2.0",
            "false || env FOO=1 CODE_MOWER_STANDALONE_PATH=/opt/cm ./run.sh",
            "echo hi | CODE_MOWER_STANDALONE_REF=v2.2.0 ./run.sh",
            "if true; then CODE_MOWER_STANDALONE_REF=v2.2.0 ./run.sh; fi",
            "code-mower codex-audit --pr 1",
            "code-mower local-llm audit --pr 1",
            "timeout 300 code-mower claude-audit --pr 1",
            "cd repo && /opt/venv/bin/code-mower claude-audit --pr 1",
            "python3 -u -m code_mower codex-audit --pr 1",
            "python -m code_mower.claude_audit_pr --pr 1",
            "python3 tools/codex_audit_pr.py --pr 1",
            "bash -e -o pipefail tools/run_codex_audit_pr.sh",
            "./tools/run_claude_audit_pr.sh",
            "./tools/run_antigravity_audit_pr.sh --pr 1",
            "uv run --frozen code-mower codex-audit --pr 1",
            "pipx run code-mower==2.3.0 codex-audit --pr 1",
            "code-mower \\\n  codex-audit --pr 1",
            "cat <<'EOF'\nit's a note\nEOF\ncode-mower codex-audit --pr 1",
            'set -e; CODE_MOWER_STANDALONE_REF=v2.2.0 ./run.sh "unclosed',
            "timeout 300 bash <<'EOF'\ncode-mower codex-audit --pr 1\nEOF",
            "timeout -s TERM -k 5 300 env -u FOO BAR=1 /bin/bash -eu <<'EOF'\nCODE_MOWER_STANDALONE_REF=v2.2.0 ./run.sh\nEOF",
            "gtimeout 60 sh -s arg1 <<'EOF'\ncode-mower claude-audit --pr 1\nEOF",
            "cat <<'EOF' | timeout 300 env FOO=1 bash\ncode-mower codex-audit --pr 1\nEOF",
            "code-mower <&0 codex-audit --pr 1",
            "code-mower 3<&- codex-audit --pr 1",
            "bash <&3 <<'EOF'\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' |& bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' |&\ncode-mower codex-audit --pr 1\nEOF\n  bash",
            "cat <<'EOF' <&0 |& timeout 300 bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash <<< 'code-mower codex-audit --pr 1'",
            'sh 0<<<"CODE_MOWER_STANDALONE_REF=v2.2.0 ./run.sh"',
            "zsh <<< $'echo \\'ok\\'\\ncode-mower codex-audit --pr 1'",
            "dash <<< $'code-mower\\x20claude-audit --pr 1'",
            "timeout 300 env FOO=1 bash -eu <<< $'echo ok\\nCODE_MOWER_STANDALONE_REF=v2.2.0 ./run.sh'",
            "bash -s 3 <<< 'code-mower codex-audit --pr 1'",
            "bash < /dev/null <<< 'code-mower codex-audit --pr 1'",
            "bash <<< 'echo ok' <<< 'code-mower codex-audit --pr 1'",
            "bash <<< 'code-mower codex-audit --pr 1' 3< /dev/null 3<&0",
            "<<< 'code-mower codex-audit --pr 1' bash",
            "bash <<< 'code-mower codex-audit --pr 1' <&0",
            "bash <<< 'code-mower codex-audit --pr 1' 0<&0 0>&0",
            "bash <<'EOF' <&0\ncode-mower codex-audit --pr 1\nEOF",
            "bash <<'A' <<'B'\necho ok\nA\ncode-mower codex-audit --pr 1\nB",
            "bash -O extglob <<< 'code-mower codex-audit --pr 1'",
            "bash -euo pipefail <<< 'code-mower codex-audit --pr 1'",
            "bash -eO extglob -c 'code-mower codex-audit --pr 1'",
            "bash +O extglob --rcfile /tmp/rc <<'EOF'\ncode-mower codex-audit --pr 1\nEOF",
            "bash --init-file /tmp/rc -c 'code-mower codex-audit --pr 1'",
            "FOO=$((1 << 2)) bash <<'EOF'\ncode-mower codex-audit --pr 1\nEOF",
            "bash -s $((1 << 2)) <<'EOF'\ncode-mower codex-audit --pr 1\nEOF",
            "bash -n +n <<< 'code-mower codex-audit --pr 1'",
            "bash -o noexec +o noexec <<< 'code-mower codex-audit --pr 1'",
            "bash 3<<< 'code-mower codex-audit --pr 1' <&3",
            "bash 3<<'EOF' <&3\ncode-mower codex-audit --pr 1\nEOF",
            "bash <<< 'code-mower codex-audit --pr 1' 3<&0 < /dev/null <&3",
            "cat <<'EOF' | bash 3<&0 < /dev/null <&3\ncode-mower codex-audit --pr 1\nEOF",
            "bash <<< 'code-mower codex-audit --pr 1' 0<&0-",
            "bash <<< 'code-mower codex-audit --pr 1' < /dev/stdin",
            "bash 3<<< 'code-mower codex-audit --pr 1' < /dev/fd/3",
            "bash <<'EOF' < /proc/self/fd/0\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | bash < /dev/stdin\ncode-mower codex-audit --pr 1\nEOF",
            "bash <<< $'echo ok\\cJcode-mower codex-audit --pr 1'",
            "bash /dev/stdin <<< 'code-mower codex-audit --pr 1'",
            "bash - <<< 'code-mower codex-audit --pr 1'",
            "bash 3<<< 'code-mower codex-audit --pr 1' /dev/fd/3",
            "bash 3<<'EOF' /proc/self/fd/3\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | bash /dev/stdin\ncode-mower codex-audit --pr 1\nEOF",
            "cat /dev/fd/3 3<<'EOF' | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat - <<'EOF' | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' &>/dev/stdout | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' &>>/dev/fd/1 | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | tee /dev/fd/3 3>&1 >/dev/null | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | tee -a -- /proc/self/fd/3 3>&1 1>&2 | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | tee /dev/stderr 2>&1 >/dev/null | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | timeout 300 env FOO=1 tee /dev/fd/3 3>&1- | bash\ncode-mower codex-audit --pr 1\nEOF",
            "tee /dev/fd/3 <<'EOF' 3>&1 >/dev/null | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | tee -- --help /dev/fd/3 3>&1 >/dev/null | bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash -n +n -c 'cat' <<'EOF' | bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash -nv <<'EOF' 2>&1 | bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash -nv <<'EOF' 2>&1 >/dev/null | bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash -nv <<'EOF' |& bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash -nv <<'EOF' 2>/dev/null |& bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | tee /dev/fd/3 3>&1 >/dev/null |& bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash -Dv <<'EOF' 2>&1 | bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash -nv /dev/fd/3 3<<'EOF' 2>&1 | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | zsh --noexec --verbose 2>&1 | bash\ncode-mower codex-audit --pr 1\nEOF",
            "zsh -n --exec <<'EOF' | bash\ncode-mower codex-audit --pr 1\nEOF",
            "zsh -n -oexec <<'EOF' | bash\ncode-mower codex-audit --pr 1\nEOF",
            "zsh -onoglob <<'EOF' | bash\ncode-mower codex-audit --pr 1\nEOF",
            "zsh -n -o exec -c 'cat' <<'EOF' | bash\ncode-mower codex-audit --pr 1\nEOF",
        ):
            self.assertTrue(doctor_fleet._workflow_has_cm_invocation(_wf(positive)), positive)
        for negative in (
            "code-mower cloud dogfood --json",
            "code-mower calibration bench --list --json",
            "code-mower local-llm probe --json",
            "code-mower local-llm profiles",
            "code-mower local-llm bakeoff --json",
            "python -m code_mower local-llm probe",
            'python -m pip install "code-mower==2.3.0"',
            'echo "Step 1; CODE_MOWER_STANDALONE_REF=v1.0.0; code-mower codex-audit"',
            'echo "Step 1; my_run_codex_audit_pr.sh.bak" >> "$GITHUB_STEP_SUMMARY"',
            'echo "" CODE_MOWER_STANDALONE_REF=v1.0.0',
            'echo ";" CODE_MOWER_STANDALONE_REF=v1.0.0',
            'echo ";" code-mower codex-audit --pr 1',
            "npm test # ; CODE_MOWER_STANDALONE_REF=v1.0.0 && code-mower codex-audit",
            "python3 -c 'print(\"codex-audit\")'",
            "cat <<'EOF'\nit's just a heredoc\ncode-mower codex-audit --pr 1\nCODE_MOWER_STANDALONE_REF=v2.2.0 ./run.sh\nEOF\nnpm test",
            "cat <<-EOF\n\tcode-mower claude-audit --pr 1\n\tEOF\nnpm test",
            'echo "usage:\ncode-mower codex-audit --pr 1\nCODE_MOWER_STANDALONE_REF=v2.2.0 ./run.sh\n"',
            "echo 'usage:\ncode-mower claude-audit --pr 1\n'",
            'args=(foo code-mower codex-audit --pr 1)\necho "${args[@]}"',
            'cmds=(\n  code-mower\n  codex-audit\n)\nnpm test',
            'bash -c "echo ok"',
            "echo $(date) code-mower codex-audit --pr 1",
            "echo '$(code-mower codex-audit --pr 1)'",
            'echo "\\$(code-mower codex-audit --pr 1)"',
            "cat <<'EOF' | grep foo\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' || bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF'\nResult: $(code-mower codex-audit --pr 1)\nEOF",
            "cat <<EOF\nResult: \\$(code-mower codex-audit --pr 1)\nEOF",
            "bash <<'OUTER'\ncat <<'INNER'\ncode-mower codex-audit --pr 1\nINNER\necho ok\nOUTER",
            "echo '`code-mower codex-audit --pr 1`'",
            "bash script.sh <<'EOF'\ncode-mower codex-audit --pr 1\nEOF",
            "bash -c 'cat' <<'EOF'\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EXEC' | bash; cat <<'DATA'\necho ok\nEXEC\ncode-mower codex-audit --pr 1\nDATA",
            "cat <<'EOF' |\ncode-mower codex-audit --pr 1\nEOF\n  grep foo",
            "bash <<'EOF' script.sh\ncode-mower codex-audit --pr 1\nEOF",
            "bash <<'EOF' -c 'cat'\ncode-mower codex-audit --pr 1\nEOF",
            "timeout 300 bash script.sh <<'EOF'\ncode-mower codex-audit --pr 1\nEOF",
            "timeout 300 bash -c 'cat' <<'EOF'\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' |& grep foo\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<< 'code-mower codex-audit --pr 1'",
            "cat <<< 'code-mower codex-audit --pr 1' | bash",
            "bash 3<<< 'code-mower codex-audit --pr 1'",
            "bash script.sh <<< 'code-mower codex-audit --pr 1'",
            "bash -c 'cat' <<< 'code-mower codex-audit --pr 1'",
            "bash '0'<<< 'code-mower codex-audit --pr 1'",
            "bash <<< 'code-mower codex-audit --pr 1' < /dev/null",
            "bash <<< 'code-mower codex-audit --pr 1' 0< /dev/null",
            "bash <<< 'code-mower codex-audit --pr 1' <<'EOF'\necho ok\nEOF",
            "bash <<< 'code-mower codex-audit --pr 1' 0<<'EOF'\necho ok\nEOF",
            "bash <<< 'code-mower codex-audit --pr 1' <&3",
            "bash <<< 'code-mower codex-audit --pr 1' 0<&3",
            "bash <<< 'code-mower codex-audit --pr 1' <<< 'echo ok'",
            "bash <<< 'code-mower codex-audit --pr 1' -s 3 < /dev/null",
            'bash <<< "bash <<< \\"bash <<< \\\\\\"code-mower codex-audit --pr 1\\\\\\"\\""',
            "bash <<< 'code-mower codex-audit --pr 1' 0>out.log",
            "bash <<< 'code-mower codex-audit --pr 1' 0>&2",
            "bash 3<<'EOF'\ncode-mower codex-audit --pr 1\nEOF",
            "bash <<'EOF' < /dev/null\ncode-mower codex-audit --pr 1\nEOF",
            "bash <<'EOF' <<< 'echo ok'\ncode-mower codex-audit --pr 1\nEOF",
            "bash <<'A' <<'B'\ncode-mower codex-audit --pr 1\nA\necho ok\nB",
            "cat <<'EOF' | bash < /dev/null\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' < /dev/null | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | cat < /dev/null | bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash --rcfile /tmp/rc script.sh <<< 'code-mower codex-audit --pr 1'",
            "bash -n <<< 'code-mower codex-audit --pr 1'",
            "bash --noexec <<'EOF'\ncode-mower codex-audit --pr 1\nEOF",
            "sh -euo noexec <<< 'code-mower codex-audit --pr 1'",
            "bash -n -c 'code-mower codex-audit --pr 1'",
            "bash -s tools/run_codex_audit_pr.sh <<< 'echo ok'",
            "bash <<< 'code-mower codex-audit --pr 1' 3<&0-",
            "bash <<< $'echo ok\\0\\ncode-mower codex-audit --pr 1'",
            "bash <<< $'echo ok\\x00\\ncode-mower codex-audit --pr 1'",
            "bash <<< $'echo ok\\u0000\\ncode-mower codex-audit --pr 1'",
            "bash <<< $'echo ok\\c@\\ncode-mower codex-audit --pr 1'",
            "bash <<< 'code-mower codex-audit --pr 1' < /dev/fd/3",
            "cat <<'EOF' > /dev/null | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' 1>&2 | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' >&2 |& bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' >&- | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | tee /dev/null > /dev/null | bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash /dev/fd/3 <<< 'code-mower codex-audit --pr 1'",
            "bash -- - <<< 'code-mower codex-audit --pr 1'",
            "cat file.txt <<'EOF' | bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash -D <<< 'code-mower codex-audit --pr 1'",
            "bash --dump-strings <<< 'code-mower codex-audit --pr 1'",
            "bash --version <<< 'code-mower codex-audit --pr 1'",
            "bash --help -c 'code-mower codex-audit --pr 1'",
            "bash -n <<'EOF' | bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash --noexec <<'EOF' | bash\ncode-mower codex-audit --pr 1\nEOF",
            "sh -o noexec <<'EOF' | bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash -D <<'EOF' | bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash --dump-strings <<'EOF' | bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash --version <<'EOF' | bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash --help <<'EOF' | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | bash -n | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | timeout 300 bash --noexec | bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash -n -c 'cat' <<'EOF' | bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash -nv <<'EOF' | bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash -n -v +v <<'EOF' 2>&1 | bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash -nv -c 'cat' <<'EOF' 2>&1 | bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash --version -v <<'EOF' 2>&1 | bash\ncode-mower codex-audit --pr 1\nEOF",
            "zsh -nv --noverbose <<'EOF' 2>&1 | bash\ncode-mower codex-audit --pr 1\nEOF",
            "zsh +o exec <<'EOF' | bash\ncode-mower codex-audit --pr 1\nEOF",
            "zsh -onoexec <<'EOF' | bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash -nv <<'EOF' 2>&1 >/dev/null |& bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | tee /dev/stderr 2>&1 >/dev/null |& bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | tee /dev/fd/2 2>&1 >/dev/null |& bash\ncode-mower codex-audit --pr 1\nEOF",
            "bash /dev/fd/2 2<<'EOF' |& cat\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | tee --help | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | tee --version /dev/fd/3 3>&1 >/dev/null | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | tee /dev/fd/3 --help 3>&1 >/dev/null | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | tee /dev/stdout >/dev/null | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | tee /dev/fd/3 >/dev/null 3>&1 | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | tee /dev/fd/3 3>&1 3>&- >/dev/null | bash\ncode-mower codex-audit --pr 1\nEOF",
            "cat <<'EOF' | tee /dev/fd/3 3>&1 >/dev/null < /dev/null | bash\ncode-mower codex-audit --pr 1\nEOF",
        ):
            self.assertFalse(doctor_fleet._workflow_has_cm_invocation(_wf(negative)), negative)
        t0 = time.monotonic()
        self.assertFalse(doctor_fleet._workflow_has_cm_invocation(_wf("echo ${{ " + "a" * 50000)))
        self.assertFalse(doctor_fleet._workflow_has_cm_invocation(_wf("cat <<EOF\n" + "$(" * 10000 + "\nEOF")))
        self.assertFalse(doctor_fleet._workflow_has_cm_invocation(_wf("cat " + "<<a " * 3000 + "\na")))
        self.assertFalse(doctor_fleet._workflow_has_cm_invocation(_wf("echo $((" + "(" * 10000 + "1" + ")" * 10000 + "))")))
        self.assertFalse(doctor_fleet._workflow_has_cm_invocation(_wf("echo " + "a" * 20000 + " (" * 2000)))
        self.assertLess(time.monotonic() - t0, 0.5)

    def test_worker_host_isolation_and_ssh_token_sanitization(self) -> None:
        secret = "cmw-doctor-secret-999"
        seen_envs: list[object] = []

        def _fake_sub(cmd: object, *_a: object, **kw: object) -> subprocess.CompletedProcess[str]:
            seen_envs.append(kw.get("env"))
            is_smoke = isinstance(cmd, list) and any("smoke" in str(x) for x in cmd)
            payload = {"schema_version": worker_service.SCHEMA_VERSION, "action": "smoke", "host": "mac-mini.local", "ok": True, "checks": [{"provider": "codex", "ok": True, "status": "ok"}]} if is_smoke else {"schema_version": worker_service.SCHEMA_VERSION, "action": "service.status", "host": "mac-mini.local", "ok": True, "healthy": True, "running": True, "version": "3.2.0"}
            return subprocess.CompletedProcess(["ssh"], 0, stdout=json.dumps(payload), stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with self.assertRaisesRegex(ValueError, "worker_host must not be empty"):
                doctor_fleet.run_fleet_doctor(fleet_repos=[], worker_host="  ", target_version="3.2.0", offline=True, rules_check_fn=_OK_RULES, env={"HOME": str(home)}, home=home)

            with patch.object(subprocess, "run", side_effect=_fake_sub):
                rep = doctor_fleet.run_fleet_doctor(
                    fleet_repos=[], cloud_gate_url="https://gate.example.com", worker_host="mac-mini.local",
                    target_version="3.2.0", skip_smoke=False, env={"HOME": str(home), worker.WORKER_TOKEN_ENV_KEY: secret}, home=home,
                    rules_check_fn=_OK_RULES, gh_api=lambda *_a, **_kw: (None, 404, None),
                    runner_status_fn=lambda *_a, **_kw: self.fail("worker_host must not trigger legacy runners probe"),
                    http_probe=lambda _u, _t: (200, json.dumps({"schema": doctor_fleet.CLOUD_GATE_HEALTH_SCHEMA, "status": "ok", "version": "3.2.0", "worker_pool": {"online_workers": 1, "versions": ["3.2.0"]}}), None),
                )
            by_name = _cmap(rep)
            self.assertEqual((by_name["fleet.worker_host"].status, by_name["fleet.worker_smoke"].status, len(seen_envs)), (STATUS_PASS, STATUS_PASS, 2))
            for e in seen_envs:
                self.assertIsInstance(e, dict)
                assert isinstance(e, dict)
                self.assertEqual((e.get("HOME"), worker.WORKER_TOKEN_ENV_KEY in e), (str(home), False))

            # Local smoke probe keeps run=None (preserving process-group timeout cleanup), while local worker status passes sanitized run env.
            smoke_calls: list[tuple[object, object]] = []
            status_calls: list[tuple[object, object]] = []
            with patch.object(worker_service, "run_worker_smoke", side_effect=lambda **kw: (smoke_calls.append((kw.get("run"), kw.get("env"))), {"ok": True, "checks": [{"provider": "codex", "ok": True, "status": "ok"}]})[1]), patch.object(worker_service, "run_worker_service_status", side_effect=lambda **kw: (status_calls.append((kw.get("run"), kw.get("env"))), {"ok": True, "healthy": True, "running": True, "version": "3.2.0"})[1]):
                (home / worker.DEFAULT_WORKER_ENV_REL).parent.mkdir(parents=True, exist_ok=True)
                (home / worker.DEFAULT_WORKER_ENV_REL).write_text("CODE_MOWER_WORKER_TOKEN=x\n", encoding="utf-8")
                doctor_fleet.run_fleet_doctor(fleet_repos=[], worker_host="local", target_version="3.2.0", skip_smoke=False, rules_check_fn=_OK_RULES, gh_api=lambda *_a, **_kw: (None, 404, None), env={"HOME": str(home), worker.WORKER_TOKEN_ENV_KEY: secret}, home=home)
            self.assertEqual((len(smoke_calls), smoke_calls[0][0], isinstance(smoke_calls[0][1], dict)), (1, None, True))
            assert isinstance(smoke_calls[0][1], dict)
            self.assertEqual((smoke_calls[0][1].get("HOME"), worker.WORKER_TOKEN_ENV_KEY in smoke_calls[0][1]), (str(home), False))
            self.assertEqual((len(status_calls), callable(status_calls[0][0])), (1, True))
            local_st_envs: list[object] = []
            with patch.object(subprocess, "run", side_effect=lambda *_a, **kw: (local_st_envs.append(kw.get("env")), subprocess.CompletedProcess(["launchctl"], 0, stdout="", stderr=""))[1]):
                status_calls[0][0](["launchctl", "print", "gui/501/com.codemower.worker"])  # type: ignore[operator]
            self.assertEqual((len(local_st_envs), isinstance(local_st_envs[0], dict)), (1, True))
            assert isinstance(local_st_envs[0], dict)
            self.assertEqual((local_st_envs[0].get("HOME"), worker.WORKER_TOKEN_ENV_KEY in local_st_envs[0]), (str(home), False))

            # Legacy remote runner status probe also strips CODE_MOWER_WORKER_TOKEN with an explicit env dict.
            runner_envs: list[object] = []
            with patch.object(subprocess, "run", side_effect=lambda *_a, **kw: (runner_envs.append(kw.get("env")), subprocess.CompletedProcess(["ssh"], 0, stdout=json.dumps({"ok": True, "venv_version": "3.2.0", "runners": []}), stderr=""))[1]):
                doctor_fleet._default_runner_status("mac-mini.local", "3.2.0", 5.0, env={"HOME": str(home), worker.WORKER_TOKEN_ENV_KEY: secret}, home=home)
            self.assertEqual((len(runner_envs), isinstance(runner_envs[0], dict)), (1, True))
            assert isinstance(runner_envs[0], dict)
            self.assertEqual((runner_envs[0].get("HOME"), worker.WORKER_TOKEN_ENV_KEY in runner_envs[0]), (str(home), False))

    def test_worker_host_cli_config_env_precedence_and_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg = home / "fleet.json"
            # fleet init-config --worker-host writes worker_host; conflicting or whitespace hosts fail closed.
            with redirect_stdout(buf := io.StringIO()):
                self.assertEqual(cli.main(["fleet", "init-config", "--repos", "owner/repo", "--worker-host", "mac-mini.local", "--fleet-config", str(cfg), "--json"]), 0)
            self.assertEqual(json.loads(cfg.read_text(encoding="utf-8")), {"repos": ["owner/repo"], "worker_host": "mac-mini.local"})
            self.assertEqual(json.loads(buf.getvalue())["status"], STATUS_PASS)
            with self.assertRaisesRegex(ValueError, "conflict"):
                doctor_fleet.init_fleet_config(repos=["owner/repo"], worker_host="mac-mini.local", runners_host="other.local", fleet_config=home / "c.json", env={})
            _, both_cfg = doctor_fleet.init_fleet_config(repos=["owner/repo"], worker_host="mac-mini.local", runners_host="mac-mini.local", fleet_config=home / "both.json", env={})
            self.assertEqual((both_cfg["worker_host"], both_cfg["runners_host"]), ("mac-mini.local", "mac-mini.local"))
            for kw in ({"worker_host": "   "}, {"runners_host": "   "}):
                with self.assertRaisesRegex(ValueError, "must not be empty"):
                    doctor_fleet.init_fleet_config(repos=["owner/repo"], fleet_config=home / "w.json", env={}, **kw)
            # doctor --fleet reads fleet.json:worker_host, skips legacy fleet.runners & local OAuth expiry check.
            (home / ".config" / "code-mower").mkdir(parents=True)
            (home / ".config" / "code-mower" / "runner-shared.env").write_text("CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT=2020-01-01\n", encoding="utf-8")
            with patch.dict(os.environ, {"HOME": str(home), "CODE_MOWER_CONFIG_DIR": str(home / ".config" / "code-mower")}, clear=False), patch.object(doctor_fleet, "agent_sync_rules") as mock_rules, patch.object(worker_service, "run_worker_service_status", return_value={"ok": True, "healthy": True, "running": True, "version": "3.3.0"}) as mock_ws, redirect_stdout(out := io.StringIO()):
                mock_rules.run_sync_rules.return_value = _OK_RULES()
                mock_rules.EXIT_OK = 0
                rc = doctor_fleet.main(["--fleet-config", str(cfg), "--target-version", "3.3.0", "--offline", "--json"])
            self.assertEqual(rc, 0)
            checks = {c["name"]: c for c in json.loads(out.getvalue())["checks"]}
            self.assertEqual((checks["fleet.runners"]["status"], checks["fleet.claude_oauth_expiry"]["status"], checks["fleet.worker_online"]["status"]), (STATUS_SKIP, STATUS_SKIP, STATUS_SKIP))
            self.assertIn("no legacy --runners-host configured", checks["fleet.runners"]["message"])
            self.assertIn("mac-mini.local", checks["fleet.worker_online"]["message"])
            mock_ws.assert_not_called()
            # Precedence: --worker-host > CODE_MOWER_FLEET_WORKER_HOST > fleet.json:worker_host; --skip-worker wins when no --worker-host.
            fake_rep = doctor_fleet.FleetReport("3.3.0", None, (), (), 1)
            with patch.object(doctor_fleet, "run_fleet_doctor", return_value=fake_rep) as mock_run, redirect_stdout(io.StringIO()):
                with patch.dict(os.environ, {"CODE_MOWER_FLEET_WORKER_HOST": "env-worker.local"}):
                    self.assertEqual(doctor_fleet.main(["--fleet-config", str(cfg), "--json"]), 0)
                    self.assertEqual(mock_run.call_args.kwargs["worker_host"], "env-worker.local")
                    self.assertEqual(doctor_fleet.main(["--fleet-config", str(cfg), "--worker-host", "cli-worker.local", "--json"]), 0)
                    self.assertEqual(mock_run.call_args.kwargs["worker_host"], "cli-worker.local")
                    self.assertEqual(doctor_fleet.main(["--fleet-config", str(cfg), "--skip-worker", "--json"]), 0)
                    self.assertEqual((mock_run.call_args.kwargs["worker_host"], mock_run.call_args.kwargs["skip_worker"]), (None, True))
            # Fail closed without echoing raw invalid host: --skip-worker + --worker-host, whitespace, and invalid host under --offline.
            for bad_args in (["--skip-worker", "--worker-host", "mac-mini.local", "--json"], ["--worker-host", "   ", "--json"], ["--worker-host", "s3cr3t bad host!", "--offline", "--json"]):
                with redirect_stdout(ebuf := io.StringIO()):
                    self.assertEqual(doctor_fleet.main(bad_args), 1)
                self.assertEqual(json.loads(ebuf.getvalue())["status"], STATUS_FAIL)
                self.assertNotIn("s3cr3t", ebuf.getvalue())
            bad_off = {c.name: c for c in doctor_fleet._check_worker_fleet(worker_pool=None, worker_enabled=False, runners_host="s3cr3t bad host!", explicit_worker_host=True, target_ver="3.3.0", timeout=5.0, offline=True, skip_smoke=True, worker_status_fn=None, worker_smoke_fn=None, env={}, home=home)}
            self.assertEqual((bad_off["fleet.worker_online"].status, bad_off["fleet.worker_version"].status), (STATUS_FAIL, STATUS_FAIL))
            self.assertNotIn("s3cr3t", bad_off["fleet.worker_online"].message)
            # Invalid fleet.json:worker_host reports fleet.config failure without echoing raw secret.
            bad_cfg = home / "bad-fleet.json"
            bad_cfg.write_text(json.dumps({"repos": [], "worker_host": "s3cr3t bad host!"}), encoding="utf-8")
            with patch.object(doctor_fleet.agent_sync_rules, "run_sync_rules", return_value=_OK_RULES()), redirect_stdout(bbuf := io.StringIO()):
                self.assertEqual(doctor_fleet.main(["--fleet-config", str(bad_cfg), "--target-version", "3.3.0", "--offline", "--json"]), 1)
            raw_bad = bbuf.getvalue()
            self.assertEqual({c["name"]: c["status"] for c in json.loads(raw_bad)["checks"]}["fleet.config"], STATUS_FAIL)
            self.assertNotIn("s3cr3t", raw_bad)

    def test_render_fleet_text_compact_table_and_orphan_breakdown(self) -> None:
        # Orphan-branch summary distinguishes confirmed vs squash counts concisely and caps branch previews.
        msg_both, rem_both = doctor_fleet._format_orphan_summary(["b1", "b2"], ["s1"], [])
        self.assertEqual(msg_both, "3 merged orphan branch(es) (2 confirmed, 1 squash): b1, b2, s1")
        self.assertIn("--fix-orphans", str(rem_both))
        self.assertIn("manual", str(rem_both))
        msg_sq, rem_sq = doctor_fleet._format_orphan_summary([], ["s1", "s2"], [])
        self.assertEqual(msg_sq, "2 merged orphan branch(es) (2 squash): s1, s2")
        self.assertIn("manual review", str(rem_sq))
        msg_cap, _ = doctor_fleet._format_orphan_summary([f"c{i}" for i in range(6)], ["s1"], ["scan capped"])
        self.assertEqual(msg_cap, "7 merged orphan branch(es) (6 confirmed, 1 squash): c0, c1, c2, c3, c4 (+2 more) (scan capped)")

        # Compact table renders aligned per-repo columns (with Web when present), hides PASS/SKIP repo rows from Repo issues, and keeps Fleet checks separate.
        checks = (
            doctor_fleet.DoctorCheck("fleet.release_target", STATUS_PASS, "aligned at v3.4.0"),
            doctor_fleet.DoctorCheck("fleet.repo.owner/my.app.version_pin", STATUS_PASS, "pins match"),
            doctor_fleet.DoctorCheck("fleet.repo.owner/my.app.branch_protection", STATUS_PASS, "ok"),
            doctor_fleet.DoctorCheck("fleet.credentials.owner/my.app", STATUS_SKIP, "zero-workflow"),
            doctor_fleet.DoctorCheck("fleet.repo.owner/my.app.open_prs", STATUS_PASS, "0 open PRs"),
            doctor_fleet.DoctorCheck("fleet.repo.owner/my.app.orphan_branches", STATUS_PASS, "none"),
            doctor_fleet.DoctorCheck("fleet.repo.owner/web-site.version_pin", STATUS_FAIL, "drift vs v3.4.0", remediation="Run `code-mower upgrade`."),
            doctor_fleet.DoctorCheck("fleet.repo.owner/web-site.branch_protection", STATUS_PASS, "ok"),
            doctor_fleet.DoctorCheck("fleet.credentials.owner/web-site", STATUS_PASS, "ready"),
            doctor_fleet.DoctorCheck("fleet.repo.owner/web-site.web_metadata", STATUS_PASS, "aligned"),
            doctor_fleet.DoctorCheck("fleet.repo.owner/web-site.open_prs", STATUS_PASS, "0 open PRs"),
            doctor_fleet.DoctorCheck("fleet.repo.owner/web-site.orphan_branches", STATUS_WARN, msg_both, remediation=rem_both),
            doctor_fleet.DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "/readyz healthy (HTTP 200)"),
        )
        rep = doctor_fleet.FleetReport("3.4.0", SHA_LATEST, ("owner/my.app", "owner/web-site"), checks, 120)
        txt = doctor_fleet.render_fleet_text(rep)
        self.assertIn("Repo           | Pin  | Protection | Creds | PRs  | Orphans | Web", txt)
        self.assertIn("owner/my.app   | PASS | PASS       | SKIP  | PASS | PASS    | -", txt)
        self.assertIn("owner/web-site | FAIL | PASS       | PASS  | PASS | WARN    | PASS", txt)
        self.assertIn("Repo issues:\n- FAIL fleet.repo.owner/web-site.version_pin: drift vs v3.4.0\n  remediation: Run `code-mower upgrade`.", txt)
        self.assertIn("- WARN fleet.repo.owner/web-site.orphan_branches: 3 merged orphan branch(es) (2 confirmed, 1 squash): b1, b2, s1", txt)
        self.assertNotIn("- SKIP fleet.credentials.owner/my.app", txt)
        self.assertIn("Fleet checks:\n- PASS fleet.release_target: aligned at v3.4.0\n- PASS fleet.cloud_gate.readyz: /readyz healthy (HTTP 200)", txt)
        self.assertEqual(rep.as_dict()["schema_version"], doctor_fleet.SCHEMA_VERSION)

        # Without Web checks, Web column is omitted; when repo access fails, Access column appears; offline/no-repo reports omit table.
        no_web_rep = doctor_fleet.FleetReport("3.4.0", SHA_LATEST, ("owner/bad",), (doctor_fleet.DoctorCheck("fleet.repo.owner/bad.access", STATUS_FAIL, "HTTP 404"), doctor_fleet.DoctorCheck("fleet.agent_rules", STATUS_PASS, "ok")), 50)
        no_web_txt = doctor_fleet.render_fleet_text(no_web_rep)
        self.assertIn("Repo      | Access | Pin | Protection | Creds | PRs | Orphans", no_web_txt)
        self.assertNotIn("Web", no_web_txt)
        self.assertIn("owner/bad | FAIL   | -   | -          | -     | -   | -", no_web_txt)
        off_rep = doctor_fleet.FleetReport("3.4.0", None, ("owner/a",), (doctor_fleet.DoctorCheck("fleet.repos", STATUS_SKIP, "skipped offline"),), 5)
        off_txt = doctor_fleet.render_fleet_text(off_rep)
        self.assertNotIn("Repo |", off_txt)
        self.assertIn("- SKIP fleet.repos: skipped offline", off_txt)
        # Successful --fix-orphans deletions still render under Repo actions even when status is PASS.
        pruned_rep = doctor_fleet.FleetReport("3.4.0", SHA_LATEST, ("owner/a",), (doctor_fleet.DoctorCheck("fleet.repo.owner/a.orphan_branches", STATUS_PASS, "pruned 2 confirmed already-merged branch(es)", detail={"repo": "owner/a", "pruned": ["feat/1", "feat/2"]}),), 20)
        pruned_txt = doctor_fleet.render_fleet_text(pruned_rep)
        self.assertIn("Repo actions:\n- PASS fleet.repo.owner/a.orphan_branches: pruned 2 confirmed already-merged branch(es)", pruned_txt)

    def test_fleet_health_checks_reexports_and_manifest_contract(self) -> None:
        for name in (
            "CLOUD_GATE_HEALTH_SCHEMA", "DEFAULT_GATE_APP_SLUG", "MAX_API_PAGES",
            "_validate_cloud_gate_url", "_validate_app_slug", "_perm_satisfies", "_norm_perms",
            "_check_cloud_gate_app_permissions", "_probe_cloud_gate_health", "_check_cloud_gate", "_check_worker_fleet",
        ):
            self.assertIs(getattr(doctor_fleet, name), getattr(fleet_health_checks, name), name)
        self.assertIn("src/code_mower/fleet_health_checks.py", {t for _, t, _ in PACKAGE_FILES})
        self.assertTrue(fleet_health_checks._perm_satisfies({"issues": "write"}, "issues", "read"))
        self.assertEqual(fleet_health_checks._norm_perms({"Issues": "Write", "bad": 1}), {"issues": "write"})
        checks = fleet_health_checks._check_cloud_gate(None, timeout=5.0, offline=False, http_probe=lambda _u, _t: (200, "{}", None))
        self.assertEqual([(c.name, c.status) for c in checks], [("fleet.cloud_gate", STATUS_SKIP)])

    def test_fleet_thin_upgrade_reexports_and_manifest_contract(self) -> None:
        for name in (
            "DEFAULT_TIMEOUT", "FLEET_UPGRADE_SCHEMA", "FLEET_UPGRADE_WORKFLOWS", "MAX_TIMEOUT",
            "MAX_WORKFLOW_FILES", "STANDALONE_PIN_PATH", "UPSTREAM_REPO",
            "_DIRECT_SECRET_EXPR_RE", "_IMMUTABLE_RUNTIME_REF_RE", "_REQ_RUNTIME_REUSABLES", "_SHA40_RE",
            "_STANDALONE_OVR_KEYS", "_THIN_USES_PATH_RE", "_UPSTREAM_URLS", "_apply_repo_thin_upgrade",
            "_input_value_compatible", "_mapping_unique_value", "_plan_standalone_pin_upgrade",
            "_plan_thin_workflow_upgrade", "_repo_has_embedded_identity_files", "_rewrite_pin_version_comment",
            "_safe_ref", "_scalar_replace_span", "_valid_immutable_target_ref", "_valid_required_secret_val",
            "_verify_regular_git_path", "_verify_upstream_reusables", "_workflow_pin_conflict",
            "main_fleet", "render_fleet_upgrade_text", "run_fleet_upgrade",
        ):
            self.assertIs(getattr(doctor_fleet, name), getattr(fleet_thin_upgrade, name), name)
        self.assertIn("src/code_mower/fleet_thin_upgrade.py", {t for _, t, _ in PACKAGE_FILES})
        self.assertTrue(fleet_thin_upgrade._valid_immutable_target_ref("v3.5.0"))
        self.assertFalse(fleet_thin_upgrade._valid_immutable_target_ref("main"))
        self.assertTrue(fleet_thin_upgrade._input_value_compatible(True, "boolean"))
        self.assertFalse(fleet_thin_upgrade._input_value_compatible(True, "number"))
        rendered = fleet_thin_upgrade.render_fleet_upgrade_text({"mode": "dry_run", "target_ref": "v3.5.0", "repos": [{"repo": "owner/r", "status": "up_to_date"}], "summary": {"total": 1, "up_to_date": 1, "needs_upgrade": 0, "non_thin_or_missing": 0, "applied": 0, "errors": 0}})
        self.assertIn("up_to_date owner/r", rendered)

    def test_fleet_gh_api_reexports_and_manifest_contract(self) -> None:
        for name in (
            "DEFAULT_GH_API_INITIAL_DELAY", "DEFAULT_GH_API_MAX_ATTEMPTS", "DEFAULT_GH_API_MAX_DELAY",
            "DEFAULT_GH_API_MAX_RETRY_AFTER", "_GH_403_RATE_LIMIT_RE",
            "_GH_HTTP_STATUS_LINE_RE", "_GH_RETRYABLE_HTTP_STATUSES", "_GH_SECONDARY_RATE_LIMIT_MIN_WAIT",
            "_GH_TRANSIENT_NETWORK_RE", "_RETRY_AFTER_NUM_RE", "_RETRY_AFTER_RE",
            "_default_gh_api", "_extract_gh_cooldown", "_gh_api_retry_delay",
            "_header_get_ci", "_is_retryable_gh_api_failure", "_parse_retry_after_value", "_split_gh_include_output",
        ):
            self.assertIs(getattr(doctor_fleet, name), getattr(fleet_gh_api, name), name)
        self.assertIn("src/code_mower/fleet_gh_api.py", {t for _, t, _ in PACKAGE_FILES})
        self.assertEqual(fleet_gh_api._split_gh_include_output("HTTP/2.0 200 OK\r\nX-Test: ok\r\n\r\n{}")[0], 200)
        self.assertEqual(fleet_gh_api._header_get_ci({"Retry-After": "3"}, "retry-after"), "3")
        self.assertTrue(fleet_gh_api._is_retryable_gh_api_failure(503, "", ""))

    def test_fleet_legacy_scan_reexports_and_manifest_contract(self) -> None:
        for name in (
            "_ANSIC_ESCAPES", "_ANSIC_ESC_RE", "_ARRAY_LHS_RE", "_DIRECT_AUDIT_MODULES",
            "_DIRECT_AUDIT_SUBCOMMANDS", "_HOSTED_BRIDGE_ENV_KEYS", "_INLINE_STANDALONE_ASSIGN_RE",
            "_LEGACY_AUDIT_SCRIPT_NAMES", "_LEGACY_MANAGED_WORKFLOW_NAMES", "_LEGACY_RUNNER_LABELS",
            "_LEGACY_WORKFLOW_ENV_KEYS", "_LEGACY_WORKFLOW_ENV_PREFIXES", "_LEGACY_WORKFLOW_TITLES",
            "_PYTHON_BIN_RE", "_REDIR_OPS", "_SHELL_ASSIGN_RE", "_SHELL_LEAD_KEYWORDS",
            "_STANDALONE_ASSIGN_RE", "_STDIN_OVERRIDE_OPS", "_decode_ansic_body",
            "_env_has_legacy_cm_key", "_extract_unquoted_heredoc_cmdsubs", "_fd_path_num",
            "_is_cm_uses", "_is_direct_audit_cli", "_is_legacy_cm_workflow_name",
            "_label_seq_has_cm_runner", "_mask_gha_exprs", "_parse_fd_num",
            "_parse_shell_opts", "_parse_shell_opts_detail", "_pipe_propagated_sources",
            "_run_has_legacy_cm_cmd", "_runs_on_has_cm_label", "_scan_segment",
            "_segment_has_cm_invocation", "_shell_input_fd", "_skip_shell_prefixes",
            "_split_shell_segments", "_step_is_hosted_bridge", "_strip_redirections_and_fds",
            "_tok_basename", "_workflow_has_cm_invocation",
        ):
            self.assertIs(getattr(doctor_fleet, name), getattr(fleet_legacy_scan, name), name)
        self.assertIn("src/code_mower/fleet_legacy_scan.py", {t for _, t, _ in PACKAGE_FILES})
        self.assertTrue(fleet_legacy_scan._is_legacy_cm_workflow_name(".github/workflows/code-mower-gate.yaml"))
        self.assertTrue(fleet_legacy_scan._is_cm_uses("codemower-ai/code-mower/.github/workflows/code-mower-gate.yml@v3.5.0"))
        self.assertTrue(fleet_legacy_scan._env_has_legacy_cm_key({"CODE_MOWER_STANDALONE_REF": "v3.5.0"}))
        self.assertTrue(fleet_legacy_scan._runs_on_has_cm_label({"labels": ["self-hosted", "code-mower-audit"]}))
        self.assertTrue(fleet_legacy_scan._is_direct_audit_cli(["local-llm", "audit"]))
        self.assertEqual(fleet_legacy_scan._scan_segment("sh $'\\x61' 2>&1"), [("sh", "word", 0), ("a", "word", 3), ("2", "fd", 11), (">&", "op", 12), ("1", "word", 14)])
        self.assertEqual(fleet_legacy_scan._fd_path_num("/dev/fd/3"), 3)
        words, fd_map = fleet_legacy_scan._strip_redirections_and_fds(fleet_legacy_scan._scan_segment("bash <<< 'code-mower codex-audit'"))
        self.assertEqual(words, ["bash"])
        self.assertEqual(fd_map[0], ("herestring", "code-mower codex-audit"))
        self.assertEqual(fleet_legacy_scan._parse_shell_opts(["bash", "-euo", "noexec", "script.sh"], 0), (3, False, False, True))
        self.assertEqual(fleet_legacy_scan._skip_shell_prefixes(["env", "-u", "FOO", "BAR=1", "bash"], check_standalone=True), (4, False))
        self.assertEqual(fleet_legacy_scan._shell_input_fd(["env", "bash", "/dev/fd/3"]), 3)
        self.assertEqual(fleet_legacy_scan._pipe_propagated_sources(["cat", "-"], {0: ("heredoc", 7), 1: ("stdout", None), 2: ("stderr", None)}), [("heredoc", 7)])
        self.assertEqual(fleet_legacy_scan._mask_gha_exprs("echo ${{ github.sha }}"), "echo __GHA_EXPR__")
        self.assertEqual(fleet_legacy_scan._extract_unquoted_heredoc_cmdsubs("x=$(code-mower codex-audit) `echo ok`"), ["code-mower codex-audit", "echo ok"])
        self.assertEqual(fleet_legacy_scan._split_shell_segments("echo hi && code-mower codex-audit"), ["echo hi", "code-mower codex-audit"])
        self.assertTrue(fleet_legacy_scan._segment_has_cm_invocation(["code-mower", "codex-audit"]))
        self.assertTrue(fleet_legacy_scan._run_has_legacy_cm_cmd("bash <<< 'code-mower codex-audit'"))
        self.assertTrue(fleet_legacy_scan._workflow_has_cm_invocation({"jobs": {"audit": {"steps": [{"run": "code-mower codex-audit"}]}}}))

    def test_fleet_repo_checks_reexports_and_manifest_contract(self) -> None:
        for name in (
            "CLOSED_PR_LOOKUP_PER_PAGE", "CONSISTENT_REPO_VARS", "CREDENTIAL_SECRET_NAMES",
            "CREDENTIAL_WORKFLOW_NAMES", "LABELER_WORKFLOW_NAMES", "MAX_BRANCH_PR_LOOKUPS",
            "MAX_COMPARE_CHECKS", "MAX_FILE_BYTES", "PruneBranchFn", "RETIRED_REPO_VARS",
            "_LABELER_APP_ID_RE", "_LABELER_APP_KEY_RE", "_POLICY_SCHEMA_ERR_MAP",
            "_POLICY_YAML_ERR_MAP", "_PYPROJECT_NAME_RE", "_PYPROJECT_VER_RE",
            "_RUNTIME_REF_RE", "_STANDALONE_OVR_RE", "_STANDALONE_REF_RE",
            "_STANDALONE_URL_RE", "_WORKFLOW_USES_RE", "_ZERO_WORKFLOW_AUTO_REMOVABLE",
            "_check_branch_protection", "_check_legacy_config_conflict", "_check_repo_credentials",
            "_check_web_metadata", "_evaluate_fleet_vars", "_evaluate_pins",
            "_fetch_file", "_fetch_file_with_sha", "_fetch_policy_spec",
            "_format_orphan_summary", "_gh_paginated", "_has_legacy_cm_workflows_at_ref",
            "_inspect_repo", "_is_zero_workflow_auto_removable", "_norm_ver", "_sanitize_policy_error",
            "_sanitize_wf_path", "_scan_closed_prs_for_branches", "_vers_equal",
            "_workflow_has_app_secrets", "_yaml_job_comments",
        ):
            self.assertIs(getattr(doctor_fleet, name), getattr(fleet_repo_checks, name), name)
        self.assertIn("src/code_mower/fleet_repo_checks.py", {t for _, t, _ in PACKAGE_FILES})
        self.assertEqual(fleet_repo_checks._norm_ver("v3.5.0"), "3.5.0")
        self.assertTrue(fleet_repo_checks._vers_equal("3.5.0", "3.5.0"))
        self.assertEqual(fleet_repo_checks._sanitize_wf_path(".github/workflows/bad\nname.yml"), ".github/workflows/badname.yml")
        self.assertTrue(fleet_repo_checks._is_zero_workflow_auto_removable(".github/workflows/code-mower.yaml"))
        self.assertEqual(fleet_repo_checks._yaml_job_comments("jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v3.5.0 # v3.5.0\n"), {("gate", "uses"): "v3.5.0"})
        chk = fleet_repo_checks._evaluate_pins("owner/repo", [{"source": ".github/workflows/code-mower.yml", "ref": "v3.5.0", "comment": None, "kind": "git_ref"}], {}, "3.5.0", SHA_LATEST)
        self.assertEqual(chk.status, STATUS_PASS)
        self.assertTrue(fleet_repo_checks._workflow_has_app_secrets({"env": {"ID": "${{ secrets.CODE_MOWER_APP_ID }}", "KEY": "${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}"}}))
        self.assertEqual(fleet_repo_checks._format_orphan_summary(["feat/a"], [], [])[0], "1 merged orphan branch(es) (1 confirmed): feat/a")
        self.assertEqual(fleet_repo_checks._check_repo_credentials(lambda *_a, **_kw: ({}, 200, None), "owner/repo", timeout=5.0, has_cm_workflows=False, cloud_zero_workflow=True).status, STATUS_SKIP)
        self.assertEqual(fleet_repo_checks._check_branch_protection(lambda ep, **_kw: ({"allow_force_pushes": {"enabled": False}}, 200, None) if ep.endswith("/protection") else ([], 200, None), "owner/repo", "main", timeout=5.0).status, STATUS_PASS)
        self.assertEqual(fleet_repo_checks._scan_closed_prs_for_branches(lambda *_a, **_kw: ([], 200, None), "owner/repo", "main", [], timeout=5.0), ({}, 0, 0, 0, 0, None))
        self.assertIsNone(fleet_repo_checks._check_web_metadata(lambda *_a, **_kw: (None, 404, "HTTP 404"), "owner/repo", "3.5.0", timeout=5.0))
        self.assertTrue(all(c.status in {STATUS_PASS, STATUS_WARN} for c in fleet_repo_checks._evaluate_fleet_vars([{"repo": "owner/repo", "vars": {}}])))
        insp = fleet_repo_checks._inspect_repo("owner/repo", target_ver="3.5.0", target_sha=SHA_LATEST, prune_merged_branches=False, timeout=5.0, gh_host="github.com", gh_api=lambda *_a, **_kw: (None, 404, "HTTP 404"), prune_branch=lambda *_a: None)
        self.assertEqual((insp["repo"], insp["checks"][0].name, insp["checks"][0].status), ("owner/repo", "fleet.repo.owner/repo.access", STATUS_FAIL))

    def test_default_gh_api_jittered_retry_and_non_retryable_fail_fast(self) -> None:
        ok_proc = subprocess.CompletedProcess(["gh"], 0, '{"ok": true}', "")
        # 1. Transient 5xx, network reset, and TimeoutExpired retry with jittered backoff and recover.
        for label, first_fail in (
            ("http_502", subprocess.CompletedProcess(["gh"], 1, "", "gh: Bad Gateway (HTTP 502)")),
            ("http_503", subprocess.CompletedProcess(["gh"], 1, "", "gh: Service Unavailable (HTTP 503)")),
            ("http_504", subprocess.CompletedProcess(["gh"], 1, "", "gh: Gateway Timeout (HTTP 504)")),
            ("net_reset", subprocess.CompletedProcess(["gh"], 1, "", 'Get "https://api.github.com/repos/o/r": connection reset by peer')),
            ("http_200_midstream_eof", subprocess.CompletedProcess(["gh"], 1, "HTTP/2.0 200 OK\r\n\r\n{\"partial\":", "unexpected EOF")),
            ("timeout_expired", subprocess.TimeoutExpired(["gh"], 5.0)),
        ):
            sleeps: list[float] = []
            with self.subTest(case=label), patch.object(doctor_fleet.shutil, "which", return_value="gh"), patch.object(doctor_fleet.subprocess, "run", side_effect=[first_fail, first_fail, ok_proc]) as run_mock:
                res = doctor_fleet._default_gh_api("repos/owner/repo", max_attempts=4, initial_delay=0.5, max_delay=4.0, sleep=sleeps.append, random_fn=lambda: 0.5)
            self.assertEqual((*res, run_mock.call_count, sleeps), ({"ok": True}, 200, None, 3, [0.5625, 1.125]))

        # 2. Rate-limit 429/403 (including header-only 403) retries ONLY when explicit cooldown <= max_retry_after; missing/malformed/long cooldowns fail closed without premature retry.
        ra_sleeps: list[float] = []
        ra_seq = [
            subprocess.CompletedProcess(["gh"], 1, "HTTP/2.0 429 Too Many Requests\nAccess-Control-Expose-Headers: ETag, Retry-After\nRetry-After: 2\n\n{\"message\":\"rate limited\"}", "gh: Too Many Requests (HTTP 429)"),
            subprocess.CompletedProcess(["gh"], 1, "HTTP/2.0 403 Forbidden\r\nRetry-After: 3\r\n\r\n", "gh: Forbidden (HTTP 403)"),
            subprocess.CompletedProcess(["gh"], 0, "HTTP/2.0 200 OK\nContent-Type: application/json\n\n{\"ok\": true}", ""),
        ]
        with patch.object(doctor_fleet.shutil, "which", return_value="gh"), patch.object(doctor_fleet.subprocess, "run", side_effect=ra_seq) as ra_run:
            res = doctor_fleet._default_gh_api("repos/owner/repo", max_attempts=4, max_retry_after=5.0, sleep=ra_sleeps.append, random_fn=lambda: 0.0)
        self.assertEqual((*res, ra_sleeps), ({"ok": True}, 200, None, [2.0, 3.0]))
        self.assertIn("--include", ra_run.call_args_list[0].args[0])
        for label, rl_proc, exp_st in (
            ("long_retry_after", subprocess.CompletedProcess(["gh"], 1, "HTTP/2.0 429 Too Many Requests\nRetry-After: 120\n\n{}", "gh: Too Many Requests (HTTP 429)"), 429),
            ("malformed_retry_after", subprocess.CompletedProcess(["gh"], 1, "HTTP/2.0 403 Forbidden\nRetry-After: soon\n\n{}", "gh: secondary rate limit (HTTP 403)"), 403),
            ("secondary_no_retry_after", subprocess.CompletedProcess(["gh"], 1, "HTTP/2.0 403 Forbidden\nX-RateLimit-Remaining: 4999\n\n{\"message\":\"You have exceeded a secondary rate limit\"}", "gh: secondary rate limit (HTTP 403)"), 403),
            ("http_429_no_retry_after", subprocess.CompletedProcess(["gh"], 1, "HTTP/2.0 429 Too Many Requests\n\n{\"message\":\"abuse detection\"}", "gh: Too Many Requests (HTTP 429)"), 429),
            ("primary_missing_reset", subprocess.CompletedProcess(["gh"], 1, "HTTP/2.0 403 Forbidden\nX-RateLimit-Remaining: 0\n\n{}", "gh: API rate limit exceeded (HTTP 403)"), 403),
        ):
            premature_sleeps: list[float] = []
            with self.subTest(case=label), patch.object(doctor_fleet.shutil, "which", return_value="gh"), patch.object(doctor_fleet.subprocess, "run", return_value=rl_proc) as rl_run:
                self.assertEqual(doctor_fleet._default_gh_api("repos/owner/repo", max_attempts=4, max_retry_after=10.0, sleep=premature_sleeps.append, random_fn=lambda: 0.0), (None, exp_st, f"HTTP {exp_st}"))
            self.assertEqual((rl_run.call_count, premature_sleeps), (1, []))
        # Opting into max_retry_after >= 60s honors GitHub's 60s secondary rate-limit floor when Retry-After is omitted.
        opt_sleeps: list[float] = []
        sec_no_hdr = subprocess.CompletedProcess(["gh"], 1, "", "gh: You have exceeded a secondary rate limit (HTTP 403)")
        with patch.object(doctor_fleet.shutil, "which", return_value="gh"), patch.object(doctor_fleet.subprocess, "run", side_effect=[sec_no_hdr, ok_proc]):
            self.assertEqual(doctor_fleet._default_gh_api("repos/owner/repo", max_attempts=3, max_retry_after=60.0, sleep=opt_sleeps.append, random_fn=lambda: 0.0), ({"ok": True}, 200, None))
        self.assertEqual(opt_sleeps, [60.0])
        self.assertEqual(doctor_fleet._gh_api_retry_delay(5, status=503, stderr="", headers={}, initial_delay=1.0, max_delay=2.0, max_retry_after=5.0, random_fn=lambda: 1.0), 2.0)
        base_now = datetime(2026, 10, 21, 7, 28, 0, tzinfo=timezone.utc)
        self.assertEqual(doctor_fleet._gh_api_retry_delay(1, status=429, stderr="", headers={"Retry-After": "Wed, 21 Oct 2026 07:28:05 GMT"}, initial_delay=0.5, max_delay=4.0, max_retry_after=10.0, random_fn=lambda: 0.0, now_fn=lambda: base_now), 5.0)
        self.assertIsNone(doctor_fleet._gh_api_retry_delay(1, status=429, stderr="", headers={"Retry-After": "Wed, 21 Oct 2026 07:27:55 GMT"}, initial_delay=0.5, max_delay=4.0, max_retry_after=10.0, random_fn=lambda: 0.0, now_fn=lambda: base_now))
        self.assertEqual(doctor_fleet._gh_api_retry_delay(1, status=403, stderr="", headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(base_now.timestamp()) + 3)}, initial_delay=0.5, max_delay=4.0, max_retry_after=10.0, random_fn=lambda: 0.0, now_fn=lambda: base_now), 3.0)
        self.assertIsNone(doctor_fleet._gh_api_retry_delay(1, status=403, stderr="", headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(base_now.timestamp()) + 300)}, initial_delay=0.5, max_delay=4.0, max_retry_after=10.0, random_fn=lambda: 0.0, now_fn=lambda: base_now))
        for bad_reset in ("²", "9" * 5000):
            self.assertIsNone(doctor_fleet._gh_api_retry_delay(1, status=403, stderr="", headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": bad_reset}, initial_delay=0.5, max_delay=4.0, max_retry_after=10.0, random_fn=lambda: 0.0, now_fn=lambda: base_now))
        # TimeoutExpired preserves received rate-limit headers and fails closed on permanent HTTP statuses; malformed stderr Retry-After fails closed.
        for label, to_exc in (
            ("timeout_429_long", subprocess.TimeoutExpired(["gh"], 5.0, output=b"HTTP/2.0 429 Too Many Requests\r\nRetry-After: 120\r\n\r\n")),
            ("timeout_404_body_503", subprocess.TimeoutExpired(["gh"], 5.0, output=b"HTTP/2.0 404 Not Found\r\n\r\n{\"message\":\"saw HTTP 503\"}")),
            ("timeout_403_perm", subprocess.TimeoutExpired(["gh"], 5.0, output=b"HTTP/2.0 403 Forbidden\r\n\r\n", stderr=b"gh: Resource not accessible (HTTP 403)")),
            ("timeout_400", subprocess.TimeoutExpired(["gh"], 5.0, output=b"HTTP/2.0 400 Bad Request\r\n\r\n")),
            ("timeout_malformed_stderr_ra", subprocess.TimeoutExpired(["gh"], 5.0, stderr=b"gh: Service Unavailable (HTTP 503)\nRetry-After: 2seconds")),
        ):
            to_sleeps: list[float] = []
            with self.subTest(case=label), patch.object(doctor_fleet.shutil, "which", return_value="gh"), patch.object(doctor_fleet.subprocess, "run", side_effect=[to_exc]) as to_run:
                self.assertEqual(doctor_fleet._default_gh_api("repos/owner/repo", max_attempts=3, max_retry_after=10.0, sleep=to_sleeps.append, random_fn=lambda: 0.0), (None, None, "TimeoutExpired"))
            self.assertEqual((to_run.call_count, to_sleeps), (1, []))
        # Stalled 200 body containing "HTTP 404" text still retries because the authoritative HTTP status line is 200.
        stalled_200 = subprocess.TimeoutExpired(["gh"], 5.0, output=b"HTTP/2.0 200 OK\r\n\r\n{\"note\":\"HTTP 404 in logs\"")
        stalled_sleeps: list[float] = []
        with patch.object(doctor_fleet.shutil, "which", return_value="gh"), patch.object(doctor_fleet.subprocess, "run", side_effect=[stalled_200, ok_proc]) as s200_run:
            self.assertEqual(doctor_fleet._default_gh_api("repos/owner/repo", max_attempts=3, initial_delay=0.5, sleep=stalled_sleeps.append, random_fn=lambda: 0.0), ({"ok": True}, 200, None))
        self.assertEqual((s200_run.call_count, stalled_sleeps), (2, [0.5]))
        self.assertIsNone(doctor_fleet._gh_api_retry_delay(1, status=503, stderr="Retry-After: 2seconds", headers={}, initial_delay=0.5, max_delay=4.0, max_retry_after=10.0, random_fn=lambda: 0.0))

        # 3. Non-retryable failures fail fast (1 call, 0 sleeps): 403 permission/SAML/repo-name, 404/401/422, auth error, OSError, and mutating methods / body.
        for label, method, body, outcome, exp_status, exp_err in (
            ("http_403_perm", "GET", None, subprocess.CompletedProcess(["gh"], 1, "", "gh: Resource not accessible by integration (HTTP 403)"), 403, "HTTP 403"),
            ("http_403_slug", "GET", None, subprocess.CompletedProcess(["gh"], 1, "", "gh: Resource not accessible for https://api.github.com/repos/o/rate-limit-tool (HTTP 403)"), 403, "HTTP 403"),
            ("http_403_saml", "GET", None, subprocess.CompletedProcess(["gh"], 1, "", "gh: Resource protected by organization SAML enforcement (HTTP 403)"), 403, "HTTP 403"),
            ("http_404", "GET", None, subprocess.CompletedProcess(["gh"], 1, "", "gh: Not Found (HTTP 404)"), 404, "HTTP 404"),
            ("http_401", "GET", None, subprocess.CompletedProcess(["gh"], 1, "", "gh: Bad credentials (HTTP 401)"), 401, "HTTP 401"),
            ("http_422", "GET", None, subprocess.CompletedProcess(["gh"], 1, "", "gh: Validation Failed (HTTP 422)"), 422, "HTTP 422"),
            ("gh_auth", "GET", None, subprocess.CompletedProcess(["gh"], 1, "", "To get started with GitHub CLI, please run: gh auth login"), None, "gh api failed (exit 1)"),
            ("os_error", "GET", None, OSError("exec failed"), None, "OSError"),
            ("post_503", "POST", {"ref": "x"}, subprocess.CompletedProcess(["gh"], 1, "", "gh: Service Unavailable (HTTP 503)"), 503, "HTTP 503"),
            ("post_429", "POST", None, subprocess.CompletedProcess(["gh"], 1, "", "gh: Too Many Requests (HTTP 429)"), 429, "HTTP 429"),
            ("patch_503", "PATCH", {"x": 1}, subprocess.CompletedProcess(["gh"], 1, "", "gh: Service Unavailable (HTTP 503)"), 503, "HTTP 503"),
            ("implicit_post", "GET", {"x": 1}, subprocess.CompletedProcess(["gh"], 1, "", "gh: Service Unavailable (HTTP 503)"), 503, "HTTP 503"),
        ):
            nr_sleeps: list[float] = []
            with self.subTest(case=label), patch.object(doctor_fleet.shutil, "which", return_value="gh"), patch.object(doctor_fleet.subprocess, "run", side_effect=[outcome]) as run_mock:
                res = doctor_fleet._default_gh_api("repos/owner/repo", method=method, body=body, max_attempts=4, sleep=nr_sleeps.append, random_fn=lambda: 0.0)
            self.assertEqual((*res, run_mock.call_count, nr_sleeps), (None, exp_status, exp_err, 1, []))

        # 4. Bounded exhaustion returns sanitized status/error without leaking raw stderr; invalid args fail fast.
        ex_sleeps: list[float] = []
        fail_503 = subprocess.CompletedProcess(["gh"], 1, "", "gh: Service Unavailable secret_tok_123 (HTTP 503)")
        with patch.object(doctor_fleet.shutil, "which", return_value="gh"), patch.object(doctor_fleet.subprocess, "run", return_value=fail_503) as run_mock:
            payload, status, err = doctor_fleet._default_gh_api("repos/owner/repo", max_attempts=3, initial_delay=0.5, max_delay=4.0, sleep=ex_sleeps.append, random_fn=lambda: 0.0)
        self.assertEqual((payload, status, err, run_mock.call_count, ex_sleeps), (None, 503, "HTTP 503", 3, [0.5, 1.0]))
        self.assertNotIn("secret_tok_123", str(err))
        for bad_kw in ({"max_attempts": 0}, {"max_attempts": True}, {"initial_delay": -0.5}, {"max_retry_after": float("inf")}):
            self.assertRaises(ValueError, doctor_fleet._default_gh_api, "repos/owner/repo", **bad_kw)

if __name__ == "__main__":
    unittest.main()

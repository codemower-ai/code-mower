"""Offline unit tests for `code-mower doctor --fleet` (#1159)."""

from __future__ import annotations

import base64
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib import error as url_error, parse as url_parse

from code_mower import doctor, doctor_fleet
from code_mower.doctor_checks.models import STATUS_FAIL, STATUS_PASS, STATUS_SKIP, STATUS_WARN

SHA_LATEST, SHA_OLD, SHA_MERGE = "a" * 40, "b" * 40, "c" * 40
_OK_RULES = lambda: ({"drifted_count": 0, "results": []}, 0)  # noqa: E731
def _b64(text: str) -> dict[str, str]:
    return {"encoding": "base64", "content": base64.b64encode(text.encode("utf-8")).decode("ascii")}
def _cmap(report: doctor_fleet.FleetReport) -> dict[str, doctor_fleet.DoctorCheck]:
    return {c.name: c for c in report.checks}

class FakeFleetEnv:
    def __init__(self, *, latest_ver: str = "1.14.0", latest_sha: str | None = SHA_LATEST, gh_host: str = "github.com") -> None:
        self.latest_ver, self.latest_sha, self.gh_host, self.repos, self.pruned, self.calls, self.open_prs_truncated, self.vars_truncated, self.prune_errors, self.file_errors, self.live_open_prs = latest_ver, latest_sha, gh_host, {}, [], [], set(), set(), {}, {}, {}
    def add_repo(self, slug: str, *, default_branch: str = "main", files: dict[str, str] | None = None, variables: dict[str, str] | None = None, branches: list[dict] | None = None, open_prs: list[dict] | None = None, closed_prs: list[dict] | None = None, compares: dict[str, dict | tuple[int, str]] | None = None, clone_host: str | None = None, parent: str | None = None, forks_count: int = 0, protection: dict | tuple[int, str] | None = None, rules: list[dict] | tuple[int, str] | None = None) -> None:
        self.repos[slug] = {"default_branch": default_branch, "clone_url": f"https://{clone_host or self.gh_host}/{slug}.git", "fork": bool(parent), "forks_count": forks_count, "parent": {"full_name": parent} if parent else None, "files": dict(files or {}), "variables": dict(variables or {}), "branches": list(branches or [{"name": default_branch, "protected": True, "commit": {"sha": "1" * 40}}]), "open_prs": list(open_prs or []), "closed_prs": list(closed_prs or []), "compares": dict(compares or {}), "protection": protection if protection is not None else {"allow_force_pushes": {"enabled": False}, "allow_deletions": {"enabled": False}, "enforce_admins": {"enabled": True}}, "rules": [] if rules is None else rules}
    def prune_branch(self, repo: str, branch: str, expected_sha: str, _timeout: float, gh_host: str) -> str | None:
        return err if (err := self.prune_errors.get((repo, branch))) else (self.pruned.append((repo, branch, expected_sha, gh_host)) or None)
    def gh_api(self, endpoint: str, *, method: str = "GET", _timeout: float = 5.0, **_kw):
        self.calls.append((method, endpoint))
        if endpoint == f"repos/{doctor_fleet.UPSTREAM_REPO}/releases/latest":
            return {"tag_name": f"v{self.latest_ver}"}, 200, None
        if endpoint.startswith(f"repos/{doctor_fleet.UPSTREAM_REPO}/commits/refs/tags/"):
            return ({"sha": self.latest_sha}, 200, None) if self.latest_sha else (None, 500, "HTTP 500")
        parts = endpoint.split("?", 1)[0].split("/")
        if len(parts) < 3 or parts[0] != "repos" or (slug := f"{parts[1]}/{parts[2]}") not in self.repos:
            return None, 404, "HTTP 404"
        repo, tail = self.repos[slug], "/".join(parts[3:])
        if tail == "":
            return {"default_branch": repo["default_branch"], "clone_url": repo["clone_url"], "fork": repo["fork"], "forks_count": repo["forks_count"], "parent": repo["parent"]}, 200, None
        if tail.startswith("contents/"):
            fpath = tail[len("contents/"):]
            if fpath == ".github/workflows":
                return (wfs, 200, None) if (wfs := [{"type": "file", "path": p} for p in sorted(repo["files"]) if p.startswith(".github/workflows/")]) else (None, 404, "HTTP 404")
            return (None, *self.file_errors[(slug, fpath)]) if (slug, fpath) in self.file_errors else ((_b64(repo["files"][fpath]), 200, None) if fpath in repo["files"] else (None, 404, "HTTP 404"))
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
            if "head=" in endpoint or "base=" in endpoint:
                return self.live_open_prs.get((slug, endpoint.split("?", 1)[1]), []), 200, None
            if "state=open" in endpoint:
                return ([{"number": i, "head": {"ref": f"pr-{i}"}, "base": {"ref": "main"}} for i in range(100)] if slug in self.open_prs_truncated else repo["open_prs"]), 200, None
            qs = url_parse.parse_qs(endpoint.split("?", 1)[1] if "?" in endpoint else "")
            page, per_page = int(qs.get("page", ["1"])[0]), int(qs.get("per_page", ["100"])[0])
            start = (page - 1) * per_page
            return repo["closed_prs"][start : start + per_page], 200, None
        if tail.startswith("compare/"):
            val = repo["compares"].get(tail[len("compare/"):], {"status": "ahead", "ahead_by": 1, "behind_by": 0})
            return (None, *val) if isinstance(val, tuple) else (val, 200, None)
        return None, 404, "HTTP 404"

class DoctorFleetTests(unittest.TestCase):
    def test_clean_fleet_all_pass_and_json_shape(self) -> None:
        env = FakeFleetEnv()
        thin_wf = f"jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@{SHA_LATEST} # v1.14.0 release pin\n    with:\n      runtime_ref: \"v1.14.0\"\n  other:\n    uses: other/repo/.github/workflows/ci.yml@v1\n    with:\n      runtime_ref: \"main\" # v1.11.0\n  doc:\n    steps:\n      - run: |\n          echo \"CODE_MOWER_STANDALONE_REF=v1.0.0\"\n          echo \"CODE_MOWER_STANDALONE_REPO_URL=https://evil.example/repo.git\"\n"
        env.add_repo("owner/repo-a", files={".github/workflows/code-mower.yml": thin_wf, ".github/workflows/other.yml": "  runtime_ref: \"main\"\n", ".github/workflows/builder-lineage-producer.yml": "jobs:\n  attribute:\n    steps:\n      - name: Install released Code Mower\n        run: python -m pip install 'code-mower==1.4.1'\n      - run: installed_record(os.environ)\n"}, variables={"CODE_MOWER_DECISION_AUTHORITIES": "alice, bob", "CODE_MOWER_OWNER_LOGIN": "alice"})
        env.add_repo("owner/web-repo", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.14.0\n", "package.json": json.dumps({"codemower": {"publicClient": {"version": "1.14.0"}}}), "src/data/release-facts.json": json.dumps({"latestVersion": "1.14.0"})}, variables={"CODE_MOWER_DECISION_AUTHORITIES": "bob,alice", "CODE_MOWER_OWNER_LOGIN": "ALICE"})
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

    def test_js_release_facts_and_bounded_closed_pr_orphan_scan(self) -> None:
        env = FakeFleetEnv(latest_ver="1.15.0")
        js_aligned = (
            "// Generated by scripts/render-current-facts.mjs. Do not edit.\r\n"
            'export const CODE_MOWER_CLOUD_RELEASE = "v1.3.5";\r\n'
            '/* export const CODE_MOWER_CLIENT_VERSION = "0.1.0"; */\r\n'
            '// export const CODE_MOWER_CLIENT_RELEASE_TAG = "v0.1.0";\r\n'
            'export const GLOB_PATTERN = "dist/*";\r\n'
            'export const STRIP_QUOTES = /["\']/g; const arrowRe = () => /["\']/g; if (ok) /["\']/g.test("a"); for (const x of /["\']/g.exec("a") || []) {} lbl: { let x = 1; } /["\']/g.test("b"); const fn = function() {} / 2 / 3; const afn = async function() {} / 2 / 3; const cls = class {} / 2 / 3; const ty = typeof {} / 2 / 3; const tern = ok ? 1 : {} / 2 / 3; let n = 1; const RATIO = (n++ / 2) + (obj.default / 5);\r\n'
            'export const CODE_MOWER_CLIENT_VERSION = "1.15.0";   \r\n'
            'export const GLOB_END = "*/";\r\n'
            'export const\r\n  CODE_MOWER_CLIENT_RELEASE_TAG\r\n  = "v1.15.0" as const;  \r\n'
            'export const CODE_MOWER_CLIENT_PACKAGE_SPEC = "code-mower==1.15.0";\r\n'
            'export const DOC_EXAMPLE = \'export const CODE_MOWER_CLIENT_VERSION = "0.0.1";\';\r\n'
            'export const RELEASE_SUMMARY = { version: CODE_MOWER_CLIENT_VERSION };\r\n'
        )
        js_drifted = 'export const A = "/*";\n// unicode sep\u2028const of = 10; const v = of / 2; const af = async function() {} / 2; const tern = { k: ok?.5 : {} / 2 }; export const CODE_MOWER_CLIENT_VERSION: string = "1.14.0"; // /\nexport default { ["CODE_MOWER_CLIENT_PACKAGE_SPEC"]: "code-mower==1.14.0" };\nexport const B = "*/";\n'
        js_malformed_spec = 'export const CODE_MOWER_CLIENT_VERSION = "1.15.0";\nexport const CODE_MOWER_CLIENT_PACKAGE_SPEC = "1.15.0";\n'
        js_unparsed = 'export const CODE_MOWER_CLIENT_VERSION = "1.15.0";\nexport const CODE_MOWER_CLIENT_RELEASE_TAG = `v1.14.0`;\n'
        env.add_repo("owner/web-js-ok", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.15.0\n", "package.json": json.dumps({"codemower": {"publicClient": {"version": "1.15.0"}}}), "src/lib/release-facts.generated.js": js_aligned}, variables={"CODE_MOWER_DECISION_AUTHORITIES": "alice", "CODE_MOWER_OWNER_LOGIN": "alice"})
        env.add_repo("owner/web-js-drift", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.15.0\n", "package.json": json.dumps({"codemower": {"publicClient": {"version": "1.15.0"}}}), "src/lib/release-facts.generated.js": js_drifted}, variables={"CODE_MOWER_DECISION_AUTHORITIES": "alice", "CODE_MOWER_OWNER_LOGIN": "alice"})
        env.add_repo("owner/web-js-badspec", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.15.0\n", "package.json": json.dumps({"codemower": {"publicClient": {"version": "1.15.0"}}}), "src/lib/release-facts.generated.js": js_malformed_spec}, variables={"CODE_MOWER_DECISION_AUTHORITIES": "alice", "CODE_MOWER_OWNER_LOGIN": "alice"})
        env.add_repo("owner/web-js-unparsed", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.15.0\n", "package.json": json.dumps({"codemower": {"publicClient": {"version": "1.15.0"}}}), "src/lib/release-facts.generated.js": js_unparsed}, variables={"CODE_MOWER_DECISION_AUTHORITIES": "alice", "CODE_MOWER_OWNER_LOGIN": "alice"})
        env.add_repo("owner/web-js-empty", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.15.0\n", "package.json": json.dumps({"codemower": {"publicClient": {"version": "1.15.0"}}}), "src/lib/release-facts.generated.js": "export const OTHER = '1.0.0';\n"}, variables={"CODE_MOWER_DECISION_AUTHORITIES": "alice", "CODE_MOWER_OWNER_LOGIN": "alice"})
        # Page-2 match stops early without scanning page 3+
        page2_prs = [{"number": i, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "d" * 40, "base": {"ref": "main"}, "head": {"ref": f"old-{i}", "sha": "e" * 40, "repo": {"full_name": "owner/page2-repo"}}} for i in range(110)]
        page2_prs.append({"number": 200, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "5" * 40, "base": {"ref": "main"}, "head": {"ref": "feat/page2-orphan", "sha": "5" * 40, "repo": {"full_name": "owner/page2-repo"}}})
        page2_prs.extend({"number": 300 + i, "merged_at": None, "base": {"ref": "main"}, "head": {"ref": f"filler-{i}", "sha": "f" * 40, "repo": {"full_name": "owner/page2-repo"}}} for i in range(150))
        env.add_repo("owner/page2-repo", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.15.0\n"}, branches=[{"name": "main", "protected": True, "commit": {"sha": "1" * 40}}, {"name": "feat/page2-orphan", "protected": False, "commit": {"sha": "5" * 40}}], closed_prs=page2_prs, compares={f"main...{'5' * 40}": {"status": "behind", "ahead_by": 0}}, variables={"CODE_MOWER_DECISION_AUTHORITIES": "alice", "CODE_MOWER_OWNER_LOGIN": "alice"})
        # Capped multi-page scan (MAX_CLOSED_PR_PAGES * 100) reports clear cap & unmatched count (including during prune)
        capped_prs = [{"number": 1, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "7" * 40, "base": {"ref": "main"}, "head": {"ref": "feat/prunable", "sha": "7" * 40, "repo": {"full_name": "owner/capped-repo"}}}] + [{"number": i + 2, "merged_at": None, "base": {"ref": "main"}, "head": {"ref": f"closed-{i}", "sha": "f" * 40, "repo": {"full_name": "owner/capped-repo"}}} for i in range(doctor_fleet.MAX_CLOSED_PR_PAGES * 100 + 25)]
        env.add_repo("owner/capped-repo", files={"tools/code_mower_standalone_pin.env": "CODE_MOWER_STANDALONE_REF=v1.15.0\n"}, branches=[{"name": "main", "protected": True, "commit": {"sha": "1" * 40}}, {"name": "feat/prunable", "protected": False, "commit": {"sha": "7" * 40}}, {"name": "feat/unmatched", "protected": False, "commit": {"sha": "6" * 40}}], closed_prs=capped_prs, compares={f"main...{'7' * 40}": {"status": "behind", "ahead_by": 0}}, variables={"CODE_MOWER_DECISION_AUTHORITIES": "alice", "CODE_MOWER_OWNER_LOGIN": "alice"})
        rep = doctor_fleet.run_fleet_doctor(fleet_repos=["owner/web-js-ok", "owner/web-js-drift", "owner/web-js-badspec", "owner/web-js-unparsed", "owner/web-js-empty", "owner/page2-repo", "owner/capped-repo"], gh_api=env.gh_api, prune_branch_fn=env.prune_branch, pypi_fetcher=lambda _t: "1.15.0", rules_check_fn=_OK_RULES, env={})
        cm = _cmap(rep)
        web_ok, web_drift, web_badspec, web_unparsed, web_empty = cm["fleet.repo.owner/web-js-ok.web_metadata"], cm["fleet.repo.owner/web-js-drift.web_metadata"], cm["fleet.repo.owner/web-js-badspec.web_metadata"], cm["fleet.repo.owner/web-js-unparsed.web_metadata"], cm["fleet.repo.owner/web-js-empty.web_metadata"]
        self.assertEqual((web_ok.status, web_ok.detail["release_facts_found"], web_ok.detail["release_facts_path"], web_drift.status, web_badspec.status, web_unparsed.status, web_empty.status), (STATUS_PASS, True, "src/lib/release-facts.generated.js", STATUS_FAIL, STATUS_FAIL, STATUS_FAIL, STATUS_FAIL))
        self.assertIn("CODE_MOWER_CLIENT_VERSION (1.14.0 != v1.15.0)", web_drift.message)
        self.assertEqual([doctor_fleet._extract_release_fact_items("src/lib/release-facts.generated.js", s)[1] for s in ("/*" * 5000, 'const await = 2; const x = await / 2; export const CODE_MOWER_CLIENT_VERSION = "1.14.0"; // /', 'const yield = 2; const x = yield / 2; export const CODE_MOWER_CLIENT_VERSION = "1.14.0"; // /', 'export const CODE_MOWER_CLIENT_VERSION = "1.15.0"; export { old as CODE_MOWER_CLIENT_RELEASE_TAG };', 'export const CODE_MOWER_CLIENT_VERSION = "1.15.0"; export { CODE_MOWER_CLIENT_RELEASE_TAG } from "./old.js";')], ["unterminated or unsupported JS syntax"] * 3 + ["unparsed CODE_MOWER_CLIENT_RELEASE_TAG declaration"] * 2)
        self.assertIn("CODE_MOWER_CLIENT_PACKAGE_SPEC (<redacted> != v1.15.0)", web_badspec.message)
        self.assertIn("unparsed CODE_MOWER_CLIENT_RELEASE_TAG declaration", web_unparsed.message)
        self.assertIn("missing version field", web_empty.message)
        # Zero-candidate repo skipped closed-PR endpoint entirely
        self.assertFalse(any("owner/web-js-ok/pulls?state=closed" in ep for _, ep in env.calls))
        # Page-2 match stopped at page 2 (did not request page 3)
        p2_chk = cm["fleet.repo.owner/page2-repo.orphan_branches"]
        self.assertEqual((p2_chk.status, p2_chk.detail["confirmed_merged"], p2_chk.detail["closed_pr_pages_scanned"], p2_chk.detail["closed_pr_history_truncated"]), (STATUS_WARN, ["feat/page2-orphan"], 2, False))
        # Capped scan stopped at MAX_CLOSED_PR_PAGES and surfaced cap in both report and prune messages
        cap_chk = cm["fleet.repo.owner/capped-repo.orphan_branches"]
        cap_note = f"closed PR scan capped at {doctor_fleet.MAX_CLOSED_PR_PAGES * 100} PR(s) across {doctor_fleet.MAX_CLOSED_PR_PAGES} page(s); 1 candidate branch(es) unmatched"
        self.assertEqual((cap_chk.status, cap_chk.detail["closed_pr_pages_scanned"], cap_chk.detail["closed_prs_scanned"], cap_chk.detail["closed_pr_history_truncated"], cap_chk.detail["unconfirmed_branches"]), (STATUS_WARN, doctor_fleet.MAX_CLOSED_PR_PAGES, doctor_fleet.MAX_CLOSED_PR_PAGES * 100, True, 1))
        self.assertIn(cap_note, cap_chk.message)
        prune_chk = _cmap(doctor_fleet.run_fleet_doctor(fleet_repos=["owner/capped-repo"], prune_merged_branches=True, gh_api=env.gh_api, prune_branch_fn=env.prune_branch, pypi_fetcher=lambda _t: "1.15.0", rules_check_fn=_OK_RULES, env={}))["fleet.repo.owner/capped-repo.orphan_branches"]
        self.assertEqual((prune_chk.status, prune_chk.detail["pruned"]), (STATUS_WARN, ["feat/prunable"]))
        self.assertIn(cap_note, prune_chk.message)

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

if __name__ == "__main__":
    unittest.main()

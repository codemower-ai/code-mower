"""Unit tests for vendor-independent cm-claim/<task-id> refs and CLI helper."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import subprocess
import threading
from typing import Any
import unittest
from unittest import mock
from urllib.parse import unquote as url_unquote

from code_mower import claim_refs, cli
from code_mower.claim_refs import ClaimRefError, GitHubApiResponse

BASE_SHA, NEXT_SHA = "a" * 40, "b" * 40


class SimulatedGitHubRefsApi:
    """Thread-safe atomic in-memory simulation of GitHub's Git Refs REST API."""

    def __init__(self, *, repo: str = "acme/demo", default_branch: str = "main", head_sha: str = BASE_SHA, page_limit: int = 100) -> None:
        self.repo, self.default_branch, self.page_limit = repo, default_branch, page_limit
        self.refs: dict[str, str] = {f"refs/heads/{default_branch}": head_sha}
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self._lock = threading.Lock()

    def __call__(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> GitHubApiResponse:
        with self._lock:
            self.calls.append((method, path, dict(body) if body is not None else None))
            if method == "GET" and path == f"/repos/{self.repo}":
                return GitHubApiResponse(200, {"default_branch": self.default_branch})
            if method == "GET" and path.startswith(f"/repos/{self.repo}/git/ref/"):
                ref = "refs/" + url_unquote(path.split("/git/ref/", 1)[1])
                return GitHubApiResponse(200, {"ref": ref, "object": {"type": "commit", "sha": self.refs[ref]}}) if ref in self.refs else GitHubApiResponse(404, {"message": "Not Found"}, "HTTP 404")
            if method == "GET" and path.startswith(f"/repos/{self.repo}/git/matching-refs/"):
                prefix = "refs/" + url_unquote(path.split("/git/matching-refs/", 1)[1])
                return GitHubApiResponse(200, [{"ref": r, "object": {"type": "commit", "sha": s}} for r, s in sorted(self.refs.items()) if r.startswith(prefix)][: self.page_limit])
            if method == "POST" and path == f"/repos/{self.repo}/git/refs":
                assert body is not None
                ref, sha = str(body["ref"]), str(body["sha"])
                if ref in self.refs:
                    return GitHubApiResponse(422, {"message": "Reference already exists"}, "HTTP 422: Reference already exists")
                self.refs[ref] = sha
                return GitHubApiResponse(201, {"ref": ref, "object": {"type": "commit", "sha": sha}})
            if method == "DELETE" and path.startswith(f"/repos/{self.repo}/git/refs/"):
                ref = "refs/" + path.split("/git/refs/", 1)[1]
                if ref not in self.refs:
                    return GitHubApiResponse(422, {"message": "Reference does not exist"}, "HTTP 422: Reference does not exist")
                del self.refs[ref]
                return GitHubApiResponse(204, None)
            return GitHubApiResponse(404, {"message": "Not Found"}, "HTTP 404: Not Found")


class ClaimRefsTests(unittest.TestCase):
    def test_cross_vendor_simultaneous_claim_golden(self) -> None:
        """Section 9 Owner Amendment golden test: 2 concurrent cross-vendor claims -> exact 1 winner."""
        api, barrier = SimulatedGitHubRefsApi(), threading.Barrier(2)
        results, errors = {}, []

        def worker(vendor: str) -> None:
            try:
                barrier.wait(timeout=5.0)
                results[vendor] = claim_refs.create_claim(repo="acme/demo", task_id="slice-1-claim", vendor=vendor, base_sha=BASE_SHA, apply=True, api_call=api)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        for t in (threads := [threading.Thread(target=worker, args=(v,)) for v in ("codex", "antigravity")]):
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        winners = [r for r in results.values() if r["claimed"] is True]
        losers = [r for r in results.values() if r["claimed"] is False]
        self.assertEqual((errors, set(results), len(winners), len(losers)), ([], {"codex", "antigravity"}, 1, 1))
        winner, loser = winners[0], losers[0]
        self.assertEqual((winner["status"], winner["http_status"], winner["branch_created"], loser["status"], loser["http_status"], loser["branch_created"]), ("claimed", 201, True, "already_claimed", 422, False))
        self.assertTrue("refs/heads/cm-claim/slice-1-claim" in api.refs and f"refs/heads/{winner['vendor']}/slice-1-claim" in api.refs and f"refs/heads/{loser['vendor']}/slice-1-claim" not in api.refs)

    def test_preview_by_default_makes_zero_write_calls(self) -> None:
        api = SimulatedGitHubRefsApi()
        plan = claim_refs.create_claim(repo="acme/demo", task_id="task-preview-1", vendor="antigravity", base_sha=BASE_SHA, apply=False, api_call=api)
        self.assertEqual(api.calls, [])
        self.assertEqual(
            (plan["status"], plan["applied"], plan["claimed"], plan["claim_ref"], plan["branch_ref"], plan["vendor"], plan["vendor_family"], plan["grants_execution_authority"], plan["grants_merge_authority"]),
            ("preview", False, False, "refs/heads/cm-claim/task-preview-1", "refs/heads/antigravity/task-preview-1", "antigravity", "google", False, False),
        )
        plan_auto = claim_refs.create_claim(repo="acme/demo", task_id="task-preview-2", vendor="grok-bot", apply=False, api_call=api)
        self.assertEqual((plan_auto["base_sha"], plan_auto["vendor"], plan_auto["vendor_family"]), (BASE_SHA, "grok-bot", "xai"))
        self.assertTrue(all(method == "GET" for method, _, _ in api.calls))

    def test_input_validation_and_error_redaction_fail_closed(self) -> None:
        secret_url = "https://x-access-token:ghp_" + "s" * 24 + "@github.com/acme/demo"
        with self.assertRaises(ClaimRefError) as repo_ctx:
            claim_refs.validate_repo(secret_url)
        self.assertEqual((repo_ctx.exception.code, "ghp_" in repo_ctx.exception.message), ("INVALID_REPO", False))
        for fn, code, samples in (
            (claim_refs.validate_repo, "INVALID_REPO", ("", "no-slash", "owner/repo/extra", "../evil", "owner/..", "owner/repo\n", "acme/ghp_" + "1234567890abcdefghij1234")),
            (claim_refs.validate_task_id, "INVALID_TASK_ID", ("", "UpperCase", "has space", "bad/slash", "bad..dots", "trailing.lock", "trailing.", "@{0}", "-leading", "a" * 81, "ghp_" + "a" * 36, "sk-" + "1234567890abcdef", "sk-proj-" + "1234567890abcdef", "akia" + "0" * 16, "aiza" + "a" * 20, "eyj" + "a" * 12 + ".sig", "pypi-" + "a" * 24)),
            (claim_refs.validate_vendor, "INVALID_VENDOR", ("", "unknown-bot", "cm-claim", "coderabbit", "gitar", "codex/evil", "codex\n")),
            (claim_refs.validate_sha, "INVALID_SHA", ("", "abc1234", "A" * 40, "g" * 40, "a" * 39, "a" * 41)),
        ):
            for bad in samples:
                with self.subTest(code=code, sample=bad), self.assertRaises(ClaimRefError) as ctx:
                    fn(bad)
                self.assertEqual(ctx.exception.code, code)
        for ok_task in ("my-sk-1", "pypi-release-automation"):
            self.assertEqual(claim_refs.validate_task_id(ok_task), ok_task)
        leaked = f"custom_vendor_token=secret123 {secret_url} sk-ant-api03-secret_token-1234567890"
        with self.assertRaises(ClaimRefError) as err_ctx:
            claim_refs.create_claim(repo="acme/demo", task_id="redact-1", vendor="codex", base_sha=BASE_SHA, apply=True, api_call=lambda _m, _p, _b: GitHubApiResponse(500, {"message": leaked}, leaked))
        self.assertEqual(err_ctx.exception.message, "failed to create claim ref refs/heads/cm-claim/redact-1: HTTP 500")

    def test_branch_edge_cases_transport_error_and_fail_closed_422(self) -> None:
        api = SimulatedGitHubRefsApi()
        api.refs.update({"refs/heads/codex/same-base": BASE_SHA, "refs/heads/codex/diverged-base": NEXT_SHA, "refs/heads/codex/wrong-ref": BASE_SHA})
        res = claim_refs.create_claim(repo="acme/demo", task_id="same-base", vendor="codex", base_sha=BASE_SHA, apply=True, api_call=api)
        self.assertEqual((res["status"], res["claimed"], res["branch_already_exists"], res["branch_matches_base_sha"]), ("claimed", True, True, True))
        res_div = claim_refs.create_claim(repo="acme/demo", task_id="diverged-base", vendor="codex", base_sha=BASE_SHA, apply=True, api_call=api)
        self.assertEqual((res_div["status"], res_div["claimed"], res_div["branch_already_exists"], res_div["branch_matches_base_sha"]), ("claimed_branch_diverged", True, True, False))
        res_no_branch = claim_refs.create_claim(repo="acme/demo", task_id="claim-only", vendor="claude", base_sha=BASE_SHA, create_branch=False, apply=True, api_call=api)
        self.assertEqual((res_no_branch["status"], res_no_branch["branch_ref"], res_no_branch["branch_created"]), ("claimed", None, False))

        def fail_second_post(method: str, path: str, body: Mapping[str, Any] | None) -> GitHubApiResponse:
            if body and str(body.get("ref", "")).startswith("refs/heads/codex/"):
                raise ClaimRefError("GITHUB_API_ERROR", "gh api POST failed: TimeoutExpired")
            return api(method, path, body)

        res_err = claim_refs.create_claim(repo="acme/demo", task_id="branch-timeout", vendor="codex", base_sha=BASE_SHA, apply=True, api_call=fail_second_post)
        self.assertEqual((res_err["status"], res_err["claimed"], res_err["branch_created"]), ("claimed_branch_failed", True, False))
        self.assertIn("TimeoutExpired", res_err["branch_error"])
        res_wrong = claim_refs.create_claim(repo="acme/demo", task_id="wrong-ref", vendor="codex", base_sha=BASE_SHA, apply=True, api_call=lambda m, p, b: GitHubApiResponse(200, {"ref": "refs/heads/other", "object": {"type": "commit", "sha": BASE_SHA}}) if m == "GET" else api(m, p, b))
        self.assertEqual((res_wrong["status"], res_wrong["claimed"]), ("claimed_branch_failed", True))
        for bad_resp in (GitHubApiResponse(422, None, "HTTP 422"), GitHubApiResponse(422, {"message": "Object does not exist"}, "HTTP 422")):
            with self.assertRaises(ClaimRefError) as ctx:
                claim_refs.create_claim(repo="acme/demo", task_id="bad-422", vendor="codex", base_sha=BASE_SHA, apply=True, api_call=lambda _m, _p, _b, r=bad_resp: r)
            self.assertEqual(ctx.exception.code, "GITHUB_API_ERROR")

    def test_status_large_repo_validation_and_release_fail_closed(self) -> None:
        api = SimulatedGitHubRefsApi(page_limit=50)
        api.refs.update({f"refs/heads/aaa-branch-{i:03d}": BASE_SHA for i in range(120)})
        api.refs["refs/heads/cm-claim/task-7-extra"] = BASE_SHA
        self.assertEqual(claim_refs.inspect_claim(repo="acme/demo", task_id="task-7", api_call=api)["status"], "unclaimed")

        claim_refs.create_claim(repo="acme/demo", task_id="task-7", vendor="antigravity", base_sha=BASE_SHA, apply=True, api_call=api)
        st_zero = claim_refs.inspect_claim(repo="acme/demo", task_id="task-7", api_call=api)
        self.assertEqual((st_zero["status"], st_zero["claim_sha"], st_zero["staleness_hint"], [b["branch"] for b in st_zero["vendor_branches"]]), ("claimed", BASE_SHA, "zero_commits_ahead", ["antigravity/task-7"]))
        api.refs["refs/heads/antigravity/task-7"] = NEXT_SHA
        self.assertEqual(claim_refs.inspect_claim(repo="acme/demo", task_id="task-7", api_call=api)["staleness_hint"], "branch_sha_differs")

        for bad_entries, expected_msg in (
            ([{"ref": "bad"}], "malformed, unexpected, or duplicate"),
            ([{"ref": "refs/heads/other/task-7", "object": {"type": "commit", "sha": BASE_SHA}}], "malformed, unexpected, or duplicate"),
            ([{"ref": "refs/heads/cm-claim/task-7 ", "object": {"type": "commit", "sha": BASE_SHA}}], "branch name is invalid or unsafe"),
            ([{"ref": "refs/heads/cm-claim/task-7\n", "object": {"type": "commit", "sha": BASE_SHA}}], "branch name is invalid or unsafe"),
            ([{"ref": "refs/heads/cm-claim/task-7", "object": {"type": "commit", "sha": BASE_SHA}}, {"ref": "refs/heads/cm-claim/task-7", "object": {"type": "commit", "sha": NEXT_SHA}}], "malformed, unexpected, or duplicate"),
            ([{"ref": "refs/heads/cm-claim/task-7", "object": {"type": "tag", "sha": BASE_SHA}}], "missing or invalid SHA for ref"),
            ([{"ref": "refs/heads/cm-claim/task-7", "object": {"type": "tree", "sha": BASE_SHA}}], "missing or invalid SHA for ref"),
            ([{"ref": "refs/heads/cm-claim/task-7", "object": {"sha": BASE_SHA}}], "missing or invalid SHA for ref"),
        ):
            with self.subTest(expected_msg=expected_msg, bad_entries=bad_entries), self.assertRaises(ClaimRefError) as ctx:
                claim_refs.inspect_claim(repo="acme/demo", task_id="task-7", api_call=lambda _m, p, _b, e=bad_entries: GitHubApiResponse(200, e if p.endswith("/cm-claim/task-7") else []))
            self.assertEqual(ctx.exception.code, "GITHUB_API_ERROR")
            self.assertIn(expected_msg, ctx.exception.message)

        seen = 0
        def racing_api(m: str, p: str, b: Mapping[str, Any] | None) -> GitHubApiResponse:
            nonlocal seen
            if p.endswith("/cm-claim/task-7") and (seen := seen + 1) == 1:
                return GitHubApiResponse(200, [])
            return api(m, p, b)

        with self.assertRaises(ClaimRefError) as race_ctx:
            claim_refs.inspect_claim(repo="acme/demo", task_id="task-7", api_call=racing_api)
        self.assertEqual(race_ctx.exception.code, "CONCURRENT_REF_CHANGE")

        rel_prev = claim_refs.release_claim(repo="acme/demo", task_id="task-7", apply=False, api_call=api)
        self.assertEqual((rel_prev["status"], rel_prev["applied"], rel_prev["deletes_implementation_branches"]), ("preview", False, False))
        rel_mis = claim_refs.release_claim(repo="acme/demo", task_id="task-7", expected_sha=NEXT_SHA, apply=True, api_call=api)
        self.assertEqual((rel_mis["status"], rel_mis["released"], "refs/heads/cm-claim/task-7" in api.refs), ("claim_sha_mismatch", False, True))
        rel_apply = claim_refs.release_claim(repo="acme/demo", task_id="task-7", expected_sha=BASE_SHA, apply=True, api_call=api)
        self.assertEqual((rel_apply["status"], rel_apply["released"], rel_apply["http_status"], "refs/heads/cm-claim/task-7" not in api.refs, "refs/heads/antigravity/task-7" in api.refs), ("released", True, 204, True, True))
        self.assertEqual(claim_refs.release_claim(repo="acme/demo", task_id="task-7", apply=True, api_call=api)["status"], "not_found")
        for fail_resp in (GitHubApiResponse(404, {"message": "Not Found"}, "HTTP 404"), GitHubApiResponse(422, {"message": "Branch protection rule does not exist"}, "HTTP 422"), GitHubApiResponse(200, {"ok": True}), GitHubApiResponse(204, {"unexpected": 1}), GitHubApiResponse(204, None, "gh api exited 1")):
            with self.assertRaises(ClaimRefError) as ctx:
                claim_refs.release_claim(repo="acme/demo", task_id="task-7", apply=True, api_call=lambda _m, _p, _b, r=fail_resp: r)
            self.assertEqual(ctx.exception.code, "GITHUB_API_ERROR")

    def test_cli_wiring_no_abbrev_and_default_api_strict_http(self) -> None:
        api = SimulatedGitHubRefsApi()
        with mock.patch.object(claim_refs, "default_github_api", side_effect=api):
            for argv, expected_rc, key, val in (
                (["claim", "create", "--repo", "acme/demo", "--task-id", "cli-1", "--vendor", "codex", "--base-sha", BASE_SHA, "--json"], 0, "status", "preview"),
                (["claim", "create", "--repo", "acme/demo", "--task-id", "cli-1", "--vendor", "codex", "--base-sha", BASE_SHA, "--apply", "--json"], 0, "claimed", True),
                (["claim", "create", "--repo", "acme/demo", "--task-id", "cli-1", "--vendor", "claude", "--base-sha", BASE_SHA, "--apply", "--json"], 1, "status", "already_claimed"),
                (["claim", "status", "--repo", "acme/demo", "--task-id", "cli-1", "--json"], 0, "status", "claimed"),
                (["claim", "release", "--repo", "acme/demo", "--task-id", "cli-1", "--expected-sha", NEXT_SHA, "--apply", "--json"], 1, "status", "claim_sha_mismatch"),
                (["claim", "release", "--repo", "acme/demo", "--task-id", "cli-1", "--expected-sha", BASE_SHA, "--apply", "--json"], 0, "status", "released"),
            ):
                with redirect_stdout(io.StringIO()) as out:
                    rc = cli.main(argv)
                self.assertEqual((rc, json.loads(out.getvalue())[key]), (expected_rc, val))
            with redirect_stdout(io.StringIO()) as out:
                rc = cli.main(["claim", "release", "--repo", "acme/demo", "--task-id", "cli-1", "--expected-sha", BASE_SHA])
            self.assertEqual((rc, f"Expected SHA: {BASE_SHA}" in out.getvalue()), (0, True))
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                cli.main(["claim", "create", "--repo", "acme/demo", "--task-id", "cli-2", "--vendor", "codex", "--base-sha", BASE_SHA, "--app"])
            self.assertEqual((raised.exception.code, "refs/heads/cm-claim/cli-2" in api.refs), (2, False))
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                rc = cli.main(["claim", "create", "--repo", "acme/demo", "--task-id", "BAD_ID", "--vendor", "codex", "--json"])
            self.assertEqual((rc, err.getvalue(), json.loads(out.getvalue())["error"]["code"]), (2, "", "INVALID_TASK_ID"))

        raw_422 = 'HTTP/2.0 422 \r\ncontent-type: application/json\r\n\r\n{"message":"Reference already exists"}'
        raw_link = 'HTTP/2.0 200 \r\nlink: <https://api.github.com/next>; rel="next"\r\n\r\n[]'
        with mock.patch("shutil.which", return_value="/usr/bin/gh"):
            with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(["gh"], 1, raw_422, "gh: custom_secret=xyz (HTTP 422)")):
                resp = claim_refs.default_github_api("POST", "/repos/acme/demo/git/refs", {"ref": "refs/heads/cm-claim/t1", "sha": BASE_SHA})
            self.assertEqual((resp.status_code, resp.data, resp.error), (422, {"message": "Reference already exists"}, "HTTP 422"))
            with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(["gh"], 0, "{}", "")):
                self.assertEqual(claim_refs.default_github_api("POST", "/repos/acme/demo/git/refs", {"ref": "refs/heads/cm-claim/t1", "sha": BASE_SHA}).status_code, 0)
            with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(["gh"], 0, raw_link, "")):
                self.assertIn("truncated", claim_refs.default_github_api("GET", "/repos/acme/demo/git/matching-refs/heads/cm-claim/t1").error or "")
            with mock.patch("subprocess.run", side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")), self.assertRaises(ClaimRefError) as dec_ctx:
                claim_refs.default_github_api("GET", "/repos/acme/demo/git/matching-refs/heads/cm-claim/t1")
            self.assertEqual(dec_ctx.exception.code, "GITHUB_API_ERROR")

    def test_branch_name_git_ref_format_and_non_commit_object_rejection(self) -> None:
        for ok_branch in ("release+2026", "team@main", "release/v1.0+rc1"):
            with self.subTest(ok_branch=ok_branch):
                api = SimulatedGitHubRefsApi(default_branch=ok_branch)
                plan = claim_refs.create_claim(repo="acme/demo", task_id="branch-ok", vendor="codex", apply=False, api_call=api)
                self.assertEqual(plan["base_sha"], BASE_SHA)
        for bad_branch in ("", "@", "foo@{1}", "a..b", "bad name", "bad\tname", "bad\x7f", "bad~1", "bad^2", "bad:ref", "bad?q", "bad*g", "bad[0]", "bad\\x", "/leading", "trailing/", "a//b", ".hidden", "a/.hidden", "trailing.", "a./b", "bad.lock", "a.lock/b"):
            with self.subTest(bad_branch=bad_branch), self.assertRaises(ClaimRefError) as ctx:
                claim_refs._validate_branch_name(bad_branch)
            self.assertEqual(ctx.exception.code, "GITHUB_API_ERROR")
        for bad_obj in ({"type": "tag", "sha": BASE_SHA}, {"type": "tree", "sha": BASE_SHA}, {"sha": BASE_SHA}):
            with self.subTest(bad_obj=bad_obj):
                self.assertIsNone(claim_refs._extract_ref_sha({"ref": "refs/heads/main", "object": bad_obj}))
                with self.assertRaises(ClaimRefError) as ctx:
                    claim_refs.create_claim(repo="acme/demo", task_id="non-commit", vendor="codex", apply=False, api_call=lambda _m, p, _b, o=bad_obj: GitHubApiResponse(200, {"default_branch": "main"}) if p == "/repos/acme/demo" else GitHubApiResponse(200, {"ref": "refs/heads/main", "object": o}))
                self.assertEqual(ctx.exception.code, "INVALID_SHA")


if __name__ == "__main__":
    unittest.main()

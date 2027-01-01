"""Unit tests for code_mower.agent_request_cli (Phase 2 Slice 2 CLI helpers)."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from code_mower import agent_request_cli as cli_mod, agent_requests as ar, cli, mcp_observe_workspace as ws

SHA_A, SHA_B = "a" * 40, "b" * 40


def _spec(**overrides: object) -> cli_mod.AgentRequestSpec:
    return cli_mod.AgentRequestSpec(**{"action": "create", "repo": "owner/app", "number": 108, "verb": "evaluate", "from_agent": "antigravity-arch", "to_agent": "codex-t3", "to_vendor_family": "openai", **overrides})  # type: ignore[arg-type]


class AgentRequestCliTests(unittest.TestCase):
    def _assert_cli_err(self, reason: str, fn) -> cli_mod.AgentRequestCliError:
        with self.assertRaises(cli_mod.AgentRequestCliError) as raised:
            fn()
        self.assertEqual(raised.exception.reason, reason)
        return raised.exception

    def test_preview_default_zero_writes_and_roundtrip_lifecycle(self) -> None:
        fail_io = mock.Mock(side_effect=AssertionError("preview must not call GitHub"))
        res = cli_mod.run_agent_request(_spec(to_vendor_family="codex", decision_ref="council-it://decision/42", summary="Review trade-offs"), fetch_comments=fail_io, post_comment=fail_io)
        self.assertEqual((res["status"], res["applied"], res["to_vendor_family"], res["repo_write_scope"], res["allows_builder_label"], res["labels_applied"]), ("preview", False, "openai", "read_only", False, []))
        self.assertTrue(res["request_id"].startswith("req_") and len(res["request_id"]) == 16 and not (res["grants_execution_authority"] or res["grants_merge_authority"]))

        rid = res["request_id"]
        bodies = [res["comment_body"]] + [cli_mod.run_agent_request(_spec(action=act, request_id=rid, **kw))["comment_body"] for act, kw in (("ack", {}), ("progress", {"seq": 1}), ("respond", {"summary": "Looks solid"}), ("resolve", {}))]
        comments = [{"id": i, "user": {"login": "owner-login"}, "body": b, "created_at": f"2026-12-31T12:0{i}:00Z"} for i, b in enumerate(bodies, 1)]
        req = ar.reconstruct_agent_requests(comments, repo="owner/app", target_type="issue", target_number=108, trusted_authors=("owner-login",)).by_id(rid)
        assert req is not None
        self.assertEqual((req.state, req.cleanly_resolved, len(req.records)), ("resolved", True, 5))

    def test_idempotent_apply_conflict_prose_owner_authority_and_premature_resolve(self) -> None:
        stored, posts = [], []

        def fake_post(_repo: str, _num: int, body: str) -> dict:
            posts.append(body)
            entry = {"id": 500 + len(posts), "user": {"login": "owner"}, "body": body, "html_url": f"https://github.com/owner/app/issues/108#issuecomment-{500 + len(posts)}"}
            stored.append(entry)
            return entry

        forged = cli_mod.run_agent_request(_spec(verb="investigate", request_id="req_idem01", summary="forged"))["comment_body"]
        stored.append({"id": 1, "user": {"login": "external-attacker"}, "body": forged, "html_url": "https://github.com/owner/app/issues/108#issuecomment-1"})

        spec = _spec(verb="investigate", request_id="req_idem01", summary="check flaky test", message="Initial details")
        first = cli_mod.run_agent_request(spec, apply=True, current_actor="owner", fetch_comments=lambda *_: list(stored), post_comment=fake_post)
        second = cli_mod.run_agent_request(spec, apply=True, current_actor="owner", fetch_comments=lambda *_: list(stored), post_comment=fake_post)
        self.assertEqual((first["status"], first["applied"], first["idempotent_noop"], first["comment_id"]), ("posted", True, False, 501))
        self.assertEqual((second["status"], second["applied"], second["idempotent_noop"], second["comment_id"], len(posts)), ("already_posted", False, True, 501, 1))

        prose_conflict = cli_mod.run_agent_request(_spec(verb="investigate", request_id="req_idem01", summary="check flaky test", message="Updated details"), apply=True, current_actor="owner", fetch_comments=lambda *_: list(stored), post_comment=fake_post)
        target_conflict = cli_mod.run_agent_request(_spec(verb="investigate", request_id="req_idem01", to_agent="claude-cli", to_vendor_family="anthropic"), apply=True, current_actor="owner", fetch_comments=lambda *_: list(stored), post_comment=fake_post)
        self.assertEqual((prose_conflict["status"], target_conflict["status"], len(posts)), ("conflicting_duplicate", "conflicting_duplicate", 1))
        self._assert_cli_err("untrusted_actor", lambda: cli_mod.run_agent_request(_spec(request_id="req_own1"), apply=True, current_actor="random-collab", fetch_comments=lambda *_: [], post_comment=fake_post))
        owner_comment = {"id": 9, "user": {"login": "owner"}, "body": cli_mod.run_agent_request(_spec(request_id="req_own1"))["comment_body"], "html_url": "https://github.com/owner/app/issues/108#issuecomment-9"}
        auth_res = cli_mod.run_agent_request(_spec(request_id="req_own1"), apply=True, current_actor="auth-user", policy_config={"decisions": {"authorities": ["auth-user"]}}, fetch_comments=lambda *_: [owner_comment], post_comment=fake_post)
        self.assertEqual((auth_res["status"], auth_res["idempotent_noop"], len(posts)), ("already_posted", True, 1))
        self._assert_cli_err("missing_response", lambda: cli_mod.run_agent_request(_spec(action="resolve", request_id="req_idem01", verb="investigate"), apply=True, current_actor="owner", fetch_comments=lambda *_: list(stored), post_comment=fake_post))
        self._assert_cli_err("invalid_supersede", lambda: cli_mod.run_agent_request(_spec(action="supersede", request_id="req_idem01", verb="investigate", revision=1), apply=True, current_actor="owner", fetch_comments=lambda *_: list(stored), post_comment=fake_post))
        prog2 = {"id": 80, "user": {"login": "owner"}, "body": cli_mod.run_agent_request(_spec(action="progress", request_id="req_idem01", verb="investigate", seq=2))["comment_body"]}
        self._assert_cli_err("stale_progress_seq", lambda: cli_mod.run_agent_request(_spec(action="progress", request_id="req_idem01", verb="investigate", seq=1), apply=True, current_actor="owner", fetch_comments=lambda *_: [*stored, prog2], post_comment=fake_post))
        for bad_act in ("ack", "respond"):
            self._assert_cli_err("missing_request", lambda bad_act=bad_act: cli_mod.run_agent_request(_spec(action=bad_act, request_id="req_orphan1"), apply=True, current_actor="owner", fetch_comments=lambda *_: [], post_comment=fake_post))
        bogus_cancel = {"id": 88, "user": {"login": "owner"}, "body": cli_mod.run_agent_request(_spec(action="cancel", request_id="req_idem01", verb="investigate", from_agent="other-agent"))["comment_body"]}
        self.assertEqual(cli_mod.run_agent_request(_spec(action="cancel", request_id="req_idem01", verb="investigate"), apply=True, current_actor="owner", fetch_comments=lambda *_: [*stored, bogus_cancel], post_comment=fake_post)["status"], "posted")

    def test_implement_human_auth_gate_and_advisory_invariants(self) -> None:
        fail_post = mock.Mock(side_effect=AssertionError("unauthorized implement must not post"))
        self._assert_cli_err("human_authorization_required", lambda: cli_mod.run_agent_request(_spec(verb="implement"), apply=True, current_actor="owner", fetch_comments=lambda *_: [], post_comment=fail_post))
        ok = cli_mod.run_agent_request(_spec(verb="implement"), human_authorized=True, apply=True, current_actor="owner", fetch_comments=lambda *_: [], post_comment=lambda *_: {"id": 9, "html_url": "https://github.com/owner/app/issues/108#issuecomment-9"})
        self.assertEqual((ok["status"], ok["applied"], ok["labels_applied"], ok["grants_execution_authority"], ok["grants_merge_authority"]), ("posted", True, [], False, False))

        for verb in sorted(ar.ADVISORY_VERBS):
            res = cli_mod.run_agent_request(_spec(target_type="pr", number=42, verb=verb, head_sha=SHA_A if verb == "verify" else None))
            self.assertEqual((res["repo_write_scope"], res["allows_builder_label"], res["labels_applied"], res["grants_execution_authority"], res["grants_merge_authority"]), ("read_only", False, [], False, False))

    def test_fix_verify_thread_checks_and_failed_create_request_id(self) -> None:
        for kw, reason in (
            (dict(target_type="issue", verb="fix", head_sha=SHA_A), "fix_requires_pr_target"),
            (dict(target_type="pr", verb="fix", head_sha=None), "missing_head_sha"),
            (dict(target_type="pr", verb="verify", head_sha=None), "missing_head_sha"),
            (dict(action="respond", target_type="pr", verb="fix", request_id="req_fix1", head_sha=SHA_A), "missing_resolved_head_sha"),
            (dict(action="respond", target_type="pr", verb="fix", request_id="req_fix1", head_sha=SHA_A, resolved_head_sha=SHA_A), "resolved_head_sha_must_differ"),
        ):
            with self.subTest(reason=reason):
                self._assert_cli_err(reason, lambda kw=kw: cli_mod.run_agent_request(_spec(number=42, **kw)))

        self.assertIn(SHA_B, cli_mod.run_agent_request(_spec(action="respond", number=42, target_type="pr", verb="fix", request_id="req_fix1", head_sha=SHA_A, resolved_head_sha=SHA_B))["comment_body"])
        # Resolve & respond validate against live PR head SHA (reject stale live head; accept matching live head).
        fix_req = {"id": 1, "user": {"login": "owner"}, "body": cli_mod.run_agent_request(_spec(number=42, target_type="pr", verb="fix", request_id="req_fix1", head_sha=SHA_A))["comment_body"]}
        fix_resp = {"id": 2, "user": {"login": "owner"}, "body": cli_mod.run_agent_request(_spec(action="respond", number=42, target_type="pr", verb="fix", request_id="req_fix1", head_sha=SHA_A, resolved_head_sha=SHA_B))["comment_body"]}
        self._assert_cli_err("missing_request", lambda: cli_mod.run_agent_request(_spec(action="respond", number=42, target_type="pr", verb="fix", request_id="req_fix1", head_sha=SHA_A, resolved_head_sha=SHA_B), apply=True, current_actor="owner", fetch_thread=lambda *_: {"target_type": "pr", "comments": [fix_req], "current_head_sha": SHA_A}, post_comment=mock.Mock()))
        self._assert_cli_err("missing_response", lambda: cli_mod.run_agent_request(_spec(action="resolve", number=42, target_type="pr", verb="fix", request_id="req_fix1", head_sha=SHA_A, resolved_head_sha=SHA_B), apply=True, current_actor="owner", fetch_thread=lambda *_: {"target_type": "pr", "comments": [fix_req, fix_resp], "current_head_sha": SHA_A}, post_comment=mock.Mock()))
        self.assertEqual(cli_mod.run_agent_request(_spec(action="resolve", number=42, target_type="pr", verb="fix", request_id="req_fix1", head_sha=SHA_A), apply=True, current_actor="owner", fetch_thread=lambda *_: {"target_type": "pr", "comments": [fix_req, fix_resp], "current_head_sha": SHA_B}, post_comment=lambda *_: {"id": 3, "html_url": "https://github.com/owner/app/issues/42#issuecomment-3"})["status"], "posted")
        for v in ("fix", "verify"):
            self._assert_cli_err("stale_head_sha", lambda v=v: cli_mod.run_agent_request(_spec(number=42, target_type="pr", verb=v, head_sha=SHA_A), apply=True, current_actor="owner", fetch_thread=lambda *_: {"target_type": "pr", "comments": [], "current_head_sha": SHA_B}, post_comment=mock.Mock()))
        # Issue-scoped verify fails closed on resolve without a live head SHA (matching Observe), and succeeds when current_head_sha matches.
        iv_req = {"id": 1, "user": {"login": "owner"}, "body": cli_mod.run_agent_request(_spec(verb="verify", request_id="req_iv1", head_sha=SHA_A))["comment_body"]}
        iv_resp = {"id": 2, "user": {"login": "owner"}, "body": cli_mod.run_agent_request(_spec(action="respond", verb="verify", request_id="req_iv1", head_sha=SHA_A), apply=True, current_actor="owner", fetch_thread=lambda *_: {"target_type": "issue", "comments": [iv_req], "current_head_sha": None}, post_comment=lambda *_: {"id": 2, "html_url": "https://github.com/owner/app/issues/108#issuecomment-2"})["comment_body"]}
        self._assert_cli_err("unknown_head_sha", lambda: cli_mod.run_agent_request(_spec(action="resolve", verb="verify", request_id="req_iv1", head_sha=SHA_A), apply=True, current_actor="owner", fetch_thread=lambda *_: {"target_type": "issue", "comments": [iv_req, iv_resp], "current_head_sha": None}, post_comment=mock.Mock()))
        self.assertEqual(cli_mod.run_agent_request(_spec(action="resolve", verb="verify", request_id="req_iv1", head_sha=SHA_A), apply=True, current_actor="owner", current_head_sha=SHA_A, fetch_thread=lambda *_: {"target_type": "issue", "comments": [iv_req, iv_resp], "current_head_sha": None}, post_comment=lambda *_: {"id": 3, "html_url": "https://github.com/owner/app/issues/108#issuecomment-3"})["status"], "posted")
        self._assert_cli_err("target_type_mismatch", lambda: cli_mod.run_agent_request(_spec(number=42, target_type="issue"), apply=True, current_actor="owner", fetch_thread=lambda *_: {"target_type": "pr", "comments": []}, post_comment=mock.Mock()))

        with mock.patch.object(cli_mod, "_gh_json", side_effect=[{"number": 108, "comments": 5, "body": ""}, [{"id": 1, "body": "x"}]]), self.assertRaisesRegex(RuntimeError, "incomplete comment history"):
            cli_mod._gh_fetch_thread("owner/app", 108)
        body_marker = cli_mod.run_agent_request(_spec(request_id="req_body1"))["comment_body"]
        with mock.patch.object(cli_mod, "_gh_json", return_value={"number": 108, "comments": 0, "body": body_marker, "user": {"login": "owner"}, "html_url": "https://github.com/owner/app/issues/108"}):
            body_thread = cli_mod._gh_fetch_thread("owner/app", 108)["comments"]
            self.assertEqual((len(body_thread), body_thread[0]["id"]), (1, 0))
        legacy_b64 = __import__("base64").b64encode(b"decisions:\n  authorities:\n    - legacy-auth\n").decode("ascii")
        with mock.patch.object(cli_mod, "_gh_json", side_effect=[None, {"content": legacy_b64}]):
            self.assertEqual(cli_mod._gh_fetch_remote_policy("owner/app"), {"decisions": {"authorities": ["legacy-auth"]}})

        with mock.patch.object(cli_mod, "_gh_fetch_thread", return_value={"target_type": "issue", "comments": []}), mock.patch.object(cli_mod, "_gh_current_actor", return_value="owner"), mock.patch.object(cli_mod, "_gh_fetch_remote_policy", return_value=None), mock.patch.object(cli_mod, "_gh_post_issue_comment", side_effect=RuntimeError("timeout")), redirect_stdout(StringIO()) as out:
            rc = cli_mod.main(["create", "--repo", "owner/app", "--number", "108", "--verb", "evaluate", "--from-agent", "antigravity-arch", "--to-agent", "codex-t3", "--to-vendor-family", "openai", "--apply", "--json"])
        err_obj = json.loads(out.getvalue())
        self.assertEqual((rc, err_obj["status"], err_obj["reason"], err_obj["request_id"].startswith("req_")), (1, "error", "github_api_error", True))

    def test_fleet_json_resolution_degraded_fail_closed_and_tier1_actor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, bad = Path(tmp) / "fleet.json", Path(tmp) / "bad.json"
            cfg.write_text(json.dumps({"repos": ["owner/app"], "agents": {"codex-t3": {"vendor_family": "openai", "harness": "codex-cli"}}}), encoding="utf-8")
            bad.write_text("{not-json", encoding="utf-8")
            self.assertEqual(cli_mod.run_agent_request(_spec(verb="plan", to_vendor_family=None), fleet_config=cfg)["to_vendor_family"], "openai")
            self._assert_cli_err("vendor_family_mismatch", lambda: cli_mod.run_agent_request(_spec(verb="plan", to_vendor_family="anthropic"), fleet_config=cfg))
            with mock.patch.object(ws, "load_fleet_clone_registry", return_value=ws.load_fleet_clone_registry(fleet_config=bad)):
                self._assert_cli_err("fleet_config_error", lambda: cli_mod.run_agent_request(_spec()))

        tier1 = {"antigravity-arch": ws.FleetAgentEntry("antigravity-arch", "google", "agy", "cm-builder-agy[bot]")}
        self._assert_cli_err("actor_mismatch", lambda: cli_mod.run_agent_request(_spec(), agents=tier1, apply=True, current_actor="owner-login", fetch_comments=lambda *_: [], post_comment=mock.Mock()))

    def test_delimiters_secrets_oversized_and_cli_dispatch(self) -> None:
        for extra, reason in (
            ({"summary": "bad <!-- marker"}, "embedded_html_comment_delimiter"),
            ({"message": "bad --> marker"}, "embedded_html_comment_delimiter"),
            ({"summary": "token ghp_1234567890abcdefghij1234567890abcdef"}, "redacted_secret_or_path"),
            ({"summary": "Authorization: Basic dXNlcjpwYXNz"}, "redacted_secret_or_path"),
            ({"summary": '{"password": "my secret phrase"}'}, "redacted_secret_or_path"),
            ({"summary": "X-API-Key: mysecretvalue123"}, "redacted_secret_or_path"),
            ({"message": "path /opt/dev/secret.txt"}, "redacted_secret_or_path"),
            ({"summary": "x" * 4200}, "payload_too_large"),
            ({"request_id": "sk_live_abcdefghijkl1234"}, "invalid_request_id"),
            ({"from_agent": "sk_live_abcdefghijkl1234"}, "invalid_from_agent"),
            ({"repo": " owner/app "}, "invalid_repo"),
        ):
            with self.subTest(reason=reason):
                self._assert_cli_err(reason, lambda extra=extra: cli_mod.run_agent_request(_spec(**extra)))

        self.assertEqual(cli_mod.run_agent_request(_spec(decision_ref="https://github.com/owner/app/issues/108#issuecomment-1234567890"))["status"], "preview")
        self.assertEqual(cli_mod.run_agent_request(_spec(decision_ref="https://[::1]/issues/108"))["status"], "preview")
        self.assertNotIn("ghp_", str(self._assert_cli_err("invalid_repo", lambda: cli_mod.run_agent_request(_spec(repo="ghp_1234567890abcdefghij1234567890abcdef")))))
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as abbr:
            cli_mod.main(["create", "--repo", "owner/app", "--number", "108", "--verb", "evaluate", "--from-agent", "antigravity-arch", "--to-agent", "codex-t3", "--to-vendor-family", "openai", "--app"])
        self.assertEqual(abbr.exception.code, 2)

        for act in ("needs-owner", "decline", "supersede", "cancel"):
            with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                rc = cli.main(["agent-request", act, "--repo", "owner/app", "--number", "108", "--verb", "evaluate", "--from-agent", "antigravity-arch", "--to-agent", "codex-t3", "--to-vendor-family", "openai", "--request-id", "req_cli01", "--json"])
            self.assertEqual((rc, err.getvalue(), json.loads(out.getvalue())["status"], json.loads(out.getvalue())["kind"]), (0, "", "preview", cli_mod.ACTION_TO_KIND[act]))

    def test_supersede_gates_stale_verify_replacement_and_whitespace_prose_dedup(self) -> None:
        sha_c = "c" * 40
        imp_req = {"id": 1, "user": {"login": "owner"}, "body": cli_mod.run_agent_request(_spec(verb="implement", request_id="req_sup_imp"))["comment_body"], "created_at": "2026-12-31T12:00:00Z"}
        self._assert_cli_err("human_authorization_required", lambda: cli_mod.run_agent_request(_spec(action="supersede", verb="implement", request_id="req_sup_imp", revision=2), apply=True, current_actor="owner", fetch_comments=lambda *_: [imp_req], post_comment=mock.Mock()))
        sup_imp = cli_mod.run_agent_request(_spec(action="supersede", verb="implement", request_id="req_sup_imp", revision=2), human_authorized=True, apply=True, current_actor="owner", fetch_comments=lambda *_: [imp_req], post_comment=lambda *_: {"id": 2, "html_url": "https://github.com/owner/app/issues/108#issuecomment-2"})
        self.assertEqual(sup_imp["status"], "posted")

        v1 = {"id": 1, "user": {"login": "owner"}, "body": cli_mod.run_agent_request(_spec(number=42, target_type="pr", verb="verify", request_id="req_vsup", head_sha=SHA_A))["comment_body"], "created_at": "2026-12-31T12:00:00Z"}
        self._assert_cli_err("stale_head_sha", lambda: cli_mod.run_agent_request(_spec(action="supersede", number=42, target_type="pr", verb="verify", request_id="req_vsup", revision=2, head_sha=SHA_A), apply=True, current_actor="owner", fetch_thread=lambda *_: {"target_type": "pr", "comments": [v1], "current_head_sha": SHA_B}, post_comment=mock.Mock()))
        self._assert_cli_err("stale_head_sha", lambda: cli_mod.run_agent_request(_spec(action="supersede", number=42, target_type="pr", verb="verify", request_id="req_vsup", revision=2, head_sha=SHA_B), apply=True, current_actor="owner", current_head_sha=SHA_A, fetch_thread=lambda *_: {"target_type": "pr", "comments": [v1], "current_head_sha": SHA_B}, post_comment=mock.Mock()))
        sup_v2_res = cli_mod.run_agent_request(_spec(action="supersede", number=42, target_type="pr", verb="verify", request_id="req_vsup", revision=2, head_sha=SHA_B), apply=True, current_actor="owner", fetch_thread=lambda *_: {"target_type": "pr", "comments": [v1], "current_head_sha": SHA_B}, post_comment=lambda *_: {"id": 2, "html_url": "https://github.com/owner/app/issues/42#issuecomment-2"})
        self.assertEqual(sup_v2_res["status"], "posted")
        sup_v2 = {"id": 2, "user": {"login": "owner"}, "body": sup_v2_res["comment_body"], "created_at": "2026-12-31T12:01:00Z"}
        sup_v3 = {"id": 20, "user": {"login": "owner"}, "body": cli_mod.run_agent_request(_spec(action="supersede", number=42, target_type="pr", verb="verify", request_id="req_vsup", revision=3, head_sha=SHA_B))["comment_body"], "created_at": "2026-12-31T12:01:30Z"}
        bogus_v1 = {"id": 21, "user": {"login": "owner"}, "body": cli_mod.run_agent_request(_spec(action="cancel", number=42, target_type="pr", verb="verify", request_id="req_vsup", revision=1, head_sha=SHA_A, from_agent="other-agent"))["comment_body"], "created_at": "2026-12-31T12:00:30Z"}
        self._assert_cli_err("conflicting_supersede", lambda: cli_mod.run_agent_request(_spec(number=42, target_type="pr", verb="verify", request_id="req_vsup", revision=2, head_sha=SHA_B, to_agent="claude-cli", to_vendor_family="anthropic"), apply=True, current_actor="owner", fetch_thread=lambda *_: {"target_type": "pr", "comments": [v1, sup_v3], "current_head_sha": SHA_B}, post_comment=mock.Mock()))
        self._assert_cli_err("conflicting_supersede", lambda: cli_mod.run_agent_request(_spec(number=42, target_type="pr", verb="verify", request_id="req_vsup", revision=2, head_sha=SHA_B, to_agent="claude-cli", to_vendor_family="anthropic"), apply=True, current_actor="owner", fetch_thread=lambda *_: {"target_type": "pr", "comments": [v1, bogus_v1, sup_v2], "current_head_sha": SHA_B}, post_comment=mock.Mock()))
        self._assert_cli_err("stale_head_sha", lambda: cli_mod.run_agent_request(_spec(number=42, target_type="pr", verb="verify", request_id="req_vsup", revision=2, head_sha=sha_c), apply=True, current_actor="owner", fetch_thread=lambda *_: {"target_type": "pr", "comments": [v1, sup_v2], "current_head_sha": sha_c}, post_comment=mock.Mock()))
        req_v2_res = cli_mod.run_agent_request(_spec(number=42, target_type="pr", verb="verify", request_id="req_vsup", revision=2, head_sha=SHA_B), apply=True, current_actor="owner", fetch_thread=lambda *_: {"target_type": "pr", "comments": [v1, sup_v2], "current_head_sha": SHA_B}, post_comment=lambda *_: {"id": 3, "html_url": "https://github.com/owner/app/issues/42#issuecomment-3"})
        req_v2 = {"id": 3, "user": {"login": "owner"}, "body": req_v2_res["comment_body"], "created_at": "2026-12-31T12:02:00Z"}
        resp_v2 = {"id": 4, "user": {"login": "owner"}, "body": cli_mod.run_agent_request(_spec(action="respond", number=42, target_type="pr", verb="verify", request_id="req_vsup", revision=2, head_sha=SHA_B))["comment_body"], "created_at": "2026-12-31T12:03:00Z"}
        res_v2_res = cli_mod.run_agent_request(_spec(action="resolve", number=42, target_type="pr", verb="verify", request_id="req_vsup", revision=2, head_sha=SHA_B), apply=True, current_actor="owner", fetch_thread=lambda *_: {"target_type": "pr", "comments": [v1, sup_v2, req_v2, resp_v2], "current_head_sha": SHA_B}, post_comment=lambda *_: {"id": 5, "html_url": "https://github.com/owner/app/issues/42#issuecomment-5"})
        self.assertEqual((req_v2_res["status"], res_v2_res["status"]), ("posted", "posted"))
        recon = ar.reconstruct_agent_requests([v1, sup_v2, req_v2, resp_v2, {"id": 5, "user": {"login": "owner"}, "body": res_v2_res["comment_body"], "created_at": "2026-12-31T12:04:00Z"}], repo="owner/app", target_type="pr", target_number=42, current_head_sha=SHA_B, trusted_authors=("owner",)).by_id("req_vsup")
        assert recon is not None
        self.assertEqual((recon.revision, recon.state, recon.cleanly_resolved, recon.anomalies), (2, "resolved", True, ()))

        orig = cli_mod.run_agent_request(_spec(verb="investigate", request_id="req_ws1", message="    if x:\n        return 1\n- step a\n- step b"))["comment_body"]
        crlf_existing = [{"id": 10, "user": {"login": "owner"}, "body": orig.replace("\n", "\r\n") + "\r\n", "html_url": "https://github.com/owner/app/issues/108#issuecomment-10"}]
        self.assertEqual(cli_mod.run_agent_request(_spec(verb="investigate", request_id="req_ws1", message="    if x:\n        return 1\n- step a\n- step b"), apply=True, current_actor="owner", fetch_comments=lambda *_: crlf_existing, post_comment=mock.Mock())["status"], "already_posted")
        for edited in ("  if x:\n        return 1\n- step a\n- step b", "    if x:\n    return 1\n- step a\n- step b", "if x: return 1 - step a - step b", "    if x:\n        return 1\n\n- step a\n- step b"):
            with self.subTest(edited=edited):
                self.assertEqual(cli_mod.run_agent_request(_spec(verb="investigate", request_id="req_ws1", message=edited), apply=True, current_actor="owner", fetch_comments=lambda *_: crlf_existing, post_comment=mock.Mock())["status"], "conflicting_duplicate")


if __name__ == "__main__":
    unittest.main()

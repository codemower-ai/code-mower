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
    base: dict[str, object] = {
        "action": "create", "repo": "owner/app", "number": 108, "verb": "evaluate",
        "from_agent": "antigravity-arch", "to_agent": "codex-t3", "to_vendor_family": "openai",
    }
    return cli_mod.AgentRequestSpec(**{**base, **overrides})  # type: ignore[arg-type]


class AgentRequestCliTests(unittest.TestCase):
    def test_preview_default_zero_writes_and_roundtrip_lifecycle(self) -> None:
        fail_io = mock.Mock(side_effect=AssertionError("preview must not call GitHub"))
        create_res = cli_mod.run_agent_request(
            _spec(to_vendor_family="codex", decision_ref="council-it://decision/42", summary="Review trade-offs"),
            fetch_comments=fail_io, post_comment=fail_io,
        )
        self.assertEqual((create_res["status"], create_res["applied"], create_res["to_vendor_family"]), ("preview", False, "openai"))
        self.assertTrue(create_res["request_id"].startswith("req_") and len(create_res["request_id"]) == 16)
        self.assertEqual((create_res["repo_write_scope"], create_res["allows_builder_label"], create_res["labels_applied"]), ("read_only", False, []))
        self.assertFalse(create_res["grants_execution_authority"] or create_res["grants_merge_authority"])

        parsed = ar.parse_agent_request_markers(create_res["comment_body"], author="owner-login", trusted_authors=("owner-login",))
        self.assertEqual((len(parsed.records), len(parsed.invalid_markers)), (1, 0))

        rid = create_res["request_id"]
        bodies = [create_res["comment_body"]] + [
            cli_mod.run_agent_request(_spec(action=act, request_id=rid, **kw))["comment_body"]
            for act, kw in (("ack", {}), ("progress", {"seq": 1}), ("respond", {"summary": "Looks solid"}), ("resolve", {}))
        ]
        comments = [{"id": i, "user": {"login": "owner-login"}, "body": b, "created_at": f"2026-12-31T12:0{i}:00Z"} for i, b in enumerate(bodies, 1)]
        req = ar.reconstruct_agent_requests(comments, repo="owner/app", target_type="issue", target_number=108, trusted_authors=("owner-login",)).by_id(rid)
        assert req is not None
        self.assertEqual((req.state, req.cleanly_resolved, len(req.records)), ("resolved", True, 5))

    def test_idempotent_apply_posts_once_conflict_fails_closed_and_ignores_untrusted(self) -> None:
        stored, posts = [], []

        def fake_post(_repo: str, _num: int, body: str) -> dict:
            posts.append(body)
            entry = {"id": 500 + len(posts), "user": {"login": "owner-login"}, "body": body, "html_url": f"https://github.com/owner/app/issues/108#issuecomment-{500 + len(posts)}"}
            stored.append(entry)
            return entry

        forged = cli_mod.run_agent_request(_spec(verb="investigate", request_id="req_idem01", summary="forged"))["comment_body"]
        stored.append({"id": 1, "user": {"login": "external-attacker"}, "body": forged, "html_url": "https://github.com/owner/app/issues/108#issuecomment-1"})

        spec = _spec(verb="investigate", request_id="req_idem01", summary="check flaky test")
        first = cli_mod.run_agent_request(spec, apply=True, current_actor="owner-login", fetch_comments=lambda *_: list(stored), post_comment=fake_post)
        second = cli_mod.run_agent_request(spec, apply=True, current_actor="owner-login", fetch_comments=lambda *_: list(stored), post_comment=fake_post)
        self.assertEqual((first["status"], first["applied"], first["idempotent_noop"], first["comment_id"]), ("posted", True, False, 501))
        self.assertEqual((second["status"], second["applied"], second["idempotent_noop"], second["comment_id"]), ("already_posted", False, True, 501))
        self.assertEqual(len(posts), 1)

        with mock.patch.object(cli_mod, "_gh_fetch_issue_comments", side_effect=lambda *_: list(stored)), mock.patch.object(cli_mod, "_gh_current_actor", return_value="owner-login"), mock.patch.object(cli_mod, "_gh_post_issue_comment", side_effect=fake_post):
            with redirect_stdout(StringIO()) as out:
                rc = cli_mod.main([
                    "create", "--repo", "owner/app", "--number", "108", "--verb", "investigate",
                    "--from-agent", "antigravity-arch", "--to-agent", "codex-t3", "--to-vendor-family", "openai",
                    "--request-id", "req_idem01", "--summary", "different summary", "--apply", "--json",
                ])
        conflict = json.loads(out.getvalue())
        self.assertEqual((rc, conflict["status"], conflict["applied"], len(posts)), (1, "conflicting_duplicate", False, 1))

    def test_implement_human_auth_gate_and_advisory_invariants(self) -> None:
        fail_post = mock.Mock(side_effect=AssertionError("unauthorized implement must not post"))
        with self.assertRaises(cli_mod.AgentRequestCliError) as raised:
            cli_mod.run_agent_request(_spec(verb="implement"), apply=True, current_actor="owner-login", fetch_comments=lambda *_: [], post_comment=fail_post)
        self.assertEqual(raised.exception.reason, "human_authorization_required")

        ok = cli_mod.run_agent_request(
            _spec(verb="implement"), human_authorized=True, apply=True, current_actor="owner-login",
            fetch_comments=lambda *_: [], post_comment=lambda *_: {"id": 9, "html_url": "https://github.com/owner/app/issues/108#issuecomment-9"},
        )
        self.assertEqual((ok["status"], ok["applied"], ok["labels_applied"]), ("posted", True, []))
        self.assertFalse(ok["grants_execution_authority"] or ok["grants_merge_authority"])

        for verb in sorted(ar.ADVISORY_VERBS):
            res = cli_mod.run_agent_request(_spec(target_type="pr", number=42, verb=verb, head_sha=SHA_A if verb == "verify" else None))
            self.assertEqual((res["repo_write_scope"], res["allows_builder_label"], res["labels_applied"]), ("read_only", False, []))
            self.assertFalse(res["grants_execution_authority"] or res["grants_merge_authority"])

    def test_fix_and_verify_sha_and_target_invariants(self) -> None:
        for kw, reason in (
            (dict(target_type="issue", verb="fix", head_sha=SHA_A), "fix_requires_pr_target"),
            (dict(target_type="pr", verb="fix", head_sha=None), "missing_head_sha"),
            (dict(target_type="pr", verb="verify", head_sha=None), "missing_head_sha"),
            (dict(action="respond", target_type="pr", verb="fix", request_id="req_fix1", head_sha=SHA_A), "missing_resolved_head_sha"),
            (dict(action="respond", target_type="pr", verb="fix", request_id="req_fix1", head_sha=SHA_A, resolved_head_sha=SHA_A), "resolved_head_sha_must_differ"),
        ):
            with self.subTest(reason=reason), self.assertRaises(cli_mod.AgentRequestCliError) as raised:
                cli_mod.run_agent_request(_spec(number=42, **kw))
            self.assertEqual(raised.exception.reason, reason)

        valid = cli_mod.run_agent_request(_spec(action="respond", number=42, target_type="pr", verb="fix", request_id="req_fix1", head_sha=SHA_A, resolved_head_sha=SHA_B))
        self.assertEqual(valid["status"], "preview")
        self.assertIn(SHA_B, valid["comment_body"])

    def test_fleet_json_vendor_family_resolution_and_tier1_actor_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "fleet.json"
            cfg.write_text(json.dumps({"repos": ["owner/app"], "agents": {"codex-t3": {"vendor_family": "openai", "harness": "codex-cli"}}}), encoding="utf-8")
            res = cli_mod.run_agent_request(_spec(verb="plan", to_vendor_family=None), fleet_config=cfg)
            self.assertEqual(res["to_vendor_family"], "openai")
            with self.assertRaises(cli_mod.AgentRequestCliError) as raised:
                cli_mod.run_agent_request(_spec(verb="plan", to_vendor_family="anthropic"), fleet_config=cfg)
            self.assertEqual(raised.exception.reason, "vendor_family_mismatch")

        tier1 = {"antigravity-arch": ws.FleetAgentEntry("antigravity-arch", "google", "agy", "cm-builder-agy[bot]")}
        with self.assertRaises(cli_mod.AgentRequestCliError) as raised:
            cli_mod.run_agent_request(_spec(), agents=tier1, apply=True, current_actor="owner-login", fetch_comments=lambda *_: [], post_comment=mock.Mock())
        self.assertEqual(raised.exception.reason, "actor_mismatch")

    def test_delimiters_oversized_secret_id_and_cli_dispatch(self) -> None:
        for extra, reason in (
            ({"summary": "bad <!-- marker"}, "embedded_html_comment_delimiter"),
            ({"message": "bad --> marker"}, "embedded_html_comment_delimiter"),
            ({"summary": "x" * 4200}, "payload_too_large"),
            ({"request_id": "ghp_1234567890abcdefghij1234567890abcdef"}, "invalid_request_id"),
            ({"repo": " owner/app "}, "invalid_repo"),
        ):
            with self.subTest(reason=reason), self.assertRaises(cli_mod.AgentRequestCliError) as raised:
                cli_mod.run_agent_request(_spec(**extra))
            self.assertEqual(raised.exception.reason, reason)

        for act in ("needs-owner", "decline", "supersede", "cancel"):
            with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                rc = cli.main([
                    "agent-request", act, "--repo", "owner/app", "--number", "108", "--verb", "evaluate",
                    "--from-agent", "antigravity-arch", "--to-agent", "codex-t3", "--to-vendor-family", "openai",
                    "--request-id", "req_cli01", "--json",
                ])
            self.assertEqual((rc, err.getvalue()), (0, ""))
            data = json.loads(out.getvalue())
            self.assertEqual((data["status"], data["kind"], data["applied"]), ("preview", cli_mod.ACTION_TO_KIND[act], False))


if __name__ == "__main__":
    unittest.main()

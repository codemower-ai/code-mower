"""Unit tests for dual-vendor routing and OpenAI/Anthropic managed reviewer adapters."""

from __future__ import annotations

from http.client import IncompleteRead
import json
import unittest
from typing import Any

from code_mower.managed_reviewer import (
    AnthropicManagedAdapter, CollectedDiff, HttpResponse, OpenAIManagedAdapter,
    collect_api_pr_diff, parse_managed_review_output, select_managed_lanes,
)

HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40


def _json_resp(payload: Any, status: int = 200) -> HttpResponse:
    return HttpResponse(status, json.dumps(payload).encode("utf-8"))


def _collect_single_file(filename: str, patch: str, prev: str | None = None) -> CollectedDiff:
    entry: dict[str, Any] = {"filename": filename, "status": "renamed" if prev else "modified", "patch": patch, "additions": 1, "deletions": 0, "changes": 1}
    if prev:
        entry["previous_filename"] = prev

    def transport(method: str, url: str, headers: Any, body: Any, timeout: float) -> HttpResponse:
        if "/files" not in url:
            return _json_resp({"head": {"sha": HEAD_SHA}, "base": {"sha": BASE_SHA, "repo": {"id": 42}}, "changed_files": 1})
        return _json_resp([entry])

    return collect_api_pr_diff(owner="owner", repo="repo", pr_number=42, head_sha=HEAD_SHA, transport=transport)


class RoutingAndAdaptersTests(unittest.TestCase):
    def test_dual_vendor_author_exclusion_and_provenance_policy(self) -> None:
        for alias in ("builder:claude", "CODE_MOWER_BUILDER:claude", "claude[bot]", "anthropic"):
            self.assertEqual(select_managed_lanes(builder_vendors=alias, evaluation_kind="live_enforced").lanes, ("openai",))
        for alias in ("builder:codex", "CODE_MOWER_BUILDER:codex", "codex[bot]", "chatgpt-codex-connector[bot]", "openai"):
            self.assertEqual(select_managed_lanes(builder_vendors=alias, evaluation_kind="live_enforced").lanes, ("anthropic",))

        dual = select_managed_lanes(builder_vendors="unknown", evaluation_kind="live_enforced")
        self.assertEqual((dual.status, dual.lanes, dual.provenance_status), ("ok", ("openai", "anthropic"), "unverified"))
        single = select_managed_lanes(builder_vendors=None, evaluation_kind="live_enforced", available_providers=("openai",))
        self.assertEqual((single.status, single.reason), ("blocked", "unverified_provenance_requires_dual_vendor"))
        malformed = select_managed_lanes(builder_vendors=["claude", ""], evaluation_kind="live_enforced")
        self.assertEqual((malformed.status, malformed.reason), ("blocked", "unverified_provenance_requires_dual_vendor"))

        for kind in ("live_shadow", "historical_replay"):
            unverified = select_managed_lanes(builder_vendors=["claude", ""], evaluation_kind=kind)
            self.assertEqual((unverified.status, unverified.lanes, unverified.provenance_status), ("ok", ("openai",), "unverified"))
        self.assertEqual(select_managed_lanes(builder_vendors="claude", evaluation_kind="adhoc").reason, "invalid_evaluation_kind")
        self.assertEqual(select_managed_lanes(builder_vendors=["claude", "codex"], evaluation_kind="live_enforced").reason, "no_eligible_vendor_lane")

    def test_openai_and_anthropic_adapters_happy_redaction_and_fail_closed(self) -> None:
        secret_tok = "ghp_" + "Z" * 36
        name_secret = "AKIA" + "8" * 16
        diff = _collect_single_file(f"app/[id]/{name_secret}.ts", f"@@ -0,0 +1 @@\n+tok = '{secret_tok}'", prev="app/[id]/old.ts")
        self.assertEqual(diff.status, "complete")
        finding = {"severity": "P2", "category": "security", "file_path": "app/[id]/[REDACTED].ts", "line_start": 1, "line_end": 1}
        oai_req: dict[str, Any] = {}
        ant_req: dict[str, Any] = {}

        def oai_ok(m: str, u: str, h: Any, b: bytes | None, t: float) -> HttpResponse:
            oai_req.update(headers=dict(h), raw=(b or b"").decode("utf-8"), body=json.loads((b or b"{}").decode("utf-8")))
            return _json_resp({"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"verdict": "BLOCKED", "findings": [finding]})}}]})

        def ant_ok(m: str, u: str, h: Any, b: bytes | None, t: float) -> HttpResponse:
            ant_req.update(headers=dict(h), body=json.loads((b or b"{}").decode("utf-8")))
            return _json_resp({"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps({"verdict": "PASS", "findings": []})}]})

        oai = OpenAIManagedAdapter(api_key="k1", model="gpt-5", max_output_tokens=512, transport=oai_ok).review(diff)
        ant = AnthropicManagedAdapter(api_key="k2", model="claude-sonnet", max_output_tokens=512, transport=ant_ok).review(diff)
        self.assertEqual((oai.status, oai.verdict, oai.head_sha, oai.diff_identity), ("ok", "BLOCKED", HEAD_SHA, diff.diff_identity))
        self.assertEqual((ant.status, ant.verdict, len(ant.findings)), ("ok", "PASS", 0))
        self.assertNotIn(secret_tok, oai_req["raw"])
        self.assertNotIn(name_secret, oai_req["raw"])
        self.assertIn("from app/[id]/old.ts", oai_req["body"]["messages"][1]["content"])
        self.assertNotIn("tools", oai_req["body"])
        self.assertIs(oai_req["body"]["store"], False)
        self.assertNotIn("tools", ant_req["body"])
        ant_schema = json.dumps(ant_req["body"]["output_config"]["format"]["schema"])
        for unsupported in ("maxItems", "minimum", "pattern"):
            self.assertNotIn(unsupported, ant_schema)
        self.assertEqual((oai_req["headers"]["Cache-Control"], ant_req["headers"]["Cache-Control"]), ("no-store", "no-store"))

        bad_cases = [
            parse_managed_review_output("openai", "not-json"),
            parse_managed_review_output("openai", '{"verdict":"BLOCKED","verdict":"PASS","findings":[]}'),
            parse_managed_review_output("openai", json.dumps({"verdict": ["PASS"], "findings": []})),
            parse_managed_review_output("openai", json.dumps({"verdict": "PASS", "findings": [finding]})),
            parse_managed_review_output("openai", json.dumps({"verdict": "BLOCKED", "findings": []})),
            parse_managed_review_output("openai", json.dumps({"verdict": "BLOCKED", "findings": [{**finding, "line_start": True}]})),
            parse_managed_review_output("openai", json.dumps({"verdict": "BLOCKED", "findings": [{**finding, "category": "raw code; leak"}]}), allowed_files={finding["file_path"]}),
            parse_managed_review_output("openai", json.dumps({"verdict": "BLOCKED", "findings": [{**finding, "file_path": "other.py"}]}), allowed_files={finding["file_path"]}),
            OpenAIManagedAdapter(api_key="k1", model="gpt-5", transport=lambda *_: _json_resp({"choices": [{"finish_reason": "length", "message": {"content": json.dumps({"verdict": "PASS", "findings": []})}}]})).review(diff),
            OpenAIManagedAdapter(api_key="k1", model="gpt-5", transport=lambda *_: _json_resp({"choices": [{"message": {"content": json.dumps({"verdict": "PASS", "findings": []})}}]})).review(diff),
            AnthropicManagedAdapter(api_key="k2", model="claude-sonnet", transport=lambda *_: _json_resp({"stop_reason": "max_tokens", "content": [{"type": "text", "text": json.dumps({"verdict": "PASS", "findings": []})}]})).review(diff),
            AnthropicManagedAdapter(api_key="k2", model="claude-sonnet", transport=lambda *_: _json_resp({"content": [{"type": "text", "text": json.dumps({"verdict": "PASS", "findings": []})}]})).review(diff),
            OpenAIManagedAdapter(api_key="k1", model="gpt-5", transport=lambda *_: (_ for _ in ()).throw(IncompleteRead(b"x"))).review(diff),
        ]
        for res in bad_cases:
            self.assertEqual((res.status, res.verdict), ("error", None))

        skipped = OpenAIManagedAdapter(api_key="k1", model="gpt-5", transport=lambda *_: (_ for _ in ()).throw(AssertionError("dispatched"))).review(CollectedDiff("incomplete", "omitted_patch"))
        self.assertEqual((skipped.status, skipped.verdict), ("incomplete", None))


if __name__ == "__main__":
    unittest.main()

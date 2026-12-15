from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / ".github/workflows/antigravity-shadow-audit.yml"
WRAPPER_PATH = ROOT / "tools/run_antigravity_audit_pr.sh"
CONFIG_PATH = ROOT / "code-mower.yml"
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import antigravity_shadow_helper as helper  # noqa: E402


class AntigravityShadowWorkflowTests(unittest.TestCase):
    def test_wrapper_exists_executable_and_targets_antigravity_cli(self) -> None:
        self.assertTrue(WRAPPER_PATH.is_file())
        self.assertTrue(os.access(WRAPPER_PATH, os.X_OK), "wrapper must be executable")
        text = WRAPPER_PATH.read_text(encoding="utf-8")
        self.assertIn("scripts/dev-python", text)
        self.assertIn("-m code_mower.antigravity_cli_audit_pr", text)
        self.assertIn("unset CODE_MOWER_USE_LOCAL", text)
        self.assertIn("unset CODE_MOWER_USE_STANDALONE", text)

    def test_workflow_is_strictly_read_only_non_blocking_and_sandboxed(self) -> None:
        raw = WORKFLOW_PATH.read_text(encoding="utf-8")
        parsed = yaml.safe_load(raw)
        self.assertIsInstance(parsed, dict)
        self.assertEqual(parsed.get("permissions"), {"contents": "read", "pull-requests": "read"})
        self.assertEqual(parsed.get("env", {}).get("FORCE_JAVASCRIPT_ACTIONS_TO_NODE24"), "true")

        triggers = parsed.get("on") or parsed.get(True)
        self.assertIn("pull_request_target", triggers)
        self.assertIn("workflow_dispatch", triggers)

        prepare = parsed["jobs"]["prepare"]
        shadow = parsed["jobs"]["shadow_audit"]
        self.assertEqual(prepare["runs-on"], "ubuntu-latest")
        self.assertEqual(shadow["runs-on"], ["self-hosted", "macOS", "code-mower-audit"])
        self.assertEqual(shadow["needs"], "prepare")
        self.assertGreaterEqual(shadow["timeout-minutes"], 20)
        default_ref_guard = "github.ref == format('refs/heads/{0}', github.event.repository.default_branch)"
        self.assertIn(default_ref_guard, prepare["if"])
        self.assertIn(default_ref_guard, shadow["if"])
        self.assertIn("vars.CODE_MOWER_ANTIGRAVITY_SHADOW_ENABLED == 'true'", prepare["if"])

        for value in (shadow.get("env") or {}).values():
            self.assertNotIn("runner.", str(value))

        for job in (prepare, shadow):
            checkouts = [s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/checkout@")]
            self.assertEqual(len(checkouts), 1)
            self.assertEqual(checkouts[0]["uses"], "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1")
            self.assertEqual(checkouts[0]["with"].get("ref"), "${{ github.sha }}")
            self.assertIs(checkouts[0]["with"].get("persist-credentials"), False)

        uploads = [s for s in shadow["steps"] if str(s.get("uses", "")).startswith("actions/upload-artifact@")]
        self.assertEqual(len(uploads), 1)
        self.assertEqual(uploads[0]["uses"], "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9")
        self.assertIn("github.run_attempt", str(uploads[0]["with"].get("name", "")))
        self.assertIn("::stop-commands::", raw)
        self.assertIn("antigravity_shadow_helper.py", raw)
        self.assertNotIn("python3 \"${SUPPORT_PATH}/tools/antigravity_shadow_helper.py\"", raw)
        self.assertIn("\"${SUPPORT_PATH}/scripts/dev-python\" \"${SUPPORT_PATH}/tools/antigravity_shadow_helper.py\"", raw)

    def test_provenance_handles_ordinary_branches_and_google_signals(self) -> None:
        ordinary = helper.classify_google_provenance(
            {"user": {"login": "octocat"}, "head": {"ref": "feat/normal-change"}, "labels": [{"name": "builder:codex"}]},
            config_path=CONFIG_PATH,
            commit_messages=["feat: normal\n\nCODE_MOWER_BUILDER:codex"],
        )
        self.assertEqual(ordinary, {"self_authored": False, "incomplete_provenance": False, "exclude_auto": False})

        ag_trailer = helper.classify_google_provenance(
            {"user": {"login": "octocat"}, "head": {"ref": "fix/foo"}, "labels": []},
            config_path=CONFIG_PATH,
            commit_messages=["fix: thing\n\nCODE_MOWER_BUILDER:google-gemini"],
        )
        self.assertTrue(ag_trailer["self_authored"])
        self.assertTrue(ag_trailer["exclude_auto"])

        truncated = helper.classify_google_provenance(
            {"user": {"login": "octocat"}, "head": {"ref": "feat/huge"}, "labels": []},
            config_path=CONFIG_PATH,
            range_truncated=True,
        )
        self.assertFalse(truncated["self_authored"])
        self.assertTrue(truncated["incomplete_provenance"])
        self.assertTrue(truncated["exclude_auto"])

        malformed = helper.classify_google_provenance(
            {"user": {"login": "octocat"}, "head": {"ref": "feat/bad-trailer"}, "labels": []},
            config_path=CONFIG_PATH,
            commit_messages=["fix: bad\n\nCODE_MOWER_BUILDER:bad value!"],
        )
        self.assertTrue(malformed["incomplete_provenance"])
        self.assertTrue(malformed["exclude_auto"])

    def test_telemetry_sanitizes_usage_and_clears_stale_verdict_on_head_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raw_p = Path(tmp) / "raw.json"
            err_p = Path(tmp) / "err.log"
            raw_p.write_text(
                json.dumps(
                    {
                        "diagnostics": {"full_diff_bytes": 1200, "included_diff_bytes": 1200, "diff_truncated": False},
                        "raw_output": {"usage": {"input_tokens": "bad-text", "thinking_tokens": 50, "output_tokens": 10}},
                        "verdict": {
                            "verdict": "blocked",
                            "result_category": "code_review",
                            "parse_failed": False,
                            "findings": [{"severity": "P1", "file": "evil.py", "line": 3}],
                        },
                    }
                ),
                encoding="utf-8",
            )
            err_p.write_text("warning: timeout config ignored\n", encoding="utf-8")

            ok_rec = helper.build_telemetry_record(
                repo="owner/repo", pr_number=1, base_sha="a" * 40, base_ref="main", head_sha="b" * 40,
                self_authored=False, status_override="", skip_reason="", audit_exit=0, elapsed_seconds=12.345,
                timeout_seconds=360, agy_version="1.5.30", model="gemini-4-neon-high",
                ambient_plugin_count=0, ambient_mcp_count=0, raw_result_path=raw_p, raw_stderr_path=err_p,
            )
            self.assertEqual(ok_rec["status"], "ok")
            self.assertIsNone(ok_rec["input_tokens"])
            self.assertEqual(ok_rec["thinking_tokens"], 50)
            self.assertEqual(ok_rec["severity_counts"]["P1"], 1)
            self.assertNotIn("finding_locations", ok_rec)

            stale_rec = helper.build_telemetry_record(
                repo="owner/repo", pr_number=1, base_sha="a" * 40, base_ref="main", head_sha="b" * 40,
                self_authored=False, status_override="head_changed", skip_reason="", audit_exit=0, elapsed_seconds=12.0,
                timeout_seconds=360, agy_version="1.5.30", model="gemini-4-neon-high",
                ambient_plugin_count=0, ambient_mcp_count=0, raw_result_path=raw_p, raw_stderr_path=err_p,
            )
            self.assertEqual(stale_rec["status"], "head_changed")
            self.assertIsNone(stale_rec["verdict"])
            self.assertEqual(stale_rec["findings_count"], 0)

            to_p = Path(tmp) / "timeout.json"
            to_p.write_text(json.dumps({"raw_output": {"finished_reason": "timeout", "error": "turn timed out"}}), encoding="utf-8")
            to_rec = helper.build_telemetry_record(
                repo="owner/repo", pr_number=1, base_sha="a" * 40, base_ref="main", head_sha="b" * 40,
                self_authored=False, incomplete_provenance=True, status_override="", skip_reason="", audit_exit=1, elapsed_seconds=360.0,
                timeout_seconds=360, agy_version="1.5.30", model="gemini-4-neon-high",
                ambient_plugin_count=0, ambient_mcp_count=0, ambient_hook_count=0, raw_result_path=to_p, raw_stderr_path=None,
            )
            self.assertEqual(to_rec["status"], "timeout")
            self.assertIsNone(to_rec["self_authored"])
            self.assertTrue(to_rec["incomplete_provenance"])

    def test_audit_ambient_home_detects_hooks_plugins_and_clean_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            # Incidental macOS .DS_Store should not mark a clean home dirty.
            ds_dir = home / ".gemini/config/plugins"
            ds_dir.mkdir(parents=True, exist_ok=True)
            (ds_dir / ".DS_Store").write_bytes(b"")
            self.assertTrue(helper.audit_ambient_home(home)["clean"])

            # Manifest-loaded plugins (plugins.json) and CLI skill dirs must be detected.
            p_manifest = home / ".gemini/plugins.json"
            p_manifest.write_text('{"plugins": ["/opt/ext-plugin"]}\n', encoding="utf-8")
            cli_skills = home / ".gemini/antigravity-cli/skills/custom"
            cli_skills.mkdir(parents=True, exist_ok=True)
            hooks_file = home / ".gemini/antigravity-cli/hooks.json"
            hooks_file.write_text('{"PreToolUse": []}\n', encoding="utf-8")
            dirty = helper.audit_ambient_home(home)
            self.assertFalse(dirty["clean"])
            self.assertEqual(dirty["plugin_count"], 1)
            self.assertEqual(dirty["custom_count"], 1)
            self.assertEqual(dirty["hook_count"], 1)

            prepared = helper.prepare_isolated_home(home / "iso", source_home=home)
            self.assertTrue(prepared["clean"] and prepared["audit"]["clean"])
            self.assertEqual(prepared["audit"]["plugin_count"], 0)
            self.assertEqual(prepared["audit"]["hook_count"], 0)


if __name__ == "__main__":
    unittest.main()

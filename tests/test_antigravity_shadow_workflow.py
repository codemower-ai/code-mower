from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / ".github/workflows/antigravity-shadow-audit.yml"
WRAPPER_PATH = ROOT / "tools/run_antigravity_audit_pr.sh"
_INLINE_BUILDER_IDENTITY_CONFIG = (
    "version: 1\nbuilder_identity:\n  labels:\n    builder:codex: codex\n"
    "    builder:claude: claude\n    builder:antigravity: antigravity\n"
    "  authors:\n    chatgpt-codex-connector[bot]: codex\n    claude[bot]: claude\n"
    "  branch_prefixes:\n    codex/: codex\n    claude/: claude\n    antigravity/: antigravity\n"
    "  trailers:\n    CODE_MOWER_BUILDER:codex: codex\n"
    "    CODE_MOWER_BUILDER:claude: claude\n    CODE_MOWER_BUILDER:antigravity: antigravity\n"
)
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
        cfg_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(cfg_tmp.cleanup)
        cfg_path = Path(cfg_tmp.name) / "code-mower.yml"
        cfg_path.write_text(_INLINE_BUILDER_IDENTITY_CONFIG, encoding="utf-8")
        ordinary = helper.classify_google_provenance(
            {"user": {"login": "octocat"}, "head": {"ref": "feat/normal-change"}, "labels": [{"name": "builder:codex"}]},
            config_path=cfg_path,
            commit_messages=["feat: normal\n\nCODE_MOWER_BUILDER:codex"],
        )
        self.assertEqual(ordinary, {"self_authored": False, "incomplete_provenance": False, "exclude_auto": False})

        ag_trailer = helper.classify_google_provenance(
            {"user": {"login": "octocat"}, "head": {"ref": "fix/foo"}, "labels": []},
            config_path=cfg_path,
            commit_messages=["fix: thing\n\nCODE_MOWER_BUILDER:google-gemini"],
        )
        self.assertTrue(ag_trailer["self_authored"])
        self.assertTrue(ag_trailer["exclude_auto"])

        truncated = helper.classify_google_provenance(
            {"user": {"login": "octocat"}, "head": {"ref": "feat/huge"}, "labels": []},
            config_path=cfg_path,
            range_truncated=True,
        )
        self.assertFalse(truncated["self_authored"])
        self.assertTrue(truncated["incomplete_provenance"])
        self.assertTrue(truncated["exclude_auto"])

        malformed = helper.classify_google_provenance(
            {"user": {"login": "octocat"}, "head": {"ref": "feat/bad-trailer"}, "labels": []},
            config_path=cfg_path,
            commit_messages=["fix: bad\n\nCODE_MOWER_BUILDER:bad value!"],
        )
        self.assertTrue(malformed["incomplete_provenance"])
        self.assertTrue(malformed["exclude_auto"])

    def test_provenance_loads_policy_v2_and_falls_back_to_canonical_defaults(self) -> None:
        from code_mower import config as cm_config, policy_spec

        self.assertEqual(helper._default_builder_identity(), policy_spec._canonical_builder_identity())
        self.assertEqual(helper._V2_TOP_LEVEL_KEYS, policy_spec.ALLOWED_TOP_LEVEL_KEYS)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            missing_v1 = repo / "code-mower.yml"
            policy_path = repo / ".code-mower" / "policy.yml"
            policy_path.parent.mkdir(parents=True)
            policy_path.write_text(
                "version: 2\npreset: team\nlanes: [codex, claude]\ngate_publisher: cloud_app\n",
                encoding="utf-8",
            )

            ag_pr = {
                "user": {"login": "octocat"},
                "head": {"ref": "antigravity/v3-test"},
                "labels": [{"name": "builder:antigravity"}],
            }
            codex_pr = {
                "user": {"login": "octocat"},
                "head": {"ref": "codex/v3-test"},
                "labels": [{"name": "builder:codex"}],
            }

            # Missing code-mower.yml resolves sibling .code-mower/policy.yml via cm_config.load_repo_config.
            for cfg_arg in (missing_v1, policy_path):
                with self.subTest(cfg_arg=cfg_arg.name), patch.object(
                    cm_config, "load_repo_config", wraps=cm_config.load_repo_config
                ) as load_repo:
                    ag_res = helper.classify_google_provenance(
                        ag_pr, config_path=cfg_arg, commit_messages=["feat: x\n\nCODE_MOWER_BUILDER:antigravity"]
                    )
                    self.assertEqual(ag_res, {"self_authored": True, "incomplete_provenance": False, "exclude_auto": True})
                    self.assertEqual(load_repo.call_count, 1)
                    cx_res = helper.classify_google_provenance(
                        codex_pr, config_path=cfg_arg, commit_messages=["feat: y\n\nCODE_MOWER_BUILDER:codex"]
                    )
                    self.assertEqual(cx_res, {"self_authored": False, "incomplete_provenance": False, "exclude_auto": False})

            # Explicit v1 config named policy.yml (even with nested "version: 2") stays v1.
            v1_named_policy = repo / "policy.yml"
            v1_named_policy.write_text(
                "version: 1\nmetadata:\n  version: 2\nbuilder_identity:\n  labels:\n    custom-google-label: antigravity\n",
                encoding="utf-8",
            )
            custom_v1 = helper.classify_google_provenance(
                {"user": {"login": "octocat"}, "head": {"ref": "feat/x"}, "labels": [{"name": "custom-google-label"}]},
                config_path=v1_named_policy,
            )
            self.assertEqual(custom_v1, {"self_authored": True, "incomplete_provenance": False, "exclude_auto": True})

            # Explicit v2 config with custom name and flow syntax compiles via policy_spec.
            custom_v2 = repo / "custom-v2.yml"
            custom_v2.write_text("version: 2\npreset: team\nauto_approve: {enabled: false}\n", encoding="utf-8")
            with patch.object(policy_spec, "parse_policy_spec", wraps=policy_spec.parse_policy_spec) as parse_v2:
                self.assertEqual(
                    helper.classify_google_provenance(ag_pr, config_path=custom_v2),
                    {"self_authored": True, "incomplete_provenance": False, "exclude_auto": True},
                )
                self.assertEqual(parse_v2.call_count, 1)

            # Missing explicit non-default config path or nonexistent repo root fails closed.
            for missing_explicit in (
                repo / "missing-custom.yml",
                repo / ".code-mower" / "missing.yml",
                repo / "nonexistent-repo" / "code-mower.yml",
            ):
                with self.subTest(missing_explicit=str(missing_explicit)), self.assertRaises(FileNotFoundError):
                    helper.classify_google_provenance(ag_pr, config_path=missing_explicit)

            # Checkout src/ is preferred ahead of site-packages when importing code_mower.config.
            expected_src = str(ROOT / "src")
            with patch.object(sys, "path", ["/fake/site-packages"]):
                imported = helper._import_cm_config()
                self.assertIs(imported, cm_config)
                self.assertEqual(sys.path[0], expected_src)

            # Older installed code_mower package without policy_spec degrades cleanly to None.
            old_site = Path(tmp) / "old-site"
            (old_site / "code_mower").mkdir(parents=True)
            (old_site / "code_mower" / "__init__.py").write_text("", encoding="utf-8")
            (old_site / "code_mower" / "config.py").write_text("", encoding="utf-8")
            saved_cm = {k: sys.modules.pop(k) for k in list(sys.modules) if k == "code_mower" or k.startswith("code_mower.")}
            try:
                helper.importlib.invalidate_caches()
                with patch.object(helper, "TOOLS_DIR", repo / "standalone-tools"), patch.object(
                    sys, "path", [str(old_site)]
                ):
                    self.assertIsNone(helper._import_cm_config())
            finally:
                for k in [k for k in list(sys.modules) if k == "code_mower" or k.startswith("code_mower.")]:
                    sys.modules.pop(k, None)
                sys.modules.update(saved_cm)

            # Non-missing ImportError from checkout package is not masked as stdlib fallback.
            with patch.object(
                helper.importlib, "import_module", side_effect=ImportError("broken checkout import")
            ), self.assertRaisesRegex(ImportError, "broken checkout import"):
                helper._import_cm_config()

            # Malformed non-mapping or unsupported/null-version config documents fail closed.
            non_mapping = repo / "non-mapping.yml"
            non_mapping.write_text("- not-a-mapping\n", encoding="utf-8")
            with self.assertRaisesRegex(cm_config.ConfigError, "must be a mapping"):
                helper.classify_google_provenance(ag_pr, config_path=non_mapping)
            for bad_ver in ("version: 3\n", "version: true\n", "version: null\n", "version: ~\n", "version:\n"):
                bad_cfg = repo / "bad-version.yml"
                bad_cfg.write_text(bad_ver, encoding="utf-8")
                with self.subTest(bad_ver=bad_ver), self.assertRaisesRegex(
                    cm_config.ConfigError, "unsupported config version"
                ):
                    helper.classify_google_provenance(ag_pr, config_path=bad_cfg)

            # Pure-stdlib runtime supports minimal v2 policy subset and fails closed on advanced/invalid inputs.
            with patch.object(helper, "_import_cm_config", return_value=None):
                min_v2 = repo / "minimal-v2.yml"
                min_v2.write_text('version: 2\npreset: " Team "\ngate_publisher: cloud_app\n', encoding="utf-8")
                ident, trailers = helper._load_builder_identity(min_v2)
                self.assertEqual(dict(ident.labels).get("builder:antigravity"), "antigravity")
                self.assertEqual(trailers.get("antigravity"), "antigravity")
                for bad_stdlib, pat in (
                    ("{version: 2, preset: team}\n", "flow-style YAML requires"),
                    ("version: 2\nauto_approve: {enabled: false}\n", "flow-style YAML requires"),
                    ("version: 2\nunknown_knob: true\n", "unknown policy spec key"),
                    ("version: 2\npreset: bogus\n", "invalid policy preset"),
                    ("version: 2\npreset: true\n", "invalid policy preset"),
                    ("version: 2\ngate_publisher: actions\n", "invalid gate_publisher"),
                    ("version: 2\nlanes: [codex, claude]\n", "PyYAML / code_mower.policy_spec required"),
                    ("version: 2\nblocking:\n  p2_round_limit: 6\n", "PyYAML / code_mower.policy_spec required"),
                    ("version: 2\n" + ("# " + "x" * 1000 + "\n") * 150, "exceeds 131072B limit"),
                    ('"version": 2\npreset: team\n', "quoted version key requires"),
                    ("version: 1\nbuilder_identity: {labels: {a: antigravity}}\n", "flow-style YAML requires"),
                    ("version: 1\nbuilder_identity: null\n", "builder_identity must be a mapping"),
                    ("version: 1\nbuilder_identity:\n  labels: null\n", "builder_identity.labels must be a mapping"),
                ):
                    bad_p = repo / "bad-stdlib.yml"
                    bad_p.write_text(bad_stdlib, encoding="utf-8")
                    with self.subTest(bad_stdlib=bad_stdlib), self.assertRaisesRegex(helper.yaml_subset.ConfigError, pat):
                        helper.classify_google_provenance(ag_pr, config_path=bad_p)

            # Invalid .code-mower/policy.yml fails closed instead of silently falling back.
            policy_path.write_text("version: 2\nunknown_knob: true\n", encoding="utf-8")
            with self.assertRaises(policy_spec.PolicySpecError):
                helper.classify_google_provenance(ag_pr, config_path=missing_v1)

            # Missing both code-mower.yml and .code-mower/policy.yml falls back to canonical identity.
            policy_path.unlink()
            ident, trailers = helper._load_builder_identity(missing_v1)
            self.assertEqual(dict(ident.labels).get("builder:antigravity"), "antigravity")
            self.assertEqual(trailers.get("antigravity"), "antigravity")
            fallback_ag = helper.classify_google_provenance(
                ag_pr, config_path=missing_v1, commit_messages=["feat: z\n\nCODE_MOWER_BUILDER:antigravity"]
            )
            self.assertEqual(fallback_ag, {"self_authored": True, "incomplete_provenance": False, "exclude_auto": True})
            fallback_cx = helper.classify_google_provenance(
                codex_pr, config_path=missing_v1, commit_messages=["feat: z\n\nCODE_MOWER_BUILDER:codex"]
            )
            self.assertEqual(fallback_cx, {"self_authored": False, "incomplete_provenance": False, "exclude_auto": False})

            # Symlinked .code-mower directory or policy.yml fails closed during discovery.
            outside = Path(tmp) / "outside-policy"
            outside.mkdir()
            (outside / "policy.yml").write_text("version: 2\npreset: team\n", encoding="utf-8")
            policy_path.symlink_to(outside / "policy.yml")
            with self.assertRaises(cm_config.ConfigError):
                helper.classify_google_provenance(ag_pr, config_path=missing_v1)
            policy_path.unlink()
            policy_path.parent.rmdir()
            policy_path.parent.symlink_to(outside)
            with self.assertRaises(cm_config.ConfigError):
                helper.classify_google_provenance(ag_pr, config_path=missing_v1)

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

    def _telemetry(
        self, *, payload: dict | None = None, stderr: str | None = None,
        audit_exit: int = 1, elapsed_seconds: float = 2.48, timeout_seconds: int = 360,
        status_override: str = "",
    ) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            raw_path = Path(tmp) / "raw.json"
            err_path = Path(tmp) / "stderr.log"
            if payload is not None:
                raw_path.write_text(json.dumps(payload), encoding="utf-8")
            if stderr is not None:
                err_path.write_text(stderr, encoding="utf-8")
            return helper.build_telemetry_record(
                repo="owner/repo", pr_number=1347, base_sha="a" * 40, base_ref="main", head_sha="b" * 40,
                self_authored=False, status_override=status_override, skip_reason="", audit_exit=audit_exit,
                elapsed_seconds=elapsed_seconds, timeout_seconds=timeout_seconds, agy_version="", model="",
                ambient_plugin_count=0, ambient_mcp_count=0,
                raw_result_path=raw_path if payload is not None else None,
                raw_stderr_path=err_path if stderr is not None else None,
            )

    def test_fast_auth_failures_ignore_timeout_hints_and_keep_errors_private(self) -> None:
        diagnostic = "private diagnostic: authentication required (request timed out after 1s)"
        for source, stderr, fields in (
            ("file", diagnostic, {}),
            ("stderr", None, {"stderr": diagnostic}),
            ("error", None, {"error": "private diagnostic: AuThEnTiCaTiOn FaIlEd"}),
            ("raw error", None, {"raw_output": {"error": diagnostic}}),
            ("raw message", None, {"raw_output": {"message": diagnostic}}),
        ):
            with self.subTest(source=source):
                payload = {
                    "raw_output": {"finished_reason": "timeout"},
                    "verdict": {
                        "verdict": "blocked", "result_category": "code_review",
                        "findings": [{"severity": "P1"}],
                    },
                    **fields,
                }
                rec = self._telemetry(payload=payload, stderr=stderr)
                self.assertEqual(rec["status"], "auth_error")
                self.assertIsNone(rec["verdict"])
                self.assertIsNone(rec["result_category"])
                self.assertEqual(rec["findings_count"], 0)
                serialized = json.dumps(rec).lower()
                self.assertNotIn("private diagnostic", serialized)
                self.assertNotIn("authentication", serialized)

    def test_fast_errors_ignore_timeout_hints_and_review_content(self) -> None:
        payload = {
            "stderr": "request timed out",
            "raw_output": {"finished_reason": "timeout", "error": "turn timed out"},
            "verdict": {"verdict": "blocked", "summary": "authentication required"},
            "response_text": "This PR fixes authentication failed messages.",
        }
        rec = self._telemetry(payload=payload, stderr="timed out after 1s")
        self.assertEqual(rec["status"], "error")
        self.assertEqual(self._telemetry()["status"], "error")
        with patch.object(Path, "read_text", side_effect=PermissionError):
            self.assertEqual(self._telemetry(stderr="unreadable")["status"], "error")

    def test_json_response_message_requires_an_error_envelope(self) -> None:
        response = {"message": "authentication required", "usage": {"input_tokens": 42}}
        for is_error, expected in ((False, "error"), (True, "auth_error")):
            with self.subTest(is_error=is_error):
                payload = {"response_text": json.dumps({**response, "is_error": is_error})}
                rec = self._telemetry(payload=payload)
                self.assertEqual(rec["status"], expected)
                self.assertEqual(rec["input_tokens"], 42)

    def test_telemetry_exit_and_deadline_precedence(self) -> None:
        for expected, args in (
            ("timeout", {"audit_exit": 124, "stderr": "authentication required"}),
            ("timeout", {"elapsed_seconds": 360.0}),
            ("timeout", {"audit_exit": -1, "elapsed_seconds": 0.0, "status_override": "timeout"}),
            ("error", {"timeout_seconds": 0, "elapsed_seconds": 2.0}),
            ("error", {"audit_exit": -1, "stderr": "authentication required"}),
            ("error", {"audit_exit": 0, "payload": {"stderr": "authentication failed"}}),
            ("error", {"audit_exit": 0, "payload": {"verdict": {"verdict": []}}}),
            ("head_changed", {"audit_exit": 2, "stderr": "authentication failed"}),
            ("auth_error", {"elapsed_seconds": 361.0, "stderr": "authentication failed"}),
        ):
            with self.subTest(args=args):
                self.assertEqual(self._telemetry(**args)["status"], expected)

    def test_telemetry_verdict_and_override_precede_deadline(self) -> None:
        payload = {
            "verdict": {"verdict": "pass", "parse_failed": False},
            "diagnostics": {"full_diff_bytes": 123},
        }
        rec = self._telemetry(payload=payload, audit_exit=0, elapsed_seconds=360.0, status_override="  ")
        self.assertEqual(rec["status"], "ok")
        self.assertEqual(rec["verdict"], "pass")
        overridden = self._telemetry(payload=payload, audit_exit=2, status_override=" skipped ")
        self.assertEqual(overridden["status"], "skipped")
        self.assertIsNone(overridden["full_diff_bytes"])
        payload["diagnostics"]["diff_truncated"] = True
        incomplete = self._telemetry(payload=payload, audit_exit=0, elapsed_seconds=361.0)
        self.assertEqual(incomplete["status"], "incomplete")
        payload["verdict"]["parse_failed"] = True
        self.assertEqual(self._telemetry(payload=payload, audit_exit=0)["status"], "error")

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


if __name__ == "__main__":
    unittest.main()

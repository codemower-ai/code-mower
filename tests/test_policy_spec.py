from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from code_mower import audit_labeler_lib, auto_approve as cm_auto_approve, cli as code_mower_cli, config as cm_config, policy_profiles, policy_spec, preflight
from code_mower.github_app import policy_parity, pr_ops_parity
from tests.legacy_config_fixtures import write_dogfood_config


def _run_policy(argv: list[str]) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = code_mower_cli.main(["policy", *argv])
    return rc, out.getvalue(), err.getvalue()


class PolicySpecTests(unittest.TestCase):
    def test_valid_presets_render_parse_compile_and_control_knobs(self) -> None:
        cases = (
            ("solo", ["codex"], "github_actions", {"p2_round_limit": 4}, "actions", False, 600),
            ("team", ["codex", "claude", "antigravity"], "cloud_app", {"p2_round_limit": None, "protected_paths": ["billing/"], "max_diff_bytes": 250000, "max_pr_lines": 500, "max_budget_usd": "4.50"}, "cloud_app", False, 500),
            ("regulated", ["codex", "claude"], "cloud_app", {"protected_paths": ["ledger/"]}, "cloud_app", True, 600),
        )
        for preset, lanes, publisher, extra_kwargs, want_pub, want_owner, want_lines in cases:
            yml = policy_spec.render_policy_yml(preset=preset, lanes=lanes, gate_publisher=publisher, **extra_kwargs)
            self.assertLessEqual(len(yml.splitlines()), 18)
            self.assertTrue(yml.endswith("auto_approve:\n  enabled: false\n"))
            spec = policy_spec.load_policy_spec_text(yml)
            compiled = policy_spec.compile_policy_spec_to_config(spec)
            self.assertEqual((spec.version, spec.preset, list(spec.lanes), spec.gate_publisher, cm_config.validate_config(compiled)), (2, preset, lanes, publisher, []))
            self.assertEqual((compiled["merge_authority_excludes_author"], compiled["gate"]["publisher"], compiled["audit"]["p2_limit_require_owner"], compiled["audit"]["max_pr_lines"]), (True, want_pub, want_owner, want_lines))
            view = policy_profiles.build_control_knobs_view(compiled)
            self.assertEqual((view["profile"]["name"], view["reviewer_lanes"]["merge_authority"], view["reviewer_lanes"]["merge_authority_excludes_author"], view["gate"]["publisher"], view["budgets"]["max_pr_lines_advisory"]), (preset, lanes, True, want_pub, want_lines))
            self.assertIn(f"max_pr_lines={want_lines} (advisory)", policy_profiles.render_control_knobs_text(view))
            parsed_proj = policy_parity.parse_repo_policy_projection(policy_spec.export_cloud_gate_projection(spec))
            self.assertEqual((parsed_proj.policy_error, parsed_proj.gate_publisher, parsed_proj.p2_limit_require_owner, parsed_proj.p2_round_limit), (None, want_pub, want_owner, spec.p2_round_limit))
        self.assertEqual(policy_spec.parse_policy_spec({"version": 2, "preset": "solo"}).blocking_severities, ("P0", "P1"))
        self.assertEqual(policy_spec.parse_policy_spec({"version": 2, "preset": "solo", "blocking": {"severities": ["P0", "P1", "P2"]}}).blocking_severities, ("P0", "P1", "P2"))
        for preset, want_p2 in (("solo", 2), ("team", 4), ("regulated", 6)):
            omitted_spec = policy_spec.parse_policy_spec({"version": 2, "preset": preset})
            rendered_spec = policy_spec.load_policy_spec_text(policy_spec.render_policy_yml(preset))
            self.assertEqual((omitted_spec.p2_round_limit, rendered_spec.p2_round_limit), (want_p2, want_p2))
        self.assertEqual(policy_spec.parse_policy_spec({"version": 2, "preset": "solo", "blocking": {"severities": ["P0", "P1", "P2"]}}).p2_round_limit, 2)
        paths = ["null", "true", "false", "billing/", "infra/", "ledger/"]
        yml = policy_spec.render_policy_yml("team", protected_paths=paths, max_budget_usd="4.50")
        self.assertLessEqual(len(yml.splitlines()), 18)
        self.assertTrue(set(paths).issubset(policy_spec.load_policy_spec_text(yml).protected_paths))

    def _show_auto_approve(self, yml: str, expected_line: str) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / policy_spec.POLICY_SPEC_PATH
            path.parent.mkdir()
            path.write_text(yml, encoding="utf-8")
            args = ["show", "--repo-root", tmp]
            rc, text, err = _run_policy(args)
            self.assertEqual((rc, err), (0, ""))
            self.assertIn(expected_line, text.splitlines())
            self.assertLessEqual(len(text.splitlines()), 15)
            rc, out, err = _run_policy([*args, "--json"])
            self.assertEqual((rc, err), (0, ""))
            view = json.loads(out)
            aa = view["auto_approve"]
            self.assertIs(aa["protected_paths_human_mandatory"], True)
            self.assertTrue(set(view["protected_paths"]["paths"]).issubset(aa["protected_paths"]))
            return aa

    def test_auto_approve_omitted_defaults_off_with_effective_protections(self) -> None:
        yml = "version: 2\npreset: regulated\nprotected_paths: [billing/]\n"
        spec = policy_spec.load_policy_spec_text(yml)
        compiled = policy_spec.compile_policy_spec_to_config(spec)
        aa = compiled["auto_approve"]
        self.assertIs(aa["enabled"], False)
        self.assertEqual(aa["protected_paths"], compiled["audit"]["protected_paths"])
        self.assertEqual(spec.auto_approve.protected_paths, spec.protected_paths)
        shown = self._show_auto_approve(yml, "Auto-approve: OFF (default; protected paths human-mandatory)")
        self.assertIs(shown["enabled"], False)
        self.assertCountEqual(shown["protected_paths"], spec.protected_paths)

    def test_auto_approve_opt_in_compiles_round_trips_and_shows(self) -> None:
        yml = """version: 2
protected_paths: [billing/]
auto_approve:
  enabled: true
  allowed_path_prefixes: [docs/]
  protected_paths: [docs/private/]
  max_diff_bytes: 5000
  max_changed_files: 4
  min_recall: 0.95
  max_fpr: 0.02
  max_calibration_age_days: 14
  pinned_models: {codex: gpt-5.4, claude_audit: claude-sonnet-4}
  pinned_harness_version: "1.17.0"
"""
        spec = policy_spec.load_policy_spec_text(yml)
        compiled = policy_spec.compile_policy_spec_to_config(spec)
        self.assertEqual(cm_config.validate_config(compiled), [])
        aa = compiled["auto_approve"]
        self.assertIs(aa["enabled"], True)
        self.assertEqual(aa["protected_paths"], [*compiled["audit"]["protected_paths"], "docs/private/"])
        self.assertIn("billing/", aa["protected_paths"])
        self.assertEqual((aa["max_diff_bytes"], aa["max_changed_files"], aa["max_calibration_age_days"]), (5000, 4, 14))
        self.assertEqual((aa["min_recall"], aa["max_fpr"]), (0.95, 0.02))
        self.assertEqual(aa["pinned_models"], {"codex": "gpt-5.4", "claude": "claude-sonnet-4"})
        self.assertEqual(aa["pinned_harness_version"], "1.17.0")
        self.assertEqual(cm_auto_approve.parse_auto_approve_policy(aa), spec.auto_approve)
        self.assertEqual(policy_spec.parse_policy_spec(spec.to_dict()), spec)
        shown = self._show_auto_approve(yml, "Auto-approve: ON (prefixes=docs/; protected paths permanently human-mandatory)")
        self.assertIs(shown["enabled"], True)
        self.assertCountEqual(shown["protected_paths"], aa["protected_paths"])

    def test_auto_approve_rejects_invalid_mappings_and_unsafe_settings(self) -> None:
        for value in ("null", "true", "[]"):
            with self.subTest(value=value), self.assertRaisesRegex(policy_spec.PolicySpecError, "auto_approve must be a mapping"):
                policy_spec.load_policy_spec_text(f"version: 2\nauto_approve: {value}\n")
        for raw in (None, True, []):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "auto_approve must be a mapping"):
                policy_profiles.build_control_knobs_view({"auto_approve": raw})
        for setting in (
            "unknown: true", "max_diff_bytes: 0", "min_recall: 0", "require_ci_pass: false",
            "forbid_test_deletions: false", 'enabled: "true"',
        ):
            with self.subTest(setting=setting), self.assertRaises(policy_spec.PolicySpecError):
                policy_spec.load_policy_spec_text(f"version: 2\nauto_approve:\n  {setting}\n")

    def test_auto_approve_view_defaults_and_empty_prefixes(self) -> None:
        view = policy_profiles.build_control_knobs_view({})
        self.assertIs(view.pop("auto_approve")["enabled"], False)
        self.assertIn("Auto-approve: OFF (default; protected paths human-mandatory)", policy_profiles.render_control_knobs_text(view))
        view["auto_approve"] = {"enabled": True}
        self.assertIn("Auto-approve: ON (prefixes=none;", policy_profiles.render_control_knobs_text(view))

    def test_auto_approve_rejects_protected_prefixes(self) -> None:
        for prefix in ("billing/", "migrations/", "auth/", "security/", ".github/workflows/", ".code-mower/", "src/code_mower/"):
            aa = {"enabled": True, "allowed_path_prefixes": [prefix]}
            with self.subTest(prefix=prefix), self.assertRaisesRegex(policy_spec.PolicySpecError, "cannot opt in protected"):
                policy_spec.parse_policy_spec({"version": 2, "preset": "regulated", "protected_paths": ["billing/"], "auto_approve": aa})
        with self.assertRaisesRegex(ValueError, "cannot opt in protected"):
            policy_profiles.build_control_knobs_view({
                "audit": {"protected_paths": ["billing/"]},
                "auto_approve": {"enabled": True, "allowed_path_prefixes": ["billing/"]},
            })

    def test_direct_policy_spec_revalidates_auto_approve(self) -> None:
        fields = dict(
            version=2, preset="team", blocking_severities=("P0", "P1", "P2"), p2_round_limit=6,
            lanes=("codex", "claude"), gate_publisher="cloud_app", protected_paths=("billing/",),
            max_diff_bytes=180000, max_pr_lines=600,
        )
        self.assertEqual(policy_spec.PolicySpec(**fields).auto_approve.protected_paths, ("billing/",))
        conflict = cm_auto_approve.AutoApprovePolicy(enabled=True, allowed_path_prefixes=("billing/",))
        for invalid in (None, {"enabled": True}, conflict):
            with self.subTest(invalid=invalid), self.assertRaises(policy_spec.PolicySpecError):
                policy_spec.PolicySpec(**fields, auto_approve=invalid)

    def test_protected_paths_non_weakening_invariant(self) -> None:
        empty_solo = policy_spec.parse_policy_spec({"version": 2, "preset": "solo", "protected_paths": []})
        empty_team = policy_spec.parse_policy_spec({"version": 2, "preset": "team", "protected_paths": []})
        dedup = policy_spec.parse_policy_spec({"version": 2, "preset": "team", "protected_paths": ["CODEOWNERS", "billing/"]})
        reg = policy_spec.parse_policy_spec({"version": 2, "preset": "regulated", "protected_paths": []})
        self.assertEqual(empty_solo.protected_paths, cm_config.DEFAULT_PROTECTED_PATHS)
        self.assertEqual(cm_config.matched_protected_paths(["src/app.py", "tests/test_app.py", ".github/workflows/ci.yml", ".code-mower/policy.yml"], empty_solo.protected_paths), (".code-mower/policy.yml", ".github/workflows/ci.yml"))
        self.assertTrue(set(cm_config.DEFAULT_PROTECTED_PATHS).issubset(empty_team.protected_paths))
        self.assertEqual((sum(1 for p in dedup.protected_paths if p.casefold() == "codeowners"), "billing/" in dedup.protected_paths), (1, True))
        self.assertTrue(set((*cm_config.DEFAULT_PROTECTED_PATHS, *policy_spec.REGULATED_BASELINE_PROTECTED_PATHS)).issubset(reg.protected_paths))
        self.assertEqual(cm_config.matched_protected_paths(["auth/login.py", "migrations/001.sql", "security/keys.py"], reg.protected_paths), ("auth/login.py", "migrations/001.sql", "security/keys.py"))

    def test_fail_closed_invalid_keys_types_duplicates_and_weakening(self) -> None:
        bad_specs = (
            ({"preset": "team"}, "version must be 2"), ({"version": 1}, "version must be 2"), ({"version": True}, "version must be 2"), ({"version": 2.0}, "version must be 2"),
            ({"version": 2, "unknown_knob": True}, "unknown policy spec key"), ({"version": 2, "preset": "enterprise"}, "preset"), ({"version": 2, "blocking": "P0"}, "blocking must be a mapping"),
            ({"version": 2, "blocking": {"extra": 1}}, "unknown blocking key"), ({"version": 2, "preset": "solo", "blocking": {"severities": ["P0"]}}, "always include P0 and P1"),
            ({"version": 2, "preset": "team", "blocking": {"severities": ["P0", "P1"]}}, "cannot weaken preset"), ({"version": 2, "preset": "regulated", "blocking": {"severities": ["P0", "P1"]}}, "cannot weaken preset"),
            ({"version": 2, "blocking": {"p2_round_limit": 0}}, "blocking.p2_round_limit"), ({"version": 2, "blocking": {"p2_round_limit": True}}, "blocking.p2_round_limit"),
            ({"version": 2, "lanes": []}, "non-empty list"), ({"version": 2, "lanes": "codex"}, "non-empty list"), ({"version": 2, "lanes": ["codex", "gitar"]}, "merge-authority CLI reviewer lane"),
            ({"version": 2, "lanes": ["codex", "gemini"]}, "merge-authority CLI reviewer lane"), ({"version": 2, "lanes": ["codex", "codex"]}, "duplicates reviewer lane"), ({"version": 2, "preset": "team", "lanes": ["codex"]}, "independent vendor families"),
            ({"version": 2, "gate_publisher": "actions"}, "gate_publisher"), ({"version": 2, "protected_paths": "auth/"}, "protected_paths"), ({"version": 2, "protected_paths": ["../etc/passwd"]}, "protected_paths"),
            ({"version": 2, "protected_paths": ["auth/**"]}, "protected_paths"), ({"version": 2, "protected_paths": ["dir: a/"]}, "safe POSIX"), ({"version": 2, "budgets": None}, "budgets must be a mapping"),
            ({"version": 2, "budgets": {"unknown": 1}}, "unknown budgets key"), ({"version": 2, "budgets": {"max_diff_bytes": 0}}, "budgets.max_diff_bytes"), ({"version": 2, "budgets": {"max_pr_lines": True}}, "budgets.max_pr_lines"),
            ({"version": 2, "budgets": {"max_budget_usd": ""}}, "budgets.max_budget_usd"), ({"version": 2, "budgets": {"max_budget_usd": "-2.00"}}, "budgets.max_budget_usd"),
            ({"version": 2, "budgets": {"max_budget_usd": "1.005"}}, "at most 2 decimal places"), ({"version": 2, "budgets": {"max_budget_usd": "1e50"}}, "at most 2 decimal places"),
        )
        for raw, pattern in bad_specs:
            with self.subTest(raw=raw), self.assertRaisesRegex(policy_spec.PolicySpecError, pattern):
                policy_spec.parse_policy_spec(raw)
        for bad_yml, pat in (("version: 2\npreset: regulated\npreset: solo\n", "duplicate YAML key"), ("version: 2\nblocking: {p2_round_limit: 6, p2_round_limit: 2}\n", "duplicate YAML key"), ('version: 2\nprotected_paths: ["auth/]\n', "quoted scalar"), ('version: 2\npreset: "team" "solo"\n', "block mapping"), ('version: 2\npreset: "solo\\"\n', "quoted scalar"), ("version: 2\na: &x solo\npreset: *x\n", "anchors and aliases"), ("version: 2.0\npreset: team\n", "version must be 2"), ("version: 2\nbudgets:\n  max_pr_lines: 0600\n", "budgets.max_pr_lines"), ("version: 2\nblocking:\n  p2_round_limit: 1:30\n", "blocking.p2_round_limit"), ("version: 2\nblocking:\n  p2_round_limit: 0x10\n", "blocking.p2_round_limit"), ('version: 2\npreset: !!int "abc"\n', "explicit YAML tag")):
            with self.subTest(bad_yml=bad_yml), self.assertRaisesRegex(policy_spec.PolicySpecError, pat):
                policy_spec.load_policy_spec_text(bad_yml)

    def test_repo_config_resolution_size_symlink_and_backward_compat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, outside = Path(tmp) / "repo", Path(tmp) / "outside.yml"
            root.mkdir(); outside.write_text(policy_spec.render_policy_yml("solo"), encoding="utf-8")  # noqa: E702
            with self.assertRaisesRegex(cm_config.ConfigError, "no Code Mower config found"): cm_config.resolve_repo_config_path(root)  # noqa: E701
            p2 = root / ".code-mower" / "policy.yml"; p2.parent.mkdir(parents=True); p2.symlink_to(outside)  # noqa: E702
            with self.assertRaisesRegex(cm_config.ConfigError, "escapes repository root"): cm_config.resolve_repo_config_path(root)  # noqa: E701
            p2.unlink(); in_repo = root / "target.yml"; in_repo.write_text(policy_spec.render_policy_yml("solo"), encoding="utf-8"); p2.symlink_to(in_repo)  # noqa: E702
            with self.assertRaisesRegex(cm_config.ConfigError, "regular file"): cm_config.resolve_repo_config_path(root)  # noqa: E701
            p2.unlink(); in_repo.unlink(); big_alt = Path(tmp) / "custom-v2.yml"  # noqa: E702
            big_alt.write_text("version: 2\n" + ("# " + "x" * 1000 + "\n") * 150, encoding="utf-8")
            with self.assertRaisesRegex(cm_config.ConfigError, "regular file <="): cm_config.load_repo_config(root, config_path=big_alt)  # noqa: E701
            big_alt.write_text("version: 2\npreset: regulated\npreset: solo\n", encoding="utf-8")
            with self.assertRaisesRegex(policy_spec.PolicySpecError, "duplicate YAML key"): cm_config.load_repo_config(root, config_path=big_alt)  # noqa: E701
            p2.write_text(policy_spec.render_policy_yml("team", protected_paths=["billing/"]), encoding="utf-8")
            self.assertEqual((cm_config.resolve_repo_config_path(root), "billing/" in cm_config.load_repo_config(root)["audit"]["protected_paths"]), (p2, True))
            legacy = root / "code-mower.yml"; legacy.write_text("version: 1\naudit:\n  policy_profile: solo\n", encoding="utf-8")  # noqa: E702
            with self.assertRaisesRegex(cm_config.ConfigError, "ambiguous repo configuration"): cm_config.resolve_repo_config_path(root)  # noqa: E701
            self.assertEqual((cm_config.load_config(legacy)["audit"]["policy_profile"], cm_config.load_repo_config(root, config_path=legacy)["audit"]["policy_profile"], cm_config.load_repo_config(root, config_path=p2)["audit"]["policy_profile"]), ("solo", "solo", "team"))
            p2.unlink(); legacy.write_text("version: 1\nproject:\n  name: [Bob's repo]\n  tag: on\n  date: 2026-12-15\naudit:\n  policy_profile: solo\n", encoding="utf-8")  # noqa: E702
            loaded_v1 = cm_config.load_repo_config(root)
            self.assertEqual((cm_config.resolve_repo_config_path(root), loaded_v1["audit"]["policy_profile"], loaded_v1["project"]["tag"], loaded_v1["project"]["date"]), (legacy, "solo", "on", "2026-12-15"))
            for bad_v1_txt, pat in (("version: 1\naudit:\n  policy_profile: regulated\n  policy_profile: solo\n", "duplicate YAML key"), ('version: 1\naudit:\n  policy_profile: "solo\n', "quoted scalar"), ("version: true\naudit:\n  policy_profile: solo\n", "unsupported config version"), ("version: 3\naudit:\n  policy_profile: solo\n", "unsupported config version")):
                legacy.write_text(bad_v1_txt, encoding="utf-8")
                with self.assertRaisesRegex(cm_config.ConfigError, pat): cm_config.load_repo_config(root)  # noqa: E701
            for bad_ver in ("version: true\naudit:\n  policy_profile: solo\n", "version: 3\naudit:\n  policy_profile: solo\n"):
                with self.assertRaisesRegex(cm_config.ConfigError, "unsupported config version"): cm_config.read_trusted_repo_config(root, "origin/main", lambda _r, a, bv=bad_ver: (f"100644 blob 11111111 {len(bv)}\tcode-mower.yml" if a[0] == "ls-tree" else bv))  # noqa: E701
                self.assertEqual(cm_config.load_trusted_audit_policy(root, "origin/main", lambda _r, a, bv=bad_ver: (f"100644 blob 11111111 {len(bv)}\tcode-mower.yml" if a[0] == "ls-tree" else bv)), (frozenset({"P0", "P1", "P2"}), None))
            solo_yml = policy_spec.render_policy_yml("solo")
            for rel in (".code-mower/policy.yml", "code-mower.yml"):
                self.assertEqual(cm_config.load_trusted_audit_policy(root, "origin/main", lambda _r, a, rel=rel: (f"100644 blob 11111111 {len(solo_yml)}\t{rel}" if a[0] == "ls-tree" else solo_yml)), (frozenset({"P0", "P1"}), "solo"))
            with mock.patch.object(preflight, "_run_git", side_effect=[subprocess.CompletedProcess(["git"], 0, f"100644 blob 11111111 {len(solo_yml)}\t.code-mower/policy.yml\n", ""), subprocess.CompletedProcess(["git"], 0, solo_yml, "")]):
                prof, blks = preflight._load_repo_audit_policy(root, trusted_ref="origin/main")
                self.assertEqual((prof.name if prof else None, blks), ("solo", frozenset({"P0", "P1"})))

    def test_translate_existing_governance_codeowners_and_claude_approvals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"; (root / ".github").mkdir(parents=True); (root / ".claude").mkdir()  # noqa: E702
            (root / ".github" / "CODEOWNERS").write_text("# Active\n* @org/core\n/auth/** @org/secops sec@example.invalid # note\n/billing/*\t@bob\t# single-level\nunanchored/ @eve\n/unowned/\n*.sql @org/dba\n", encoding="utf-8")
            (root / "CODEOWNERS").write_text("/ignored/ @inactive\n", encoding="utf-8")
            (root / ".claude" / "approvals.yml").write_text('protected_paths:\n  - infra/terraform/\napprovers:\n  - carol\ntools:\n  - bash\nrules:\n  - path: /payments/**\n    owners:\n      - "@org/finops"\n', encoding="utf-8")
            preview = policy_spec.translate_existing_governance(root)
            self.assertEqual((preview["sources"], preview["discovered_protected_paths"], preview["merge_authority_excludes_author"], preview["discovered_approvers"], [u["pattern"] for u in preview["unmapped_patterns"]]), ([".github/CODEOWNERS", ".claude/approvals.yml"], ["auth/", "infra/terraform/", "payments/"], True, ["@org/core", "@org/secops", "sec@example.invalid", "@bob", "@eve", "@org/dba", "@carol", "@org/finops"], ["*", "/billing/*", "unanchored/", "/unowned/", "*.sql", "tools"]))
            self.assertTrue(any("author-exclusion" in n.lower() for n in preview["semantic_differences"]) and any("Ignored inactive CODEOWNERS" in n for n in preview["semantic_differences"]) and "payments/" in policy_spec.load_policy_spec_text(preview["suggested_policy_yml"]).protected_paths)
            text = policy_spec.render_translate_preview_text(preview)
            self.assertTrue("merge_authority_excludes_author=true" in text and "*.sql" in text)
            (root / ".claude" / "approvals.yml").write_text("- not-a-mapping\n", encoding="utf-8")
            self.assertRaises(policy_spec.PolicySpecError, policy_spec.translate_existing_governance, root)
            outside, sub_repo = Path(tmp) / "outside.yml", root / "subrepo"
            outside.write_text("approvers: [alice]\n", encoding="utf-8"); (sub_repo / ".claude").mkdir(parents=True); (sub_repo / ".claude" / "approvals.yml").symlink_to(outside)  # noqa: E702
            with self.assertRaisesRegex(policy_spec.PolicySpecError, "escapes repository root"): policy_spec.translate_existing_governance(sub_repo)  # noqa: E701

    def test_cli_policy_show_validate_and_preview_translate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); p2 = root / ".code-mower" / "policy.yml"; p2.parent.mkdir(parents=True)  # noqa: E702
            p2.write_text(policy_spec.render_policy_yml("regulated", protected_paths=["payments/"]), encoding="utf-8")
            (root / "CODEOWNERS").write_text("/payments/ @org/secops\n", encoding="utf-8")
            rc_show, out_show, err_show = _run_policy(["show", "--repo-root", str(root), "--json"])
            rc_proj, out_proj, err_proj = _run_policy(["show", "--repo-root", str(root), "--cloud-projection"])
            shown, proj_parsed = json.loads(out_show), policy_parity.parse_repo_policy_projection(json.loads(out_proj))
            self.assertEqual((rc_show, err_show, rc_proj, err_proj, proj_parsed.policy_error, proj_parsed.gate_publisher, proj_parsed.p2_followup_issue, shown["profile"]["name"], "payments/" in shown["protected_paths"]["paths"]), (0, "", 0, "", None, "cloud_app", "auto", "regulated", True))
            rc_val, out_val, err_val = _run_policy(["validate", "--repo-root", str(root), "--json"])
            rc_tr, out_tr, err_tr = _run_policy(["preview-translate", "--repo-root", str(root), "--json"])
            self.assertEqual((rc_val, err_val, json.loads(out_val)["ok"], json.loads(out_val)["format"], rc_tr, err_tr, json.loads(out_tr)["merge_authority_excludes_author"], "payments/" in json.loads(out_tr)["discovered_protected_paths"]), (0, "", True, "policy_v2", 0, "", True, True))
            p2.write_text("version: 2\nunknown_knob: true\n", encoding="utf-8")
            rc_bad, out_bad, _ = _run_policy(["validate", "--repo-root", str(root), "--json"])
            rc_bad_txt, _, err_bad_txt = _run_policy(["validate", "--config", str(p2)])
            dogfood_v1 = write_dogfood_config(root, filename="dogfood-v1.yml")
            rc_v1, out_v1, err_v1 = _run_policy(["validate", "--config", str(dogfood_v1), "--json"])
            bad_v1, flow_v1 = root / "bad-v1.yml", root / "flow-v1.yml"
            bad_v1.write_text("version: 1\naudit:\n  bogus: true\n", encoding="utf-8")
            flow_v1.write_text('version: 1\nproject: {name: demo, state_dir: /tmp/s}\nrepositories: [{slug: org/repo, default_branch: main}]\naudit: {protected_paths: ["billing/"], p2_followup_issue: 42}\nlanes: {codex: {type: audit, driver: local_cli, provider: codex, merge_authority: true, labels: {needs: n, done: d, blocked: b}}}\n', encoding="utf-8")
            rc_bp, _, err_bp = _run_policy(["show", "--config", str(bad_v1), "--cloud-projection"])
            rc_fp, out_fp, err_fp = _run_policy(["show", "--config", str(flow_v1), "--cloud-projection"])
            p2.write_text(policy_spec.render_policy_yml("solo"), encoding="utf-8")
            rc_sp, out_sp, _ = _run_policy(["show", "--repo-root", str(root), "--cloud-projection"])
            self.assertEqual((rc_bad, json.loads(out_bad)["ok"], rc_bad_txt, "error:" in err_bad_txt, rc_v1, err_v1, json.loads(out_v1)["ok"], json.loads(out_v1)["format"], rc_bp, "error:" in err_bp, rc_fp, err_fp, json.loads(out_fp)["protected_paths"], json.loads(out_fp)["p2_followup_issue"], rc_sp, json.loads(out_sp)["blocker_severities"], json.loads(out_sp)["policy_profile"]), (1, False, 1, True, 0, "", True, "config_v1", 1, True, 0, "", ["billing/"], 42, 0, ["P0", "P1"], "solo"))

    def test_v2_builder_identity_full_projection_and_active_pr_ops_parity(self) -> None:
        yml = """version: 2
preset: team
lanes: [codex, claude, antigravity]
gate_publisher: cloud_app
protected_paths: [billing/]
budgets:
  max_pr_lines: 480
auto_approve:
  enabled: true
  allowed_path_prefixes: [docs/]
"""
        spec = policy_spec.load_policy_spec_text(yml)
        compiled = policy_spec.compile_policy_spec_to_config(spec)
        self.assertEqual(cm_config.validate_config(compiled), [])
        bi = compiled["builder_identity"]
        expected_tokens = ("codex", "claude", "cursor", "devin", "antigravity", "gitar", "grok-bot", "grok-build", "muse")
        for tok in expected_tokens:
            self.assertIn(f"builder:{tok}", bi["labels"])
            self.assertIn(f"{tok}/", bi["branch_prefixes"])
            self.assertIn(f"CODE_MOWER_BUILDER:{tok}", bi["trailers"])
        self.assertTrue(audit_labeler_lib.lineage_identity(compiled).enabled)

        proj = policy_spec.export_cloud_gate_projection(spec)
        self.assertEqual(
            set(proj),
            {"p2_round_limit", "p2_limit_require_owner", "p2_followup_issue", "protected_paths", "decision_authorities", "owner_logins", "gate_publisher", "auto_approve", "auto_merge", "max_pr_lines", "pr_ops_config", "include_structured_findings", "policy_profile"},
        )
        parsed = policy_parity.parse_repo_policy_projection(proj)
        self.assertEqual(parsed, policy_parity.parse_repo_policy_text(yml))
        self.assertEqual((parsed.policy_error, parsed.max_pr_lines, parsed.auto_approve.enabled), (None, 480, True))
        self.assertIsNotNone(parsed.pr_ops_config)
        # Unconfigured budgets.max_pr_lines must not introduce an implicit PR size limit.
        no_limit_yml = "version: 2\npreset: team\n"
        no_limit_spec = policy_spec.load_policy_spec_text(no_limit_yml)
        no_limit_proj = policy_spec.export_cloud_gate_projection(no_limit_spec)
        self.assertNotIn("max_pr_lines", no_limit_proj)
        self.assertNotIn("max_pr_lines", policy_spec.export_cloud_gate_projection(policy_spec.parse_policy_spec(no_limit_spec.to_dict())))
        self.assertEqual(policy_parity.parse_repo_policy_projection(no_limit_proj), policy_parity.parse_repo_policy_text(no_limit_yml))
        direct = policy_spec.PolicySpec(2, "team", ("P0", "P1", "P2"), 6, ("codex", "claude"), "cloud_app", cm_config.DEFAULT_PROTECTED_PATHS, 180000, 300)
        self.assertEqual((direct.to_dict()["budgets"]["max_pr_lines"], policy_spec.export_cloud_gate_projection(direct)["max_pr_lines"]), (300, 300))

        # active_pr_ops detects builder from commit trailer and label, and excludes author's own lane.
        sha = "a" * 40
        trailer_plan = pr_ops_parity.plan_pr_ops(
            repo="acme/widget", pr_number=7, event_action="opened", head_sha=sha, head_ref="feat/demo",
            base_ref="main", pr_author="dev-human", current_labels=(),
            commit_messages=("feat: v2 parity\n\nCODE_MOWER_BUILDER:antigravity",), cfg=parsed.pr_ops_config,
        )
        self.assertEqual((trailer_plan.status, trailer_plan.current_writer, trailer_plan.labels_to_add), ("ok", "antigravity", ("builder:antigravity", "needs-codex-audit", "needs-claude-audit")))
        label_plan = pr_ops_parity.plan_pr_ops(
            repo="acme/widget", pr_number=8, event_action="opened", head_sha=sha, head_ref="feat/demo2",
            base_ref="main", pr_author="dev-human", current_labels=("builder:codex",),
            commit_messages=(), cfg=parsed.pr_ops_config,
        )
        self.assertEqual((label_plan.status, label_plan.current_writer, label_plan.labels_to_add), ("ok", "codex", ("needs-claude-audit", "needs-antigravity-audit")))

    def test_auto_merge_defaults_round_trip_and_fail_closed_validation(self) -> None:
        omitted = policy_spec.load_policy_spec_text("version: 2\npreset: team\n")
        self.assertEqual(omitted.auto_merge, policy_spec.AutoMergePolicy(enabled=False, method="squash", require_label=None, delete_branch=True))
        yml = """version: 2
preset: team
auto_merge:
  enabled: true
  method: squash
  require_label: "code-mower:auto-merge"
  delete_branch: false
"""
        spec = policy_spec.load_policy_spec_text(yml)
        want = policy_spec.AutoMergePolicy(enabled=True, method="squash", require_label="code-mower:auto-merge", delete_branch=False)
        self.assertEqual(spec.auto_merge, want)
        self.assertEqual(policy_spec.parse_policy_spec(spec.to_dict()), spec)
        self.assertEqual(cm_config.validate_config(policy_spec.compile_policy_spec_to_config(spec)), [])
        for proj in (policy_spec.export_cloud_gate_projection(spec), policy_parity.export_repo_policy_projection(yml)):
            parsed = policy_parity.parse_repo_policy_projection(proj)
            self.assertEqual((parsed.policy_error, parsed.auto_merge), (None, want))
        self.assertEqual(policy_parity.parse_repo_policy_text(yml).auto_merge, want)

        for value in ("null", "true", "[]"):
            with self.subTest(value=value), self.assertRaisesRegex(policy_spec.PolicySpecError, "auto_merge must be a mapping"):
                policy_spec.load_policy_spec_text(f"version: 2\nauto_merge: {value}\n")
        for setting in (
            "unknown: true",
            "allow_protected_paths: true",
            'enabled: "true"',
            "enabled: null",
            "method: merge",
            "method: rebase",
            "method: SQUASH",
            'delete_branch: "false"',
            "delete_branch: null",
            'require_label: ""',
            'require_label: "   "',
            'require_label: " lead"',
            'require_label: "bad\\nlabel"',
            'require_label: "bad\\tlabel"',
            f'require_label: "{"a" * 51}"',
        ):
            with self.subTest(setting=setting), self.assertRaises(policy_spec.PolicySpecError):
                policy_spec.load_policy_spec_text(f"version: 2\nauto_merge:\n  {setting}\n")
        for raw_bad in (
            {"enabled": 1},
            {"delete_branch": 0},
            {"require_label": 123},
            {"require_label": True},
            {"require_label": "bad\x00label"},
        ):
            with self.subTest(raw_bad=raw_bad), self.assertRaises(policy_spec.PolicySpecError):
                policy_spec.parse_auto_merge_policy(raw_bad)
        fields = dict(
            version=2, preset="team", blocking_severities=("P0", "P1", "P2"), p2_round_limit=6,
            lanes=("codex", "claude"), gate_publisher="cloud_app", protected_paths=cm_config.DEFAULT_PROTECTED_PATHS,
            max_diff_bytes=180000, max_pr_lines=600,
        )
        for invalid in (None, {"enabled": True}):
            with self.subTest(invalid=invalid), self.assertRaises(policy_spec.PolicySpecError):
                policy_spec.PolicySpec(**fields, auto_merge=invalid)  # type: ignore[arg-type]

    def test_publication_defaults_compile_round_trip_and_fail_closed_validation(self) -> None:
        for preset, want in (("solo", True), ("team", True), ("regulated", False)):
            omitted, ovr = policy_spec.load_policy_spec_text(f"version: 2\npreset: {preset}\n"), policy_spec.load_policy_spec_text(f"version: 2\npreset: {preset}\npublication:\n  include_structured_findings: {'false' if want else 'true'}\n")
            self.assertEqual((omitted.publication.include_structured_findings, policy_spec.compile_policy_spec_to_config(omitted)["publication"]["include_structured_findings"], ovr.publication.include_structured_findings, policy_spec.compile_policy_spec_to_config(ovr)["publication"]["include_structured_findings"]), (want, want, not want, not want))
        self.assertEqual(policy_spec.parse_publication_policy(None), policy_spec.PublicationPolicy(include_structured_findings=False))
        yml = "version: 2\npreset: team\npublication:\n  include_structured_findings: true\n"
        spec = policy_spec.load_policy_spec_text(yml)
        compiled = policy_spec.compile_policy_spec_to_config(spec)
        self.assertEqual(spec.publication, policy_spec.PublicationPolicy(include_structured_findings=True))
        self.assertIs(compiled["publication"]["include_structured_findings"], True)
        self.assertEqual(policy_spec.parse_policy_spec(spec.to_dict()), spec)
        self.assertEqual(cm_config.validate_config(compiled), [])
        proj = policy_spec.export_cloud_gate_projection(spec)
        self.assertNotIn("publication", proj)
        self.assertEqual(policy_parity.parse_repo_policy_projection(proj), policy_parity.parse_repo_policy_text(yml))
        for value in ("null", "true", "[]"):
            with self.subTest(value=value), self.assertRaisesRegex(policy_spec.PolicySpecError, "publication must be a mapping"):
                policy_spec.load_policy_spec_text(f"version: 2\npublication: {value}\n")
        for setting in ("foo: true", 'include_structured_findings: "true"', "include_structured_findings: null", "include_structured_findings: 1"):
            with self.subTest(setting=setting), self.assertRaises(policy_spec.PolicySpecError):
                policy_spec.load_policy_spec_text(f"version: 2\npublication:\n  {setting}\n")
        for raw_bad in ({"foo": True}, {"include_structured_findings": "true"}, {"include_structured_findings": 1}, {"include_structured_findings": 0}):
            with self.subTest(raw_bad=raw_bad), self.assertRaises(policy_spec.PolicySpecError):
                policy_spec.parse_publication_policy(raw_bad)
        fields = dict(
            version=2, preset="team", blocking_severities=("P0", "P1", "P2"), p2_round_limit=6,
            lanes=("codex", "claude"), gate_publisher="cloud_app", protected_paths=cm_config.DEFAULT_PROTECTED_PATHS,
            max_diff_bytes=180000, max_pr_lines=600,
        )
        self.assertEqual((policy_spec.PolicySpec(**fields).publication.include_structured_findings, policy_spec.PolicySpec(**{**fields, "preset": "regulated"}).publication.include_structured_findings, policy_spec.PolicySpec(**{**fields, "gate_publisher": "github_actions"}).publication.include_structured_findings, policy_spec.load_policy_spec_text("version: 2\npreset: team\ngate_publisher: github_actions\n").publication.include_structured_findings, policy_spec.PolicySpec(**fields, publication=policy_spec.PublicationPolicy(include_structured_findings=False)).publication.include_structured_findings), (True, False, False, False, False))
        for invalid in (None, {"include_structured_findings": True}):
            with self.subTest(invalid=invalid), self.assertRaises(policy_spec.PolicySpecError):
                policy_spec.PolicySpec(**fields, publication=invalid)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()

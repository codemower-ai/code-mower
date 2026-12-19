from __future__ import annotations

import copy
import io
import json
import os
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from code_mower import cli, config, init, next_steps, participants, session


STARTER = Path(__file__).resolve().parents[1] / "src/code_mower/templates/code-mower.example.yml"


@contextmanager
def working_directory(path):
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


class ParticipantTests(unittest.TestCase):
    def setUp(self):
        self.config = config.load_config(STARTER)

    def test_product_aliases_are_stable_and_do_not_merge_distinct_products(self):
        self.assertEqual(participants.parse_participants("Claude Code,codex,Devin CLI,claude"), ("claude", "codex", "devin"))
        self.assertEqual(participants.parse_participants("Grok Bot,Cursor,Cursor Bugbot"), ("grok-bot", "cursor", "cursor-bugbot"))
        for raw in ("", "claude,", "mystery-agent", "claude,,codex"):
            with self.subTest(raw=raw), self.assertRaises(config.ConfigError):
                participants.parse_participants(raw)

    def test_selection_preserves_policy_and_the_source_config(self):
        original = copy.deepcopy(self.config)
        result = participants.config_with_participants(self.config, ("claude", "codex", "devin"))
        self.assertEqual(self.config, original)
        self.assertEqual(result["profiles"]["recommended"]["lanes"], ["claude_audit", "codex", "devin_cli"])
        self.assertFalse(result["lanes"]["devin_cli"]["merge_authority"])
        result["lanes"]["devin_cli"]["merge_authority"] = True
        result["lanes"]["devin_cli"]["informational"] = False
        updated = participants.config_with_participants(result, ("claude", "codex", "devin"))
        self.assertTrue(updated["lanes"]["devin_cli"]["merge_authority"])
        self.assertTrue(any(issue.path == "lanes.devin_cli" for issue in config.validate_config(updated)))

    def test_narrowing_selection_reports_removal_of_promoted_and_custom_reviewers(self):
        for lane_id in ("greptile", "custom_security"):
            with self.subTest(lane=lane_id):
                source = copy.deepcopy(self.config)
                source["lanes"][lane_id] = copy.deepcopy(source["lanes"]["greptile"])
                source["lanes"][lane_id]["merge_authority"] = True
                source["lanes"][lane_id]["informational"] = False
                if lane_id == "custom_security":
                    source["lanes"][lane_id]["labels"] = {
                        "needs": "needs-custom-security-audit", "done": "custom-security-audit-done",
                        "blocked": "custom-security-audit-blocked",
                    }
                source["profiles"]["recommended"]["lanes"].append(lane_id)
                plan = init.render_init_plan(source, participants=("claude", "codex", "devin"))
                self.assertEqual(plan.data["participant_selection"]["review_lanes_removed"], [lane_id])
                self.assertEqual(plan.data["participant_selection"]["merge_authority_lanes_removed"], [lane_id])
                self.assertIn(f"removes merge-authority reviewer {lane_id}", plan.text)
                self.assertIn("gate requirements will no longer include it", plan.text)
                self.assertNotIn(lane_id, plan.data["profile"]["lanes"])
                saved = next(item for item in plan.data["generated_files"] if item["path"] == "code-mower.yml")["config_data"]
                self.assertTrue(saved["lanes"][lane_id]["merge_authority"])
                self.assertIn(lane_id, source["profiles"]["recommended"]["lanes"])

    def test_picker_addition_keeps_an_existing_promoted_reviewer_selected(self):
        source = participants.config_with_participants(self.config, ("claude", "codex"))
        source["profiles"]["recommended"]["lanes"].append("greptile")
        source["lanes"]["greptile"]["merge_authority"] = True
        source["lanes"]["greptile"]["informational"] = False
        initial = participants.picker_initial_participants(source, profile="recommended")
        self.assertIn("greptile", initial)
        with mock.patch("sys.stdin.isatty", return_value=True), mock.patch("builtins.input", side_effect=["3", ""]), redirect_stderr(io.StringIO()):
            selected = participants.pick_participants(initial)
        plan = init.render_init_plan(source, participants=selected)
        self.assertIn("devin_cli", plan.data["profile"]["lanes"])
        self.assertIn("greptile", plan.data["profile"]["lanes"])
        self.assertEqual(plan.data["participant_selection"]["review_lanes_removed"], [])

    def test_cursor_selection_does_not_enable_bugbot_or_a_review_gate(self):
        result = participants.config_with_participants(self.config, ("claude", "codex", "cursor", "grok-bot"))
        self.assertEqual(result["profiles"]["recommended"]["lanes"], ["claude_audit", "codex"])
        self.assertEqual(participants.configured_participants(result), ("claude", "codex", "cursor", "grok-bot"))

    def test_builder_only_selection_does_not_invent_a_reviewer(self):
        result = participants.config_with_participants(self.config, ("cursor", "grok-bot"))
        plan = next_steps.build_next_steps({"profiles": result["profiles"], "provider_templates": result["lanes"]})
        self.assertEqual(plan["lanes"], [])
        self.assertEqual(plan["steps"][3]["id"], "choose-reviewers")
        self.assertNotIn("needs-codex-audit", json.dumps(plan))

    def test_review_services_do_not_gain_build_or_orchestration_roles(self):
        plan = session.build_session(repo="team/project", host="codex", selected=("gitar",), config={})
        member = plan["participants"][0]
        self.assertIsNone(member["builder"])
        self.assertFalse(member["can_coordinate"])
        self.assertFalse(member["reviewer"]["merge_authority"])

    def test_generated_config_round_trips_selection_and_devin_workflow(self):
        plan = init.render_init_plan(
            self.config, config_path=str(STARTER), package_mode=True,
            participants=("claude", "codex", "devin"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "generated"
            init.apply_init_plan(plan, output)
            saved = config.load_config(output / "code-mower.yml")
            self.assertEqual(config.validate_config(saved), [])
            self.assertEqual(participants.configured_participants(saved), ("claude", "codex", "devin"))
            self.assertEqual(saved["profiles"]["recommended"]["lanes"], ["claude_audit", "codex", "devin_cli"])
            rerender = init.render_init_plan(saved, config_path=str(output / "code-mower.yml"), package_mode=True)
            self.assertEqual(rerender.data["labels"], plan.data["labels"])
            self.assertIn("devin_cli", (output / ".github/workflows/local-cli-audit.yml").read_text())
            self.assertNotIn("gitar", " ".join(plan.data["labels"]))

    def test_fresh_cli_accepts_with_without_a_config_positional_argument(self):
        with tempfile.TemporaryDirectory() as tmp, working_directory(tmp):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(cli.main(["init", "--with", "claude,codex,devin", "--json"]), 0)
            self.assertEqual(json.loads(output.getvalue())["profile"]["lanes"], ["claude_audit", "codex", "devin_cli"])
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_picker_toggles_devin_and_keeps_default_peers(self):
        with mock.patch("sys.stdin.isatty", return_value=True), mock.patch("builtins.input", side_effect=["bad", "3", ""]), redirect_stderr(io.StringIO()):
            self.assertEqual(participants.pick_participants(participants.DEFAULT_PARTICIPANTS), ("claude", "codex", "devin"))

    def test_init_cli_normalizes_selection_and_keeps_transport_through_picker(self):
        for interactive in (False, True):
            for transport in ("devin_cli", "devin_api_v3", "Devin Cloud"):
                with self.subTest(interactive=interactive, transport=transport), tempfile.TemporaryDirectory() as tmp, working_directory(tmp):
                    output = io.StringIO()
                    args = ["--with", f" Claude Code , CODEX , {transport} , claude_audit , devin ", "--json"]
                    if interactive:
                        args.append("--interactive")
                    with mock.patch.object(participants, "pick_participants", wraps=participants.pick_participants) as picker, mock.patch("sys.stdin.isatty", return_value=True), mock.patch("builtins.input", return_value=""), redirect_stderr(io.StringIO()), redirect_stdout(output):
                        self.assertEqual(init.main(args), 0)
                    if interactive:
                        picker.assert_called_once_with(("claude", "codex", "devin"))
                    else:
                        picker.assert_not_called()
                    plan = json.loads(output.getvalue())
                    saved = next(item["config_data"] for item in plan["generated_files"] if item["path"] == "code-mower.yml")
                    self.assertEqual(saved["session_defaults"]["participants"], ["claude", "codex", "devin"])
                    expected = "devin_cli" if transport == "devin_cli" else "devin_api_v3"
                    self.assertEqual(saved["session_defaults"]["transports"], {"devin": expected})
                    self.assertEqual(config.validate_config(saved), [])
                    self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_cli_rejects_invalid_selections_before_building_or_picking(self):
        for raw in ("", " ", ",claude", "claude,", "claude,,codex", "claude, ,codex", "mystery-agent", "devin_cli,devin_api_v3"):
            for command in ("session", "init", "interactive-init"):
                with self.subTest(raw=raw, command=command), tempfile.TemporaryDirectory() as tmp, working_directory(tmp):
                    error = io.StringIO()
                    with mock.patch.object(participants, "pick_participants") as picker, mock.patch.object(session, "build_session") as build, mock.patch.object(init, "render_init_plan") as render, redirect_stderr(error):
                        if command == "session":
                            rc = session.main(["start", "--repo", "owner/repo", "--host", "codex", "--with", raw, "--dry-run"])
                        else:
                            args = ["--with", raw]
                            if command == "interactive-init":
                                args.append("--interactive")
                            rc = init.main(args)
                    self.assertEqual(rc, 1)
                    self.assertIn("error:", error.getvalue())
                    picker.assert_not_called()
                    build.assert_not_called()
                    render.assert_not_called()
                    self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_picker_can_cancel_and_refuses_noninteractive_input(self):
        with mock.patch("sys.stdin.isatty", return_value=False), self.assertRaisesRegex(config.ConfigError, "--with"):
            participants.pick_participants(participants.DEFAULT_PARTICIPANTS)
        for answer in ("q", EOFError(), KeyboardInterrupt()):
            with mock.patch("sys.stdin.isatty", return_value=True), mock.patch("builtins.input", side_effect=[answer]), redirect_stderr(io.StringIO()), self.assertRaisesRegex(config.ConfigError, "cancelled"):
                participants.pick_participants(participants.DEFAULT_PARTICIPANTS)

    def test_next_steps_uses_saved_selections_and_configuration_path(self):
        plan = init.render_init_plan(self.config, config_path=str(STARTER), participants=("claude", "codex", "devin"))
        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp) / "generated"
            init.apply_init_plan(plan, output_dir)
            saved_path = str(output_dir / "code-mower.yml")
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(next_steps.main(["--config", saved_path, "--json"]), 0)
            steps = json.loads(output.getvalue())
            self.assertEqual(steps["lanes"], ["claude_audit", "codex", "devin_cli"])
            self.assertIn(saved_path, steps["steps"][0]["command"])
            self.assertIn("needs-devin-cli-audit", steps["steps"][3]["command"])
            self.assertIn(saved_path, steps["advanced_command"])
            self.assertNotIn("gitar", json.dumps(steps))


class SessionTests(unittest.TestCase):
    def test_cli_normalizes_participants_and_preserves_explicit_transport(self):
        for transport in ("devin_cli", "devin_api_v3", "Devin Cloud"):
            with self.subTest(transport=transport), tempfile.TemporaryDirectory() as tmp, working_directory(tmp):
                output = io.StringIO()
                with redirect_stdout(output):
                    rc = session.main([
                        "start", "--repo", "owner/repo", "--host", "codex", "--with",
                        f" Claude Code , CODEX , {transport} , claude_audit , devin ",
                        "--dry-run", "--json",
                    ])
                self.assertEqual(rc, 0)
                members = json.loads(output.getvalue())["participants"]
                self.assertEqual([member["id"] for member in members], ["claude", "codex", "devin"])
                expected = "devin_cli" if transport == "devin_cli" else "devin_api_v3"
                self.assertEqual(members[-1]["execution"]["transport"], expected)
                self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_optional_context_does_not_change_default_participants_or_host(self):
        for host in ('claude', 'codex'):
            plan = session.build_session(repo='owner/repo', host=host, selected=('claude', 'codex'),
                config={'context': {'schema': 'code_mower.contextPolicy.v1', 'connection': 'example-context',
                                    'policy_version': 'v1', 'required': True}})
            self.assertEqual(plan['orchestrator'], host)
            self.assertEqual([row['id'] for row in plan['participants']], ['claude', 'codex'])
            self.assertEqual(plan['context']['readiness'], 'unchecked')
            self.assertTrue(plan['context']['required'])
            self.assertEqual(plan['context']['schema'], 'code_mower.contextReadiness.v1')
            self.assertNotIn('example-context', json.dumps(plan))
            self.assertIn('session context deliver', json.dumps(plan))
        source = dict(config.load_config(STARTER))
        source['context'] = {'schema': 'code_mower.contextPolicy.v1', 'connection': 'example-context',
                             'policy_version': 'v1', 'required': True}
        generated = init.render_init_plan(source, config_path=str(STARTER), participants=('claude', 'codex'))
        gate = next(entry for entry in generated.data['generated_files'] if entry['path'] == '.github/workflows/code-mower-gate.yml')
        self.assertEqual(gate['context_required'], 'true')

    def test_each_agent_host_is_the_implicit_orchestrator(self):
        for host in ("claude", "codex", "cursor", "grok-bot", "antigravity"):
            with self.subTest(host=host):
                plan = session.build_session(repo="team/project", host=host, selected=("claude", "codex", "devin"), config={})
                self.assertEqual(plan["orchestrator"], host)
                self.assertEqual(plan["status"], "prepared")
                self.assertEqual([row["id"] for row in plan["participants"]], ["claude", "codex", "devin"])
                self.assertFalse(plan["participants"][2]["reviewer"]["merge_authority"])

    def test_explicit_orchestrator_is_a_handoff_and_review_services_cannot_coordinate(self):
        plan = session.build_session(repo="team/project", host="codex", selected=("claude", "codex"), config={}, orchestrator="claude")
        self.assertEqual(plan["status"], "handoff_required")
        self.assertEqual(plan["orchestrator"], "claude")
        with self.assertRaises(config.ConfigError):
            session.build_session(repo="team/project", host="gitar", selected=("claude", "codex"), config={})

    def test_missing_host_does_not_guess_or_write_a_session(self):
        with tempfile.TemporaryDirectory() as tmp, working_directory(tmp), mock.patch.dict(os.environ, {}, clear=True), redirect_stderr(io.StringIO()):
            self.assertEqual(session.main(["start", "--repo", "team/project"]), 1)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_saved_selection_is_reused_without_launching_providers(self):
        source = config.load_config(STARTER)
        plan = init.render_init_plan(source, config_path=str(STARTER), participants=("claude", "codex", "devin"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            init.apply_init_plan(plan, root)
            (root / ".git").mkdir()
            with working_directory(root), mock.patch("subprocess.run", side_effect=AssertionError("must not launch a provider")), mock.patch.dict(os.environ, {"CODE_MOWER_HOST": "codex"}):
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(cli.main(["session", "start", "--repo", "team/project", "--json"]), 0)
                payload = json.loads(output.getvalue())
                self.assertEqual([member["id"] for member in payload["participants"]], ["claude", "codex", "devin"])
                self.assertEqual(payload["orchestrator"], "codex")
                saved = Path(payload["session_file"])
                self.assertTrue(saved.is_file())
                shown = io.StringIO()
                with redirect_stdout(shown):
                    self.assertEqual(cli.main(["session", "show", str(saved), "--json"]), 0)
                self.assertEqual(json.loads(shown.getvalue()), payload)

    def test_dry_run_does_not_write_session_state(self):
        with tempfile.TemporaryDirectory() as tmp, working_directory(tmp), redirect_stdout(io.StringIO()):
            self.assertEqual(session.main(["start", "--repo", "team/project", "--host", "claude", "--with", "claude,codex,devin", "--dry-run"]), 0)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_antigravity_env_host_detection_and_precedence(self):
        self.assertEqual(session.detect_host_from_env({"ANTIGRAVITY_AGENT": "1"}), "antigravity")
        self.assertEqual(
            session.detect_host_from_env({"ANTIGRAVITY_AGENT": "1", "CODE_MOWER_HOST": "codex"}),
            "codex",
        )
        for falsy in ("", "0", "false", "no", "off"):
            with self.subTest(falsy=falsy):
                self.assertIsNone(session.detect_host_from_env({"ANTIGRAVITY_AGENT": falsy}))
        with tempfile.TemporaryDirectory() as tmp, working_directory(tmp), mock.patch.dict(
            os.environ, {"ANTIGRAVITY_AGENT": "1"}, clear=True,
        ):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(
                    session.main(["start", "--repo", "team/project", "--dry-run", "--json"]),
                    0,
                )
            payload = json.loads(output.getvalue())
            self.assertEqual((payload["host"], payload["orchestrator"]), ("antigravity", "antigravity"))

    def test_antigravity_builder_identity_and_participant_lane(self):
        from code_mower import builder_lineage

        self.assertEqual(participants.PARTICIPANTS["antigravity"].builder_lane, "antigravity")
        starter = config.load_config(STARTER)
        identity = starter["builder_identity"]
        self.assertEqual(identity["labels"]["builder:antigravity"], "antigravity")
        self.assertEqual(identity["branch_prefixes"]["antigravity/"], "antigravity")
        self.assertEqual(identity["trailers"]["CODE_MOWER_BUILDER:antigravity"], "antigravity")
        self.assertEqual(starter["lanes"]["antigravity_cli"]["author_lane"], "antigravity")

        configured = participants.config_with_participants(starter, ("claude", "codex", "antigravity"))
        antigravity_author = configured["lanes"]["antigravity_cli"]["author_lane"]
        self.assertEqual(antigravity_author, "antigravity")

        lineage = builder_lineage.resolve(
            builder_lineage.Chain.from_arrivals(
                builder_lineage.Target("owner/repo", 1, "antigravity/example", "a" * 40),
                (),
            ),
            builder_lineage.Identity(
                {
                    "enabled": True,
                    "labels": identity["labels"],
                    "authors": identity["authors"],
                    "branch_prefixes": identity["branch_prefixes"],
                }
            ),
            author="octocat",
            labels=("builder:antigravity",),
        )
        self.assertEqual(lineage.status, "ready")
        self.assertEqual(lineage.contributors, ("antigravity",))
        self.assertFalse(builder_lineage.admit(lineage, antigravity_author))
        self.assertTrue(builder_lineage.admit(lineage, "codex"))
        self.assertTrue(builder_lineage.admit(lineage, "claude"))

    def test_antigravity_opt_in_merge_authority_third_peer_parity_and_workflows(self):
        from code_mower import package, pr_ops
        from code_mower.doctor_checks.provider_review_hygiene import check_review_hygiene
        from code_mower.provider_registry import REFERENCE_PROVIDERS

        expected_hygiene = {
            "workflow": ".github/workflows/antigravity-cli-clear-stale.yml",
            "token_env": "GITHUB_TOKEN",
        }
        lane = REFERENCE_PROVIDERS["antigravity_cli"]
        self.assertEqual(
            (lane.merge_authority, lane.informational, lane.enabled_by_default, lane.trigger_policy, lane.trailer_lane),
            (True, False, False, "label", "antigravity_cli"),
        )
        self.assertEqual(dict(lane.review_hygiene), expected_hygiene)
        self.assertIsNone(REFERENCE_PROVIDERS["codex"].trailer_lane)
        self.assertNotIn("trailer_lane", participants.reference_review_config("codex"))
        self.assertEqual(participants.reference_review_config("claude_audit")["trailer_lane"], "claude")
        self.assertIn("merge-authority", lane.provider_config["status"])
        self.assertIn("v2.1.0", lane.provider_config["status"])

        catalog = package.load_provider_templates(STARTER.parent / "providers.yml")
        starter = config.load_config(STARTER)
        ref_cfg = participants.reference_review_config("antigravity_cli")
        self.assertEqual(config.validate_config(starter), [])
        for name, entry in (
            ("providers.yml", catalog["provider_templates"]["antigravity_cli"]),
            ("code-mower.example.yml", starter["lanes"]["antigravity_cli"]),
            ("reference_review_config", ref_cfg),
        ):
            with self.subTest(source=name):
                self.assertTrue(entry["merge_authority"])
                self.assertFalse(entry["informational"])
                self.assertFalse(entry["enabled_by_default"])
                self.assertEqual(entry["trigger_policy"], "label")
                self.assertEqual(entry["trailer_lane"], "antigravity_cli")
                self.assertEqual(entry["review_hygiene"], expected_hygiene)

        for profile in ("recommended", "public_oss", "cli_research"):
            self.assertNotIn("antigravity_cli", starter["profiles"][profile]["lanes"])
            self.assertNotIn("antigravity_cli", catalog["profiles"][profile]["lanes"])
        self.assertNotIn("antigravity_cli", starter["profiles"]["thin"]["lanes"])
        self.assertIn("antigravity_cli", starter["profiles"]["third_peer"]["lanes"])
        self.assertIn("antigravity_cli", catalog["profiles"]["third_peer"]["lanes"])

        # Minimal config without antigravity_cli in lanes still receives review_hygiene and workflows.
        minimal = copy.deepcopy(starter)
        minimal["lanes"] = {"codex": starter["lanes"]["codex"], "claude_audit": starter["lanes"]["claude_audit"]}
        minimal["profiles"] = {"recommended": starter["profiles"]["recommended"]}
        configured = participants.config_with_participants(minimal, ("claude", "codex", "antigravity"))
        self.assertEqual(config.validate_config(configured), [])
        self.assertEqual(configured["lanes"]["antigravity_cli"]["review_hygiene"], expected_hygiene)
        specs = {spec.id: spec for spec in pr_ops.extract_lane_specs(configured)}
        self.assertFalse(specs["antigravity_cli"].manual)
        self.assertEqual(specs["antigravity_cli"].dispatch_lane, "antigravity_cli")
        self.assertEqual((specs["codex"].dispatch_lane, specs["claude_audit"].dispatch_lane), ("codex", "claude"))

        from code_mower.github_app import pr_ops_parity

        omitted_tl = copy.deepcopy(configured)
        omitted_tl["lanes"]["antigravity_cli"].pop("trailer_lane", None)
        omitted_specs = pr_ops.extract_lane_specs(omitted_tl)
        omitted_by_id = {spec.id: spec for spec in omitted_specs}
        self.assertEqual(omitted_by_id["antigravity_cli"].dispatch_lane, "antigravity_cli")
        self.assertEqual(pr_ops_parity._resolve_lane_verdicts(omitted_specs, {"antigravity": "PASS"}), {"antigravity_cli": "PASS"})
        self.assertEqual(pr_ops_parity._resolve_lane_verdicts(omitted_specs, {"antigravity_cli": "BLOCKED"}), {"antigravity_cli": "BLOCKED"})
        unrelated_spec = pr_ops.LaneSpec("claude_review", "claude", "claude-review", "manual", "needs-claude-review", "claude-review-done", "claude-review-blocked", frozenset(), frozenset())
        gemini_ag_author = pr_ops.LaneSpec("gemini_cli", "antigravity", "gemini", "local_cli", "needs-gemini-cli-audit", "gemini-cli-audit-done", "gemini-cli-audit-blocked", frozenset(), frozenset())
        self.assertEqual(pr_ops_parity._resolve_lane_verdicts((unrelated_spec, gemini_ag_author), {"claude": "PASS", "antigravity": "PASS"}), {})

        plan = init.render_init_plan(minimal, config_path=str(STARTER), package_mode=True, participants=("claude", "codex", "antigravity"))
        self.assertIn("antigravity_cli", plan.data["merge_authority_lanes"])
        self.assertNotIn("antigravity_cli", plan.data["informational_lanes"])
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "generated"
            init.apply_init_plan(plan, output)
            for wf in (
                ".github/workflows/local-cli-audit.yml",
                ".github/workflows/local-audit-publication.yml",
                ".github/workflows/antigravity-cli-clear-stale.yml",
            ):
                self.assertTrue((output / wf).is_file(), wf)
            self.assertIn("tools/run_antigravity_audit_pr.sh", (output / ".github/workflows/local-cli-audit.yml").read_text("utf-8"))
            hygiene = check_review_hygiene(
                "antigravity_cli",
                configured["lanes"]["antigravity_cli"],
                repo_root=output,
                config=configured,
            )
            self.assertEqual(hygiene.status, "pass")

        brief = session.build_session(repo="team/project", host="codex", selected=("claude", "codex", "antigravity"), config={})
        antigravity_member = next(m for m in brief["participants"] if m["id"] == "antigravity")
        self.assertTrue(antigravity_member["reviewer"]["merge_authority"])
        self.assertFalse(antigravity_member["reviewer"]["informational"])
        self.assertEqual(antigravity_member["reviewer"]["eligibility"]["qualification"], "qualified")


JIRA_TRACKER_CONFIG = {
    "tracker": {
        "kind": "jira_cloud",
        "jira_cloud": {
            "site_url": "https://example.atlassian.net",
            "cloud_id": "11111111-2222-3333-4444-555555555555",
            "project_id": "10001",
            "project_key": "ABC",
        },
    },
}


class JiraTrackerSessionTests(unittest.TestCase):
    def test_jira_tracker_section_is_absent_for_github_and_unconfigured_trackers(self):
        for tracker_config in ({}, {"tracker": {"kind": "github"}}):
            with self.subTest(tracker_config=tracker_config):
                plan = session.build_session(
                    repo="team/project", host="claude", selected=("claude", "codex"),
                    config=tracker_config,
                )
                self.assertNotIn("tracker", plan)

    def test_jira_tracker_section_names_the_project_without_body_text_or_credentials(self):
        plan = session.build_session(
            repo="team/project", host="claude", selected=("claude", "codex"),
            config=JIRA_TRACKER_CONFIG,
        )
        tracker = plan["tracker"]
        self.assertEqual(tracker["kind"], "jira_cloud")
        self.assertEqual(tracker["project"], "ABC")
        self.assertEqual(tracker["mutation_commands"], ["code-mower tracker mutate", "code-mower tracker pr-sync"])
        blob = json.dumps(plan)
        for forbidden in ("11111111-2222-3333-4444-555555555555", "example.atlassian.net", "JIRA_API_TOKEN"):
            self.assertNotIn(forbidden, blob)

    def test_jira_tracker_falls_back_to_project_id_when_no_key_is_configured(self):
        config_without_key = copy.deepcopy(JIRA_TRACKER_CONFIG)
        del config_without_key["tracker"]["jira_cloud"]["project_key"]
        plan = session.build_session(
            repo="team/project", host="codex", selected=("claude", "codex"),
            config=config_without_key,
        )
        self.assertEqual(plan["tracker"]["project"], "10001")

    def test_claude_and_codex_receive_materially_identical_jira_contract_instructions(self):
        claude_plan = session.build_session(
            repo="team/project", host="claude", selected=("claude", "codex"),
            config=JIRA_TRACKER_CONFIG,
        )
        codex_plan = session.build_session(
            repo="team/project", host="codex", selected=("claude", "codex"),
            config=JIRA_TRACKER_CONFIG,
        )
        self.assertEqual(claude_plan["tracker"], codex_plan["tracker"])
        instructions = claude_plan["tracker"]["instructions"]
        joined = " ".join(instructions)
        self.assertIn("authoritative for queue reads and all", joined)
        self.assertIn("Rovo MCP", joined)
        self.assertIn("tracker mutate", joined)
        self.assertIn("tracker pr-sync", joined)
        self.assertIn("implementation starts", joined)
        self.assertIn("ready_for_review", joined)

    def test_cursor_receives_identical_jira_contract_as_codex_and_claude(self):
        cursor_plan = session.build_session(
            repo="team/project", host="cursor", selected=("claude", "codex", "cursor"),
            config=JIRA_TRACKER_CONFIG,
        )
        claude_plan = session.build_session(
            repo="team/project", host="claude", selected=("claude", "codex", "cursor"),
            config=JIRA_TRACKER_CONFIG,
        )
        codex_plan = session.build_session(
            repo="team/project", host="codex", selected=("claude", "codex", "cursor"),
            config=JIRA_TRACKER_CONFIG,
        )
        self.assertEqual(cursor_plan["tracker"], claude_plan["tracker"])
        self.assertEqual(cursor_plan["tracker"], codex_plan["tracker"])
        instructions = cursor_plan["tracker"]["instructions"]
        joined = " ".join(instructions)
        self.assertIn("authoritative for queue reads and all", joined)
        self.assertIn("Rovo MCP", joined)
        self.assertIn("tracker mutate", joined)
        self.assertIn("tracker pr-sync", joined)

    def test_rendered_brief_includes_the_jira_contract_and_project(self):
        plan = session.build_session(
            repo="team/project", host="claude", selected=("claude", "codex"),
            config=JIRA_TRACKER_CONFIG,
        )
        text = session.render_session(plan)
        self.assertIn("Tracker: jira_cloud (project ABC)", text)
        self.assertIn("code-mower tracker mutate", text)

        github_plan = session.build_session(
            repo="team/project", host="claude", selected=("claude", "codex"),
            config={},
        )
        self.assertNotIn("Tracker:", session.render_session(github_plan))


if __name__ == "__main__":
    unittest.main()

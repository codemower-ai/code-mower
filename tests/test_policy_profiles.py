from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path

from code_mower import config as code_mower_config
from code_mower import policy_profiles, preflight


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _init_repo(base_dir: Path) -> Path:
    repo = base_dir / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.invalid")
    _git(repo, "config", "user.name", "Test Dev")
    (repo / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "init")
    _git(repo, "checkout", "-b", "feat/demo")
    (repo / "app.py").write_text("def greet(name='world'):\n    return f'hi {name}'\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "feat: greet by name")
    return repo


def _run_preflight_main(argv: list[str], *, runner=None) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = preflight.main(argv, runner=runner, env={})
    return rc, out.getvalue(), err.getvalue()


@dataclass(frozen=True)
class _DummyFinding:
    severity: str
    title: str


class PolicyProfilesTests(unittest.TestCase):
    def test_canonical_profiles_and_immutable_registry(self) -> None:
        self.assertEqual(tuple(policy_profiles.POLICY_PROFILES.keys()), ("solo", "team", "regulated"))
        solo = policy_profiles.POLICY_PROFILES["solo"]
        team = policy_profiles.POLICY_PROFILES["team"]
        regulated = policy_profiles.POLICY_PROFILES["regulated"]

        self.assertEqual((solo.blocking_severities, solo.advisory_severities, solo.default_fail_on), (("P0", "P1"), ("P2", "P3"), "P1"))
        self.assertEqual((solo.require_independent_peers, solo.require_audit_evidence), (1, False))
        self.assertEqual((team.blocking_severities, team.advisory_severities, team.default_fail_on), (("P0", "P1", "P2"), ("P3",), "P2"))
        self.assertEqual((team.require_independent_peers, team.require_audit_evidence), (2, False))
        self.assertEqual((regulated.blocking_severities, regulated.advisory_severities, regulated.default_fail_on), (("P0", "P1", "P2"), ("P3",), "P2"))
        self.assertEqual((regulated.require_independent_peers, regulated.require_audit_evidence), (2, True))
        self.assertEqual(
            regulated.to_dict(),
            {
                "name": "regulated", "blocking_severities": ["P0", "P1", "P2"], "advisory_severities": ["P3"],
                "default_fail_on": "P2", "require_independent_peers": 2, "require_audit_evidence": True,
                "description": regulated.description,
            },
        )
        with self.assertRaises(TypeError):
            policy_profiles.POLICY_PROFILES["custom"] = solo  # type: ignore[index]

    def test_is_blocking_severity_and_evaluate_findings(self) -> None:
        solo = policy_profiles.resolve_policy_profile("solo")
        team = policy_profiles.resolve_policy_profile("team")

        self.assertTrue(solo.is_blocking_severity("P0"))
        self.assertTrue(solo.is_blocking_severity(" p1 "))
        self.assertFalse(solo.is_blocking_severity("P2"))
        self.assertFalse(solo.is_blocking_severity("p3"))
        self.assertTrue(team.is_blocking_severity("P2"))
        self.assertFalse(team.is_blocking_severity("P3"))
        for bad_sev in ("", "P4", "CRITICAL", None, 1):
            with self.assertRaises(ValueError):
                solo.is_blocking_severity(bad_sev)  # type: ignore[arg-type]

        findings = [{"severity": "P2", "title": "edge case"}, {"severity": "P3", "title": "style nit"}]
        self.assertEqual(solo.evaluate_findings(findings), (True, ()))
        self.assertEqual(team.evaluate_findings(findings), (False, (findings[0],)))
        obj_findings = [_DummyFinding("p1", "bug"), _DummyFinding("P2", "warn")]
        self.assertEqual(solo.evaluate_findings(obj_findings), (False, (obj_findings[0],)))

        for bad_container in ("P0", b"P0", {"severity": "P0"}, None, 123):
            with self.assertRaises(TypeError):
                solo.evaluate_findings(bad_container)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            solo.evaluate_findings([{"title": "missing severity"}])
        with self.assertRaises(ValueError):
            solo.evaluate_findings([{"severity": "CRITICAL"}])
        with self.assertRaises(TypeError):
            solo.evaluate_findings([object()])

    def test_resolve_policy_profile_defaults_case_insensitivity_and_rejections(self) -> None:
        self.assertEqual(policy_profiles.resolve_policy_profile().name, "team")
        self.assertEqual(policy_profiles.resolve_policy_profile(None).name, "team")
        self.assertEqual(policy_profiles.resolve_policy_profile(None, default="SOLO").name, "solo")
        self.assertEqual(policy_profiles.resolve_policy_profile("SOLO").name, "solo")
        self.assertEqual(policy_profiles.resolve_policy_profile(" Team ").name, "team")
        self.assertEqual(policy_profiles.resolve_policy_profile("Regulated").name, "regulated")

        for bad_name in ("", "   ", "enterprise", "strict", 123, True, ["solo"]):
            with self.assertRaisesRegex(ValueError, "solo, team, regulated"):
                policy_profiles.resolve_policy_profile(bad_name)  # type: ignore[arg-type]
        with self.assertRaisesRegex(ValueError, "solo, team, regulated"):
            policy_profiles.resolve_policy_profile("solo", default="invalid")

    def test_config_validation_and_policy_profile_from_config(self) -> None:
        base_config = code_mower_config.load_config(
            Path(__file__).resolve().parents[1] / "src/code_mower/templates/code-mower.example.yml"
        )
        self.assertEqual(code_mower_config.validate_config(base_config), [])
        self.assertEqual(policy_profiles.policy_profile_from_config(base_config).name, "team")

        for valid_value, expected in (("solo", "solo"), ("TEAM", "team"), ("Regulated", "regulated")):
            cfg = {**base_config, "audit": {**base_config.get("audit", {}), "policy_profile": valid_value}}
            self.assertEqual(code_mower_config.validate_config(cfg), [])
            self.assertEqual(policy_profiles.policy_profile_from_config(cfg).name, expected)

        for invalid_value in ("enterprise", "", "   ", None, 123, True, ["solo"]):
            cfg = {**base_config, "audit": {**base_config.get("audit", {}), "policy_profile": invalid_value}}
            profile_issues = [i for i in code_mower_config.validate_config(cfg) if i.path == "audit.policy_profile"]
            self.assertEqual(len(profile_issues), 1)
            self.assertIn("solo, team, regulated", profile_issues[0].message)
            with self.assertRaises(ValueError):
                policy_profiles.policy_profile_from_config(cfg)

    def test_preflight_cli_policy_profile_and_fail_on_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp))

            def p2_runner(_req: preflight.PreflightLaneRequest) -> dict:
                return {"verdict": "blocked", "findings": [{"severity": "P2", "title": "Advisory under solo", "file": "app.py", "line": 2, "detail": "x"}]}

            def p1_runner(_req: preflight.PreflightLaneRequest) -> dict:
                return {"verdict": "blocked", "findings": [{"severity": "P1", "title": "Blocks solo and team", "file": "app.py", "line": 2, "detail": "x"}]}

            # Default preserves team / P2 blocking behavior and reports unevaluated independent_peers on 1 lane.
            rc_default, out_default, _ = _run_preflight_main(
                ["--repo-root", str(repo), "--base", "main", "--builder", "codex", "--json"], runner=p2_runner
            )
            self.assertEqual(rc_default, 1)
            default_payload = json.loads(out_default)
            self.assertEqual((default_payload["policy_profile"], default_payload["fail_on"]), ("team", "P2"))
            self.assertEqual(
                default_payload["policy_compliance"],
                {
                    "profile": "team", "severity_gating_applied": True, "peers_evaluated_locally": 1,
                    "declared_independent_peers_target": 2, "declared_audit_evidence_target": False,
                    "profile_requirements_enforced_by_ci_gate": False,
                    "unevaluated_locally": ["independent_peers"],
                },
            )

            # --policy-profile solo sets fail_on="P1": P2 passes (exit 0), P1 blocks (exit 1), unevaluated_locally=[].
            rc_solo_p2, out_solo_p2, _ = _run_preflight_main(
                ["--repo-root", str(repo), "--base", "main", "--builder", "codex", "--policy-profile", "solo", "--json"], runner=p2_runner
            )
            self.assertEqual(rc_solo_p2, 0)
            solo_payload = json.loads(out_solo_p2)
            self.assertEqual((solo_payload["policy_profile"], solo_payload["fail_on"], solo_payload["verdict"]), ("solo", "P1", "pass"))
            self.assertEqual(solo_payload["policy_compliance"]["unevaluated_locally"], [])
            self.assertIs(solo_payload["policy_compliance"]["profile_requirements_enforced_by_ci_gate"], False)
            rc_solo_p1, _, _ = _run_preflight_main(
                ["--repo-root", str(repo), "--base", "main", "--builder", "codex", "--policy-profile", "SOLO", "--json"], runner=p1_runner
            )
            self.assertEqual(rc_solo_p1, 1)

            # Explicit --fail-on p0 overrides --policy-profile team.
            rc_override, out_override, _ = _run_preflight_main(
                ["--repo-root", str(repo), "--base", "main", "--builder", "codex", "--policy-profile", "team", "--fail-on", "p0", "--json"],
                runner=p1_runner,
            )
            self.assertEqual(rc_override, 0)
            ov = json.loads(out_override)
            self.assertEqual((ov["policy_profile"], ov["fail_on"], ov["verdict"]), ("team", "P0", "pass"))

            # Regulated reports both unevaluated_locally gaps in JSON and explicit non-enforced notice in text.
            rc_reg, out_reg, _ = _run_preflight_main(
                ["--repo-root", str(repo), "--base", "main", "--builder", "codex", "--policy-profile", "regulated", "--json"],
                runner=lambda _req: {"verdict": "pass", "findings": []},
            )
            self.assertEqual(rc_reg, 0)
            self.assertEqual(
                json.loads(out_reg)["policy_compliance"],
                {
                    "profile": "regulated", "severity_gating_applied": True, "peers_evaluated_locally": 1,
                    "declared_independent_peers_target": 2, "declared_audit_evidence_target": True,
                    "profile_requirements_enforced_by_ci_gate": False,
                    "unevaluated_locally": ["independent_peers", "audit_evidence"],
                },
            )
            rc_txt, text_out, _ = _run_preflight_main(
                ["--repo-root", str(repo), "--base", "main", "--builder", "codex", "--policy-profile", "regulated"],
                runner=lambda _req: {"verdict": "pass", "findings": []},
            )
            self.assertEqual(rc_txt, 0)
            self.assertIn("Policy profile: regulated", text_out)
            self.assertIn("Note (regulated):", text_out)
            self.assertIn("independent_peers=2, audit_evidence=True", text_out)
            self.assertIn("not yet automatically enforced by the CI merge gate", text_out)
            self.assertIn("Fail-on threshold: P2", text_out)

            # Invalid --policy-profile fails closed on CLI (INVALID_ARGS) and Python API (INVALID_POLICY_PROFILE).
            rc_bad, out_bad, _ = _run_preflight_main(
                ["--repo-root", str(repo), "--base", "main", "--builder", "codex", "--policy-profile", "bogus", "--json"], runner=p2_runner
            )
            self.assertEqual(rc_bad, 2)
            self.assertEqual(json.loads(out_bad)["error_code"], "INVALID_ARGS")
            with self.assertRaises(preflight.PreflightError) as err_ctx:
                preflight.run_preflight(repo_root=repo, base_ref="main", builder="codex", policy_profile="bogus", runner=p2_runner)
            self.assertEqual(err_ctx.exception.code, "INVALID_POLICY_PROFILE")

    def test_preflight_loads_repo_code_mower_yml_policy_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp))

            def p2_runner(_req: preflight.PreflightLaneRequest) -> dict:
                return {"verdict": "blocked", "findings": [{"severity": "P2", "title": "Advisory under solo", "file": "app.py", "line": 2, "detail": "x"}]}

            _git(repo, "checkout", "main")
            (repo / "code-mower.yml").write_text("audit:\n  policy_profile: solo\n", encoding="utf-8")
            _git(repo, "add", "code-mower.yml"); _git(repo, "commit", "-m", "chore: set solo profile"); _git(repo, "checkout", "feat/demo")  # noqa: E702

            # Without --policy-profile, run_preflight() loads solo from code-mower.yml (P2 is advisory -> pass).
            rc_cfg, out_cfg, _ = _run_preflight_main(
                ["--repo-root", str(repo), "--base", "main", "--builder", "codex", "--json"], runner=p2_runner
            )
            self.assertEqual(rc_cfg, 0)
            cfg_payload = json.loads(out_cfg)
            self.assertEqual((cfg_payload["policy_profile"], cfg_payload["fail_on"], cfg_payload["verdict"]), ("solo", "P1", "pass"))
            self.assertEqual(cfg_payload["policy_compliance"]["unevaluated_locally"], [])

            # Explicit --policy-profile team overrides code-mower.yml back to P2 blocking.
            rc_cli, out_cli, _ = _run_preflight_main(
                ["--repo-root", str(repo), "--base", "main", "--builder", "codex", "--policy-profile", "team", "--json"], runner=p2_runner
            )
            self.assertEqual(rc_cli, 1)
            cli_payload = json.loads(out_cli)
            self.assertEqual((cli_payload["policy_profile"], cli_payload["fail_on"], cli_payload["verdict"]), ("team", "P2", "blocked"))

            # Invalid audit.policy_profile in code-mower.yml fails closed (exit 2, INVALID_POLICY_PROFILE).
            _git(repo, "checkout", "main")
            (repo / "code-mower.yml").write_text("audit:\n  policy_profile: invalid\n", encoding="utf-8")
            _git(repo, "add", "code-mower.yml"); _git(repo, "commit", "-m", "chore: set invalid profile"); _git(repo, "checkout", "feat/demo")  # noqa: E702
            rc_invalid, out_invalid, _ = _run_preflight_main(
                ["--repo-root", str(repo), "--base", "main", "--builder", "codex", "--json"], runner=p2_runner
            )
            self.assertEqual(rc_invalid, 2)
            self.assertEqual(json.loads(out_invalid)["error_code"], "INVALID_POLICY_PROFILE")


if __name__ == "__main__":
    unittest.main()

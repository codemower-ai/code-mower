from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import code_mower.cloud_client.events as cloud_events
import code_mower.cloud_client.operations as cloud_operations
from code_mower.cloud_client import (
    CloudBundleError,
    EVENT_SCHEMA,
    build_provider_catalog_snapshot_events,
    dogfood_upload,
    provider_catalog_snapshot_event_id,
    repo_sync_upload,
)

OK_UPLOAD = {"mode": "cloud-upload", "endpoint": "https://codemower.com/api/ingest", "status": 200, "response": {"ok": True, "accepted": 2}}


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    for cmd in (["git", "init"], ["git", "config", "user.email", "test@example.com"], ["git", "config", "user.name", "Test"]):
        subprocess.run(cmd, cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "README.md").write_text("fixture\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "--no-gpg-sign", "-m", "fixture"], cwd=repo_dir, check=True, capture_output=True)


def _fake_catalog_factory(version_box: list[str]):
    def _build(**kwargs):
        tool = {"role": "reviewer", "tool_name": "codex", "tool_version": version_box[0], "provider": "codex", "integration": "local-cli", "source": kwargs["source"]}
        dims = {"lane_id": "codex", "driver": "local_cli", "catalog_snapshot": True, "version_known": True}
        return [{
            "schema": EVENT_SCHEMA,
            "event_id": provider_catalog_snapshot_event_id(
                repo_slug=kwargs["repo_slug"], team_id=kwargs["team_id"], install_id=kwargs["install_id"],
                lane_id="codex", tool=tool, dimensions=dims, metrics={},
            ),
            "event_type": "provider_catalog_snapshot", "created_at": "2026-09-01T00:00:00+00:00",
            "repo_slug": kwargs["repo_slug"], "team_id": kwargs["team_id"], "install_id": kwargs["install_id"],
            "source": kwargs["source"], "provider": "codex", "lens": "base", "status": "observed",
            "tool": tool, "metrics": {}, "dimensions": dims,
        }]
    return _build


def _rewrite_emitted_at(state_path: Path, delta: dt.timedelta) -> None:
    state = json.loads(state_path.read_text(encoding="utf-8"))
    stamp = (dt.datetime.now(dt.UTC) + delta).isoformat()
    for entry in state["entries"].values():
        entry["emitted_at"] = stamp
    state_path.write_text(json.dumps(state), encoding="utf-8")


class TestProviderCatalogSnapshotDedup(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("CODE_MOWER_") and k not in {"CI", "GITHUB_ACTIONS"}}
        clean_env["XDG_STATE_HOME"] = str(self.root / "xdg-state")
        env_patch = mock.patch.dict(os.environ, clean_env, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def _dogfood(self, repo_dir: Path, state_path: Path, **overrides) -> dict[str, object]:
        kwargs = {
            "repo_path": repo_dir, "output_dir": repo_dir / ".code-mower/bundle", "reports": [], "events": [],
            "spend_path": None, "repo_slug": "owner/repo", "team_id": "team-1", "install_id": "inst-1",
            "source": "local", "endpoint": "https://codemower.com/api/ingest",
            "token_env": "CODE_MOWER_TEST_CATALOG_TOKEN", "token_dir": self.root / "tokens", "include_reports": False, "yes": True, "timeout": 1.0,
            "catalog_state_path": state_path, "catalog_snapshot_ttl_seconds": 86400, "force_catalog_snapshot": False,
        }
        kwargs.update(overrides)
        return dogfood_upload(**kwargs)

    def test_snapshot_event_ids_are_deterministic_and_content_addressed(self) -> None:
        with mock.patch.dict(os.environ, {"PATH": ""}, clear=False):
            with mock.patch.object(cloud_events, "utc_now", return_value="2026-09-01T00:00:00+00:00"):
                first = build_provider_catalog_snapshot_events(repo_slug="owner/repo", team_id="team-1", install_id="inst-1", source="github-actions")
            with mock.patch.object(cloud_events, "utc_now", return_value="2026-09-02T12:34:56+00:00"):
                second = build_provider_catalog_snapshot_events(repo_slug="owner/repo", team_id="team-1", install_id="inst-1", source="local-repo-sync-dogfood")
            other_repo = build_provider_catalog_snapshot_events(repo_slug="owner/other-repo", team_id="team-1", install_id="inst-1", source="github-actions")

        self.assertEqual([e["event_id"] for e in first], [e["event_id"] for e in second])
        self.assertEqual(len({e["event_id"] for e in first}), len(first))
        self.assertEqual((first[0]["created_at"], second[0]["created_at"]), ("2026-09-01T00:00:00+00:00", "2026-09-02T12:34:56+00:00"))
        self.assertNotEqual([e["event_id"] for e in first], [e["event_id"] for e in other_repo])

        base = {
            "repo_slug": "owner/repo", "team_id": "team-1", "install_id": "inst-1", "lane_id": "codex",
            "tool": {"tool_name": "codex", "tool_version": "1.0.0", "source": "local"},
            "dimensions": {"lane_id": "codex", "command_found": True}, "metrics": {},
        }
        base_id = provider_catalog_snapshot_event_id(**base)
        self.assertEqual(base_id, provider_catalog_snapshot_event_id(**{**base, "repo_slug": "Owner/Repo"}))
        self.assertEqual(base_id, provider_catalog_snapshot_event_id(**{**base, "dimensions": {**base["dimensions"], "probed_at": "2026-09-01T00:00:00Z"}}))
        self.assertEqual(base_id, provider_catalog_snapshot_event_id(**{**base, "tool": {**base["tool"], "source": "other-source"}}))
        for mutated in (
            {"lane_id": "claude"}, {"team_id": "team-2"}, {"install_id": "inst-2"},
            {"tool": {"tool_name": "codex", "tool_version": "1.1.0"}},
            {"dimensions": {"lane_id": "codex", "command_found": False}},
        ):
            self.assertNotEqual(base_id, provider_catalog_snapshot_event_id(**{**base, **mutated}))

    def test_dogfood_throttles_within_ttl_and_reemits_on_change_expiry_or_force(self) -> None:
        repo_dir, state_path = self.root / "repo", self.root / "state/provider-catalog-state.json"
        _init_git_repo(repo_dir)
        version, endpoint = ["1.0.0"], "https://user:pass@codemower.com/api/ingest?k=v"
        with (
            mock.patch.dict(os.environ, {"CODE_MOWER_TEST_CATALOG_TOKEN": "test-tok"}),
            mock.patch.object(cloud_operations, "post_upload_payload", return_value=OK_UPLOAD) as post_mock,
            mock.patch.object(cloud_operations, "build_provider_catalog_snapshot_events", side_effect=_fake_catalog_factory(version)),
        ):
            r1 = self._dogfood(repo_dir, state_path, endpoint=endpoint)
            self.assertEqual((r1["status"], r1["provider_catalog_snapshot_throttled"], r1["export"]["event_types"].get("provider_catalog_snapshot")), ("uploaded", False, 1))
            raw_state = state_path.read_text(encoding="utf-8")
            self.assertNotIn("user:pass", raw_state)
            self.assertNotIn("owner/repo", raw_state)

            r2 = self._dogfood(repo_dir, state_path, endpoint=endpoint, repo_slug="Owner/Repo", source="local-repo-sync-dogfood")
            self.assertEqual((r2["provider_catalog_snapshot_throttled"], r2["export"]["event_types"].get("provider_catalog_snapshot", 0), r2["export"]["event_types"].get("dogfood_upload")), (True, 0, 1))

            r3 = self._dogfood(repo_dir, state_path, endpoint=endpoint, force_catalog_snapshot=True)
            self.assertEqual((r3["provider_catalog_snapshot_throttled"], r3["export"]["event_types"].get("provider_catalog_snapshot")), (False, 1))

            version[0] = "2.0.0"
            r4 = self._dogfood(repo_dir, state_path, endpoint=endpoint)
            self.assertEqual((r4["provider_catalog_snapshot_throttled"], r4["export"]["event_types"].get("provider_catalog_snapshot")), (False, 1))

            _rewrite_emitted_at(state_path, dt.timedelta(hours=-25))
            r5 = self._dogfood(repo_dir, state_path, endpoint=endpoint)
            self.assertEqual((r5["provider_catalog_snapshot_throttled"], r5["export"]["event_types"].get("provider_catalog_snapshot")), (False, 1))
            self.assertEqual(post_mock.call_count, 5)

    def test_dogfood_no_cache_poisoning_isolation_and_fails_open(self) -> None:
        repo_dir, state_path = self.root / "repo", self.root / "provider-catalog-state.json"
        _init_git_repo(repo_dir)
        with (
            mock.patch.dict(os.environ, {"CODE_MOWER_TEST_CATALOG_TOKEN": "tok-a"}),
            mock.patch.object(cloud_operations, "build_provider_catalog_snapshot_events", side_effect=_fake_catalog_factory(["1.0.0"])),
        ):
            self.assertEqual((self._dogfood(repo_dir, state_path, yes=False)["status"], state_path.exists()), ("dry_run", False))
            with mock.patch.object(cloud_operations, "post_upload_payload", side_effect=CloudBundleError("boom")):
                with self.assertRaises(CloudBundleError):
                    self._dogfood(repo_dir, state_path, yes=True)
            valid_ingest = {
                "ok": True, "stored": True, "uploadId": "11111111-1111-4111-8111-111111111111",
                "createdAt": "2026-09-01T00:00:00Z", "reportCount": 0, "reportKinds": [],
                "acceptedEventCount": 2, "duplicateEventCount": 0, "eventCount": 2,
                "eventTypes": ["dogfood_upload", "provider_catalog_snapshot"],
                "aggregateRefreshStatus": "complete", "reportTextStored": False,
            }
            for rejected in (
                {**OK_UPLOAD, "status": 500},
                {**OK_UPLOAD, "status": 202},
                {**OK_UPLOAD, "status": 207},
                {**OK_UPLOAD, "status": True},
                {**OK_UPLOAD, "response": {}},
                {**OK_UPLOAD, "response": {"ok": True}},
                {**OK_UPLOAD, "response": {"ok": False, "accepted": 2}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "status": "rejected"}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "status": "degraded"}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "status": ""}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "status": None}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "status": 200}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "partial": True}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "partial": 1}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "partial": "true"}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "partialFailure": True}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "stored": False}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "stored": 0}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "mode": "configless-validation"}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "rejected": 1}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "rejected": True}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "rejected_count": 1}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "rejectedCount": 1}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "errorCount": 1}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "ERROR_COUNT": 1}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "rejected_events": ["evt-1"]}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "errors": ["partial failure"]}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "issues": ["invalid event"]}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "results": [{"ok": True}, {"ok": False}]}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "eventResults": ["ok", "failed"]}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "receipts": [{"ok": True}, {"ok": False}]}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "total": 3}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "received": 3}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": True}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 1, "duplicate": 0}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 1, "duplicate": 1}},
                {**OK_UPLOAD, "response": {"ok": True, "ingested": 1, "duplicate": 1}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "duplicate": 1}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "ingested": 1}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": "2"}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "accepted_count": True}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "ingested": None}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "duplicate": 1.5}},
                {**OK_UPLOAD, "response": {"ok": True, "duplicate": 0}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 5}},
                {**OK_UPLOAD, "status": 202, "response": {"ok": True, "stored": False, "mode": "configless-validation", "eventCount": 2}},
                {**OK_UPLOAD, "response": {**valid_ingest, "stored": False}},
                {**OK_UPLOAD, "response": {k: v for k, v in valid_ingest.items() if k != "stored"}},
                {**OK_UPLOAD, "response": {**valid_ingest, "acceptedEventCount": 1, "eventCount": 2, "duplicateEventCount": 0}},
                {**OK_UPLOAD, "response": {**valid_ingest, "acceptedEventCount": 2, "eventCount": 1, "duplicateEventCount": 0}},
                {**OK_UPLOAD, "response": {**valid_ingest, "eventTypes": []}},
                {**OK_UPLOAD, "response": {**valid_ingest, "eventTypes": ["dogfood_upload"]}},
                {**OK_UPLOAD, "response": {**valid_ingest, "eventCount": 1, "duplicateEventCount": 1}},
                {**OK_UPLOAD, "response": {**valid_ingest, "eventCount": 0, "duplicateEventCount": 2, "eventTypes": ["dogfood_upload"]}},
                {**OK_UPLOAD, "response": {**valid_ingest, "eventCount": 1, "duplicateEventCount": 1, "eventTypes": ["unrelated_event"]}},
                {**OK_UPLOAD, "response": {**valid_ingest, "uploadId": ""}},
                {**OK_UPLOAD, "response": {**valid_ingest, "createdAt": "not-a-timestamp"}},
                {**OK_UPLOAD, "response": {**valid_ingest, "aggregateRefreshStatus": "failed"}},
                {**OK_UPLOAD, "response": {**valid_ingest, "reportCount": 1, "reportKinds": ["summary"]}},
                {**OK_UPLOAD, "response": {**valid_ingest, "reportCount": 0, "reportKinds": ["summary"]}},
                {**OK_UPLOAD, "response": {k: v for k, v in {**valid_ingest, "reportKinds": ["summary"]}.items() if k != "reportCount"}},
                {**OK_UPLOAD, "response": {**valid_ingest, "reportTextStored": "yes"}},
                {**OK_UPLOAD, "response": {**valid_ingest, "reportTextStored": True}},
                {**OK_UPLOAD, "response": {k: v for k, v in {**valid_ingest, "reportTextStored": True}.items() if k not in {"reportCount", "reportKinds"}}},
                {**OK_UPLOAD, "response": {**valid_ingest, "errorCount": 1}},
                {**OK_UPLOAD, "response": {**valid_ingest, "accepted": 2}},
            ):
                with self.subTest(rejected=rejected):
                    with mock.patch.object(cloud_operations, "post_upload_payload", return_value=rejected):
                        self._dogfood(repo_dir, state_path, yes=True)
                    self.assertFalse(state_path.exists())

            # Partial-duplicate receipt claiming more inserted events of a type than sent fails closed.
            self.assertFalse(
                cloud_operations._upload_accepted(
                    {
                        **OK_UPLOAD,
                        "response": {
                            **valid_ingest,
                            "acceptedEventCount": 3,
                            "eventCount": 2,
                            "duplicateEventCount": 1,
                            "eventTypes": ["dogfood_upload"],
                        },
                    },
                    sent_event_count=3,
                    sent_event_type_counts={"dogfood_upload": 1, "provider_catalog_snapshot": 2},
                    sent_report_count=0,
                    sent_report_kinds=frozenset(),
                )
            )
            self.assertTrue(
                cloud_operations._upload_accepted(
                    {
                        **OK_UPLOAD,
                        "response": {
                            **valid_ingest,
                            "acceptedEventCount": 3,
                            "eventCount": 2,
                            "duplicateEventCount": 1,
                            "eventTypes": ["provider_catalog_snapshot"],
                        },
                    },
                    sent_event_count=3,
                    sent_event_type_counts={"dogfood_upload": 1, "provider_catalog_snapshot": 2},
                    sent_report_count=0,
                    sent_report_kinds=frozenset(),
                )
            )

            # Explicit catalog event with colliding (even whitespace-padded) deterministic ID is kept once.
            explicit = _fake_catalog_factory(["1.0.0"])(repo_slug="owner/repo", team_id="team-1", install_id="inst-1", source="explicit")[0]
            explicit["event_id"] = f" {explicit['event_id']} "
            with mock.patch.object(cloud_operations, "post_upload_payload", return_value=OK_UPLOAD) as post_mock:
                self._dogfood(repo_dir, state_path, yes=True, events=[explicit])
                sent_catalog = [e for e in post_mock.call_args.kwargs["payload"]["events"] if e["event_type"] == "provider_catalog_snapshot"]
                self.assertEqual([e["source"] for e in sent_catalog], ["explicit"])
            self.assertFalse(state_path.exists())

            # Complete unambiguous receipts (real /api/ingest and strict legacy counts) populate cache.
            for accepted in (
                {**OK_UPLOAD, "response": valid_ingest},
                {**OK_UPLOAD, "response": {**valid_ingest, "eventCount": 1, "duplicateEventCount": 1, "eventTypes": ["dogfood_upload"]}},
                {**OK_UPLOAD, "response": {**valid_ingest, "eventCount": 0, "duplicateEventCount": 2, "eventTypes": []}},
                {**OK_UPLOAD, "response": {"ok": True, "stored": 2}},
                {**OK_UPLOAD, "response": {"ok": True, "inserted": 1, "duplicate": 1}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "inserted": 1, "duplicate": 1}},
                {**OK_UPLOAD, "response": {"ok": True, "accepted": 2, "duplicate": 0, "status": "ok"}},
            ):
                with self.subTest(accepted=accepted):
                    with mock.patch.object(cloud_operations, "post_upload_payload", return_value=accepted):
                        self.assertFalse(self._dogfood(repo_dir, state_path, yes=True)["provider_catalog_snapshot_throttled"])
                        self.assertTrue(self._dogfood(repo_dir, state_path, yes=True)["provider_catalog_snapshot_throttled"])
                    state_path.unlink()

            state_path.write_text("{corrupt json", encoding="utf-8")
            with mock.patch.object(cloud_operations, "post_upload_payload", return_value=OK_UPLOAD):
                self.assertEqual(self._dogfood(repo_dir, state_path, yes=True, team_id="", install_id="")["export"]["event_types"].get("provider_catalog_snapshot"), 1)
                with mock.patch.dict(os.environ, {"CODE_MOWER_TEST_CATALOG_TOKEN": "tok-b"}):
                    self.assertFalse(self._dogfood(repo_dir, state_path, yes=True, team_id="", install_id="")["provider_catalog_snapshot_throttled"])
                self.assertEqual(self._dogfood(repo_dir, state_path, yes=False)["export"]["event_types"].get("provider_catalog_snapshot"), 1)
                _rewrite_emitted_at(state_path, dt.timedelta(hours=1))
                self.assertFalse(self._dogfood(repo_dir, state_path, yes=True, team_id="", install_id="")["provider_catalog_snapshot_throttled"])
                dir_state = self.root / "state-dir"
                dir_state.mkdir()
                self.assertEqual(self._dogfood(repo_dir, dir_state, yes=True)["status"], "uploaded")

    def test_repo_sync_throttles_per_repo_without_clobbering_entries(self) -> None:
        repo_a, repo_b, state_path = self.root / "a", self.root / "b", self.root / "provider-catalog-state.json"
        _init_git_repo(repo_a)
        _init_git_repo(repo_b)
        with (
            mock.patch.dict(os.environ, {"CODE_MOWER_TEST_CATALOG_TOKEN": "test-tok"}),
            mock.patch.object(cloud_operations, "post_upload_payload", return_value=OK_UPLOAD),
            mock.patch.object(cloud_operations, "build_provider_catalog_snapshot_events", side_effect=_fake_catalog_factory(["1.0.0"])),
        ):
            sync_kwargs = {
                "repo_specs": [f"owner/repo-a={repo_a}", f"owner/repo-b={repo_b}"],
                "output_dir": self.root / "out", "modes": ["dogfood"], "team_id": "team-1", "install_id": "inst-1",
                "source_prefix": "local-repo-sync", "limit": 5, "endpoint": "https://codemower.com/api/ingest",
                "token_env": "CODE_MOWER_TEST_CATALOG_TOKEN", "token_dir": self.root / "tokens", "include_reports": False, "include_git_ref": False,
                "yes": True, "timeout": 1.0, "catalog_state_path": state_path,
            }
            first = repo_sync_upload(**sync_kwargs)
            self.assertEqual([r["steps"][0]["export"]["event_types"].get("provider_catalog_snapshot") for r in first["repos"]], [1, 1])
            self.assertEqual(len(json.loads(state_path.read_text(encoding="utf-8"))["entries"]), 2)
            second = repo_sync_upload(**sync_kwargs)
            self.assertEqual([r["steps"][0]["provider_catalog_snapshot_throttled"] for r in second["repos"]], [True, True])
            self.assertEqual([r["steps"][0]["export"]["event_types"].get("provider_catalog_snapshot", 0) for r in second["repos"]], [0, 0])

    def test_dogfood_suppresses_provider_catalog_in_ephemeral_ci_unless_opted_in(self) -> None:
        repo_dir, state_path = self.root / "repo-ci", self.root / "ci-state.json"
        _init_git_repo(repo_dir)
        base_env = {"CODE_MOWER_TEST_CATALOG_TOKEN": "test-tok"}
        for ci_env in ({"CI": "true"}, {"CI": "1"}, {"GITHUB_ACTIONS": "true"}):
            with (
                mock.patch.dict(os.environ, {**base_env, **ci_env}),
                mock.patch.object(cloud_operations, "post_upload_payload", return_value=OK_UPLOAD),
                mock.patch.object(cloud_operations, "build_provider_catalog_snapshot_events", side_effect=AssertionError("must not probe catalog in CI")),
                self.assertLogs(cloud_operations.__name__, level="INFO") as logs,
            ):
                res = self._dogfood(repo_dir, state_path, yes=True)
            self.assertEqual((res["status"], res["provider_catalog_snapshot_throttled"], res["provider_catalog_snapshot_skip_reason"], res["export"]["event_types"].get("provider_catalog_snapshot", 0), res["export"]["event_types"].get("dogfood_upload"), state_path.exists()), ("uploaded", True, "ephemeral_ci", 0, 1, False), ci_env)
            self.assertTrue(any("ephemeral CI" in msg for msg in logs.output))

        for label, extra_env, overrides in (
            ("falsey_ci", {"CI": "false", "GITHUB_ACTIONS": "0"}, {}),
            ("env_opt_in", {"CI": "true", cloud_operations.PROVIDER_CATALOG_CI_OPT_IN_ENV: "1"}, {}),
            ("param_opt_in", {"GITHUB_ACTIONS": "true"}, {"allow_ci_provider_catalog": True}),
            ("force_opt_in", {"CI": "true"}, {"force_catalog_snapshot": True}),
        ):
            with (
                mock.patch.dict(os.environ, {**base_env, **extra_env}),
                mock.patch.object(cloud_operations, "post_upload_payload", return_value=OK_UPLOAD),
                mock.patch.object(cloud_operations, "build_provider_catalog_snapshot_events", side_effect=_fake_catalog_factory(["1.0.0"])),
            ):
                res = self._dogfood(repo_dir, self.root / f"state-{label}.json", yes=True, **overrides)
            self.assertEqual((res["status"], res["provider_catalog_snapshot_throttled"], res["provider_catalog_snapshot_skip_reason"], res["export"]["event_types"].get("provider_catalog_snapshot")), ("uploaded", False, None, 1), label)

        sync_base = {"repo_specs": [f"owner/repo={repo_dir}"], "modes": ["dogfood"], "team_id": "team-1", "install_id": "inst-1", "source_prefix": "ci-sync", "limit": 5, "endpoint": "https://codemower.com/api/ingest", "token_env": "CODE_MOWER_TEST_CATALOG_TOKEN", "token_dir": self.root / "tokens", "include_reports": False, "include_git_ref": False, "yes": True, "timeout": 1.0}
        with mock.patch.dict(os.environ, {**base_env, "CI": "true"}), mock.patch.object(cloud_operations, "post_upload_payload", return_value=OK_UPLOAD), mock.patch.object(cloud_operations, "build_provider_catalog_snapshot_events", side_effect=_fake_catalog_factory(["1.0.0"])):
            s_ci = repo_sync_upload(**sync_base, output_dir=self.root / "out-ci", catalog_state_path=self.root / "sync-ci.json")
            s_opt = repo_sync_upload(**sync_base, output_dir=self.root / "out-ci-opt", catalog_state_path=self.root / "sync-ci-opt.json", allow_ci_provider_catalog=True)
        self.assertEqual((s_ci["repos"][0]["steps"][0]["provider_catalog_snapshot_skip_reason"], s_ci["repos"][0]["steps"][0]["export"]["event_types"].get("provider_catalog_snapshot", 0), s_opt["repos"][0]["steps"][0]["provider_catalog_snapshot_skip_reason"], s_opt["repos"][0]["steps"][0]["export"]["event_types"].get("provider_catalog_snapshot")), ("ephemeral_ci", 0, None, 1))


if __name__ == "__main__":
    unittest.main()

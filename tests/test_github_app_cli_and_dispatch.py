import io
import json
import socket
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from functools import partial
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import ANY, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from code_mower.github_app import GitHubAppAuthError, RawHttpResponse, audit_dispatch as audit, cli, compute_webhook_signature, dispatcher as d

REPO, SHA = "owner/repo", "a" * 40
ENV = {cli.ENV_APP_ID: "123", cli.ENV_INSTALLATION_ID: "456", cli.ENV_APP_SLUG: "test-app",
       cli.ENV_PRIVATE_KEY: "dummy-pem", cli.ENV_REPO_ALLOWLIST: REPO}
task = partial(d.ReconciliationTask.create, repo=REPO, pr_number=7, head_sha=SHA,
               source="webhook", delivery_id="first", now=0)
RAW = dict(repo=REPO, pr_number=7, head_sha=SHA, lane="codex", verdict="pass", digest="b" * 64, summary="No issues")


class CliAndDispatchTests(unittest.TestCase):
    def test_profile_and_checks_opt_in(self):
        default = cli.build_config_from_env(env=ENV)
        self.assertEqual((default.profile.name, default.allow_checks_write), ("shadow", False))
        env = ENV | {cli.ENV_PROFILE: " active_pr_ops ", cli.ENV_ALLOW_CHECKS_WRITE: "1"}
        config = cli.build_config_from_env(env=env)
        self.assertEqual((config.profile.name, config.allow_checks_write), ("active_pr_ops", True))
        self.assertFalse(cli.build_config_from_env(env=env, allow_checks_write=False).allow_checks_write)
        for command in ("reconcile", "serve"):
            args = cli.build_parser().parse_args([command, "--profile", "active_pr_ops", "--allow-checks-write"])
            cfg = cli._build_reconciler_from_args(args, env=ENV).client.token_provider.config
            self.assertEqual((cfg.profile.name, cfg.allow_checks_write), ("active_pr_ops", True))
        for flags, source in [(["--profile", "active_pr_ops"], ENV), ([], env)]:
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(["profile-check", "--json", *flags], env=source), 0)
            self.assertEqual(json.loads(output.getvalue())["addendum"]["profile"], "active_pr_ops")

    def test_metadata_and_legacy_payload(self):
        fields = dict(lane="codex", action="edited", previous_head_sha="abc", base_ref_changed=True, label_name="Review")
        item = task(lane=" codex ", action=" edited ", previous_head_sha=" ABC ", base_ref_changed=True, label_name=" Review ")
        self.assertEqual(item, task(**fields))
        self.assertEqual(d.ReconciliationTask.from_dict(item.to_dict()), item)
        legacy = task().to_dict()
        self.assertTrue(fields.keys().isdisjoint(legacy))
        self.assertEqual(item.to_dict(), legacy | fields | {"task_id": item.task_id})
        self.assertEqual(d.ReconciliationTask.from_dict(legacy), task())
        self.assertEqual(task().task_id, "reconcile-562b6c9bc700f7276816")
        self.assertEqual(task(lane=" ").task_id, task().task_id)
        self.assertNotEqual(item.task_id, task(lane="claude").task_id)
        for key in (*fields, "extra"):
            self.assertRaises(d.TaskDispatchError, d.ReconciliationTask.from_dict, legacy | {key: 1})

    def test_http_dispatch_dedupes_canonical_lane_and_head(self):
        transport = Mock(return_value=RawHttpResponse(202, {}, b""))
        sender = d.HttpCallbackTaskDispatcher("https://example.org/tasks", transport=transport)
        dispatch = d.IdempotentAuditDispatcher(sender).dispatch
        first, retry = task(lane="OpenAI"), task(lane="codex", delivery_id="retry")
        self.assertEqual(dispatch(first), d.DispatchReceipt(True, "http_callback", first.task_id, 202))
        self.assertEqual(json.loads(transport.call_args.args[3]), first.to_dict())
        self.assertEqual(dispatch(retry), d.DispatchReceipt(False, "deduped", retry.task_id))
        self.assertTrue(dispatch(retry, force_retry=True).accepted)
        self.assertTrue(dispatch(task(lane="codex", head_sha="b" * 40)).accepted)
        self.assertEqual(transport.call_count, 3)

    def test_failed_sends_release_claim(self):
        item = task(lane="codex")
        rejected = d.DispatchReceipt(False, "queued", item.task_id)
        send = Mock(spec=lambda task: None, side_effect=[OSError(), rejected, "sent"])
        self.assertRaises(d.TaskDispatchError, d.IdempotentAuditDispatcher, None)
        self.assertRaises(d.TaskDispatchError, d.IdempotentAuditDispatcher, send, ledger=False)
        dispatch = d.IdempotentAuditDispatcher(send).dispatch
        for bad in (None, task(), task(lane="codex", pr_number=None), task(lane="codex", head_sha="bad")):
            self.assertRaises(d.TaskDispatchError, dispatch, bad)
        self.assertRaises(d.TaskDispatchError, dispatch, item, force_retry=1)
        self.assertRaises(OSError, dispatch, item)
        self.assertIs(dispatch(item), rejected)
        self.assertEqual(dispatch(item), d.DispatchReceipt(True, "audit_dispatch", item.task_id, result="sent"))

    def server(self, **options):
        rec = cli._build_reconciler_from_args(cli.build_parser().parse_args(["serve"]), env=ENV, webhook_secret="webhook")
        with patch.object(cli.ThreadingHTTPServer, "server_bind"), patch.object(cli.ThreadingHTTPServer, "server_activate"):
            return self.enterContext(cli.create_webhook_http_server(rec, port=0, **options))

    def post(self, server, payload=RAW, headers=None):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        if headers is None:
            headers = {"X-Code-Mower-Signature-256": compute_webhook_signature(body, "audit")}
        client, peer = socket.socketpair()
        with client, peer, closing(HTTPConnection("localhost")) as conn:
            client.settimeout(3)
            conn.sock = client
            conn.request("POST", "/audit-verdicts", body, headers)
            server.finish_request(peer, ("127.0.0.1", 0))
            response = conn.getresponse()
            return response.status, json.loads(response.read())

    def test_verdict_configuration(self):
        env = ENV | {cli.ENV_WEBHOOK_SIGNING_KEY: "webhook", cli.ENV_AUDIT_VERDICT_SECRET: " audit "}
        handler, ledger = Mock(), audit.IdempotentAuditDispatchLedger()
        with redirect_stderr(io.StringIO()), patch.object(cli, "create_webhook_http_server", side_effect=ValueError) as create:
            for options in ({}, dict(on_audit_verdict=handler), dict(audit_dispatch_ledger=ledger)):
                self.assertEqual(cli.main(["serve"], env=env, **options), 2)
            create.assert_not_called()
            self.assertEqual(cli.main(["serve"], env=env, on_audit_verdict=handler, audit_dispatch_ledger=ledger), 2)
            create.assert_called_once_with(ANY, host=ANY, port=ANY, poll_status=ANY, audit_verdict_secret="audit",
                                           audit_verdict_trusted_lanes=None, on_audit_verdict=handler, audit_dispatch_ledger=ledger)
            self.assertRaises(d.TaskDispatchError, create.call_args.args[0].dispatcher.dispatch, task())
        for lanes in ("codex", b"codex", {"codex"}, ["codex", "bad!"], [""], [1]):
            self.assertRaises(ValueError, cli.create_webhook_http_server, Mock(), port=0, audit_verdict_trusted_lanes=lanes)
        for key in ("audit_dispatch_ledger", "on_audit_verdict"):
            self.assertRaises(ValueError, cli.create_webhook_http_server, Mock(), port=0, **{key: False})

    def test_verdict_authentication_and_validation(self):
        with patch.dict("os.environ", {cli.ENV_AUDIT_VERDICT_SECRET: "audit"}):
            self.assertEqual(self.post(self.server(), b""), (404, {"error": "not_found"}))
        received = []
        server = self.server(audit_verdict_secret=" audit ", on_audit_verdict=received.append, audit_verdict_trusted_lanes=[" OpenAI "])
        for headers in ({}, {"X-Code-Mower-Signature-256": "sha256=" + "0" * 64}):
            self.assertEqual(self.post(server, headers=headers), (403, {"error": "invalid_signature"}))
        for length, status in (("invalid", 400), ("-1", 413), ("65537", 413)):
            self.assertEqual(self.post(server, b"", {"Content-Length": length})[0], status)
        for bad in (b"{", b"\xff", b"[]", b"NaN", RAW | dict(schema="wrong"), RAW | dict(repo="owner/other"),
                    RAW | dict(lane="claude"), RAW | dict(lane="unknown"), RAW | dict(summary="print(42)")):
            self.assertEqual(self.post(server, bad), (400, {"error": "invalid_audit_verdict"}))
        self.assertEqual(received, [])
        accepted = (202, dict(ok=True, lane="codex", verdict="pass", head_sha=SHA))
        self.assertEqual(self.post(self.server(audit_verdict_secret="audit")), accepted)
        self.assertEqual(self.post(server), accepted)
        self.assertEqual(received, [audit.AuditVerdictPayload(**RAW)])

    def test_verdict_claim_and_handler_errors(self):
        ledger = audit.IdempotentAuditDispatchLedger()
        handler = Mock(side_effect=[ValueError("private"), OSError("private")])
        server = self.server(audit_verdict_secret="audit", audit_dispatch_ledger=ledger, on_audit_verdict=handler)
        self.assertEqual(self.post(server)[0], 400)
        ledger.try_claim(audit.AuditDispatchKey(REPO, 7, SHA, "codex"))
        self.assertEqual(self.post(server), (400, {"error": "invalid_audit_verdict"}))
        self.assertEqual(self.post(server), (503, {"error": "audit_verdict_handler_failed", "retryable": True}))

    def test_worker_clone_tokens_cli_and_fail_closed_profiles(self):
        self.assertFalse(cli.build_config_from_env(env=ENV).allow_worker_clone_tokens)
        pr_ops_env = ENV | {cli.ENV_PROFILE: "active_pr_ops"}
        env_on = pr_ops_env | {cli.ENV_ALLOW_WORKER_CLONE_TOKENS: "1"}
        self.assertTrue(cli.build_config_from_env(env=env_on).allow_worker_clone_tokens)
        self.assertFalse(cli.build_config_from_env(env=env_on, allow_worker_clone_tokens=False).allow_worker_clone_tokens)
        for command in ("reconcile", "serve"):
            args = cli.build_parser().parse_args([command, "--profile", "active_pr_ops", "--allow-worker-clone-tokens"])
            cfg = cli._build_reconciler_from_args(args, env=ENV).client.token_provider.config
            self.assertEqual((cfg.profile.name, cfg.allow_worker_clone_tokens), ("active_pr_ops", True))
        for bad_prof in ("shadow", "active"):
            bad_env = ENV | {cli.ENV_PROFILE: bad_prof, cli.ENV_WEBHOOK_SIGNING_KEY: "webhook"}
            with self.assertRaisesRegex(GitHubAppAuthError, "active_pr_ops"):
                cli.build_config_from_env(env=bad_env | {cli.ENV_ALLOW_WORKER_CLONE_TOKENS: "1"})
            for argv, src in (
                (["serve"], bad_env | {cli.ENV_ALLOW_WORKER_CLONE_TOKENS: "1"}),
                (["serve", "--allow-worker-clone-tokens"], bad_env),
                (["reconcile", "--once", "--allow-worker-clone-tokens"], bad_env),
            ):
                err = io.StringIO()
                with redirect_stderr(err):
                    rc = cli.main(argv, env=src)
                self.assertEqual((rc, "active_pr_ops" in err.getvalue()), (2, True))

    def test_three_credential_serve_readyz_flags_and_legacy_env_warnings(self):
        with tempfile.TemporaryDirectory() as tmp:
            min_env = {
                cli.ENV_APP_ID: "123",
                cli.ENV_APP_SLUG: "test-app",
                cli.ENV_PRIVATE_KEY: "dummy-pem",
                cli.ENV_WEBHOOK_SIGNING_KEY: "webhook-secret",
                cli.ENV_WORKER_TOKEN: "worker-secret",
                cli.ENV_REPO_ALLOWLIST: REPO,
                cli.ENV_PROFILE: "active_pr_ops",
                cli.ENV_GATE_STATE_DB: str(Path(tmp) / "gate.db"),
                cli.ENV_ALLOW_POLICY_AUTO_READ: "1",
                cli.ENV_ALLOW_WORKER_CLONE_TOKENS: "1",
            }
            captured: dict[str, object] = {}

            def _capture_server(reconciler, **kwargs):
                captured["reconciler"] = reconciler
                captured["kwargs"] = kwargs
                raise ValueError("stop-after-wire")

            err = io.StringIO()
            with redirect_stderr(err), patch.object(cli, "create_webhook_http_server", side_effect=_capture_server):
                rc = cli.main(["serve"], env=min_env)
            rec = captured["reconciler"]
            self.assertEqual(
                (
                    rc,
                    "warning:" in err.getvalue(),
                    "policy_sync_token" in captured["kwargs"],
                    hasattr(cli, "ENV_POLICY_SYNC_TOKEN"),
                    hasattr(cli, "ENV_REPO_POLICIES_JSON"),
                    rec.client.allow_policy_auto_read,
                    rec.client.allow_private_policy_read,
                    rec.client.token_provider.config.allow_contents_read,
                    rec.client.token_provider.config.allow_worker_clone_tokens,
                    rec.client.token_provider.config.installation_id,
                ),
                (2, False, False, False, False, True, True, True, True, None),
            )

            with patch.object(cli.ThreadingHTTPServer, "server_bind"), patch.object(cli.ThreadingHTTPServer, "server_activate"):
                with cli.create_webhook_http_server(rec, port=0) as srv_on, cli.create_webhook_http_server(
                    cli._build_reconciler_from_args(cli.build_parser().parse_args(["serve"]), env=ENV, webhook_secret="webhook"),
                    port=0,
                ) as srv_off:
                    for srv, want_auto, want_clone in ((srv_on, True, True), (srv_off, False, False)):
                        c_sock, p_sock = socket.socketpair()
                        with c_sock, p_sock, closing(HTTPConnection("localhost")) as conn:
                            c_sock.settimeout(3)
                            conn.sock = c_sock
                            conn.request("GET", "/readyz")
                            srv.finish_request(p_sock, ("127.0.0.1", 0))
                            resp = conn.getresponse()
                            body = json.loads(resp.read())
                            self.assertEqual(
                                (resp.status, body["policy_auto_read_enabled"], body["worker_clone_tokens_enabled"]),
                                (200, want_auto, want_clone),
                            )

            for bad_key, bad_val in (
                ("CODE_MOWER_GITHUB_APP_REPO_POLICIES_JSON", '{"owner/repo":{"p2_round_limit":4}}'),
                ("CODE_MOWER_GITHUB_APP_REPO_POLICIES_FILE", str(Path(tmp) / "policies.json")),
            ):
                rej_err = io.StringIO()
                with redirect_stderr(rej_err), patch.object(cli, "create_webhook_http_server") as srv_mock:
                    self.assertEqual(cli.main(["serve"], env=min_env | {bad_key: bad_val}), 2)
                    srv_mock.assert_not_called()
                self.assertIn(bad_key, rej_err.getvalue())
                self.assertNotIn("p2_round_limit", rej_err.getvalue())

            from code_mower import policy_sync
            self.assertRaisesRegex(policy_sync.PolicySyncError, "REPO_POLICIES_JSON", policy_sync.apply_railway_variable, "cloud-gate", {REPO: {}})
            self.assertRaisesRegex(policy_sync.PolicySyncError, "POST /policy-sync", policy_sync.apply_cloud_gate_policy, "https://gate.example.com", REPO, {}, worker_token="tok")

            # Retired /policy-sync rows in gate.db are purged ONLY for allowlisted migrating repos when private auto-read is enabled.
            from code_mower.github_app.state_store import GateStateStore

            db_path = Path(tmp) / "gate.db"
            pinned_repo = "owner/pinned"
            multi_env = min_env | {cli.ENV_REPO_ALLOWLIST: f"{REPO},{pinned_repo}"}
            with GateStateStore(db_path) as seed_store:
                seed_store.upsert_repo_policy(REPO, {"p2_round_limit": 3}, updated_by="policy-sync")
                seed_store.upsert_repo_policy(pinned_repo, {"p2_round_limit": 5}, updated_by="operator-pin")
                seed_store.upsert_repo_policy("other/unlisted", {"p2_round_limit": 4}, updated_by="policy-sync")
            no_auto_env = {k: v for k, v in multi_env.items() if k != cli.ENV_ALLOW_POLICY_AUTO_READ}
            pub_only_env = {k: v for k, v in multi_env.items() if k != cli.ENV_ALLOW_WORKER_CLONE_TOKENS} | {cli.ENV_PROFILE: "active"}
            for preserve_env in (no_auto_env, pub_only_env):
                with redirect_stderr(io.StringIO()), patch.object(cli, "create_webhook_http_server", side_effect=_capture_server):
                    cli.main(["serve"], env=preserve_env)
                with GateStateStore(db_path) as check_kept:
                    self.assertIsNotNone(check_kept.get_repo_policy(REPO))
                    self.assertIsNotNone(check_kept.get_repo_policy(pinned_repo))
                    self.assertIsNotNone(check_kept.get_repo_policy("other/unlisted"))
            purge_err = io.StringIO()
            with redirect_stderr(purge_err), patch.object(cli, "create_webhook_http_server", side_effect=_capture_server):
                cli.main(["serve"], env=multi_env)
            with GateStateStore(db_path) as check_purged:
                self.assertIsNone(check_purged.get_repo_policy(REPO))
                self.assertIsNotNone(check_purged.get_repo_policy(pinned_repo))
                self.assertIsNotNone(check_purged.get_repo_policy("other/unlisted"))
            self.assertIn("purged 1 retired /policy-sync SQLite policy row(s)", purge_err.getvalue())
            self.assertNotIn(REPO, purge_err.getvalue())
            self.assertNotIn(REPO, captured["reconciler"]._pinned_policy_repos)
            fail_err = io.StringIO()
            with redirect_stderr(fail_err), patch.object(GateStateStore, "purge_legacy_policy_sync_policies", side_effect=cli.GateStateStoreError("db locked")), patch.object(cli, "create_webhook_http_server") as srv_mock:
                self.assertEqual(cli.main(["serve"], env=min_env), 2)
                srv_mock.assert_not_called()
            self.assertIn("db locked", fail_err.getvalue())

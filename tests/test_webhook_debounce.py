"""Deterministic unit and integration tests for commit-SHA webhook debouncing."""

from __future__ import annotations

import http.client
import json
import math
import threading
import unittest
from collections.abc import Callable
from typing import Any
from code_mower.github_app import cli as github_app_cli
from code_mower.github_app.auth import GitHubAppConfig, InstallationTokenProvider, RawHttpResponse, RepositoryAllowlist
from code_mower.github_app.client import GitHubAppClient
from code_mower.github_app.debounce import DEFAULT_WEBHOOK_DEBOUNCE_SECONDS, MAX_DELIVERIES_PER_KEY, CommitShaWebhookDebouncer, resolve_webhook_debounce_seconds, validate_webhook_debounce_seconds
from code_mower.github_app.dispatcher import DispatchReceipt, HttpCallbackTaskDispatcher, QueuedTaskDispatcher, ReconciliationTask, TaskDispatchError
from code_mower.github_app.reconciler import Reconciler
from code_mower.github_app.webhook import compute_webhook_signature

SHA_A, SHA_B, SECRET, REPO = "a" * 40, "b" * 40, "test-debounce-secret", {"id": 1, "full_name": "octo/demo"}


class _FakeScheduler:
    def __init__(self, start: float = 100.0) -> None:
        self.now, self.timers = start, []
    def timer_factory(self, delay: float, callback: Callable[[], None]) -> Any:
        entry = [self.now + delay, callback, False]
        self.timers.append(entry)
        return type("_H", (), {"cancel": lambda _s: entry.__setitem__(2, True)})()
    def advance(self, delta: float) -> None:
        target = self.now + delta
        while due := sorted((t for t in self.timers if not t[2] and t[0] <= target + 1e-9), key=lambda t: t[0]):
            due[0][2] = True
            self.now = max(self.now, due[0][0])
            due[0][1]()
        self.now = target


def _task(*, pr: int | None = None, sha: str | None = SHA_A, did: str = "d-1", act: str = "completed") -> ReconciliationTask:
    return ReconciliationTask.create(repo="octo/demo", pr_number=pr, head_sha=sha, source="webhook", delivery_id=did, action=act, now=1700000000.0)

def _wh(event_type: str, delivery_id: str, payload: dict[str, Any]) -> tuple[dict[str, str], bytes]:
    body = json.dumps(payload).encode("utf-8")
    return {"X-GitHub-Event": event_type, "X-GitHub-Delivery": delivery_id, "X-Hub-Signature-256": compute_webhook_signature(body, SECRET)}, body

def _reconciler(*, sched: _FakeScheduler | None = None, dispatcher: Any = None) -> Reconciler:
    tp = InstallationTokenProvider(GitHubAppConfig(app_id="101", installation_id=202, private_key_pem="unused", repository_allowlist=RepositoryAllowlist(("octo/demo",))), transport=lambda *_: RawHttpResponse(200, {}, b"{}"))
    return Reconciler(GitHubAppClient(tp, transport=lambda *_: RawHttpResponse(200, {}, b"[]")), webhook_secret=SECRET, dispatcher=dispatcher, webhook_debounce_seconds=5.0, webhook_debounce_clock=(lambda: sched.now) if sched else None, webhook_debounce_timer_factory=sched.timer_factory if sched else None)


class TestCommitShaWebhookDebouncer(unittest.TestCase):
    def _assert_close_waits(self, deb: CommitShaWebhookDebouncer, started: threading.Event, release: threading.Event, finished: threading.Event) -> None:
        self.assertTrue(started.wait(timeout=2.0))
        close_done = threading.Event()
        threading.Thread(target=lambda: (deb.close(flush=True, timeout=2.0), close_done.set()), daemon=True).start()
        self.assertFalse(close_done.wait(timeout=0.05))
        release.set()
        self.assertTrue(close_done.wait(timeout=2.0) and finished.is_set())

    def test_burst_trickle_max_wait_terminal_and_pr_flush(self) -> None:
        sched, out = _FakeScheduler(), []
        deb = CommitShaWebhookDebouncer(lambda t: (out.append(t) or DispatchReceipt(True, "queued", t.task_id)), debounce_seconds=5.0, max_wait_seconds=10.0, clock=lambda: sched.now, timer_factory=sched.timer_factory)
        for i, (ev, act, did) in enumerate([("check_run", "in_progress", "d1"), ("check_suite", "requested", "d2"), ("workflow_run", "in_progress", "d3"), ("check_run", "completed", "d4"), ("status", "", "d5")]):
            sched.advance(1.0 if i else 0.0)
            self.assertEqual((deb.submit(_task(did=did, act=act), event_name=ev).debounced, deb.pending_count), (True, 1))
        sched.advance(4.9)
        self.assertEqual(out, [])
        sched.advance(0.2)
        self.assertEqual(([t.delivery_id for t in out], deb.stats()["coalesced_events"]), (["d5"], 4))
        out.clear()
        for i in range(4):
            self.assertTrue(deb.submit(_task(did=f"t{i}", act="in_progress"), event_name="check_run").debounced)
            sched.advance(3.0)
        self.assertEqual((len(out), deb.pending_count), (1, 0))
        out.clear()
        for dt, ev, act, did in ((0.0, "check_run", "queued", "r0"), (1.0, "check_suite", "rerequested", "r1"), (1.0, "workflow_run", "in_progress", "r2")):
            sched.advance(dt)
            deb.submit(_task(did=did, act=act), event_name=ev)
        sched.advance(5.1)
        deb.submit(_task(did="ci1"), event_name="check_run")
        self.assertFalse(deb.submit(_task(pr=7, did="pr1", act="synchronize"), event_name="pull_request").debounced)
        sched.advance(10.0)
        self.assertEqual(([t.delivery_id for t in out], deb.pending_count), (["r1", "pr1", "ci1"], 0))

    def test_failure_backpressure_overflow_close_and_real_timers(self) -> None:
        sched, forgotten, attempts = _FakeScheduler(), [], [0]
        deb = CommitShaWebhookDebouncer(lambda t: (attempts.__setitem__(0, attempts[0] + 1), DispatchReceipt(False, "queued", t.task_id))[1], debounce_seconds=5.0, forget_delivery=forgotten.append, clock=lambda: sched.now, timer_factory=sched.timer_factory)
        for did in ("d1", "d2", "d3"):
            deb.submit(_task(did=did), event_name="check_run")
        sched.advance(5.1)
        self.assertEqual((forgotten, deb.pending_count), ([], 1))
        sched.advance(4.0)
        self.assertEqual((forgotten, attempts[0]), (["d1", "d2", "d3"], 4))
        forgotten.clear()
        deb_err = CommitShaWebhookDebouncer(lambda _t: (_ for _ in ()).throw(RuntimeError("boom")), debounce_seconds=5.0, forget_delivery=forgotten.append, clock=lambda: sched.now, timer_factory=sched.timer_factory)
        for did in ("d4", "d5"):
            deb_err.submit(_task(did=did), event_name="status")
        sched.advance(5.1)
        self.assertEqual(forgotten, ["d4", "d5"])
        out, forgotten = [], []
        d_ov = CommitShaWebhookDebouncer(lambda t: (out.append(t) or DispatchReceipt(True, "queued", t.task_id)), debounce_seconds=5.0, max_pending_keys=1, forget_delivery=forgotten.append, clock=lambda: sched.now, timer_factory=sched.timer_factory)
        self.assertEqual((d_ov.submit(_task(sha=SHA_A, did="da"), event_name="check_run").debounced, d_ov.submit(_task(sha=SHA_B, did="db"), event_name="check_run").debounced, d_ov.close(flush=True), d_ov.close(flush=True), [t.delivery_id for t in out]), (True, False, 1, 0, ["db", "da"]))
        d_drop = CommitShaWebhookDebouncer(lambda t: DispatchReceipt(True, "queued", t.task_id), debounce_seconds=5.0, forget_delivery=forgotten.append, clock=lambda: sched.now, timer_factory=sched.timer_factory)
        for did in ("x1", "x2"):
            d_drop.submit(_task(did=did), event_name="check_run")
        self.assertEqual((d_drop.close(flush=False), forgotten), (1, ["x1", "x2"]))
        seen, done, lock = [], threading.Event(), threading.Lock()
        def _real(task: ReconciliationTask) -> DispatchReceipt:
            with lock:
                seen.append(f"{task.head_sha}:{task.delivery_id}")
                if len(seen) == 2:
                    done.set()
            return DispatchReceipt(True, "queued", task.task_id)
        real_deb = CommitShaWebhookDebouncer(_real, debounce_seconds=0.03)
        try:
            for sha, ev, did in ((SHA_A, "check_run", "a1"), (SHA_B, "status", "b1"), (SHA_A, "check_run", "a2")):
                real_deb.submit(_task(sha=sha, did=did), event_name=ev)
            self.assertTrue(done.wait(timeout=2.0) and sorted(seen) == sorted([f"{SHA_A}:a2", f"{SHA_B}:b1"]))
        finally:
            real_deb.close(flush=False)

    def test_config_http_202_queued_recovery_and_shutdown_races(self) -> None:
        self.assertEqual((validate_webhook_debounce_seconds(0), resolve_webhook_debounce_seconds(None), resolve_webhook_debounce_seconds("")), (0.0, DEFAULT_WEBHOOK_DEBOUNCE_SECONDS, DEFAULT_WEBHOOK_DEBOUNCE_SECONDS))
        for bad in (-0.1, 10.1, math.nan, math.inf, -math.inf, True, False, "nan", "inf", "-1", "11", "abc"):
            with self.assertRaises(ValueError):
                resolve_webhook_debounce_seconds(bad)
        with self.assertRaises(ValueError):
            CommitShaWebhookDebouncer(lambda t: DispatchReceipt(True, "queued", t.task_id), debounce_seconds=5.0, max_wait_seconds=4.0)
        with self.assertRaises(ValueError):
            _reconciler(dispatcher=HttpCallbackTaskDispatcher("https://example.invalid/hook"))
        sched, out = _FakeScheduler(), []
        rec = _reconciler(sched=sched, dispatcher=type("_D", (), {"dispatch": lambda _s, t: (out.append(t) or DispatchReceipt(True, "queued", t.task_id))})())
        srv = github_app_cli.create_webhook_http_server(rec, host="127.0.0.1", port=0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            hdrs, body = _wh("check_run", "http-d1", {"action": "completed", "repository": REPO, "check_run": {"name": "ci/test", "status": "completed", "head_sha": SHA_A}})
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=3)
            conn.request("POST", "/webhook", body=body, headers=hdrs)
            resp = conn.getresponse()
            data = json.loads(resp.read().decode())
            conn.close()
            self.assertEqual((resp.status, data["status"], data["dispatch_receipt"]["mode"]), (202, "debounced", "debounced"))
            self.assertEqual(rec.handle_webhook(*_wh("pull_request", "http-pr1", {"action": "opened", "repository": REPO, "pull_request": {"number": 12, "head": {"sha": SHA_A}}})).status, "dispatched")
            self.assertEqual(rec.handle_webhook(*_wh("status", "halt-d1", {"sha": SHA_A, "context": "ci/build", "repository": REPO})).status, "debounced")
            self.assertEqual(rec.handle_webhook(*_wh("installation", "halt-susp", {"action": "suspend", "installation": {"id": 202}})).status, "halted")
            sched.advance(10.0)
            self.assertEqual(([x.delivery_id for x in out], rec.deduplicator.check_and_record("halt-d1")), (["http-pr1", "http-d1"], False))
        finally:
            srv.shutdown()
            srv.server_close()
            rec.close(flush_debounce=True)
        sched2, failed = _FakeScheduler(), threading.Event()
        rec2 = _reconciler(sched=sched2)
        qdisp = QueuedTaskDispatcher(lambda _t: (_ for _ in ()).throw(TaskDispatchError("fail")), max_workers=1, on_error=lambda _t, _e: failed.set(), forget_delivery=rec2.forget_delivery)
        rec2._dispatcher = qdisp
        try:
            for did in ("qd-1", "qd-2", "qd-3"):
                self.assertEqual(rec2.handle_webhook(*_wh("status", did, {"sha": SHA_A, "context": "ci/build", "repository": REPO})).status, "debounced")
            sched2.advance(5.1)
            self.assertTrue(failed.wait(timeout=2.0) and qdisp.wait_idle(timeout=2.0) and not any(rec2.deduplicator.check_and_record(d) for d in ("qd-1", "qd-2", "qd-3")))
        finally:
            rec2.close(flush_debounce=False)
            qdisp.close(timeout=2.0)
        s1, r1, f1 = threading.Event(), threading.Event(), threading.Event()
        deb_t = CommitShaWebhookDebouncer(lambda t: (s1.set(), r1.wait(timeout=2.0), f1.set(), DispatchReceipt(True, "queued", t.task_id))[-1], debounce_seconds=0.02)
        deb_t.submit(_task(did="race-1"), event_name="check_run")
        self._assert_close_waits(deb_t, s1, r1, f1)
        s2, r2, f2, sched_mw = threading.Event(), threading.Event(), threading.Event(), _FakeScheduler()
        deb_mw = CommitShaWebhookDebouncer(lambda t: (s2.set(), r2.wait(timeout=2.0), f2.set(), DispatchReceipt(True, "queued", t.task_id))[-1], debounce_seconds=5.0, max_wait_seconds=5.0, clock=lambda: sched_mw.now, timer_factory=sched_mw.timer_factory)
        self.assertTrue(deb_mw.submit(_task(did="mw-1"), event_name="check_run").debounced)
        sched_mw.now += 5.5
        t_sub = threading.Thread(target=lambda: deb_mw.submit(_task(did="mw-2"), event_name="check_run"), daemon=True)
        t_sub.start()
        self._assert_close_waits(deb_mw, s2, r2, f2)
        t_sub.join(timeout=2.0)
        deb_bp = CommitShaWebhookDebouncer(lambda t: DispatchReceipt(False, "queued", t.task_id), debounce_seconds=5.0, can_buffer=lambda _n: False, clock=lambda: sched.now, timer_factory=sched.timer_factory)
        with self.assertRaises(TaskDispatchError):
            deb_bp.submit(_task(did="bp-1"), event_name="check_run")
        self.assertEqual(resolve_webhook_debounce_seconds(github_app_cli.build_parser().parse_args(["serve", "--webhook-debounce-seconds", "7.5"]).webhook_debounce_seconds, allow_blank_default=False), 7.5)

    def test_lifecycle_flushes_retry_under_backpressure_and_respect_close(self) -> None:
        sched, forgotten, delivered, reject_remaining = _FakeScheduler(), [], [], [2]

        def _dispatch(task: ReconciliationTask) -> DispatchReceipt:
            if reject_remaining[0] > 0:
                reject_remaining[0] -= 1
                return DispatchReceipt(False, "queued", task.task_id)
            delivered.append(task.delivery_id)
            return DispatchReceipt(True, "queued", task.task_id)

        deb = CommitShaWebhookDebouncer(_dispatch, debounce_seconds=5.0, forget_delivery=forgotten.append, clock=lambda: sched.now, timer_factory=sched.timer_factory)
        deb.submit(_task(sha=SHA_A, did="lc-1"), event_name="check_run")
        deb.submit(_task(sha=SHA_A, did="lc-2"), event_name="status")
        self.assertTrue(deb.flush_key("octo/demo", SHA_A))
        self.assertEqual((forgotten, delivered, deb.pending_count), ([], [], 1))
        # Repeated lifecycle flushes while already retrying must not burn backoff retries early.
        self.assertFalse(deb.flush_key("octo/demo", SHA_A))
        self.assertEqual(deb.flush_repo("octo/demo"), 0)
        self.assertEqual((forgotten, delivered, deb.pending_count), ([], [], 1))
        # A new delivery while the lifecycle batch is retrying must not cancel or hijack its retry timer.
        with self.assertRaises(TaskDispatchError):
            deb.submit(_task(sha=SHA_A, did="lc-new"), event_name="check_run")
        self.assertEqual((forgotten, delivered, deb.pending_count), (["lc-new"], [], 1))
        forgotten.clear()
        sched.advance(1.1)
        self.assertEqual((forgotten, delivered, deb.pending_count), ([], ["lc-2"], 0))

        # flush_repo also retries multiple keys under temporary backpressure.
        delivered.clear()
        reject_remaining[0] = 2
        deb.submit(_task(sha=SHA_A, did="r-a"), event_name="check_run")
        deb.submit(_task(sha=SHA_B, did="r-b"), event_name="status")
        self.assertEqual(deb.flush_repo("octo/demo"), 2)
        self.assertEqual((forgotten, delivered, deb.pending_count), ([], [], 2))
        sched.advance(1.1)
        self.assertEqual((forgotten, sorted(delivered), deb.pending_count), ([], ["r-a", "r-b"], 0))

        # Exhausting backpressure retries after a lifecycle flush forgets every coalesced delivery.
        reject_remaining[0] = 10
        deb.submit(_task(sha=SHA_A, did="ex-1"), event_name="check_run")
        deb.submit(_task(sha=SHA_A, did="ex-2"), event_name="status")
        self.assertTrue(deb.flush_key("octo/demo", SHA_A))
        self.assertEqual((forgotten, deb.pending_count), ([], 1))
        sched.advance(5.0)
        self.assertEqual((forgotten, deb.pending_count), (["ex-1", "ex-2"], 0))

        # PR lifecycle event triggering flush_key under backpressure preserves the CI batch.
        pr_sched, pr_forgotten, pr_delivered, reject_ci = _FakeScheduler(), [], [], [True]

        def _dispatch_pr(task: ReconciliationTask) -> DispatchReceipt:
            if task.pr_number is None and reject_ci[0]:
                reject_ci[0] = False
                return DispatchReceipt(False, "queued", task.task_id)
            pr_delivered.append(task.delivery_id)
            return DispatchReceipt(True, "queued", task.task_id)

        deb_pr = CommitShaWebhookDebouncer(_dispatch_pr, debounce_seconds=5.0, forget_delivery=pr_forgotten.append, clock=lambda: pr_sched.now, timer_factory=pr_sched.timer_factory)
        deb_pr.submit(_task(sha=SHA_A, did="ci-ack-1"), event_name="check_run")
        res = deb_pr.submit(_task(pr=9, sha=SHA_A, did="pr-sync-1", act="synchronize"), event_name="pull_request")
        self.assertEqual((res.debounced, pr_delivered, pr_forgotten, deb_pr.pending_count), (False, ["pr-sync-1"], [], 1))
        pr_sched.advance(1.1)
        self.assertEqual((pr_delivered, pr_forgotten, deb_pr.pending_count), (["pr-sync-1", "ci-ack-1"], [], 0))

        # close(flush=True) racing with a rejected lifecycle flush must not reschedule timers.
        started, release, close_done = threading.Event(), threading.Event(), threading.Event()
        close_forgotten, close_sched = [], _FakeScheduler()

        def _blocking_reject(task: ReconciliationTask) -> DispatchReceipt:
            started.set()
            release.wait(timeout=2.0)
            return DispatchReceipt(False, "queued", task.task_id)

        deb_close = CommitShaWebhookDebouncer(_blocking_reject, debounce_seconds=5.0, forget_delivery=close_forgotten.append, clock=lambda: close_sched.now, timer_factory=close_sched.timer_factory)
        deb_close.submit(_task(sha=SHA_A, did="cl-1"), event_name="check_run")
        t_flush = threading.Thread(target=lambda: deb_close.flush_key("octo/demo", SHA_A), daemon=True)
        t_flush.start()
        self.assertTrue(started.wait(timeout=2.0))
        threading.Thread(target=lambda: (deb_close.close(flush=True, timeout=2.0), close_done.set()), daemon=True).start()
        self.assertFalse(close_done.wait(timeout=0.05))
        release.set()
        self.assertTrue(close_done.wait(timeout=2.0))
        t_flush.join(timeout=2.0)
        self.assertEqual((deb_close.pending_count, close_forgotten), (0, ["cl-1"]))

    def test_retry_reinsertion_respects_max_pending_keys_and_retry_cap(self) -> None:
        sched, forgotten, delivered, b_submitted, b_result = _FakeScheduler(), [], [], [False], []

        def _dispatch(task: ReconciliationTask) -> DispatchReceipt:
            if task.head_sha == SHA_A and not b_submitted[0]:
                b_submitted[0] = True
                b_result.append(deb.submit(_task(sha=SHA_B, did="b-overflow"), event_name="check_run").debounced)
                return DispatchReceipt(False, "queued", task.task_id)
            delivered.append(task.delivery_id)
            return DispatchReceipt(True, "queued", task.task_id)

        deb = CommitShaWebhookDebouncer(_dispatch, debounce_seconds=5.0, max_pending_keys=1, forget_delivery=forgotten.append, clock=lambda: sched.now, timer_factory=sched.timer_factory)
        self.assertTrue(deb.submit(_task(sha=SHA_A, did="a-1"), event_name="check_run").debounced)
        sched.advance(5.1)
        self.assertEqual((b_result, deb.pending_count, delivered, forgotten), ([False], 1, ["b-overflow"], []))
        sched.advance(1.1)
        self.assertEqual((deb.pending_count, delivered, forgotten), (0, ["b-overflow", "a-1"], []))

        # Hard cap guard: _requeue_rejected_locked never exceeds max_pending_keys even if _pending is full.
        sched_cap = _FakeScheduler()
        deb_cap = CommitShaWebhookDebouncer(lambda t: DispatchReceipt(False, "queued", t.task_id), debounce_seconds=5.0, max_pending_keys=1, clock=lambda: sched_cap.now, timer_factory=sched_cap.timer_factory)
        self.assertTrue(deb_cap.submit(_task(sha=SHA_B, did="b-occupy"), event_name="check_run").debounced)
        with deb_cap._cond:
            self.assertFalse(deb_cap._requeue_rejected_locked(("octo/demo", SHA_A), _task(sha=SHA_A, did="a-extra"), ("a-extra",), 0, True))
            self.assertEqual(len(deb_cap._pending), 1)

        # Merging a rejected batch into a concurrently arrived entry for the same key preserves retry bounds.
        sched_merge, merge_forgotten, attempts, injected = _FakeScheduler(), [], [0], [False]

        def _dispatch_merge(task: ReconciliationTask) -> DispatchReceipt:
            attempts[0] += 1
            if not injected[0]:
                injected[0] = True
                self.assertTrue(deb_merge.submit(_task(sha=SHA_A, did="m-2", act="in_progress"), event_name="check_run").debounced)
            return DispatchReceipt(False, "queued", task.task_id)

        deb_merge = CommitShaWebhookDebouncer(_dispatch_merge, debounce_seconds=5.0, max_pending_keys=2, forget_delivery=merge_forgotten.append, clock=lambda: sched_merge.now, timer_factory=sched_merge.timer_factory)
        deb_merge.submit(_task(sha=SHA_A, did="m-1", act="completed"), event_name="check_run")
        sched_merge.advance(5.1)
        self.assertEqual((deb_merge.pending_count, merge_forgotten), (1, []))
        sched_merge.advance(10.0)
        self.assertEqual((deb_merge.pending_count, merge_forgotten, attempts[0]), (0, ["m-1", "m-2"], 4))

        # Concurrent retry merge fails closed instead of exceeding MAX_DELIVERIES_PER_KEY.
        sched_lim, lim_forgotten, overflow_injected = _FakeScheduler(), [], [False]

        def _dispatch_lim(task: ReconciliationTask) -> DispatchReceipt:
            if not overflow_injected[0]:
                overflow_injected[0] = True
                for i in range(MAX_DELIVERIES_PER_KEY - 1):
                    self.assertTrue(deb_lim.submit(_task(sha=SHA_A, did=f"new-{i}"), event_name="check_run").debounced)
            return DispatchReceipt(False, "queued", task.task_id)

        deb_lim = CommitShaWebhookDebouncer(_dispatch_lim, debounce_seconds=5.0, max_pending_keys=2, forget_delivery=lim_forgotten.append, clock=lambda: sched_lim.now, timer_factory=sched_lim.timer_factory)
        deb_lim.submit(_task(sha=SHA_A, did="old-1"), event_name="check_run")
        deb_lim.submit(_task(sha=SHA_A, did="old-2"), event_name="status")
        sched_lim.advance(5.1)
        self.assertEqual((lim_forgotten, deb_lim.pending_count), (["old-1", "old-2"], 1))
        with deb_lim._cond:
            self.assertEqual(len(deb_lim._pending[("octo/demo", SHA_A)].delivery_ids), MAX_DELIVERIES_PER_KEY - 1)

    def test_queued_coalescing_acknowledges_all_coalesced_delivery_groups(self) -> None:
        sched, worker_started, release_worker, executed = _FakeScheduler(), threading.Event(), threading.Event(), []
        rec = _reconciler(sched=sched)

        def _handler(task: ReconciliationTask) -> list[Any]:
            executed.append(task.delivery_id or "")
            if task.delivery_id == "hold-1":
                worker_started.set()
                release_worker.wait(timeout=2.0)
            return []

        qdisp = QueuedTaskDispatcher(_handler, max_workers=1, forget_delivery=rec.forget_delivery, ack_delivery=rec.clear_coalesced_deliveries, is_result_incomplete=github_app_cli._is_queued_result_incomplete)
        rec._dispatcher = qdisp
        try:
            self.assertTrue(qdisp.dispatch(_task(pr=1, sha=SHA_B, did="hold-1", act="opened")).accepted)
            self.assertTrue(worker_started.wait(timeout=2.0))
            for batch in (("b1-1", "b1-2"), ("b2-1", "b2-2")):
                for did in batch:
                    self.assertEqual(rec.handle_webhook(*_wh("status", did, {"sha": SHA_A, "context": "ci/build", "repository": REPO})).status, "debounced")
                sched.advance(5.1)
            assert rec._webhook_debouncer is not None
            with rec._webhook_debouncer._cond:
                self.assertEqual(sorted(rec._webhook_debouncer._inflight.keys()), ["b1-2", "b2-2"])
            release_worker.set()
            self.assertTrue(qdisp.wait_idle(timeout=2.0))
            with rec._webhook_debouncer._cond:
                self.assertEqual(dict(rec._webhook_debouncer._inflight), {})
            self.assertEqual(executed, ["hold-1", "b2-2"])
        finally:
            release_worker.set()
            rec.close(flush_debounce=False)
            qdisp.close(timeout=2.0)

        cli_env = {github_app_cli.ENV_APP_ID: "101", github_app_cli.ENV_INSTALLATION_ID: "202", github_app_cli.ENV_PRIVATE_KEY: "dummy-pem", github_app_cli.ENV_REPO_ALLOWLIST: "octo/demo"}
        cli_rec = github_app_cli._build_reconciler_from_args(github_app_cli.build_parser().parse_args(["serve", "--webhook-debounce-seconds", "5"]), env=cli_env, webhook_secret=SECRET, async_webhooks=True)
        try:
            self.assertIsInstance(cli_rec.dispatcher, QueuedTaskDispatcher)
            assert isinstance(cli_rec.dispatcher, QueuedTaskDispatcher)
            self.assertEqual(cli_rec.dispatcher._ack_delivery, cli_rec.clear_coalesced_deliveries)
        finally:
            cli_rec.close(flush_debounce=False)
            if isinstance(cli_rec.dispatcher, QueuedTaskDispatcher):
                cli_rec.dispatcher.close(timeout=2.0)

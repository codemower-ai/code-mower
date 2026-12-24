"""Offline unit tests for control-plane worker drain/resume client and CLI."""
from __future__ import annotations

import io
import json
import math
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock
from urllib import error as urlerror

if str(p := Path(__file__).resolve().parents[1] / "src") not in sys.path:
    sys.path.insert(0, str(p))

from code_mower import cli, worker, worker_drain  # noqa: E402

TOKEN, BASE_URL = "cmw-drain-tok-1", "https://gate.example.com"


class _FakeResp:
    def __init__(self, body: bytes | dict[str, Any], status: int = 200) -> None:
        self.status = status
        self._raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")

    def read(self, limit: int = -1) -> bytes:
        return self._raw if limit < 0 else self._raw[:limit]

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


class _StubOpener:
    def __init__(self, steps: list[Any]) -> None:
        self.steps, self.requests = list(steps), []

    def open(self, req: Any, timeout: float = 0.0) -> Any:
        self.requests.append((req, timeout))
        nxt = self.steps.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt


def _drain_resp(wid: str = "*", *, in_flight: int = 0, reason: str = "", by: str = "operator") -> _FakeResp:
    return _FakeResp({"ok": True, "worker_id": wid, "draining": True, "reason": reason, "requested_at": 10.0, "requested_by": by, "in_flight_jobs": in_flight, "drained": in_flight == 0})


def _status(
    *, global_draining: bool = True, in_flight: int = 0, drained: bool = True,
    workers: list[dict[str, Any]] | None = None, draining_workers: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    dw = [{"worker_id": "*", "reason": "deploy", "requested_at": 1.0, "requested_by": "op"}] if draining_workers is None and global_draining else (draining_workers or [])
    return {"schema": worker_drain.WORKER_STATUS_SCHEMA, "workers": [] if workers is None else workers, "draining": bool(dw or global_draining), "global_draining": global_draining, "draining_workers": dw, "in_flight_jobs": in_flight, "drained": drained}


class WorkerDrainClientTests(unittest.TestCase):
    def test_drain_immediate_no_wait_and_wire_headers(self) -> None:
        opener = _StubOpener([_drain_resp(reason="release", by="ops"), _drain_resp(in_flight=2)])
        res = worker_drain.drain_and_wait(BASE_URL, TOKEN, reason="release", requested_by="ops", opener=opener)
        self.assertEqual((res["ok"], res["drained"], res["in_flight_jobs"], res["waited"], res["polls"]), (True, True, 0, False, 0))
        req, timeout = opener.requests[0]
        self.assertEqual((req.full_url, req.get_method(), timeout), (f"{BASE_URL}/worker/drain", "POST", 15.0))
        self.assertEqual((req.get_header("Authorization"), req.get_header("Content-type"), req.get_header("Content-length"), req.get_header("Transfer-encoding")), (f"Bearer {TOKEN}", "application/json", str(len(req.data)), None))
        self.assertEqual(json.loads(req.data.decode("utf-8")), {"reason": "release", "requested_by": "ops", "worker_id": "*"})

        no_wait = worker_drain.drain_and_wait(BASE_URL, TOKEN, wait=False, opener=opener)
        self.assertEqual((no_wait["ok"], no_wait["draining"], no_wait["drained"], no_wait["in_flight_jobs"], no_wait["waited"], len(opener.requests)), (True, True, False, 2, False, 2))

    def test_drain_polls_until_zero_and_timeout(self) -> None:
        now, sleeps = [10.0], []
        opener = _StubOpener([_drain_resp(in_flight=2), _FakeResp(_status(in_flight=1, drained=False)), _FakeResp(_status(in_flight=0, drained=True))])
        res = worker_drain.drain_and_wait(BASE_URL, TOKEN, timeout_seconds=10.0, poll_interval_seconds=2.5, opener=opener, sleep=lambda s: (sleeps.append(s), now.__setitem__(0, now[0] + s)), monotonic=lambda: now[0])
        self.assertEqual((res["drained"], res["in_flight_jobs"], res["waited"], res["polls"], res["elapsed_seconds"], sleeps), (True, 0, True, 2, 5.0, [2.5, 2.5]))

        now2, sleeps2 = [0.0], []
        with self.assertRaisesRegex(worker_drain.WorkerDrainError, r"timed out.*2 in-flight"):
            worker_drain.drain_and_wait(BASE_URL, TOKEN, timeout_seconds=3.0, poll_interval_seconds=2.0, opener=_StubOpener([_drain_resp(in_flight=3), _FakeResp(_status(in_flight=2, drained=False))]), sleep=lambda s: (sleeps2.append(s), now2.__setitem__(0, now2[0] + s)), monotonic=lambda: now2[0])
        self.assertEqual(sleeps2, [2.0, 1.0])

        # Externally cleared drain (global or per-worker replaced only by global '*') fails fast
        now_resumed = [0.0]
        with self.assertRaisesRegex(worker_drain.WorkerDrainError, r"was cleared"):
            worker_drain.drain_and_wait(BASE_URL, TOKEN, timeout_seconds=10.0, poll_interval_seconds=1.0, opener=_StubOpener([_drain_resp(in_flight=1), _FakeResp(_status(global_draining=False, in_flight=1, drained=False, draining_workers=[]))]), sleep=lambda s: now_resumed.__setitem__(0, now_resumed[0] + s), monotonic=lambda: now_resumed[0])
        now_w = [0.0]
        with self.assertRaisesRegex(worker_drain.WorkerDrainError, r"was cleared"):
            worker_drain.drain_and_wait(BASE_URL, TOKEN, worker_id="w1", timeout_seconds=10.0, poll_interval_seconds=1.0, opener=_StubOpener([_drain_resp("w1", in_flight=1), _FakeResp(_status(global_draining=True, in_flight=0, drained=True, workers=[{"worker_id": "w1", "draining": True, "in_flight_jobs": 0, "drained": True}], draining_workers=[{"worker_id": "*"}]))]), sleep=lambda s: now_w.__setitem__(0, now_w[0] + s), monotonic=lambda: now_w[0])

        # Slow fetch finishing after deadline fails closed even if payload reports drained=True
        now3 = [0.0]
        def slow_open(req: Any, timeout: float = 0.0) -> Any:
            if req.full_url.endswith("/worker/drain"):
                return _drain_resp(in_flight=1)
            now3[0] += 5.0
            return _FakeResp(_status(in_flight=0, drained=True))
        with self.assertRaisesRegex(worker_drain.WorkerDrainError, r"timed out"):
            worker_drain.drain_and_wait(BASE_URL, TOKEN, timeout_seconds=3.0, poll_interval_seconds=1.0, opener=mock.Mock(open=slow_open), sleep=lambda s: now3.__setitem__(0, now3[0] + s), monotonic=lambda: now3[0])

        with self.assertRaisesRegex(worker_drain.WorkerDrainError, r"timed out after 0s.*1 in-flight"):
            worker_drain.drain_and_wait(BASE_URL, TOKEN, timeout_seconds=0.0, opener=_StubOpener([_drain_resp(in_flight=1)]), sleep=lambda _s: self.fail("should not sleep"))

    def test_specific_worker_drain_resume_and_fail_closed_status(self) -> None:
        now = [0.0]
        opener = _StubOpener([
            _drain_resp("mac-mini-1", in_flight=1, reason="upgrade", by="ops"),
            _FakeResp(_status(global_draining=False, in_flight=1, drained=False, workers=[{"worker_id": "mac-mini-1", "draining": True, "in_flight_jobs": 1, "drained": False}], draining_workers=[{"worker_id": "mac-mini-1"}])),
            _FakeResp(_status(global_draining=False, in_flight=0, drained=False, workers=[{"worker_id": "mac-mini-1", "draining": True, "in_flight_jobs": 0, "drained": True}], draining_workers=[{"worker_id": "mac-mini-1"}])),
            _FakeResp({"ok": True, "worker_id": "mac-mini-1", "draining": False, "in_flight_jobs": 0}),
            _FakeResp({"ok": True, "worker_id": "mac-mini-1", "draining": True, "in_flight_jobs": 0}),
        ])
        res = worker_drain.drain_and_wait(BASE_URL, TOKEN, worker_id="mac-mini-1", reason="upgrade", requested_by="ops", timeout_seconds=10.0, poll_interval_seconds=1.0, opener=opener, sleep=lambda s: now.__setitem__(0, now[0] + s), monotonic=lambda: now[0])
        self.assertEqual((res["worker_id"], res["drained"], res["polls"]), ("mac-mini-1", True, 2))
        self.assertEqual(worker_drain.request_worker_resume(BASE_URL, TOKEN, worker_id="mac-mini-1", opener=opener)["draining"], False)
        self.assertEqual(worker_drain.request_worker_resume(BASE_URL, TOKEN, worker_id="mac-mini-1", opener=opener)["draining"], True)

        self.assertEqual(worker_drain.is_target_drained(_status(global_draining=False, in_flight=0, drained=False, workers=[], draining_workers=[{"worker_id": "w-new"}]), worker_id="w-new"), (True, 0))
        self.assertEqual(worker_drain.is_target_drained(_status(global_draining=False, in_flight=1, drained=False, workers=[], draining_workers=[{"worker_id": "w-new"}]), worker_id="w-new"), (False, 1))
        for bad_payload, target in (
            ("not-a-dict", "*"),
            ({"global_draining": True, "drained": True, "in_flight_jobs": True}, "*"),
            ({"global_draining": "yes", "drained": True, "in_flight_jobs": 0}, "*"),
            ({"schema": "wrong.v1", "global_draining": True, "drained": True, "in_flight_jobs": 0}, "*"),
            ({"global_draining": True, "drained": True, "in_flight_jobs": 0, "draining": False}, "*"),
            ({"global_draining": True, "drained": True, "in_flight_jobs": 0, "draining_workers": []}, "*"),
            ({"global_draining": True, "drained": True, "in_flight_jobs": 0, "workers": [{"worker_id": "w1", "in_flight_jobs": 1, "draining": True, "drained": False}]}, "*"),
            ({"global_draining": True, "drained": True, "in_flight_jobs": 0, "workers": [{"worker_id": "w1"}]}, "*"),
            ({"workers": "bad", "draining_workers": [], "in_flight_jobs": 0}, "w1"),
            ({"workers": [{"worker_id": "other"}], "draining_workers": [{"worker_id": "w1"}], "in_flight_jobs": 0}, "w1"),
            ({"workers": [], "draining_workers": [{"worker_id": ["unhashable"]}], "in_flight_jobs": 0}, "w1"),
            ({"workers": [{"worker_id": "w1", "draining": False, "in_flight_jobs": 0}], "draining_workers": []}, "w1"),
            ({"workers": [{"worker_id": "w1", "draining": True, "in_flight_jobs": 0, "drained": False}], "draining_workers": [{"worker_id": "w1"}]}, "w1"),
            ({"workers": [{"worker_id": "w1", "draining": True, "in_flight_jobs": 0}], "draining_workers": []}, "w1"),
            ({"workers": [{"worker_id": "w1", "draining": True, "in_flight_jobs": 0}, {"worker_id": "w1", "draining": True, "in_flight_jobs": 0}], "draining_workers": [{"worker_id": "w1"}]}, "w1"),
        ):
            self.assertFalse(worker_drain.is_target_drained(bad_payload, worker_id=target)[0])  # type: ignore[arg-type]

    def test_security_redirects_https_json_limits_validation_and_redaction(self) -> None:
        for err in (worker.WorkerControlPlaneError("redirect", status_code=302), urlerror.HTTPError(f"{BASE_URL}/worker/drain", 302, f"Found {TOKEN}", {}, io.BytesIO(b"")), _FakeResp(b"{}", status=302)):
            with self.assertRaisesRegex(worker_drain.WorkerDrainError, "redirect") as ctx:
                worker_drain.request_worker_drain(BASE_URL, TOKEN, opener=_StubOpener([err]))
            self.assertNotIn(TOKEN, str(ctx.exception))

        self.assertRaisesRegex(worker_drain.WorkerDrainError, "https://", worker_drain.request_worker_drain, "http://gate.example.com", TOKEN)
        self.assertRaisesRegex(worker_drain.WorkerDrainError, "https://", worker_drain.request_worker_drain, "http://127.0.0.1:8080", TOKEN)
        self.assertTrue(worker_drain.request_worker_resume("http://127.0.0.1:8080", TOKEN, allow_insecure_localhost=True, opener=_StubOpener([_FakeResp({"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})]))["ok"])

        for bad_body in (
            b"x" * (worker_drain.MAX_RESPONSE_BYTES + 1), b"not-json", b"[1, 2]", b'{"ok": true, "ok": false}', b'{"ok": true, "in_flight_jobs": NaN}',
            json.dumps({"ok": True, "worker_id": "*", "draining": True, "reason": "", "requested_at": 1.0, "requested_by": "op", "in_flight_jobs": 1, "drained": True}).encode(),
            json.dumps({"ok": True, "worker_id": "*", "draining": True, "reason": "bad\nline", "requested_at": 1.0, "requested_by": "op", "in_flight_jobs": 0, "drained": True}).encode(),
            json.dumps({"ok": True, "worker_id": "*", "draining": True, "reason": "", "requested_at": True, "requested_by": "op", "in_flight_jobs": 0, "drained": True}).encode(),
        ):
            self.assertRaises(worker_drain.WorkerDrainError, worker_drain.request_worker_drain, BASE_URL, TOKEN, opener=_StubOpener([_FakeResp(bad_body)]))

        for exc_obj in (urlerror.URLError(f"proxy failed with Bearer {TOKEN}"), urlerror.HTTPError(f"{BASE_URL}/worker/drain", 401, f"Unauthorized {TOKEN}", {}, io.BytesIO(TOKEN.encode()))):
            with self.assertRaises(worker_drain.WorkerDrainError) as ctx:
                worker_drain.request_worker_drain(BASE_URL, TOKEN, opener=_StubOpener([exc_obj]))
            self.assertNotIn(TOKEN, str(ctx.exception))

        for bad_wid in ("", "../evil", "bad..id", "bad id", "-leading"):
            self.assertRaises(worker_drain.WorkerDrainError, worker_drain.request_worker_drain, BASE_URL, TOKEN, worker_id=bad_wid)
        for bad_kw in ({"reason": "a" * 257}, {"reason": "bad\nline"}, {"requested_by": "b" * 129}):
            self.assertRaises(worker_drain.WorkerDrainError, worker_drain.request_worker_drain, BASE_URL, TOKEN, **bad_kw)  # type: ignore[arg-type]
        for bad_num in (True, False, -1.0, math.nan, math.inf):
            self.assertRaises(worker_drain.WorkerDrainError, worker_drain.drain_and_wait, BASE_URL, TOKEN, timeout_seconds=bad_num)
            self.assertRaises(worker_drain.WorkerDrainError, worker_drain.drain_and_wait, BASE_URL, TOKEN, poll_interval_seconds=bad_num)
        self.assertRaises(worker_drain.WorkerDrainError, worker_drain.drain_and_wait, BASE_URL, TOKEN, poll_interval_seconds=0.0)

    def test_resolve_connection_and_cli_drain_resume_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            env_path = home / ".config/code-mower/worker.env"
            env_path.parent.mkdir(parents=True, mode=0o700)
            env_path.write_text(f"CODE_MOWER_WORKER_TOKEN={TOKEN}\nCODE_MOWER_CLOUD_GATE_URL={BASE_URL}\n", encoding="utf-8")
            os.chmod(env_path, 0o600)
            self.assertEqual(worker_drain.resolve_drain_connection(env={}, home=home), (BASE_URL, TOKEN))

            env_path.unlink()
            (home / ".config/code-mower/fleet.json").write_text(json.dumps({"cloud_gate_url": BASE_URL}), encoding="utf-8")
            self.assertEqual(worker_drain.resolve_drain_connection(env={"CODE_MOWER_WORKER_TOKEN": TOKEN}, home=home), (BASE_URL, TOKEN))

            env_path.write_text(f"CODE_MOWER_WORKER_TOKEN={TOKEN}\nCODE_MOWER_CLOUD_GATE_URL={BASE_URL}\n", encoding="utf-8")
            os.chmod(env_path, 0o600)
            cli_opener = _StubOpener([_drain_resp(reason="maint", by="ops"), _FakeResp({"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0, "action": "spoofed", "host": "evil"}), urlerror.HTTPError(f"{BASE_URL}/worker/resume", 503, "unavailable", {}, io.BytesIO(b""))])
            with mock.patch.object(worker_drain.urlrequest, "build_opener", return_value=cli_opener):
                with redirect_stdout(out1 := io.StringIO()):
                    rc1 = cli.main(["worker", "drain", "--env-file", str(env_path), "--reason", "maint", "--requested-by", "ops", "--json"])
                d1 = json.loads(out1.getvalue())
                self.assertEqual((rc1, d1["action"], d1["ok"], d1["drained"], d1["reason"]), (0, "drain", True, True, "maint"))
                self.assertNotIn(TOKEN, out1.getvalue())

                with redirect_stdout(out2 := io.StringIO()):
                    rc2 = cli.main(["worker", "resume", "--env-file", str(env_path), "--json"])
                d2 = json.loads(out2.getvalue())
                self.assertEqual((rc2, d2["action"], d2["host"], d2["ok"], d2["draining"]), (0, "resume", "local", True, False))
                self.assertNotIn(TOKEN, out2.getvalue())

                with redirect_stderr(err_buf := io.StringIO()):
                    rc3 = cli.main(["worker", "resume", "--env-file", str(env_path)])
                self.assertEqual((rc3, "HTTP 503" in err_buf.getvalue(), TOKEN in err_buf.getvalue()), (1, True, False))

                # Malformed IPv6 URL returns structured JSON error instead of uncaught ValueError
                with redirect_stdout(bad_out := io.StringIO()):
                    rc4 = cli.main(["worker", "drain", "--env-file", str(env_path), "--control-plane-url", "https://[invalid", "--json"])
                self.assertEqual((rc4, json.loads(bad_out.getvalue())["ok"]), (1, False))


if __name__ == "__main__":
    unittest.main()

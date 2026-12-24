"""Offline unit tests for control-plane worker drain/resume client."""
from __future__ import annotations

import http.client, io, json, math, os, socket, sys, tempfile, threading, time, unittest  # noqa: E401
from pathlib import Path
from typing import Any
from unittest import mock
from urllib import error as urlerror, request as urlrequest

if str(p := Path(__file__).resolve().parents[1] / "src") not in sys.path:
    sys.path.insert(0, str(p))

from code_mower import worker, worker_drain  # noqa: E402

TOKEN, BASE_URL = "cmw-drain-tok-1", "https://gate.example.com"

class _FakeResp:
    def __init__(self, body: bytes | dict[str, Any], status: int = 200, *, on_read: Any = None, headers: dict[str, str] | None = None) -> None:
        self.status, self._on_read, self.headers = status, on_read, headers
        self._bio = io.BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode("utf-8"))
    def read(self, limit: int = -1) -> bytes: return self._bio.read(self._on_read(limit) if self._on_read else limit)  # noqa: E704
    def __enter__(self) -> _FakeResp: return self  # noqa: E704
    def __exit__(self, *_exc: object) -> None: return None  # noqa: E704

class _StubOpener:
    def __init__(self, steps: list[Any]) -> None:
        self.steps, self.requests = list(steps), []
    def open(self, req: Any, timeout: float = 0.0) -> Any:
        self.requests.append((req, timeout))
        nxt = self.steps.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

def _marker(wid: str = "*", *, reason: str = "", by: str = "operator", at: float = 10.0) -> dict[str, Any]:
    return {"worker_id": wid, "reason": reason, "requested_at": at, "requested_by": by}

def _drain_resp(wid: str = "*", *, in_flight: int = 0, reason: str = "", by: str = "operator", at: float = 10.0) -> _FakeResp:
    return _FakeResp({"ok": True, "draining": True, "in_flight_jobs": in_flight, "drained": in_flight == 0, **_marker(wid, reason=reason, by=by, at=at)})

def _status(*, global_draining: bool = True, in_flight: int = 0, drained: bool = True, workers: list[dict[str, Any]] | None = None, draining_workers: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    dw = [_marker("*")] if draining_workers is None and global_draining else (draining_workers or [])
    return {"schema": worker_drain.WORKER_STATUS_SCHEMA, "workers": [] if workers is None else workers, "draining": bool(dw or global_draining), "global_draining": global_draining, "draining_workers": dw, "in_flight_jobs": in_flight, "drained": drained}

class WorkerDrainClientTests(unittest.TestCase):
    def test_drain_immediate_no_wait_and_wire_headers(self) -> None:
        opener = _StubOpener([_drain_resp(reason="release", by="ops"), _drain_resp(in_flight=2)])
        res = worker_drain.drain_and_wait(BASE_URL, TOKEN, reason="release", requested_by="ops", opener=opener, monotonic=lambda: 0.0)
        self.assertEqual((res["ok"], res["drained"], res["in_flight_jobs"], res["waited"], res["polls"]), (True, True, 0, False, 0))
        req, timeout = opener.requests[0]
        self.assertEqual((req.full_url, req.get_method(), timeout), (f"{BASE_URL}/worker/drain", "POST", 15.0))
        self.assertEqual((req.get_header("Authorization"), req.get_header("Content-type"), req.get_header("Content-length"), req.get_header("Transfer-encoding"), "Authorization" in req.headers), (f"Bearer {TOKEN}", "application/json", str(len(req.data)), None, False))
        self.assertEqual(json.loads(req.data.decode("utf-8")), {"reason": "release", "requested_by": "ops", "worker_id": "*"})
        no_wait = worker_drain.drain_and_wait(BASE_URL, TOKEN, wait=False, opener=opener)
        self.assertEqual((no_wait["ok"], no_wait["draining"], no_wait["drained"], no_wait["in_flight_jobs"], no_wait["waited"], len(opener.requests)), (True, True, False, 2, False, 2))

    def test_drain_polls_until_zero_timeout_cleared_and_replaced(self) -> None:
        now, sleeps = [10.0], []
        opener = _StubOpener([_drain_resp(in_flight=2), _FakeResp(_status(in_flight=1, drained=False)), _FakeResp(_status(in_flight=0, drained=True))])
        res = worker_drain.drain_and_wait(BASE_URL, TOKEN, timeout_seconds=10.0, poll_interval_seconds=2.5, opener=opener, sleep=lambda s: (sleeps.append(s), now.__setitem__(0, now[0] + s)), monotonic=lambda: now[0])
        self.assertEqual((res["drained"], res["in_flight_jobs"], res["waited"], res["polls"], res["elapsed_seconds"], sleeps), (True, 0, True, 2, 2.5, [2.5]))
        short_opener = _StubOpener([_drain_resp(in_flight=1), _FakeResp(_status(in_flight=0, drained=True))])
        short_res = worker_drain.drain_and_wait(BASE_URL, TOKEN, timeout_seconds=0.5, poll_interval_seconds=2.0, opener=short_opener, sleep=lambda _s: self.fail("should not sleep"), monotonic=lambda: 0.0)
        self.assertEqual((short_res["drained"], short_res["polls"], short_opener.requests[1][1]), (True, 1, 0.5))
        now2, sleeps2 = [0.0], []
        with self.assertRaisesRegex(worker_drain.WorkerDrainError, r"timed out.*2 in-flight"):
            worker_drain.drain_and_wait(BASE_URL, TOKEN, timeout_seconds=3.0, poll_interval_seconds=2.0, opener=_StubOpener([_drain_resp(in_flight=3), _FakeResp(_status(in_flight=2, drained=False)), _FakeResp(_status(in_flight=2, drained=False))]), sleep=lambda s: (sleeps2.append(s), now2.__setitem__(0, now2[0] + s)), monotonic=lambda: now2[0])
        self.assertEqual(sleeps2, [2.0, 1.0])
        bad_status = _status(in_flight=0, drained=True, workers=[{"worker_id": "w1"}])
        self.assertRaisesRegex(worker_drain.WorkerDrainError, "invalid response payload", worker_drain.drain_and_wait, BASE_URL, TOKEN, timeout_seconds=5.0, opener=_StubOpener([_drain_resp(in_flight=1), _FakeResp(bad_status)]), monotonic=lambda: 0.0)
        for wid, status_obj in (
            ("*", _status(global_draining=False, in_flight=1, drained=False, draining_workers=[])),
            ("*", _status(global_draining=True, in_flight=0, drained=True, draining_workers=[_marker("*", reason="other", by="bob", at=99.0)])),
            ("w1", _status(global_draining=True, in_flight=0, drained=True, workers=[{"worker_id": "w1", "draining": True, "in_flight_jobs": 0, "drained": True}], draining_workers=[_marker("*")])),
        ):
            t = [0.0]
            with self.assertRaisesRegex(worker_drain.WorkerDrainError, r"cleared or replaced"):
                worker_drain.drain_and_wait(BASE_URL, TOKEN, worker_id=wid, timeout_seconds=10.0, poll_interval_seconds=1.0, opener=_StubOpener([_drain_resp(wid, in_flight=1), _FakeResp(status_obj)]), sleep=lambda s, _t=t: _t.__setitem__(0, _t[0] + s), monotonic=lambda _t=t: _t[0])
        now3 = [0.0]
        slow_opener = mock.Mock(open=lambda req, timeout=0.0: _drain_resp(in_flight=1) if req.full_url.endswith("/worker/drain") else (now3.__setitem__(0, now3[0] + 5.0) or _FakeResp(_status(in_flight=0, drained=True), on_read=lambda _n: self.fail("should not read body after header timeout"))))
        with self.assertRaisesRegex(worker_drain.WorkerDrainError, r"timed out"):
            worker_drain.drain_and_wait(BASE_URL, TOKEN, timeout_seconds=3.0, poll_interval_seconds=1.0, opener=slow_opener, sleep=lambda s: now3.__setitem__(0, now3[0] + s), monotonic=lambda: now3[0])
        now4 = [0.0]
        trickle = _FakeResp(_status(in_flight=0, drained=True), on_read=lambda _n: (now4.__setitem__(0, now4[0] + 2.0), 1)[1])
        with self.assertRaisesRegex(worker_drain.WorkerDrainError, r"timed out"):
            worker_drain.drain_and_wait(BASE_URL, TOKEN, timeout_seconds=3.0, opener=_StubOpener([_drain_resp(in_flight=1), trickle]), monotonic=lambda: now4[0])
        with self.assertRaisesRegex(worker_drain.WorkerDrainError, r"timed out after 0s.*1 in-flight"):
            worker_drain.drain_and_wait(BASE_URL, TOKEN, timeout_seconds=0.0, opener=_StubOpener([_drain_resp(in_flight=1)]), sleep=lambda _s: self.fail("should not sleep"))
        self.assertRaisesRegex(worker_drain.WorkerDrainError, r"timed out", worker_drain.fetch_worker_status, BASE_URL, TOKEN, opener=mock.Mock(open=lambda *_a, **_kw: self.fail("should not open past deadline")), _deadline=1.0, _monotonic=iter([0.5, 1.5]).__next__)
        conn_opener = worker_drain._build_deadline_opener(1.0, iter([2.0]).__next__)
        self.assertRaisesRegex(urlerror.URLError, "deadline exceeded", conn_opener.open, urlrequest.Request("http://127.0.0.1:9/worker/status"), timeout=5.0)
        mt, retry_opener = [0.0], worker_drain._build_deadline_opener(1.0, lambda: mt[0])
        with mock.patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 9)), (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 10))]), mock.patch("socket.socket") as sock_cls:
            sock_cls.return_value.connect.side_effect = lambda _sa: (mt.__setitem__(0, 2.0), (_ for _ in ()).throw(OSError("refused")))
            self.assertRaisesRegex(urlerror.URLError, "deadline exceeded", retry_opener.open, urlrequest.Request("http://127.0.0.1:9/worker/status"), timeout=5.0)
            self.assertEqual(sock_cls.return_value.connect.call_count, 1)
        with mock.patch("socket.getaddrinfo", return_value=[(socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("::1", 9)), (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 9))]), mock.patch("socket.socket", side_effect=[OSError("eafnosupport"), OSError("refused")]):
            self.assertRaisesRegex(urlerror.URLError, "refused", worker_drain._build_deadline_opener(1.0, lambda: 0.0).open, urlrequest.Request("http://127.0.0.1:9/worker/status"), timeout=5.0)
        gate = threading.Event()
        with mock.patch("socket.getaddrinfo", side_effect=lambda *_a: gate.wait(5.0)):
            self.assertRaisesRegex(urlerror.URLError, "deadline exceeded", worker_drain._build_deadline_opener(time.monotonic() + 0.05, time.monotonic).open, urlrequest.Request("http://127.0.0.1:9/worker/status"), timeout=5.0)
        gate.set()
        s1, s2 = socket.socketpair()
        with s1, s2:
            s2.sendall(b"HTTP/1.1 200 OK\r\nX-A: 1\r\n")
            hdr_t, hresp = [0.0], http.client.HTTPResponse(s1)
            hresp.fp = io.BufferedReader(worker_drain._DeadlineRawIO(hresp.fp.detach(), s1, 1.0, lambda: (hdr_t.__setitem__(0, hdr_t[0] + 2.0), hdr_t[0])[1]))
            try: self.assertRaises(TimeoutError, hresp.begin)  # noqa: E701
            finally: hresp.close()  # noqa: E701

    def test_specific_worker_drain_resume_and_fail_closed_status(self) -> None:
        now, w_mark = [0.0], _marker("mac-mini-1", reason="upgrade", by="ops")
        opener = _StubOpener([
            _drain_resp("mac-mini-1", in_flight=1, reason="upgrade", by="ops"),
            _FakeResp(_status(global_draining=False, in_flight=1, drained=False, workers=[{"worker_id": "mac-mini-1", "draining": True, "in_flight_jobs": 1, "drained": False}], draining_workers=[w_mark])),
            _FakeResp(_status(global_draining=False, in_flight=0, drained=False, workers=[{"worker_id": "mac-mini-1", "draining": True, "in_flight_jobs": 0, "drained": True}], draining_workers=[w_mark])),
            _FakeResp({"ok": True, "worker_id": "mac-mini-1", "draining": False, "in_flight_jobs": 0}),
            _FakeResp({"ok": True, "worker_id": "mac-mini-1", "draining": True, "in_flight_jobs": 0}),
        ])
        res = worker_drain.drain_and_wait(BASE_URL, TOKEN, worker_id="mac-mini-1", reason="upgrade", requested_by="ops", timeout_seconds=10.0, poll_interval_seconds=1.0, opener=opener, sleep=lambda s: now.__setitem__(0, now[0] + s), monotonic=lambda: now[0])
        self.assertEqual((res["worker_id"], res["drained"], res["polls"]), ("mac-mini-1", True, 2))
        self.assertEqual(worker_drain.request_worker_resume(BASE_URL, TOKEN, worker_id="mac-mini-1", opener=opener)["draining"], False)
        self.assertEqual(worker_drain.request_worker_resume(BASE_URL, TOKEN, worker_id="mac-mini-1", opener=opener)["draining"], True)
        self.assertRaisesRegex(worker_drain.WorkerDrainError, "invalid response payload", worker_drain.request_worker_resume, BASE_URL, TOKEN, worker_id="*", opener=_StubOpener([_FakeResp({"ok": True, "worker_id": "*", "draining": True, "in_flight_jobs": 0})]))
        self.assertEqual(worker_drain.is_target_drained(_status(global_draining=False, in_flight=0, drained=False, workers=[], draining_workers=[_marker("w-new")]), worker_id="w-new"), (True, 0))
        self.assertEqual(worker_drain.is_target_drained(_status(global_draining=False, in_flight=1, drained=False, workers=[], draining_workers=[_marker("w-new")]), worker_id="w-new"), (False, 1))
        other_busy, w_ok = {"worker_id": "w-other", "draining": False, "in_flight_jobs": 2, "drained": False}, {"worker_id": "w1", "draining": True, "in_flight_jobs": 0, "drained": True}
        self.assertEqual(worker_drain.is_target_drained(_status(global_draining=False, in_flight=2, drained=False, workers=[other_busy], draining_workers=[_marker("w-new")]), worker_id="w-new"), (True, 0))
        self.assertEqual(worker_drain.is_target_drained(_status(global_draining=False, in_flight=3, drained=False, workers=[other_busy], draining_workers=[_marker("w-new")]), worker_id="w-new"), (False, 1))
        self.assertEqual(worker_drain.is_target_drained(_status(global_draining=False, in_flight=1, drained=False, workers=[other_busy], draining_workers=[_marker("w-new")]), worker_id="w-new"), (False, 0))
        self.assertEqual(worker_drain.is_target_drained(_status(global_draining=False, in_flight=1, drained=False, workers=[w_ok, other_busy], draining_workers=[_marker("w1")]), worker_id="w1"), (False, 0))
        st_g, st_w = _status(in_flight=0, drained=True), _status(global_draining=False, in_flight=0, drained=False, workers=[w_ok], draining_workers=[_marker("w1")])
        for bad_payload, target in (
            ("not-a-dict", "*"), ({"global_draining": True, "drained": True, "in_flight_jobs": True}, "*"), ({"global_draining": True, "drained": True, "in_flight_jobs": 0}, "*"),
            ({**st_g, "schema": "wrong.v1"}, "*"), ({**st_g, "draining": False}, "*"), ({**st_g, "draining_workers": []}, "*"),
            ({**st_g, "workers": [{"worker_id": "w1", "in_flight_jobs": 1, "draining": True, "drained": False}]}, "*"), ({**st_g, "workers": [{"worker_id": "w1"}]}, "*"),
            ({**st_w, "drained": True}, "w1"), ({**st_w, "workers": "bad"}, "w1"), ({**st_w, "workers": [{"worker_id": "other"}]}, "w1"),
            ({**st_w, "draining_workers": [{"worker_id": ["unhashable"]}]}, "w1"), ({**st_w, "workers": [{**w_ok, "draining": False}]}, "w1"),
            ({**st_w, "workers": [{**w_ok, "drained": False}]}, "w1"), ({**st_w, "draining_workers": []}, "w1"), ({**st_w, "workers": [w_ok, w_ok]}, "w1"),
        ):
            self.assertFalse(worker_drain.is_target_drained(bad_payload, worker_id=target)[0])  # type: ignore[arg-type]
            if isinstance(bad_payload, dict):
                self.assertRaisesRegex(worker_drain.WorkerDrainError, "invalid response payload", worker_drain.fetch_worker_status, BASE_URL, TOKEN, opener=_StubOpener([_FakeResp(bad_payload)]))

    def test_security_redirects_https_json_limits_validation_and_redaction(self) -> None:
        self.assertGreaterEqual(worker_drain.MAX_RESPONSE_BYTES, 1_048_576)
        self.assertRaisesRegex(worker_drain.WorkerDrainError, "_NoRedirectHandler", worker_drain.request_worker_drain, BASE_URL, TOKEN, opener=urlrequest.build_opener())
        self.assertRaisesRegex(worker_drain.WorkerDrainError, "HTTP proxies", worker_drain.request_worker_drain, "HTTP://127.0.0.1:8080", TOKEN, allow_insecure_localhost=True, opener=urlrequest.build_opener(urlrequest.ProxyHandler({"http": "http://proxy.invalid:8080"}), worker._NoRedirectHandler()))
        with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://proxy.invalid:8080"}), mock.patch.object(worker_drain, "_build_deadline_opener", side_effect=lambda *a, _orig=worker_drain._build_deadline_opener, **kw: (self.assertFalse(any(isinstance(h, urlrequest.ProxyHandler) for h in _orig(*a, **kw).handlers)), _StubOpener([_drain_resp()]))[1]):
            worker_drain.request_worker_drain("HTTP://127.0.0.1:8080", TOKEN, allow_insecure_localhost=True)
        self.assertRaisesRegex(worker_drain.WorkerDrainError, "incomplete response body", worker_drain.request_worker_drain, BASE_URL, TOKEN, opener=_StubOpener([_FakeResp(_drain_resp()._bio.getvalue(), headers={"Content-Length": "999"})]))
        for err in (worker.WorkerControlPlaneError("redirect", status_code=302), urlerror.HTTPError(f"{BASE_URL}/worker/drain", 302, f"Found {TOKEN}", {}, io.BytesIO(b"")), _FakeResp(b"{}", status=302)):
            with self.assertRaisesRegex(worker_drain.WorkerDrainError, "redirect") as ctx:
                worker_drain.request_worker_drain(BASE_URL, TOKEN, opener=_StubOpener([err]))
            self.assertNotIn(TOKEN, str(ctx.exception))
        for bad_url in ("http://gate.example.com", "http://127.0.0.1:8080", f"{BASE_URL}?", f"{BASE_URL}#"):
            self.assertRaises(worker_drain.WorkerDrainError, worker_drain.request_worker_drain, bad_url, TOKEN)
        self.assertTrue(worker_drain.request_worker_resume("http://127.0.0.1:8080", TOKEN, allow_insecure_localhost=True, opener=_StubOpener([_FakeResp({"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})]))["ok"])
        ok_d = {"ok": True, "draining": True, "in_flight_jobs": 0, "drained": True, **_marker("*")}
        for bad_body in (
            b"x" * (worker_drain.MAX_RESPONSE_BYTES + 1), b"not-json", b"[1, 2]", b'{"ok": true, "ok": false}', b'{"ok": true, "in_flight_jobs": NaN}',
            json.dumps({**ok_d, "in_flight_jobs": 1}).encode(), json.dumps({**ok_d, "reason": "bad\nline"}).encode(),
            json.dumps({**ok_d, "requested_by": "other-op"}).encode(), json.dumps({**ok_d, "requested_at": True}).encode(),
            f'{{"ok":true,"worker_id":"*","draining":true,"reason":"","requested_at":{"9" * 400},"requested_by":"operator","in_flight_jobs":0,"drained":true}}'.encode(),
        ):
            self.assertRaises(worker_drain.WorkerDrainError, worker_drain.request_worker_drain, BASE_URL, TOKEN, opener=_StubOpener([_FakeResp(bad_body)]))
        for exc_obj in (urlerror.URLError(f"proxy failed with Bearer {TOKEN}"), urlerror.HTTPError(f"{BASE_URL}/worker/drain", 401, f"Unauthorized {TOKEN}", {}, io.BytesIO(TOKEN.encode())), ValueError(f"bad redirect Location with {TOKEN}")):
            with self.assertRaises(worker_drain.WorkerDrainError) as ctx:
                worker_drain.request_worker_drain(BASE_URL, TOKEN, opener=_StubOpener([exc_obj]))
            self.assertNotIn(TOKEN, str(ctx.exception))
        for bad_kw in ({"worker_id": ""}, {"worker_id": "../evil"}, {"worker_id": "bad..id"}, {"worker_id": "bad id"}, {"worker_id": "-leading"}, {"reason": "a" * 257}, {"reason": "bad\nline"}, {"requested_by": "b" * 129}):
            self.assertRaises(worker_drain.WorkerDrainError, worker_drain.request_worker_drain, BASE_URL, TOKEN, **bad_kw)  # type: ignore[arg-type]
        for bad_num in (True, False, -1.0, math.nan, math.inf, 10**400, 1e308, worker_drain.MAX_TIMEOUT_SECONDS + 1.0):
            self.assertRaises(worker_drain.WorkerDrainError, worker_drain.drain_and_wait, BASE_URL, TOKEN, timeout_seconds=bad_num)
            self.assertRaises(worker_drain.WorkerDrainError, worker_drain.drain_and_wait, BASE_URL, TOKEN, poll_interval_seconds=bad_num)
        self.assertRaises(worker_drain.WorkerDrainError, worker_drain.drain_and_wait, BASE_URL, TOKEN, poll_interval_seconds=0.0)

    def test_resolve_connection_env_fleet_and_malformed_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, env_path = Path(tmp), Path(tmp) / ".config/code-mower/worker.env"
            env_path.parent.mkdir(parents=True, mode=0o700)
            (home / ".config/code-mower/fleet.json").write_text(json.dumps({"cloud_gate_url": BASE_URL}), encoding="utf-8")
            self.assertEqual(worker_drain.resolve_drain_connection(env={"CODE_MOWER_WORKER_TOKEN": TOKEN}, home=home), (BASE_URL, TOKEN))
            env_path.write_text(f"CODE_MOWER_WORKER_TOKEN={TOKEN}\nCODE_MOWER_CLOUD_GATE_URL={BASE_URL}\n", encoding="utf-8")
            os.chmod(env_path, 0o600)
            self.assertEqual(worker_drain.resolve_drain_connection(env={}, home=home), (BASE_URL, TOKEN))
            self.assertRaises(worker_drain.WorkerDrainError, worker_drain.resolve_drain_connection, control_plane_url="https://[invalid", env_file=env_path, env={}, home=home)
            self.assertRaises(worker_drain.WorkerDrainError, worker_drain.resolve_drain_connection, control_plane_url="   ", env_file=env_path, env={}, home=home)
            os.chmod(env_path, 0o644)
            self.assertRaisesRegex(worker_drain.WorkerDrainError, "unsafe owner/mode", worker_drain.resolve_drain_connection, env_file=env_path, env={}, home=home)

    def test_cas_payload_backcompat_409_conflict_and_validation(self) -> None:
        tok, did, did_other = "a1b2c3d4e5f60718293a4b5c6d7e8f90", "0123456789abcdef", "fedcba9876543210"
        d_tok = _FakeResp({"ok": True, "draining": True, "in_flight_jobs": 0, "drained": True, "drain_token": tok, "drain_id": did, **_marker("*", reason="r1", by="ops")})
        opener = _StubOpener([
            _drain_resp(reason="r1", by="ops"),
            d_tok,
            _FakeResp({"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0}),
            _FakeResp({"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0}),
        ])
        r0 = worker_drain.drain_and_wait(BASE_URL, TOKEN, reason="r1", requested_by="ops", opener=opener)
        r1 = worker_drain.drain_and_wait(BASE_URL, TOKEN, reason="r1", requested_by="ops", if_not_draining=True, opener=opener)
        self.assertEqual(("drain_token" in r0, "drain_id" in r0, r1["drain_token"], r1["drain_id"]), (False, False, tok, did))
        worker_drain.request_worker_resume(BASE_URL, TOKEN, opener=opener)
        worker_drain.request_worker_resume(BASE_URL, TOKEN, expected_reason="", expected_requested_by="ops", expected_drain_token=tok, opener=opener)
        bodies = [json.loads(req.data.decode("utf-8")) for req, _ in opener.requests]
        self.assertNotIn("if_not_draining", bodies[0])
        self.assertEqual(bodies[1]["if_not_draining"], True)
        self.assertEqual(bodies[2], {"worker_id": "*"})
        self.assertEqual(bodies[3], {"expected_drain_token": tok, "expected_reason": "", "expected_requested_by": "ops", "worker_id": "*"})
        for bad_tok in ("", "bad token", 123, None):
            bad_resp = _FakeResp({"ok": True, "draining": True, "in_flight_jobs": 0, "drained": True, "drain_token": bad_tok, "drain_id": did, **_marker("*")})
            self.assertRaisesRegex(worker_drain.WorkerDrainError, "invalid response payload", worker_drain.request_worker_drain, BASE_URL, TOKEN, opener=_StubOpener([bad_resp]))
        # Conditional acquisition (if_not_draining=True) requires both drain_token and drain_id from server.
        self.assertRaisesRegex(worker_drain.WorkerDrainError, "invalid response payload", worker_drain.request_worker_drain, BASE_URL, TOKEN, if_not_draining=True, opener=_StubOpener([_drain_resp()]))
        self.assertRaisesRegex(worker_drain.WorkerDrainError, "invalid response payload", worker_drain.request_worker_drain, BASE_URL, TOKEN, if_not_draining=True, opener=_StubOpener([_FakeResp({"ok": True, "draining": True, "in_flight_jobs": 0, "drained": True, "drain_token": tok, **_marker("*")})]))
        # Failed waits preserve acquired drain_token on WorkerDrainError for safe CAS cleanup without leaking it in str(exc),
        # and abort immediately if polled drain_id changes (same reason/requested_by/requested_at ABA replacement).
        d_inflight = lambda: _FakeResp({"ok": True, "draining": True, "in_flight_jobs": 1, "drained": False, "drain_token": tok, "drain_id": did, **_marker("*")})  # noqa: E731
        with self.assertRaises(worker_drain.WorkerDrainError) as ctx_to:
            worker_drain.drain_and_wait(BASE_URL, TOKEN, if_not_draining=True, timeout_seconds=0.0, opener=_StubOpener([d_inflight()]))
        self.assertEqual((ctx_to.exception.drain_token, tok in str(ctx_to.exception)), (tok, False))
        with self.assertRaises(worker_drain.WorkerDrainError) as ctx_poll:
            worker_drain.drain_and_wait(BASE_URL, TOKEN, if_not_draining=True, timeout_seconds=5.0, opener=_StubOpener([d_inflight(), _FakeResp(b"{}", status=503)]), monotonic=lambda: 0.0)
        self.assertEqual((ctx_poll.exception.drain_token, ctx_poll.exception.status_code, tok in str(ctx_poll.exception)), (tok, 503, False))
        for replaced_marker in ({**_marker("*"), "drain_id": did_other}, {**_marker("*"), "drain_id": ""}, _marker("*")):
            with self.assertRaisesRegex(worker_drain.WorkerDrainError, "cleared or replaced") as ctx_rep:
                worker_drain.drain_and_wait(BASE_URL, TOKEN, if_not_draining=True, timeout_seconds=5.0, opener=_StubOpener([d_inflight(), _FakeResp(_status(in_flight=0, drained=True, draining_workers=[replaced_marker]))]), monotonic=lambda: 0.0)
            self.assertEqual(ctx_rep.exception.drain_token, tok)
        ok_wait = worker_drain.drain_and_wait(BASE_URL, TOKEN, if_not_draining=True, timeout_seconds=5.0, opener=_StubOpener([d_inflight(), _FakeResp(_status(in_flight=0, drained=True, draining_workers=[{**_marker("*"), "drain_id": did}]))]), monotonic=lambda: 0.0)
        self.assertEqual((ok_wait["drained"], ok_wait["drain_id"], ok_wait["drain_token"]), (True, did, tok))
        for err in (urlerror.HTTPError(f"{BASE_URL}/worker/drain", 409, f"Conflict {TOKEN}", {}, io.BytesIO(TOKEN.encode())), _FakeResp(b"{}", status=409)):
            with self.assertRaises(worker_drain.WorkerDrainConflictError) as ctx_d:
                worker_drain.drain_and_wait(BASE_URL, TOKEN, if_not_draining=True, opener=_StubOpener([err]))
            self.assertEqual((ctx_d.exception.status_code, ctx_d.exception.drain_token, TOKEN in str(ctx_d.exception)), (409, None, False))
            with self.assertRaises(worker_drain.WorkerDrainConflictError) as ctx_r:
                worker_drain.request_worker_resume(BASE_URL, TOKEN, expected_reason="r1", expected_drain_token=tok, opener=_StubOpener([err]))
            self.assertEqual((ctx_r.exception.status_code, TOKEN in str(ctx_r.exception)), (409, False))
        # GET /worker/status 409 stays plain WorkerDrainError (not conflict subclass).
        with self.assertRaises(worker_drain.WorkerDrainError) as ctx_s:
            worker_drain.fetch_worker_status(BASE_URL, TOKEN, opener=_StubOpener([_FakeResp(b"{}", status=409)]))
        self.assertNotIsInstance(ctx_s.exception, worker_drain.WorkerDrainConflictError)
        for bad_flag in (1, "true", None):
            self.assertRaises(worker_drain.WorkerDrainError, worker_drain.request_worker_drain, BASE_URL, TOKEN, if_not_draining=bad_flag)  # type: ignore[arg-type]
            self.assertRaises(worker_drain.WorkerDrainError, worker_drain.drain_and_wait, BASE_URL, TOKEN, if_not_draining=bad_flag)  # type: ignore[arg-type]
        for bad_kw in ({"expected_reason": 123}, {"expected_reason": "bad\nline"}, {"expected_reason": "a" * 257}, {"expected_requested_by": "b" * 129}, {"expected_drain_token": ""}, {"expected_drain_token": "bad tok"}, {"expected_drain_token": 123}):
            self.assertRaises(worker_drain.WorkerDrainError, worker_drain.request_worker_resume, BASE_URL, TOKEN, **bad_kw)  # type: ignore[arg-type]

if __name__ == "__main__": unittest.main()  # noqa: E701

"""CLI entrypoint for ``python -m code_mower.managed_reviewer``."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import http.client
import os

from code_mower.managed_reviewer.server import DEFAULT_PORT, ManagedReviewerConfig, parse_port, run_server

HEALTHCHECK_ENDPOINTS = ("/livez", "/readyz")


def run_healthcheck(*, host: str = "127.0.0.1", port: int, endpoint: str = "/livez", timeout: float = 3.0) -> bool:
    if endpoint not in HEALTHCHECK_ENDPOINTS:
        raise ValueError(f"invalid healthcheck endpoint: {endpoint!r}")
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", endpoint)
        return (r := conn.getresponse()).status == 200 and r.read() is not None
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def _resolve_healthcheck_host(cli_host: str | None) -> str:
    raw = (cli_host if cli_host is not None else os.environ.get("CODE_MOWER_MANAGED_REVIEWER_HOST", "")).strip()
    if raw in {"", "0.0.0.0", "*"}:
        return "127.0.0.1"
    return "::1" if raw in {"::", "[::]"} else raw.strip("[]")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m code_mower.managed_reviewer")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve")
    hc = sub.add_parser("healthcheck")
    hc.add_argument("--endpoint", choices=HEALTHCHECK_ENDPOINTS, default="/livez")
    hc.add_argument("--host", default=None)
    hc.add_argument("--port", default=None)
    hc.add_argument("--timeout", type=float, default=3.0)
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "serve":
        return run_server(ManagedReviewerConfig.from_env())
    port = parse_port(args.port if args.port is not None else os.environ.get("PORT", str(DEFAULT_PORT)))
    return 0 if run_healthcheck(host=_resolve_healthcheck_host(args.host), port=port, endpoint=args.endpoint, timeout=args.timeout) else 1


if __name__ == "__main__":
    raise SystemExit(main())

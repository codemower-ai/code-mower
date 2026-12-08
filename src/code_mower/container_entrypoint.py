"""Fail-closed Linux container entrypoint that hydrates ``*_FILE`` runtime secrets."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import os
import signal
import subprocess
import sys
import threading
from typing import Any

from .doctor_checks.container import (
    ContainerSecretHydrationError,
    hydrate_container_secret_env,
)

ExecvpeFn = Callable[[str, list[str], Mapping[str, str]], Any]
RunFn = Callable[..., subprocess.CompletedProcess[Any]]


def _run_standby(
    hydrated_env: Mapping[str, str],
    *,
    run: RunFn = subprocess.run,
    wait_event: threading.Event | None = None,
    install_signals: bool = True,
) -> int:
    stop = wait_event if wait_event is not None else threading.Event()
    if install_signals:
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda _s, _f: stop.set())

    completed = run(
        [sys.executable, "-m", "code_mower.cli", "doctor", "--container", "--offline"],
        env=dict(hydrated_env),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if completed.returncode != 0:
        if completed.stdout:
            sys.stderr.write(completed.stdout)
        if completed.stderr:
            sys.stderr.write(completed.stderr)
        return int(completed.returncode)
    if completed.stdout:
        sys.stdout.write(completed.stdout)
    stop.wait()
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    execvpe: ExecvpeFn = os.execvpe,
    run: RunFn = subprocess.run,
    wait_event: threading.Event | None = None,
    install_signals: bool = True,
) -> int:
    try:
        hydrated_env, _hydrated_targets = hydrate_container_secret_env(environ)
    except ContainerSecretHydrationError as exc:
        sys.stderr.write(f"code-mower container entrypoint error: {exc}\n")
        return 2

    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--standby"]:
        return _run_standby(
            hydrated_env,
            run=run,
            wait_event=wait_event,
            install_signals=install_signals,
        )

    if args and args[0] == "--":
        if len(args) < 2:
            sys.stderr.write(
                "code-mower container entrypoint error: missing command after '--'\n"
            )
            return 2
        execvpe(args[1], args[1:], hydrated_env)
        return 0

    cli_args = args if args else ["doctor", "--container"]
    execvpe(
        sys.executable,
        [sys.executable, "-m", "code_mower.cli", *cli_args],
        hydrated_env,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

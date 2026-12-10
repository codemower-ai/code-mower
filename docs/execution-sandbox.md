# Execution-Capable Read-Only Audit Sandbox

Read-only audit lanes fall back to static inspection when a runner lacks a
pre-installed toolchain or writable temp directory. `code_mower.execution_sandbox`
provides environment hygiene, venv health verification, and a reproducible
container-layer generator to pair with an enforced OS/container isolation boundary.

## Enforced Isolation vs Defense-in-Depth Helpers

Environment variables alone are **advisory only**: untrusted PR test code can
ignore `PIP_NO_INDEX`, `UV_OFFLINE`, `npm_config_offline`,
`PYTHONDONTWRITEBYTECODE`, `TMPDIR`, or `HOME`, open sockets, or write to any
writable path. Before running untrusted PR tests, enforce isolation at the OS,
container, or VM layer:

- **Enforced boundary (required):** Run tests in a non-root container/VM with
  `--network=none`, `--read-only`, `--cap-drop=ALL`,
  `--security-opt=no-new-privileges:true`, read-only worktree/venv mounts
  (`:ro`, or owned by a separate UID like `root` so the runtime UID cannot
  `chmod +w`), and bounded `--tmpfs /tmp:rw,noexec,nosuid,size=256m`. Note that
  `noexec` prevents executing untrusted binaries in `/tmp`; test modules that
  synthesize executable helper scripts in `TMPDIR` (such as
  `tests/test_devin_builder_lane.py` and `tests/test_init_actionlint.py`)
  should either be excluded/reported as skipped under `noexec` or run in a
  dedicated non-`noexec` container tmpfs strictly inside `--network=none
  --read-only --cap-drop=ALL --security-opt=no-new-privileges:true`.
- **Env allowlist (`build_sandbox_env`):** Builds a fresh env with only safe
  locale/terminal keys (`LANG`, `LC_ALL`, `TZ`, `TERM`), minimal `PATH`, and
  per-run `0o700` temp/home/cache dirs outside the worktree — never copying
  `os.environ` (`GITHUB_TOKEN`, `GH_TOKEN`, API keys, `AWS_*`, `SSH_AUTH_SOCK`).
  Sets `PYTHONDONTWRITEBYTECODE=1`, `PYTHONNOUSERSITE=1`, `PIP_NO_INDEX=1`,
  `PIP_DISABLE_PIP_VERSION_CHECK=1`, `UV_OFFLINE=1`, and
  `npm_config_offline=true` when `allow_network=False`.
- **Strict read-only check (`verify_readonly_sandbox`):** Fails closed without
  executing Python if any directory/file in the venv has write bits, if
  symlinks escape or target writable files, or if entries on a writable mount
  are owned by the runtime UID.

## Provisioning the Pinned Audit Manifest & Venv

Generate a pinned dependency manifest from a **trusted default-branch checkout**
(never a PR checkout) before provisioning a venv or running `docker build`:

```bash
uv pip compile pyproject.toml --extra test -o requirements-audit.txt
# Or: python3.12 -m pip freeze > requirements-audit.txt
```

On a local Linux/macOS host, build the venv as a separate owner outside the
runner work directory and strip all write bits:

```bash
sudo python3.12 -m venv /opt/code-mower/audit-venv
sudo /opt/code-mower/audit-venv/bin/python -m pip install --no-cache-dir -r requirements-audit.txt
sudo chown -R root:root /opt/code-mower/audit-venv   # Linux (use root:wheel on macOS)
sudo chmod -R a-w /opt/code-mower/audit-venv
```

On macOS, `verify_readonly_sandbox()` checks both the interpreter target and
the base Python installation declared in `pyvenv.cfg` (`home`, `base-prefix`,
`base-exec-prefix`), because even a copied interpreter loads its standard
library from that base installation. Ensure the base Python installation itself
is not owned by or writable by the audit runtime user — use a `root:wheel`-owned
Python installation (for example, `/Library/Frameworks/Python.framework`), run
audit tests under a dedicated unprivileged user distinct from the Homebrew
owner, or execute inside a container with a read-only mount.

Run the orchestrator snippet below under the **trusted host/runner `code-mower`
Python installation** (for example installed via `pipx install code-mower` or
`pip install code-mower` in the runner's trusted control environment — never
imported from the untrusted PR checkout). It verifies health
(`code_mower.executionSandboxHealth.v1`) and launches focused, offline-compatible
unit tests in a subprocess using `/opt/code-mower/audit-venv/bin/python` against
the checked-out PR source (`PYTHONPATH` imports `src/` without installing
untrusted PR code into the read-only venv). Exclude and report as unavailable any
tests that invoke `pip wheel` / network / writable build paths
(`tests/test_lineage_producer_artifacts.py`) or synthesize executable `TMPDIR`
helper scripts under `noexec` (`tests/test_devin_builder_lane.py`,
`tests/test_init_actionlint.py`):

```python
from pathlib import Path
import subprocess
from code_mower.execution_sandbox import build_sandbox_env, verify_readonly_sandbox

audit_venv = Path("/opt/code-mower/audit-venv")
report = verify_readonly_sandbox(audit_venv)
assert report.healthy, report.issues
plan = build_sandbox_env(Path("/workspace"), readonly_venv=audit_venv)  # omits tmp_root -> resolved system temp dir
try:
    env = {**plan.env, "PYTHONPATH": str(plan.worktree_root / "src")}
    subprocess.run([str(audit_venv / "bin" / "python"), "-m", "unittest", "tests/test_execution_sandbox.py"], cwd=plan.worktree_root, env=env, check=True)
finally:
    plan.cleanup()
```

## Linux Container Runtime Layer

For the non-root Linux container runtime ([Linux Container Runtime](linux-container-runtime.md)),
place your trusted `requirements-audit.txt` in the build context and render a
non-root (`10001:10001`), read-only `/opt/audit-venv` layer snippet (`python_version`
in `3.12`/`3.13`/`3.14`, `node_major` in `20`/`22`/`None`, safe relative `requirements_file`):

```python
from code_mower.execution_sandbox import render_sandbox_dockerfile_snippet
print(render_sandbox_dockerfile_snippet(python_version="3.12", node_major=22))
```

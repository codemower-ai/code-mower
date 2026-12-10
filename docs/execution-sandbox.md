# Execution-Capable Read-Only Audit Sandbox

Read-only audit lanes fall back to static inspection when a runner lacks a
pre-installed language toolchain or writable temporary directory. The
`code_mower.execution_sandbox` module provides environment hygiene, venv health
verification, and a reproducible container-layer generator to pair with an
independently enforced OS/container isolation boundary.

## Enforced Isolation vs Defense-in-Depth Helpers

Environment variables alone are **advisory only**: arbitrary test code from an
untrusted PR can ignore `PIP_NO_INDEX`, `UV_OFFLINE`, `npm_config_offline`,
`PYTHONDONTWRITEBYTECODE`, `TMPDIR`, or `HOME`, open outbound network sockets,
or write to any host path permitted by the OS user. Before executing untrusted
PR tests, you **must** enforce isolation at the OS/container/VM boundary:

- **Enforced filesystem & network boundary (required):** Run test execution
  inside a non-root container or VM with `--network=none`, `--read-only`,
  `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`, read-only mounts
  for both the PR worktree and audit venv (`:ro`, or owned by a separate UID
  such as `root` so the runtime UID cannot `chmod +w`), and a bounded writable
  `--tmpfs /tmp:rw,noexec,nosuid,size=256m`.
- **Defense-in-depth env allowlist (`build_sandbox_env`):** Constructs a fresh
  environment containing only safe locale/terminal keys (`LANG`, `LC_ALL`, `TZ`,
  `TERM`), a minimal `PATH`, and per-run `0o700` temp/home/cache paths outside
  the worktree. It never copies `os.environ`, keeping `GITHUB_TOKEN`,
  `GH_TOKEN`, provider API keys, `AWS_*`, and `SSH_AUTH_SOCK` out of test
  subprocesses, and sets `PYTHONDONTWRITEBYTECODE=1`, `PYTHONNOUSERSITE=1`,
  `PIP_NO_INDEX=1`, `PIP_DISABLE_PIP_VERSION_CHECK=1`, `UV_OFFLINE=1`, and
  `npm_config_offline=true` when `allow_network=False`.
- **Strict read-only venv verification (`verify_readonly_sandbox`):** Fails
  closed (without executing Python) if any directory or regular file inside the
  venv has user/group/other write bits, if symlinks escape or target writable
  files, or if entries on a writable mount are owned by the runtime UID.

## Provisioning the Pinned Audit Manifest & Venv

Generate a pinned dependency manifest from a **trusted default-branch checkout**
(never from a PR checkout) before provisioning a runner venv or running
`docker build`:

```bash
uv pip compile pyproject.toml --extra test -o requirements-audit.txt
# Or export from a reviewed venv:
# python3.12 -m pip freeze > requirements-audit.txt
```

On a local Linux/macOS host, build the venv as a separate owner (e.g. `root`)
outside the runner work directory and strip all write bits:

```bash
sudo python3.12 -m venv /opt/code-mower/audit-venv
sudo /opt/code-mower/audit-venv/bin/python -m pip install --no-cache-dir -r requirements-audit.txt
sudo chown -R root:root /opt/code-mower/audit-venv
sudo chmod -R a-w /opt/code-mower/audit-venv
```

Verify health (`code_mower.executionSandboxHealth.v1`) and prepare the per-run
environment inside your isolated container/VM runner:

```python
from pathlib import Path
import subprocess
from code_mower.execution_sandbox import build_sandbox_env, verify_readonly_sandbox

report = verify_readonly_sandbox(Path("/opt/code-mower/audit-venv"))
assert report.healthy, report.issues
plan = build_sandbox_env(Path("/workspace"), readonly_venv=Path("/opt/code-mower/audit-venv"), tmp_root=Path("/tmp"))
try:
    subprocess.run(["python", "-m", "unittest", "discover", "-s", "tests"], cwd=plan.worktree_root, env=plan.env, check=True)
finally:
    plan.cleanup()
```

## Linux Container Runtime Layer

For the non-root Linux container runtime ([Linux Container Runtime](linux-container-runtime.md)),
place your trusted `requirements-audit.txt` in the build context and render a
non-root (`10001:10001`), read-only `/opt/audit-venv` layer snippet:

```python
from code_mower.execution_sandbox import render_sandbox_dockerfile_snippet
print(render_sandbox_dockerfile_snippet(python_version="3.12", node_major=22))
```

Supported values are strictly allowlisted (`python_version` in `3.12`/`3.13`/`3.14`,
`node_major` in `20`/`22`/`None`, and a safe relative `requirements_file`).

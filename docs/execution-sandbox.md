# Execution-Capable Read-Only Audit Sandbox

Read-only audit lanes fall back to static inspection when a runner lacks a
pre-installed language toolchain or writable temporary directory. The
`code_mower.execution_sandbox` module enables focused unit-test execution inside
read-only audit lanes without mutating the host, mutating the checked-out PR
worktree, leaking runner credentials, or allowing package-manager network egress.

## Security Boundary

- **Strict environment allowlist:** `build_sandbox_env` builds a fresh
  environment containing only safe locale/terminal keys (`LANG`, `LC_ALL`, `TZ`,
  `TERM`), a minimal `PATH`, and per-run sandbox paths. It never copies
  `os.environ`, preventing `GITHUB_TOKEN`, `GH_TOKEN`, provider API keys,
  `AWS_*`, or `SSH_AUTH_SOCK` from reaching untrusted PR test subprocesses.
- **Zero-egress defaults:** With `allow_network=False` (default), the sandbox
  sets `PIP_NO_INDEX=1`, `PIP_DISABLE_PIP_VERSION_CHECK=1`, `UV_OFFLINE=1`, and
  `npm_config_offline=true`.
- **No worktree or host writes:** Sets `PYTHONDONTWRITEBYTECODE=1`,
  `PYTHONNOUSERSITE=1`, and creates a per-run `0o700` directory outside the PR
  worktree for `TMPDIR`, `TEMP`, `TMP`, `HOME`, `PYTEST_DEBUG_TEMPROOT`,
  `RUFF_CACHE_DIR`, and `MYPY_CACHE_DIR`.
- **Fail-closed path validation:** Rejects relative paths, `..` traversal,
  symlinked worktrees/venvs/temp roots, and venvs or temp directories located
  inside the audited worktree.

## Local Self-Hosted Runner Setup

Provision a dedicated Python 3.12+ virtual environment outside the runner work
directory from a trusted default-branch dependency set, then lock it read-only:

```bash
python3.12 -m venv /opt/code-mower/audit-venv
/opt/code-mower/audit-venv/bin/python -m pip install --no-cache-dir -r requirements-audit.txt
chmod -R a-w /opt/code-mower/audit-venv
```

Never install dependencies from a PR checkout into the shared audit venv.

Verify health (`code_mower.executionSandboxHealth.v1`) and prepare a per-run
sandbox environment:

```python
from pathlib import Path
import subprocess
from code_mower.execution_sandbox import build_sandbox_env, verify_readonly_sandbox

report = verify_readonly_sandbox(Path("/opt/code-mower/audit-venv"))
assert report.healthy, report.issues

plan = build_sandbox_env(
    Path("/srv/runner/worktrees/pr-123"),
    readonly_venv=Path("/opt/code-mower/audit-venv"),
    tmp_root=Path("/srv/runner/sandbox-tmp"),
)
try:
    subprocess.run(
        ["python", "-m", "unittest", "discover", "-s", "tests"],
        cwd=plan.worktree_root, env=plan.env, check=True,
    )
finally:
    plan.cleanup()
```

## Linux Container Runtime Layer

For the non-root Linux container runtime ([Linux Container Runtime](linux-container-runtime.md)),
generate a reproducible read-only venv layer snippet (fixed UID/GID `10001:10001`):

```python
from code_mower.execution_sandbox import render_sandbox_dockerfile_snippet
print(render_sandbox_dockerfile_snippet(python_version="3.12", node_major=22))
```

Supported values are strictly allowlisted (`python_version` in `3.12`/`3.13`/`3.14`
and `node_major` in `20`/`22` or `None`). Run test containers with `--read-only`,
`--network=none`, `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`,
`-v /path/to/worktree:/workspace:ro`, and `--tmpfs /tmp:rw,noexec,nosuid,size=256m`.

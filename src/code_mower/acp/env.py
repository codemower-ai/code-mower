"""Strict allowlisted child-process environment builder for ACP runs.

Prevents reviewer runs from inheriting ambient auth tokens, unselected MCP
settings, or user home directories while reusing Code Mower's shared allowlist
helper from `code_mower.provider_runners.process`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shutil
import tempfile

from ..provider_runners.process import build_allowlisted_child_env
from .errors import AcpConfigError
from .models import AcpAgentDescriptor, AcpRunBinding

DEFAULT_ACP_ENV_ALLOWLIST = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "TMPDIR",
    "TEMP",
    "TMP",
    "SYSTEMROOT",
)


@dataclass
class PreparedAcpEnvironment:
    """Prepared isolated child environment plus any ephemeral home to clean up."""

    env: dict[str, str]
    home_dir: Path | None
    ephemeral_home_dir: Path | None

    def cleanup(self) -> None:
        if self.ephemeral_home_dir is not None:
            shutil.rmtree(self.ephemeral_home_dir, ignore_errors=True)
            self.ephemeral_home_dir = None


def prepare_acp_environment(
    descriptor: AcpAgentDescriptor,
    binding: AcpRunBinding,
) -> PreparedAcpEnvironment:
    """Build an isolated child environment for an ACP agent run.

    Rules:
    - Only baseline OS vars (`DEFAULT_ACP_ENV_ALLOWLIST`) plus explicitly
      declared `descriptor.env_refs`, `descriptor.auth_refs`, and
      `binding.extra_env_refs` are copied from the ambient environment.
    - Reviewer runs NEVER inherit ambient `HOME` / `XDG_*` directories: if
      `descriptor.preserve_ambient_home` is set on a reviewer run, fail closed.
      If `binding.isolated_home` is omitted, an ephemeral isolated home tree is
      created and removed on client close.
    """

    if binding.role == "reviewer" and descriptor.preserve_ambient_home:
        raise AcpConfigError(
            "reviewer runs cannot preserve ambient HOME/XDG state; "
            "use an isolated home directory instead"
        )

    allowlist: list[str] = list(DEFAULT_ACP_ENV_ALLOWLIST)
    for name in (*descriptor.env_refs, *descriptor.auth_refs, *binding.extra_env_refs):
        if name not in allowlist:
            allowlist.append(name)

    ephemeral_home: Path | None = None
    home_dir: Path | None = None
    home_env: dict[str, Path] | None = None
    preserve_ambient_home = False

    if binding.isolated_home is not None:
        home_dir = binding.isolated_home
        home_dir.mkdir(parents=True, exist_ok=True)
    elif binding.role == "reviewer" or not descriptor.preserve_ambient_home:
        ephemeral_home = Path(
            tempfile.mkdtemp(prefix=f"code-mower-acp-{binding.role}-")
        ).resolve()
        home_dir = ephemeral_home
    else:
        preserve_ambient_home = True

    if home_dir is not None:
        config_dir = home_dir / ".config"
        cache_dir = home_dir / ".cache"
        state_dir = home_dir / ".local" / "state"
        for subdir in (config_dir, cache_dir, state_dir):
            subdir.mkdir(parents=True, exist_ok=True)
        home_env = {
            "HOME": home_dir,
            "XDG_CONFIG_HOME": config_dir,
            "XDG_CACHE_HOME": cache_dir,
            "XDG_STATE_HOME": state_dir,
        }

    extra_env = dict(descriptor.static_env)
    if binding.role == "reviewer":
        for forbidden in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
            if forbidden in extra_env:
                if ephemeral_home is not None:
                    shutil.rmtree(ephemeral_home, ignore_errors=True)
                raise AcpConfigError(
                    f"static_env cannot override {forbidden} on reviewer runs; "
                    "set AcpRunBinding.isolated_home instead"
                )

    child_env = build_allowlisted_child_env(
        allowlist,
        extra_env=extra_env,
        home_env=home_env,
        preserve_ambient_home=preserve_ambient_home,
    )
    return PreparedAcpEnvironment(
        env=child_env,
        home_dir=home_dir,
        ephemeral_home_dir=ephemeral_home,
    )

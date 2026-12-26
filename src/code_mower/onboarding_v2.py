"""Read-only repository discovery and v2 cloud onboarding plans."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import policy_spec, security_templates
from .policy_profiles import POLICY_PROFILE_NAMES, POLICY_PROFILES, default_p2_round_limit_for_preset, resolve_policy_profile

ZERO_WORKFLOW_OBSOLETE_WORKFLOWS: frozenset[str] = frozenset({
    "code-mower-gate.yml", "code-mower-pr-ops.yml", "code-mower-agent-pr-labeler.yml",
    "codex-clear-stale.yml", "claude-clear-stale.yml",
    "codex-audit-labeler.yml", "claude-audit-labeler.yml",
    "needs-owner-notify.yml", "code-mower-fix-round-dispatch.yml", "audit-label-cleanup.yml",
    "hosted-bridge.yml", "weekly-status.yml", "code-mower-gate-health.yml",
    "local-audit-request.yml", "local-audit-publication.yml",
})

ZERO_WORKFLOW_LOCAL_CLI_AUDIT_WORKFLOWS: frozenset[str] = frozenset({
    "local-cli-audit.yml", "local-audit-request.yml", "local-audit-publication.yml",
})


@dataclass(frozen=True)
class RepoEnvironment:
    repo_root: str
    repo_slug: str
    default_branch: str
    ci_workflows: tuple[str, ...]
    available_clis: tuple[str, ...]
    has_legacy_config: bool
    has_policy_yml: bool
    legacy_workflows: tuple[str, ...]
    thin_workflows: tuple[str, ...] = ()
    has_security_md: bool = False
    has_root_security_policy: bool = False

    @property
    def has_legacy_workflows(self) -> bool:
        return bool(self.legacy_workflows)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _has_regular_ci_file(root: Path, parent_rel: str, filename_lower: str) -> bool:
    """Return True iff `parent_rel` under `root` has a non-symlink regular file matching `filename_lower`."""
    cur = root
    for part in Path(parent_rel).parts if parent_rel else ():
        cur = cur / part
        try:
            st = os.lstat(cur)
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return False
    try:
        with os.scandir(cur) as entries:
            return any(
                entry.name.lower() == filename_lower
                and not entry.is_symlink()
                and entry.is_file(follow_symlinks=False)
                for entry in entries
            )
    except OSError:
        return False


def _has_security_md(root: Path) -> bool:
    return _has_regular_ci_file(root, "docs", "security.md")


def _has_root_security_policy(root: Path) -> bool:
    return _has_regular_ci_file(root, "", "security.md") or _has_regular_ci_file(root, ".github", "security.md")


def _default_branch(root: Path, git_bin: str) -> str:
    def git(*args: str) -> str | None:
        try:
            result = subprocess.run([git_bin, "-C", str(root), *args], capture_output=True, text=True, timeout=5)
        except (OSError, UnicodeError, subprocess.SubprocessError):
            return None
        return result.stdout.removesuffix("\n") if result.returncode == 0 else None

    remote = git("symbolic-ref", "--short", "refs/remotes/origin/HEAD") or ""
    prefix, _, branch = remote.partition("/")
    if prefix == "origin" and branch and branch.isprintable() and not any(c.isspace() for c in branch):
        return branch
    for name in ("main", "master"):
        if git("show-ref", "--verify", "--quiet", f"refs/heads/{name}") is not None:
            return name
    return "main"


def detect_repo_environment(
    repo_root: str | Path, *, git_bin: str = "git", which: Callable[[str], str | None] = shutil.which,
) -> RepoEnvironment:
    """Inspect local Git refs, workflow files and executable paths without contacting GitHub."""
    from .init import _detect_github_repo_slug, _discover_pr_ci_workflows

    root = Path(repo_root).resolve()
    if not root.is_dir():
        raise ValueError(f"repo_root must be an existing directory: {root}")
    config, policy = root / "code-mower.yml", root / policy_spec.POLICY_SPEC_PATH
    workflows = root / ".github/workflows"
    legacy, thin, ci = [], [], ()
    if not workflows.parent.is_symlink() and not workflows.is_symlink() and workflows.is_dir():
        for path in sorted(workflows.iterdir()):
            if path.suffix.lower() not in {".yml", ".yaml"} or path.is_symlink() or not path.is_file():
                continue
            name = f"{path.stem.lower()}.yml"
            if name in ZERO_WORKFLOW_OBSOLETE_WORKFLOWS:
                legacy.append(path.relative_to(root).as_posix())
            elif name == "code-mower.yml":
                thin.append(path.relative_to(root).as_posix())
        managed = set(legacy + thin)
        ci = tuple(path for path in _discover_pr_ci_workflows(root, return_paths=True) if path not in managed)
    has_git = any((parent / ".git").exists() for parent in (root, *root.parents))
    return RepoEnvironment(
        repo_root=str(root),
        repo_slug=_detect_github_repo_slug(root, git_bin=git_bin) if has_git else "",
        default_branch=_default_branch(root, git_bin) if has_git else "main",
        ci_workflows=ci,
        available_clis=tuple(name for name in ("gh", "codex", "claude", "agy") if which(name)),
        has_legacy_config=not config.is_symlink() and config.is_file(),
        has_policy_yml=not policy.parent.is_symlink() and not policy.is_symlink() and policy.is_file(),
        legacy_workflows=tuple(legacy), thin_workflows=tuple(thin),
        has_security_md=_has_security_md(root),
        has_root_security_policy=_has_root_security_policy(root),
    )


@dataclass(frozen=True)
class ZeroGuessworkPlan:
    preset: str
    workflow_mode: str
    repo_slug: str
    default_branch: str
    policy_path: str
    policy_yml: str
    workflows_to_write: tuple[tuple[str, str], ...]
    workflows_to_prune: tuple[str, ...]
    next_steps: tuple[str, ...]
    security_md_path: str = security_templates.SECURITY_THREAT_MODEL_PATH
    security_md_status: str = "planned"
    security_md_content: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_zero_guesswork_plan(
    env: RepoEnvironment,
    *,
    preset: str = "team",
    workflow_mode: str = "zero_workflow",
    include_security_md: bool = True,
) -> ZeroGuessworkPlan:
    """Describe the proposed policy and workflow changes without applying them."""
    if not isinstance(env, RepoEnvironment):
        raise ValueError("env must be a RepoEnvironment")
    profile = resolve_policy_profile(default=preset)
    mode = workflow_mode.strip().lower() if isinstance(workflow_mode, str) else ""
    if mode != "zero_workflow":
        raise ValueError("workflow_mode must be zero_workflow")
    policy = policy_spec.render_policy_yml(
        preset=profile.name,
        p2_round_limit=None if profile.name == "solo" else default_p2_round_limit_for_preset(profile),
        gate_publisher="cloud_app",
    )
    if not include_security_md:
        security_md_status, security_md_content = "skipped", ""
    elif env.has_security_md:
        security_md_status, security_md_content = "exists", ""
    else:
        security_md_status = "planned"
        security_md_content = security_templates.render_security_threat_model(
            profile.name,
            repo_slug=env.repo_slug or None,
            has_root_security_policy=env.has_root_security_policy,
        )
    writes: tuple[tuple[str, str], ...] = ()
    prune = set(env.legacy_workflows).union(env.thin_workflows)
    if security_md_status == "planned":
        sec_ref = (
            f"and {security_templates.SECURITY_THREAT_MODEL_PATH}"
            if env.has_root_security_policy
            else f"(and {security_templates.SECURITY_THREAT_MODEL_PATH} if kept)"
        )
        commit = f"Commit {policy_spec.POLICY_SPEC_PATH} {sec_ref}" + (
            " and prune obsolete workflows" if prune else ""
        )
    else:
        commit = f"Commit {policy_spec.POLICY_SPEC_PATH}" + (" and prune obsolete workflows" if prune else "")
    shadow_note = (
        (
            "Review the generated docs/SECURITY.md Vulnerability Reporting before committing (configure a private "
            "reporting channel, or delete the generated docs/SECURITY.md before committing to keep an inherited "
            "GitHub organization security policy)",
        )
        if security_md_status == "planned" and not env.has_root_security_policy
        else ()
    )
    return ZeroGuessworkPlan(
        preset=profile.name, workflow_mode=mode, repo_slug=env.repo_slug,
        default_branch=env.default_branch, policy_path=policy_spec.POLICY_SPEC_PATH, policy_yml=policy,
        workflows_to_write=writes, workflows_to_prune=tuple(sorted(prune)),
        next_steps=(
            f"Install the Code Mower GitHub App on {env.repo_slug or 'this repository'}",
            *shadow_note,
            commit,
            "Run code-mower doctor --packaged-starter --fix-branch-protection",
            "Run code-mower smoke",
            "Optional: run code-mower replay --last 5 (sends recent commit diffs to configured reviewer CLIs)",
        ),
        security_md_path=security_templates.SECURITY_THREAT_MODEL_PATH,
        security_md_status=security_md_status,
        security_md_content=security_md_content,
    )


def prompt_preset_selection(
    *, default: str = "team", input_fn: Callable[[str], str] | None = None,
    output: Any = None, is_interactive: bool | None = None,
) -> str:
    name = resolve_policy_profile(default=default).name
    if is_interactive is False or (
        is_interactive is None and input_fn is None and (sys.stdin is None or not sys.stdin.isatty())
    ):
        return name
    read = input if input_fn is None else input_fn
    choices = {str(i): key for i, key in enumerate(POLICY_PROFILE_NAMES, 1)}
    for number, key in choices.items():
        print(f"{number}) {key} — {POLICY_PROFILES[key].description}", file=output)
    for attempt in range(2):
        prompt = "Choose a preset" if not attempt else "Try 1, 2, 3 or a preset name"
        print(f"{prompt} [{name}]: ", end="", file=output, flush=True)
        try:
            answer = read("").strip().lower()
        except (EOFError, StopIteration):
            if not attempt:
                return name
            break
        if not answer:
            return name
        if answer in choices or answer in POLICY_PROFILES:
            return choices.get(answer, answer)
    raise ValueError("Expected solo, team or regulated")

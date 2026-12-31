"""Canonical `.code-mower/AGENT_RULES.md` renderer and gitignore guard."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Sequence
from pathlib import Path

from .policy_profiles import DEFAULT_POLICY_PROFILE, POLICY_PROFILE_NAMES, POLICY_PROFILES

AGENT_RULES_PATH = ".code-mower/AGENT_RULES.md"
AGENT_RULES_POINTER = "See .code-mower/AGENT_RULES.md for Code Mower provenance, preflight, and PR conventions."
GATE_WORKFLOW_RELPATH = ".github/workflows/code-mower-gate.yml"
THIN_WORKFLOW_RELPATH = ".github/workflows/code-mower.yml"
GATE_WORKFLOW_RELPATHS = (GATE_WORKFLOW_RELPATH, ".github/workflows/code-mower-gate.yaml")
THIN_WORKFLOW_RELPATHS = (THIN_WORKFLOW_RELPATH, ".github/workflows/code-mower.yaml")
MIN_PR_LINES, MAX_PR_LINES, DEFAULT_MAX_PR_LINES = 100, 5000, 600

_BUILDER_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*\Z")


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _validate_max_pr_lines(max_pr_lines: int) -> int:
    if type(max_pr_lines) is not int or not (MIN_PR_LINES <= max_pr_lines <= MAX_PR_LINES):
        raise ValueError(f"max_pr_lines must be an integer between {MIN_PR_LINES} and {MAX_PR_LINES}")
    return max_pr_lines


def _validate_policy_profile(policy_profile: str) -> str:
    if not isinstance(policy_profile, str) or _has_control_chars(policy_profile) or policy_profile not in POLICY_PROFILE_NAMES:
        raise ValueError(f"policy_profile must be one of: {', '.join(POLICY_PROFILE_NAMES)}")
    return policy_profile


def _validate_builders(builders: Sequence[str]) -> tuple[str, ...]:
    if isinstance(builders, (str, bytes, bytearray)) or not isinstance(builders, Sequence):
        raise ValueError("builders must be a sequence of canonical builder tokens")
    normalized: list[str] = []
    for raw in builders:
        if not isinstance(raw, str) or _has_control_chars(raw):
            raise ValueError("builder tokens must be strings without control characters")
        token = raw.lower()
        if _BUILDER_TOKEN_RE.fullmatch(token) is None:
            raise ValueError(f"invalid builder token {raw!r}; expected ASCII letters, digits, '-' or '_'")
        if token not in normalized:
            normalized.append(token)
    return tuple(normalized)


def render_agent_pointer_snippet() -> str:
    """Return the canonical 1-line pointer for `AGENTS.md` / `CLAUDE.md`."""
    return AGENT_RULES_POINTER


def render_agent_rules_markdown(
    *, max_pr_lines: int = DEFAULT_MAX_PR_LINES, builders: Sequence[str] = (), policy_profile: str = DEFAULT_POLICY_PROFILE
) -> str:
    """Render deterministic `.code-mower/AGENT_RULES.md` guidance for coding agents."""
    limit, profile_name, tokens = _validate_max_pr_lines(max_pr_lines), _validate_policy_profile(policy_profile), _validate_builders(builders)
    blocking = "/".join(POLICY_PROFILES[profile_name].blocking_severities)
    builders_line = (
        f"- **Configured builders:** {', '.join(f'`{b}`' for b in tokens)} (each agent must substitute `<vendor>` with its own active vendor identity)."
        if tokens
        else "- **Builder vendor:** always substitute `<vendor>` with your own active agent vendor (e.g. `antigravity`, `claude`, `codex`, `cursor`, `devin`)."
    )
    return f"""# Code Mower Agent Rules

Single canonical ruleset managed by Code Mower. Point `AGENTS.md` / `CLAUDE.md` here: `{AGENT_RULES_POINTER}`

- **Policy profile:** `{profile_name}` (blocking severities: `{blocking}`)
- **PR size target:** `<= {limit}` changed lines per PR
{builders_line}

## Provenance and Cross-Vendor Review
- End every agent-authored commit with a blank line and trailer `CODE_MOWER_BUILDER:<vendor>`, substituting your own active vendor identity (works on any branch name; enforced by PR-side author-exclusion).
- Preserve builder trailers when amending, rebasing, or squashing commits.
- Never self-audit your own PR, and never strip or mislabel builder provenance to bypass independent cross-vendor review.
- Local preflight is advisory only; it does not replace revision-bound peer audits or `code-mower/gate`.

## Pre-Push Preflight and Focused Checks
- Commit changes, then run `code-mower preflight --builder <vendor>` (using your own active vendor) before every push (including fix rounds; pass `--base <target-ref>` for non-default targets).
- Fix blocking findings and rerun preflight on the updated commit; if preflight cannot run, report the blocker instead of self-auditing.
- Run focused local tests and linters for the changed files before pushing.

## PR Size and Implementation Discipline
- Keep each PR at `<= {limit}` changed lines whenever practical; split larger work into sequential stacked PRs.
- Do not hand-roll complex parsers; prefer standard library modules or existing repository helpers.

## Owner Decision UX
- Lead with **`(Recommended)`** Option 1 and 1–3 concise sentences of rationale (risk, velocity, reversibility, or cost) whenever presenting 2+ options or asking for a decision, trade-off, P2 waiver, or protected-path approval.
- Present an interactive choice card when supported by the harness (`ask_question` in Antigravity, `AskUserQuestion` in Claude Code, `request_user_input` when available in Codex/T3), or a compact numbered Markdown Decision Card ending with `"Reply 'Go' for Option 1 (Recommended)"`.
- Never silently self-waive findings or self-approve a protected-path hold; once the owner confirms, execute the approved `code-mower decide` / squash-merge action directly without making them copy-paste commands.

## Repository-Level Policy and Rules Updates
- Keep repository merge-gate policy in `.code-mower/policy.yml` (zero-workflow Cloud Gate) and follow `docs/upgrade-existing-repo.md` in a single repository-level PR; never open duplicate per-agent PRs for policy or rules updates.
- Validate `.code-mower/policy.yml` edits with `code-mower policy validate` before pushing or merging.
"""


def agent_rules_ignored_by_gitignore(repo_root: str | Path | None) -> bool:
    """Return True when `.code-mower/AGENT_RULES.md` would be ignored by `repo_root`'s `.gitignore`."""
    if repo_root is None:
        return False
    root = Path(repo_root)
    if (root / ".git").exists():
        try:
            res = subprocess.run(
                ["git", "check-ignore", "-q", AGENT_RULES_PATH],
                cwd=root,
                capture_output=True,
                check=False,
            )
            if res.returncode in (0, 1):
                return res.returncode == 0
        except OSError:
            pass
    gitignore = root / ".gitignore"
    try:
        if gitignore.is_symlink() or not gitignore.is_file():
            return False
        lines = gitignore.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    dir_ignored = False
    file_ignored = False
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line in {".code-mower", ".code-mower/", "/.code-mower", "/.code-mower/", "**/.code-mower", "**/.code-mower/"}:
            dir_ignored = True
            file_ignored = True
        elif line in {"!.code-mower", "!.code-mower/", "!/.code-mower", "!/.code-mower/"}:
            dir_ignored = False
            file_ignored = False
        elif line in {".code-mower/*", "/.code-mower/*", AGENT_RULES_PATH, f"/{AGENT_RULES_PATH}"}:
            file_ignored = True
        elif line in {f"!{AGENT_RULES_PATH}", f"!/{AGENT_RULES_PATH}"}:
            if not dir_ignored:
                file_ignored = False
    return dir_ignored or file_ignored

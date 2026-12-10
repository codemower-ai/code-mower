"""Canonical `.code-mower/AGENT_RULES.md` and thin reusable gate caller renderer (#1208)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .policy_profiles import DEFAULT_POLICY_PROFILE, POLICY_PROFILE_NAMES, POLICY_PROFILES

AGENT_RULES_PATH = ".code-mower/AGENT_RULES.md"
AGENT_RULES_POINTER = "See .code-mower/AGENT_RULES.md for Code Mower provenance, preflight, and PR conventions."
REUSABLE_GATE_WORKFLOW = "codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml"
GATE_WORKFLOW_RELPATH = ".github/workflows/code-mower-gate.yml"
MIN_PR_LINES, MAX_PR_LINES, DEFAULT_MAX_PR_LINES = 100, 5000, 600
DEFAULT_LANE_PROFILE = "recommended"
DEFAULT_AUTHOR_ENV_VARS: tuple[str, ...] = ("CLAUDE_AUDIT_BOT_AUTHORS", "CODEX_BOT_AUTHORS")

_BUILDER_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}\Z")
_LANE_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_ENV_VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}\Z")
_AUTHORITY_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,38})(?:\[bot\])?\Z")
_GHA_EXPR_RE = re.compile(r"^\$\{\{[^\r\n]+\}\}\Z")
_BOOL_EXPR_OP_RE = re.compile(r"==|!=|<=|>=|<|>")
_BOOL_EXPR_FN_RE = re.compile(r"^(?:contains|startsWith|endsWith|always|success|failure|cancelled)\s*\(")
_NON_CALLER_CTX_RE = re.compile(r"\b(?:steps|needs|job|runner|env|matrix|strategy|secrets)\.")
_STD_APP_SECRETS_IF_RE = re.compile(
    r"^(?:"
    r"secrets\.CODE_MOWER_APP_ID\s*!=\s*['\"]{2}\s*&&\s*secrets\.CODE_MOWER_APP_PRIVATE_KEY\s*!=\s*['\"]{2}"
    r"|secrets\.CODE_MOWER_APP_PRIVATE_KEY\s*!=\s*['\"]{2}\s*&&\s*secrets\.CODE_MOWER_APP_ID\s*!=\s*['\"]{2}"
    r")\Z"
)
_SHA40_RE = re.compile(r"^[0-9a-f]{40}\Z")
_SEMVER_TAG_RE = re.compile(r"^v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\Z")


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


def _validate_lane_profile(lane_profile: str) -> str:
    if not isinstance(lane_profile, str) or _has_control_chars(lane_profile) or _LANE_PROFILE_RE.fullmatch(lane_profile) is None:
        raise ValueError("lane_profile must be a safe ASCII identifier (letters, digits, '-' or '_')")
    return lane_profile


def _validate_author_env_vars(author_env_vars: Sequence[str]) -> tuple[str, ...]:
    if isinstance(author_env_vars, (str, bytes, bytearray)) or not isinstance(author_env_vars, Sequence):
        raise ValueError("author_env_vars must be a sequence of uppercase environment variable names")
    out: list[str] = []
    for raw in author_env_vars:
        if not isinstance(raw, str) or _has_control_chars(raw) or _ENV_VAR_RE.fullmatch(raw) is None:
            raise ValueError(f"invalid author env variable name {raw!r}; expected uppercase ASCII identifier")
        if raw not in out:
            out.append(raw)
    return tuple(out)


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


def validate_reusable_ref(reusable_ref: str) -> str:
    """Validate a pinned 40-hex commit SHA or exact SemVer tag `vX.Y.Z` (fail-closed)."""
    if (
        not isinstance(reusable_ref, str)
        or _has_control_chars(reusable_ref)
        or (_SHA40_RE.fullmatch(reusable_ref) is None and _SEMVER_TAG_RE.fullmatch(reusable_ref) is None)
    ):
        raise ValueError("reusable_ref must be a pinned 40-hex commit SHA or exact SemVer tag vX.Y.Z")
    return reusable_ref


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
        else "- **Builder vendor:** always substitute `<vendor>` with your own active agent vendor (e.g. `claude`, `codex`, `cursor`, `devin`)."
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

## Repository-Level Workflow Upgrades
- Follow `docs/upgrade-existing-repo.md` (and inspect drift with `code-mower migration setup-drift`) in a single repository-level upgrade PR; never open duplicate per-agent PRs for workflow or rules upgrades.
- Review staged workflow diffs and validate regenerated workflows with `actionlint` before merging.
"""


def _validate_decision_authorities(authorities: Sequence[str]) -> str:
    if isinstance(authorities, (str, bytes)):
        raise ValueError("decision_authorities must be a sequence of GitHub logins")
    validated: list[str] = []
    for raw in authorities:
        if not isinstance(raw, str) or _has_control_chars(raw) or not _AUTHORITY_LOGIN_RE.fullmatch(raw.strip()):
            raise ValueError(f"invalid decision authority login: {raw!r}")
        token = raw.strip()
        if token not in validated:
            validated.append(token)
    return ",".join(validated)


def _validate_bool_or_expr(value: bool | str, *, field: str) -> bool | str:
    if type(value) is bool:
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if (
            not _has_control_chars(stripped)
            and _GHA_EXPR_RE.fullmatch(stripped)
            and stripped.count("${{") == 1
            and stripped.count("}}") == 1
            and ": " not in stripped
            and " #" not in stripped
        ):
            return stripped
    raise ValueError(f"{field} must be a boolean or a single-line GitHub Actions ${{{{ ... }}}} expression")


def render_thin_gate_caller_workflow(
    *,
    reusable_ref: str,
    use_github_app_token: bool | str = False,
    enable_auto_merge: bool | str = True,
    policy_profile: str = DEFAULT_POLICY_PROFILE,
    lane_profile: str = DEFAULT_LANE_PROFILE,
    author_env_vars: Sequence[str] = DEFAULT_AUTHOR_ENV_VARS,
    decision_authorities: Sequence[str] = (),
) -> str:
    """Render a compact caller `.github/workflows/code-mower-gate.yml` delegating to `workflow_call`."""
    pinned_ref = validate_reusable_ref(reusable_ref)
    profile_name = _validate_policy_profile(policy_profile)
    selected_lane_profile = _validate_lane_profile(lane_profile)
    env_vars = _validate_author_env_vars(author_env_vars)
    authorities_csv = _validate_decision_authorities(decision_authorities)
    validated_app = _validate_bool_or_expr(use_github_app_token, field="use_github_app_token")
    use_app_yaml = ("true" if validated_app else "false") if type(validated_app) is bool else validated_app
    validated_am = _validate_bool_or_expr(enable_auto_merge, field="enable_auto_merge")
    enable_am_yaml = ("true" if validated_am else "false") if type(validated_am) is bool else validated_am
    if env_vars:
        pairs = ",".join(f'"{name}":{{{idx}}}' for idx, name in enumerate(env_vars))
        args = ", ".join(f"toJSON(vars.{name} || '')" for name in env_vars)
        authors_expr = f"${{{{ format('{{{{{pairs}}}}}', {args}) }}}}"
    else:
        authors_expr = '"{}"'
    app_secrets = (
        "      CODE_MOWER_APP_ID: ${{ secrets.CODE_MOWER_APP_ID }}\n"
        "      CODE_MOWER_APP_PRIVATE_KEY: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n"
        if validated_app is not False
        else ""
    )
    return (
        "# Code Mower thin gate caller workflow (delegates to reusable workflow_call).\n"
        "name: Code Mower gate\n"
        "on:\n"
        "  pull_request_target:\n    types: [opened, reopened, synchronize, labeled, unlabeled, ready_for_review]\n"
        "  issue_comment:\n    types: [created, edited, deleted]\n"
        "  workflow_run:\n    workflows: [\"Code Mower Local CLI Audits\"]\n    types: [completed]\n"
        "  workflow_dispatch:\n    inputs:\n      pr_number:\n        description: \"Pull request number\"\n        required: true\n        type: string\n      head_sha:\n        description: \"Pull request head SHA\"\n        required: false\n        type: string\n"
        "permissions:\n  actions: read\n  contents: read\n  issues: write\n  pull-requests: write\n  statuses: write\n"
        "jobs:\n  gate:\n"
        "    if: >-\n"
        "      (github.event_name != 'pull_request_target' || github.event.pull_request.head.repo.full_name == github.repository) &&\n"
        f"      (github.event_name != 'issue_comment' || (github.event.issue.pull_request && ((startsWith(github.event.comment.body, 'Code Mower context input') && contains(fromJSON('[\"OWNER\",\"MEMBER\",\"COLLABORATOR\"]'), github.event.comment.author_association)) || ((contains(github.event.comment.body, 'CODE_MOWER_DECISION') || contains(github.event.changes.body.from || '', 'CODE_MOWER_DECISION')) && (contains(fromJSON('[\"OWNER\",\"MEMBER\",\"COLLABORATOR\"]'), github.event.comment.author_association) || contains(vars.CODE_MOWER_DECISION_AUTHORITIES || '', github.event.comment.user.login) || contains(',{authorities_csv},', format(',{{0}},', github.event.comment.user.login)))))))\n"
        f"    uses: {REUSABLE_GATE_WORKFLOW}@{pinned_ref}\n"
        "    with:\n"
        f"      runtime_ref: \"{pinned_ref}\"\n"
        "      pr_number: ${{ format('{0}', github.event.pull_request.number || github.event.issue.number || github.event.inputs.pr_number || github.event.workflow_run.pull_requests[0].number || '') }}\n"
        "      head_sha: ${{ github.event.pull_request.head.sha || github.event.inputs.head_sha || '' }}\n"
        f"      lane_profile: \"{selected_lane_profile}\"\n"
        f"      policy_profile: \"{profile_name}\"\n"
        f"      use_github_app_token: {use_app_yaml}\n"
        f"      enable_auto_merge: {enable_am_yaml}\n"
        f"      audit_bot_authors_json: {authors_expr}\n"
        "    secrets:\n"
        "      CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.CODE_MOWER_GATE_AUTOMERGE_TOKEN }}\n"
        "      DISPATCH_TOKEN: ${{ secrets.DISPATCH_TOKEN }}\n"
        f"{app_secrets}"
    )


def detect_thin_gate_caller(workflow_text: str) -> dict[str, Any] | None:
    """Return reusable-gate caller settings if `workflow_text` delegates to the Code Mower reusable gate."""
    import yaml

    try:
        parsed = yaml.safe_load(workflow_text)
    except yaml.YAMLError:
        return None
    if not isinstance(parsed, Mapping):
        return None
    jobs = parsed.get("jobs")
    if not isinstance(jobs, Mapping):
        return None
    prefix = f"{REUSABLE_GATE_WORKFLOW}@"
    for job in jobs.values():
        if not isinstance(job, Mapping):
            continue
        uses = job.get("uses")
        if not isinstance(uses, str) or not uses.startswith(prefix):
            continue
        try:
            reusable_ref = validate_reusable_ref(uses[len(prefix) :].strip())
        except ValueError:
            return None
        with_block = job.get("with") if isinstance(job.get("with"), Mapping) else {}
        if "use_github_app_token" in with_block:
            try:
                detected_app: bool | str = _validate_bool_or_expr(
                    with_block["use_github_app_token"], field="use_github_app_token"
                )
            except ValueError:
                detected_app = False
        else:
            detected_app = False
        if "enable_auto_merge" in with_block:
            try:
                detected_enable_am: bool | str = _validate_bool_or_expr(
                    with_block["enable_auto_merge"], field="enable_auto_merge"
                )
            except ValueError:
                detected_enable_am = False
        else:
            detected_enable_am = True
        raw_profile = with_block.get("lane_profile")
        lane_profile: str | None = None
        if isinstance(raw_profile, str):
            try:
                lane_profile = _validate_lane_profile(raw_profile)
            except ValueError:
                lane_profile = None
        return {
            "reusable_gate_ref": reusable_ref,
            "use_github_app_token": detected_app,
            "enable_auto_merge": detected_enable_am,
            "lane_profile": lane_profile,
        }
    return None


def detect_thin_gate_caller_in_repo(repo_root: str | Path | None) -> dict[str, Any] | None:
    """Detect an existing thin reusable gate caller workflow in `repo_root`, ignoring unreadable files."""
    if repo_root is None:
        return None
    gate_path = Path(repo_root) / GATE_WORKFLOW_RELPATH
    try:
        if gate_path.is_symlink() or not gate_path.is_file():
            return None
        return detect_thin_gate_caller(gate_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None


def _is_disabled_gha_if(raw_if: Any) -> bool:
    if raw_if is False:
        return True
    if isinstance(raw_if, str):
        stripped = raw_if.strip()
        if stripped.lower() == "false":
            return True
        if stripped.startswith("${{") and stripped.endswith("}}") and stripped[3:-2].strip().lower() == "false":
            return True
    return False


def _standalone_expr_to_bool_expr(expr: str) -> bool | str:
    inner = expr[3:-2].strip()
    lower = inner.lower()
    if lower in {"true", "'true'", '"true"'}:
        return True
    if lower in {"false", "'false'", '"false"'}:
        return False
    if _BOOL_EXPR_OP_RE.search(inner) or inner.startswith("!") or _BOOL_EXPR_FN_RE.match(inner):
        return expr
    return f"${{{{ ({inner}) == 'true' }}}}"


def _if_expr_to_bool_expr(expr: str) -> bool | str:
    inner = expr[3:-2].strip()
    lower = inner.lower()
    if lower in {"true", "'true'", '"true"'}:
        return True
    if lower in {"false", "'false'", '"false"', "''", '""'}:
        return False
    if _BOOL_EXPR_OP_RE.search(inner) or inner.startswith("!") or _BOOL_EXPR_FN_RE.match(inner):
        return expr
    return f"${{{{ !!({inner}) }}}}"


def _resolve_standalone_app_step_if(raw_if: Any, *, step_by_id: Mapping[str, Mapping[str, Any]]) -> bool | str:
    if raw_if is None or raw_if is True:
        return True
    if not isinstance(raw_if, str):
        raise ValueError(
            "existing gate workflow uses an unsupported GitHub App token condition; "
            "pass --use-github-app-token or --no-use-github-app-token explicitly"
        )
    inner = raw_if.strip()
    if inner.startswith("${{") and inner.endswith("}}"):
        inner = inner[3:-2].strip()
    if not inner or inner.lower() == "true" or _STD_APP_SECRETS_IF_RE.fullmatch(inner):
        return True
    if inner in {
        "steps.app-token-check.outputs.enabled == 'true'",
        'steps.app-token-check.outputs.enabled == "true"',
    }:
        check_step = step_by_id.get("app-token-check")
        if check_step is None or check_step.get("if") is None:
            return True
        return _resolve_standalone_app_step_if(check_step.get("if"), step_by_id={})
    if _NON_CALLER_CTX_RE.search(inner):
        raise ValueError(
            "existing gate workflow uses a step-scoped GitHub App token condition; "
            "pass --use-github-app-token or --no-use-github-app-token explicitly"
        )
    expr = _validate_bool_or_expr(f"${{{{ {inner} }}}}", field="use_github_app_token")
    return _if_expr_to_bool_expr(expr) if isinstance(expr, str) else expr


def existing_gate_uses_github_app_token(repo_root: str | Path | None) -> bool | str:
    """Return True/expression when an existing gate workflow actively mints a GitHub App token."""
    if repo_root is None:
        return False
    gate_path = Path(repo_root) / GATE_WORKFLOW_RELPATH
    try:
        if gate_path.is_symlink() or not gate_path.is_file():
            return False
        text = gate_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    detected = detect_thin_gate_caller(text)
    if detected is not None:
        return detected["use_github_app_token"]
    import yaml

    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError:
        return False
    if not isinstance(parsed, Mapping):
        return False
    jobs = parsed.get("jobs")
    if not isinstance(jobs, Mapping):
        return False
    for job in jobs.values():
        if not isinstance(job, Mapping) or _is_disabled_gha_if(job.get("if")):
            continue
        steps = job.get("steps")
        if not isinstance(steps, list):
            continue
        step_by_id = {
            str(s["id"]): s for s in steps if isinstance(s, Mapping) and s.get("id")
        }
        disabled_ids = {
            sid for sid, s in step_by_id.items() if _is_disabled_gha_if(s.get("if"))
        }
        for step in steps:
            if not isinstance(step, Mapping) or _is_disabled_gha_if(step.get("if")):
                continue
            step_if = str(step.get("if") or "")
            if any(f"steps.{sid}.outputs." in step_if for sid in disabled_ids):
                continue
            with_map = step.get("with")
            if not isinstance(with_map, Mapping):
                continue
            vals = " ".join(str(v) for v in with_map.values())
            if "secrets.CODE_MOWER_APP_ID" in vals and "secrets.CODE_MOWER_APP_PRIVATE_KEY" in vals:
                return _resolve_standalone_app_step_if(step.get("if"), step_by_id=step_by_id)
    return False


def _parse_auto_merge_env(env_map: Any) -> bool | str | None:
    if not isinstance(env_map, Mapping) or "CODE_MOWER_GATE_ENABLE_AUTO_MERGE" not in env_map:
        return None
    raw = env_map["CODE_MOWER_GATE_ENABLE_AUTO_MERGE"]
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.lower() == "true":
            return True
        if stripped.lower() == "false":
            return False
        try:
            validated = _validate_bool_or_expr(stripped, field="enable_auto_merge")
        except ValueError:
            return False
        if isinstance(validated, str):
            inner = validated[3:-2].strip()
            if _NON_CALLER_CTX_RE.search(inner):
                raise ValueError(
                    "existing gate workflow uses a job- or step-scoped CODE_MOWER_GATE_ENABLE_AUTO_MERGE "
                    "expression that is unavailable in a reusable workflow caller"
                )
            return _standalone_expr_to_bool_expr(validated)
        return validated
    return False


def _combine_auto_merge_values(values: Sequence[bool | str]) -> bool | str:
    if any(v is False for v in values):
        return False
    exprs = list(dict.fromkeys(v for v in values if isinstance(v, str)))
    if len(exprs) == 1:
        return exprs[0]
    if len(exprs) > 1:
        return False
    return True


def existing_gate_enables_auto_merge(repo_root: str | Path | None) -> bool | str:
    """Resolve whether an existing gate workflow in `repo_root` enables auto-merge (workflow -> job -> step)."""
    if repo_root is None:
        return True
    gate_path = Path(repo_root) / GATE_WORKFLOW_RELPATH
    try:
        if gate_path.is_symlink() or not gate_path.is_file():
            return True
        text = gate_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return True
    detected = detect_thin_gate_caller(text)
    if detected is not None:
        return detected["enable_auto_merge"]
    import yaml

    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError:
        return True
    if not isinstance(parsed, Mapping):
        return True
    wf_val = _parse_auto_merge_env(parsed.get("env"))
    jobs = parsed.get("jobs")
    if isinstance(jobs, Mapping) and jobs:
        job_results: list[bool | str] = []
        for job in jobs.values():
            if not isinstance(job, Mapping):
                continue
            job_val = _parse_auto_merge_env(job.get("env"))
            effective = job_val if job_val is not None else wf_val
            steps = job.get("steps")
            if isinstance(steps, list):
                gate_step_vals: list[bool | str] = []
                for step in steps:
                    if not isinstance(step, Mapping):
                        continue
                    step_val = _parse_auto_merge_env(step.get("env"))
                    if step_val is None:
                        continue
                    run_text = str(step.get("run") or "")
                    if (
                        "CODE_MOWER_GATE_ENABLE_AUTO_MERGE" in run_text
                        or "code-mower/gate" in run_text
                        or "gh pr merge" in run_text
                    ):
                        gate_step_vals.append(step_val)
                if gate_step_vals:
                    effective = _combine_auto_merge_values(gate_step_vals)
            if effective is not None:
                job_results.append(effective)
        if job_results:
            return _combine_auto_merge_values(job_results)
    return True if wf_val is None else wf_val

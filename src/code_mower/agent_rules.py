"""Canonical `.code-mower/AGENT_RULES.md` and thin reusable gate caller renderer (#1208)."""

from __future__ import annotations

import functools
import json
import re
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .policy_profiles import DEFAULT_POLICY_PROFILE, POLICY_PROFILE_NAMES, POLICY_PROFILES

AGENT_RULES_PATH = ".code-mower/AGENT_RULES.md"
AGENT_RULES_POINTER = "See .code-mower/AGENT_RULES.md for Code Mower provenance, preflight, and PR conventions."
REUSABLE_GATE_WORKFLOW = "codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml"
GATE_WORKFLOW_RELPATH = ".github/workflows/code-mower-gate.yml"
THIN_WORKFLOW_RELPATH = ".github/workflows/code-mower.yml"
GATE_WORKFLOW_RELPATHS = (GATE_WORKFLOW_RELPATH, ".github/workflows/code-mower-gate.yaml")
THIN_WORKFLOW_RELPATHS = (THIN_WORKFLOW_RELPATH, ".github/workflows/code-mower.yaml")
MIN_PR_LINES, MAX_PR_LINES, DEFAULT_MAX_PR_LINES = 100, 5000, 600
DEFAULT_LANE_PROFILE = "recommended"
DEFAULT_AUTHOR_ENV_VARS: tuple[str, ...] = ("CLAUDE_AUDIT_BOT_AUTHORS", "CODEX_BOT_AUTHORS")
DEFAULT_WORKFLOW_RUN_WORKFLOWS: tuple[str, ...] = ("Code Mower Local CLI Audits",)
ALLOWED_REUSABLE_GATE_SECRETS: tuple[str, ...] = (
    "CODE_MOWER_GATE_AUTOMERGE_TOKEN",
    "CODE_MOWER_GATE_CHECKS_TOKEN",
    "DISPATCH_TOKEN",
    "CODE_MOWER_APP_ID",
    "CODE_MOWER_APP_PRIVATE_KEY",
)
_APP_SECRET_KEYS: tuple[str, ...] = ("CODE_MOWER_APP_ID", "CODE_MOWER_APP_PRIVATE_KEY")
_NON_APP_SECRET_KEYS: tuple[str, ...] = ("CODE_MOWER_GATE_AUTOMERGE_TOKEN", "CODE_MOWER_GATE_CHECKS_TOKEN", "DISPATCH_TOKEN")
_STANDARD_APP_TOKEN_PERMISSIONS: dict[str, str] = {
    "permission-actions": "read",
    "permission-contents": "read",
    "permission-issues": "write",
    "permission-pull-requests": "write",
    "permission-statuses": "write",
}
_LEGACY_GATE_PERMISSIONS: dict[str, str] = {
    "actions": "read",
    "contents": "read",
    "issues": "write",
    "pull-requests": "write",
    "statuses": "write",
}
_STANDARD_GATE_PERMISSIONS: dict[str, str] = {
    "actions": "read",
    "checks": "read",
    "contents": "read",
    "issues": "write",
    "pull-requests": "write",
    "statuses": "write",
}
_STANDARD_STANDALONE_HANDLED_ENV_KEYS = frozenset(
    {
        "CODE_MOWER_GATE_ENABLE_AUTO_MERGE",
        "CODE_MOWER_GATE_AUTOMERGE_TOKEN",
    }
)
_STANDARD_STANDALONE_JSON_ENV_KEYS = frozenset(
    {
        "CODE_MOWER_AUTHOR_EXCLUSION_JSON",
        "CODE_MOWER_GATE_LANES_JSON",
        "CODE_MOWER_P2_CAP_JSON",
    }
)
_STANDARD_STANDALONE_CONFIG_ENV_KEYS = frozenset(
    {
        "CODE_MOWER_CONTEXT_REQUIRED",
        "CODE_MOWER_GATE_AUTO_MERGE_LABEL",
        "CODE_MOWER_GATE_OVERRIDE_LABEL",
        "CODE_MOWER_OWNER_LABEL",
        "CODE_MOWER_OWNER_SITTING_LABEL",
        "CODE_MOWER_OWNER_LOGIN",
        "CODE_MOWER_DECISION_AUTHORITIES",
    }
)
_STANDARD_STANDALONE_OVERRIDE_ENV_VARS: dict[str, str] = {
    "CODE_MOWER_OWNER_LOGIN_OVERRIDE": "CODE_MOWER_OWNER_LOGIN",
    "CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE": "CODE_MOWER_DECISION_AUTHORITIES",
}
_STD_THIN_PR_NUMBER_EXPR = (
    "${{ format('{0}', github.event.pull_request.number || github.event.issue.number "
    "|| github.event.inputs.pr_number || github.event.workflow_run.pull_requests[0].number || '') }}"
)
_STD_THIN_HEAD_SHA_EXPR = "${{ github.event.pull_request.head.sha || github.event.inputs.head_sha || '' }}"
_ALLOWED_THIN_WITH_KEYS = frozenset(
    {
        "runtime_ref",
        "pr_number",
        "head_sha",
        "lane_profile",
        "policy_profile",
        "use_github_app_token",
        "enable_auto_merge",
        "gate_publisher",
        "claude_audit_bot_authors",
        "codex_audit_bot_authors",
        "audit_bot_authors_json",
    }
)
_ALLOWED_STANDALONE_TOP_KEYS = frozenset({"name", "on", True, "permissions", "env", "jobs"})
_ALLOWED_THIN_TOP_KEYS = frozenset({"name", "on", True, "permissions", "jobs"})
_STD_THIN_CONCURRENCY_GROUP = "code-mower-thin-gate-${{ (github.event_name == 'pull_request_target' && github.event.action == 'synchronize' && needs.resolve.outputs.pr_number && format('sync-pr-{0}-{1}', needs.resolve.outputs.pr_number, needs.resolve.outputs.head_sha || 'live')) || (needs.resolve.outputs.pr_number && format('pr-{0}-{1}', needs.resolve.outputs.pr_number, needs.resolve.outputs.head_sha || 'live')) || format('run-{0}', github.run_id) }}"
_ALLOWED_STANDALONE_JOB_KEYS = frozenset(
    {"name", "if", "runs-on", "timeout-minutes", "permissions", "concurrency", "env", "steps"}
)
_ALLOWED_THIN_JOB_KEYS = frozenset({"name", "if", "uses", "with", "secrets", "permissions"})
_ALLOWED_STANDALONE_STEP_KEYS = frozenset({"name", "id", "if", "uses", "with", "env", "run", "continue-on-error"})
_STD_CHECKOUT_REF_EXPR = "${{ github.event.repository.default_branch }}"
ALLOWED_AUTHOR_INPUT_KEYS: tuple[str, ...] = (
    "claude_audit_bot_authors",
    "codex_audit_bot_authors",
    "audit_bot_authors_json",
)

_BUILDER_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*\Z")
_LANE_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*\Z")
_ENV_VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}\Z")
_AUTHORITY_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,38})(?:\[bot\])?\Z")
_GHA_EXPR_RE = re.compile(r"^\$\{\{[^\r\n]+\}\}\Z")
_NON_CALLER_CTX_RE = re.compile(r"\b(?:steps|needs|job|runner|env|matrix|strategy|secrets)\.")
_NON_SECRET_CTX_RE = re.compile(r"\b(?:steps|needs|job|runner|env|matrix|strategy)\.")
_SECRET_REF_RE = re.compile(r"^secrets\.([A-Za-z_][A-Za-z0-9_]*)\Z")
_SECRET_NAME_IN_EXPR_RE = re.compile(r"\bsecrets\.([A-Za-z_][A-Za-z0-9_]*)\b")
_BOT_AUTHORS_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]*_BOT_AUTHORS\Z")
_GEN_AUTHORS_OUTER_RE = re.compile(r"^\$\{\{\s*format\('\{\{([^']*)\}\}',\s*(.+)\)\s*\}\}\Z")
_GEN_AUTHORS_PAIR_RE = re.compile(r'^"([A-Z][A-Z0-9_]{0,63})":\{(\d+)\}\Z')
_GEN_AUTHORS_ARG_RE = re.compile(r"^toJSON\(vars\.([A-Z][A-Z0-9_]{0,63})\s*\|\|\s*''\)\Z")
_STD_APP_SECRETS_IF_RE = re.compile(
    r"^(?:"
    r"secrets\.CODE_MOWER_APP_ID\s*!=\s*['\"]{2}\s*&&\s*secrets\.CODE_MOWER_APP_PRIVATE_KEY\s*!=\s*['\"]{2}"
    r"|secrets\.CODE_MOWER_APP_PRIVATE_KEY\s*!=\s*['\"]{2}\s*&&\s*secrets\.CODE_MOWER_APP_ID\s*!=\s*['\"]{2}"
    r")\Z"
)
_STD_GATE_JOB_IF_SIMPLE = (
    "(github.event_name != 'pull_request_target' || github.event.pull_request.head.repo.full_name == github.repository) && "
    "(github.event_name != 'issue_comment' || github.event.issue.pull_request)"
)
_STD_GATE_JOB_IF_PREFIX = (
    "(github.event_name != 'pull_request_target' || github.event.pull_request.head.repo.full_name == github.repository) && "
    "(github.event_name != 'issue_comment' || (github.event.issue.pull_request && "
    "((startsWith(github.event.comment.body, 'Code Mower context input') && "
    "contains(fromJSON('[\"OWNER\",\"MEMBER\",\"COLLABORATOR\"]'), github.event.comment.author_association)) || "
    "((contains(github.event.comment.body, 'CODE_MOWER_DECISION') || "
    "contains(github.event.changes.body.from || '', 'CODE_MOWER_DECISION')) && "
    "(contains(fromJSON('[\"OWNER\",\"MEMBER\",\"COLLABORATOR\"]'), github.event.comment.author_association) || "
    "contains(vars.CODE_MOWER_DECISION_AUTHORITIES || '', github.event.comment.user.login) || contains(',"
)
_STD_GATE_JOB_IF_SUFFIX = ",', format(',{0},', github.event.comment.user.login)))))))"
_STD_CLEAR_OVERRIDE_STEP_IF = (
    "github.event_name == 'pull_request_target' && "
    "github.event.action == 'synchronize' && "
    "env.CODE_MOWER_GATE_OVERRIDE_LABEL != ''"
)
_SINGLE_QUOTED_LITERAL_RE = re.compile(r"^(?:'(?:''|[^'])*'|\"[^\"\\]*\")\Z")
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


def _strip_gha_single_quoted(text: str) -> str:
    return re.sub(r"'(?:''|[^'])*'", "''", text)


def _validate_gha_expr(value: Any, *, field: str) -> str:
    if isinstance(value, str):
        stripped = value.strip()
        if (
            not _has_control_chars(stripped)
            and _GHA_EXPR_RE.fullmatch(stripped)
            and ": " not in stripped
            and " #" not in stripped
        ):
            unquoted = _strip_gha_single_quoted(stripped[3:-2])
            if "${{" not in unquoted and "}}" not in unquoted:
                return stripped
    raise ValueError(f"{field} must be a single-line GitHub Actions ${{{{ ... }}}} expression")


def _validate_bool_or_expr(value: bool | str, *, field: str) -> bool | str:
    if type(value) is bool:
        return value
    try:
        return _validate_gha_expr(value, field=field)
    except ValueError:
        raise ValueError(f"{field} must be a boolean or a single-line GitHub Actions ${{{{ ... }}}} expression") from None


def _validate_secrets_map(secrets_map: Mapping[str, str]) -> dict[str, str]:
    if not isinstance(secrets_map, Mapping):
        raise ValueError("secrets_map must be a mapping")
    validated: dict[str, str] = {}
    for key, val in secrets_map.items():
        if not isinstance(key, str) or key not in ALLOWED_REUSABLE_GATE_SECRETS:
            raise ValueError(f"unsupported reusable gate secret key: {key!r}")
        validated[key] = _validate_gha_expr(val, field=f"secrets.{key}")
    return validated


def _validate_author_inputs(author_inputs: Mapping[str, str]) -> dict[str, str]:
    if not isinstance(author_inputs, Mapping):
        raise ValueError("author_inputs must be a mapping")
    validated: dict[str, str] = {}
    for key, val in author_inputs.items():
        if not isinstance(key, str) or key not in ALLOWED_AUTHOR_INPUT_KEYS:
            raise ValueError(f"unsupported reusable gate author input: {key!r}")
        if not isinstance(val, str) or _has_control_chars(val):
            raise ValueError(f"invalid reusable gate author input {key!r}")
        validated[key] = val
    return validated


def _render_default_authors_expr(env_vars: Sequence[str]) -> str:
    if not env_vars:
        return '"{}"'
    pairs = ",".join(f'"{name}":{{{idx}}}' for idx, name in enumerate(env_vars))
    args = ", ".join(f"toJSON(vars.{name} || '')" for name in env_vars)
    return f"${{{{ format('{{{{{pairs}}}}}', {args}) }}}}"


def _is_standard_generated_authors_expr(value: str) -> bool:
    if value == "{}":
        return True
    match = _GEN_AUTHORS_OUTER_RE.fullmatch(value.strip())
    if not match:
        return False
    pairs = [p.strip() for p in match.group(1).split(",") if p.strip()]
    args = [a.strip() for a in match.group(2).split(",") if a.strip()]
    if not pairs or len(pairs) != len(args):
        return False
    for idx, (pair, arg) in enumerate(zip(pairs, args, strict=True)):
        pm = _GEN_AUTHORS_PAIR_RE.fullmatch(pair)
        am = _GEN_AUTHORS_ARG_RE.fullmatch(arg)
        if not pm or not am or int(pm.group(2)) != idx or pm.group(1) != am.group(1):
            return False
    return True


def _split_balanced_tojson_args(args_str: str) -> list[str] | None:
    parts: list[str] = []
    start = 0
    depth = 0
    in_quote = False
    i = 0
    n = len(args_str)
    while i < n:
        ch = args_str[i]
        if in_quote:
            if ch == "'":
                if i + 1 < n and args_str[i + 1] == "'":
                    i += 2
                    continue
                in_quote = False
        else:
            if ch == "'":
                in_quote = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    return None
            elif ch == "," and depth == 0:
                parts.append(args_str[start:i].strip())
                start = i + 1
        i += 1
    if in_quote or depth != 0:
        return None
    parts.append(args_str[start:].strip())
    for arg in parts:
        if not (arg.startswith("toJSON(") and arg.endswith(")")):
            return None
        inner = arg[len("toJSON(") : -1].strip()
        if not inner:
            return None
        inner_depth = 0
        inner_quote = False
        j = 0
        m = len(inner)
        while j < m:
            c = inner[j]
            if inner_quote:
                if c == "'":
                    if j + 1 < m and inner[j + 1] == "'":
                        j += 2
                        continue
                    inner_quote = False
            else:
                if c == "'":
                    inner_quote = True
                elif c == "(":
                    inner_depth += 1
                elif c == ")":
                    inner_depth -= 1
                    if inner_depth < 0:
                        return None
            j += 1
        if inner_quote or inner_depth != 0:
            return None
    return parts


def _extract_custom_authors_json_keys(custom_json: str) -> set[str]:
    stripped = custom_json.strip()
    if stripped.startswith("${{"):
        expr = _validate_gha_expr(stripped, field="audit_bot_authors_json")
        match = _GEN_AUTHORS_OUTER_RE.fullmatch(expr)
        if not match:
            raise ValueError(
                "custom audit_bot_authors_json expression cannot be verified for selected lanes; reconcile manually"
            )
        pairs = [p.strip() for p in match.group(1).split(",") if p.strip()]
        args = _split_balanced_tojson_args(match.group(2).strip())
        if not pairs or args is None or len(pairs) != len(args):
            raise ValueError("custom audit_bot_authors_json format() expression is malformed; reconcile manually")
        keys: set[str] = set()
        for idx, pair in enumerate(pairs):
            pm = _GEN_AUTHORS_PAIR_RE.fullmatch(pair)
            if not pm or int(pm.group(2)) != idx:
                raise ValueError("custom audit_bot_authors_json format() keys are malformed; reconcile manually")
            keys.add(pm.group(1))
        return keys
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        raise ValueError("custom audit_bot_authors_json must be a valid JSON object of string author overrides") from None
    if not isinstance(parsed, dict) or not all(
        isinstance(k, str) and _ENV_VAR_RE.fullmatch(k) and isinstance(v, str)
        for k, v in parsed.items()
    ):
        raise ValueError(
            "custom audit_bot_authors_json must be a JSON object mapping uppercase env names to strings"
        )
    return set(parsed)


def _format_author_input_yaml(value: str) -> str:
    try:
        return _validate_gha_expr(value, field="author_input")
    except ValueError:
        return json.dumps(value)


def _validate_workflow_run_workflows(workflows: Sequence[str]) -> tuple[str, ...]:
    if isinstance(workflows, (str, bytes)) or not isinstance(workflows, Sequence) or not workflows:
        raise ValueError("workflow_run_workflows must be a non-empty sequence of workflow names")
    validated: list[str] = []
    for raw in workflows:
        if not isinstance(raw, str) or not raw.strip() or _has_control_chars(raw):
            raise ValueError(f"invalid workflow_run workflow name: {raw!r}")
        name = raw.strip()
        if name not in validated:
            validated.append(name)
    return tuple(validated)


_STANDARD_GATE_TRIGGER_EVENTS = frozenset(
    {"pull_request_target", "issue_comment", "workflow_run", "workflow_dispatch"}
)
_LEGACY_PRT_TYPES = frozenset({"opened", "reopened", "synchronize", "labeled", "unlabeled", "ready_for_review"})
_STANDARD_PRT_TYPES = _LEGACY_PRT_TYPES | {"edited"}
_STANDARD_IC_TYPES = frozenset({"created", "edited", "deleted"})
_STANDARD_WD_INPUTS = frozenset({"pr_number", "head_sha"})


def _normalize_trigger_types(raw_types: Any) -> set[str] | None:
    if isinstance(raw_types, str):
        return {raw_types}
    if isinstance(raw_types, list) and all(isinstance(item, str) for item in raw_types):
        return set(raw_types)
    return None


def _extract_workflow_run_workflows(
    parsed: Mapping[str, Any], *, is_thin_caller: bool = False
) -> tuple[str, ...] | None:
    if "on" not in parsed and True not in parsed:
        return None
    on_block = parsed.get("on") if "on" in parsed else parsed.get(True)
    if not isinstance(on_block, Mapping):
        raise ValueError("existing gate workflow has unsupported on: trigger syntax; reconcile manually")
    extra_events = set(on_block) - _STANDARD_GATE_TRIGGER_EVENTS
    if extra_events:
        raise ValueError(
            f"existing gate workflow has custom trigger events ({', '.join(sorted(map(str, extra_events)))}); reconcile manually"
        )
    missing_events = _STANDARD_GATE_TRIGGER_EVENTS - set(on_block)
    if missing_events:
        raise ValueError(
            f"existing gate workflow omits standard trigger events ({', '.join(sorted(missing_events))}); reconcile manually"
        )
    if "pull_request_target" in on_block:
        prt = on_block["pull_request_target"]
        if not isinstance(prt, Mapping):
            raise ValueError("existing gate workflow has custom pull_request_target trigger; reconcile manually")
        extra_prt = set(prt) - {"types"}
        if extra_prt:
            raise ValueError(
                f"existing gate workflow has custom pull_request_target filters ({', '.join(sorted(map(str, extra_prt)))}); reconcile manually"
            )
        if _normalize_trigger_types(prt.get("types")) not in (_STANDARD_PRT_TYPES, _LEGACY_PRT_TYPES):
            raise ValueError("existing gate workflow has custom pull_request_target.types; reconcile manually")
    if "issue_comment" in on_block:
        ic = on_block["issue_comment"]
        if not isinstance(ic, Mapping):
            raise ValueError("existing gate workflow has custom issue_comment trigger; reconcile manually")
        extra_ic = set(ic) - {"types"}
        if extra_ic:
            raise ValueError(
                f"existing gate workflow has custom issue_comment filters ({', '.join(sorted(map(str, extra_ic)))}); reconcile manually"
            )
        if _normalize_trigger_types(ic.get("types")) != _STANDARD_IC_TYPES:
            raise ValueError("existing gate workflow has custom issue_comment.types; reconcile manually")
    if "workflow_dispatch" in on_block:
        wd = on_block["workflow_dispatch"]
        if wd is not None:
            if not isinstance(wd, Mapping):
                raise ValueError("existing gate workflow has custom workflow_dispatch trigger; reconcile manually")
            extra_wd = set(wd) - {"inputs"}
            if extra_wd:
                raise ValueError(
                    f"existing gate workflow has custom workflow_dispatch keys ({', '.join(sorted(map(str, extra_wd)))}); reconcile manually"
                )
            if "inputs" in wd and wd["inputs"] is not None:
                if not isinstance(wd["inputs"], Mapping):
                    raise ValueError("existing gate workflow has custom workflow_dispatch.inputs; reconcile manually")
                extra_inputs = set(wd["inputs"]) - _STANDARD_WD_INPUTS
                if extra_inputs:
                    raise ValueError(
                        f"existing gate workflow has custom workflow_dispatch inputs ({', '.join(sorted(map(str, extra_inputs)))}); reconcile manually"
                    )
                for input_name, spec in wd["inputs"].items():
                    if not isinstance(spec, Mapping):
                        raise ValueError(
                            f"existing gate workflow has custom workflow_dispatch.inputs.{input_name}; reconcile manually"
                        )
                    extra_spec = set(spec) - {"description", "required", "type"}
                    if extra_spec:
                        raise ValueError(
                            f"existing gate workflow has custom workflow_dispatch.inputs.{input_name} fields "
                            f"({', '.join(sorted(map(str, extra_spec)))}); reconcile manually"
                        )
                    if "type" in spec and spec["type"] != "string":
                        raise ValueError(
                            f"existing gate workflow has non-string workflow_dispatch.inputs.{input_name}.type; reconcile manually"
                        )
                    if "required" in spec and type(spec["required"]) is not bool:
                        raise ValueError(
                            f"existing gate workflow has invalid workflow_dispatch.inputs.{input_name}.required; reconcile manually"
                        )
                    if input_name == "pr_number" and spec.get("required") is not True:
                        raise ValueError(
                            "existing gate workflow has non-required workflow_dispatch.inputs.pr_number; reconcile manually"
                        )
                    if input_name == "head_sha" and is_thin_caller and spec.get("required", False) is not False:
                        raise ValueError(
                            "existing thin gate workflow has custom required workflow_dispatch.inputs.head_sha; reconcile manually"
                        )
    if "workflow_run" not in on_block:
        return None
    wr = on_block["workflow_run"]
    if not isinstance(wr, Mapping):
        raise ValueError("existing gate workflow has unsupported workflow_run trigger; reconcile manually")
    extra_keys = set(wr) - {"workflows", "types"}
    if extra_keys:
        raise ValueError(
            f"existing gate workflow has custom workflow_run filters ({', '.join(sorted(map(str, extra_keys)))}); reconcile manually"
        )
    if "types" in wr:
        raw_types = wr["types"]
        valid_types = (raw_types == "completed") or (
            isinstance(raw_types, list) and [str(t) for t in raw_types] == ["completed"]
        )
        if not valid_types:
            raise ValueError("existing gate workflow has custom workflow_run.types; reconcile manually")
    if "workflows" not in wr:
        return None
    return _validate_workflow_run_workflows(wr["workflows"])


_CHECKS_TOKEN_MIN_SEMVER = (1, 11, 0)
_SEMVER_TAG_RE = re.compile(r"^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z")
_FULL_SHA_REF_RE = re.compile(r"^[0-9a-f]{40}\Z")


def reusable_ref_supports_checks_token(ref: str) -> bool:
    """Return True only for SemVer tags >= v1.11.0 known to declare CODE_MOWER_GATE_CHECKS_TOKEN."""
    if match := _SEMVER_TAG_RE.fullmatch(ref.strip()):
        return tuple(int(part) for part in match.groups()) >= _CHECKS_TOKEN_MIN_SEMVER
    return False


def _reusable_ref_allows_explicit_checks_token(ref: str) -> bool:
    """Return True for SemVer tags >= v1.11.0 or 40-hex commit SHAs (rejecting known pre-v1.11 tags)."""
    stripped = ref.strip()
    return reusable_ref_supports_checks_token(stripped) or bool(_FULL_SHA_REF_RE.fullmatch(stripped))


def render_thin_gate_caller_workflow(
    *,
    reusable_ref: str,
    use_github_app_token: bool | str = False,
    enable_auto_merge: bool | str = True,
    policy_profile: str = DEFAULT_POLICY_PROFILE,
    lane_profile: str = DEFAULT_LANE_PROFILE,
    author_env_vars: Sequence[str] = DEFAULT_AUTHOR_ENV_VARS,
    decision_authorities: Sequence[str] = (),
    secrets_map: Mapping[str, str] | None = None,
    fill_default_app_secrets: bool = False,
    author_inputs: Mapping[str, str] | None = None,
    workflow_run_workflows: Sequence[str] = DEFAULT_WORKFLOW_RUN_WORKFLOWS,
    include_checks_token: bool = False,
    gate_publisher: str | None = None,
) -> str:
    """Render a compact caller `.github/workflows/code-mower-gate.yml` delegating to `workflow_call`."""
    pinned_ref = validate_reusable_ref(reusable_ref)
    profile_name = _validate_policy_profile(policy_profile)
    selected_lane_profile = _validate_lane_profile(lane_profile)
    env_vars = _validate_author_env_vars(author_env_vars)
    authorities_csv = _validate_decision_authorities(decision_authorities)
    validated_wf_runs = _validate_workflow_run_workflows(workflow_run_workflows)
    wf_runs_yaml = ", ".join(json.dumps(name) for name in validated_wf_runs)
    validated_app = _validate_bool_or_expr(use_github_app_token, field="use_github_app_token")
    use_app_yaml = ("true" if validated_app else "false") if type(validated_app) is bool else validated_app
    validated_am = _validate_bool_or_expr(enable_auto_merge, field="enable_auto_merge")
    enable_am_yaml = ("true" if validated_am else "false") if type(validated_am) is bool else validated_am
    pub_line = f"      gate_publisher: {json.dumps(gate_publisher)}\n" if gate_publisher and (gate_publisher in {"actions", "cloud_app"} or (_GHA_EXPR_RE.fullmatch(gate_publisher) and not _NON_CALLER_CTX_RE.search(gate_publisher) and not _has_control_chars(gate_publisher))) else ""
    if gate_publisher and (not pub_line or not (_FULL_SHA_REF_RE.fullmatch(pinned_ref) or ((m := _SEMVER_TAG_RE.fullmatch(pinned_ref)) is not None and tuple(int(p) for p in m.groups()) >= (1, 14, 0)))):
        raise ValueError("gate_publisher requires reusable_ref >= v1.14.0 or a 40-hex commit SHA and must be 'actions', 'cloud_app', or a valid caller expression")
    preserved_secrets = _validate_secrets_map(secrets_map) if secrets_map is not None else None
    preserved_authors = _validate_author_inputs(author_inputs) if author_inputs is not None else None
    authors_expr = _render_default_authors_expr(env_vars)
    if preserved_authors:
        covered_envs: set[str] = set()
        if "claude_audit_bot_authors" in preserved_authors:
            covered_envs.add("CLAUDE_AUDIT_BOT_AUTHORS")
        if "codex_audit_bot_authors" in preserved_authors:
            covered_envs.update(("CODEX_BOT_AUTHORS", "CODEX_AUDIT_BOT_AUTHORS"))
        remaining_env_vars = tuple(name for name in env_vars if name not in covered_envs)
        rendered_author_lines: list[str] = []
        for key in ("claude_audit_bot_authors", "codex_audit_bot_authors"):
            if key in preserved_authors:
                rendered_author_lines.append(f"      {key}: {_format_author_input_yaml(preserved_authors[key])}\n")
        if "audit_bot_authors_json" in preserved_authors and not _is_standard_generated_authors_expr(
            preserved_authors["audit_bot_authors_json"]
        ):
            custom_json = preserved_authors["audit_bot_authors_json"]
            custom_keys = _extract_custom_authors_json_keys(custom_json)
            missing_envs = [name for name in remaining_env_vars if name not in custom_keys]
            if missing_envs:
                raise ValueError(
                    "custom audit_bot_authors_json does not include selected lane author variables "
                    f"({', '.join(missing_envs)}); reconcile audit_bot_authors_json manually"
                )
            rendered_author_lines.append(
                f"      audit_bot_authors_json: {_format_author_input_yaml(custom_json)}\n"
            )
        elif remaining_env_vars:
            rendered_author_lines.append(
                f"      audit_bot_authors_json: {_render_default_authors_expr(remaining_env_vars)}\n"
            )
        elif not rendered_author_lines:
            rendered_author_lines.append(f"      audit_bot_authors_json: {authors_expr}\n")
        author_lines = "".join(rendered_author_lines)
    else:
        author_lines = f"      audit_bot_authors_json: {authors_expr}\n"
    checks_auto = reusable_ref_supports_checks_token(pinned_ref)
    checks_explicit = _reusable_ref_allows_explicit_checks_token(pinned_ref)
    if preserved_secrets is not None:
        secret_pairs: list[tuple[str, str]] = []
        for key in _NON_APP_SECRET_KEYS:
            if key == "CODE_MOWER_GATE_CHECKS_TOKEN":
                if key in preserved_secrets and checks_explicit:
                    secret_pairs.append((key, preserved_secrets[key]))
                elif include_checks_token and checks_auto:
                    secret_pairs.append((key, f"${{{{ secrets.{key} }}}}"))
            elif key in preserved_secrets:
                secret_pairs.append((key, preserved_secrets[key]))
    else:
        secret_pairs = [
            (key, f"${{{{ secrets.{key} }}}}")
            for key in _NON_APP_SECRET_KEYS
            if key != "CODE_MOWER_GATE_CHECKS_TOKEN" or (include_checks_token and checks_auto)
        ]
    if validated_app is not False:
        for key in _APP_SECRET_KEYS:
            if preserved_secrets is not None and not fill_default_app_secrets:
                if key in preserved_secrets:
                    secret_pairs.append((key, preserved_secrets[key]))
            else:
                secret_pairs.append(
                    (key, preserved_secrets[key] if preserved_secrets and key in preserved_secrets else f"${{{{ secrets.{key} }}}}")
                )
    secrets_block = (
        "    secrets:\n" + "".join(f"      {key}: {val}\n" for key, val in secret_pairs)
        if secret_pairs
        else ""
    )
    return (
        "# Code Mower thin gate caller workflow (delegates to reusable workflow_call).\n"
        "name: Code Mower gate\n"
        "on:\n"
        "  pull_request_target:\n    types: [opened, reopened, edited, synchronize, labeled, unlabeled, ready_for_review]\n"
        "  issue_comment:\n    types: [created, edited, deleted]\n"
        f"  workflow_run:\n    workflows: [{wf_runs_yaml}]\n    types: [completed]\n"
        "  workflow_dispatch:\n    inputs:\n      pr_number:\n        description: \"Pull request number\"\n        required: true\n        type: string\n      head_sha:\n        description: \"Pull request head SHA\"\n        required: false\n        type: string\n"
        "permissions:\n  actions: read\n  checks: read\n  contents: read\n  issues: write\n  pull-requests: write\n  statuses: write\n"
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
        f"{pub_line}"
        f"{author_lines}"
        f"{secrets_block}"
    )


def _validate_gate_permissions(
    parsed: Mapping[str, Any], *, jobs_to_check: Sequence[Mapping[str, Any]]
) -> None:
    def _check_perm_map(raw: Any, scope: str) -> None:
        if not isinstance(raw, Mapping) or {str(k): v for k, v in raw.items()} not in (_STANDARD_GATE_PERMISSIONS, _LEGACY_GATE_PERMISSIONS):
            raise ValueError(
                f"existing gate workflow has custom {scope} permissions that differ from the standard gate; reconcile manually"
            )

    has_explicit = False
    if "permissions" in parsed:
        _check_perm_map(parsed["permissions"], "workflow")
        has_explicit = True
    for job in jobs_to_check:
        if "permissions" in job:
            _check_perm_map(job["permissions"], "job")
            has_explicit = True
    if not has_explicit:
        raise ValueError(
            "existing gate workflow omits explicit permissions: mapping; reconcile manually"
        )


def detect_thin_gate_caller(workflow_text: str) -> dict[str, Any] | None:
    """Return reusable-gate caller settings if `workflow_text` delegates to the Code Mower reusable gate."""
    try:
        import yaml
    except ImportError:
        if "code-mower-gate-reusable.yml" in workflow_text:
            raise ValueError(
                "PyYAML is required to inspect an existing reusable gate caller workflow; install PyYAML or reconcile manually"
            ) from None
        return None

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
    for job_id, job in jobs.items():
        if not isinstance(job, Mapping):
            continue
        uses = job.get("uses")
        if not isinstance(uses, str):
            continue
        stripped_uses = uses.strip()
        if not stripped_uses.startswith(prefix):
            if "code-mower-gate-reusable.yml" in stripped_uses:
                raise ValueError(
                    f"existing gate workflow references an unsupported reusable gate workflow ({stripped_uses!r}); "
                    f"expected {REUSABLE_GATE_WORKFLOW}@<vX.Y.Z|40-hex-sha>; reconcile manually"
                )
            continue
        extra_jobs = set(jobs) - {job_id}
        managed_resolve = (lambda t: {k: v for k, v in (yaml.safe_load(t).get("jobs") or {}).get("resolve", {}).items() if k != "if"})((Path(__file__).resolve().parent / "templates/workflows/code-mower-thin.yml.j2").read_text(encoding="utf-8")) if extra_jobs == {"resolve"} else None
        has_resolve = extra_jobs == {"resolve"} and isinstance(rj := jobs.get("resolve"), Mapping) and {k: v for k, v in rj.items() if k != "if"} == managed_resolve and job.get("needs") == "resolve" and job.get("if") == "needs.resolve.outputs.run == 'true'" and isinstance(c := job.get("concurrency"), Mapping) and set(c) == {"group", "cancel-in-progress"} and c.get("cancel-in-progress") is False and " ".join(str(c.get("group") or "").split()) == _STD_THIN_CONCURRENCY_GROUP
        if extra_jobs and not has_resolve:
            raise ValueError(
                f"existing thin gate workflow defines additional jobs ({', '.join(sorted(map(str, jobs)))}); reconcile manually"
            )
        extra_top = set(parsed) - _ALLOWED_THIN_TOP_KEYS
        if extra_top:
            raise ValueError(
                f"existing thin gate workflow defines unsupported top-level keys ({', '.join(sorted(map(str, extra_top)))}); reconcile manually"
            )
        extra_job = set(job) - (_ALLOWED_THIN_JOB_KEYS | ({"needs", "concurrency"} if has_resolve else set()))
        if extra_job:
            raise ValueError(
                f"existing thin gate job defines unsupported keys ({', '.join(sorted(map(str, extra_job)))}); reconcile manually"
            )
        reusable_ref = validate_reusable_ref(stripped_uses[len(prefix) :].strip())
        raw_with = job.get("with")
        if raw_with is not None and not isinstance(raw_with, Mapping):
            raise ValueError("existing thin gate workflow has invalid with: mapping; reconcile manually")
        with_block = raw_with if isinstance(raw_with, Mapping) else {}
        extra_with = set(with_block) - _ALLOWED_THIN_WITH_KEYS
        if extra_with:
            raise ValueError(
                f"existing thin gate workflow defines unsupported with: inputs ({', '.join(sorted(map(str, extra_with)))}); reconcile manually"
            )
        if "pr_number" in with_block:
            raw_pr = with_block["pr_number"]
            if not isinstance(raw_pr, str) or " ".join(raw_pr.split()) != ("${{ needs.resolve.outputs.pr_number || github.event.inputs.pr_number || '' }}" if has_resolve else _STD_THIN_PR_NUMBER_EXPR):
                raise ValueError("existing thin gate workflow customizes with.pr_number; reconcile manually")
        if "head_sha" in with_block:
            raw_sha = with_block["head_sha"]
            if not isinstance(raw_sha, str) or " ".join(raw_sha.split()) != ("${{ needs.resolve.outputs.head_sha || github.event.inputs.head_sha || '' }}" if has_resolve else _STD_THIN_HEAD_SHA_EXPR):
                raise ValueError("existing thin gate workflow customizes with.head_sha; reconcile manually")
        rt_ref: str | None = None
        if "runtime_ref" in with_block:
            raw_rt = with_block["runtime_ref"]
            if not isinstance(raw_rt, str):
                raise ValueError("existing thin gate workflow has invalid with.runtime_ref; reconcile manually")
            rt_ref = validate_reusable_ref(raw_rt)
            if rt_ref != reusable_ref:
                raise ValueError(
                    f"existing thin gate workflow has mismatched with.runtime_ref ({rt_ref!r}) vs uses ref ({reusable_ref!r}); reconcile manually"
                )
        detected_app: bool | str = (
            _validate_bool_or_expr(with_block["use_github_app_token"], field="use_github_app_token")
            if "use_github_app_token" in with_block
            else False
        )
        detected_enable_am: bool | str = (
            _validate_bool_or_expr(with_block["enable_auto_merge"], field="enable_auto_merge")
            if "enable_auto_merge" in with_block
            else True
        )
        detected_gate_pub: str | None = None
        if "gate_publisher" in with_block and with_block["gate_publisher"] is not None:
            raw_gp = with_block["gate_publisher"]
            if not isinstance(raw_gp, str) or (raw_gp.strip() and raw_gp.strip() not in {"actions", "cloud_app"} and (not _GHA_EXPR_RE.fullmatch(raw_gp.strip()) or _NON_CALLER_CTX_RE.search(raw_gp.strip()))):
                raise ValueError("existing thin gate workflow has invalid with.gate_publisher; reconcile manually")
            detected_gate_pub = raw_gp.strip() or None
        raw_profile = with_block.get("lane_profile")
        lane_profile: str | None = None
        invalid_lane_profile = False
        if "lane_profile" in with_block:
            if isinstance(raw_profile, str):
                try:
                    lane_profile = _validate_lane_profile(raw_profile)
                except ValueError:
                    invalid_lane_profile = True
            else:
                invalid_lane_profile = True
        raw_policy_profile = with_block.get("policy_profile")
        policy_profile: str | None = None
        invalid_policy_profile = False
        if "policy_profile" in with_block:
            if isinstance(raw_policy_profile, str):
                try:
                    policy_profile = _validate_policy_profile(raw_policy_profile)
                except ValueError:
                    invalid_policy_profile = True
            else:
                invalid_policy_profile = True
        detected_secrets: dict[str, str] = {}
        invalid_secrets = False
        if "secrets" in job and job["secrets"] is not None:
            raw_secrets = job["secrets"]
            try:
                detected_secrets = _validate_secrets_map(raw_secrets)
                if "CODE_MOWER_GATE_CHECKS_TOKEN" in detected_secrets and not _reusable_ref_allows_explicit_checks_token(reusable_ref):
                    invalid_secrets = True
            except ValueError:
                invalid_secrets = True
        detected_author_inputs: dict[str, str] = {}
        invalid_author_inputs = False
        for key in ALLOWED_AUTHOR_INPUT_KEYS:
            if key in with_block:
                raw_val = with_block[key]
                if isinstance(raw_val, str) and not _has_control_chars(raw_val):
                    detected_author_inputs[key] = raw_val
                else:
                    invalid_author_inputs = True
        detected_wf_runs: tuple[str, ...] | None = None
        invalid_wf_runs = False
        try:
            detected_wf_runs = _extract_workflow_run_workflows(parsed, is_thin_caller=True)
        except ValueError:
            invalid_wf_runs = True
        guard_job = jobs["resolve"] if has_resolve else job
        invalid_job_if = "if" in guard_job and not _is_standard_thin_caller_job_if(guard_job.get("if"))
        invalid_permissions = False
        try:
            _validate_gate_permissions(parsed, jobs_to_check=(job,))
        except ValueError:
            invalid_permissions = True
        return {
            "reusable_gate_ref": reusable_ref,
            "runtime_ref": rt_ref,
            "use_github_app_token": detected_app,
            "enable_auto_merge": detected_enable_am,
            "gate_publisher": detected_gate_pub,
            "lane_profile": lane_profile,
            "invalid_lane_profile": invalid_lane_profile,
            "policy_profile": policy_profile,
            "invalid_policy_profile": invalid_policy_profile,
            "secrets": detected_secrets,
            "invalid_secrets": invalid_secrets,
            "author_inputs": detected_author_inputs or None,
            "invalid_author_inputs": invalid_author_inputs,
            "workflow_run_workflows": detected_wf_runs,
            "invalid_workflow_run_workflows": invalid_wf_runs,
            "has_required_triggers": not invalid_wf_runs and all(_gate_workflow_info(workflow_text, allow_standard=False)),
            "invalid_job_if": invalid_job_if,
            "job_if": (lambda s: s[3:-2].strip() if s.startswith("${{") and s.endswith("}}") else s)(" ".join(guard_job["if"].split())) if isinstance(guard_job.get("if"), str) else None,
            "invalid_permissions": invalid_permissions,
        }
    return None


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


def _gate_workflow_info(workflow_text: str, *, allow_standard: bool = True) -> tuple[bool, bool]:
    try:
        import yaml
        parsed = yaml.safe_load(workflow_text)
    except Exception:
        return False, False
    jobs = parsed.get("jobs") if isinstance(parsed, Mapping) else None
    thin_job = next((j for j in jobs.values() if isinstance(j, Mapping) and isinstance(j.get("uses"), str) and j["uses"].strip().startswith(f"{REUSABLE_GATE_WORKFLOW}@")), None) if isinstance(jobs, Mapping) else None
    recognized = thin_job is not None or (allow_standard and ("code-mower/gate" in workflow_text or "CODE_MOWER_GATE_LANES_JSON" in workflow_text))
    on_block = (parsed.get("on") if "on" in parsed else parsed.get(True)) if isinstance(parsed, Mapping) else None
    inputs = (on_block.get("workflow_dispatch") or {}).get("inputs") if isinstance(on_block, Mapping) and isinstance(on_block.get("workflow_dispatch"), Mapping) else None
    forwards = thin_job is None or (isinstance(w := thin_job.get("with"), Mapping) and isinstance(w.get("pr_number"), str) and "inputs.pr_number" in w["pr_number"] and isinstance(w.get("head_sha"), str) and "inputs.head_sha" in w["head_sha"])
    return recognized, isinstance(inputs, Mapping) and "pr_number" in inputs and "head_sha" in inputs and forwards
def installed_gate_workflow_filename(repo_root: str | Path | None = None) -> str:
    """Return the verified dispatchable gate workflow filename in `repo_root`, else `code-mower-gate.yml`."""
    if repo_root is not None:
        root = Path(repo_root)
        for rel, allow_std in (*((r, True) for r in GATE_WORKFLOW_RELPATHS), *((r, False) for r in THIN_WORKFLOW_RELPATHS)):
            p = root / rel
            try:
                if not p.is_symlink() and p.is_file() and all(_gate_workflow_info(p.read_text(encoding="utf-8"), allow_standard=allow_std)):
                    return p.name
            except (OSError, UnicodeDecodeError):
                continue
    return Path(GATE_WORKFLOW_RELPATH).name


def detect_thin_gate_caller_in_repo(repo_root: str | Path | None) -> dict[str, Any] | None:
    """Detect an existing thin reusable gate caller workflow in `repo_root`, ignoring unreadable files."""
    if repo_root is None:
        return None
    for rel_path in (*GATE_WORKFLOW_RELPATHS, *THIN_WORKFLOW_RELPATHS):
        gate_path = Path(repo_root) / rel_path
        try:
            if gate_path.is_symlink() or not gate_path.is_file():
                continue
            detected = detect_thin_gate_caller(gate_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
        if detected is not None:
            return detected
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


def _is_standard_thin_caller_job_if(raw_if: Any) -> bool:
    if not isinstance(raw_if, str):
        return False
    norm = " ".join(raw_if.split())
    if norm.startswith("${{") and norm.endswith("}}"):
        norm = norm[3:-2].strip()
    if norm == _STD_GATE_JOB_IF_SIMPLE:
        return True
    return (
        norm.startswith(_STD_GATE_JOB_IF_PREFIX)
        and norm.endswith(_STD_GATE_JOB_IF_SUFFIX)
        and "'" not in norm[len(_STD_GATE_JOB_IF_PREFIX) : len(norm) - len(_STD_GATE_JOB_IF_SUFFIX)]
    )


def _is_standard_gate_job_if(raw_if: Any) -> bool:
    if raw_if is None or raw_if is True:
        return True
    if not isinstance(raw_if, str):
        return False
    norm = " ".join(raw_if.split())
    if norm.startswith("${{") and norm.endswith("}}"):
        norm = norm[3:-2].strip()
    if not norm or norm.lower() == "true":
        return True
    return _is_standard_thin_caller_job_if(raw_if)


def _parse_standalone_auto_merge_literal(expr: str) -> bool:
    inner = expr[3:-2].strip()
    if inner.lower() == "true" or inner in {"'true'", '"true"'}:
        return True
    if inner.lower() == "false" or inner in {"'false'", '"false"'}:
        return False
    if _SINGLE_QUOTED_LITERAL_RE.fullmatch(inner):
        return False
    raise ValueError(
        "existing standalone gate uses a dynamic CODE_MOWER_GATE_ENABLE_AUTO_MERGE expression "
        "whose exact case-sensitive shell semantics cannot be losslessly migrated; reconcile manually"
    )


def _if_expr_to_bool_expr(expr: str) -> bool | str:
    inner = expr[3:-2].strip()
    lower = inner.lower()
    if lower == "true":
        return True
    if lower == "false":
        return False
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


def _is_standalone_app_token_step(step: Mapping[str, Any]) -> bool:
    with_map = step.get("with")
    if not isinstance(with_map, Mapping):
        return False
    uses = str(step.get("uses") or "")
    if uses.startswith("actions/create-github-app-token") and "app-id" in with_map and "private-key" in with_map:
        return True
    vals = " ".join(str(v) for v in with_map.values())
    return "secrets.CODE_MOWER_APP_ID" in vals and "secrets.CODE_MOWER_APP_PRIVATE_KEY" in vals


def _extract_standalone_secret_expr(raw: Any, *, field: str) -> str:
    expr = _validate_gha_expr(raw, field=field)
    inner = expr[3:-2].strip()
    if _NON_SECRET_CTX_RE.search(inner) or "secrets." not in inner:
        raise ValueError(
            f"existing standalone gate uses an unportable {field} expression; reconcile manually"
        )
    return expr


def _parse_standalone_automerge_token_expr(raw: Any) -> dict[str, str]:
    expr = _validate_gha_expr(raw, field="CODE_MOWER_GATE_AUTOMERGE_TOKEN")
    inner = expr[3:-2].strip()
    if _NON_SECRET_CTX_RE.search(inner):
        raise ValueError(
            "existing standalone gate uses an unportable CODE_MOWER_GATE_AUTOMERGE_TOKEN expression; reconcile manually"
        )
    parts = [part.strip() for part in inner.split("||")]
    secret_refs: list[str] = []
    for part in parts:
        if part in {"''", '""'}:
            continue
        if not _SECRET_REF_RE.fullmatch(part):
            raise ValueError(
                "existing standalone gate uses an unportable CODE_MOWER_GATE_AUTOMERGE_TOKEN expression; reconcile manually"
            )
        ref = f"${{{{ {part} }}}}"
        if ref not in secret_refs:
            secret_refs.append(ref)
    if not secret_refs or len(secret_refs) > 2:
        raise ValueError(
            "existing standalone gate uses an unportable CODE_MOWER_GATE_AUTOMERGE_TOKEN expression; reconcile manually"
        )
    out = {"CODE_MOWER_GATE_AUTOMERGE_TOKEN": secret_refs[0]}
    if len(secret_refs) == 2:
        out["DISPATCH_TOKEN"] = secret_refs[1]
    return out


def _is_standard_gh_token_expr(raw: Any, app_step_ids: set[str]) -> bool:
    if not isinstance(raw, str):
        return False
    norm = " ".join(raw.split())
    allowed = {"${{ github.token }}", "${{ secrets.GITHUB_TOKEN }}"}
    for sid in app_step_ids:
        allowed.update(
            (
                f"${{{{ steps.{sid}.outputs.token || github.token }}}}",
                f"${{{{ steps.{sid}.outputs.token || secrets.GITHUB_TOKEN }}}}",
            )
        )
    return norm in allowed


def existing_gate_workflow_run_workflows(repo_root: str | Path | None) -> tuple[str, ...] | None:
    """Return preserved `on.workflow_run.workflows` list from an existing thin or standalone gate."""
    if repo_root is None:
        return None
    gate_path = Path(repo_root) / GATE_WORKFLOW_RELPATH
    try:
        if gate_path.is_symlink() or not gate_path.is_file():
            return None
        text = gate_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    import yaml

    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    if not isinstance(parsed, Mapping):
        return None
    jobs = parsed.get("jobs")
    prefix = f"{REUSABLE_GATE_WORKFLOW}@"
    is_thin = isinstance(jobs, Mapping) and any(
        isinstance(job, Mapping) and isinstance(job.get("uses"), str) and job["uses"].startswith(prefix)
        for job in jobs.values()
    )
    return _extract_workflow_run_workflows(parsed, is_thin_caller=is_thin)


def _is_standard_app_slug_expr(raw: Any, app_step_ids: set[str]) -> bool:
    if not isinstance(raw, str):
        return False
    norm = " ".join(raw.split())
    allowed = {"", "''", '""'}
    for sid in app_step_ids:
        allowed.update((
            f"${{{{ steps.{sid}.outputs.app-slug }}}}",
            f"${{{{ steps.{sid}.outputs.app-slug || '' }}}}",
            f'${{{{ steps.{sid}.outputs.app-slug || "" }}}}',
        ))
    return norm in allowed


def _validate_standalone_gate_env(
    env_map: Mapping[str, Any],
    *,
    expected_env: Mapping[str, str | Sequence[str]] | None = None,
    app_step_ids: set[str] | None = None,
) -> None:
    for key, val in env_map.items():
        if not isinstance(key, str) or not key.startswith("CODE_MOWER_"):
            continue
        if key in _STANDARD_STANDALONE_HANDLED_ENV_KEYS:
            continue
        if key == "CODE_MOWER_GATE_APP_SLUG":
            if app_step_ids is None or not _is_standard_app_slug_expr(val, app_step_ids):
                raise ValueError(
                    "existing standalone gate customizes CODE_MOWER_GATE_APP_SLUG; reconcile manually"
                )
            continue
        if key in _STANDARD_STANDALONE_JSON_ENV_KEYS:
            if not isinstance(val, str):
                raise ValueError(
                    f"existing standalone gate has invalid {key} JSON value; reconcile manually"
                )
            try:
                actual_obj = json.loads(val)
            except json.JSONDecodeError:
                raise ValueError(
                    f"existing standalone gate has malformed {key} JSON; reconcile manually"
                ) from None
            if expected_env is not None and key in expected_env:
                expected_val = expected_env[key]
                accepted_vals = (expected_val,) if isinstance(expected_val, str) else tuple(expected_val)
                if not any(actual_obj == json.loads(candidate) for candidate in accepted_vals):
                    raise ValueError(
                        f"existing standalone gate customizes {key} relative to code-mower.yml; reconcile manually"
                    )
            continue
        if key == "CODE_MOWER_GATE_CONTEXT":
            if str(val).strip() != "code-mower/gate":
                raise ValueError(
                    f"existing standalone gate customizes CODE_MOWER_GATE_CONTEXT ({val!r}); reconcile manually"
                )
            continue
        if key in _STANDARD_STANDALONE_OVERRIDE_ENV_VARS:
            var_name = _STANDARD_STANDALONE_OVERRIDE_ENV_VARS[key]
            if not isinstance(val, str) or not _is_default_standalone_author_expr(var_name, val):
                raise ValueError(
                    f"existing standalone gate customizes {key} ({val!r}); reconcile manually"
                )
            continue
        if key in _STANDARD_STANDALONE_CONFIG_ENV_KEYS:
            if expected_env is not None and key in expected_env:
                if val is None:
                    actual = ""
                elif type(val) is bool:
                    actual = "true" if val else "false"
                else:
                    actual = str(val).strip()
                if key == "CODE_MOWER_OWNER_LOGIN" and actual.lower() == "todo_owner_login":
                    actual = ""
                if actual != expected_env[key]:
                    raise ValueError(
                        f"existing standalone gate customizes {key} ({val!r} != {expected_env[key]!r}); reconcile manually"
                    )
            continue
        raise ValueError(
            f"existing standalone gate defines custom {key} override that cannot be preserved in a thin caller; reconcile manually"
        )


def _normalize_run_script(text: str) -> str:
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


@functools.lru_cache(maxsize=16)
def _canonical_standalone_gate_run_scripts(raw_override: str | None = None) -> frozenset[str]:
    import yaml

    template_path = Path(__file__).resolve().parent / "templates" / "workflows" / "code-mower-gate.yml.j2"
    try:
        raw = template_path.read_text(encoding="utf-8") if raw_override is None else raw_override
    except (OSError, UnicodeDecodeError):
        return frozenset()
    cleaned = (
        raw.replace("{% raw %}", "")
        .replace("{% endraw %}", "")
        .replace("__GATE_AUTHOR_ENV_ASSIGNMENTS__", '          CLAUDE_AUDIT_BOT_AUTHORS: ""')
    )
    try:
        parsed = yaml.safe_load(cleaned)
    except yaml.YAMLError:
        return frozenset()
    if not isinstance(parsed, Mapping):
        return frozenset()
    jobs = parsed.get("jobs")
    if not isinstance(jobs, Mapping):
        return frozenset()
    scripts: set[str] = set()
    for job in jobs.values():
        if not isinstance(job, Mapping) or not isinstance(job.get("steps"), list):
            continue
        for step in job["steps"]:
            if isinstance(step, Mapping) and isinstance(step.get("run"), str):
                norm = _normalize_run_script(step["run"])
                if norm:
                    scripts.add(norm)
    if raw_override is None:
        from . import upgrade as cm_upgrade
        pkg_root = Path(__file__).resolve().parent
        for _, prior in cm_upgrade._reconstruct_prior_workflow_templates("code-mower-gate.yml.j2", raw, cm_upgrade._load_workflow_baselines(pkg_root, pkg_root)):
            scripts.update(_canonical_standalone_gate_run_scripts(prior))
    return frozenset(scripts)


def _is_standard_standalone_gate_step(step: Mapping[str, Any]) -> bool:
    uses = step.get("uses")
    has_run = "run" in step and step["run"] is not None
    if uses is not None:
        if has_run or not isinstance(uses, str):
            return False
        stripped = uses.strip()
        return (
            stripped.startswith("actions/checkout@")
            or stripped.startswith("actions/setup-python@")
            or _is_standalone_app_token_step(step)
        )
    if not has_run or not isinstance(step.get("run"), str):
        return False
    norm_run = _normalize_run_script(step["run"])
    return bool(norm_run) and norm_run in _canonical_standalone_gate_run_scripts()


def _is_standard_standalone_step_if(step: Mapping[str, Any]) -> bool:
    if _is_standalone_app_token_step(step):
        return True
    raw_if = step.get("if")
    if raw_if is None or raw_if is True:
        return True
    if not isinstance(raw_if, str):
        return False
    norm = " ".join(raw_if.split())
    if norm.startswith("${{") and norm.endswith("}}"):
        norm = norm[3:-2].strip()
    if not norm or norm.lower() == "true":
        return True
    run_text = str(step.get("run") or "")
    if (
        "CODE_MOWER_GATE_OVERRIDE_LABEL" in run_text or "CODE_MOWER_GATE_OVERRIDE_CLEAR_FAILED" in run_text
    ) and norm == _STD_CLEAR_OVERRIDE_STEP_IF:
        return True
    return False


def _validate_standalone_action_step_with(step: Mapping[str, Any]) -> None:
    uses = str(step.get("uses") or "").strip()
    raw_with = step.get("with")
    if raw_with is None:
        return
    if not isinstance(raw_with, Mapping):
        raise ValueError(f"existing standalone gate step ({uses!r}) has invalid with: mapping; reconcile manually")
    if uses.startswith("actions/checkout@"):
        extra = set(raw_with) - {"ref", "persist-credentials"}
        if extra:
            raise ValueError(
                f"existing standalone gate checkout step defines custom inputs ({', '.join(sorted(map(str, extra)))}); reconcile manually"
            )
        if "ref" in raw_with:
            raw_ref = raw_with["ref"]
            if not isinstance(raw_ref, str) or " ".join(raw_ref.split()) != _STD_CHECKOUT_REF_EXPR:
                raise ValueError(
                    f"existing standalone gate checkout step customizes ref ({raw_ref!r}); reconcile manually"
                )
        if "persist-credentials" in raw_with and raw_with["persist-credentials"] is not False:
            raise ValueError(
                "existing standalone gate checkout step customizes persist-credentials; reconcile manually"
            )
    elif uses.startswith("actions/setup-python@"):
        extra = set(raw_with) - {"python-version"}
        if extra:
            raise ValueError(
                f"existing standalone gate setup-python step defines custom inputs ({', '.join(sorted(map(str, extra)))}); reconcile manually"
            )
        if "python-version" in raw_with and str(raw_with["python-version"]).strip() != "3.12":
            raise ValueError(
                f"existing standalone gate setup-python step customizes python-version ({raw_with['python-version']!r}); reconcile manually"
            )


def _validate_standalone_job_shape(parsed: Mapping[str, Any], job: Mapping[str, Any]) -> None:
    extra_top = set(parsed) - _ALLOWED_STANDALONE_TOP_KEYS
    if extra_top:
        raise ValueError(
            f"existing standalone gate defines unsupported top-level keys ({', '.join(sorted(map(str, extra_top)))}); reconcile manually"
        )
    extra_job = set(job) - _ALLOWED_STANDALONE_JOB_KEYS
    if extra_job:
        raise ValueError(
            f"existing standalone gate job defines unsupported keys ({', '.join(sorted(map(str, extra_job)))}); reconcile manually"
        )
    if "runs-on" in job and job["runs-on"] != "ubuntu-latest":
        raise ValueError(
            f"existing standalone gate job customizes runs-on ({job['runs-on']!r}); reconcile manually"
        )
    if "timeout-minutes" in job:
        tm = job["timeout-minutes"]
        if type(tm) is not int or tm != 5:
            raise ValueError(
                f"existing standalone gate job customizes timeout-minutes ({tm!r}); reconcile manually"
            )
    if "concurrency" in job:
        conc = job["concurrency"]
        if (
            not isinstance(conc, Mapping)
            or set(conc) - {"group", "cancel-in-progress"}
            or not isinstance(conc.get("group"), str)
            or not conc["group"].strip().startswith("code-mower-gate-")
            or conc.get("cancel-in-progress") is not False
        ):
            raise ValueError(
                "existing standalone gate job defines custom concurrency settings; reconcile manually"
            )


def _validate_standalone_app_token_with(with_map: Mapping[str, Any]) -> None:
    extra_keys = set(with_map) - {"app-id", "private-key", *_STANDARD_APP_TOKEN_PERMISSIONS}
    if extra_keys:
        raise ValueError(
            "existing standalone gate sets custom create-github-app-token inputs "
            f"({', '.join(sorted(map(str, extra_keys)))}); reconcile manually"
        )
    perm_keys = {k for k in with_map if k in _STANDARD_APP_TOKEN_PERMISSIONS}
    if perm_keys and {k: with_map[k] for k in perm_keys} != _STANDARD_APP_TOKEN_PERMISSIONS:
        raise ValueError(
            "existing standalone gate sets custom create-github-app-token permissions "
            "that differ from the reusable gate; reconcile manually"
        )


def existing_gate_secret_mappings(
    repo_root: str | Path | None,
    *,
    expected_env: Mapping[str, str | Sequence[str]] | None = None,
) -> dict[str, str] | None:
    """Return preserved `secrets:` mappings for an existing thin or standalone gate workflow."""
    if repo_root is None:
        return None
    gate_path = Path(repo_root) / GATE_WORKFLOW_RELPATH
    try:
        if gate_path.is_symlink() or not gate_path.is_file():
            return None
        text = gate_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    detected = detect_thin_gate_caller(text)
    if detected is not None:
        if detected.get("invalid_secrets"):
            raise ValueError("existing thin gate workflow has unsupported secrets configuration; reconcile manually")
        return detected["secrets"]
    import yaml

    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    if not isinstance(parsed, Mapping):
        return None
    jobs = parsed.get("jobs")
    if not isinstance(jobs, Mapping):
        return None
    if len(jobs) > 1:
        raise ValueError(
            f"existing standalone gate workflow defines additional jobs ({', '.join(sorted(map(str, jobs)))}); reconcile manually"
        )
    wf_env = parsed.get("env") if isinstance(parsed.get("env"), Mapping) else {}
    _validate_standalone_gate_env(wf_env, expected_env=expected_env)
    for tok_var in ("GH_TOKEN", "GITHUB_TOKEN"):
        if tok_var in wf_env and not _is_standard_gh_token_expr(wf_env[tok_var], set()):
            raise ValueError(
                f"existing standalone gate uses a custom {tok_var} binding that cannot be preserved in a thin caller; reconcile manually"
            )
    app_secrets: dict[str, str] = {}
    token_secrets: dict[str, str] = {}
    active_job_list: list[Mapping[str, Any]] = []
    for job in jobs.values():
        if not isinstance(job, Mapping) or _is_disabled_gha_if(job.get("if")):
            continue
        active_job_list.append(job)
        _validate_standalone_job_shape(parsed, job)
        if not _is_standard_gate_job_if(job.get("if")):
            raise ValueError(
                "existing standalone gate job uses a custom if: condition that cannot be preserved in a thin caller; reconcile manually"
            )
        job_env = job.get("env") if isinstance(job.get("env"), Mapping) else {}
        _validate_standalone_gate_env(job_env, expected_env=expected_env)
        steps = job.get("steps")
        if not isinstance(steps, list):
            steps = []
        step_by_id = {str(s["id"]): s for s in steps if isinstance(s, Mapping) and s.get("id")}
        disabled_ids = {sid for sid, s in step_by_id.items() if _is_disabled_gha_if(s.get("if"))}
        app_step_ids = {
            str(s["id"])
            for s in steps
            if isinstance(s, Mapping)
            and s.get("id")
            and not _is_disabled_gha_if(s.get("if"))
            and not any(f"steps.{sid}.outputs." in str(s.get("if") or "") for sid in disabled_ids)
            and _is_standalone_app_token_step(s)
        }
        for tok_var in ("GH_TOKEN", "GITHUB_TOKEN"):
            if tok_var in job_env and not _is_standard_gh_token_expr(job_env[tok_var], app_step_ids):
                raise ValueError(
                    f"existing standalone gate uses a custom {tok_var} binding that cannot be preserved in a thin caller; reconcile manually"
                )
        for step in steps:
            if not isinstance(step, Mapping) or _is_disabled_gha_if(step.get("if")):
                continue
            step_if = str(step.get("if") or "")
            if any(f"steps.{sid}.outputs." in step_if for sid in disabled_ids):
                continue
            if not _is_standard_standalone_gate_step(step):
                step_label = str(step.get("name") or step.get("uses") or step.get("id") or "custom step")
                raise ValueError(
                    f"existing standalone gate contains custom step ({step_label!r}) that cannot be preserved in a thin caller; reconcile manually"
                )
            extra_step_keys = set(step) - _ALLOWED_STANDALONE_STEP_KEYS
            if extra_step_keys:
                step_label = str(step.get("name") or step.get("uses") or step.get("id") or "gate step")
                raise ValueError(
                    f"existing standalone gate step ({step_label!r}) defines unsupported keys ({', '.join(sorted(map(str, extra_step_keys)))}); reconcile manually"
                )
            if "continue-on-error" in step:
                if _is_standalone_app_token_step(step):
                    if step["continue-on-error"] is not True:
                        raise ValueError(
                            "existing standalone gate App-token step customizes continue-on-error; reconcile manually"
                        )
                elif step["continue-on-error"] is not False:
                    step_label = str(step.get("name") or step.get("uses") or step.get("id") or "gate step")
                    raise ValueError(
                        f"existing standalone gate step ({step_label!r}) sets continue-on-error; reconcile manually"
                    )
            if not _is_standard_standalone_step_if(step):
                step_label = str(step.get("name") or step.get("uses") or step.get("id") or "gate step")
                raise ValueError(
                    f"existing standalone gate step ({step_label!r}) uses a custom if: condition that cannot be preserved in a thin caller; reconcile manually"
                )
            _validate_standalone_action_step_with(step)
            if _is_standalone_app_token_step(step):
                with_map = step["with"]
                _validate_standalone_app_token_with(with_map)
                for sec_key, with_key in (
                    ("CODE_MOWER_APP_ID", "app-id"),
                    ("CODE_MOWER_APP_PRIVATE_KEY", "private-key"),
                ):
                    expr = _extract_standalone_secret_expr(with_map.get(with_key), field=sec_key)
                    if sec_key in app_secrets and app_secrets[sec_key] != expr:
                        raise ValueError(f"conflicting {sec_key} bindings in standalone gate; reconcile manually")
                    app_secrets[sec_key] = expr
            step_env = step.get("env") if isinstance(step.get("env"), Mapping) else {}
            _validate_standalone_gate_env(step_env, expected_env=expected_env, app_step_ids=app_step_ids)
            for tok_var in ("GH_TOKEN", "GITHUB_TOKEN"):
                if tok_var in step_env and not _is_standard_gh_token_expr(step_env[tok_var], app_step_ids):
                    raise ValueError(
                        f"existing standalone gate uses a custom {tok_var} binding that cannot be preserved in a thin caller; reconcile manually"
                    )
            run_text = str(step.get("run") or "")
            is_gate_step = (
                "CODE_MOWER_GATE_AUTOMERGE_TOKEN" in step_env
                or "DISPATCH_TOKEN" in step_env
                or "CODE_MOWER_GATE_AUTOMERGE_TOKEN" in run_text
                or "gh pr merge" in run_text
            )
            if is_gate_step:
                raw_am = step_env.get(
                    "CODE_MOWER_GATE_AUTOMERGE_TOKEN",
                    job_env.get("CODE_MOWER_GATE_AUTOMERGE_TOKEN", wf_env.get("CODE_MOWER_GATE_AUTOMERGE_TOKEN")),
                )
                if raw_am is not None:
                    for sec_key, expr in _parse_standalone_automerge_token_expr(raw_am).items():
                        if sec_key in token_secrets and token_secrets[sec_key] != expr:
                            raise ValueError(f"conflicting {sec_key} bindings in standalone gate; reconcile manually")
                        token_secrets[sec_key] = expr
                raw_disp = step_env.get(
                    "DISPATCH_TOKEN",
                    job_env.get("DISPATCH_TOKEN", wf_env.get("DISPATCH_TOKEN")),
                )
                if raw_disp is not None:
                    disp_expr = _extract_standalone_secret_expr(raw_disp, field="DISPATCH_TOKEN")
                    if "DISPATCH_TOKEN" in token_secrets and token_secrets["DISPATCH_TOKEN"] != disp_expr:
                        raise ValueError("conflicting DISPATCH_TOKEN bindings in standalone gate; reconcile manually")
                    token_secrets["DISPATCH_TOKEN"] = disp_expr
    if jobs and not active_job_list:
        raise ValueError("existing standalone gate has all jobs statically disabled; reconcile manually")
    _validate_gate_permissions(parsed, jobs_to_check=active_job_list)
    result: dict[str, str] = {}
    result.update(token_secrets)
    result.update(app_secrets)
    return result


def _is_default_standalone_author_expr(env_name: str, value: str) -> bool:
    norm = " ".join(value.split())
    return norm in {
        f"${{{{ vars.{env_name} || '' }}}}",
        f"${{{{ vars.{env_name} }}}}",
        f'${{{{ vars.{env_name} || "" }}}}',
    }


def app_secret_names_from_mappings(
    secrets_map: Mapping[str, str] | None,
    *,
    fill_defaults: bool = True,
) -> tuple[str, ...]:
    """Return the actual GitHub secret names referenced for App-token forwarding."""
    names: list[str] = []
    for key in _APP_SECRET_KEYS:
        if isinstance(secrets_map, Mapping):
            if key not in secrets_map and not fill_defaults:
                continue
            expr = secrets_map.get(key)
        else:
            expr = None
        found = _SECRET_NAME_IN_EXPR_RE.findall(expr) if isinstance(expr, str) else []
        for secret_name in (found or [key]):
            if secret_name not in names:
                names.append(secret_name)
    return tuple(names)


def _format_authors_json_arg(env_name: str, override_val: str | None) -> str:
    if override_val is None or _is_default_standalone_author_expr(env_name, override_val):
        return f"toJSON(vars.{env_name} || '')"
    if "${{" in override_val:
        inner = override_val[3:-2].strip()
        return f"toJSON({inner})"
    escaped = override_val.replace("'", "''")
    return f"toJSON('{escaped}')"


def existing_gate_author_inputs(
    repo_root: str | Path | None,
    *,
    author_env_vars: Sequence[str] = DEFAULT_AUTHOR_ENV_VARS,
) -> dict[str, str] | None:
    """Return preserved audit author `with:` inputs for an existing thin or standalone gate workflow."""
    if repo_root is None:
        return None
    gate_path = Path(repo_root) / GATE_WORKFLOW_RELPATH
    try:
        if gate_path.is_symlink() or not gate_path.is_file():
            return None
        text = gate_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    detected = detect_thin_gate_caller(text)
    if detected is not None:
        if detected.get("invalid_author_inputs"):
            raise ValueError("existing thin gate workflow has unsupported audit author inputs; reconcile manually")
        return detected.get("author_inputs")
    import yaml

    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    if not isinstance(parsed, Mapping):
        return None
    jobs = parsed.get("jobs")
    if not isinstance(jobs, Mapping):
        return None
    if len(jobs) > 1:
        raise ValueError(
            f"existing standalone gate workflow defines additional jobs ({', '.join(sorted(map(str, jobs)))}); reconcile manually"
        )
    wf_env = parsed.get("env") if isinstance(parsed.get("env"), Mapping) else {}
    known_map = {
        "CLAUDE_AUDIT_BOT_AUTHORS": "claude_audit_bot_authors",
        "CODEX_BOT_AUTHORS": "codex_audit_bot_authors",
        "CODEX_AUDIT_BOT_AUTHORS": "codex_audit_bot_authors",
        "AUDIT_BOT_AUTHORS_JSON": "audit_bot_authors_json",
    }
    tracked_env_vars = list(dict.fromkeys((*_validate_author_env_vars(author_env_vars), "CLAUDE_AUDIT_BOT_AUTHORS", "CODEX_BOT_AUTHORS", "CODEX_AUDIT_BOT_AUTHORS", "AUDIT_BOT_AUTHORS_JSON")))
    per_env_vals: dict[str, str] = {}
    custom_envs: set[str] = set()
    for job in jobs.values():
        if not isinstance(job, Mapping) or _is_disabled_gha_if(job.get("if")):
            continue
        job_env = job.get("env") if isinstance(job.get("env"), Mapping) else {}
        _validate_standalone_gate_env(job_env)
        steps = job.get("steps")
        if not isinstance(steps, list):
            continue
        for step in steps:
            if not isinstance(step, Mapping) or _is_disabled_gha_if(step.get("if")):
                continue
            step_env = step.get("env") if isinstance(step.get("env"), Mapping) else {}
            run_text = str(step.get("run") or "")
            step_author_keys = [k for k in (*step_env, *job_env, *wf_env) if isinstance(k, str) and (k in tracked_env_vars or _BOT_AUTHORS_ENV_RE.fullmatch(k))]
            has_author_env = any(k in step_env for k in step_author_keys)
            is_gate_step = has_author_env or "code-mower/gate" in run_text or "audit_labeler_lib" in run_text
            if not is_gate_step:
                continue
            for env_name in dict.fromkeys((*tracked_env_vars, *step_author_keys)):
                raw = step_env.get(env_name, job_env.get(env_name, wf_env.get(env_name)))
                if raw is None:
                    continue
                if not isinstance(raw, str) or _has_control_chars(raw):
                    raise ValueError(f"existing standalone gate has invalid {env_name} value; reconcile manually")
                if "${{" in raw:
                    expr = _validate_gha_expr(raw, field=env_name)
                    if _NON_CALLER_CTX_RE.search(expr[3:-2]):
                        raise ValueError(
                            f"existing standalone gate uses an unportable {env_name} expression; reconcile manually"
                        )
                    val = expr
                else:
                    val = raw
                if not _is_default_standalone_author_expr(env_name, val):
                    custom_envs.add(env_name)
                if env_name in per_env_vals and per_env_vals[env_name] != val:
                    raise ValueError(f"conflicting {env_name} bindings in standalone gate; reconcile manually")
                per_env_vals[env_name] = val
    if not custom_envs:
        return None
    extra_custom = sorted(k for k in custom_envs if k not in known_map)
    if extra_custom:
        if "AUDIT_BOT_AUTHORS_JSON" in custom_envs:
            raise ValueError(
                "conflicting AUDIT_BOT_AUTHORS_JSON and per-lane author overrides in standalone gate; reconcile manually"
            )
        if (
            "CODEX_BOT_AUTHORS" in per_env_vals
            and "CODEX_AUDIT_BOT_AUTHORS" in per_env_vals
            and per_env_vals["CODEX_BOT_AUTHORS"] != per_env_vals["CODEX_AUDIT_BOT_AUTHORS"]
        ):
            raise ValueError("conflicting codex_audit_bot_authors bindings in standalone gate; reconcile manually")
        if "CODEX_AUDIT_BOT_AUTHORS" in custom_envs and "CODEX_BOT_AUTHORS" not in custom_envs:
            per_env_vals["CODEX_BOT_AUTHORS"] = per_env_vals["CODEX_AUDIT_BOT_AUTHORS"]
            custom_envs.add("CODEX_BOT_AUTHORS")
        all_custom_envs = sorted(k for k in custom_envs if k != "AUDIT_BOT_AUTHORS_JSON")
        json_env_order = list(dict.fromkeys((*_validate_author_env_vars(author_env_vars), *all_custom_envs)))
        pairs = ",".join(f'"{name}":{{{idx}}}' for idx, name in enumerate(json_env_order))
        args = ", ".join(_format_authors_json_arg(name, per_env_vals.get(name)) for name in json_env_order)
        return {"audit_bot_authors_json": f"${{{{ format('{{{{{pairs}}}}}', {args}) }}}}"}
    resolved: dict[str, str] = {}
    for env_name, val in per_env_vals.items():
        if env_name not in known_map:
            continue
        target_key = known_map[env_name]
        if target_key in resolved and resolved[target_key] != val:
            raise ValueError(f"conflicting {target_key} bindings in standalone gate; reconcile manually")
        resolved[target_key] = val
    return resolved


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
    if len(jobs) > 1:
        raise ValueError(
            f"existing standalone gate workflow defines additional jobs ({', '.join(sorted(map(str, jobs)))}); reconcile manually"
        )
    active_jobs = 0
    for job in jobs.values():
        if not isinstance(job, Mapping) or _is_disabled_gha_if(job.get("if")):
            continue
        active_jobs += 1
        if not _is_standard_gate_job_if(job.get("if")):
            raise ValueError(
                "existing standalone gate job uses a custom if: condition that cannot be preserved in a thin caller; reconcile manually"
            )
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
            if _is_standalone_app_token_step(step):
                _validate_standalone_app_token_with(step["with"])
                return _resolve_standalone_app_step_if(step.get("if"), step_by_id=step_by_id)
    if jobs and active_jobs == 0:
        raise ValueError("existing standalone gate has all jobs statically disabled; reconcile manually")
    return False


def _parse_auto_merge_env(env_map: Any) -> bool | None:
    if not isinstance(env_map, Mapping) or "CODE_MOWER_GATE_ENABLE_AUTO_MERGE" not in env_map:
        return None
    raw = env_map["CODE_MOWER_GATE_ENABLE_AUTO_MERGE"]
    if type(raw) is bool:
        return raw
    if isinstance(raw, str):
        if raw == "true":
            return True
        if raw == "false":
            return False
        if "${{" in raw:
            if not (raw.startswith("${{") and raw.endswith("}}")):
                raise ValueError(
                    "existing standalone gate uses an interpolated CODE_MOWER_GATE_ENABLE_AUTO_MERGE "
                    "expression that cannot be losslessly migrated; reconcile manually"
                )
            validated = _validate_gha_expr(raw, field="CODE_MOWER_GATE_ENABLE_AUTO_MERGE")
            if _NON_CALLER_CTX_RE.search(validated[3:-2]):
                raise ValueError(
                    "existing gate workflow uses a job- or step-scoped CODE_MOWER_GATE_ENABLE_AUTO_MERGE "
                    "expression that is unavailable in a reusable workflow caller"
                )
            return _parse_standalone_auto_merge_literal(validated)
        return False
    return False


def _combine_auto_merge_values(values: Sequence[bool | str]) -> bool | str:
    unique = list(dict.fromkeys(values))
    if len(unique) > 1:
        raise ValueError(
            "existing standalone gate has conflicting CODE_MOWER_GATE_ENABLE_AUTO_MERGE settings "
            "across active jobs or steps; reconcile manually"
        )
    return unique[0]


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
            if not isinstance(job, Mapping) or _is_disabled_gha_if(job.get("if")):
                continue
            job_val = _parse_auto_merge_env(job.get("env"))
            inherited = job_val if job_val is not None else wf_val
            effective = inherited
            steps = job.get("steps")
            if isinstance(steps, list):
                step_by_id = {str(s["id"]): s for s in steps if isinstance(s, Mapping) and s.get("id")}
                disabled_ids = {sid for sid, s in step_by_id.items() if _is_disabled_gha_if(s.get("if"))}
                gate_step_vals: list[bool | str] = []
                for step in steps:
                    if not isinstance(step, Mapping) or _is_disabled_gha_if(step.get("if")):
                        continue
                    step_if = str(step.get("if") or "")
                    if any(f"steps.{sid}.outputs." in step_if for sid in disabled_ids):
                        continue
                    run_text = str(step.get("run") or "")
                    if (
                        "CODE_MOWER_GATE_ENABLE_AUTO_MERGE" in run_text
                        or "code-mower/gate" in run_text
                        or "gh pr merge" in run_text
                    ):
                        if not _is_standard_standalone_step_if(step):
                            step_label = str(step.get("name") or step.get("id") or "gate step")
                            raise ValueError(
                                f"existing standalone gate step ({step_label!r}) uses a custom if: condition that cannot be preserved in a thin caller; reconcile manually"
                            )
                        step_val = _parse_auto_merge_env(step.get("env"))
                        gate_step_vals.append(
                            step_val if step_val is not None else (False if inherited is None else inherited)
                        )
                if gate_step_vals:
                    effective = _combine_auto_merge_values(gate_step_vals)
            if effective is not None:
                job_results.append(effective)
        if job_results:
            return _combine_auto_merge_values(job_results)
    return False if wf_val is None else wf_val

"""Human-owned GitHub token posture checks."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
import re
from typing import Any, Mapping, Sequence
import yaml

from .common import (
    OBSERVER_ADOPTION_POSTURES,
    DoctorCheck,
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_SKIP,
    STATUS_WARN,
)
from .github_api import _github_api_json

DEFAULT_HUMAN_TOKEN_SECRET = "DISPATCH_TOKEN"
DEFAULT_HUMAN_TOKEN_EXPIRES_VAR = "DISPATCH_TOKEN_EXPIRES_AT"
DEFAULT_GATE_AUTOMERGE_TOKEN_SECRET = "CODE_MOWER_GATE_" + "AUTOMERGE_TOKEN"
GITHUB_APP_ID_SECRET = "CODE_MOWER_APP_ID"
GITHUB_APP_PRIVATE_KEY_SECRET = "CODE_MOWER_APP_" + "PRIVATE_KEY"
EXPIRY_WARNING_DAYS = 14
NON_EXPIRING_TOKEN_VALUE = "never"
EXPIRY_PLACEHOLDER_VALUES = {"YYYY-MM-DD", "<YYYY-MM-DD>"}


def probe_github_app_secrets(*, gh_path: str, slug: str, http_timeout: int) -> dict[str, bool]:
    app_id_payload, _ = _github_api_json(gh_path, f"repos/{slug}/actions/secrets/{GITHUB_APP_ID_SECRET}", http_timeout=http_timeout)
    if app_id_payload is None:
        return {"app_id_present": False, "private_key_present": False, "configured": False}
    key_payload, _ = _github_api_json(gh_path, f"repos/{slug}/actions/secrets/{GITHUB_APP_PRIVATE_KEY_SECRET}", http_timeout=http_timeout)
    has_key = key_payload is not None
    return {"app_id_present": True, "private_key_present": has_key, "configured": has_key}


def _iter_strings(obj: Any, *, key: str = "") -> Sequence[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if isinstance(obj, str):
        out.append((key, obj))
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            out.extend(_iter_strings(v, key=str(k)))
    elif isinstance(obj, list):
        for item in obj:
            out.extend(_iter_strings(item, key=key))
    return out


_APP_IF_ENABLED_RE = re.compile(
    r"^(?:true|"
    r"secrets\.CODE_MOWER_APP_ID\s*!=\s*['\"]{2}\s*&&\s*secrets\.CODE_MOWER_APP_PRIVATE_KEY\s*!=\s*['\"]{2}|"
    r"secrets\.CODE_MOWER_APP_PRIVATE_KEY\s*!=\s*['\"]{2}\s*&&\s*secrets\.CODE_MOWER_APP_ID\s*!=\s*['\"]{2})$",
    flags=re.IGNORECASE,
)
_STEP_ENABLED_IF_RE = re.compile(r"^steps\.([\w-]+)\.outputs\.enabled\s*==\s*['\"]true['\"]$", flags=re.IGNORECASE)


def _step_if_is_unconditional(step: Mapping[str, Any]) -> bool:
    if "if" not in step or step["if"] is None or step["if"] is True:
        return True
    if step["if"] is False or not isinstance(step["if"], str):
        return False
    expr = step["if"].strip()
    if expr.startswith("${{") and expr.endswith("}}"):
        expr = expr[3:-2].strip()
    return expr.casefold() == "true"


def _step_app_check_id(step: Mapping[str, Any]) -> str | None:
    if not step.get("id") or not _step_if_is_unconditional(step):
        return None
    env_block = step.get("env")
    run_text = str(step.get("run") or "")
    if not isinstance(env_block, Mapping) or "enabled=true" not in run_text:
        return None
    env_text = "\n".join(text for _k, text in _iter_strings(env_block))
    if (
        re.search(rf"\b{_secret_ref_pattern(GITHUB_APP_ID_SECRET)}\s*!=\s*['\"]{{2}}", env_text, flags=re.IGNORECASE)
        and re.search(rf"\b{_secret_ref_pattern(GITHUB_APP_PRIVATE_KEY_SECRET)}\s*!=\s*['\"]{{2}}", env_text, flags=re.IGNORECASE)
    ):
        return str(step["id"]).strip().casefold()
    return None


def _step_if_allows_app_token(step: Mapping[str, Any], *, verified_check_ids: frozenset[str] = frozenset()) -> bool:
    if "if" not in step or step["if"] is None or step["if"] is True:
        return True
    if step["if"] is False or not isinstance(step["if"], str):
        return False
    expr = step["if"].strip()
    if expr.startswith("${{") and expr.endswith("}}"):
        expr = expr[3:-2].strip()
    if _APP_IF_ENABLED_RE.fullmatch(expr):
        return True
    match = _STEP_ENABLED_IF_RE.fullmatch(expr)
    return bool(match and match.group(1).casefold() in verified_check_ids)


_CURRENT_OWNER_EXPR_RE = re.compile(r"^\$\{\{\s*github\.repository_owner\s*\}\}$", flags=re.IGNORECASE)
_CURRENT_REPO_EXPR_RE = re.compile(
    r"^\$\{\{\s*(?:github\.event\.repository\.name|github\.repository)\s*\}\}$",
    flags=re.IGNORECASE,
)


def _step_app_token_scope_valid(with_block: Mapping[str, Any]) -> bool:
    for raw_k, raw_v in with_block.items():
        key = str(raw_k).casefold()
        if key not in {"owner", "repositories"} or raw_v is None:
            continue
        if not isinstance(raw_v, str):
            return False
        val = raw_v.strip()
        if not val:
            continue
        if key == "owner" and not _CURRENT_OWNER_EXPR_RE.fullmatch(val):
            return False
        if key == "repositories" and not _CURRENT_REPO_EXPR_RE.fullmatch(val):
            return False
    return True


def _step_app_token_id(step: Mapping[str, Any], *, verified_check_ids: frozenset[str] = frozenset()) -> str | None:
    uses = str(step.get("uses") or "").strip().casefold()
    if not uses.startswith("actions/create-github-app-token@"):
        return None
    if not _step_if_allows_app_token(step, verified_check_ids=verified_check_ids):
        return None
    with_block = step.get("with")
    if not isinstance(with_block, Mapping) or not step.get("id") or not _step_app_token_scope_valid(with_block):
        return None
    with_text = "\n".join(text for _k, text in _iter_strings(with_block)).casefold()
    if GITHUB_APP_ID_SECRET.casefold() in with_text and GITHUB_APP_PRIVATE_KEY_SECRET.casefold() in with_text:
        return str(step["id"]).strip()
    return None


def _secret_ref_pattern(secret_name: str) -> str:
    return rf"secrets(?:\.{re.escape(secret_name)}\b|\s*\[\s*['\"]{re.escape(secret_name)}['\"]\s*\])"


_DYNAMIC_SECRET_BRACKET_RE = re.compile(
    r"\bsecrets\s*\[(?!\s*(?:'[A-Za-z0-9_]+'|\"[A-Za-z0-9_]+\")\s*\])",
    flags=re.IGNORECASE,
)


def _is_workflow_call_only(doc: Mapping[str, Any]) -> bool:
    triggers = doc.get("on") if "on" in doc else doc.get(True)
    if isinstance(triggers, str):
        return triggers.strip().casefold() == "workflow_call"
    if isinstance(triggers, list):
        items = [str(item).strip().casefold() for item in triggers if str(item).strip()]
        return items == ["workflow_call"]
    if isinstance(triggers, Mapping):
        keys = [str(k).strip().casefold() for k in triggers]
        return keys == ["workflow_call"]
    return False


def _step_binds_gh_token_app_env(step: Mapping[str, Any], *, app_step_ids: frozenset[str]) -> bool:
    env_block = step.get("env")
    if not isinstance(env_block, Mapping) or not app_step_ids:
        return False
    step_alt = "|".join(re.escape(sid) for sid in sorted(app_step_ids))
    tok_re = re.compile(rf"^\s*\$\{{\{{\s*steps\.(?:{step_alt})\.outputs\.token\b", flags=re.IGNORECASE)
    return any(
        isinstance(val, str) and str(k) == "GH_TOKEN" and tok_re.search(val)
        for k, val in env_block.items()
    )


def _step_binds_automerge_token_to_app(step: Mapping[str, Any], *, app_step_ids: frozenset[str]) -> bool:
    env_block = step.get("env")
    if not isinstance(env_block, Mapping) or not app_step_ids:
        return False
    step_alt = "|".join(re.escape(sid) for sid in sorted(app_step_ids))
    tok_re = re.compile(rf"^\s*\$\{{\{{\s*steps\.(?:{step_alt})\.outputs\.token\b", flags=re.IGNORECASE)
    return any(
        isinstance(val, str) and str(k) == "CODE_MOWER_GATE_AUTOMERGE_TOKEN" and tok_re.search(val)
        for k, val in env_block.items()
    )


def _step_has_automerge_gh_token_fallback(step: Mapping[str, Any], *, app_step_ids: frozenset[str]) -> bool:
    if not _step_binds_gh_token_app_env(step, app_step_ids=app_step_ids):
        return False
    run_text = str(step.get("run") or "")
    return bool(
        re.search(r"CODE_MOWER_GATE_AUTOMERGE_TOKEN\s*:-\s*\$\{?\s*GH_TOKEN\b", run_text)
        or re.search(
            r"""os\.environ\.get\(\s*['"]CODE_MOWER_GATE_AUTOMERGE_TOKEN['"]\s*\)\s*or\s*os\.environ\.get\(\s*['"]GH_TOKEN['"]\s*\)""",
            run_text,
        )
    )


def _secret_expr_covered_by_app(
    key: str,
    text: str,
    *,
    secret_name: str,
    app_step_ids: frozenset[str],
    step_automerge_fallback: bool = False,
) -> bool:
    if not app_step_ids:
        return False
    sec = _secret_ref_pattern(secret_name)
    ci_dot = re.IGNORECASE | re.DOTALL
    sec_re = re.compile(rf"\b{sec}", flags=ci_dot)
    step_alt = "|".join(re.escape(sid) for sid in sorted(app_step_ids))
    tail = r"(?:\s*\|\|\s*(?:github\.token|''|\"\"))*"
    app_fallback_re = re.compile(rf"^\s*steps\.(?:{step_alt})\.outputs\.token\s*\|\|\s*{sec}{tail}\s*$", flags=ci_dot)
    automerge_sec = _secret_ref_pattern("CODE_MOWER_GATE_AUTOMERGE_TOKEN")
    automerge_re = re.compile(rf"^\s*{automerge_sec}\s*\|\|\s*{sec}{tail}\s*$", flags=ci_dot)
    remainder = re.sub(r"\$\{\{.*?\}\}", "", text, flags=re.DOTALL)
    exprs = [e for e in re.findall(r"\$\{\{(.*?)\}\}", text, flags=re.DOTALL) if sec_re.search(e)]
    if sec_re.search(remainder):
        if key.casefold() != "if":
            return False
        exprs.append(remainder)
    return bool(exprs) and all(
        app_fallback_re.fullmatch(expr)
        or (step_automerge_fallback and key == "CODE_MOWER_GATE_AUTOMERGE_TOKEN" and automerge_re.fullmatch(expr))
        for expr in exprs
    )


def _step_app_token_dispatch_capable(step: Mapping[str, Any]) -> bool:
    with_block = step.get("with")
    if not isinstance(with_block, Mapping):
        return False
    perms = {
        str(k).casefold(): str(v).strip().casefold()
        for k, v in with_block.items()
        if str(k).casefold().startswith("permission-") and v is not None
    }
    if not perms:
        return True
    return (
        perms.get("permission-issues") == "write"
        and perms.get("permission-pull-requests") == "write"
        and perms.get("permission-contents") in {"read", "write"}
    )


def _step_app_token_write_capable(step: Mapping[str, Any]) -> bool:
    with_block = step.get("with")
    if not isinstance(with_block, Mapping):
        return False
    perms = {
        str(k).casefold(): str(v).strip().casefold()
        for k, v in with_block.items()
        if str(k).casefold().startswith("permission-") and v is not None
    }
    if not perms:
        return True
    return perms.get("permission-contents") == "write" and perms.get("permission-pull-requests") == "write"


def _reusable_gate_job_uses_app(job: Mapping[str, Any]) -> bool:
    if "code-mower-gate-reusable.yml" not in str(job.get("uses") or ""):
        return False
    with_cfg = job.get("with") if isinstance(job.get("with"), Mapping) else {}
    sec_cfg = job.get("secrets") if isinstance(job.get("secrets"), Mapping) else {}
    sec_text = "\n".join(text for _k, text in _iter_strings(sec_cfg)).casefold()
    return (
        with_cfg.get("use_github_app_token") is True
        and with_cfg.get("enable_auto_merge") is False
        and GITHUB_APP_ID_SECRET.casefold() in sec_text
        and GITHUB_APP_PRIVATE_KEY_SECRET.casefold() in sec_text
    )


def _workflow_dispatch_token_status(text: str, *, secret_name: str) -> str:
    secret_re = re.compile(rf"\b{_secret_ref_pattern(secret_name)}", flags=re.IGNORECASE)
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        return "required"
    if not isinstance(doc, Mapping):
        return "required"
    if _is_workflow_call_only(doc):
        return "workflow_call_only"
    if not isinstance(doc.get("jobs"), Mapping):
        return "required"
    if any(_DYNAMIC_SECRET_BRACKET_RE.search(val) for _k, val in _iter_strings(doc)):
        return "uninspectable"
    if any(secret_re.search(val) for _k, val in _iter_strings({k: v for k, v in doc.items() if k != "jobs"})):
        return "required"
    uninspectable = False
    for job in doc["jobs"].values():
        if not isinstance(job, Mapping):
            continue
        uses_str = str(job.get("uses") or "").strip()
        inherits_secrets = str(job.get("secrets") or "").strip().casefold() == "inherit"
        if "code-mower-gate-reusable.yml" in uses_str:
            with_cfg = job.get("with") if isinstance(job.get("with"), Mapping) else {}
            if inherits_secrets:
                if with_cfg.get("enable_auto_merge") is not False:
                    return "required"
                if with_cfg.get("use_github_app_token") is True:
                    continue
                uninspectable = True
                continue
            if _reusable_gate_job_uses_app(job):
                continue
        elif uses_str and inherits_secrets:
            uninspectable = True
            continue
        if any(secret_re.search(val) for _k, val in _iter_strings({k: v for k, v in job.items() if k != "steps"})):
            return "required"
        steps = job.get("steps")
        if steps is not None and not isinstance(steps, list):
            uninspectable = True
            continue
        app_ids: set[str] = set()
        check_ids: set[str] = set()
        for step in steps or []:
            if not isinstance(step, Mapping):
                continue
            frozen_ids = frozenset(app_ids)
            step_automerge_fallback = _step_has_automerge_gh_token_fallback(step, app_step_ids=frozen_ids)
            if any(
                secret_re.search(val)
                and not _secret_expr_covered_by_app(
                    key, val, secret_name=secret_name, app_step_ids=frozen_ids, step_automerge_fallback=step_automerge_fallback
                )
                for key, val in _iter_strings(step)
            ):
                return "required"
            if (check_id := _step_app_check_id(step)):
                check_ids.add(check_id)
            if (minted_id := _step_app_token_id(step, verified_check_ids=frozenset(check_ids))) and _step_app_token_dispatch_capable(step):
                app_ids.add(minted_id)
    return "uninspectable" if uninspectable else "ok"


_AUTOMERGE_STEP_RE = re.compile(
    r"CODE_MOWER_GATE_AUTOMERGE_TOKEN|enablePullRequestAutoMerge|\bgh\s+pr\s+merge\b[^\n]*--auto\b",
    flags=re.IGNORECASE,
)


def _matches_automerge_marker(text: str) -> bool:
    normalized = re.sub(r"\\\s*\r?\n", " ", text)
    return bool(_AUTOMERGE_STEP_RE.search(normalized))


def _job_performs_automerge(job: Mapping[str, Any]) -> bool:
    if "code-mower-gate-reusable.yml" in str(job.get("uses") or ""):
        with_cfg = job.get("with") if isinstance(job.get("with"), Mapping) else {}
        return with_cfg.get("enable_auto_merge") is not False
    return any(_matches_automerge_marker(val) for _k, val in _iter_strings(job))


def _job_has_write_app_automerge_fallback(job: Mapping[str, Any]) -> bool:
    if "code-mower-gate-reusable.yml" in str(job.get("uses") or ""):
        return False
    steps = job.get("steps")
    if not isinstance(steps, list):
        return False
    write_app_ids: set[str] = set()
    check_ids: set[str] = set()
    automerge_steps = 0
    for step in steps:
        if not isinstance(step, Mapping):
            continue
        step_entries = _iter_strings(step)
        if any(_matches_automerge_marker(val) for _k, val in step_entries):
            automerge_steps += 1
            frozen = frozenset(write_app_ids)
            uses_automerge_var = any(
                k == "CODE_MOWER_GATE_AUTOMERGE_TOKEN" or "CODE_MOWER_GATE_AUTOMERGE_TOKEN" in val
                for k, val in step_entries
            )
            covered = (
                _step_has_automerge_gh_token_fallback(step, app_step_ids=frozen)
                or _step_binds_automerge_token_to_app(step, app_step_ids=frozen)
                or (not uses_automerge_var and _step_binds_gh_token_app_env(step, app_step_ids=frozen))
            )
            if not covered:
                return False
        if (check_id := _step_app_check_id(step)):
            check_ids.add(check_id)
        if (minted_id := _step_app_token_id(step, verified_check_ids=frozenset(check_ids))) and _step_app_token_write_capable(step):
            write_app_ids.add(minted_id)
    return automerge_steps > 0


def _is_gate_automerge_workflow(path: Path, doc: Mapping[str, Any]) -> bool:
    jobs = doc.get("jobs")
    if not isinstance(jobs, Mapping):
        return False
    for job in jobs.values():
        if isinstance(job, Mapping) and "code-mower-gate-reusable.yml" in str(job.get("uses") or ""):
            with_cfg = job.get("with") if isinstance(job.get("with"), Mapping) else {}
            if with_cfg.get("enable_auto_merge") is not False:
                return True
    text = "\n".join(val for _k, val in _iter_strings(doc))
    is_gate = path.name in {"code-mower-gate.yml", "code-mower-gate.yaml"} or any(
        marker in text for marker in ("code_mower.gate", "code-mower gate", "code-mower/gate")
    )
    return is_gate and _matches_automerge_marker(text)


def gate_workflow_has_app_automerge_fallback(repo_root: Path | None) -> bool:
    """Return true when every auto-merge job in every discovered local gate workflow has write-capable App fallback."""

    if repo_root is None:
        return False
    workflows_dir = repo_root / ".github" / "workflows"
    if not workflows_dir.is_dir():
        return False
    gate_workflows = 0
    for path in sorted(workflows_dir.iterdir()):
        if path.suffix not in {".yml", ".yaml"} or not path.is_file():
            continue
        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return False
        try:
            doc = yaml.safe_load(raw)
        except yaml.YAMLError:
            if path.name in {"code-mower-gate.yml", "code-mower-gate.yaml"} or _matches_automerge_marker(raw):
                return False
            continue
        if not isinstance(doc, Mapping) or _is_workflow_call_only(doc) or not _is_gate_automerge_workflow(path, doc):
            continue
        if any(_DYNAMIC_SECRET_BRACKET_RE.search(val) for _k, val in _iter_strings(doc)):
            return False
        gate_workflows += 1
        automerge_jobs = [
            job
            for job in (doc.get("jobs") or {}).values()
            if isinstance(job, Mapping) and _job_performs_automerge(job)
        ]
        if not automerge_jobs or not all(_job_has_write_app_automerge_fallback(job) for job in automerge_jobs):
            return False
    return gate_workflows > 0


def workflows_requiring_dispatch_token(repo_root: Path | None, *, secret_name: str = DEFAULT_HUMAN_TOKEN_SECRET) -> tuple[str, ...] | None:
    """Return local workflow paths requiring ``secrets.<secret_name>``, or ``None`` if uninspectable."""

    if repo_root is None:
        return None
    workflows_dir = repo_root / ".github" / "workflows"
    if not workflows_dir.is_dir():
        return None
    requiring: list[str] = []
    uninspectable = False
    inspected_active = 0
    for path in sorted(workflows_dir.iterdir()):
        if path.suffix not in {".yml", ".yaml"} or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        status = _workflow_dispatch_token_status(text, secret_name=secret_name)
        if status == "workflow_call_only":
            continue
        inspected_active += 1
        if status == "required":
            requiring.append(f".github/workflows/{path.name}")
        elif status == "uninspectable":
            uninspectable = True
    if requiring:
        return tuple(requiring)
    return None if (uninspectable or inspected_active == 0) else ()


def _owner_surface_value(
    config: Mapping[str, Any],
    key: str,
    default: str,
) -> str:
    surface = config.get("owner_surface")
    if not isinstance(surface, Mapping):
        return default
    value = surface.get(key, default)
    text = str(value).strip() if value is not None else ""
    return text or default


def human_automation_token_config(config: Mapping[str, Any]) -> dict[str, str]:
    return {
        "secret": _owner_surface_value(
            config,
            "dispatch_token_env",
            DEFAULT_HUMAN_TOKEN_SECRET,
        ),
        "expires_var": _owner_surface_value(
            config,
            "dispatch_token_expires_var",
            DEFAULT_HUMAN_TOKEN_EXPIRES_VAR,
        ),
    }


def gate_automerge_token_config(config: Mapping[str, Any]) -> dict[str, str]:
    return {
        "secret": _owner_surface_value(
            config,
            "gate_automerge_token_env",
            DEFAULT_GATE_AUTOMERGE_TOKEN_SECRET,
        ),
        "fallback_secret": human_automation_token_config(config)["secret"],
    }


def _lane_token_names(lane: Mapping[str, Any]) -> tuple[str, ...]:
    token_env = lane.get("token_env", [])
    if isinstance(token_env, str):
        return (token_env,)
    if isinstance(token_env, Sequence) and not isinstance(token_env, (bytes, bytearray)):
        return tuple(str(name) for name in token_env if str(name).strip())
    return ()


def human_automation_token_required(
    config: Mapping[str, Any],
    lanes: Sequence[tuple[str, Mapping[str, Any]]],
) -> bool:
    token = human_automation_token_config(config)["secret"]
    if any(token in _lane_token_names(lane) for _lane_id, lane in lanes):
        return True
    identity = config.get("builder_identity")
    has_builder_automation = (
        bool(identity.get("branch_prefixes") or identity.get("fix_round_mentions"))
        if isinstance(identity, Mapping)
        else False
    )
    if has_builder_automation:
        return True
    return any(
        lane.get("type") == "audit"
        and lane.get("driver") in {"local_cli", "hosted_bridge", "saas_event"}
        and lane.get("trigger_policy") in {"label", "comment"}
        for _lane_id, lane in lanes
    )


def _parse_expiry(value: str) -> date | None:
    text = value.strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _is_non_expiring(value: str) -> bool:
    return value.strip().casefold() == NON_EXPIRING_TOKEN_VALUE


def _is_expiry_placeholder(value: str) -> bool:
    return value.strip().upper() in EXPIRY_PLACEHOLDER_VALUES


def _blocking_status_for_posture(adoption_posture: str) -> str:
    return STATUS_WARN if adoption_posture in OBSERVER_ADOPTION_POSTURES else STATUS_FAIL


def _token_readiness_context(adoption_posture: str) -> str:
    if adoption_posture == "hosted-builders":
        return "hosted-builder observer posture"
    if adoption_posture == "orchestrator-only":
        return "orchestrator-only posture"
    return "reviewer-gate posture"


def check_human_automation_token(
    *,
    gh_path: str,
    slug: str,
    config: Mapping[str, Any],
    lanes: Sequence[tuple[str, Mapping[str, Any]]],
    http_timeout: int,
    adoption: bool = False,
    adoption_posture: str = "reviewer-gate",
    github_app_secrets_present: bool = False,
    repo_root: Path | None = None,
    now: datetime | None = None,
) -> DoctorCheck:
    token = human_automation_token_config(config)
    secret_name = token["secret"]
    expires_var = token["expires_var"]
    detail = {
        "repo": slug,
        "secret": secret_name,
        "expires_var": expires_var,
        "required": human_automation_token_required(config, lanes),
        "adoption_posture": adoption_posture,
    }
    if not detail["required"]:
        return DoctorCheck(
            name="github.human_automation_token",
            status=STATUS_SKIP,
            message=f"{slug} does not require a shared human automation token",
            detail=detail,
        )

    dispatch_workflows = workflows_requiring_dispatch_token(repo_root, secret_name=secret_name) if github_app_secrets_present else None
    if github_app_secrets_present and dispatch_workflows == ():
        return DoctorCheck(
            name="github.human_automation_token",
            status=STATUS_PASS,
            message=(
                f"{slug} has GitHub App secrets ({GITHUB_APP_ID_SECRET} + "
                f"{GITHUB_APP_PRIVATE_KEY_SECRET}); legacy {secret_name} PAT is optional"
            ),
            detail={
                **detail,
                "auth_mode": "github_app",
                "github_app_secrets_present": True,
                "workflows_inspected": True,
                "owner_action": False,
            },
        )
    if github_app_secrets_present:
        detail = {
            **detail,
            "github_app_secrets_present": True,
            "workflows_inspected": dispatch_workflows is not None,
            **({"dispatch_token_workflows": list(dispatch_workflows)} if dispatch_workflows else {}),
        }

    secret_payload, secret_detail = _github_api_json(
        gh_path,
        f"repos/{slug}/actions/secrets/{secret_name}",
        http_timeout=http_timeout,
    )
    if secret_payload is None:
        status = STATUS_WARN if adoption else _blocking_status_for_posture(adoption_posture)
        owner_action = status == STATUS_WARN
        if dispatch_workflows:
            workflow_note = f" (required by {', '.join(dispatch_workflows)}; GitHub App secrets cover gate/audit workflows)"
            workflow_remediation = f" Workflows requiring {secret_name}: {', '.join(dispatch_workflows)}."
        elif github_app_secrets_present:
            workflow_note = " (GitHub App secrets are present, but local .github/workflows could not be inspected)"
            workflow_remediation = " Rerun from a local repository checkout to confirm whether any workflow still requires this PAT."
        else:
            workflow_note = ""
            workflow_remediation = ""
        return DoctorCheck(
            name="github.human_automation_token",
            status=status,
            message=(
                f"{slug} is missing the {secret_name} human automation token secret"
                + (
                    f" for {_token_readiness_context(adoption_posture)}"
                    if status == STATUS_WARN
                    else ""
                )
                + workflow_note
            ),
            detail={
                **detail,
                "owner_action": owner_action,
                "owner_action_kind": "human_automation_token",
                "secret_check": secret_detail,
            },
            remediation=(
                f"Create one human-owned fine-grained PAT secret with "
                f"`gh secret set {secret_name}`. Grant repository Contents read, "
                "Issues read/write, and Pull requests read/write before relying "
                "on unattended dispatch, labels, or fix-round mentions."
                + workflow_remediation
            ),
        )

    variable_payload, variable_detail = _github_api_json(
        gh_path,
        f"repos/{slug}/actions/variables/{expires_var}",
        http_timeout=http_timeout,
    )
    if variable_payload is None:
        return DoctorCheck(
            name="github.human_automation_token",
            status=STATUS_WARN,
            message=f"{slug} is missing the {expires_var} human token expiry metadata",
            detail={
                **detail,
                "owner_action": True,
                "owner_action_kind": "human_automation_token_expiry",
                "created_at": str(secret_payload.get("created_at") or ""),
                "updated_at": str(secret_payload.get("updated_at") or ""),
                "expiry_check": variable_detail,
            },
            remediation=(
                f"Record the PAT expiry date with "
                f"`gh variable set {expires_var} --body YYYY-MM-DD`, or use "
                f"`gh variable set {expires_var} --body never` for a "
                "non-expiring PAT, then rerun `code-mower doctor --github`."
            ),
        )

    expiry_text = str(variable_payload.get("value") or "").strip()
    if _is_non_expiring(expiry_text):
        return DoctorCheck(
            name="github.human_automation_token",
            status=STATUS_PASS,
            message=f"{slug} {secret_name} is recorded as non-expiring",
            detail={
                **detail,
                "created_at": str(secret_payload.get("created_at") or ""),
                "updated_at": str(secret_payload.get("updated_at") or ""),
                "expires_at": NON_EXPIRING_TOKEN_VALUE,
                "non_expiring": True,
            },
        )
    if _is_expiry_placeholder(expiry_text):
        return DoctorCheck(
            name="github.human_automation_token",
            status=STATUS_WARN,
            message=f"{slug} still has placeholder {expires_var} value",
            detail={
                **detail,
                "owner_action": True,
                "owner_action_kind": "human_automation_token_expiry",
                "expires_at": expiry_text,
            },
            remediation=(
                f"Set {expires_var} to the PAT expiry date in YYYY-MM-DD "
                "format, or to `never` for a non-expiring PAT."
            ),
        )
    expiry = _parse_expiry(expiry_text)
    if expiry is None:
        return DoctorCheck(
            name="github.human_automation_token",
            status=STATUS_WARN,
            message=f"{slug} has an invalid {expires_var} value",
            detail={
                **detail,
                "owner_action": True,
                "owner_action_kind": "human_automation_token_expiry",
                "expires_at": expiry_text,
            },
            remediation=(
                f"Set {expires_var} to the PAT expiry date in YYYY-MM-DD "
                "format, or to `never` for a non-expiring PAT."
            ),
        )

    today = (now or datetime.now(UTC)).date()
    days_remaining = (expiry - today).days
    status = STATUS_PASS
    if days_remaining < 0:
        status = STATUS_WARN
    elif days_remaining <= EXPIRY_WARNING_DAYS:
        status = STATUS_WARN

    return DoctorCheck(
        name="github.human_automation_token",
        status=status,
        message=(
            f"{slug} {secret_name} is expired ({-days_remaining} day(s) ago)"
            if days_remaining < 0
            else f"{slug} {secret_name} expires in {days_remaining} day(s)"
        ),
        detail={
            **detail,
            "owner_action": status != STATUS_PASS,
            "owner_action_kind": "human_automation_token_expiry",
            "created_at": str(secret_payload.get("created_at") or ""),
            "updated_at": str(secret_payload.get("updated_at") or ""),
            "expires_at": expiry.isoformat(),
            "days_remaining": days_remaining,
        },
        remediation=(
            f"Rotate {secret_name} and update {expires_var} before relying on "
            "unattended labels, comments, or fix-round mentions."
            if status != STATUS_PASS
            else None
        ),
    )


def check_gate_automerge_token(
    *,
    gh_path: str,
    slug: str,
    config: Mapping[str, Any],
    http_timeout: int,
    promoted: bool = False,
    github_app_secrets_present: bool = False,
    repo_root: Path | None = None,
) -> DoctorCheck:
    token = gate_automerge_token_config(config)
    secret_name = token["secret"]
    fallback_secret = token["fallback_secret"]
    detail = {
        "repo": slug,
        "secret": secret_name,
        "fallback_secret": fallback_secret,
        "setup_url": f"https://github.com/{slug}/settings/secrets/actions",
    }

    secret_payload, secret_detail = _github_api_json(
        gh_path,
        f"repos/{slug}/actions/secrets/{secret_name}",
        http_timeout=http_timeout,
    )
    if secret_payload is not None:
        return DoctorCheck(
            name="github.gate_automerge_token",
            status=STATUS_PASS,
            message=f"{slug} has a dedicated {secret_name} secret",
            detail={
                **detail,
                "credential_source": "dedicated_secret",
                "created_at": str(secret_payload.get("created_at") or ""),
                "updated_at": str(secret_payload.get("updated_at") or ""),
                "capability_verified": False,
                "verification_note": (
                    "GitHub verifies merge capability when the green gate calls "
                    "enablePullRequestAutoMerge."
                ),
            },
        )

    fallback_payload, fallback_detail = _github_api_json(
        gh_path,
        f"repos/{slug}/actions/secrets/{fallback_secret}",
        http_timeout=http_timeout,
    )
    if fallback_payload is not None:
        return DoctorCheck(
            name="github.gate_automerge_token",
            status=STATUS_PASS,
            message=f"{slug} can use {fallback_secret} as the auto-merge fallback",
            detail={
                **detail,
                "credential_source": "dispatch_token_fallback",
                "dedicated_secret_check": secret_detail,
                "fallback_created_at": str(fallback_payload.get("created_at") or ""),
                "fallback_updated_at": str(fallback_payload.get("updated_at") or ""),
                "capability_verified": False,
                "recommendation": f"Prefer a dedicated {secret_name} secret for promoted pilots.",
            },
        )

    if github_app_secrets_present and gate_workflow_has_app_automerge_fallback(repo_root):
        return DoctorCheck(
            name="github.gate_automerge_token",
            status=STATUS_PASS,
            message=f"{slug} can use GitHub App credentials ({GITHUB_APP_ID_SECRET} + {GITHUB_APP_PRIVATE_KEY_SECRET}) via GH_TOKEN auto-merge fallback",
            detail={
                **detail,
                "credential_source": "github_app_fallback",
                "github_app_secrets_present": True,
                "dedicated_secret_check": secret_detail,
                "fallback_secret_check": fallback_detail,
                "capability_verified": False,
                "verification_note": (
                    "Secret presence alone cannot verify Contents:write / Pull requests:write "
                    "on the GitHub App installation; GitHub verifies merge capability when the "
                    "green gate calls enablePullRequestAutoMerge."
                ),
                "recommendation": f"Confirm the GitHub App installation grants merge permissions or configure a dedicated {secret_name} secret for promoted pilots.",
            },
        )

    status = STATUS_FAIL if promoted else STATUS_WARN
    return DoctorCheck(
        name="github.gate_automerge_token",
        status=status,
        message=f"{slug} has no merge-capable gate credential configured",
        detail={
            **detail,
            "owner_action": promoted,
            "owner_action_kind": "merge_credential_missing",
            "promotion_todo": not promoted,
            "promotion_todo_kind": "merge_credential_missing",
            "dedicated_secret_check": secret_detail,
            "fallback_secret_check": fallback_detail,
        },
        remediation=(
            f"Before promoted supervised pilot mode, add a merge-capable "
            f"machine-user or GitHub App token as {secret_name}, or confirm "
            f"{fallback_secret} belongs to that trusted automation identity."
        ),
    )


__all__ = (
    "GITHUB_APP_ID_SECRET",
    "GITHUB_APP_PRIVATE_KEY_SECRET",
    "check_gate_automerge_token",
    "check_human_automation_token",
    "gate_automerge_token_config",
    "gate_workflow_has_app_automerge_fallback",
    "human_automation_token_config",
    "human_automation_token_required",
    "probe_github_app_secrets",
    "workflows_requiring_dispatch_token",
)

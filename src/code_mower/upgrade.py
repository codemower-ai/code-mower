#!/usr/bin/env python3
"""Single-command repository workflow upgrade preserving repo customizations."""

from __future__ import annotations

import argparse
import ast
import base64
import contextlib
import copy
import datetime
import difflib
import hashlib
import json
import os
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import config as cm_config
from . import migration as cm_migration

UPGRADE_REPORT_SCHEMA = "code_mower.upgradeReport.v1"
WORKFLOW_BASELINES_REL_PATH = Path("templates") / "upgrade_workflow_baselines.json"
EXIT_OK, EXIT_DRIFT, EXIT_ERROR = 0, 1, 2
PIN_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/+-]{0,127}")
PIN_ONLY_SCOPE_NOTE = "`--pin-only` updates only `tools/code_mower_standalone_pin.env` (when present) and `.code-mower/AGENT_RULES.md`. Custom workflows are never modified; any `manual_review` entries are advisory best-effort hints for manual update and do not affect `--check` exit status."
WORKFLOW_LITERAL_PIN_RE = re.compile(r"(?<![A-Za-z0-9._/:@=-])(?i:code[-_.]+mower)(?:[ \t]*\[[A-Za-z0-9._, \t-]*\])?[ \t]*(?<!=)==(?!=)[ \t]*(?P<raw>[A-Za-z0-9._+*!-]+)")
COMPOUND_SPEC_TAIL_RE = re.compile(r"[ \t]*,[ \t]*(?:===|==|!=|<=|>=|~=|<>|<|>)")
AGENT_RULES_POLICY_RE = re.compile(r"(?m)^-\s+\*\*Policy profile:\*\*\s+`([^`\r\n]+)`")
AGENT_RULES_MAX_LINES_RE = re.compile(r"(?m)^-\s+\*\*PR size target:\*\*\s+`<=\s*([0-9]+)`")
AGENT_RULES_BUILDERS_RE = re.compile(r"(?m)^-\s+\*\*Configured builders:\*\*\s+([^\r\n(]+)")
AGENT_RULES_HISTORICAL_TEMPLATES: tuple[str, ...] = (
    # v1.8.0 canonical template
    "# Code Mower Agent Rules\n\nSingle canonical ruleset managed by Code Mower. Point `AGENTS.md` / `CLAUDE.md` here: `{pointer}`\n\n- **Policy profile:** `{profile_name}` (blocking severities: `{blocking}`)\n- **PR size target:** `<= {limit}` changed lines per PR\n{builders_line}\n\n## Provenance and Cross-Vendor Review\n- End every agent-authored commit with a blank line and trailer `CODE_MOWER_BUILDER:<vendor>`, substituting your own active vendor identity (works on any branch name; enforced by PR-side author-exclusion).\n- Preserve builder trailers when amending, rebasing, or squashing commits.\n- Never self-audit your own PR, and never strip or mislabel builder provenance to bypass independent cross-vendor review.\n- Local preflight is advisory only; it does not replace revision-bound peer audits or `code-mower/gate`.\n\n## Pre-Push Preflight and Focused Checks\n- Commit changes, then run `code-mower preflight --builder <vendor>` (using your own active vendor) before every push (including fix rounds; pass `--base <target-ref>` for non-default targets).\n- Fix blocking findings and rerun preflight on the updated commit; if preflight cannot run, report the blocker instead of self-auditing.\n- Run focused local tests and linters for the changed files before pushing.\n\n## PR Size and Implementation Discipline\n- Keep each PR at `<= {limit}` changed lines whenever practical; split larger work into sequential stacked PRs.\n- Do not hand-roll complex parsers; prefer standard library modules or existing repository helpers.\n\n## Repository-Level Workflow Upgrades\n- Follow `docs/upgrade-existing-repo.md` (and inspect drift with `code-mower migration setup-drift`) in a single repository-level upgrade PR; never open duplicate per-agent PRs for workflow or rules upgrades.\n- Review staged workflow diffs and validate regenerated workflows with `actionlint` before merging.\n",
)
HTTPS_REPO_URL_RE = re.compile(
    r"https://[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]{1,5})?/[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9._-]+)*"
)
SSH_REPO_URL_RE = re.compile(
    r"ssh://(?:[A-Za-z0-9][A-Za-z0-9._-]*@)?[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]{1,5})?/[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9._-]+)*"
)
SCP_REPO_URL_RE = re.compile(
    r"git@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?:[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9._-]+)+"
)
STANDALONE_REPO_URL_PLACEHOLDER = "https://github.com/OWNER/code-mower.git"
JOB_KEY_RE = re.compile(r"^(\s+)(?:'([^']+)'|\"([^\"]+)\"|([A-Za-z0-9_][A-Za-z0-9_.-]*))\s*:\s*(?:#.*)?$")
JOBS_KEY_RE = re.compile(r"""^(?:jobs|"jobs"|'jobs')\s*:\s*(?:#.*)?$""")
STEPS_KEY_RE = re.compile(r"""^(?:steps|"steps"|'steps')\s*:\s*(?:#.*)?$""")
STANDALONE_REPO_URL_KEY = "CODE_MOWER_STANDALONE_REPO_URL"
STANDALONE_REF_KEY = cm_migration.STANDALONE_PIN_REF_KEY
STANDALONE_EXTRA_KEY_RE = re.compile(r"^CODE_MOWER_STANDALONE_[A-Z0-9_]+$")
PIN_ENV_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
EXPORT_KEY_PREFIX_RE = re.compile(r"^export[ \t]+([A-Za-z_][A-Za-z0-9_]*)$")
STANDALONE_UNSAFE_VAL_CHARS = frozenset({'"', "'", "`", "$", "\\", ";", "|", "&"})
UNQUOTED_PIN_METACHARS = frozenset({";", "&", "|", "<", ">", "`", "$", "(", ")", "'", '"', "\\"})
APP_TOKEN_MARKERS = ("CODE_MOWER_APP_ID", "CODE_MOWER_APP_PRIVATE_KEY")
APP_TOKEN_ACTION = "create-github-app-token"
AGENT_LABELER_PATH = ".github/workflows/code-mower-agent-pr-labeler.yml"
VALID_PERMISSION_LEVELS = frozenset({"read", "write", "none"})
VALID_PERMISSION_SCALARS = frozenset({"read-all", "write-all"})
PERMISSION_SCOPE_RE = re.compile(r"^[a-z][a-z0-9-]*$")
PERMISSIONS_KEY_RE = re.compile(r"""^(?:permissions|"permissions"|'permissions')\s*:(.*)$""")
TRACKED_TOKEN_VARS = frozenset({"GH_TOKEN", "GITHUB_TOKEN", "CODE_MOWER_GATE_AUTOMERGE_TOKEN", "DISPATCH_TOKEN"})
ALL_TOKEN_BIND_RE = re.compile(
    r"""(?m)^\s+(?:(["'])(GH_TOKEN|GITHUB_TOKEN|CODE_MOWER_GATE_AUTOMERGE_TOKEN|DISPATCH_TOKEN)\1|(GH_TOKEN|GITHUB_TOKEN|CODE_MOWER_GATE_AUTOMERGE_TOKEN|DISPATCH_TOKEN))\s*:\s*([^\n#]+)"""
)
PURE_GHA_EXPR_RE = re.compile(r"""^\s*\$\{\{[^}]+\}\}\s*$""")
BLOCK_SCALAR_INDICATORS = frozenset({"|", ">", "|-", ">-", "|+", ">+"})
MAC_RUNNER_ALLOWED_CASE_RE = re.compile(r"""(?m)^\s*case\s+["']?\$\{?LANE\}?["']?\s+in\s+([^)\n]+)\)""")
MAC_RUNNER_POLICY_VARS = (
    "builder_labels_json",
    "branch_prefixes_json",
    "branch_policy_json",
    "provenance_labels_json",
    "builder_authors_json",
    "configured_trusted_authors",
    "audit_labels_json",
    "audit_block_filter",
    "ready_label",
    "owner_label",
    "owner_labels_json",
)
STEP_WITH_TOKEN_KEY_RE = re.compile(r"""^\s+(?:"token"|'token'|token)\s*:\s*(.*)$""")
STEP_FLOW_WITH_TOKEN_RE = re.compile(
    r"""(?m)^\s*(?:-\s+)?(?:with|"with"|'with')\s*:\s*\{[^}\n]*(?:["']?token["']?)\s*:"""
)
LANE_README_ROW_RE = re.compile(
    r"""(?m)^\|\s*[^|\n]+\|\s*`lanes/([A-Za-z0-9][A-Za-z0-9_-]*)\.md`\s*\|\s*`builder:[^`\n]+`\s*\|\s*`dispatched:([A-Za-z0-9][A-Za-z0-9_-]*)`\s*\|"""
)
LANE_TABLE_SEP_RE = re.compile(r"^\|\s*:?-{3,}:?(?:\s*\|\s*:?-{3,}:?)+\s*\|?$")
WORKFLOW_SUPPORT_PATH_RE = re.compile(
    r"""(?:(?<![A-Za-z0-9_./:-])(?:\./)?|(?<=\}/))((?:tools|scripts)/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+)(?![A-Za-z0-9_./-])"""
)
WORKFLOW_REPO_SCRIPT_PATH_RE = re.compile(
    r"""(?:(?<![A-Za-z0-9_./:-])(?:\./)?|(?<=\}/))((?:\.[A-Za-z0-9_-]+|[A-Za-z0-9_-]+)/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:py|sh|bash|zsh|rb|pl|js|mjs|cjs|ts))(?![A-Za-z0-9_./-])"""
)
WORKFLOW_INVOKED_REL_PATH_RE = re.compile(
    r"""(?:(?:^|[;&|]\s*|\b(?:python3?|bash|sh|zsh|env|exec)\s+(?:-o\s+[A-Za-z]+\s+|-(?!c\b|m\b|o\b)[A-Za-z0-9]+\s+)*)["']?(?:\./)?|(?<=\s)["']?\./)((?:\.[A-Za-z0-9_-]+|[A-Za-z0-9_-]+)/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+)["']?(?![A-Za-z0-9_./-])"""
)
WORKFLOW_INVOKED_ROOT_SCRIPT_RE = re.compile(
    r"""(?:\b(?:python3?|bash|sh|zsh|exec)\s+(?:-o\s+[A-Za-z]+\s+|-(?!c\b|m\b|o\b)[A-Za-z0-9]+\s+)*["']?(?:\./)?|(?<=\s)["']?\./)([A-Za-z0-9_][A-Za-z0-9_.-]*)["']?(?![A-Za-z0-9_./-])"""
)
GHA_SECRET_REF_RE = re.compile(r"\bsecrets\.([A-Za-z_][A-Za-z0-9_]*)\b")
GHA_VAR_REF_RE = re.compile(r"\bvars\.([A-Za-z_][A-Za-z0-9_]*)\b")
KNOWN_TOKEN_PREFIX_RE = re.compile(r"\b(?:github_pat|gh[pousr])_[A-Za-z0-9_]+\b")
EXTRA_WORKFLOW_STANDALONE_KEY_RE = re.compile(r"^(?:CODE_MOWER_STANDALONE_[A-Z0-9_]+|CODE_MOWER_BOOTSTRAP_PYTHON)$")
WORKFLOW_PATH_ENV_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*_(?:PATH|FILE|DIR|LOG|REPORT)$")
HANDLED_STANDALONE_ENV_KEYS = frozenset({STANDALONE_REPO_URL_KEY, STANDALONE_REF_KEY, "CODE_MOWER_STANDALONE_SOURCE_DIR"})
WORKFLOW_SHELL_STANDALONE_ASSIGN_RE = re.compile(
    r"""(?:^|[;&|]\s*|\brun:\s*|\bexport[ \t]+|\benv[ \t]+)(CODE_MOWER_STANDALONE_[A-Z0-9_]+|CODE_MOWER_BOOTSTRAP_PYTHON)=(?!=)("[^"\n]*"|'[^'\n]*'|[^\s#;|&]*)"""
)
WORKING_DIR_KEY_RE = re.compile(r"""^\s*(?:-\s+)?(?:"working-directory"|'working-directory'|working-directory)\s*:\s*(.+)$""")
FLOW_WORKING_DIR_RE = re.compile(r"""\{[^}\n]*(?:["']?working-directory["']?)\s*:""")
RUNS_ON_KEY_RE = re.compile(r"""^(?:"runs-on"|'runs-on'|runs-on)\s*:(.*)$""")
STEP_USES_KEY_RE = re.compile(r"""^\s*(?:-\s+)?(?:"uses"|'uses'|uses)\s*:\s*(.+)$""")
FLOW_STEP_USES_RE = re.compile(r"""\{[^}\n]*(?:["']?uses["']?)\s*:\s*([^,}]+)""")
JOB_USES_KEY_RE = re.compile(r"""^(?:"uses"|'uses'|uses)\s*:\s*(.+)$""")
STEP_WITH_KEY_RE = re.compile(r"""^(?:-\s+)?(?:"with"|'with'|with)\s*:(.*)$""")
KNOWN_LANE_WORKFLOW_STEM_RE = re.compile(
    r"^[a-z0-9][a-z0-9-]*(?:-(?:audit|reviewer)(?:-(?:labeler|bridge))?|-clear-stale)$"
)
STEP_DEP_REF_RE = re.compile(r"\bsteps\.([A-Za-z0-9_-]+)\.(?:outputs|outcome|conclusion)\b")
CODE_MOWER_WORKFLOW_MARKERS = (
    "code-mower",
    "code_mower",
    "CODE_MOWER_",
    "audit_labeler_lib",
    "local_cli_audit",
    "Code Mower",
)


_NO_DATE_YAML_LOADERS: dict[type[Any], type[Any]] = {}
_UNSET = object()


def _no_date_loader_cls(base_loader: type[Any]) -> type[Any]:
    loader_cls = _NO_DATE_YAML_LOADERS.get(base_loader)
    if loader_cls is None:
        class _NoDateSafeLoader(base_loader):
            pass

        _NoDateSafeLoader.yaml_implicit_resolvers = {
            ch: [(tag, rx) for tag, rx in entries if tag != "tag:yaml.org,2002:timestamp"]
            for ch, entries in base_loader.yaml_implicit_resolvers.items()
        }
        _NO_DATE_YAML_LOADERS[base_loader] = _NoDateSafeLoader
        loader_cls = _NoDateSafeLoader
    return loader_cls


def _safe_load_yaml(yaml_mod: Any, text: str) -> Any:
    fast_base = getattr(yaml_mod, "CSafeLoader", yaml_mod.SafeLoader)
    try:
        return yaml_mod.load(text, Loader=_no_date_loader_cls(fast_base))
    except yaml_mod.YAMLError:
        if fast_base is yaml_mod.SafeLoader:
            raise
        return yaml_mod.load(text, Loader=_no_date_loader_cls(yaml_mod.SafeLoader))


def _load_yaml_module() -> Any | None:
    try:
        import yaml as yaml_mod
    except ImportError:
        return None
    return yaml_mod


def _is_github_workflow_path(path: str) -> bool:
    normalized = path.replace("\\", "/")
    return normalized.startswith(".github/workflows/") and normalized.endswith((".yml", ".yaml"))


def _split_yaml_comment(raw: str) -> tuple[str, str]:
    in_single, in_double = False, False
    for idx, ch in enumerate(raw):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single and (idx == 0 or raw[idx - 1] != "\\"):
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double and (idx == 0 or raw[idx - 1].isspace()):
            return raw[:idx], raw[idx:]
    return raw, ""


def _strip_yaml_comment(raw: str) -> str:
    head, _ = _split_yaml_comment(raw)
    return head.rstrip()


def _unquote_yaml_value(raw: str) -> str:
    val = _strip_yaml_comment(raw).strip()
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1].replace("''", "'")
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        try:
            decoded = json.loads(val)
            if isinstance(decoded, str):
                return decoded
        except json.JSONDecodeError:
            pass
        return val[1:-1]
    return val


def _extract_workflow_env_json(text: str, env_key: str) -> tuple[bool, Any]:
    yaml_mod = _load_yaml_module()
    if yaml_mod is not None:
        try:
            wf = _safe_load_yaml(yaml_mod, text)
        except yaml_mod.YAMLError:
            wf = None
        if isinstance(wf, Mapping):
            env_maps: list[Mapping[str, Any]] = []
            if isinstance(wf.get("env"), Mapping):
                env_maps.append(wf["env"])
            if isinstance(wf.get("jobs"), Mapping):
                env_maps.extend(j["env"] for j in wf["jobs"].values() if isinstance(j, Mapping) and isinstance(j.get("env"), Mapping))
            for env_map in env_maps:
                if env_key not in env_map:
                    continue
                raw = env_map.get(env_key)
                if isinstance(raw, str):
                    try:
                        return True, json.loads(raw)
                    except (json.JSONDecodeError, ValueError, RecursionError):
                        return True, None
                return True, raw
        return False, None
    key_re = re.compile(rf"^\s*{re.escape(env_key)}\s*:\s*(.+)$")
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if m := key_re.match(line):
            raw_val = _unquote_yaml_value(m.group(1))
            try:
                return True, json.loads(raw_val)
            except (json.JSONDecodeError, ValueError, RecursionError):
                return True, None
    return False, None


def _format_yaml_error_safe(exc: Exception) -> str:
    """Format a PyYAML error without echoing source snippets that may contain credentials."""
    problem = getattr(exc, "problem", None)
    mark = getattr(exc, "problem_mark", None)
    loc = (
        f" at line {mark.line + 1}, column {mark.column + 1}"
        if (mark is not None and hasattr(mark, "line") and hasattr(mark, "column"))
        else ""
    )
    if isinstance(problem, str) and problem.strip():
        return f"{type(exc).__name__}: {problem.strip()}{loc}"
    return f"{type(exc).__name__}{loc}"


def _extract_workflow_runs_on(text: str) -> dict[str, Any]:
    yaml_mod = _load_yaml_module()
    out: dict[str, Any] = {}
    if yaml_mod is not None:
        try:
            wf = _safe_load_yaml(yaml_mod, text)
        except yaml_mod.YAMLError:
            wf = None
        if isinstance(wf, Mapping) and isinstance(wf.get("jobs"), Mapping):
            for jid, job in wf["jobs"].items():
                if not isinstance(job, Mapping) or "runs-on" not in job:
                    continue
                raw = job["runs-on"]
                if isinstance(raw, str):
                    out[str(jid)] = raw.strip()
                elif isinstance(raw, list):
                    out[str(jid)] = [str(item).strip() for item in raw]
                elif isinstance(raw, Mapping):
                    out[str(jid)] = json.dumps(raw, sort_keys=True)
                else:
                    out[str(jid)] = str(raw).strip()
        return out
    lines = text.splitlines()
    jobs, bounds, _, _, _ = _parse_job_steps(lines)
    for jid, (js, je) in bounds.items():
        hdr_end = jobs[jid][0][2] if jobs.get(jid) else je
        idx = js + 1
        while idx < hdr_end:
            ln = lines[idx]
            stripped = ln.strip()
            if not stripped or stripped.startswith("#"):
                idx += 1
                continue
            cur_ind = len(ln) - len(ln.lstrip(" "))
            if m := RUNS_ON_KEY_RE.match(stripped):
                end, next_idx = _capture_yaml_block(lines, idx, cur_ind)
                rhs = _strip_yaml_comment(m.group(1)).strip()
                if rhs:
                    if rhs.startswith("[") and rhs.endswith("]"):
                        out[jid] = [_unquote_yaml_value(p).strip() for p in rhs[1:-1].split(",") if p.strip()]
                    else:
                        out[jid] = _unquote_yaml_value(rhs).strip()
                else:
                    children = [
                        _strip_yaml_comment(c).strip()
                        for c in lines[idx + 1 : end]
                        if c.strip() and not c.strip().startswith("#")
                    ]
                    if children and all(c.startswith("-") for c in children):
                        out[jid] = [_unquote_yaml_value(re.sub(r"^-\s*", "", c)).strip() for c in children]
                    else:
                        out[jid] = "\n".join(children)
                idx = next_idx
                continue
            idx += 1
    return out


def _extract_workflow_working_directories(text: str) -> dict[tuple[str, ...], str]:
    yaml_mod = _load_yaml_module()
    out: dict[tuple[str, ...], str] = {}
    if yaml_mod is not None:
        try:
            wf = _safe_load_yaml(yaml_mod, text)
        except yaml_mod.YAMLError:
            wf = None
        if isinstance(wf, Mapping):
            wf_def = wf.get("defaults")
            if isinstance(wf_def, Mapping) and isinstance(wf_def.get("run"), Mapping):
                wd = wf_def["run"].get("working-directory")
                if wd is not None and str(wd).strip():
                    out[("workflow",)] = str(wd).strip()
            if isinstance(wf.get("jobs"), Mapping):
                for jid, job in wf["jobs"].items():
                    if not isinstance(job, Mapping):
                        continue
                    jkey = str(jid)
                    j_def = job.get("defaults")
                    if isinstance(j_def, Mapping) and isinstance(j_def.get("run"), Mapping):
                        wd = j_def["run"].get("working-directory")
                        if wd is not None and str(wd).strip():
                            out[("job", jkey)] = str(wd).strip()
                    if isinstance(job.get("steps"), list):
                        for idx, st in enumerate(job["steps"]):
                            if not isinstance(st, Mapping):
                                continue
                            wd = st.get("working-directory")
                            if wd is not None and str(wd).strip():
                                ident = str(st.get("id") or st.get("name") or f"#{idx}")
                                out[("step", jkey, ident)] = str(wd).strip()
        return out
    lines = text.splitlines()
    jobs, bounds, _, _, _ = _parse_job_steps(lines)
    covered_steps: set[int] = set()
    for jid, spans in jobs.items():
        for idx, (_, _, s, e) in enumerate(spans):
            covered_steps.update(range(s, e))
            blk = lines[s:e]
            ident = _step_id(blk) or _step_name(blk) or f"#{idx}"
            for ln in blk:
                cleaned = _strip_yaml_comment(ln)
                if FLOW_WORKING_DIR_RE.search(cleaned):
                    out[("step", jid, ident)] = "<flow>"
                elif m := WORKING_DIR_KEY_RE.match(cleaned):
                    if val := _unquote_yaml_value(m.group(1)).strip():
                        out[("step", jid, ident)] = val
    covered_jobs: set[int] = set()
    for jid, (js, je) in bounds.items():
        covered_jobs.update(range(js, je))
        for i in range(js, je):
            if i in covered_steps:
                continue
            cleaned = _strip_yaml_comment(lines[i])
            if FLOW_WORKING_DIR_RE.search(cleaned):
                out[("job", jid)] = "<flow>"
            elif m := WORKING_DIR_KEY_RE.match(cleaned):
                if val := _unquote_yaml_value(m.group(1)).strip():
                    out[("job", jid)] = val
    for i, ln in enumerate(lines):
        if i in covered_jobs:
            continue
        cleaned = _strip_yaml_comment(ln)
        if FLOW_WORKING_DIR_RE.search(cleaned):
            out[("workflow",)] = "<flow>"
        elif m := WORKING_DIR_KEY_RE.match(cleaned):
            if val := _unquote_yaml_value(m.group(1)).strip():
                out[("workflow",)] = val
    return out


def _extract_workflow_shell_standalone_assignments(text: str) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        cleaned = _strip_yaml_comment(stripped)
        for m in WORKFLOW_SHELL_STANDALONE_ASSIGN_RE.finditer(cleaned):
            k = m.group(1)
            raw_v = m.group(2).strip()
            found.setdefault(k, set()).add(raw_v)
    return found


def _normalize_yaml_scalar_value(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bool):
        return "true" if raw else "false"
    if isinstance(raw, str):
        return raw
    if isinstance(raw, (int, float)):
        return str(raw)
    if isinstance(raw, (datetime.date, datetime.datetime)):
        return raw.isoformat()
    return json.dumps(raw, sort_keys=True, default=str)


def _extract_workflow_jobs_and_uses(text: str) -> dict[str, str | None]:
    yaml_mod = _load_yaml_module()
    out: dict[str, str | None] = {}
    if yaml_mod is not None:
        try:
            wf = _safe_load_yaml(yaml_mod, text)
        except yaml_mod.YAMLError:
            wf = None
        if isinstance(wf, Mapping) and isinstance(wf.get("jobs"), Mapping):
            for jid, job in wf["jobs"].items():
                jkey = str(jid)
                raw_uses = job.get("uses") if isinstance(job, Mapping) else None
                out[jkey] = _normalize_step_uses(raw_uses) if isinstance(raw_uses, str) and raw_uses.strip() else None
        return out
    lines = text.splitlines()
    _, bounds, _, jobs_count, unparsed_job = _parse_job_steps(lines)
    if unparsed_job or (jobs_count == 0 and re.search(r"(?m)^jobs\s*:\s*\{", text)):
        raise UpgradeError(
            "cannot parse flow-style or complex workflow jobs mapping without PyYAML; reconcile manually",
            config_valid=True,
        )
    for jid, (js, je) in bounds.items():
        out[jid] = None
        child_ind = -1
        for i in range(js + 1, je):
            ln = lines[i]
            stripped = ln.strip()
            if not stripped or stripped.startswith("#"):
                continue
            cur_ind = len(ln) - len(ln.lstrip(" "))
            if child_ind < 0:
                child_ind = cur_ind
            if cur_ind == child_ind:
                cleaned = _strip_yaml_comment(stripped)
                if m := JOB_USES_KEY_RE.match(cleaned):
                    out[jid] = _normalize_step_uses(_unquote_yaml_value(m.group(1))) or None
                    break
    return out


def _extract_step_with_map_stdlib(step_lines: Sequence[str]) -> dict[str, str]:
    if not step_lines:
        return {}
    first_raw = step_lines[0]
    first_clean = _strip_yaml_comment(first_raw)
    if re.search(r"""\{[^}\n]*(?:["']?with["']?)\s*:""", first_clean):
        raise UpgradeError(
            "cannot parse flow-style step with: mapping without PyYAML; reconcile manually",
            config_valid=True,
        )
    m_dash = re.match(r"^(\s*-\s+)", first_raw)
    key_ind = len(m_dash.group(1)) if m_dash else -1
    with_idx, with_ind, with_rhs = -1, -1, ""
    if m0 := STEP_WITH_KEY_RE.match(first_clean.strip()):
        with_idx, with_ind, with_rhs = 0, len(first_raw) - len(first_raw.lstrip(" ")), m0.group(1).strip()
    else:
        for idx in range(1, len(step_lines)):
            ln = step_lines[idx]
            stripped = ln.strip()
            if not stripped or stripped.startswith("#"):
                continue
            ln_ind = len(ln) - len(ln.lstrip(" "))
            if key_ind < 0:
                key_ind = ln_ind
            if ln_ind == key_ind:
                cleaned = _strip_yaml_comment(stripped)
                if mw := STEP_WITH_KEY_RE.match(cleaned):
                    with_idx, with_ind, with_rhs = idx, ln_ind, mw.group(1).strip()
                    break
    if with_idx < 0:
        return {}
    if with_rhs.startswith("{"):
        return {k: v for k, v in _parse_flow_env_entries(with_rhs)}
    if with_rhs:
        raise UpgradeError(
            "cannot parse scalar or malformed step with: value without PyYAML; reconcile manually",
            config_valid=True,
        )
    end_idx, _ = _capture_yaml_block(step_lines, with_idx, with_ind)
    entry_re = re.compile(r"""^\s+(?:"([^"]+)"|'([^']+)'|([A-Za-z0-9_.-]+))\s*:\s*(.*)$""")
    out: dict[str, str] = {}
    child_ind, idx = -1, with_idx + 1
    while idx < end_idx:
        ln = step_lines[idx]
        stripped = ln.strip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue
        cur_ind = len(ln) - len(ln.lstrip(" "))
        if child_ind < 0:
            child_ind = cur_ind
        if cur_ind == child_ind and (m := entry_re.match(ln)):
            k = m.group(1) or m.group(2) or m.group(3)
            raw_v = _strip_yaml_comment(m.group(4)).strip()
            if raw_v in ("|", "|-", "|+", ">", ">-", ">+"):
                b_end, next_idx = _capture_yaml_block(step_lines, idx, cur_ind)
                out[k] = "\n".join(c.strip() for c in step_lines[idx + 1 : b_end] if c.strip())
                idx = next_idx
                continue
            if not raw_v:
                b_end, next_idx = _capture_yaml_block(step_lines, idx, cur_ind)
                nested = [c.strip() for c in step_lines[idx + 1 : b_end] if c.strip() and not c.strip().startswith("#")]
                out[k] = "\n".join(nested) if nested else ""
                idx = next_idx
                continue
            if raw_v in ("~", "null", "Null", "NULL"):
                val = ""
            elif raw_v in ("True", "TRUE"):
                val = "true"
            elif raw_v in ("False", "FALSE"):
                val = "false"
            else:
                val = _unquote_yaml_value(raw_v)
            out[k] = val
        idx += 1
    return out


def _extract_workflow_step_with_maps(text: str) -> dict[tuple[str, str, int], dict[str, str]]:
    yaml_mod = _load_yaml_module()
    out: dict[tuple[str, str, int], dict[str, str]] = {}
    if yaml_mod is not None:
        try:
            wf = _safe_load_yaml(yaml_mod, text)
        except yaml_mod.YAMLError:
            wf = None
        if isinstance(wf, Mapping) and isinstance(wf.get("jobs"), Mapping):
            for jid, job in wf["jobs"].items():
                if not isinstance(job, Mapping) or not isinstance(job.get("steps"), list):
                    continue
                jkey = str(jid)
                occ: dict[str, int] = {}
                for st in job["steps"]:
                    if not isinstance(st, Mapping):
                        continue
                    raw_uses = st.get("uses")
                    if not isinstance(raw_uses, str):
                        continue
                    norm = _normalize_step_uses(raw_uses)
                    if not norm or norm == "actions/create-github-app-token":
                        continue
                    idx = occ.get(norm, 0)
                    occ[norm] = idx + 1
                    raw_with = st.get("with")
                    w_map: dict[str, str] = {}
                    if isinstance(raw_with, Mapping):
                        for wk, wv in raw_with.items():
                            w_map[str(wk)] = _normalize_yaml_scalar_value(wv)
                    out[(jkey, norm, idx)] = w_map
        return out
    lines = text.splitlines()
    jobs, _, _, _, _ = _parse_job_steps(lines)
    for jid, spans in jobs.items():
        occ = {}
        for _, _, s, e in spans:
            step_lines = lines[s:e]
            step_uses = ""
            first_raw = step_lines[0]
            first_clean = _strip_yaml_comment(first_raw)
            if fm := FLOW_STEP_USES_RE.search(first_clean):
                step_uses = _normalize_step_uses(_unquote_yaml_value(fm.group(1)))
            elif m := STEP_USES_KEY_RE.match(first_clean):
                step_uses = _normalize_step_uses(_unquote_yaml_value(m.group(1)))
            else:
                m_dash = re.match(r"^(\s*-\s+)", first_raw)
                key_ind = len(m_dash.group(1)) if m_dash else -1
                for ln in step_lines[1:]:
                    if not ln.strip() or ln.strip().startswith("#"):
                        continue
                    ln_ind = len(ln) - len(ln.lstrip(" "))
                    if key_ind < 0:
                        key_ind = ln_ind
                    if ln_ind == key_ind:
                        cleaned = _strip_yaml_comment(ln)
                        if m := STEP_USES_KEY_RE.match(cleaned):
                            step_uses = _normalize_step_uses(_unquote_yaml_value(m.group(1)))
                            break
            if not step_uses or step_uses == "actions/create-github-app-token":
                continue
            idx = occ.get(step_uses, 0)
            occ[step_uses] = idx + 1
            out[(jid, step_uses, idx)] = _extract_step_with_map_stdlib(step_lines)
    return out


def _step_scalar_prop_stdlib(step_lines: Sequence[str], prop: str) -> str:
    if not step_lines:
        return ""
    first_raw = step_lines[0]
    first_clean = _strip_yaml_comment(first_raw)
    flow_re = re.compile(rf"""\{{[^}}\n]*(?:["']?{re.escape(prop)}["']?)\s*:\s*([^,}}]+)""")
    if fm := flow_re.search(first_clean):
        return _unquote_yaml_value(fm.group(1)).strip()
    prop_re = re.compile(rf"""^(?:-\s+)?(?:"{re.escape(prop)}"|'{re.escape(prop)}'|{re.escape(prop)})\s*:\s*(.+)$""")
    if m0 := prop_re.match(first_clean.strip()):
        return _unquote_yaml_value(m0.group(1)).strip()
    m_dash = re.match(r"^(\s*-\s+)", first_raw)
    key_ind = len(m_dash.group(1)) if m_dash else -1
    for ln in step_lines[1:]:
        stripped = ln.strip()
        if not stripped or stripped.startswith("#"):
            continue
        ln_ind = len(ln) - len(ln.lstrip(" "))
        if key_ind < 0:
            key_ind = ln_ind
        if ln_ind == key_ind:
            cleaned = _strip_yaml_comment(stripped)
            if m := prop_re.match(cleaned):
                return _unquote_yaml_value(m.group(1)).strip()
    return ""


def _normalize_run_script_body(
    body: str,
    *,
    migrated_pin_vals: Mapping[str, str] | None = None,
    pin: str | None = None,
) -> str:
    dedented = textwrap.dedent(body.replace("\r\n", "\n"))
    out_lines: list[str] = []
    for ln in dedented.splitlines():
        if (migrated_pin_vals or pin is not None) and (
            m := re.fullmatch(
                r"""\s*(?:export[ \t]+)?(CODE_MOWER_STANDALONE_(?:REF|REPO_URL|SOURCE_DIR))=(?!=)("[^"\n]*"|'[^'\n]*'|[^\s#;|&]*)\s*""",
                ln,
            )
        ):
            k, raw_v = m.group(1), m.group(2).strip()
            unq_v = _unquote_yaml_value(raw_v).strip()
            if migrated_pin_vals and k in migrated_pin_vals and unq_v == migrated_pin_vals[k]:
                continue
            if k == STANDALONE_REF_KEY and pin is not None and "$" not in unq_v:
                continue
        out_lines.append(ln)
    while out_lines and out_lines[0] == "":
        out_lines.pop(0)
    while out_lines and out_lines[-1] == "":
        out_lines.pop()
    return "\n".join(out_lines)


def _fold_yaml_block_lines(dedented: str) -> str:
    lines = dedented.splitlines()
    out: list[str] = []
    prev_kind: str | None = None
    blank_count = 0
    for ln in lines:
        if ln == "":
            blank_count += 1
            prev_kind = "blank"
            continue
        cur_kind = "indented" if ln[0] in (" ", "\t") else "plain"
        if not out:
            out.append("\n" * blank_count + ln)
        elif prev_kind == "blank":
            sep = "\n" * blank_count if (cur_kind == "plain" and not out[-1].startswith((" ", "\t"))) else "\n" * (blank_count + 1)
            out.append(sep + ln)
        elif prev_kind == "plain" and cur_kind == "plain":
            out[-1] = f"{out[-1]} {ln}"
        else:
            out.append("\n" + ln)
        blank_count = 0
        prev_kind = cur_kind
    return "".join(out)


def _extract_step_run_body_stdlib(blk: Sequence[str]) -> tuple[bool, str]:
    if not blk:
        return False, ""
    first_raw = blk[0]
    first_clean = _strip_yaml_comment(first_raw)
    if fm := re.search(r"""\{[^}\n]*(?:["']?run["']?)\s*:\s*([^,}]+)""", first_clean):
        return True, _unquote_yaml_value(fm.group(1))
    run_line_re = re.compile(r"""^(?:-\s+)?(?:"run"|'run'|run)\s*:(.*)$""")
    run_idx, run_ind, run_rhs = -1, -1, ""
    if m0 := run_line_re.match(first_raw.strip()):
        run_idx = 0
        run_ind = len(first_raw) - len(first_raw.lstrip(" "))
        run_rhs = m0.group(1).strip()
    else:
        m_dash = re.match(r"^(\s*-\s+)", first_raw)
        key_ind = len(m_dash.group(1)) if m_dash else -1
        for idx, ln in enumerate(blk[1:], start=1):
            stripped = ln.strip()
            if not stripped or stripped.startswith("#"):
                continue
            ln_ind = len(ln) - len(ln.lstrip(" "))
            if key_ind < 0:
                key_ind = ln_ind
            if ln_ind == key_ind:
                if mr := run_line_re.match(stripped):
                    run_idx, run_ind, run_rhs = idx, ln_ind, mr.group(1).strip()
                    break
    if run_idx < 0:
        return False, ""
    rhs_clean = _strip_yaml_comment(run_rhs).strip()
    if re.fullmatch(r"[|>][0-9]*[+-]?", rhs_clean):
        body_lines: list[str] = []
        for ln in blk[run_idx + 1 :]:
            if not ln.strip():
                body_lines.append("")
                continue
            ln_ind = len(ln) - len(ln.lstrip(" "))
            if ln_ind <= run_ind:
                break
            body_lines.append(ln)
        dedented = textwrap.dedent("\n".join(body_lines))
        return True, (_fold_yaml_block_lines(dedented) if rhs_clean.startswith(">") else dedented)
    return True, _unquote_yaml_value(run_rhs)


def _extract_workflow_run_steps_stdlib(
    text: str,
    *,
    migrated_pin_vals: Mapping[str, str] | None = None,
    pin: str | None = None,
) -> dict[tuple[str, str, int], str]:
    out: dict[tuple[str, str, int], str] = {}
    lines = text.splitlines()
    jobs, _, _, _, _ = _parse_job_steps(lines)
    for jid, spans in jobs.items():
        occ: dict[str, int] = {}
        for _, _, s, e in spans:
            blk = lines[s:e]
            if not blk or _is_app_token_step(blk):
                continue
            first_raw = blk[0]
            first_clean = _strip_yaml_comment(first_raw)
            has_uses = bool(FLOW_STEP_USES_RE.search(first_clean) or STEP_USES_KEY_RE.match(first_clean))
            m_dash = re.match(r"^(\s*-\s+)", first_raw)
            key_ind = len(m_dash.group(1)) if m_dash else -1
            for ln in blk[1:]:
                stripped = ln.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                ln_ind = len(ln) - len(ln.lstrip(" "))
                if key_ind < 0:
                    key_ind = ln_ind
                if ln_ind == key_ind and STEP_USES_KEY_RE.match(_strip_yaml_comment(stripped)):
                    has_uses = True
            has_run, raw_run = _extract_step_run_body_stdlib(blk)
            if not has_run or has_uses:
                continue
            raw_id = _step_scalar_prop_stdlib(blk, "id")
            raw_name = _step_scalar_prop_stdlib(blk, "name")
            ident = f"id:{raw_id}" if raw_id else (f"name:{raw_name}" if raw_name else "<unnamed>")
            idx = occ.get(ident, 0)
            occ[ident] = idx + 1
            out[(jid, ident, idx)] = _normalize_run_script_body(
                raw_run,
                migrated_pin_vals=migrated_pin_vals,
                pin=pin,
            )
    return out


def _extract_workflow_run_steps(
    text: str,
    *,
    migrated_pin_vals: Mapping[str, str] | None = None,
    pin: str | None = None,
) -> dict[tuple[str, str, int], str]:
    yaml_mod = _load_yaml_module()
    out: dict[tuple[str, str, int], str] = {}
    if yaml_mod is not None:
        try:
            wf = _safe_load_yaml(yaml_mod, text)
        except yaml_mod.YAMLError:
            wf = None
        if isinstance(wf, Mapping) and isinstance(wf.get("jobs"), Mapping):
            for jid, job in wf["jobs"].items():
                if not isinstance(job, Mapping) or not isinstance(job.get("steps"), list):
                    continue
                jkey = str(jid)
                occ: dict[str, int] = {}
                for st in job["steps"]:
                    if not isinstance(st, Mapping) or "run" not in st or "uses" in st:
                        continue
                    raw_id = str(st.get("id") or "").strip()
                    raw_name = str(st.get("name") or "").strip()
                    raw_run = "" if st.get("run") is None else str(st.get("run"))
                    step_blob = f"{raw_id}\n{raw_name}\n{raw_run}\n{st.get('env') or ''}"
                    if raw_id == "app-token-check" or any(mk in step_blob for mk in (*APP_TOKEN_MARKERS, APP_TOKEN_ACTION)):
                        continue
                    ident = f"id:{raw_id}" if raw_id else (f"name:{raw_name}" if raw_name else "<unnamed>")
                    idx = occ.get(ident, 0)
                    occ[ident] = idx + 1
                    out[(jkey, ident, idx)] = _normalize_run_script_body(
                        raw_run,
                        migrated_pin_vals=migrated_pin_vals,
                        pin=pin,
                    )
        return out
    return _extract_workflow_run_steps_stdlib(text, migrated_pin_vals=migrated_pin_vals, pin=pin)


def _template_text_matches(template_text: str, candidate: str) -> bool:
    if "__" not in template_text:
        return template_text == candidate
    parts = re.split(r"__[A-Z][A-Z0-9_]*__", template_text)
    if len(parts) == 1:
        return template_text == candidate
    pattern = r"[^\n]*".join(re.escape(p) for p in parts)
    return bool(re.fullmatch(pattern, candidate))


def _resolve_workflow_template_path(
    source_root: Path,
    pkg_root: Path,
    entry: Mapping[str, Any],
) -> Path | None:
    candidates: list[Path] = []
    for key in ("package_copy_from", "copy_from"):
        rel = str(entry.get(key) or "").strip()
        if rel:
            candidates.append(pkg_root / rel)
            candidates.append(source_root / "src" / "code_mower" / rel)
            candidates.append(source_root / rel)
    return next((p for p in candidates if p.is_file()), None)


def _extract_template_run_steps_from_text(
    raw_text: str,
    *,
    migrated_pin_vals: Mapping[str, str] | None = None,
    pin: str | None = None,
) -> dict[tuple[str, str, int], str]:
    cleaned = raw_text.replace("{% raw %}", "").replace("{% endraw %}", "")
    parsed = _extract_workflow_run_steps(cleaned, migrated_pin_vals=migrated_pin_vals, pin=pin)
    if not parsed:
        parsed = _extract_workflow_run_steps_stdlib(cleaned, migrated_pin_vals=migrated_pin_vals, pin=pin)
    return parsed


def _load_template_run_steps(
    source_root: Path,
    pkg_root: Path,
    entry: Mapping[str, Any],
    *,
    migrated_pin_vals: Mapping[str, str] | None = None,
    pin: str | None = None,
) -> dict[tuple[str, str, int], str]:
    tmpl_path = _resolve_workflow_template_path(source_root, pkg_root, entry)
    if tmpl_path is None:
        return {}
    try:
        raw_text = tmpl_path.read_text(encoding="utf-8")
    except OSError:
        return {}
    return _extract_template_run_steps_from_text(
        raw_text,
        migrated_pin_vals=migrated_pin_vals,
        pin=pin,
    )


def _normalize_step_uses(raw: str) -> str:
    val = raw.strip()
    if not val:
        return ""
    if val.startswith(("./", "../")):
        return val.rstrip("/")
    if val.startswith("docker://"):
        return val
    return val.split("@", 1)[0].strip()


def _extract_workflow_step_uses(text: str) -> set[str]:
    yaml_mod = _load_yaml_module()
    found: set[str] = set()
    if yaml_mod is not None:
        try:
            wf = _safe_load_yaml(yaml_mod, text)
        except yaml_mod.YAMLError:
            wf = None
        if isinstance(wf, Mapping) and isinstance(wf.get("jobs"), Mapping):
            for job in wf["jobs"].values():
                if isinstance(job, Mapping) and isinstance(job.get("steps"), list):
                    for st in job["steps"]:
                        if isinstance(st, Mapping):
                            raw = st.get("uses")
                            if isinstance(raw, str) and (norm := _normalize_step_uses(raw)):
                                found.add(norm)
        return found
    lines = text.splitlines()
    jobs, _, _, _, _ = _parse_job_steps(lines)
    for spans in jobs.values():
        for _, _, s, e in spans:
            first_raw = lines[s]
            first_clean = _strip_yaml_comment(first_raw)
            if fm := FLOW_STEP_USES_RE.search(first_clean):
                if norm := _normalize_step_uses(_unquote_yaml_value(fm.group(1))):
                    found.add(norm)
                continue
            if m := STEP_USES_KEY_RE.match(first_clean):
                if norm := _normalize_step_uses(_unquote_yaml_value(m.group(1))):
                    found.add(norm)
                continue
            m_dash = re.match(r"^(\s*-\s+)", first_raw)
            key_ind = len(m_dash.group(1)) if m_dash else -1
            for ln in lines[s + 1 : e]:
                if not ln.strip() or ln.strip().startswith("#"):
                    continue
                ln_ind = len(ln) - len(ln.lstrip(" "))
                if key_ind < 0:
                    key_ind = ln_ind
                if ln_ind == key_ind:
                    cleaned = _strip_yaml_comment(ln)
                    if m := STEP_USES_KEY_RE.match(cleaned):
                        if norm := _normalize_step_uses(_unquote_yaml_value(m.group(1))):
                            found.add(norm)
                        break
    return found


def _parse_flow_env_entries(raw_rhs: str) -> list[tuple[str, str]]:
    rhs = _strip_yaml_comment(raw_rhs).strip()
    if not (rhs.startswith("{") and rhs.endswith("}")):
        raise UpgradeError(
            "cannot parse multiline or malformed flow YAML env mapping without PyYAML; reconcile manually",
            config_valid=True,
        )
    inner = rhs[1:-1].strip()
    if not inner:
        return []
    parts: list[str] = []
    buf: list[str] = []
    in_s, in_d, i, n = False, False, 0, len(inner)
    while i < n:
        ch = inner[i]
        if in_s:
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and inner[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_s = False
            i += 1
            continue
        if in_d:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(inner[i + 1])
                i += 2
                continue
            if ch == '"':
                in_d = False
            i += 1
            continue
        if inner[i : i + 3] == "${{":
            end_expr = inner.find("}}", i + 3)
            if end_expr < 0:
                raise UpgradeError(
                    "cannot parse unclosed expression in flow YAML env mapping without PyYAML; reconcile manually",
                    config_valid=True,
                )
            buf.append(inner[i : end_expr + 2])
            i = end_expr + 2
            continue
        if ch == "'":
            in_s = True
            buf.append(ch)
        elif ch == '"':
            in_d = True
            buf.append(ch)
        elif ch in "{}[]":
            raise UpgradeError(
                "cannot parse nested flow YAML env mapping without PyYAML; reconcile manually",
                config_valid=True,
            )
        elif ch == ",":
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    if in_s or in_d:
        raise UpgradeError(
            "cannot parse unclosed quote in flow YAML env mapping without PyYAML; reconcile manually",
            config_valid=True,
        )
    parts.append("".join(buf))
    entries: list[tuple[str, str]] = []
    for raw_part in parts:
        seg = raw_part.strip()
        if not seg:
            continue
        colon_idx = -1
        q_s, q_d, j = False, False, 0
        while j < len(seg):
            c = seg[j]
            if q_s:
                if c == "'" and j + 1 < len(seg) and seg[j + 1] == "'":
                    j += 2
                    continue
                if c == "'":
                    q_s = False
            elif q_d:
                if c == "\\" and j + 1 < len(seg):
                    j += 2
                    continue
                if c == '"':
                    q_d = False
            elif c == "'":
                q_s = True
            elif c == '"':
                q_d = True
            elif c == ":":
                colon_idx = j
                break
            j += 1
        if colon_idx < 0:
            raise UpgradeError(
                "cannot parse malformed entry in flow YAML env mapping without PyYAML; reconcile manually",
                config_valid=True,
            )
        raw_k = seg[:colon_idx].strip()
        raw_v = seg[colon_idx + 1 :].strip()
        k = _unquote_yaml_value(raw_k).strip()
        if not k or (raw_k[:1] not in ("'", '"') and any(ch.isspace() for ch in k)):
            raise UpgradeError(
                "cannot parse malformed key in flow YAML env mapping without PyYAML; reconcile manually",
                config_valid=True,
            )
        v = "" if raw_v in ("", "~", "null", "Null", "NULL") else _unquote_yaml_value(raw_v)
        entries.append((k, v))
    return entries


def _iter_workflow_env_entries_stdlib(text: str) -> list[tuple[str, str]]:
    entry_re = re.compile(r"""^\s+(?:"([^"]+)"|'([^']+)'|([A-Za-z_][A-Za-z0-9_-]*))\s*:\s*(.*)$""")
    env_key_re = re.compile(r"""^(?:-\s+)?(?:env|"env"|'env')\s*:(.*)$""")
    in_env, env_ind = False, -1
    entries: list[tuple[str, str]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        cur_ind = len(line) - len(line.lstrip(" "))
        if in_env and cur_ind <= env_ind:
            in_env = False
        if em := env_key_re.match(stripped):
            rhs = _strip_yaml_comment(em.group(1)).strip()
            if not rhs:
                in_env, env_ind = True, cur_ind
            elif rhs.startswith("{"):
                entries.extend(_parse_flow_env_entries(rhs))
            continue
        if in_env and (m := entry_re.match(line)):
            k = m.group(1) or m.group(2) or m.group(3)
            raw_val = _strip_yaml_comment(m.group(4)).strip()
            v = "" if raw_val in ("", "~", "null", "Null", "NULL") else _unquote_yaml_value(raw_val)
            entries.append((k, v))
    return entries


def _extract_workflow_env_map_matching(text: str, key_predicate: Callable[[str], bool]) -> dict[str, set[str]]:
    yaml_mod = _load_yaml_module()
    found: dict[str, set[str]] = {}
    if yaml_mod is not None:
        try:
            wf = _safe_load_yaml(yaml_mod, text)
        except yaml_mod.YAMLError:
            wf = None
        if isinstance(wf, Mapping):
            env_maps: list[Mapping[str, Any]] = []
            if isinstance(wf.get("env"), Mapping):
                env_maps.append(wf["env"])
            if isinstance(wf.get("jobs"), Mapping):
                for job in wf["jobs"].values():
                    if isinstance(job, Mapping):
                        if isinstance(job.get("env"), Mapping):
                            env_maps.append(job["env"])
                        if isinstance(job.get("steps"), list):
                            env_maps.extend(
                                st["env"]
                                for st in job["steps"]
                                if isinstance(st, Mapping) and isinstance(st.get("env"), Mapping)
                            )
            for env_map in env_maps:
                for raw_k, raw_v in env_map.items():
                    k = str(raw_k)
                    if not key_predicate(k):
                        continue
                    v = "" if raw_v is None else str(raw_v).strip()
                    found.setdefault(k, set()).add(v)
        return found
    for k, v in _iter_workflow_env_entries_stdlib(text):
        if key_predicate(k):
            found.setdefault(k, set()).add(v)
    return found


def _extract_workflow_standalone_env_map(text: str) -> dict[str, set[str]]:
    return _extract_workflow_env_map_matching(
        text,
        lambda k: k not in HANDLED_STANDALONE_ENV_KEYS and bool(EXTRA_WORKFLOW_STANDALONE_KEY_RE.fullmatch(k)),
    )


def _extract_workflow_scoped_env_map(
    text: str,
    *,
    key_predicate: Callable[[str], bool] | None = None,
) -> dict[tuple[str, str, str, str], str]:
    yaml_mod = _load_yaml_module()
    found: dict[tuple[str, str, str, str], str] = {}
    if yaml_mod is not None:
        try:
            wf = _safe_load_yaml(yaml_mod, text)
        except yaml_mod.YAMLError:
            wf = None
        if isinstance(wf, Mapping):
            def _record(scope: str, jid: str, sid: str, env_map: Any) -> None:
                if not isinstance(env_map, Mapping):
                    return
                for raw_k, raw_v in env_map.items():
                    k = str(raw_k)
                    if key_predicate is None or key_predicate(k):
                        found[(scope, jid, sid, k)] = _normalize_yaml_scalar_value(raw_v)

            _record("workflow", "", "", wf.get("env"))
            if isinstance(wf.get("jobs"), Mapping):
                for jid, job in wf["jobs"].items():
                    if not isinstance(job, Mapping):
                        continue
                    jkey = str(jid)
                    _record("job", jkey, "", job.get("env"))
                    if isinstance(job.get("steps"), list):
                        for idx, st in enumerate(job["steps"]):
                            if not isinstance(st, Mapping):
                                continue
                            raw_id = str(st.get("id") or "").strip()
                            raw_name = str(st.get("name") or "").strip()
                            step_blob = f"{raw_id}\n{raw_name}\n{st.get('uses') or ''}\n{st.get('run') or ''}\n{st.get('env') or ''}"
                            if raw_id == "app-token-check" or any(mk in step_blob for mk in (*APP_TOKEN_MARKERS, APP_TOKEN_ACTION)):
                                continue
                            sid = raw_id or raw_name or f"#{idx}"
                            _record("step", jkey, sid, st.get("env"))
        return found
    lines = text.splitlines()
    jobs, bounds, _, _, _ = _parse_job_steps(lines)
    covered_steps: set[int] = set()
    for jid, spans in jobs.items():
        for idx, (_, _, s, e) in enumerate(spans):
            covered_steps.update(range(s, e))
            blk = lines[s:e]
            if _is_app_token_step(blk):
                continue
            sid = _step_scalar_prop_stdlib(blk, "id") or _step_scalar_prop_stdlib(blk, "name") or f"#{idx}"
            for k, v in _iter_workflow_env_entries_stdlib("\n".join(blk)):
                if key_predicate is None or key_predicate(k):
                    found[("step", jid, sid, k)] = v
    covered_jobs: set[int] = set()
    for jid, (js, je) in bounds.items():
        covered_jobs.update(range(js, je))
        job_only = "\n".join(lines[i] for i in range(js, je) if i not in covered_steps)
        for k, v in _iter_workflow_env_entries_stdlib(job_only):
            if key_predicate is None or key_predicate(k):
                found[("job", jid, "", k)] = v
    wf_only = "\n".join(ln for i, ln in enumerate(lines) if i not in covered_jobs)
    for k, v in _iter_workflow_env_entries_stdlib(wf_only):
        if key_predicate is None or key_predicate(k):
            found[("workflow", "", "", k)] = v
    return found


def _extract_workflow_path_env_map(text: str) -> dict[tuple[str, str, str, str], str]:
    return _extract_workflow_scoped_env_map(
        text,
        key_predicate=lambda k: not k.startswith("CODE_MOWER_STANDALONE_") and bool(WORKFLOW_PATH_ENV_KEY_RE.fullmatch(k)),
    )


def _extract_workflow_all_env_map(text: str) -> dict[tuple[str, str, str, str], str]:
    return _extract_workflow_scoped_env_map(text)


def _default_owner_surface_env_values(init_mod: Any) -> dict[str, str]:
    d = getattr(init_mod, "OWNER_SURFACE_DEFAULTS", {})
    if not isinstance(d, Mapping):
        return {}
    return {
        "READY_LABEL": str(d.get("ready_label", "")),
        "CODE_MOWER_READY_LABEL": str(d.get("ready_label", "")),
        "NEEDS_OWNER_LABEL": str(d.get("needs_owner_label", "")),
        "CODE_MOWER_OWNER_LABEL": str(d.get("needs_owner_label", "")),
        "OWNER_DECISION_LABEL": str(d.get("owner_decision_label", "")),
        "OWNER_SITTING_LABEL": str(d.get("owner_sitting_label", "")),
        "CODE_MOWER_OWNER_SITTING_LABEL": str(d.get("owner_sitting_label", "")),
        "OWNER_LOGIN": str(d.get("owner_login", "")),
        "CODE_MOWER_OWNER_LOGIN": str(d.get("owner_login", "")),
        "STATUS_ISSUE": str(d.get("status_issue", "")),
        "PHASE_LABELS": str(d.get("phase_labels", "")),
        "REVIEWER_SPEND_PATH": str(d.get("reviewer_spend_path", "")),
        "REVIEWER_VALUE_REPORT_PATH": str(d.get("reviewer_value_report_path", "")),
        "CODE_MOWER_GATE_AUTO_MERGE_LABEL": str(d.get("auto_merge_label", "")),
        "CODE_MOWER_GATE_OVERRIDE_LABEL": str(d.get("gate_override_label", "")),
        "CODE_MOWER_LOCAL_AUDIT_RUNNER_LABEL": str(d.get("local_audit_runner_label", "")),
        "CODE_MOWER_LOCAL_AUDIT_RUNNER_LABELS": str(d.get("local_audit_runner_labels", "")),
        "CODE_MOWER_DISPATCH_TOKEN_ENV": str(d.get("dispatch_token_env", "")),
    }


def _default_owner_surface_crons(init_mod: Any) -> dict[str, str]:
    d = getattr(init_mod, "OWNER_SURFACE_DEFAULTS", {})
    if not isinstance(d, Mapping):
        return {}
    mapping = {
        "weekly-status.yml": "weekly_cron",
        Path(getattr(init_mod, "BUILDER_DISPATCH_WORKFLOW_PATH", "dispatch-lanes.yml")).name: "builder_dispatch_cron",
        Path(getattr(init_mod, "GATE_HEALTH_WORKFLOW_PATH", "code-mower-gate-health.yml")).name: "gate_health_cron",
        Path(getattr(init_mod, "LANE_MAC_RUNNER_WORKFLOW_PATH", "lane-mac-runner.yml")).name: "lane_runner_cron",
    }
    return {wf: str(d.get(k, "")).strip() for wf, k in mapping.items() if str(d.get(k, "")).strip()}


def _normalize_yaml_obj(val: Any) -> Any:
    if isinstance(val, Mapping):
        return {("on" if k is True else str(k)): _normalize_yaml_obj(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_normalize_yaml_obj(x) for x in val]
    if isinstance(val, (datetime.date, datetime.datetime)):
        return val.isoformat()
    if isinstance(val, str):
        return val
    return val


def _normalize_on_value(raw: Any, *, builders_explicit: bool) -> Any:
    if isinstance(raw, str):
        return {raw.strip(): None}
    if isinstance(raw, list):
        return {str(x).strip(): None for x in raw}
    if isinstance(raw, Mapping):
        norm = _normalize_yaml_obj(raw)
        if builders_explicit and isinstance(norm, dict):
            wd = norm.get("workflow_dispatch")
            if isinstance(wd, dict) and isinstance(wd.get("inputs"), dict):
                lane_inp = wd["inputs"].get("lane")
                if isinstance(lane_inp, dict) and isinstance(lane_inp.get("description"), str) and lane_inp["description"].startswith("Lane to run ("):
                    lane_inp = dict(lane_inp)
                    lane_inp["description"] = "Lane to run (<lanes>)"
                    wd_inputs = dict(wd["inputs"])
                    wd_inputs["lane"] = lane_inp
                    wd_copy = dict(wd)
                    wd_copy["inputs"] = wd_inputs
                    norm["workflow_dispatch"] = wd_copy
        return norm
    return raw


def _normalize_cond_str(val: Any) -> Any:
    if not isinstance(val, str):
        return val
    out: list[str] = []
    in_s, in_d, pending_ws = False, False, False
    i, n = 0, len(val)
    while i < n:
        ch = val[i]
        if in_s:
            out.append(ch)
            if ch == "'":
                if i + 1 < n and val[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                in_s = False
            i += 1
            continue
        if in_d:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(val[i + 1])
                i += 2
                continue
            if ch == '"':
                in_d = False
            i += 1
            continue
        if ch.isspace():
            pending_ws = bool(out)
            i += 1
            continue
        if pending_ws:
            out.append(" ")
            pending_ws = False
        if ch == "'":
            in_s = True
        elif ch == '"':
            in_d = True
        out.append(ch)
        i += 1
    return "".join(out)


def _normalize_yaml_block_stdlib(lines: Sequence[str], *, collapse_ws: bool = False) -> str:
    cleaned_lines: list[str] = []
    for ln in lines:
        c = _strip_yaml_comment(ln).rstrip()
        if c.strip():
            cleaned_lines.append(c)
    text = textwrap.dedent("\n".join(cleaned_lines)).strip()
    return str(_normalize_cond_str(text)) if collapse_ws else text


def _extract_top_level_blocks_stdlib(text: str) -> dict[str, str]:
    lines = text.splitlines()
    key_re = re.compile(r"""^(?:"([^"]+)"|'([^']+)'|([A-Za-z0-9_.-]+))\s*:(.*)$""")
    blocks: dict[str, str] = {}
    idx = 0
    while idx < len(lines):
        ln = lines[idx]
        stripped = ln.strip()
        if not stripped or stripped.startswith("#") or stripped in ("---", "..."):
            idx += 1
            continue
        if len(ln) - len(ln.lstrip(" ")) == 0 and (m := key_re.match(ln)):
            k = m.group(1) or m.group(2) or m.group(3)
            rhs = _strip_yaml_comment(m.group(4)).strip()
            end, next_idx = _capture_yaml_block(lines, idx, 0)
            body = _normalize_yaml_block_stdlib([rhs, *lines[idx + 1 : end]]) if rhs else _normalize_yaml_block_stdlib(lines[idx + 1 : end])
            blocks[k] = body
            idx = next_idx
            continue
        idx += 1
    return blocks


def _extract_job_struct_stdlib(text: str) -> dict[str, dict[str, str]]:
    lines = text.splitlines()
    _, bounds, _, _, _ = _parse_job_steps(lines)
    key_re = re.compile(r"""^(?:"([^"]+)"|'([^']+)'|([A-Za-z0-9_.-]+))\s*:(.*)$""")
    skip_keys = {"runs-on", "permissions", "env", "steps", "uses"}
    out: dict[str, dict[str, str]] = {}
    for jid, (js, je) in bounds.items():
        jmap: dict[str, str] = {}
        child_ind, idx = -1, js + 1
        while idx < je:
            ln = lines[idx]
            stripped = ln.strip()
            if not stripped or stripped.startswith("#"):
                idx += 1
                continue
            cur_ind = len(ln) - len(ln.lstrip(" "))
            if child_ind < 0:
                child_ind = cur_ind
            if cur_ind == child_ind and (m := key_re.match(stripped)):
                k = m.group(1) or m.group(2) or m.group(3)
                end, next_idx = _capture_yaml_block(lines, idx, cur_ind)
                if k not in skip_keys:
                    rhs = _strip_yaml_comment(m.group(4)).strip()
                    raw_lines = [rhs, *lines[idx + 1 : end]] if rhs else list(lines[idx + 1 : end])
                    if k == "if":
                        raw_lines = [x for x in raw_lines if not re.fullmatch(r"[|>][0-9]*[+-]?", x.strip())]
                        jmap[k] = _normalize_yaml_block_stdlib(raw_lines, collapse_ws=True)
                    elif k == "name" and len(raw_lines) == 1:
                        jmap[k] = _unquote_yaml_value(raw_lines[0]).strip()
                    else:
                        jmap[k] = _normalize_yaml_block_stdlib(raw_lines)
                idx = next_idx
                continue
            idx += 1
        out[jid] = jmap
    return out


def _extract_step_struct_stdlib(text: str) -> tuple[dict[tuple[str, str, int], dict[str, str]], dict[tuple[str, str, int], dict[str, str]]]:
    lines = text.splitlines()
    jobs, _, _, _, _ = _parse_job_steps(lines)
    key_re = re.compile(r"""^(?:-\s+)?(?:"([^"]+)"|'([^']+)'|([A-Za-z0-9_.-]+))\s*:(.*)$""")
    skip_keys = {"id", "uses", "with", "run", "env", "working-directory"}
    out: dict[tuple[str, str, int], dict[str, str]] = {}
    with_out: dict[tuple[str, str, int], dict[str, str]] = {}
    for jid, spans in jobs.items():
        occ: dict[str, int] = {}
        for _, _, s, e in spans:
            blk = lines[s:e]
            if not blk or _is_app_token_step(blk):
                continue
            raw_id = _step_scalar_prop_stdlib(blk, "id")
            raw_name = _step_scalar_prop_stdlib(blk, "name")
            raw_uses = _normalize_step_uses(_step_scalar_prop_stdlib(blk, "uses"))
            sid = f"id:{raw_id}" if raw_id else (f"name:{raw_name}" if raw_name else (f"uses:{raw_uses}" if raw_uses else "<unnamed>"))
            o = occ.get(sid, 0)
            occ[sid] = o + 1
            smap: dict[str, str] = {}
            if raw_uses:
                smap["uses"] = raw_uses
            with_out[(jid, sid, o)] = _extract_step_with_map_stdlib(blk)
            first_raw = blk[0]
            first_clean = _strip_yaml_comment(first_raw)
            if first_clean.strip().startswith("- {") or first_clean.strip().startswith("{"):
                for fk, fv in _parse_flow_env_entries(first_clean[first_clean.find("{") :]):
                    if fk not in skip_keys:
                        smap[fk] = _normalize_cond_str(fv) if fk == "if" else fv
                out[(jid, sid, o)] = smap
                continue
            m_dash = re.match(r"^(\s*-\s+)", first_raw)
            key_ind = len(m_dash.group(1)) if m_dash else -1
            idx = 0
            while idx < len(blk):
                ln = blk[idx]
                stripped = ln.strip()
                if not stripped or stripped.startswith("#"):
                    idx += 1
                    continue
                ln_ind = len(ln) - len(ln.lstrip(" "))
                is_first = idx == 0 and bool(m_dash)
                if not is_first and key_ind < 0:
                    key_ind = ln_ind
                if is_first or ln_ind == key_ind:
                    if m := key_re.match(stripped):
                        k = m.group(1) or m.group(2) or m.group(3)
                        cap_ind = (key_ind - 1) if is_first else ln_ind
                        end, next_idx = _capture_yaml_block(blk, idx, cap_ind) if not is_first else (idx + 1, idx + 1)
                        if is_first and not _strip_yaml_comment(m.group(4)).strip():
                            end, next_idx = _capture_yaml_block(blk, idx, ln_ind)
                        if k not in skip_keys:
                            rhs = _strip_yaml_comment(m.group(4)).strip()
                            raw_lines = [rhs, *blk[idx + 1 : end]] if rhs else list(blk[idx + 1 : end])
                            if k == "if":
                                raw_lines = [x for x in raw_lines if not re.fullmatch(r"[|>][0-9]*[+-]?", x.strip())]
                                smap[k] = _normalize_yaml_block_stdlib(raw_lines, collapse_ws=True)
                            elif k == "name" and len(raw_lines) == 1:
                                smap[k] = _unquote_yaml_value(raw_lines[0]).strip()
                            else:
                                smap[k] = _normalize_yaml_block_stdlib(raw_lines)
                        idx = next_idx
                        continue
                idx += 1
            out[(jid, sid, o)] = smap
    return out, with_out


def _find_workflow_structural_diffs(
    existing: str,
    rendered: str,
    *,
    builders_explicit: bool,
    default_cron: str | None = None,
) -> list[str]:
    diffs: list[str] = []
    yaml_mod = _load_yaml_module()
    if yaml_mod is not None:
        try:
            ex_wf = _safe_load_yaml(yaml_mod, existing)
            gen_wf = _safe_load_yaml(yaml_mod, rendered)
        except yaml_mod.YAMLError:
            return diffs
        if not isinstance(ex_wf, Mapping) or not isinstance(gen_wf, Mapping):
            return diffs
        ex_top = {("on" if k is True else str(k)): v for k, v in ex_wf.items()}
        gen_top = {("on" if k is True else str(k)): v for k, v in gen_wf.items()}
        ex_on = _normalize_on_value(ex_top.get("on"), builders_explicit=builders_explicit)
        gen_on = _normalize_on_value(gen_top.get("on"), builders_explicit=builders_explicit)
        if (
            isinstance(ex_on, dict)
            and isinstance(gen_on, dict)
            and isinstance(ex_on.get("schedule"), list)
            and isinstance(gen_on.get("schedule"), list)
            and len(ex_on["schedule"]) == 1
            and len(gen_on["schedule"]) == 1
            and isinstance(ex_on["schedule"][0], dict)
            and isinstance(gen_on["schedule"][0], dict)
        ):
            ex_cron = str(ex_on["schedule"][0].get("cron") or "").strip()
            gen_cron = str(gen_on["schedule"][0].get("cron") or "").strip()
            if default_cron and ex_cron == default_cron and gen_cron and gen_cron != default_cron:
                ex_on = dict(ex_on)
                ex_on["schedule"] = [{**ex_on["schedule"][0], "cron": gen_cron}]
        if ex_on != gen_on:
            diffs.append("on: trigger/schedule")
        for tk in sorted((set(ex_top) | set(gen_top)) - {"on", "permissions", "env", "jobs"}):
            if _normalize_yaml_obj(ex_top.get(tk)) != _normalize_yaml_obj(gen_top.get(tk)):
                diffs.append(f"top-level {tk}")
        ex_jobs = ex_top.get("jobs") if isinstance(ex_top.get("jobs"), Mapping) else {}
        gen_jobs = gen_top.get("jobs") if isinstance(gen_top.get("jobs"), Mapping) else {}
        for jid_raw in sorted(set(gen_jobs) - set(ex_jobs), key=str):
            diffs.append(f"job '{jid_raw}' (removed)")
        for jid_raw in sorted(set(ex_jobs) & set(gen_jobs), key=str):
            jid = str(jid_raw)
            ej = ex_jobs[jid_raw]
            gj = gen_jobs[jid_raw]
            if not isinstance(ej, Mapping) or not isinstance(gj, Mapping):
                continue
            for jk in sorted((set(ej) | set(gj)) - {"runs-on", "permissions", "env", "steps", "uses"}):
                ev = _normalize_yaml_obj(ej.get(jk))
                gv = _normalize_yaml_obj(gj.get(jk))
                if jk == "if":
                    if _normalize_cond_str(ev) != _normalize_cond_str(gv):
                        diffs.append(f"job '{jid}' if: condition")
                elif jk == "strategy" and builders_explicit and isinstance(ev, dict) and isinstance(gv, dict):
                    ev_c = dict(ev)
                    gv_c = dict(gv)
                    if isinstance(ev_c.get("matrix"), dict) and isinstance(gv_c.get("matrix"), dict) and "lane" in ev_c["matrix"] and "lane" in gv_c["matrix"]:
                        ev_m = {mk: mv for mk, mv in ev_c["matrix"].items() if mk != "lane"}
                        gv_m = {mk: mv for mk, mv in gv_c["matrix"].items() if mk != "lane"}
                        ev_c["matrix"], gv_c["matrix"] = ev_m, gv_m
                    if ev_c != gv_c:
                        diffs.append(f"job '{jid}' {jk}")
                elif ev != gv:
                    diffs.append(f"job '{jid}' {jk}")
            ex_steps_raw = ej.get("steps") if isinstance(ej.get("steps"), list) else []
            gen_steps_raw = gj.get("steps") if isinstance(gj.get("steps"), list) else []
            if ex_steps_raw or gen_steps_raw:
                def _index_steps(steps_list: list[Any]) -> dict[tuple[str, int], Mapping[str, Any]]:
                    indexed: dict[tuple[str, int], Mapping[str, Any]] = {}
                    occ: dict[str, int] = {}
                    for st in steps_list:
                        if not isinstance(st, Mapping):
                            continue
                        raw_id = str(st.get("id") or "").strip()
                        raw_name = str(st.get("name") or "").strip()
                        step_blob = f"{raw_id}\n{raw_name}\n{st.get('uses') or ''}\n{st.get('run') or ''}\n{st.get('env') or ''}"
                        if raw_id == "app-token-check" or any(mk in step_blob for mk in (*APP_TOKEN_MARKERS, APP_TOKEN_ACTION)):
                            continue
                        raw_uses = _normalize_step_uses(str(st.get("uses") or ""))
                        sid = f"id:{raw_id}" if raw_id else (f"name:{raw_name}" if raw_name else (f"uses:{raw_uses}" if raw_uses else "<unnamed>"))
                        o = occ.get(sid, 0)
                        occ[sid] = o + 1
                        indexed[(sid, o)] = st
                    return indexed

                ex_st_map = _index_steps(ex_steps_raw)
                gen_st_map = _index_steps(gen_steps_raw)
                if [k for k in ex_st_map if k in gen_st_map] != [k for k in gen_st_map if k in ex_st_map]:
                    diffs.append(f"job '{jid}' step ordering")
                for (sid, _o) in sorted(set(gen_st_map) - set(ex_st_map)):
                    diffs.append(f"step '{jid}:{sid}' (removed)")
                for (sid, o), est in sorted(ex_st_map.items()):
                    gst = gen_st_map.get((sid, o))
                    if gst is None:
                        diffs.append(f"step '{jid}:{sid}' (unmatched)")
                        continue
                    ex_uses = _normalize_step_uses(str(est.get("uses") or ""))
                    gen_uses = _normalize_step_uses(str(gst.get("uses") or ""))
                    if ex_uses != gen_uses:
                        diffs.append(f"step '{jid}:{sid}' uses")
                    ex_w = (
                        {str(wk): _normalize_yaml_scalar_value(wv) for wk, wv in est["with"].items()}
                        if isinstance(est.get("with"), Mapping)
                        else {}
                    )
                    gen_w = (
                        {str(wk): _normalize_yaml_scalar_value(wv) for wk, wv in gst["with"].items()}
                        if isinstance(gst.get("with"), Mapping)
                        else {}
                    )
                    if ex_w != gen_w:
                        diffs.append(f"step '{jid}:{sid}' with")
                    for stk in sorted((set(est) | set(gst)) - {"id", "uses", "with", "run", "env", "working-directory"}):
                        ev = _normalize_yaml_obj(est.get(stk))
                        gv = _normalize_yaml_obj(gst.get(stk))
                        if stk == "if":
                            if _normalize_cond_str(ev) != _normalize_cond_str(gv):
                                diffs.append(f"step '{jid}:{sid}' if: condition")
                        elif ev != gv:
                            diffs.append(f"step '{jid}:{sid}' {stk}")
        return diffs

    ex_top_s = _extract_top_level_blocks_stdlib(existing)
    gen_top_s = _extract_top_level_blocks_stdlib(rendered)
    ex_on_s = ex_top_s.get("on", "")
    gen_on_s = gen_top_s.get("on", "")
    if builders_explicit:
        ex_on_s = re.sub(r"Lane to run \([^)\n]*\)", "Lane to run (<lanes>)", ex_on_s)
        gen_on_s = re.sub(r"Lane to run \([^)\n]*\)", "Lane to run (<lanes>)", gen_on_s)
    if ex_on_s != gen_on_s:
        m_ex_c = re.findall(r"""(?m)^\s*-\s*cron\s*:\s*(.+)$""", ex_on_s)
        m_gn_c = re.findall(r"""(?m)^\s*-\s*cron\s*:\s*(.+)$""", gen_on_s)
        if len(m_ex_c) == 1 and len(m_gn_c) == 1:
            ex_c = _unquote_yaml_value(m_ex_c[0]).strip()
            gn_c = _unquote_yaml_value(m_gn_c[0]).strip()
            if default_cron and ex_c == default_cron and gn_c and gn_c != default_cron:
                ex_on_s = ex_on_s.replace(m_ex_c[0], m_gn_c[0], 1)
    if ex_on_s != gen_on_s:
        diffs.append("on: trigger/schedule")
    for tk in sorted((set(ex_top_s) | set(gen_top_s)) - {"on", "permissions", "env", "jobs"}):
        ev_t = _unquote_yaml_value(ex_top_s.get(tk, "")).strip() if tk in {"name", "run-name"} else ex_top_s.get(tk)
        gv_t = _unquote_yaml_value(gen_top_s.get(tk, "")).strip() if tk in {"name", "run-name"} else gen_top_s.get(tk)
        if ev_t != gv_t:
            diffs.append(f"top-level {tk}")
    ex_js = _extract_job_struct_stdlib(existing)
    gen_js = _extract_job_struct_stdlib(rendered)
    for jid in sorted(set(gen_js) - set(ex_js)):
        diffs.append(f"job '{jid}' (removed)")
    for jid in sorted(set(ex_js) & set(gen_js)):
        for jk in sorted(set(ex_js[jid]) | set(gen_js[jid])):
            ev = ex_js[jid].get(jk, "")
            gv = gen_js[jid].get(jk, "")
            if jk == "strategy" and builders_explicit:
                ev = re.sub(r"(?m)^\s*lane\s*:.*$", "lane: <lanes>", ev)
                gv = re.sub(r"(?m)^\s*lane\s*:.*$", "lane: <lanes>", gv)
            if ev != gv:
                diffs.append(f"job '{jid}' if: condition" if jk == "if" else f"job '{jid}' {jk}")
    ex_ss, ex_sw = _extract_step_struct_stdlib(existing)
    gen_ss, gen_sw = _extract_step_struct_stdlib(rendered)
    for jid in sorted(set(ex_js) & set(gen_js)):
        ex_j_keys = [(sid, o) for (j, sid, o) in ex_ss if j == jid]
        gen_j_keys = [(sid, o) for (j, sid, o) in gen_ss if j == jid]
        ex_j_set, gen_j_set = set(ex_j_keys), set(gen_j_keys)
        if [k for k in ex_j_keys if k in gen_j_set] != [k for k in gen_j_keys if k in ex_j_set]:
            diffs.append(f"job '{jid}' step ordering")
    for (jid, sid, o), esm in sorted(ex_ss.items()):
        gsm = gen_ss.get((jid, sid, o))
        if gsm is None:
            diffs.append(f"step '{jid}:{sid}' (unmatched)")
            continue
        ex_w = ex_sw.get((jid, sid, o), {})
        gen_w = gen_sw.get((jid, sid, o), {})
        if ex_w != gen_w:
            diffs.append(f"step '{jid}:{sid}' with")
        for stk in sorted(set(esm) | set(gsm)):
            if esm.get(stk, "") != gsm.get(stk, ""):
                diffs.append(f"step '{jid}:{sid}' if: condition" if stk == "if" else f"step '{jid}:{sid}' {stk}")
    for jid, sid, _o in sorted(k for k in gen_ss if k[0] in ex_js and k not in ex_ss):
        diffs.append(f"step '{jid}:{sid}' (removed)")
    return diffs


def _sanitize_lint_error_message(msg: str, workflows: Sequence[tuple[str, str]]) -> str:
    literals: set[str] = set()
    for _, wf_text in workflows:
        for _, raw_val in _iter_token_bindings(wf_text):
            if _sanitize_token_binding_for_report(raw_val) == "[REDACTED_LITERAL]":
                unq = _unquote_yaml_value(raw_val).strip()
                if unq:
                    literals.add(unq)
                if raw_val:
                    literals.add(raw_val)
    out = msg
    for lit in sorted(literals, key=len, reverse=True):
        out = out.replace(lit, "[REDACTED_LITERAL]")

    def _redact_bind(m: re.Match[str]) -> str:
        val = m.group(4).strip()
        if _sanitize_token_binding_for_report(val) == "[REDACTED_LITERAL]":
            prefix = m.group(0)[: m.start(4) - m.start(0)]
            return f"{prefix}[REDACTED_LITERAL]"
        return m.group(0)

    out = ALL_TOKEN_BIND_RE.sub(_redact_bind, out)
    return KNOWN_TOKEN_PREFIX_RE.sub("[REDACTED_LITERAL]", out)


def _base_load_yaml(yaml_mod: Any, text: str) -> Any:
    fast_loader = getattr(yaml_mod, "CBaseLoader", yaml_mod.BaseLoader)
    try:
        return yaml_mod.load(text, Loader=fast_loader)
    except yaml_mod.YAMLError:
        if fast_loader is yaml_mod.BaseLoader:
            raise
        return yaml_mod.load(text, Loader=yaml_mod.BaseLoader)


def _extract_workflow_env_scalars(
    text: str,
    env_key: str,
    *,
    include_expressions: bool = False,
    parsed_wf: Any = _UNSET,
) -> list[str]:
    found: list[str] = []
    if parsed_wf is not _UNSET:
        wf = parsed_wf
        use_yaml = True
    else:
        yaml_mod = _load_yaml_module()
        use_yaml = yaml_mod is not None
        if yaml_mod is not None:
            try:
                wf = _base_load_yaml(yaml_mod, text)
            except yaml_mod.YAMLError:
                wf = None
        else:
            wf = None
    if use_yaml:
        if isinstance(wf, Mapping):
            env_maps: list[Mapping[str, Any]] = []
            if isinstance(wf.get("env"), Mapping):
                env_maps.append(wf["env"])
            if isinstance(wf.get("jobs"), Mapping):
                for job in wf["jobs"].values():
                    if isinstance(job, Mapping):
                        if isinstance(job.get("env"), Mapping):
                            env_maps.append(job["env"])
                        if isinstance(job.get("steps"), list):
                            env_maps.extend(
                                st["env"]
                                for st in job["steps"]
                                if isinstance(st, Mapping) and isinstance(st.get("env"), Mapping)
                            )
            for env_map in env_maps:
                raw = env_map.get(env_key)
                if not isinstance(raw, str):
                    continue
                val = raw.strip()
                if val and (include_expressions or "${{" not in val):
                    found.append(val)
        return found
    for k, val in _iter_workflow_env_entries_stdlib(text):
        if k == env_key and val and (include_expressions or "${{" not in val):
            found.append(val)
    return found


class UpgradeError(RuntimeError):
    """Fail-closed error for invalid config, paths, pin refs, or workflow lint."""

    def __init__(self, msg: str, *, config_valid: bool = False, actionlint: str = "skipped") -> None:
        super().__init__(msg)
        self.config_valid, self.actionlint = config_valid, actionlint


def _validate_pin_ref(raw_ref: str) -> str:
    segments = raw_ref.split("/") if raw_ref else []
    if (
        not raw_ref
        or raw_ref != raw_ref.strip()
        or any(ord(c) < 32 or ord(c) == 127 or c.isspace() or c in "~^:?*[\\" for c in raw_ref)
        or not PIN_REF_RE.fullmatch(raw_ref)
        or raw_ref.startswith("/")
        or raw_ref.endswith("/")
        or raw_ref.endswith(".")
        or ".." in raw_ref
        or "//" in raw_ref
        or "@{" in raw_ref
        or any(not seg or seg.startswith(".") or seg.endswith(".lock") for seg in segments)
        or cm_migration._is_standalone_pin_placeholder(raw_ref)
    ):
        raise UpgradeError(f"invalid --pin ref: {raw_ref!r}")
    return raw_ref


def _validate_managed_path(repo_root: Path, rel_path: str) -> Path:
    path_obj = Path(rel_path)
    if (not rel_path or "\\" in rel_path or any(ord(c) < 32 or ord(c) == 127 for c in rel_path)
            or path_obj.is_absolute() or not path_obj.parts or any(p in {"", ".", ".."} for p in path_obj.parts)):
        raise UpgradeError(f"unsafe managed path: {rel_path!r}")
    cur = repo_root
    for idx_part, part in enumerate(path_obj.parts):
        cur = cur / part
        if cur.is_symlink():
            raise UpgradeError(f"refusing symlink at managed path: {rel_path}")
        if idx_part < len(path_obj.parts) - 1 and cur.exists() and not cur.is_dir():
            raise UpgradeError(f"managed path parent is not a directory: {rel_path}")
    if cur.exists() and cur.is_dir():
        raise UpgradeError(f"managed path is a directory, expected file: {rel_path}")
    try:
        cur.resolve().relative_to(repo_root)
    except ValueError as exc:
        raise UpgradeError(f"managed path escapes repo root: {rel_path}") from exc
    return cur


def _read_utf8(path: Path, rel_path: str) -> str:
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise UpgradeError(f"cannot read UTF-8 file {rel_path}: {exc}", config_valid=True) from exc


def _resolve_config_path(repo_root: Path, config_arg: str | None, *, allow_custom: bool = False) -> tuple[Path, str | None]:
    if config_arg is None:
        root_cfg = _validate_managed_path(repo_root, "code-mower.yml")
        if not root_cfg.is_file():
            raise UpgradeError(
                "missing code-mower.yml; run `code-mower upgrade --pin <tag-or-sha> --pin-only` "
                "for lightweight pin-only repos, or run `code-mower init` first to adopt canonical code-mower.yml workflows"
            )
        return root_cfg, "code-mower.yml"
    cand = Path(config_arg).expanduser()
    if not cand.is_absolute() and ".." not in cand.parts and ((repo_root / cand).exists() or (repo_root / cand).is_symlink()):
        resolved_path = _validate_managed_path(repo_root, cand.as_posix())
    elif (allow_custom and not cand.is_absolute()) or cand.is_symlink() or not cand.is_file():
        raise UpgradeError(f"invalid or missing config path: {config_arg}")
    else:
        resolved_path = cand.resolve()
    if allow_custom:
        if not resolved_path.is_file():
            raise UpgradeError(f"invalid or missing config path: {config_arg}")
        return resolved_path, (resolved_path.resolve().relative_to(repo_root.resolve()).as_posix() if resolved_path.resolve().is_relative_to(repo_root.resolve()) else resolved_path.name)
    root_cfg = _validate_managed_path(repo_root, "code-mower.yml")
    if resolved_path.resolve() != root_cfg.resolve():
        raise UpgradeError("upgrade requires the repository root code-mower.yml so generated workflows stay consistent")
    if not root_cfg.is_file():
        raise UpgradeError(f"invalid or missing config path: {config_arg}")
    return root_cfg, "code-mower.yml"


def _resolve_profile(repo_root: Path, cfg: Mapping[str, Any], profile_arg: str | None) -> str:
    profiles = cfg.get("profiles")
    if not isinstance(profiles, Mapping) or not profiles:
        raise UpgradeError("config defines no profiles")
    if profile_arg is not None:
        if profile_arg not in profiles:
            raise UpgradeError(f"unknown profile {profile_arg!r}", config_valid=True)
        return profile_arg
    if len(profiles) == 1:
        return str(next(iter(profiles)))
    from . import agent_rules as cm_agent_rules
    wf_ok = not (repo_root / ".github").is_symlink() and not (repo_root / ".github" / "workflows").is_symlink()
    std_hits = [(r, _validate_managed_path(repo_root, r)) for r in cm_agent_rules.GATE_WORKFLOW_RELPATHS if wf_ok and not (repo_root / r).is_symlink() and (repo_root / r).is_file()]
    thin_hits = [(r, _validate_managed_path(repo_root, r)) for r in cm_agent_rules.THIN_WORKFLOW_RELPATHS if wf_ok and not (repo_root / r).is_symlink() and (repo_root / r).is_file()]
    try:
        std_gate_hits = [(r, p) for r, p in std_hits if (t := _read_utf8(p, r)) and (cm_agent_rules.detect_thin_gate_caller(t) is not None or "code-mower/gate" in t or "CODE_MOWER_GATE_LANES_JSON" in t)]
        thin_gate_hits = [(r, p) for r, p in thin_hits if cm_agent_rules.detect_thin_gate_caller(_read_utf8(p, r)) is not None]
    except ValueError as exc:
        raise UpgradeError(str(exc), config_valid=True) from exc
    if (std_gate_hits and thin_gate_hits) or len(std_gate_hits) > 1 or len(thin_gate_hits) > 1:
        raise UpgradeError("conflicting Code Mower gate workflows exist (.yml/.yaml); remove duplicates so only one workflow publishes code-mower/gate", config_valid=True)
    gate_rel, gate_path = std_gate_hits[0] if std_gate_hits else (thin_gate_hits[0] if thin_gate_hits else (std_hits[0] if std_hits else (None, None)))
    if gate_path is not None and gate_path.is_file():
        gate_text = _read_utf8(gate_path, gate_rel)
        try:
            from . import agent_rules as cm_agent_rules

            detected_thin = cm_agent_rules.detect_thin_gate_caller(gate_text)
        except ValueError as exc:
            raise UpgradeError(str(exc), config_valid=True) from exc
        if isinstance(detected_thin, Mapping):
            if detected_thin.get("invalid_lane_profile"):
                raise UpgradeError(
                    "existing reusable gate workflow has an invalid with.lane_profile; reconcile manually or pass --profile <name>",
                    config_valid=True,
                )
            thin_profile = str(detected_thin.get("lane_profile") or "").strip()
            if thin_profile:
                if thin_profile not in profiles:
                    raise UpgradeError(
                        f"existing reusable gate workflow references unknown profile {thin_profile!r} "
                        f"(configured: {', '.join(sorted(map(str, profiles)))}); reconcile manually or pass --profile <name>",
                        config_valid=True,
                    )
                return thin_profile
        if (m := re.search(r"(?m)^\s*CODE_MOWER_PROFILE:\s*['\"]?([A-Za-z0-9_.-]+)['\"]?\s*$", gate_text)) and m.group(1) in profiles:
            return m.group(1)
        _, parsed = _extract_workflow_env_json(gate_text, "CODE_MOWER_GATE_LANES_JSON")
        if isinstance(parsed, list):
            gate_ids = {str(item["id"]) for item in parsed if isinstance(item, Mapping) and item.get("id")}
            lanes_cfg = cfg.get("lanes") if isinstance(cfg.get("lanes"), Mapping) else {}
            matches = [
                str(name) for name, p in profiles.items()
                if isinstance(p, Mapping) and {str(lid) for lid in (p.get("lanes") or ()) if isinstance(lanes_cfg.get(lid), Mapping) and lanes_cfg[lid].get("merge_authority")} == gate_ids
            ]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise UpgradeError(f"ambiguous active profile ({', '.join(sorted(matches))}); pass --profile <name>", config_valid=True)
    raise UpgradeError(f"cannot infer active profile ({', '.join(sorted(map(str, profiles)))}); pass --profile <name>", config_valid=True)


def _detect_builders(repo_root: Path, cfg: Mapping[str, Any], builders_arg: str | None, init_mod: Any, *, config_label: str = "code-mower.yml", pin_only: bool = False, fallback_builders: tuple[str, ...] = ()) -> tuple[str, ...]:
    owner = cfg.get("owner_surface")
    configured_builders: tuple[str, ...] | None = None
    if isinstance(owner, Mapping) and "lane_runner_builders" in owner:
        if not isinstance(owner["lane_runner_builders"], list):
            raise UpgradeError("owner_surface.lane_runner_builders must be a list", config_valid=True)
        configured_lanes: list[str] = []
        for raw_item in owner["lane_runner_builders"]:
            if not isinstance(raw_item, str):
                raise UpgradeError(
                    f"invalid owner_surface.lane_runner_builders entry in {config_label}; builder names must be strings matching [a-z0-9][a-z0-9_-]*",
                    config_valid=True,
                )
            item_s = raw_item.strip()
            if not item_s:
                continue
            try:
                configured_lanes.append(init_mod._canonical_builder_lane(item_s))
            except cm_config.ConfigError as exc:
                raise UpgradeError(
                    f"invalid owner_surface.lane_runner_builders entry in {config_label}; builder names must match [a-z0-9][a-z0-9_-]*",
                    config_valid=True,
                ) from exc
        configured_builders = tuple(dict.fromkeys(configured_lanes))
    if builders_arg is not None:
        try:
            requested = tuple(init_mod._parse_builder_lanes(builders_arg))
        except cm_config.ConfigError as exc:
            raise UpgradeError(
                "invalid --builders value; builder names must match [a-z0-9][a-z0-9_-]*",
                config_valid=True,
            ) from exc
        if configured_builders is not None and set(requested) != set(configured_builders):
            raise UpgradeError(
                f"--builders ({', '.join(requested)}) conflicts with owner_surface.lane_runner_builders "
                f"({', '.join(configured_builders) or 'none'}) in {config_label}; update {config_label} first",
                config_valid=True,
            )
        return configured_builders if configured_builders is not None else requested
    if configured_builders is not None:
        return configured_builders

    detected: list[str] = []

    def _add_lane(raw: str) -> None:
        try:
            detected.append(init_mod._canonical_builder_lane(raw))
        except cm_config.ConfigError:
            return

    def _existing_file(rel: str) -> Path | None:
        try:
            cand = _validate_managed_path(repo_root, rel)
        except UpgradeError:
            if pin_only and _is_github_workflow_path(rel):
                return None
            raise
        return cand if cand.is_file() else None

    dispatch_candidates = [
        rel
        for rel in (".github/workflows/dispatch-lanes.yml", ".github/workflows/dispatch-lanes.yaml")
        if _existing_file(rel) is not None
    ]
    def _has_cm_wf_markers(rel: str) -> bool:
        try:
            txt = _read_utf8(_validate_managed_path(repo_root, rel), rel)
        except UpgradeError:
            return False
        wf = None
        if (yaml_mod := _load_yaml_module()) is not None:
            try:
                wf = _safe_load_yaml(yaml_mod, txt)
            except (yaml_mod.YAMLError, ValueError, RecursionError):
                wf = None
        chunks = [*(map(str, wf["env"]) if isinstance(wf.get("env"), Mapping) else ()), *(p for j in (wf["jobs"].values() if isinstance(wf.get("jobs"), Mapping) else ()) if isinstance(j, Mapping) for p in (str(j.get("uses") or ""), *(map(str, j["env"]) if isinstance(j.get("env"), Mapping) else ()), *(q for st in (j["steps"] if isinstance(j.get("steps"), list) else ()) if isinstance(st, Mapping) for q in (str(st.get("uses") or ""), *(map(str, st["env"]) if isinstance(st.get("env"), Mapping) else ()), *(_split_pin_comment(ln)[0] for ln in (st["run"].splitlines() if isinstance(st.get("run"), str) else ()))))))] if isinstance(wf, Mapping) else [_split_yaml_comment(ln)[0] for ln in txt.splitlines()]
        joined = "\n".join(chunks)
        return any(m in joined for m in ("CODE_MOWER_BUILDER_LANES_JSON", "tools/lanes/run_mac_lane.sh", "owner_surface.lane_runner", "code_mower.lane_runner")) or ("lane_configs/" in joined and any(cm in joined for cm in ("code_mower", "code-mower", "CODE_MOWER_")))
    def _read_dispatch_lanes(rel: str) -> tuple[bool, Any]:
        txt = _read_utf8(_validate_managed_path(repo_root, rel), rel)
        if pin_only and not any("CODE_MOWER_BUILDER_LANES_JSON" in _split_yaml_comment(ln)[0] for ln in txt.splitlines()):
            return False, None
        try:
            return _extract_workflow_env_json(txt, "CODE_MOWER_BUILDER_LANES_JSON")
        except (ValueError, RecursionError) as exc:
            raise UpgradeError(f"invalid CODE_MOWER_BUILDER_LANES_JSON or YAML in {rel}; pass --builders <lanes>", config_valid=True) from exc
    unrelated_dispatch, parsed_dispatch = set(), {}
    if pin_only:
        for rel in dispatch_candidates:
            try:
                fl, val = _read_dispatch_lanes(rel)
            except UpgradeError as exc:
                if "CODE_MOWER_BUILDER_LANES_JSON" in str(exc):
                    raise
                fl, val = False, None
            if fl:
                parsed_dispatch[rel] = val
            else:
                unrelated_dispatch.add(rel)
        dispatch_candidates = list(parsed_dispatch)
    if len(dispatch_candidates) > 1:
        raise UpgradeError(
            "conflicting .github/workflows/dispatch-lanes.yml and .github/workflows/dispatch-lanes.yaml; reconcile manually",
            config_valid=True,
        )
    if dispatch_candidates:
        dispatch_rel = dispatch_candidates[0]
        found_lanes, parsed = (True, parsed_dispatch[dispatch_rel]) if dispatch_rel in parsed_dispatch else _read_dispatch_lanes(dispatch_rel)
        if found_lanes:
            if not isinstance(parsed, list):
                raise UpgradeError(f"invalid CODE_MOWER_BUILDER_LANES_JSON in {dispatch_rel}; pass --builders <lanes>", config_valid=True)
            for item in parsed:
                if not isinstance(item, Mapping) or not isinstance(item.get("lane"), str) or not item["lane"].strip():
                    raise UpgradeError(f"malformed builder lane entry in {dispatch_rel}; pass --builders <lanes>", config_valid=True)
                try:
                    detected.append(init_mod._canonical_builder_lane(item["lane"]))
                except cm_config.ConfigError as exc:
                    raise UpgradeError(
                        f"invalid builder lane in CODE_MOWER_BUILDER_LANES_JSON in {dispatch_rel}; builder names must match [a-z0-9][a-z0-9_-]*; pass --builders <lanes>",
                        config_valid=True,
                    ) from exc
            return tuple(dict.fromkeys(detected))

    known_lanes = set(getattr(init_mod, "BUILDER_DEFAULT_DOC_SLUGS", ("claude", "codex", "cursor", "devin"))) | set(
        getattr(init_mod, "BUILDER_ALIAS_TO_LANE", ())
    )
    docs_dir, lanes_dir = repo_root / "docs", repo_root / "docs" / "lanes"
    if not docs_dir.is_symlink() and not lanes_dir.is_symlink() and lanes_dir.is_dir():
        readme_lanes: list[str] = []
        readme_path = lanes_dir / "README.md"
        if not readme_path.is_symlink() and readme_path.is_file():
            readme_text = _read_utf8(readme_path, "docs/lanes/README.md")
            readme_lanes.extend(_parse_lane_readme_builders(readme_text, init_mod))
        doc_lanes: list[str] = []
        for md in sorted(lanes_dir.glob("*.md")):
            if md.is_symlink() or not md.is_file() or md.name.lower() == "readme.md":
                continue
            if md.stem.lower() in known_lanes:
                try:
                    doc_lanes.append(init_mod._canonical_builder_lane(md.stem))
                except cm_config.ConfigError:
                    pass
        if readme_lanes:
            readme_set = set(readme_lanes)
            if extra_docs := sorted(set(doc_lanes) - readme_set):
                raise UpgradeError(
                    f"conflicting builder lane evidence: docs/lanes/README.md declares ({', '.join(dict.fromkeys(readme_lanes))}) "
                    f"but docs/lanes/ also contains undeclared lane doc(s) ({', '.join(extra_docs)}); pass --builders <lanes>",
                    config_valid=True,
                )
            detected.extend(readme_lanes)
        else:
            detected.extend(doc_lanes)

    builder_infra_paths = sorted({
        *cm_migration.SETUP_DRIFT_BUILDER_PATHS,
        *(
            p[:-4] + ".yaml"
            for p in cm_migration.SETUP_DRIFT_BUILDER_PATHS
            if _is_github_workflow_path(p) and p.endswith(".yml")
        ),
    })
    repo_only = [{"path": p, "classification": "repo-only"} for p in builder_infra_paths if p not in unrelated_dispatch and _existing_file(p) is not None and not (pin_only and _is_github_workflow_path(p) and not _has_cm_wf_markers(p))]
    hint = cm_migration._setup_drift_builder_hint(files=repo_only, builders_supplied=False)
    for x in hint.get("suggested_builders") or ():
        _add_lane(str(x))
    if not detected and not fallback_builders and (repo_only or hint.get("status") == "warn"):
        found_paths = ", ".join(item["path"] for item in repo_only) or "builder infrastructure"
        raise UpgradeError(
            f"detected builder infrastructure ({found_paths}) but could not infer enabled builder lanes; pass --builders <lanes>",
            config_valid=True,
        )
    return tuple(dict.fromkeys(detected)) or fallback_builders


def _validate_standalone_repo_url(raw_url: str) -> str:
    if (
        not raw_url
        or len(raw_url) > 256
        or raw_url != raw_url.strip()
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in raw_url)
        or ".." in raw_url
        or not (
            HTTPS_REPO_URL_RE.fullmatch(raw_url)
            or SSH_REPO_URL_RE.fullmatch(raw_url)
            or SCP_REPO_URL_RE.fullmatch(raw_url)
        )
    ):
        raise UpgradeError("unsupported or malformed standalone repository URL in pin file", config_valid=True)
    path_part = raw_url.split("://", 1)[1].split("/", 1)[1] if "://" in raw_url else raw_url.split(":", 1)[1]
    if any(seg in {"", ".", ".."} for seg in path_part.split("/")):
        raise UpgradeError("unsupported or malformed standalone repository URL in pin file", config_valid=True)
    return raw_url


def _parse_env_value(raw_val: str, key: str) -> str:
    stripped = raw_val.strip()
    if stripped and raw_val[:1].isspace() and not stripped.startswith("#"):
        raise UpgradeError(
            f"unsupported compound or shell-special {key} assignment in {cm_migration.STANDALONE_PIN_RELATIVE_PATH}; review manually",
            config_valid=True,
        )
    if stripped.startswith('"'):
        m = re.fullmatch(r'"([^"]*)"(?:\s+#.*)?', stripped)
        if not m:
            raise UpgradeError(f"malformed or compound {key} assignment in {cm_migration.STANDALONE_PIN_RELATIVE_PATH}", config_valid=True)
        return m.group(1)
    if stripped.startswith("'"):
        m = re.fullmatch(r"'([^']*)'(?:\s+#.*)?", stripped)
        if not m:
            raise UpgradeError(f"malformed or compound {key} assignment in {cm_migration.STANDALONE_PIN_RELATIVE_PATH}", config_valid=True)
        return m.group(1)
    unquoted = re.sub(r"(?:^|\s+)#.*$", "", stripped).strip()
    if any(ch.isspace() or ch in UNQUOTED_PIN_METACHARS for ch in unquoted):
        raise UpgradeError(
            f"unsupported compound or shell-special {key} assignment in {cm_migration.STANDALONE_PIN_RELATIVE_PATH}; review manually",
            config_valid=True,
        )
    return unquoted


def _parse_pin_assignment_key(raw_key: str) -> str:
    k = raw_key.strip()
    if m := EXPORT_KEY_PREFIX_RE.fullmatch(k):
        return m.group(1)
    return k


def _parse_exported_pin_keys(pin_text: str) -> set[str]:
    exported: set[str] = set()
    for line in pin_text.splitlines():
        stripped = re.sub(r"\s+#.*$", "", line.strip()).strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, _ = stripped.partition("=")
        if sep:
            if m := EXPORT_KEY_PREFIX_RE.fullmatch(key.strip()):
                exported.add(m.group(1))
        elif stripped.startswith(("export ", "export\t")):
            for tok in stripped.split()[1:]:
                if PIN_ENV_KEY_RE.fullmatch(tok):
                    exported.add(tok)
    return exported


def _extract_workflow_shell_refs(text: str, *, include_expressions: bool = False) -> list[str]:
    found: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, raw_val = stripped.partition("=")
        if not sep or _parse_pin_assignment_key(key) != STANDALONE_REF_KEY:
            continue
        try:
            parts = shlex.split(raw_val, comments=True, posix=True)
        except ValueError:
            continue
        if not parts or not parts[0]:
            continue
        if "${{" in parts[0]:
            if include_expressions:
                found.append(parts[0])
            continue
        if "$" not in parts[0]:
            found.append(parts[0])
    return found


def _parse_standalone_repo_url(pin_text: str) -> str | None:
    found: str | None = None
    for line in pin_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, raw_val = stripped.partition("=")
        if not sep or _parse_pin_assignment_key(key) != STANDALONE_REPO_URL_KEY:
            continue
        val = _parse_env_value(raw_val, STANDALONE_REPO_URL_KEY)
        if not val or val == STANDALONE_REPO_URL_PLACEHOLDER:
            continue
        validated = _validate_standalone_repo_url(val)
        if found is not None and found != validated:
            raise UpgradeError(f"conflicting {STANDALONE_REPO_URL_KEY} entries in {cm_migration.STANDALONE_PIN_RELATIVE_PATH}", config_valid=True)
        found = validated
    return found


def _parse_standalone_extra_settings(pin_text: str) -> list[tuple[str, str]]:
    extras: dict[str, str] = {}
    for line in pin_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, raw_val = stripped.partition("=")
        if not sep:
            no_comment = re.sub(r"\s+#.*$", "", stripped).strip()
            if no_comment.startswith(("export ", "export\t")):
                toks = no_comment.split()[1:]
                if toks and all(PIN_ENV_KEY_RE.fullmatch(tok) for tok in toks):
                    continue
            raise UpgradeError(
                f"unsupported shell statement in {cm_migration.STANDALONE_PIN_RELATIVE_PATH}; review manually",
                config_valid=True,
            )
        k = _parse_pin_assignment_key(key)
        if not PIN_ENV_KEY_RE.fullmatch(k):
            raise UpgradeError(
                f"unsupported shell assignment in {cm_migration.STANDALONE_PIN_RELATIVE_PATH}; review manually",
                config_valid=True,
            )
        if k in {STANDALONE_REPO_URL_KEY, STANDALONE_REF_KEY}:
            continue
        val = _parse_env_value(raw_val, k)
        if any(ord(c) < 32 or ord(c) == 127 or c in STANDALONE_UNSAFE_VAL_CHARS for c in val):
            raise UpgradeError(f"unsupported or invalid {k} value in {cm_migration.STANDALONE_PIN_RELATIVE_PATH}", config_valid=True)
        if k in extras and extras[k] != val:
            raise UpgradeError(f"conflicting {k} entries in {cm_migration.STANDALONE_PIN_RELATIVE_PATH}", config_valid=True)
        extras[k] = val
    return list(extras.items())


def _parse_standalone_pin_ref_strict(pin_text: str) -> str | None:
    found: str | None = None
    for line in pin_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, raw_val = stripped.partition("=")
        if not sep or _parse_pin_assignment_key(key) != STANDALONE_REF_KEY:
            continue
        val = _parse_env_value(raw_val, STANDALONE_REF_KEY)
        if not val or cm_migration._is_standalone_pin_placeholder(val):
            continue
        validated = _validate_pin_ref(val)
        if found is not None and found != validated:
            raise UpgradeError(f"conflicting {STANDALONE_REF_KEY} entries in {cm_migration.STANDALONE_PIN_RELATIVE_PATH}", config_valid=True)
        found = validated
    return found


def _detect_standalone_pin(
    repo_root: Path,
    pin_arg: str | None,
    *,
    managed_workflows: Sequence[str] | set[str] | frozenset[str] = (),
) -> tuple[str | None, str | None, list[tuple[str, str]], bool]:
    target_pin_ref = _validate_pin_ref(pin_arg) if pin_arg is not None else None
    managed_wf_set = set(managed_workflows)
    existing_url, existing_ref, extra_settings = None, None, []
    pin_rel = cm_migration.STANDALONE_PIN_RELATIVE_PATH
    pin_path = _validate_managed_path(repo_root, pin_rel)
    pin_exists = pin_path.is_file()
    if pin_exists:
        pin_text = _read_utf8(pin_path, pin_rel)
        existing_url = _parse_standalone_repo_url(pin_text)
        extra_settings = _parse_standalone_extra_settings(pin_text)
        existing_ref = _parse_standalone_pin_ref_strict(pin_text)
    existing_src = dict(extra_settings).get("CODE_MOWER_STANDALONE_SOURCE_DIR")
    has_extra = bool(existing_url or extra_settings)
    recovered_url: str | None = None
    recovered_ref: str | None = None
    recovered_src: str | None = None
    src_wfs: set[str] = set()
    wf_dir = repo_root / ".github" / "workflows"
    if not (repo_root / ".github").is_symlink() and not wf_dir.is_symlink() and wf_dir.is_dir():
        yaml_mod = _load_yaml_module()
        for wf in sorted(p for p in wf_dir.iterdir() if p.suffix in {".yml", ".yaml"}):
            if wf.is_symlink() or not wf.is_file():
                continue
            wf_text = _read_utf8(wf, wf.name)
            parsed_wf: Any = _UNSET
            if yaml_mod is not None:
                try:
                    parsed_wf = _base_load_yaml(yaml_mod, wf_text)
                except yaml_mod.YAMLError:
                    parsed_wf = None
            is_managed = wf.name in managed_wf_set
            for cand_url in _extract_workflow_env_scalars(wf_text, STANDALONE_REPO_URL_KEY, include_expressions=True, parsed_wf=parsed_wf):
                if "${{" in cand_url:
                    if is_managed:
                        raise UpgradeError(
                            f"cannot preserve expression-based {STANDALONE_REPO_URL_KEY} in managed workflow {wf.name}; reconcile manually",
                            config_valid=True,
                        )
                    continue
                if cand_url != STANDALONE_REPO_URL_PLACEHOLDER and not cm_migration._is_standalone_pin_placeholder(cand_url):
                    validated_url = _validate_standalone_repo_url(cand_url)
                    if existing_url is not None and validated_url != existing_url:
                        raise UpgradeError(
                            f"conflicting {STANDALONE_REPO_URL_KEY} between {wf.name} and {pin_rel}; reconcile manually",
                            config_valid=True,
                        )
                    if recovered_url is not None and recovered_url != validated_url:
                        raise UpgradeError(
                            f"conflicting {STANDALONE_REPO_URL_KEY} values across workflows; set it explicitly in {pin_rel}",
                            config_valid=True,
                        )
                    recovered_url = validated_url
            for src_dir in _extract_workflow_env_scalars(wf_text, "CODE_MOWER_STANDALONE_SOURCE_DIR", include_expressions=True, parsed_wf=parsed_wf):
                if "${{" in src_dir:
                    if is_managed:
                        raise UpgradeError(
                            f"cannot preserve expression-based CODE_MOWER_STANDALONE_SOURCE_DIR in managed workflow {wf.name}; reconcile manually",
                            config_valid=True,
                        )
                    continue
                if not cm_migration._is_standalone_pin_placeholder(src_dir):
                    if any(ord(c) < 32 or ord(c) == 127 or c in STANDALONE_UNSAFE_VAL_CHARS for c in src_dir):
                        raise UpgradeError(f"unsupported or invalid CODE_MOWER_STANDALONE_SOURCE_DIR value in {wf.name}", config_valid=True)
                    src_wfs.add(wf.name)
                    if existing_src is not None and src_dir != existing_src:
                        raise UpgradeError(
                            f"conflicting CODE_MOWER_STANDALONE_SOURCE_DIR between {wf.name} and {pin_rel}; reconcile manually",
                            config_valid=True,
                        )
                    if recovered_src is not None and recovered_src != src_dir:
                        raise UpgradeError(
                            "conflicting CODE_MOWER_STANDALONE_SOURCE_DIR values across workflows; set it explicitly in tools/code_mower_standalone_pin.env",
                            config_valid=True,
                        )
                    recovered_src = src_dir
            cand_refs = [
                *_extract_workflow_env_scalars(wf_text, STANDALONE_REF_KEY, include_expressions=True, parsed_wf=parsed_wf),
                *_extract_workflow_shell_refs(wf_text, include_expressions=True),
            ]
            for cand_ref in cand_refs:
                if "${{" in cand_ref:
                    if is_managed:
                        raise UpgradeError(
                            f"cannot preserve expression-based {STANDALONE_REF_KEY} in managed workflow {wf.name}; reconcile manually",
                            config_valid=True,
                        )
                    continue
                if not cm_migration._is_standalone_pin_placeholder(cand_ref):
                    validated_ref = _validate_pin_ref(cand_ref)
                    if target_pin_ref is None and existing_ref is not None and validated_ref != existing_ref:
                        raise UpgradeError(
                            f"conflicting {STANDALONE_REF_KEY} between {wf.name} ({validated_ref!r}) and {pin_rel} ({existing_ref!r}); reconcile manually",
                            config_valid=True,
                        )
                    if target_pin_ref is not None and not is_managed and validated_ref != target_pin_ref:
                        raise UpgradeError(
                            f"unmanaged workflow {wf.name} defines conflicting {STANDALONE_REF_KEY} ({validated_ref!r} vs --pin {target_pin_ref!r}); reconcile manually",
                            config_valid=True,
                        )
                    if target_pin_ref is None and recovered_ref is not None and recovered_ref != validated_ref:
                        raise UpgradeError(
                            f"conflicting {STANDALONE_REF_KEY} values across workflows ({recovered_ref!r} vs {validated_ref!r}); pass --pin <ref>",
                            config_valid=True,
                        )
                    recovered_ref = validated_ref
        if existing_url is None and recovered_url is not None:
            existing_url = recovered_url
            has_extra = True
        if recovered_src is not None and existing_src is None:
            raise UpgradeError(
                f"workflow-local CODE_MOWER_STANDALONE_SOURCE_DIR in {', '.join(sorted(src_wfs))} cannot be promoted to repo-wide {pin_rel}; move it into {pin_rel} or remove the workflow override",
                config_valid=True,
            )
    if target_pin_ref is not None:
        return target_pin_ref, existing_url, extra_settings, has_extra
    if existing_ref:
        return existing_ref, existing_url, extra_settings, True
    if recovered_ref is not None:
        return recovered_ref, existing_url, extra_settings, True
    return None, existing_url, extra_settings, has_extra


def _capture_yaml_block(lines: Sequence[str], start: int, ind: int) -> tuple[int, int]:
    idx = start + 1
    while idx < len(lines):
        stripped = lines[idx].strip()
        if not stripped or stripped.startswith("#") or (len(lines[idx]) - len(lines[idx].lstrip(" "))) > ind:
            idx += 1
            continue
        break
    end = idx
    while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].strip().startswith("#")):
        end -= 1
    return end, idx


def _parse_job_steps(
    lines: Sequence[str],
) -> tuple[dict[str, list[tuple[int, int, int, int]]], dict[str, tuple[int, int]], set[str], int, bool]:
    """Parse jobs under `jobs:` into per-job step spans, job bounds, ambiguous job IDs, `jobs:` count, and unparsed flag."""
    job_steps: dict[str, list[tuple[int, int, int, int]]] = {}
    job_bounds: dict[str, tuple[int, int]] = {}
    ambiguous: set[str] = set()
    seen_steps: set[str] = set()
    unparsed_job = False
    idx, jobs_count = 0, 0
    in_jobs, jobs_ind, job_key_ind = False, -1, -1
    cur_job: str | None = None
    cur_job_start, job_child_ind = -1, -1
    in_steps, steps_ind = False, -1

    def _close_job(end_idx: int) -> None:
        nonlocal cur_job, cur_job_start, job_child_ind, in_steps, steps_ind
        if cur_job is not None and cur_job not in job_bounds:
            job_bounds[cur_job] = (cur_job_start, end_idx)
        cur_job, cur_job_start, job_child_ind, in_steps, steps_ind = None, -1, -1, False, -1

    while idx < len(lines):
        ln = lines[idx]
        stripped = ln.strip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue
        cur_ind = len(ln) - len(ln.lstrip(" "))
        if not in_jobs:
            if cur_ind == 0 and JOBS_KEY_RE.match(stripped):
                in_jobs, jobs_ind, job_key_ind = True, 0, -1
                jobs_count += 1
            idx += 1
            continue
        if cur_ind <= jobs_ind:
            _close_job(idx)
            in_jobs = False
            if cur_ind == 0 and JOBS_KEY_RE.match(stripped):
                in_jobs, jobs_ind, job_key_ind = True, 0, -1
                jobs_count += 1
            idx += 1
            continue
        if in_steps and (cur_ind < steps_ind or (cur_ind == steps_ind and not re.match(r"^-\s+", stripped))):
            in_steps = False
        if job_key_ind < 0:
            job_key_ind = cur_ind
        if cur_ind == job_key_ind:
            _close_job(idx)
            if m := JOB_KEY_RE.match(ln):
                job_id = m.group(2) or m.group(3) or m.group(4)
                if job_id in job_steps:
                    ambiguous.add(job_id)
                else:
                    job_steps[job_id] = []
                cur_job, cur_job_start = job_id, idx
            else:
                unparsed_job = True
            idx += 1
            continue
        if cur_job is None or cur_ind < job_key_ind:
            idx += 1
            continue
        if job_child_ind < 0:
            job_child_ind = cur_ind
        if cur_ind == job_child_ind and STEPS_KEY_RE.match(stripped):
            if cur_job in seen_steps:
                ambiguous.add(cur_job)
            seen_steps.add(cur_job)
            in_steps, steps_ind, idx = True, cur_ind, idx + 1
            continue
        if in_steps and (m := re.match(r"^(\s+)-\s+", ln)):
            ind, start = len(m.group(1)), idx
            end, idx = _capture_yaml_block(lines, start, ind)
            job_steps[cur_job].append((steps_ind, ind, start, end))
            continue
        idx += 1

    _close_job(len(lines))
    return job_steps, job_bounds, ambiguous, jobs_count, unparsed_job


def _with_span(lines: Sequence[str]) -> tuple[int, int, int]:
    w_idx, w_ind = -1, 0
    for idx, ln in enumerate(lines):
        if not (s := ln.strip()) or s.startswith("#"):
            continue
        ind = len(ln) - len(ln.lstrip(" "))
        if w_idx < 0:
            if s == "with:":
                w_idx, w_ind = idx, ind
        elif ind <= w_ind:
            return w_idx, idx, w_ind
    return (w_idx, len(lines), w_ind) if w_idx >= 0 else (-1, -1, 0)


def _reindent(lines: Sequence[str], delta: int) -> list[str]:
    return ["" if not ln.strip() else ((" " * delta) + ln if delta >= 0 else ln[min(-delta, len(ln) - len(ln.lstrip(" "))) :]) for ln in lines]


def _step_id(lines: Sequence[str]) -> str:
    m = re.search(r"^\s*(?:-\s+)?id:\s*([A-Za-z0-9_-]+)\s*$", "\n".join(lines), re.M)
    return m.group(1) if m else ""


def _step_name(lines: Sequence[str]) -> str:
    m = re.search(r"""^\s*(?:-\s+)?name:\s*(?:'([^']*)'|"([^"]*)"|([^#\n]+?))\s*(?:#.*)?$""", "\n".join(lines), re.M)
    if not m:
        return ""
    if m.group(1) is not None:
        return m.group(1)
    if m.group(2) is not None:
        return m.group(2)
    return m.group(3).strip()


def _step_uses(lines: Sequence[str]) -> str:
    m = re.search(r"""^\s*(?:-\s+)?uses:\s*(?:'([^']*)'|"([^"]*)"|([^#\n]+?))\s*(?:#.*)?$""", "\n".join(lines), re.M)
    if not m:
        return ""
    if m.group(1) is not None:
        return m.group(1)
    if m.group(2) is not None:
        return m.group(2)
    return m.group(3).strip()


def _extract_step_with_tokens(text: str) -> list[tuple[str, str, str]]:
    yaml_mod = _load_yaml_module()
    out: list[tuple[str, str, str]] = []
    if yaml_mod is not None:
        try:
            wf = _safe_load_yaml(yaml_mod, text)
        except yaml_mod.YAMLError:
            wf = None
        if isinstance(wf, Mapping) and isinstance(wf.get("jobs"), Mapping):
            for jid, job in wf["jobs"].items():
                if not isinstance(job, Mapping) or not isinstance(job.get("steps"), list):
                    continue
                for st in job["steps"]:
                    if not isinstance(st, Mapping) or not isinstance(st.get("with"), Mapping):
                        continue
                    for k, v in st["with"].items():
                        if str(k) == "token":
                            ident = str(st.get("id") or st.get("name") or st.get("uses") or "")
                            out.append((str(jid), ident, "" if v is None else str(v).strip()))
            return out
    lines = text.splitlines()
    jobs, _, _, _, _ = _parse_job_steps(lines)
    for jid, spans in jobs.items():
        for _, _, s, e in spans:
            blk = lines[s:e]
            blk_text = "\n".join(blk)
            ident = _step_id(blk) or _step_name(blk) or _step_uses(blk)
            if STEP_FLOW_WITH_TOKEN_RE.search(blk_text):
                out.append((jid, ident, "<flow>"))
                continue
            w_s, w_e, _ = _with_span(blk)
            if w_s < 0:
                continue
            for ln in blk[w_s + 1 : w_e]:
                stripped = ln.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if m := STEP_WITH_TOKEN_KEY_RE.match(ln):
                    out.append((jid, ident, _unquote_yaml_value(m.group(1)).strip()))
    return out


def _check_workflow_with_tokens(existing: str, merged: str, rel_path: str) -> None:
    ex_tokens = _extract_step_with_tokens(existing)
    if not ex_tokens:
        return
    gen_tokens = _extract_step_with_tokens(merged)
    used: set[int] = set()
    for ex_job, ex_ident, ex_val in ex_tokens:
        matched: int | None = None
        if ex_val != "<flow>":
            for idx, (g_job, g_ident, g_val) in enumerate(gen_tokens):
                if idx in used:
                    continue
                if g_job == ex_job and g_val == ex_val and (not ex_ident or g_ident == ex_ident):
                    matched = idx
                    break
        if matched is None:
            raise UpgradeError(
                f"cannot cleanly preserve custom step with.token input(s) in {rel_path}; reconcile manually",
                config_valid=True,
            )
        used.add(matched)


def _iter_token_bindings(text: str) -> list[tuple[str, str]]:
    return [
        (m.group(2) or m.group(3), m.group(4).strip())
        for m in ALL_TOKEN_BIND_RE.finditer(text)
    ]


def _has_flow_token_binding(text: str) -> bool:
    yaml_mod = _load_yaml_module()
    if yaml_mod is not None:
        try:
            root = yaml_mod.compose(text, Loader=yaml_mod.SafeLoader)
        except yaml_mod.YAMLError:
            root = None
        else:
            if root is None:
                return False
            stack, seen = [root], set()
            while stack:
                node = stack.pop()
                nid = id(node)
                if nid in seen:
                    continue
                seen.add(nid)
                if isinstance(node, yaml_mod.MappingNode):
                    for k_node, v_node in node.value:
                        if node.flow_style and isinstance(k_node, yaml_mod.ScalarNode) and k_node.value in TRACKED_TOKEN_VARS:
                            return True
                        stack.append(k_node)
                        stack.append(v_node)
                elif isinstance(node, yaml_mod.SequenceNode):
                    stack.extend(node.value)
            return False
    cleaned_lines: list[str] = []
    for ln in text.splitlines():
        cleaned = _strip_yaml_comment(ln)
        cleaned = re.sub(r"\$\{\{[^}]*\}\}", "", cleaned)
        while True:
            nxt = re.sub(r"\$\{[^{}]*\}", "", cleaned)
            if nxt == cleaned:
                break
            cleaned = nxt
        cleaned_lines.append(cleaned)
    joined = "\n".join(cleaned_lines)
    for m in re.finditer(r"\{[^{}]*\}", joined):
        if re.search(
            r"""(?:^|[{,\s])(?:["']?(?:GH_TOKEN|GITHUB_TOKEN|CODE_MOWER_GATE_AUTOMERGE_TOKEN|DISPATCH_TOKEN)["']?)\s*:(?:\s|$)""",
            m.group(0),
        ):
            return True
    return False


def _collect_yaml_token_bindings(
    text: str,
) -> tuple[dict[str, str], dict[str, dict[str, str]], dict[str, list[tuple[str, str, dict[str, str]]]]] | None:
    """Return parsed (workflow_env, job_envs, job_step_envs) for tracked token vars via PyYAML, or None if unavailable."""
    yaml_mod = _load_yaml_module()
    if yaml_mod is None:
        return None
    try:
        wf = _safe_load_yaml(yaml_mod, text)
    except yaml_mod.YAMLError:
        return None
    if not isinstance(wf, Mapping):
        return None
    wf_env: dict[str, str] = {}
    if isinstance(wf.get("env"), Mapping):
        for k, v in wf["env"].items():
            if str(k) in TRACKED_TOKEN_VARS:
                wf_env[str(k)] = "" if v is None else str(v).strip()
    job_envs: dict[str, dict[str, str]] = {}
    job_step_envs: dict[str, list[tuple[str, str, dict[str, str]]]] = {}
    if isinstance(wf.get("jobs"), Mapping):
        for jid, job in wf["jobs"].items():
            if not isinstance(job, Mapping):
                continue
            jkey = str(jid)
            if isinstance(job.get("env"), Mapping):
                jbinds = {str(k): ("" if v is None else str(v).strip()) for k, v in job["env"].items() if str(k) in TRACKED_TOKEN_VARS}
                if jbinds:
                    job_envs[jkey] = jbinds
            if isinstance(job.get("steps"), list):
                slist: list[tuple[str, str, dict[str, str]]] = []
                for st in job["steps"]:
                    if not isinstance(st, Mapping) or not isinstance(st.get("env"), Mapping):
                        continue
                    sbinds = {str(k): ("" if v is None else str(v).strip()) for k, v in st["env"].items() if str(k) in TRACKED_TOKEN_VARS}
                    if sbinds:
                        slist.append((str(st.get("id") or ""), str(st.get("name") or ""), sbinds))
                if slist:
                    job_step_envs[jkey] = slist
    return wf_env, job_envs, job_step_envs


def _labeler_job_secret(rel_path: str, job_id: str, var: str, value: str) -> str | None:
    if rel_path.replace("\\", "/") != AGENT_LABELER_PATH or (job_id, var) != ("label", "GH_TOKEN"):
        return None
    match = re.fullmatch(r"\$\{\{\s*secrets\.([A-Za-z_][A-Za-z0-9_]*)\s*(?:\|\|\s*'')?\s*\}\}", value)
    return match[1] if match else None


def _labeler_apply_token(secret: str) -> str:
    return "${{ secrets." + secret + " || steps.app-token.outputs.token || '' }}"


def _verify_yaml_token_bindings_preserved(
    ex_yaml_tokens: tuple[dict[str, str], dict[str, dict[str, str]], dict[str, list[tuple[str, str, dict[str, str]]]]] | None,
    merged_text: str,
    rel_path: str,
    *,
    allowed_token_bindings: set[tuple[str, str]] | None = None,
) -> None:
    if ex_yaml_tokens is None:
        return
    ex_wf, ex_jobs, ex_steps = ex_yaml_tokens
    if not ex_wf and not ex_jobs and not ex_steps:
        return
    merged_tokens = _collect_yaml_token_bindings(merged_text)
    if merged_tokens is None:
        raise UpgradeError(f"cannot verify preserved token bindings in {rel_path}; review manually", config_valid=True)
    m_wf, m_jobs, m_steps = merged_tokens
    if any(m_wf.get(var) != val for var, val in ex_wf.items()):
        raise UpgradeError(f"cannot cleanly preserve custom workflow-level token bindings in {rel_path}; review manually", config_valid=True)
    for jkey, jbinds in ex_jobs.items():
        req_jbinds = (
            jbinds
            if allowed_token_bindings is None
            else {var: val for var, val in jbinds.items() if (f"job:{jkey}", var) in allowed_token_bindings}
        )
        for var, val in req_jbinds.items():
            if m_jobs.get(jkey, {}).get(var) == val:
                continue
            if var not in m_jobs.get(jkey, {}) and (secret := _labeler_job_secret(rel_path, jkey, var, val)):
                tokens = [env.get(var) for sid, _, env in m_steps.get(jkey, []) if sid == "apply"]
                if tokens == [_labeler_apply_token(secret)]:
                    continue
            raise UpgradeError(f"cannot cleanly preserve custom job-level token bindings in job {jkey!r} of {rel_path}; review manually", config_valid=True)
    for jkey, slist in ex_steps.items():
        m_slist = m_steps.get(jkey, [])
        used: set[int] = set()
        for ex_sid, ex_sname, ex_binds in slist:
            step_label = ex_sid or ex_sname
            req_binds = (
                ex_binds
                if allowed_token_bindings is None
                else {
                    var: val
                    for var, val in ex_binds.items()
                    if (f"job:{jkey}/step:{step_label}", var) in allowed_token_bindings
                }
            )
            if not req_binds:
                continue
            matched_idx: int | None = None
            for idx, (m_sid, m_sname, m_binds) in enumerate(m_slist):
                if idx in used:
                    continue
                same_step = (
                    (bool(ex_sid) and ex_sid == m_sid)
                    or (not ex_sid and bool(ex_sname) and ex_sname == m_sname)
                    or (not ex_sid and not ex_sname and not m_sid and not m_sname)
                )
                if same_step and all(m_binds.get(var) == val for var, val in req_binds.items()):
                    matched_idx = idx
                    break
            if matched_idx is None:
                raise UpgradeError(f"cannot cleanly preserve custom token bindings in job {jkey!r} of {rel_path}; review manually", config_valid=True)
            used.add(matched_idx)


def _extract_step_token_bindings(blk: Sequence[str], rel_path: str, job_id: str) -> dict[str, str]:
    """Extract per-variable token bindings for all 4 tracked token env vars in a step."""
    out: dict[str, str] = {}
    for var, val in _iter_token_bindings("\n".join(blk)):
        if val in BLOCK_SCALAR_INDICATORS:
            raise UpgradeError(f"cannot cleanly preserve multi-line {var} binding in job {job_id!r} of {rel_path}; review manually", config_valid=True)
        if var in out and out[var] != val:
            raise UpgradeError(f"conflicting {var} bindings in step of job {job_id!r} in {rel_path}; review manually", config_valid=True)
        out[var] = val
    return out


def _sanitize_token_binding_for_report(raw_val: str) -> str:
    unquoted = _unquote_yaml_value(raw_val).strip()
    if PURE_GHA_EXPR_RE.fullmatch(unquoted):
        return raw_val
    return "[REDACTED_LITERAL]"


def _preserve_job_step_token_bindings(
    ex_blks: Sequence[list[str]],
    gen_spans: Sequence[tuple[int, int, int, int]],
    gen_lines: Sequence[str],
    rel_path: str,
    job_id: str,
    overrides: list[dict[str, str]] | None = None,
    *,
    allowed_token_bindings: set[tuple[str, str]] | None = None,
) -> list[tuple[int, int, list[str]]]:
    """Uniformly preserve per-step token bindings across GH_TOKEN, GITHUB_TOKEN, CODE_MOWER_GATE_AUTOMERGE_TOKEN, and DISPATCH_TOKEN."""
    ex_items: list[tuple[str, str, dict[str, str]]] = []
    for blk in ex_blks:
        binds = _extract_step_token_bindings(blk, rel_path, job_id)
        if binds:
            ex_items.append((_step_id(blk), _step_name(blk), binds))

    gen_items: list[tuple[int, int, str, str, dict[str, str]]] = []
    for _, _, s, e in gen_spans:
        blk = gen_lines[s:e]
        binds = _extract_step_token_bindings(blk, rel_path, job_id)
        if binds:
            gen_items.append((s, e, _step_id(blk), _step_name(blk), binds))

    if not ex_items:
        return []
    if not gen_items:
        raise UpgradeError(f"unmatched token-binding step in job {job_id!r} of {rel_path}; review manually", config_valid=True)
    if len(ex_items) == len(gen_items) and all(
        (ex_sid, ex_sname, ex_b) == (g_sid, g_sname, g_b)
        for (ex_sid, ex_sname, ex_b), (_, _, g_sid, g_sname, g_b) in zip(ex_items, gen_items, strict=True)
    ):
        return []

    ex_by_id: dict[str, tuple[int, dict[str, str]]] = {}
    ex_by_name: dict[str, tuple[int, str, dict[str, str]]] = {}
    dup_names: set[str] = set()
    for idx_ex, (sid, sname, binds) in enumerate(ex_items):
        if not sid and not sname:
            raise UpgradeError(f"cannot unambiguously match token-binding steps in job {job_id!r} of {rel_path}; review manually", config_valid=True)
        if sid:
            if sid in ex_by_id:
                raise UpgradeError(f"ambiguous duplicate step id {sid!r} in job {job_id!r} of {rel_path}; review manually", config_valid=True)
            ex_by_id[sid] = (idx_ex, binds)
        if sname:
            if sname in ex_by_name:
                dup_names.add(sname)
            else:
                ex_by_name[sname] = (idx_ex, sid, binds)

    rewrites: list[tuple[int, int, list[str]]] = []
    matched_ex: set[int] = set()
    seen_gen_ids: set[str] = set()
    seen_gen_names: set[str] = set()
    for s, e, sid, sname, gen_binds in gen_items:
        if not sid and not sname:
            raise UpgradeError(f"cannot unambiguously match token-binding step in generated job {job_id!r} of {rel_path}; review manually", config_valid=True)
        if sid:
            if sid in seen_gen_ids:
                raise UpgradeError(f"ambiguous duplicate step id {sid!r} in generated job {job_id!r} of {rel_path}; review manually", config_valid=True)
            seen_gen_ids.add(sid)
        else:
            if sname in seen_gen_names:
                raise UpgradeError(f"ambiguous duplicate step name {sname!r} in generated job {job_id!r} of {rel_path}; review manually", config_valid=True)
            seen_gen_names.add(sname)
        if sid and sid in ex_by_id:
            idx_ex, ex_binds = ex_by_id[sid]
        elif sname and sname in ex_by_name and sname not in dup_names and (not sid or not ex_by_name[sname][1]):
            idx_ex, _, ex_binds = ex_by_name[sname]
        else:
            continue
        if idx_ex in matched_ex:
            raise UpgradeError(f"ambiguous step match in job {job_id!r} of {rel_path}; review manually", config_valid=True)
        matched_ex.add(idx_ex)
        if any(var not in gen_binds for var in ex_binds):
            raise UpgradeError(f"unmatched custom token variable in job {job_id!r} of {rel_path}; review manually", config_valid=True)
        if ex_binds == gen_binds:
            continue
        blk = list(gen_lines[s:e])
        step_label = sid or sname
        step_scope = f"job:{job_id}/step:{step_label}"
        step_modified = False
        for var, ex_v in ex_binds.items():
            if allowed_token_bindings is not None and (step_scope, var) not in allowed_token_bindings:
                continue
            if ex_v != gen_binds.get(var):
                if overrides is not None:
                    overrides.append({
                        "path": rel_path,
                        "kind": "token_binding",
                        "scope": step_scope,
                        "field": var,
                        "preserved": _sanitize_token_binding_for_report(ex_v),
                        "displaced": _sanitize_token_binding_for_report(gen_binds[var]),
                    })
                var_sub_re = re.compile(
                    rf"""(?m)^(\s+(?:"{re.escape(var)}"|'{re.escape(var)}'|{re.escape(var)})\s*:)\s*([^\n#]*?)(?=[ \t]*(?:#|$))"""
                )
                blk = [var_sub_re.sub(lambda m_b, expr=ex_v: f"{m_b.group(1)} {expr}", ln) for ln in blk]
                step_modified = True
        if step_modified:
            rewrites.append((s, e, blk))
    if len(matched_ex) != len(ex_items):
        raise UpgradeError(f"unmatched token-binding step in job {job_id!r} of {rel_path}; review manually", config_valid=True)
    return rewrites


def _job_header_token_bindings(lines: Sequence[str], start: int, end: int, rel_path: str, job_id: str) -> dict[str, str]:
    """Extract job-level env token bindings (`GH_TOKEN`, `GITHUB_TOKEN`, `CODE_MOWER_GATE_AUTOMERGE_TOKEN`, `DISPATCH_TOKEN`) before `steps:`."""
    bindings: dict[str, str] = {}
    for var, val in _iter_token_bindings("\n".join(lines[start:end])):
        if val in BLOCK_SCALAR_INDICATORS:
            raise UpgradeError(f"cannot cleanly preserve multi-line job-level {var} binding in job {job_id!r} of {rel_path}; review manually", config_valid=True)
        if var in bindings and bindings[var] != val:
            raise UpgradeError(f"conflicting job-level {var} bindings in job {job_id!r} of {rel_path}; review manually", config_valid=True)
        bindings[var] = val
    return bindings


def _migrate_labeler_job_token(
    ex_lines: Sequence[str], gen_lines: list[str],
    spans: Sequence[tuple[int, int, int, int]], rel_path: str, secret: str, overrides: list[dict[str, str]] | None,
) -> bool:
    """Move only the v1.16 labeler PAT into the v1.17 App fallback and its guard."""
    error = UpgradeError(f"cannot safely migrate job-level GH_TOKEN in {rel_path}; review manually", config_valid=True)
    yaml_mod = _load_yaml_module()
    if yaml_mod is None:
        raise error
    try:
        old = _yaml12_safe_load(yaml_mod, "\n".join(ex_lines))["jobs"]["label"]
        new = _yaml12_safe_load(yaml_mod, "\n".join(gen_lines))["jobs"]["label"]
        if old["env"].keys() & TRACKED_TOKEN_VARS != {"GH_TOKEN"} or "GH_TOKEN" in new.get("env", {}):
            raise error
        if _labeler_job_secret(rel_path, "label", "GH_TOKEN", old["env"]["GH_TOKEN"]) != secret:
            raise error
        steps = new["steps"]
        if len(steps) != len(spans):
            raise error
        apply, = [step for step in steps if step.get("id") == "apply"]
        guard, = [step for step in steps if step.get("id") == "app-token-check"]
        default = apply["env"]["GH_TOKEN"]
        default_secret, = GHA_SECRET_REF_RE.findall(default)
        guard_expr = "${{ secrets." + default_secret + " != '' }}"
        if default != _labeler_apply_token(default_secret) or guard["env"]["HAS_DISPATCH_TOKEN"] != guard_expr:
            raise error
    except (yaml_mod.YAMLError, AttributeError, KeyError, TypeError, ValueError):
        raise error from None
    for step, (_, _, start, end) in zip(steps, spans, strict=True):
        if step is apply:
            key, expr = "GH_TOKEN", default
        elif step is guard:
            key, expr = "HAS_DISPATCH_TOKEN", guard_expr
        else:
            continue
        matches = [i for i in range(start, end) if _strip_yaml_comment(gen_lines[i]).strip() == f"{key}: {expr}"]
        if len(matches) != 1:
            raise error
        i = matches[0]
        gen_lines[i] = gen_lines[i].replace(f"secrets.{default_secret}", f"secrets.{secret}", 1)
    if secret != default_secret and overrides is not None:
        overrides.append({
            "path": rel_path, "kind": "token_binding", "scope": "job:label/step:apply",
            "field": "GH_TOKEN", "preserved": _labeler_apply_token(secret), "displaced": default,
        })
    return secret != default_secret


def _preserve_job_header_token_bindings(
    ex_lines: Sequence[str],
    gen_lines: list[str],
    ex_bounds: Mapping[str, tuple[int, int]],
    ex_jobs: Mapping[str, list[tuple[int, int, int, int]]],
    gen_bounds: Mapping[str, tuple[int, int]],
    gen_jobs: Mapping[str, list[tuple[int, int, int, int]]],
    ex_ambiguous: set[str],
    gen_ambiguous: set[str],
    rel_path: str,
    overrides: list[dict[str, str]] | None = None,
    *,
    allowed_token_bindings: set[tuple[str, str]] | None = None,
) -> bool:
    changed = False
    for job_id, (ex_js, ex_je) in ex_bounds.items():
        ex_hdr_end = ex_jobs[job_id][0][2] if ex_jobs.get(job_id) else ex_je
        ex_binds = _job_header_token_bindings(ex_lines, ex_js, ex_hdr_end, rel_path, job_id)
        if not ex_binds:
            continue
        if job_id in ex_ambiguous or job_id in gen_ambiguous or job_id not in gen_bounds:
            raise UpgradeError(f"cannot preserve job-level token bindings for missing or ambiguous job {job_id!r} in {rel_path}; review manually", config_valid=True)
        gen_js, gen_je = gen_bounds[job_id]
        gen_hdr_end = gen_jobs[job_id][0][2] if gen_jobs.get(job_id) else gen_je
        gen_binds = _job_header_token_bindings(gen_lines, gen_js, gen_hdr_end, rel_path, job_id)
        if ex_binds == gen_binds:
            continue
        for var, ex_val in ex_binds.items():
            if allowed_token_bindings is not None and (f"job:{job_id}", var) not in allowed_token_bindings:
                continue
            if var not in gen_binds:
                if secret := _labeler_job_secret(rel_path, job_id, var, _unquote_yaml_value(ex_val)):
                    changed |= _migrate_labeler_job_token(ex_lines, gen_lines, gen_jobs[job_id], rel_path, secret, overrides)
                    continue
                raise UpgradeError(f"unmatched job-level {var} binding in job {job_id!r} of {rel_path}; review manually", config_valid=True)
            if ex_val != gen_binds[var]:
                if overrides is not None:
                    overrides.append({
                        "path": rel_path,
                        "kind": "token_binding",
                        "scope": f"job:{job_id}",
                        "field": var,
                        "preserved": _sanitize_token_binding_for_report(ex_val),
                        "displaced": _sanitize_token_binding_for_report(gen_binds[var]),
                    })
                var_sub_re = re.compile(
                    rf"""(?m)^(\s+(?:"{re.escape(var)}"|'{re.escape(var)}'|{re.escape(var)})\s*:)\s*([^\n#]*?)(?=[ \t]*(?:#|$))"""
                )
                for i in range(gen_js, gen_hdr_end):
                    new_ln = var_sub_re.sub(lambda m_b, expr=ex_val: f"{m_b.group(1)} {expr}", gen_lines[i])
                    if new_ln != gen_lines[i]:
                        gen_lines[i] = new_ln
                        changed = True
    return changed


def _workflow_level_token_bindings(lines: Sequence[str], job_bounds: Mapping[str, tuple[int, int]]) -> dict[str, str]:
    covered = {i for js, je in job_bounds.values() for i in range(js, je)}
    outside = "\n".join(ln for i, ln in enumerate(lines) if i not in covered)
    return dict(_iter_token_bindings(outside))


def _is_app_token_step(lines: Sequence[str]) -> bool:
    text = "\n".join(lines)
    return _step_id(lines) == "app-token-check" or any(m in text for m in (*APP_TOKEN_MARKERS, APP_TOKEN_ACTION))


def _load_yaml_base(yaml_mod: Any, text: str) -> Any:
    fast_base = getattr(yaml_mod, "CBaseLoader", yaml_mod.BaseLoader)
    try:
        return yaml_mod.load(text, Loader=fast_base)
    except yaml_mod.YAMLError:
        if fast_base is yaml_mod.BaseLoader:
            raise
        return yaml_mod.load(text, Loader=yaml_mod.BaseLoader)


def _is_v3_node_use_env_proxy_value(val: Any) -> bool:
    return val == "1"


def _step_key_indent(blk: Sequence[str]) -> tuple[int, int]:
    m_first = re.match(r"^(\s*-\s+)", blk[0])
    if m_first:
        return len(m_first.group(1)), len(m_first.group(1))
    key_ind = next(
        (len(ln) - len(ln.lstrip(" ")) for ln in blk[1:] if ln.strip() and not ln.strip().startswith("#")),
        len(blk[0]) - len(blk[0].lstrip(" ")) + 2,
    )
    return key_ind, 0


def _step_level_candidate(blk: Sequence[str], idx: int, key_ind: int, first_prefix: int) -> str | None:
    ln = blk[idx]
    cleaned = _strip_yaml_comment(ln)
    if not cleaned.strip():
        return None
    if idx == 0 and first_prefix:
        return cleaned[first_prefix:]
    if len(ln) - len(ln.lstrip(" ")) == key_ind:
        return cleaned[key_ind:]
    return None


def _rewrite_app_token_uses_ref(preserved_blk: list[str], gen_uses_ref: str) -> tuple[list[str], int]:
    key_ind, first_prefix = _step_key_indent(preserved_blk)
    uses_rx = re.compile(
        rf'^((?:"uses"|\'uses\'|uses)\s*:\s*)(["\']?)([^\s#"\']*{re.escape(APP_TOKEN_ACTION)}[^\s#"\']*)\2(\s*)$'
    )
    out = list(preserved_blk)
    for idx in range(len(out)):
        cand = _step_level_candidate(out, idx, key_ind, first_prefix)
        if cand is None:
            continue
        if m := uses_rx.match(cand):
            code_part, comment = _split_yaml_comment(out[idx])
            trailing_ws = code_part[len(code_part.rstrip()):]
            prefix_len = first_prefix if (idx == 0 and first_prefix) else key_ind
            out[idx] = f"{code_part[:prefix_len]}{m.group(1)}{m.group(2)}{gen_uses_ref}{m.group(2)}{trailing_ws}{comment}"
            return out, idx
    return out, -1


def _parse_step_yaml_for_proxy(
    yaml_mod: Any,
    blk: Sequence[str],
    *,
    ex_lines: Sequence[str] | None = None,
    ex_span: tuple[int, int] | None = None,
    ex_ind: int = 0,
    gen_ind: int = 0,
    job_id: str | None = None,
    step_idx: int | None = None,
) -> Mapping[str, Any] | None:
    try:
        parsed = _load_yaml_base(yaml_mod, "\n".join(blk) + "\n")
        if isinstance(parsed, list) and len(parsed) == 1 and isinstance(parsed[0], Mapping):
            return parsed[0]
        return None
    except yaml_mod.YAMLError:
        if ex_lines is None or ex_span is None or job_id is None or step_idx is None:
            return None
    s, e = ex_span
    full_lines = list(ex_lines)
    full_lines[s:e] = _reindent(list(blk), ex_ind - gen_ind)
    try:
        wf = _load_yaml_base(yaml_mod, "\n".join(full_lines) + "\n")
    except yaml_mod.YAMLError:
        return None
    if not isinstance(wf, Mapping):
        return None
    jobs = wf.get("jobs")
    job = jobs.get(job_id) if isinstance(jobs, Mapping) else None
    steps = job.get("steps") if isinstance(job, Mapping) else None
    if not isinstance(steps, list) or not (0 <= step_idx < len(steps)) or not isinstance(steps[step_idx], Mapping):
        return None
    return steps[step_idx]


def _splice_flow_env_proxy(blk: list[str], open_idx: int, open_col: int, *, is_empty: bool) -> list[str]:
    code_part, comment = _split_yaml_comment(blk[open_idx])
    after_brace = code_part[open_col + 1 :]
    if is_empty:
        updated = f'{code_part[: open_col + 1]}NODE_USE_ENV_PROXY: "1"{after_brace}{comment}'
    elif after_brace.strip():
        updated = f'{code_part[: open_col + 1]}NODE_USE_ENV_PROXY: "1", {after_brace.lstrip()}{comment}'
    else:
        updated = f'{code_part[: open_col + 1]}NODE_USE_ENV_PROXY: "1",{after_brace}{comment}'
    out = list(blk)
    out[open_idx] = updated
    return out


def _ensure_app_token_step_env_proxy(
    preserved_blk: list[str],
    gen_blk: Sequence[str],
    rel_path: str,
    *,
    uses_idx: int,
    ex_lines: Sequence[str] | None = None,
    ex_span: tuple[int, int] | None = None,
    ex_ind: int = 0,
    gen_ind: int = 0,
    job_id: str | None = None,
    step_idx: int | None = None,
) -> list[str]:
    if not preserved_blk or not any(
        re.search(r"\bNODE_USE_ENV_PROXY\b\s*:", _strip_yaml_comment(ln)) for ln in gen_blk
    ):
        return preserved_blk
    env_err = f"cannot cleanly preserve custom GitHub App token step env in {rel_path}; review manually"
    proxy_err = f'cannot cleanly upgrade custom NODE_USE_ENV_PROXY setting in {rel_path}; set NODE_USE_ENV_PROXY: "1" or review manually'
    key_ind, first_prefix = _step_key_indent(preserved_blk)
    env_idx, env_after = -1, ""
    for idx in range(len(preserved_blk)):
        cand = _step_level_candidate(preserved_blk, idx, key_ind, first_prefix)
        if cand is not None and (m_env := re.match(r'^(?:"env"|\'env\'|env)\s*:(.*)$', cand)):
            env_idx, env_after = idx, m_env.group(1).strip()
            break

    yaml_mod = _load_yaml_module()
    if yaml_mod is not None:
        parse_kw = dict(ex_lines=ex_lines, ex_span=ex_span, ex_ind=ex_ind, gen_ind=gen_ind, job_id=job_id, step_idx=step_idx)
        step = _parse_step_yaml_for_proxy(yaml_mod, preserved_blk, **parse_kw)
        if step is None:
            raise UpgradeError(env_err, config_valid=True)
        if "env" not in step:
            if uses_idx < 0:
                raise UpgradeError(env_err, config_valid=True)
            out = list(preserved_blk)
            out[uses_idx + 1 : uses_idx + 1] = [f'{" " * key_ind}env:', f'{" " * (key_ind + 2)}NODE_USE_ENV_PROXY: "1"']
            return out
        step_env = step["env"]
        is_empty_block_env = step_env == "" and env_idx >= 0 and not env_after
        if not is_empty_block_env and not isinstance(step_env, Mapping):
            raise UpgradeError(env_err, config_valid=True)
        if isinstance(step_env, Mapping) and "NODE_USE_ENV_PROXY" in step_env:
            if _is_v3_node_use_env_proxy_value(step_env["NODE_USE_ENV_PROXY"]):
                return preserved_blk
            raise UpgradeError(proxy_err, config_valid=True)
        if env_idx < 0:
            raise UpgradeError(env_err, config_valid=True)

        def _reject_aliased_anchor(anchor_name: str) -> None:
            if ex_lines is None:
                raise UpgradeError(env_err, config_valid=True)
            alias_rx = re.compile(rf"(?:^|[\s\[{{:,])\*{re.escape(anchor_name)}(?=$|[\s,}}\]])")
            if any(alias_rx.search(_strip_yaml_comment(ln)) for ln in ex_lines):
                raise UpgradeError(env_err, config_valid=True)

        env_body = env_after
        if m_anc := re.match(r"^&([^\s{}\[\],]+)\s*(.*)$", env_after):
            _reject_aliased_anchor(m_anc.group(1))
            env_body = m_anc.group(2)
        if not env_body:
            first_child = -1
            for j in range(env_idx + 1, len(preserved_blk)):
                if not preserved_blk[j].strip() or preserved_blk[j].strip().startswith("#"):
                    continue
                if len(preserved_blk[j]) - len(preserved_blk[j].lstrip(" ")) <= key_ind:
                    break
                first_child = j
                break
            if first_child >= 0:
                child_ind = len(preserved_blk[first_child]) - len(preserved_blk[first_child].lstrip(" "))
                first_clean = _strip_yaml_comment(preserved_blk[first_child])[child_ind:]
                if m_c_anc := re.match(r"^&([^\s{}\[\],]+)\s*(.*)$", first_clean):
                    _reject_aliased_anchor(m_c_anc.group(1))
                    first_clean = m_c_anc.group(2)
                if first_clean.startswith("{"):
                    open_col = _strip_yaml_comment(preserved_blk[first_child]).find("{")
                    if open_col < 0:
                        raise UpgradeError(env_err, config_valid=True)
                    out = _splice_flow_env_proxy(preserved_blk, first_child, open_col, is_empty=not step_env)
                elif m_c_anc:
                    raise UpgradeError(env_err, config_valid=True)
                else:
                    out = list(preserved_blk)
                    out.insert(env_idx + 1, f'{" " * child_ind}NODE_USE_ENV_PROXY: "1"')
            else:
                out = list(preserved_blk)
                out.insert(env_idx + 1, f'{" " * (key_ind + 2)}NODE_USE_ENV_PROXY: "1"')
        elif env_body.startswith("{"):
            open_col = _strip_yaml_comment(preserved_blk[env_idx]).find("{")
            if open_col < 0:
                raise UpgradeError(env_err, config_valid=True)
            out = _splice_flow_env_proxy(preserved_blk, env_idx, open_col, is_empty=not step_env)
        else:
            raise UpgradeError(env_err, config_valid=True)
        verified_step = _parse_step_yaml_for_proxy(yaml_mod, out, **parse_kw)
        expected_env = {**(dict(step_env) if isinstance(step_env, Mapping) else {}), "NODE_USE_ENV_PROXY": "1"}
        if verified_step is None or verified_step.get("env") != expected_env:
            raise UpgradeError(env_err, config_valid=True)
        return out

    # Stdlib fallback (no PyYAML): handle unambiguous block env or empty flow env, else fail closed.
    if env_idx < 0:
        if uses_idx < 0:
            raise UpgradeError(env_err, config_valid=True)
        for idx in range(len(preserved_blk)):
            cand = _step_level_candidate(preserved_blk, idx, key_ind, first_prefix)
            if cand is not None:
                step_k = cand.split(":", 1)[0].strip() if ":" in cand else ""
                if not re.fullmatch(r"""(?:[A-Za-z0-9_-]+|'[A-Za-z0-9_-]+'|"[A-Za-z0-9_-]+")""", step_k):
                    raise UpgradeError(env_err, config_valid=True)
        out = list(preserved_blk)
        out[uses_idx + 1 : uses_idx + 1] = [f'{" " * key_ind}env:', f'{" " * (key_ind + 2)}NODE_USE_ENV_PROXY: "1"']
        return out
    if not env_after:
        env_end, child_ind = len(preserved_blk), -1
        for j in range(env_idx + 1, len(preserved_blk)):
            raw_ln = preserved_blk[j]
            if not raw_ln.strip() or raw_ln.strip().startswith("#"):
                continue
            ln_ind = len(raw_ln) - len(raw_ln.lstrip(" "))
            if ln_ind <= key_ind:
                env_end = j
                break
            if child_ind < 0:
                child_ind = ln_ind
        if child_ind < 0:
            child_ind = key_ind + 2
        proxy_vals: list[str] = []
        for j in range(env_idx + 1, env_end):
            raw_ln = preserved_blk[j]
            if not raw_ln.strip() or raw_ln.strip().startswith("#") or len(raw_ln) - len(raw_ln.lstrip(" ")) != child_ind:
                continue
            clean_child = _strip_yaml_comment(raw_ln)[child_ind:]
            if clean_child.startswith(("{", "-", "&", "*")) or ":" not in clean_child:
                raise UpgradeError(env_err, config_valid=True)
            raw_k, raw_v = clean_child.split(":", 1)
            raw_k_s = raw_k.strip()
            if not re.fullmatch(r"""(?:[A-Za-z0-9_.-]+|'[A-Za-z0-9_.-]+'|"[A-Za-z0-9_.-]+")""", raw_k_s):
                raise UpgradeError(env_err, config_valid=True)
            if _unquote_yaml_value(raw_k_s) == "NODE_USE_ENV_PROXY":
                has_cont = next(
                    (
                        (len(preserved_blk[k]) - len(preserved_blk[k].lstrip(" "))) > child_ind
                        for k in range(j + 1, env_end)
                        if preserved_blk[k].strip() and not preserved_blk[k].strip().startswith("#")
                    ),
                    False,
                )
                proxy_vals.append("" if has_cont else raw_v.strip())
        if proxy_vals:
            if all(v in {"1", '"1"', "'1'"} for v in proxy_vals):
                return preserved_blk
            raise UpgradeError(proxy_err, config_valid=True)
        out = list(preserved_blk)
        out.insert(env_idx + 1, f'{" " * child_ind}NODE_USE_ENV_PROXY: "1"')
        return out
    if re.fullmatch(
        r"""\{\s*(?:NODE_USE_ENV_PROXY|"NODE_USE_ENV_PROXY"|'NODE_USE_ENV_PROXY')\s*:\s*(?:1|"1"|'1')\s*,?\s*\}""",
        env_after,
    ):
        return preserved_blk
    if re.fullmatch(r"\{\s*\}", env_after):
        open_col = _strip_yaml_comment(preserved_blk[env_idx]).find("{")
        if open_col >= 0:
            return _splice_flow_env_proxy(preserved_blk, env_idx, open_col, is_empty=True)
    raise UpgradeError(env_err, config_valid=True)


def _preserve_github_app_token_step(
    existing: str,
    generated: str,
    rel_path: str,
    overrides: list[dict[str, str]] | None = None,
    *,
    allowed_token_bindings: set[tuple[str, str]] | None = None,
    allowed_app_step_scopes: set[str] | None = None,
) -> tuple[str, bool]:
    if _has_flow_token_binding(existing):
        raise UpgradeError(f"cannot cleanly preserve flow-style token bindings in {rel_path}; review manually", config_valid=True)
    has_app = APP_TOKEN_ACTION in existing or any(m in existing for m in APP_TOKEN_MARKERS)
    has_token_bind = bool(ALL_TOKEN_BIND_RE.search(existing))
    ex_yaml_tokens = _collect_yaml_token_bindings(existing)
    has_yaml_tokens = bool(ex_yaml_tokens and any(ex_yaml_tokens))
    if not has_app and not has_token_bind:
        if has_yaml_tokens:
            _verify_yaml_token_bindings_preserved(
                ex_yaml_tokens,
                generated,
                rel_path,
                allowed_token_bindings=allowed_token_bindings,
            )
        _check_workflow_with_tokens(existing, generated, rel_path)
        return generated, False
    ex_lines = existing.splitlines()
    gen_lines, nl = generated.splitlines(), ("\n" if generated.endswith("\n") else "")
    ex_jobs, ex_bounds, ex_ambiguous, ex_jobs_count, ex_unparsed = _parse_job_steps(ex_lines)
    gen_jobs, gen_bounds, gen_ambiguous, gen_jobs_count, gen_unparsed = _parse_job_steps(gen_lines)
    ex_token_jobs: dict[str, list[tuple[int, list[str]]]] = {}
    for job_id, spans in ex_jobs.items():
        if matched := [(ind, ex_lines[s:e]) for _, ind, s, e in spans if _is_app_token_step(ex_lines[s:e])]:
            ex_token_jobs[job_id] = matched
    if has_app and (ex_jobs_count != 1 or gen_jobs_count != 1 or ex_unparsed or gen_unparsed or not ex_token_jobs):
        raise UpgradeError(f"cannot cleanly preserve custom GitHub App token config in {rel_path}; review manually", config_valid=True)

    ex_top_tokens = _workflow_level_token_bindings(ex_lines, ex_bounds)
    gen_top_tokens = _workflow_level_token_bindings(gen_lines, gen_bounds)
    if ex_top_tokens and ex_top_tokens != gen_top_tokens:
        raise UpgradeError(
            f"cannot cleanly preserve custom workflow-level token binding(s) ({', '.join(sorted(ex_top_tokens))}) in {rel_path}; review manually",
            config_valid=True,
        )

    changed = False
    if ex_jobs_count == 1 and gen_jobs_count == 1 and not ex_unparsed and not gen_unparsed:
        changed = _preserve_job_header_token_bindings(
            ex_lines,
            gen_lines,
            ex_bounds,
            ex_jobs,
            gen_bounds,
            gen_jobs,
            ex_ambiguous,
            gen_ambiguous,
            rel_path,
            overrides=overrides,
            allowed_token_bindings=allowed_token_bindings,
        )
        non_app_jobs = [jid for jid in ex_jobs if jid not in ex_token_jobs]
        for job_id in sorted(non_app_jobs, key=lambda j: gen_bounds[j][0] if j in gen_bounds else -1, reverse=True):
            ex_non_token = [ex_lines[s:e] for _, _, s, e in ex_jobs[job_id]]
            if not any(ALL_TOKEN_BIND_RE.search("\n".join(b)) for b in ex_non_token):
                continue
            if job_id in ex_ambiguous or job_id in gen_ambiguous or job_id not in gen_jobs:
                raise UpgradeError(f"cannot preserve token bindings for missing or ambiguous job {job_id!r} in {rel_path}; review manually", config_valid=True)
            rewrites = _preserve_job_step_token_bindings(
                ex_non_token,
                gen_jobs[job_id],
                gen_lines,
                rel_path,
                job_id,
                overrides=overrides,
                allowed_token_bindings=allowed_token_bindings,
            )
            if rewrites:
                changed = True
                for s, e, new_blk in sorted(rewrites, key=lambda item: item[0], reverse=True):
                    gen_lines[s:e] = new_blk
    elif has_token_bind:
        raise UpgradeError(f"cannot cleanly preserve custom token bindings in {rel_path}; review manually", config_valid=True)

    if not has_app:
        result = ("\n".join(gen_lines) + nl) if changed else generated
        _verify_yaml_token_bindings_preserved(
            ex_yaml_tokens,
            result,
            rel_path,
            allowed_token_bindings=allowed_token_bindings,
        )
        _check_workflow_with_tokens(existing, result, rel_path)
        return (result, True) if changed else (generated, False)

    if changed:
        gen_jobs, gen_bounds, gen_ambiguous, gen_jobs_count, gen_unparsed = _parse_job_steps(gen_lines)

    for job_id in ex_token_jobs:
        if job_id in ex_ambiguous or job_id in gen_ambiguous or job_id not in gen_jobs:
            raise UpgradeError(f"cannot cleanly preserve custom GitHub App token step for job {job_id!r} in {rel_path} (missing or ambiguous target job); review manually", config_valid=True)
        if not gen_jobs[job_id]:
            raise UpgradeError(f"cannot cleanly preserve custom GitHub App token step for job {job_id!r} in {rel_path} (no target steps block); review manually", config_valid=True)

    for job_id in sorted(ex_token_jobs, key=lambda j: gen_bounds[j][0], reverse=True):
        blocks = ex_token_jobs[job_id]
        gen_spans = gen_jobs[job_id]
        job_start, job_end = gen_bounds[job_id]
        gen_job_text = "\n".join(gen_lines[job_start:job_end])
        ex_non_token = [ex_lines[s:e] for _, _, s, e in ex_jobs[job_id] if not _is_app_token_step(ex_lines[s:e])]
        if APP_TOKEN_ACTION in gen_job_text or any(m in gen_job_text for m in APP_TOKEN_MARKERS):
            ex_apps = [
                (ind, s_ex, e_ex, st_idx, ex_lines[s_ex:e_ex])
                for st_idx, (_, ind, s_ex, e_ex) in enumerate(ex_jobs[job_id])
                if _is_app_token_step(ex_lines[s_ex:e_ex]) and APP_TOKEN_ACTION in "\n".join(ex_lines[s_ex:e_ex])
            ]
            gen_apps = [(ind, s, e) for _, ind, s, e in gen_spans if APP_TOKEN_ACTION in "\n".join(gen_lines[s:e])]
            if not ex_apps or not gen_apps or len(ex_apps) != len(gen_apps):
                raise UpgradeError(f"cannot cleanly preserve GitHub App token step boundaries in {rel_path}; review manually", config_valid=True)
            ex_checks = [(ind, b) for ind, b in blocks if APP_TOKEN_ACTION not in "\n".join(b)]
            gen_checks = [(ind, s, e) for _, ind, s, e in gen_spans if APP_TOKEN_ACTION not in "\n".join(gen_lines[s:e]) and _is_app_token_step(gen_lines[s:e])]
            replacements: list[tuple[int, int, list[str]]] = []
            for (ex_ind, ex_s, ex_e, ex_step_idx, ex_blk), (gen_ind, s, e) in zip(ex_apps, gen_apps, strict=True):
                gen_blk = gen_lines[s:e]
                ex_w, ex_end, _ = _with_span(ex_blk)
                if ex_w < 0 or ex_w + 1 >= ex_end or _step_id(ex_blk) != _step_id(gen_blk):
                    raise UpgradeError(f"cannot cleanly preserve GitHub App token step boundaries in {rel_path}; review manually", config_valid=True)
                step_label = _step_id(gen_blk) or _step_name(gen_blk) or APP_TOKEN_ACTION
                step_scope = f"job:{job_id}/step:{step_label}"
                if allowed_app_step_scopes is not None and step_scope not in allowed_app_step_scopes:
                    continue
                gen_uses_ref = ""
                for ln in gen_blk:
                    if m_uses := re.search(rf"\buses:\s*([^\s#]*{re.escape(APP_TOKEN_ACTION)}[^\s#]*)", ln):
                        gen_uses_ref = m_uses.group(1)
                        break
                preserved_blk = _reindent(ex_blk, gen_ind - ex_ind)
                if gen_uses_ref:
                    preserved_blk, uses_idx = _rewrite_app_token_uses_ref(preserved_blk, gen_uses_ref)
                    if uses_idx < 0:
                        raise UpgradeError(
                            f"cannot cleanly upgrade GitHub App token action ref in {rel_path}; review manually",
                            config_valid=True,
                        )
                    preserved_blk = _ensure_app_token_step_env_proxy(
                        preserved_blk,
                        gen_blk,
                        rel_path,
                        uses_idx=uses_idx,
                        ex_lines=ex_lines,
                        ex_span=(ex_s, ex_e),
                        ex_ind=ex_ind,
                        gen_ind=gen_ind,
                        job_id=job_id,
                        step_idx=ex_step_idx,
                    )
                if overrides is not None and preserved_blk != gen_blk:
                    overrides.append({
                        "path": rel_path,
                        "kind": "github_app_token_step",
                        "scope": step_scope,
                        "field": "step",
                        "preserved": "custom_app_token_step",
                        "displaced": "template_app_token_step",
                    })
                replacements.append((s, e, preserved_blk))
            if len(ex_checks) == len(gen_checks):
                for (ex_ind, ex_blk), (gen_ind, s, e) in zip(ex_checks, gen_checks, strict=True):
                    step_label = _step_id(gen_lines[s:e]) or _step_name(gen_lines[s:e]) or "app-token-check"
                    step_scope = f"job:{job_id}/step:{step_label}"
                    if allowed_app_step_scopes is not None and step_scope not in allowed_app_step_scopes:
                        continue
                    reind_chk = _reindent(ex_blk, gen_ind - ex_ind)
                    if overrides is not None and reind_chk != gen_lines[s:e]:
                        overrides.append({
                            "path": rel_path,
                            "kind": "github_app_token_step",
                            "scope": step_scope,
                            "field": "step",
                            "preserved": "custom_app_token_check_step",
                            "displaced": "template_app_token_check_step",
                        })
                    replacements.append((s, e, reind_chk))
            elif ex_checks:
                raise UpgradeError(f"cannot cleanly preserve GitHub App token check step in {rel_path}; review manually", config_valid=True)
            gen_non_token = [sp for sp in gen_spans if not _is_app_token_step(gen_lines[sp[2]:sp[3]])]
            replacements.extend(
                _preserve_job_step_token_bindings(
                    ex_non_token,
                    gen_non_token,
                    gen_lines,
                    rel_path,
                    job_id,
                    overrides=overrides,
                    allowed_token_bindings=allowed_token_bindings,
                )
            )
            for s, e, new_blk in sorted(replacements, key=lambda item: item[0], reverse=True):
                gen_lines[s:e] = new_blk
            continue

        _, t_ind, first_s, first_e = gen_spans[0]
        after_checkout = "actions/checkout" in "\n".join(gen_lines[first_s:first_e])
        ex_job_spans = ex_jobs[job_id]
        app_positions = [i for i, (_, _, s, e) in enumerate(ex_job_spans) if _is_app_token_step(ex_lines[s:e])]
        preceding_non_app = [
            ex_lines[s:e]
            for i, (_, _, s, e) in enumerate(ex_job_spans)
            if app_positions and i < max(app_positions) and not _is_app_token_step(ex_lines[s:e])
        ]
        if after_checkout:
            if len(preceding_non_app) > 1 or any("actions/checkout" not in "\n".join(p_blk) for p_blk in preceding_non_app):
                raise UpgradeError(
                    f"cannot preserve GitHub App token step ordering/dependencies in job {job_id!r} of {rel_path}; reconcile manually",
                    config_valid=True,
                )
        elif preceding_non_app:
            raise UpgradeError(
                f"cannot preserve GitHub App token step ordering/dependencies in job {job_id!r} of {rel_path}; reconcile manually",
                config_valid=True,
            )
        own_app_ids = {_step_id(b) for _, b in blocks if _step_id(b)}
        pre_gen_ids = {_step_id(gen_lines[first_s:first_e])} if after_checkout and _step_id(gen_lines[first_s:first_e]) else set()
        for _, blk in blocks:
            missing_deps = sorted((set(STEP_DEP_REF_RE.findall("\n".join(blk))) - own_app_ids) - pre_gen_ids)
            if missing_deps:
                raise UpgradeError(
                    f"cannot preserve GitHub App token step ordering/dependencies ({', '.join(missing_deps)}) in job {job_id!r} of {rel_path}; reconcile manually",
                    config_valid=True,
                )
        ins = first_e if after_checkout else first_s
        injected: list[str] = []
        selected_blocks = [
            (s_ind, blk)
            for s_ind, blk in blocks
            if allowed_app_step_scopes is None
            or f"job:{job_id}/step:{_step_id(blk) or _step_name(blk) or APP_TOKEN_ACTION}" in allowed_app_step_scopes
        ]
        for idx_b, (s_ind, blk) in enumerate(selected_blocks):
            if overrides is not None:
                step_label = _step_id(blk) or _step_name(blk) or APP_TOKEN_ACTION
                overrides.append({
                    "path": rel_path,
                    "kind": "github_app_token_step",
                    "scope": f"job:{job_id}/step:{step_label}",
                    "field": "step",
                    "preserved": "custom_app_token_step",
                    "displaced": "<absent>",
                })
            if after_checkout and idx_b == 0 and ins < len(gen_lines) and not gen_lines[ins].strip():
                injected.append("")
            elif idx_b > 0:
                injected.append("")
            injected.extend(_reindent(blk, t_ind - s_ind))
        if selected_blocks and not after_checkout:
            injected.append("")
        post_spans = gen_spans[1:] if after_checkout else gen_spans
        step_rewrites = _preserve_job_step_token_bindings(
            ex_non_token,
            post_spans,
            gen_lines,
            rel_path,
            job_id,
            overrides=overrides,
            allowed_token_bindings=allowed_token_bindings,
        )
        for s, e, new_blk in sorted(step_rewrites, key=lambda item: item[0], reverse=True):
            gen_lines[s:e] = new_blk
        if injected:
            gen_lines[ins:ins] = injected
    result = "\n".join(gen_lines) + nl
    _verify_yaml_token_bindings_preserved(
        ex_yaml_tokens,
        result,
        rel_path,
        allowed_token_bindings=allowed_token_bindings,
    )
    _check_workflow_with_tokens(existing, result, rel_path)
    return result, True


def _parse_permissions_value_stdlib(dedented: Sequence[str], rel_path: str, label: str) -> Any:
    if not dedented or not (m := PERMISSIONS_KEY_RE.match(dedented[0].strip())):
        raise UpgradeError(f"malformed {label} permissions block in {rel_path}", config_valid=True)
    rhs = _strip_yaml_comment(m.group(1)).strip()
    rest = [ln for ln in dedented[1:] if ln.strip() and not ln.strip().startswith("#")]
    if rhs:
        if rest:
            raise UpgradeError(f"malformed {label} permissions block in {rel_path}", config_valid=True)
        if rhs.startswith("{") and rhs.endswith("}"):
            inner = rhs[1:-1].strip()
            if not inner:
                return {}
            out: dict[str, str] = {}
            for pair in inner.split(","):
                k_raw, sep, v_raw = pair.partition(":")
                if not sep:
                    raise UpgradeError(f"malformed {label} permissions block in {rel_path}", config_valid=True)
                out[_unquote_yaml_value(k_raw)] = _unquote_yaml_value(v_raw)
            return out
        return _unquote_yaml_value(rhs)
    if not rest:
        raise UpgradeError(f"malformed {label} permissions value in {rel_path}", config_valid=True)
    out = {}
    expected_ind: int | None = None
    for ln in rest:
        ind = len(ln) - len(ln.lstrip(" "))
        if ind <= 0:
            raise UpgradeError(f"malformed {label} permissions block in {rel_path}", config_valid=True)
        if expected_ind is None:
            expected_ind = ind
        elif ind != expected_ind:
            raise UpgradeError(f"malformed {label} permissions block in {rel_path}", config_valid=True)
        entry_m = re.fullmatch(r"""\s*(?:'([^']+)'|"([^"]+)"|([^:\s]+))\s*:\s*(.+)""", ln)
        if not entry_m:
            raise UpgradeError(f"malformed {label} permissions block in {rel_path}", config_valid=True)
        k = entry_m.group(1) if entry_m.group(1) is not None else (entry_m.group(2) if entry_m.group(2) is not None else entry_m.group(3))
        out[k] = _unquote_yaml_value(entry_m.group(4))
    return out


def _parse_permissions_value(blk: Sequence[str], rel_path: str, label: str) -> Any:
    dedented = _reindent(blk, -(len(blk[0]) - len(blk[0].lstrip(" "))))
    yaml_mod = _load_yaml_module()
    if yaml_mod is not None:
        try:
            parsed = _safe_load_yaml(yaml_mod, "\n".join(dedented))
        except yaml_mod.YAMLError as exc:
            raise UpgradeError(f"malformed {label} permissions block in {rel_path}: {_format_yaml_error_safe(exc)}", config_valid=True) from exc
        if not isinstance(parsed, Mapping) or set(parsed.keys()) != {"permissions"}:
            raise UpgradeError(f"malformed {label} permissions block in {rel_path}", config_valid=True)
        val = parsed["permissions"]
    else:
        val = _parse_permissions_value_stdlib(dedented, rel_path, label)
    if isinstance(val, str):
        if val not in VALID_PERMISSION_SCALARS:
            raise UpgradeError(f"invalid {label} permissions value {val!r} in {rel_path}", config_valid=True)
        return val
    if isinstance(val, Mapping):
        norm: dict[str, str] = {}
        for k, v in val.items():
            if not isinstance(k, str) or not PERMISSION_SCOPE_RE.fullmatch(k) or not isinstance(v, str) or v not in VALID_PERMISSION_LEVELS:
                raise UpgradeError(f"invalid {label} permission entry {k!r}: {v!r} in {rel_path}", config_valid=True)
            norm[k] = v
        return norm
    raise UpgradeError(f"malformed {label} permissions value in {rel_path}", config_valid=True)


def _parse_workflow_permissions(
    lines: Sequence[str],
) -> tuple[tuple[int, int, int] | None, bool, dict[str, tuple[int, int, int]], dict[str, tuple[int, int]], dict[str, int], set[str], int, int, bool]:
    """Parse top-level and per-job `permissions:` spans plus job bounds, ambiguity, and unparsed flags."""
    top_perm: tuple[int, int, int] | None = None
    top_dup = False
    job_perms: dict[str, tuple[int, int, int]] = {}
    job_bounds: dict[str, tuple[int, int]] = {}
    job_child_inds: dict[str, int] = {}
    ambiguous: set[str] = set()
    unparsed_job = False
    idx, jobs_line, jobs_count = 0, -1, 0
    in_jobs, jobs_ind, job_key_ind = False, -1, -1
    cur_job: str | None = None
    cur_job_start, job_child_ind = -1, -1
    in_steps, steps_ind = False, -1

    def _close_job(end_idx: int) -> None:
        nonlocal cur_job, cur_job_start, job_child_ind, in_steps, steps_ind
        if cur_job is not None and cur_job not in job_bounds:
            job_bounds[cur_job] = (cur_job_start, end_idx)
            job_child_inds[cur_job] = job_child_ind if job_child_ind > job_key_ind else (job_key_ind + 2)
        cur_job, cur_job_start, job_child_ind, in_steps, steps_ind = None, -1, -1, False, -1

    while idx < len(lines):
        ln = lines[idx]
        stripped = ln.strip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue
        cur_ind = len(ln) - len(ln.lstrip(" "))
        if in_jobs and cur_ind <= jobs_ind:
            _close_job(idx)
            in_jobs = False
        if not in_jobs:
            if cur_ind == 0 and PERMISSIONS_KEY_RE.match(stripped):
                end, next_idx = _capture_yaml_block(lines, idx, 0)
                if top_perm is not None:
                    top_dup = True
                else:
                    top_perm = (0, idx, end)
                idx = next_idx
                continue
            if cur_ind == 0 and JOBS_KEY_RE.match(stripped):
                in_jobs, jobs_ind, job_key_ind = True, 0, -1
                if jobs_line < 0:
                    jobs_line = idx
                jobs_count += 1
            idx += 1
            continue
        if in_steps and (cur_ind < steps_ind or (cur_ind == steps_ind and not re.match(r"^-\s+", stripped))):
            in_steps = False
        if job_key_ind < 0:
            job_key_ind = cur_ind
        if cur_ind == job_key_ind:
            _close_job(idx)
            if m := JOB_KEY_RE.match(ln):
                job_id = m.group(2) or m.group(3) or m.group(4)
                if job_id in job_bounds or job_id == cur_job:
                    ambiguous.add(job_id)
                cur_job, cur_job_start = job_id, idx
            else:
                unparsed_job = True
            idx += 1
            continue
        if cur_job is None or cur_ind < job_key_ind:
            idx += 1
            continue
        if job_child_ind < 0:
            job_child_ind = cur_ind
        if cur_ind == job_child_ind and PERMISSIONS_KEY_RE.match(stripped):
            end, next_idx = _capture_yaml_block(lines, idx, cur_ind)
            if cur_job in job_perms:
                ambiguous.add(cur_job)
            else:
                job_perms[cur_job] = (cur_ind, idx, end)
            idx = next_idx
            continue
        if cur_ind == job_child_ind and STEPS_KEY_RE.match(stripped):
            in_steps, steps_ind, idx = True, cur_ind, idx + 1
            continue
        if in_steps and (m := re.match(r"^(\s+)-\s+", ln)):
            _, idx = _capture_yaml_block(lines, idx, len(m.group(1)))
            continue
        idx += 1

    _close_job(len(lines))
    return top_perm, top_dup, job_perms, job_bounds, job_child_inds, ambiguous, jobs_line, jobs_count, unparsed_job


def _format_perm_value(val: Any) -> str:
    if isinstance(val, Mapping):
        return json.dumps(dict(sorted(val.items())), sort_keys=True)
    return str(val)


_LEGACY_GATE_PERMISSIONS_MAP = {"actions": "read", "contents": "read", "issues": "write", "pull-requests": "write", "statuses": "write"}
_P2_GATE_PERMISSIONS_MAP = {**_LEGACY_GATE_PERMISSIONS_MAP, "checks": "read"}


def _preserve_workflow_permissions(
    existing: str,
    generated: str,
    rel_path: str,
    overrides: list[dict[str, str]] | None = None,
    *,
    allowed_scopes: set[str] | None = None,
    allow_removed: bool = False,
    baseline_top_perms: Any = None,
) -> tuple[str, bool]:
    ex_lines = existing.splitlines()
    gen_lines, nl = generated.splitlines(), ("\n" if generated.endswith("\n") else "")
    ex_top, ex_top_dup, ex_jperms, ex_jbounds, _, ex_ambig, _, ex_jcnt, ex_unparsed = _parse_workflow_permissions(ex_lines)
    gen_top, gen_top_dup, gen_jperms, gen_jbounds, gen_jchild, gen_ambig, gen_jline, gen_jcnt, gen_unparsed = _parse_workflow_permissions(gen_lines)
    if ex_top_dup or gen_top_dup:
        raise UpgradeError(f"ambiguous duplicate top-level permissions block in {rel_path}; review manually", config_valid=True)
    if existing.strip():
        yaml_mod = _load_yaml_module()
        if yaml_mod is not None:
            try:
                ex_yaml = _safe_load_yaml(yaml_mod, existing)
            except yaml_mod.YAMLError as exc:
                raise UpgradeError(f"cannot parse existing workflow YAML in {rel_path}: {_format_yaml_error_safe(exc)}", config_valid=True) from exc
            if not isinstance(ex_yaml, Mapping):
                raise UpgradeError(f"cannot parse existing workflow mapping in {rel_path}; review manually", config_valid=True)
            if "permissions" in ex_yaml and ex_top is None:
                raise UpgradeError(f"cannot cleanly parse top-level permissions in {rel_path}; review manually", config_valid=True)
            if "jobs" in ex_yaml:
                raw_jobs = ex_yaml["jobs"]
                if not isinstance(raw_jobs, Mapping) or ex_jcnt != 1 or ex_unparsed or set(map(str, raw_jobs.keys())) != set(ex_jbounds.keys()):
                    raise UpgradeError(f"cannot cleanly parse jobs mapping in {rel_path}; review manually", config_valid=True)
                for jid, jbody in raw_jobs.items():
                    if isinstance(jbody, Mapping) and "permissions" in jbody and str(jid) not in ex_jperms:
                        raise UpgradeError(f"cannot cleanly parse permissions for job {jid!r} in {rel_path}; review manually", config_valid=True)
        elif ex_unparsed or re.search(r"""(?m)^(?:jobs|"jobs"|'jobs')[ \t]*:[ \t]*[^#\s]""", existing):
            raise UpgradeError(f"cannot cleanly parse jobs mapping in {rel_path}; review manually", config_valid=True)
    if gen_unparsed:
        raise UpgradeError(f"cannot cleanly parse generated jobs mapping in {rel_path}; review manually", config_valid=True)

    if allowed_scopes is None and not allow_removed and existing.strip():
        if gen_top is not None and ex_top is None:
            raise UpgradeError(
                f"cannot restore removed permissions: block in top-level of {rel_path}; reconcile manually or pass --replace-workflows",
                config_valid=True,
            )
        if missing_job_perms := sorted(
            job_id for job_id in gen_jperms if job_id in ex_jbounds and job_id not in ex_jperms
        ):
            scopes = ", ".join(f"job:{jid}" for jid in missing_job_perms)
            raise UpgradeError(
                f"cannot restore removed permissions: block in {scopes} of {rel_path}; reconcile manually or pass --replace-workflows",
                config_valid=True,
            )

    def _grants_contents_write(val: Any) -> bool:
        return val == "write-all" or (isinstance(val, Mapping) and val.get("contents") == "write")

    edits: list[tuple[int, int, list[str]]] = []
    if ex_top is not None and (allowed_scopes is None or "top-level" in allowed_scopes):
        ex_ind, ex_s, ex_e = ex_top
        ex_blk = ex_lines[ex_s:ex_e]
        ex_val = _parse_permissions_value(ex_blk, rel_path, "top-level")
        if gen_top is not None:
            gen_ind, gen_s, gen_e = gen_top
            gen_val = _parse_permissions_value(gen_lines[gen_s:gen_e], rel_path, "top-level")
            if ex_val != gen_val:
                if (
                    rel_path == ".github/workflows/code-mower-gate.yml"
                    and isinstance(ex_val, Mapping)
                    and isinstance(gen_val, Mapping)
                    and isinstance(baseline_top_perms, Mapping)
                    and baseline_top_perms.get("checks") == "read"
                    and dict(ex_val) == _P2_GATE_PERMISSIONS_MAP
                    and dict(gen_val) == _LEGACY_GATE_PERMISSIONS_MAP
                ):
                    pass
                else:
                    merged_val: Any = ex_val
                    repl_blk = _reindent(ex_blk, gen_ind - ex_ind)
                    if isinstance(ex_val, Mapping) and isinstance(gen_val, Mapping) and isinstance(baseline_top_perms, Mapping):
                        merged_map = dict(ex_val)
                        for perm_k, perm_v in gen_val.items():
                            if (perm_k not in baseline_top_perms and perm_k not in merged_map) or (
                                perm_k in baseline_top_perms and merged_map.get(perm_k) == baseline_top_perms.get(perm_k)
                            ):
                                merged_map[perm_k] = perm_v
                        if merged_map != dict(ex_val):
                            merged_val = merged_map
                            repl_blk = [" " * gen_ind + "permissions:"] + [" " * (gen_ind + 2) + f"{pk}: {pv}" for pk, pv in sorted(merged_map.items())]
                    if (
                        rel_path == ".github/workflows/local-audit-publication.yml"
                        and isinstance(gen_val, Mapping)
                        and gen_val.get("contents") == "write"
                        and not _grants_contents_write(merged_val)
                    ):
                        pub_job_grants = False
                        if "publish" in ex_jperms and (allowed_scopes is None or "job:publish" in allowed_scopes):
                            _, ps, pe = ex_jperms["publish"]
                            pub_job_grants = _grants_contents_write(_parse_permissions_value(ex_lines[ps:pe], rel_path, "job 'publish'"))
                        if not pub_job_grants:
                            raise UpgradeError(
                                f"cannot cleanly preserve custom top-level permissions in {rel_path} without contents: write (required for 1-job labeler dispatch); review manually",
                                config_valid=True,
                            )
                    if overrides is not None:
                        overrides.append({
                            "path": rel_path,
                            "kind": "workflow_permissions",
                            "scope": "top-level",
                            "field": "permissions",
                            "preserved": _format_perm_value(merged_val),
                            "displaced": _format_perm_value(gen_val),
                        })
                    edits.append((gen_s, gen_e, repl_blk))
        else:
            if gen_jline < 0:
                raise UpgradeError(f"cannot place custom top-level permissions in {rel_path} (no jobs block); review manually", config_valid=True)
            if overrides is not None:
                overrides.append({
                    "path": rel_path,
                    "kind": "workflow_permissions",
                    "scope": "top-level",
                    "field": "permissions",
                    "preserved": _format_perm_value(ex_val),
                    "displaced": "<absent>",
                })
            prefix = [""] if (gen_jline > 0 and gen_lines[gen_jline - 1].strip()) else []
            edits.append((gen_jline, gen_jline, prefix + _reindent(ex_blk, -ex_ind) + [""]))

    if ex_jperms:
        if ex_jcnt != 1 or gen_jcnt != 1:
            raise UpgradeError(f"ambiguous jobs block while preserving job permissions in {rel_path}; review manually", config_valid=True)
        for job_id, (ex_ind, ex_s, ex_e) in ex_jperms.items():
            if allowed_scopes is not None and f"job:{job_id}" not in allowed_scopes:
                continue
            ex_blk = ex_lines[ex_s:ex_e]
            ex_val = _parse_permissions_value(ex_blk, rel_path, f"job {job_id!r}")
            if job_id in ex_ambig or job_id in gen_ambig or job_id not in gen_jbounds:
                raise UpgradeError(f"cannot cleanly preserve custom permissions for job {job_id!r} in {rel_path} (missing or ambiguous target job); review manually", config_valid=True)
            if job_id in gen_jperms:
                gen_ind, gen_s, gen_e = gen_jperms[job_id]
                gen_val = _parse_permissions_value(gen_lines[gen_s:gen_e], rel_path, f"job {job_id!r}")
                if ex_val != gen_val:
                    if overrides is not None:
                        overrides.append({
                            "path": rel_path,
                            "kind": "workflow_permissions",
                            "scope": f"job:{job_id}",
                            "field": "permissions",
                            "preserved": _format_perm_value(ex_val),
                            "displaced": _format_perm_value(gen_val),
                        })
                    edits.append((gen_s, gen_e, _reindent(ex_blk, gen_ind - ex_ind)))
            else:
                if (
                    rel_path == ".github/workflows/local-audit-publication.yml"
                    and job_id == "publish"
                    and gen_top is not None
                    and not _grants_contents_write(ex_val)
                ):
                    gen_top_val = _parse_permissions_value(gen_lines[gen_top[1]:gen_top[2]], rel_path, "top-level")
                    if isinstance(gen_top_val, Mapping) and gen_top_val.get("contents") == "write":
                        raise UpgradeError(
                            f"cannot cleanly preserve custom permissions for job {job_id!r} in {rel_path} without contents: write (required for 1-job labeler dispatch); review manually",
                            config_valid=True,
                        )
                if overrides is not None:
                    overrides.append({
                        "path": rel_path,
                        "kind": "workflow_permissions",
                        "scope": f"job:{job_id}",
                        "field": "permissions",
                        "preserved": _format_perm_value(ex_val),
                        "displaced": "<absent>",
                    })
                ins = gen_jbounds[job_id][0] + 1
                edits.append((ins, ins, _reindent(ex_blk, gen_jchild[job_id] - ex_ind)))

    if not edits:
        return generated, False
    for s, e, new_blk in sorted(edits, key=lambda item: item[0], reverse=True):
        gen_lines[s:e] = new_blk
    return "\n".join(gen_lines) + nl, True


def _is_wrapper_path(rel_path: str, entry: Mapping[str, Any]) -> bool:
    return (
        rel_path.startswith("tools/")
        and rel_path != cm_migration.STANDALONE_PIN_RELATIVE_PATH
        and entry.get("source") != "product-support-helper"
        and (
            entry.get("source") in {
                "product-support-wrapper",
                "product-support-status-report",
                "lane-mac-runner-script-template",
                "lineage-producer",
                "lane-config-template",
            }
            or rel_path.endswith(".sh")
            or rel_path.startswith("tools/lanes/")
        )
    )


def _is_lane_doc_path(rel_path: str) -> bool:
    return rel_path.startswith("docs/lanes/") and rel_path.endswith(".md")


def _parse_lane_readme_builders(readme_text: str, init_mod: Any) -> tuple[str, ...]:
    lanes: list[str] = []
    for m in LANE_README_ROW_RE.finditer(readme_text):
        try:
            lanes.append(init_mod._canonical_builder_lane(m.group(2)))
        except cm_config.ConfigError:
            pass
    return tuple(dict.fromkeys(lanes))


def _find_lane_readme_table_span(text: str) -> tuple[int, int] | None:
    lines = text.splitlines(keepends=True)
    matches: list[tuple[int, int]] = []
    i = 0
    while i < len(lines):
        if lines[i].lstrip().startswith("|") and i + 1 < len(lines) and LANE_TABLE_SEP_RE.match(lines[i + 1].strip()):
            start = i
            end = i + 2
            while end < len(lines) and lines[end].lstrip().startswith("|"):
                end += 1
            block = "".join(lines[start:end])
            header_l = lines[start].lower()
            if LANE_README_ROW_RE.search(block) or ("builder label" in header_l and "dispatch label" in header_l):
                matches.append((start, end))
            i = end
        else:
            i += 1
    return matches[0] if len(matches) == 1 else None


def _reconcile_lane_readme_table(
    existing: str,
    rendered: str,
    effective_builders: Sequence[str],
    init_mod: Any,
    rel_path: str,
    *,
    canonical_rows_for_lanes: Callable[[tuple[str, ...]], dict[str, str]] | None = None,
) -> tuple[str, bool]:
    existing_lf = existing.replace("\r\n", "\n")
    rendered_lf = rendered.replace("\r\n", "\n")
    existing_builders = _parse_lane_readme_builders(existing_lf, init_mod)
    target_builders = tuple(dict.fromkeys(init_mod._canonical_builder_lane(b) for b in effective_builders))
    if set(existing_builders) == set(target_builders):
        return existing, False
    ex_span = _find_lane_readme_table_span(existing_lf)
    gen_span = _find_lane_readme_table_span(rendered_lf)
    if ex_span is None or gen_span is None:
        raise UpgradeError(
            f"cannot reconcile builder lane table in {rel_path}; update it manually or pass --replace-docs",
            config_valid=True,
        )
    ex_lines = existing_lf.splitlines(keepends=True)
    gen_lines = rendered_lf.splitlines(keepends=True)
    ex_s, ex_e = ex_span
    gen_s, gen_e = gen_span
    ex_table_rows = [ln.strip() for ln in ex_lines[ex_s:ex_e] if ln.strip()]
    gen_table_rows = [ln.strip() for ln in gen_lines[gen_s:gen_e] if ln.strip()]
    if len(ex_table_rows) < 2 or len(gen_table_rows) < 2 or ex_table_rows[0] != gen_table_rows[0]:
        return existing, False
    expected_pipes = gen_table_rows[0].count("|")
    if ex_table_rows[1].count("|") != expected_pipes:
        return existing, False
    gen_row_by_lane: dict[str, str] = {}
    for row in gen_table_rows[2:]:
        if m := LANE_README_ROW_RE.match(row):
            try:
                gen_row_by_lane[init_mod._canonical_builder_lane(m.group(2))] = row
            except cm_config.ConfigError:
                pass
    removed_lanes = tuple(dict.fromkeys(lane for lane in existing_builders if lane not in gen_row_by_lane))
    removed_row_by_lane = canonical_rows_for_lanes(removed_lanes) if (removed_lanes and canonical_rows_for_lanes is not None) else {}
    for row in ex_table_rows[2:]:
        m = LANE_README_ROW_RE.match(row)
        if not m or row.count("|") != expected_pipes:
            return existing, False
        try:
            lane = init_mod._canonical_builder_lane(m.group(2))
        except cm_config.ConfigError:
            return existing, False
        expected_row = gen_row_by_lane.get(lane) or removed_row_by_lane.get(lane)
        if expected_row is None or row != expected_row:
            return existing, False
    gen_table = list(gen_lines[gen_s:gen_e])
    if gen_table and not gen_table[-1].endswith("\n") and ex_e < len(ex_lines):
        gen_table[-1] += "\n"
    spliced = "".join([*ex_lines[:ex_s], *gen_table, *ex_lines[ex_e:]])
    if set(_parse_lane_readme_builders(spliced, init_mod)) != set(target_builders):
        raise UpgradeError(
            f"cannot reconcile builder lane table in {rel_path}; update it manually or pass --replace-docs",
            config_valid=True,
        )
    return spliced, True


def _atomic_write(repo_root: Path, rel_path: str, text: str, mode: int) -> None:
    target = _validate_managed_path(repo_root, rel_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=target.parent, prefix=".code-mower-upgrade-", suffix=".tmp", delete=False) as f:
            tmp_path = Path(f.name)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, mode)
        if target.is_symlink():
            raise UpgradeError(f"refusing symlink at managed path: {rel_path}", config_valid=True)
        os.replace(tmp_path, target)
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def _validate_preserved_mac_runner_script(existing: str, rendered: str, entry: Mapping[str, Any], rel_path: str) -> None:
    expected = {p.strip() for p in str(entry.get("lane_mac_runner_allowed_case") or "").split("|") if p.strip()}
    if expected:
        m = MAC_RUNNER_ALLOWED_CASE_RE.search(existing)
        if not m:
            raise UpgradeError(
                f"customized {rel_path} does not declare allowed lanes for selected builders ({', '.join(sorted(expected))}); pass --replace-wrappers or update {rel_path}",
                config_valid=True,
            )
        allowed = {p.strip().strip("'\"") for p in m.group(1).split("|") if p.strip()}
        if missing := sorted(expected - allowed):
            raise UpgradeError(
                f"customized {rel_path} does not allow selected builder lane(s): {', '.join(missing)}; pass --replace-wrappers or update {rel_path}",
                config_valid=True,
            )
    drifted_vars: list[str] = []
    for var in MAC_RUNNER_POLICY_VARS:
        assign_re = re.compile(rf"(?m)^[ \t]*{re.escape(var)}=([^\n]+)")
        expected_vals = [v.rstrip() for v in assign_re.findall(rendered)]
        if not expected_vals:
            continue
        actual_vals = [v.rstrip() for v in assign_re.findall(existing)]
        if actual_vals != expected_vals:
            drifted_vars.append(var)
    if drifted_vars:
        raise UpgradeError(
            f"customized {rel_path} has drifted policy setting(s) ({', '.join(drifted_vars)}) relative to current code-mower.yml; reconcile manually or pass --replace-wrappers",
            config_valid=True,
        )


def _resolve_template_source_root(init_mod: Any, repo_root: Path) -> Path:
    pkg_root = Path(init_mod.__file__).resolve().parent
    checkout_root = pkg_root.parent.parent
    if (
        checkout_root != repo_root
        and (checkout_root / "pyproject.toml").is_file()
        and (checkout_root / "src" / "code_mower" / "templates").is_dir()
    ):
        return checkout_root
    return pkg_root


def _effective_update_mode(existing_mode: int, target_mode: int) -> int:
    perms = existing_mode & 0o777
    if target_mode & stat.S_IXUSR:
        exec_bits = stat.S_IXUSR | ((perms & 0o444) >> 2)
        return perms | exec_bits
    return perms & ~0o111


def _repair_mode(repo_root: Path, rel_path: str, target_mode: int) -> None:
    target = _validate_managed_path(repo_root, rel_path)
    cur_mode = stat.S_IMODE(target.stat().st_mode)
    os.chmod(target, _effective_update_mode(cur_mode, target_mode))


def _extract_workflow_support_paths(text: str) -> set[str]:
    paths: set[str] = set()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        cleaned = _strip_yaml_comment(line)
        for rx in (
            WORKFLOW_SUPPORT_PATH_RE,
            WORKFLOW_REPO_SCRIPT_PATH_RE,
            WORKFLOW_INVOKED_REL_PATH_RE,
            WORKFLOW_INVOKED_ROOT_SCRIPT_RE,
        ):
            for m in rx.finditer(cleaned):
                paths.add(m.group(1))
    return paths


def _merge_summary_lines(
    existing: str,
    generated_items: Sequence[str],
    *,
    extra_items: Sequence[str] = (),
) -> tuple[str, bool]:
    gen_list = [str(item).strip() for item in generated_items if str(item).strip()]
    gen_set = set(gen_list)
    existing_extra = {
        stripped
        for line in existing.splitlines()
        if (stripped := line.strip()) and not stripped.startswith("#") and stripped not in gen_set
    }
    override_extra = {str(item).strip() for item in extra_items if str(item).strip() and str(item).strip() not in gen_set}
    extra = sorted(existing_extra | override_extra)
    return "\n".join([*gen_list, *extra]) + "\n", bool(extra)


def _count_diff_lines(existing: str, rendered: str) -> tuple[int, int]:
    if existing == rendered:
        return 0, 0
    diff_lines = list(difflib.unified_diff(existing.splitlines(True), rendered.splitlines(True), lineterm="\n", n=0))
    body = diff_lines[2:]
    return sum(ln.startswith("+") for ln in body), sum(ln.startswith("-") for ln in body)


def _detect_obsolete_managed_workflows(
    repo_root: Path,
    planned_paths: set[str],
    source_root: Path,
    pkg_root: Path,
    init_mod: Any,
    loaded_cfg: Mapping[str, Any],
) -> list[str]:
    wf_dir = repo_root / ".github" / "workflows"
    if (repo_root / ".github").is_symlink() or wf_dir.is_symlink() or not wf_dir.is_dir():
        return []
    known_stems: set[str] = {
        "audit-label-cleanup",
        "blind-review-artifacts-dry-run",
        "builder-lineage-producer",
        "builder-provenance",
        "code-mower-agent-pr-labeler",
        "code-mower-blind-review-artifacts-dry-run",
        "code-mower-fix-round-dispatch",
        "code-mower-gate",
        "code-mower-gate-health",
        "dispatch-lanes",
        "lane-mac-runner",
        "local-audit-publication",
        "local-audit-request",
        "local-cli-audit",
        "needs-owner-notify",
        "private-standalone-shadow",
        "review-clear-stale",
        "weekly-status",
    }
    for tmpl_dir in (
        pkg_root / "templates" / "workflows",
        source_root / "src" / "code_mower" / "templates" / "workflows",
        source_root / "templates" / "workflows",
    ):
        if tmpl_dir.is_dir():
            for tmpl in tmpl_dir.glob("*.yml.j2"):
                known_stems.add(tmpl.name[: -len(".yml.j2")])
    for attr in (
        "GATE_WORKFLOW_PATH",
        "GATE_HEALTH_WORKFLOW_PATH",
        "AGENT_PR_LABELER_WORKFLOW_PATH",
        "FIX_ROUND_DISPATCH_WORKFLOW_PATH",
        "BUILDER_DISPATCH_WORKFLOW_PATH",
        "LANE_MAC_RUNNER_WORKFLOW_PATH",
        "LOCAL_AUDIT_WORKFLOW_PATH",
        "AUDIT_PUBLICATION_WORKFLOW_PATH",
    ):
        val = getattr(init_mod, attr, None)
        if isinstance(val, str) and _is_github_workflow_path(val):
            known_stems.add(Path(val).stem)
    for extra_paths in (
        getattr(cm_migration, "SETUP_DRIFT_BUILDER_PATHS", ()),
        getattr(cm_migration, "SETUP_DRIFT_WORKFLOW_PATHS", ()),
    ):
        for p in extra_paths or ():
            if isinstance(p, str) and _is_github_workflow_path(p):
                known_stems.add(Path(p).stem)
    def _collect_cfg_workflow_stems(node: Any) -> None:
        if isinstance(node, str):
            cand = node.strip()
            if _is_github_workflow_path(cand):
                known_stems.add(Path(cand).stem)
        elif isinstance(node, Mapping):
            for val in node.values():
                _collect_cfg_workflow_stems(val)
        elif isinstance(node, (list, tuple)):
            for item in node:
                _collect_cfg_workflow_stems(item)

    _collect_cfg_workflow_stems(loaded_cfg)
    if isinstance(loaded_cfg.get("lanes"), Mapping):
        for lane_id in loaded_cfg["lanes"]:
            stem = str(lane_id).strip().replace("_", "-")
            if stem:
                known_stems.update({stem, f"{stem}-labeler", f"{stem}-bridge", f"{stem}-clear-stale"})
                for suffix in ("-audit", "-reviewer"):
                    if stem.endswith(suffix) and len(stem) > len(suffix):
                        known_stems.add(f"{stem[: -len(suffix)]}-clear-stale")
    def _has_cm_evidence(wf_path: Path) -> bool:
        try:
            body = wf_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return False
        return any(marker in body for marker in CODE_MOWER_WORKFLOW_MARKERS)

    planned_wf_paths = {p for p in planned_paths if _is_github_workflow_path(p)}
    planned_wf_stems = {Path(p).stem for p in planned_wf_paths}
    obsolete: list[str] = []
    for wf in sorted(p for p in wf_dir.iterdir() if p.suffix in {".yml", ".yaml"}):
        if wf.is_symlink() or not wf.is_file():
            continue
        rel = f".github/workflows/{wf.name}"
        if rel in planned_wf_paths or wf.stem in planned_wf_stems:
            continue
        if (wf.stem in known_stems or KNOWN_LANE_WORKFLOW_STEM_RE.fullmatch(wf.stem)) and _has_cm_evidence(wf):
            obsolete.append(rel)
    return obsolete


def _load_workflow_baselines(source_root: Path, pkg_root: Path) -> dict[str, Any]:
    for cand in (
        pkg_root / WORKFLOW_BASELINES_REL_PATH,
        source_root / "src" / "code_mower" / WORKFLOW_BASELINES_REL_PATH,
        source_root / WORKFLOW_BASELINES_REL_PATH,
    ):
        if not cand.is_file():
            continue
        try:
            data = json.loads(cand.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}
    return {}


def _apply_reverse_line_hunks(base_text: str, hunks: Sequence[Any]) -> str | None:
    lines = base_text.splitlines(keepends=True)
    out: list[str] = []
    cursor = 0
    for hunk in hunks:
        if not isinstance(hunk, list) or len(hunk) != 3:
            return None
        start, end, repl = hunk
        if (
            isinstance(start, bool)
            or isinstance(end, bool)
            or not isinstance(start, int)
            or not isinstance(end, int)
            or not isinstance(repl, list)
        ):
            return None
        if start < cursor or end < start or end > len(lines):
            return None
        if not all(isinstance(item, str) for item in repl):
            return None
        out.extend(lines[cursor:start])
        out.extend(repl)
        cursor = end
    out.extend(lines[cursor:])
    return "".join(out)


def _reconstruct_prior_workflow_templates(
    tmpl_name: str,
    current_raw_text: str,
    baselines: Mapping[str, Any],
) -> list[tuple[str, str]]:
    templates_map = baselines.get("templates") if isinstance(baselines, Mapping) else None
    chain = templates_map.get(tmpl_name) if isinstance(templates_map, Mapping) else None
    if not isinstance(chain, list):
        return []
    reconstructed: list[tuple[str, str]] = []
    cur_text = current_raw_text
    cur_sha = hashlib.sha256(cur_text.encode("utf-8")).hexdigest()
    for step in chain:
        if not isinstance(step, Mapping):
            break
        version = str(step.get("version") or "").strip()
        base_sha = str(step.get("base_sha256") or "")
        target_sha = str(step.get("target_sha256") or "")
        hunks = step.get("hunks")
        if not version or cur_sha != base_sha or not isinstance(hunks, list):
            break
        next_text = _apply_reverse_line_hunks(cur_text, hunks)
        if next_text is None:
            break
        next_sha = hashlib.sha256(next_text.encode("utf-8")).hexdigest()
        if next_sha != target_sha:
            break
        reconstructed.append((version, next_text))
        cur_text = next_text
        cur_sha = next_sha
    return reconstructed


def _render_workflow_template_text(
    init_mod: Any,
    raw_text: str,
    entry: Mapping[str, Any],
    *,
    prior_version: str | None = None,
    baselines: Mapping[str, Any] | None = None,
) -> str:
    src = str(entry.get("source") or "")
    if src == "shared-stale-label-template":
        supports_dispatch = 'CLEAR_STALE_LOCAL_REVIEW_DISPATCH_EVENT: ""' in raw_text
        return init_mod._render_stale_workflow_template(
            raw_text,
            lane=str(entry.get("stale_lane") or "devin"),
            local_audit_runner_enabled_var=str(
                entry.get("local_audit_runner_enabled_var")
                or "CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED"
            ),
            local_review_dispatch=bool(entry.get("local_review_dispatch")) and supports_dispatch,
            authors_env=str(entry.get("authors_env") or ""),
            author_exclusion_json=str(entry.get("author_exclusion_json") or '{"enabled":false}'),
            decision_authorities=str(entry.get("decision_authorities") or ""),
        )
    if init_mod._workflow_template_needs_render(src):
        render_entry: Mapping[str, Any] = entry
        if prior_version and isinstance(baselines, Mapping):
            fragments = baselines.get("fragments")
            ver_frags = fragments.get(prior_version) if isinstance(fragments, Mapping) else None
            if isinstance(ver_frags, Mapping):
                overrides = {
                    str(k): str(v)
                    for k, v in ver_frags.items()
                    if entry.get(k)
                }
                if overrides:
                    render_entry = {**entry, **overrides}
        if src == "code-mower-gate-workflow-template" and "def _lreq(" not in raw_text:
            try:
                raw_lanes = json.loads(str(render_entry.get("gate_lanes_json") or "[]"))
                if isinstance(raw_lanes, list):
                    legacy_lanes = init_mod._legacy_gate_lanes_payload(raw_lanes)
                    render_entry = {**render_entry, "gate_lanes_json": json.dumps(legacy_lanes, separators=(",", ":"), sort_keys=True)}
            except (TypeError, ValueError):
                pass
        if src == "trailer-comment-labeler-workflow-template" and prior_version and render_entry.get("trailer_lane") == "antigravity_cli":
            legacy_authors = ",".join(a for a in str(render_entry.get("bot_authors") or "").split(",") if a and a != "github-actions[bot]")
            render_entry = {**render_entry, "bot_authors": legacy_authors}
        if src == "code-mower-gate-workflow-template" and prior_version == "v1.11.0":
            v1110_ov: dict[str, Any] = {"p2_cap_enabled": True}
            if isinstance(entry.get("v1110_p2_cap_json"), str):
                v1110_ov["p2_cap_json"] = entry["v1110_p2_cap_json"]
            if isinstance(entry.get("v1110_workflow_run_workflows_yaml"), str):
                v1110_ov["workflow_run_workflows_yaml"] = entry["v1110_workflow_run_workflows_yaml"]
            render_entry = {**render_entry, **v1110_ov}
        if src == "agent-pr-labeler-workflow-template" and "rule_builder_labels" not in raw_text:
            try:
                rules = json.loads(str(render_entry.get("agent_pr_rules_json") or "[]"))
                if isinstance(rules, list):
                    prefix_only = [
                        rule
                        for rule in rules
                        if isinstance(rule, Mapping) and rule.get("branch_prefixes")
                    ]
                    render_entry = {
                        **render_entry,
                        "agent_pr_rules_json": json.dumps(
                            prefix_only,
                            separators=(",", ":"),
                            sort_keys=True,
                        ),
                    }
            except (TypeError, ValueError):
                pass
        rendered = init_mod._render_workflow_template(raw_text, render_entry)
        return rendered.replace(
            "__LOCAL_AUDIT_RUNNER_LABEL__",
            str(render_entry.get("local_audit_runner_label") or ""),
        )
    return raw_text


def _validate_existing_workflow_against_target(
    existing: str,
    target_rendered: str,
    *,
    rel_path: str,
    entry: Mapping[str, Any],
    source_root: Path,
    pkg_root: Path,
    replace_workflows: bool,
    builders_explicit: bool,
    default_env_vals: Mapping[str, str],
    default_crons: Mapping[str, str],
    migrated_pin_vals: Mapping[str, str],
    pin: str | None,
    template_raw_text: str | None = None,
    pre_sync_env: Mapping[Any, str] | None = None,
) -> None:
    if existing == target_rendered:
        return
    ex_jobs = _extract_workflow_jobs_and_uses(existing)
    gen_jobs = _extract_workflow_jobs_and_uses(target_rendered)
    if extra_jobs := sorted(jid for jid in ex_jobs if jid not in gen_jobs):
        raise UpgradeError(
            f"cannot overwrite custom workflow job(s) ({', '.join(extra_jobs)}) in {rel_path}; reconcile manually",
            config_valid=True,
        )
    from . import agent_rules as cm_agent_rules
    reusable_prefix = f"{cm_agent_rules.REUSABLE_GATE_WORKFLOW}@"
    is_thin_pin = entry.get("source") in {"thin-workflow-template", "thin-reusable-gate-caller"} and pin is not None
    if custom_job_uses := sorted(jid for jid, u in ex_jobs.items() if jid in gen_jobs and u != gen_jobs[jid] and not (is_thin_pin and isinstance(u, str) and isinstance(gen_jobs[jid], str) and u.startswith(reusable_prefix) and gen_jobs[jid].startswith(reusable_prefix))):
        raise UpgradeError(
            f"cannot overwrite custom job-level uses workflow in job(s) ({', '.join(custom_job_uses)}) of {rel_path}; reconcile manually",
            config_valid=True,
        )
    custom_uses = sorted(_extract_workflow_step_uses(existing) - _extract_workflow_step_uses(target_rendered))
    if custom_uses:
        raise UpgradeError(
            f"cannot overwrite custom workflow step uses action(s) ({', '.join(custom_uses)}) in {rel_path}; reconcile manually",
            config_valid=True,
        )
    if not replace_workflows:
        ex_step_with = _extract_workflow_step_with_maps(existing)
        gen_step_with = _extract_workflow_step_with_maps(target_rendered)
        custom_with_diffs: list[str] = []
        for (jid, uses_name, occ_idx), ex_w in sorted(ex_step_with.items()):
            if (jid, uses_name, occ_idx) not in gen_step_with:
                custom_with_diffs.append(f"{jid}:{uses_name}")
                continue
            gen_w = gen_step_with[(jid, uses_name, occ_idx)]
            bad_keys = sorted(k for k in (set(ex_w) | set(gen_w)) if ex_w.get(k) != gen_w.get(k))
            if bad_keys:
                custom_with_diffs.append(f"{jid}:{uses_name}({', '.join(bad_keys)})")
        if custom_with_diffs:
            raise UpgradeError(
                f"cannot overwrite custom step with: input(s) ({', '.join(custom_with_diffs)}) in {rel_path}; reconcile manually or pass --replace-workflows",
                config_valid=True,
            )
    custom_support_paths = sorted(_extract_workflow_support_paths(existing) - _extract_workflow_support_paths(target_rendered))
    if custom_support_paths:
        raise UpgradeError(
            f"cannot overwrite repository-specific workflow support path(s) ({', '.join(custom_support_paths)}) in {rel_path}; review manually",
            config_valid=True,
        )
    if not replace_workflows:
        ex_path_env = _extract_workflow_path_env_map(existing)
        gen_path_env = _extract_workflow_path_env_map(target_rendered)
        if custom_path_env := sorted(
            {
                *(
                    sk[3]
                    for sk, ex_val in ex_path_env.items()
                    if gen_path_env.get(sk) != ex_val
                    and not (
                        gen_path_env.get(sk) is not None
                        and sk[3] in default_env_vals
                        and ex_val == default_env_vals[sk[3]]
                        and gen_path_env[sk] != default_env_vals[sk[3]]
                    )
                ),
                *(sk[3] for sk in gen_path_env if sk not in ex_path_env),
            }
        ):
            raise UpgradeError(
                f"cannot overwrite workflow-specific path/report env override(s) ({', '.join(custom_path_env)}) in {rel_path}; reconcile manually or pass --replace-workflows",
                config_valid=True,
            )
    ex_wds = _extract_workflow_working_directories(existing)
    gen_wds = _extract_workflow_working_directories(target_rendered)
    if any(gen_wds.get(k) != v for k, v in ex_wds.items()):
        raise UpgradeError(
            f"cannot overwrite custom working-directory override(s) in {rel_path}; review manually",
            config_valid=True,
        )
    if not replace_workflows and ex_wds != gen_wds:
        raise UpgradeError(
            f"cannot overwrite custom working-directory override(s) in {rel_path}; reconcile manually or pass --replace-workflows",
            config_valid=True,
        )
    ex_runs_on = _extract_workflow_runs_on(existing)
    gen_runs_on = _extract_workflow_runs_on(target_rendered)
    if custom_runners := sorted(
        jid
        for jid in (set(ex_runs_on) | set(gen_runs_on))
        if (jid in ex_jobs or jid in ex_runs_on) and ex_runs_on.get(jid) != gen_runs_on.get(jid)
    ):
        raise UpgradeError(
            f"cannot overwrite custom runs-on runner selection in job(s) ({', '.join(custom_runners)}) of {rel_path}; reconcile manually",
            config_valid=True,
        )
    ex_extra_sa = _extract_workflow_standalone_env_map(existing)
    gen_extra_sa = _extract_workflow_standalone_env_map(target_rendered)
    custom_sa_keys = {
        k for k, vals in ex_extra_sa.items() if vals - gen_extra_sa.get(k, set())
    }
    ex_shell_sa = _extract_workflow_shell_standalone_assignments(existing)
    gen_shell_sa = _extract_workflow_shell_standalone_assignments(target_rendered)
    for k, vals in ex_shell_sa.items():
        diff_vals = vals - gen_shell_sa.get(k, set())
        if not diff_vals:
            continue
        if k in migrated_pin_vals and all(_unquote_yaml_value(v).strip() == migrated_pin_vals[k] for v in diff_vals):
            continue
        if k == STANDALONE_REF_KEY and pin is not None and all("$" not in _unquote_yaml_value(v) for v in diff_vals):
            continue
        custom_sa_keys.add(k)
    if custom_sa_keys:
        raise UpgradeError(
            f"cannot preserve workflow-local standalone setting(s) ({', '.join(sorted(custom_sa_keys))}) in {rel_path}; reconcile manually",
            config_valid=True,
        )
    if not replace_workflows:
        ex_all_env = _extract_workflow_all_env_map(existing)
        gen_all_env = _extract_workflow_all_env_map(target_rendered)
        custom_env_keys: set[str] = set()
        for sk, ex_val in ex_all_env.items():
            k = sk[3]
            if k in HANDLED_STANDALONE_ENV_KEYS or EXTRA_WORKFLOW_STANDALONE_KEY_RE.fullmatch(k):
                continue
            if k == "CODE_MOWER_BUILDER_LANES_JSON" and builders_explicit:
                continue
            gen_val = gen_all_env.get(sk)
            if gen_val == ex_val:
                continue
            if gen_val is not None and k in default_env_vals and ex_val == default_env_vals[k] and gen_val != default_env_vals[k]:
                continue
            if pre_sync_env is not None and gen_val is not None and ex_val == pre_sync_env.get(sk):
                continue
            custom_env_keys.add(k)
        for sk in gen_all_env:
            k = sk[3]
            if sk not in ex_all_env:
                if k not in HANDLED_STANDALONE_ENV_KEYS and not EXTRA_WORKFLOW_STANDALONE_KEY_RE.fullmatch(k):
                    custom_env_keys.add(k)
        if custom_env_keys:
            raise UpgradeError(
                f"cannot overwrite workflow env override(s) ({', '.join(sorted(custom_env_keys))}) in {rel_path}; reconcile manually or pass --replace-workflows",
                config_valid=True,
            )
        structural_diffs = _find_workflow_structural_diffs(
            existing,
            target_rendered,
            builders_explicit=builders_explicit,
            default_cron=default_crons.get(Path(rel_path).name),
        )
        is_thin_source = entry.get("source") in {"thin-workflow-template", "thin-reusable-gate-caller"}
        allowed_thin_diffs = {"on: trigger/schedule"} | ({"job 'gate' with", "job 'gate' secrets"} if is_thin_pin else set())
        if is_thin_source and set(structural_diffs) <= allowed_thin_diffs and (yaml_mod := _load_yaml_module()) is not None:
            try:
                ex_wf = _safe_load_yaml(yaml_mod, existing)
                gen_wf = _safe_load_yaml(yaml_mod, target_rendered)
            except yaml_mod.YAMLError:
                ex_wf = gen_wf = None
            ex_gate = ((ex_wf.get("jobs") or {}).get("gate") or {}) if isinstance(ex_wf, Mapping) else None
            gen_gate = ((gen_wf.get("jobs") or {}).get("gate") or {}) if isinstance(gen_wf, Mapping) else None
            if isinstance(ex_gate, dict) and isinstance(gen_gate, dict):
                ex_with, gen_with = ex_gate.get("with") or {}, gen_gate.get("with") or {}
                ex_sec, gen_sec = ex_gate.get("secrets") or {}, gen_gate.get("secrets") or {}
                with_ok = "job 'gate' with" not in structural_diffs or (
                    isinstance(ex_with, dict) and isinstance(gen_with, dict)
                    and {k: v for k, v in ex_with.items() if k != "runtime_ref"} == {k: v for k, v in gen_with.items() if k != "runtime_ref"}
                )
                default_checks_secret = "${{ secrets.CODE_MOWER_GATE_CHECKS_TOKEN }}"
                sec_ok = "job 'gate' secrets" not in structural_diffs or (
                    isinstance(ex_sec, dict) and isinstance(gen_sec, dict)
                    and ex_sec.get("CODE_MOWER_GATE_CHECKS_TOKEN") in {None, default_checks_secret}
                    and gen_sec.get("CODE_MOWER_GATE_CHECKS_TOKEN") in {None, default_checks_secret}
                    and {k: v for k, v in ex_sec.items() if k != "CODE_MOWER_GATE_CHECKS_TOKEN"} == {k: v for k, v in gen_sec.items() if k != "CODE_MOWER_GATE_CHECKS_TOKEN"}
                )
                on_ok = "on: trigger/schedule" not in structural_diffs
                if not on_ok:
                    ex_on = _normalize_on_value(ex_wf["on"] if "on" in ex_wf else ex_wf.get(True), builders_explicit=builders_explicit)
                    gen_on = _normalize_on_value(gen_wf["on"] if "on" in gen_wf else gen_wf.get(True), builders_explicit=builders_explicit)
                    discovered = {w for w in (entry.get("discovered_pr_ci_workflows") or ()) if isinstance(w, str)}
                    if (
                        isinstance(ex_on, dict) and isinstance(gen_on, dict)
                        and {k: v for k, v in ex_on.items() if k != "workflow_run"} == {k: v for k, v in gen_on.items() if k != "workflow_run"}
                        and isinstance(ex_on.get("workflow_run"), dict) and isinstance(gen_on.get("workflow_run"), dict)
                        and {k: v for k, v in ex_on["workflow_run"].items() if k != "workflows"} == {k: v for k, v in gen_on["workflow_run"].items() if k != "workflows"}
                    ):
                        ex_wfs = ex_on["workflow_run"].get("workflows")
                        gen_wfs = gen_on["workflow_run"].get("workflows")
                        if (
                            isinstance(ex_wfs, list) and isinstance(gen_wfs, list)
                            and all(isinstance(w, str) for w in (*ex_wfs, *gen_wfs))
                            and gen_wfs[:len(ex_wfs)] == ex_wfs
                            and set(gen_wfs[len(ex_wfs):]) <= discovered
                        ):
                            on_ok = True
                if with_ok and sec_ok and on_ok:
                    structural_diffs = []
        if structural_diffs:
            raise UpgradeError(
                f"cannot overwrite customized workflow configuration ({', '.join(structural_diffs)}) in {rel_path}; reconcile manually or pass --replace-workflows",
                config_valid=True,
            )
        ex_run_steps = _extract_workflow_run_steps(existing, migrated_pin_vals=migrated_pin_vals, pin=pin)
        gen_run_steps = _extract_workflow_run_steps(target_rendered, migrated_pin_vals=migrated_pin_vals, pin=pin)
        tmpl_run_steps: dict[tuple[str, str, int], str] | None = None
        modified_run_steps: list[str] = []
        for (jid, ident, occ), ex_body in sorted(ex_run_steps.items()):
            if (jid, ident, occ) in gen_run_steps and gen_run_steps[(jid, ident, occ)] == ex_body:
                continue
            if (jid, ident, occ) in gen_run_steps:
                if tmpl_run_steps is None:
                    if template_raw_text is not None:
                        tmpl_run_steps = _extract_template_run_steps_from_text(
                            template_raw_text,
                            migrated_pin_vals=migrated_pin_vals,
                            pin=pin,
                        )
                    else:
                        tmpl_run_steps = _load_template_run_steps(
                            source_root,
                            pkg_root,
                            entry,
                            migrated_pin_vals=migrated_pin_vals,
                            pin=pin,
                        )
                tmpl_body = tmpl_run_steps.get((jid, ident, occ))
                if tmpl_body is None:
                    for (tj, tid, tocc), tb in tmpl_run_steps.items():
                        if tj == jid and tocc == occ and _template_text_matches(tid, ident):
                            tmpl_body = tb
                            break
                if tmpl_body is not None and _template_text_matches(tmpl_body, ex_body):
                    continue
            modified_run_steps.append(f"{jid}:{ident}")
        for jid, ident, _occ in sorted(set(gen_run_steps) - set(ex_run_steps)):
            modified_run_steps.append(f"{jid}:{ident}")
        if modified_run_steps := sorted(set(modified_run_steps)):
            raise UpgradeError(
                f"cannot overwrite custom or modified run step(s) ({', '.join(modified_run_steps)}) in {rel_path}; reconcile manually or pass --replace-workflows",
                config_valid=True,
            )


def _override_scope_keys(
    overrides: Sequence[Mapping[str, str]],
) -> tuple[set[str], set[tuple[str, str]], set[str]]:
    perm_scopes = {str(ov["scope"]) for ov in overrides if ov.get("kind") == "workflow_permissions"}
    token_bindings = {
        (str(ov["scope"]), str(ov["field"]))
        for ov in overrides
        if ov.get("kind") == "token_binding"
    }
    app_scopes = {str(ov["scope"]) for ov in overrides if ov.get("kind") == "github_app_token_step"}
    return perm_scopes, token_bindings, app_scopes


def _legacy_omitted_empty_ci_p2_json(raw_p2: str) -> str | None:
    text = str(raw_p2 or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if isinstance(data, Mapping) and data.get("p2_round_limit") is not None:
        if data.get("ci_workflows") == []:
            return json.dumps({k: v for k, v in data.items() if k != "ci_workflows"}, separators=(",", ":"), sort_keys=True)
        if "ci_workflows" not in data:
            return json.dumps({**data, "ci_workflows": []}, separators=(",", ":"), sort_keys=True)
    return None


def _enabled_p2_cap_json_variants(existing: str, base_p2_json: str) -> tuple[str, ...]:
    variants = [base_p2_json]
    if legacy_empty := _legacy_omitted_empty_ci_p2_json(base_p2_json):
        variants.append(legacy_empty)
    found, ex_data = _extract_workflow_env_json(existing, "CODE_MOWER_P2_CAP_JSON")
    if found and isinstance(ex_data, Mapping):
        for seed in list(variants):
            try:
                base_data = json.loads(seed)
            except json.JSONDecodeError:
                base_data = None
            if isinstance(base_data, Mapping):
                raw_limit = ex_data.get("p2_round_limit")
                if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) and raw_limit >= 1:
                    patched = dict(base_data)
                    patched["p2_round_limit"] = raw_limit
                    variants.append(json.dumps(patched, separators=(",", ":"), sort_keys=True))
    return tuple(dict.fromkeys(variants))


def _disabled_p2_cap_json_variants(entry: Mapping[str, Any]) -> tuple[str, ...]:
    variants: list[str] = []
    raw_p2 = str(entry.get("p2_cap_json") or "").strip()
    if raw_p2:
        try:
            data = json.loads(raw_p2)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, Mapping):
            disabled = {k: v for k, v in data.items() if k != "ci_workflows"}
            disabled["p2_round_limit"] = None
            variants.append(json.dumps(disabled, separators=(",", ":"), sort_keys=True))
    variants.append("")
    return tuple(dict.fromkeys(variants))


def _match_prior_workflow_baseline(
    existing: str,
    *,
    rel_path: str,
    entry: Mapping[str, Any],
    init_mod: Any,
    source_root: Path,
    pkg_root: Path,
    baselines: Mapping[str, Any],
    replace_workflows: bool,
    builders_explicit: bool,
    default_env_vals: Mapping[str, str],
    default_crons: Mapping[str, str],
    migrated_pin_vals: Mapping[str, str],
    pin: str | None,
) -> tuple[str, list[dict[str, str]], Any] | None:
    tmpl_path = _resolve_workflow_template_path(source_root, pkg_root, entry)
    if tmpl_path is None:
        return None
    try:
        current_raw_text = tmpl_path.read_text(encoding="utf-8")
    except OSError:
        return None
    priors = _reconstruct_prior_workflow_templates(tmpl_path.name, current_raw_text, baselines)
    candidates: list[tuple[str, str, Mapping[str, Any], str | None]] = []
    if entry.get("source") == "code-mower-gate-workflow-template" and entry.get("p2_cap_enabled") is True:
        disabled_variants = _disabled_p2_cap_json_variants(entry)
        legacy_empty_cur = _legacy_omitted_empty_ci_p2_json(str(entry.get("p2_cap_json") or ""))
        legacy_empty_v1110 = _legacy_omitted_empty_ci_p2_json(str(entry.get("v1110_p2_cap_json") or ""))
        if legacy_empty_cur:
            candidates.append(("current-p2-legacy-empty-ci", current_raw_text, {**entry, "p2_cap_json": legacy_empty_cur}, None))
        if isinstance(entry.get("legacy_ref_p2_cap_json"), str):
            lref_wf_yaml = str(entry.get("legacy_ref_workflow_run_workflows_yaml") or entry.get("workflow_run_workflows_yaml") or '"Code Mower Local CLI Audits"')
            for lref_p2 in tuple(dict.fromkeys(v for v in (entry["legacy_ref_p2_cap_json"], _legacy_omitted_empty_ci_p2_json(entry["legacy_ref_p2_cap_json"])) if v)):
                candidates.append(("current-p2-legacy-ref-discovery", current_raw_text, {**entry, "p2_cap_json": lref_p2, "workflow_run_workflows_yaml": lref_wf_yaml}, None))
        for p2_json in disabled_variants:
            candidates.append((
                "current-p2-disabled",
                current_raw_text,
                {**entry, "p2_cap_enabled": False, "p2_cap_json": p2_json, "workflow_run_workflows_yaml": '"Code Mower Local CLI Audits"'},
                None,
            ))
        for prior_version, prior_raw in priors:
            candidates.append((prior_version, prior_raw, entry, prior_version))
            if prior_version == "v1.11.0":
                if legacy_empty_cur or legacy_empty_v1110:
                    legacy_entry = dict(entry)
                    if legacy_empty_cur:
                        legacy_entry["p2_cap_json"] = legacy_empty_cur
                    if legacy_empty_v1110:
                        legacy_entry["v1110_p2_cap_json"] = legacy_empty_v1110
                    candidates.append(("v1.11.0-p2-legacy-empty-ci", prior_raw, legacy_entry, prior_version))
                for p2_json in disabled_variants:
                    candidates.append((
                        "v1.11.0-p2-disabled",
                        prior_raw,
                        {**entry, "p2_cap_enabled": True, "p2_cap_json": p2_json, "workflow_run_workflows_yaml": '"Code Mower Local CLI Audits"', "v1110_p2_cap_json": p2_json, "v1110_workflow_run_workflows_yaml": '"Code Mower Local CLI Audits"'},
                        prior_version,
                    ))
    elif entry.get("source") == "code-mower-gate-workflow-template" and entry.get("p2_cap_enabled") is False:
        allow_inferred_limit = bool(entry.get("p2_round_limit_explicit_null"))
        if isinstance(entry.get("current_enabled_p2_cap_json"), str):
            cur_legacy_empty = _legacy_omitted_empty_ci_p2_json(entry["current_enabled_p2_cap_json"])
            cur_en_variants = (
                _enabled_p2_cap_json_variants(existing, entry["current_enabled_p2_cap_json"])
                if allow_inferred_limit
                else tuple(dict.fromkeys(v for v in (entry["current_enabled_p2_cap_json"], cur_legacy_empty) if v))
            )
            for p2_json in cur_en_variants:
                candidates.append(("current-p2-enabled", current_raw_text, {**entry, "p2_cap_enabled": True, "p2_cap_json": p2_json, "workflow_run_workflows_yaml": str(entry.get("current_enabled_workflow_run_workflows_yaml") or '"Code Mower Local CLI Audits"')}, None))
        if isinstance(entry.get("legacy_ref_p2_cap_json"), str):
            lref_wf_yaml = str(entry.get("legacy_ref_workflow_run_workflows_yaml") or '"Code Mower Local CLI Audits"')
            lref_en_variants = (
                _enabled_p2_cap_json_variants(existing, entry["legacy_ref_p2_cap_json"])
                if allow_inferred_limit
                else tuple(dict.fromkeys(v for v in (entry["legacy_ref_p2_cap_json"], _legacy_omitted_empty_ci_p2_json(entry["legacy_ref_p2_cap_json"])) if v))
            )
            for p2_json in lref_en_variants:
                candidates.append(("current-p2-legacy-ref-discovery", current_raw_text, {**entry, "p2_cap_enabled": True, "p2_cap_json": p2_json, "workflow_run_workflows_yaml": lref_wf_yaml}, None))
        for prior_version, prior_raw in priors:
            candidates.append((prior_version, prior_raw, entry, prior_version))
            if prior_version == "v1.11.0" and isinstance(entry.get("v1110_p2_cap_json"), str):
                v1110_legacy_empty = _legacy_omitted_empty_ci_p2_json(entry["v1110_p2_cap_json"])
                if allow_inferred_limit:
                    for p2_json in _enabled_p2_cap_json_variants(existing, entry["v1110_p2_cap_json"]):
                        if p2_json != entry["v1110_p2_cap_json"]:
                            candidates.append(("v1.11.0-p2-enabled-limit", prior_raw, {**entry, "p2_cap_enabled": True, "v1110_p2_cap_json": p2_json}, prior_version))
                elif v1110_legacy_empty:
                    candidates.append(("v1.11.0-p2-legacy-empty-ci", prior_raw, {**entry, "p2_cap_enabled": True, "v1110_p2_cap_json": v1110_legacy_empty}, prior_version))
                candidates.append(("v1.11.0-p2-disabled", prior_raw, {k: v for k, v in entry.items() if k not in {"v1110_p2_cap_json", "v1110_workflow_run_workflows_yaml"}}, prior_version))
    else:
        candidates = [(prior_version, prior_raw, entry, prior_version) for prior_version, prior_raw in priors]
        if entry.get("source") == "trailer-comment-labeler-workflow-template" and entry.get("trailer_lane") == "antigravity_cli":
            legacy_authors = ",".join(a for a in str(entry.get("bot_authors") or "").split(",") if a and a != "github-actions[bot]")
            if legacy_authors != str(entry.get("bot_authors") or ""):
                candidates.insert(0, ("v2.1.0-legacy-authors", current_raw_text, {**entry, "bot_authors": legacy_authors}, None))
    best_match: tuple[str, list[dict[str, str]], Any] | None = None
    for cand_label, prior_raw, cand_entry, prior_version in candidates:
        try:
            prior_base = _render_workflow_template_text(
                init_mod,
                prior_raw,
                cand_entry,
                prior_version=prior_version,
                baselines=baselines,
            )
        except (OSError, KeyError, ValueError):
            continue
        prior_overrides: list[dict[str, str]] = []
        try:
            candidate, _ = _preserve_workflow_permissions(
                existing,
                prior_base,
                rel_path,
                overrides=prior_overrides,
                allow_removed=replace_workflows,
            )
            if cand_entry.get("source") not in {"thin-workflow-template", "thin-reusable-gate-caller"}:
                candidate, _ = _preserve_github_app_token_step(
                    existing,
                    candidate,
                    rel_path,
                    overrides=prior_overrides,
                )
            _validate_existing_workflow_against_target(
                existing,
                candidate,
                rel_path=rel_path,
                entry=cand_entry,
                source_root=source_root,
                pkg_root=pkg_root,
                replace_workflows=replace_workflows,
                builders_explicit=builders_explicit,
                default_env_vals=default_env_vals,
                default_crons=default_crons,
                migrated_pin_vals=migrated_pin_vals,
                pin=pin,
                template_raw_text=prior_raw,
            )
        except UpgradeError:
            continue
        pb_lines = prior_base.splitlines()
        pb_top = _parse_workflow_permissions(pb_lines)[0]
        pb_top_perms = _parse_permissions_value(pb_lines[pb_top[1]:pb_top[2]], rel_path, "top-level") if pb_top is not None else None
        if not prior_overrides:
            return cand_label, prior_overrides, pb_top_perms
        if best_match is None or len(prior_overrides) < len(best_match[1]):
            best_match = (cand_label, prior_overrides, pb_top_perms)
    return best_match


def _split_pin_comment(raw: str, *, at_word_start: bool = True) -> tuple[str, str]:
    in_s, in_d, esc, at_word = False, False, False, at_word_start
    for idx, ch in enumerate(raw):
        if in_s or esc or in_d:
            in_s, in_d, esc, at_word = (in_s and ch != "'"), (in_d and (esc or ch != '"')), (not in_s and not esc and ch == "\\"), False
        elif ch == "\\":
            esc, at_word = True, False
        elif ch in ("'", '"'):
            in_s, in_d, at_word = (ch == "'"), (ch == '"'), False
        elif ch == "#" and at_word:
            return raw[:idx], raw[idx:]
        else:
            at_word = ch.isspace()
    return raw, ""


def _validate_standalone_pin_shell_lines(norm_pin: str, rel_path: str) -> None:
    err, key_re = f"unsupported shell syntax in {rel_path}; only simple single-line KEY=VALUE, export, and comment lines are supported", re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
    if any(ch in norm_pin for ch in "\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"):
        raise UpgradeError(f"unsupported non-LF line separator in {rel_path}")
    for ln in norm_pin.split("\n"):
        if not (code_ln := _split_pin_comment(ln)[0].strip()):
            continue
        if "=" not in code_ln:
            if code_ln.startswith(("export ", "export\t")) and (toks := code_ln.split()[1:]) and all(key_re.fullmatch(t) for t in toks):
                continue
            raise UpgradeError(err)
        key, _, raw_val = ln.partition("=")
        parsed_key = _parse_pin_assignment_key(key)
        if key != key.rstrip() or not parsed_key or not key_re.fullmatch(parsed_key):
            raise UpgradeError(err)
        code_raw = _split_pin_comment(raw_val, at_word_start=False)[0]
        if not code_raw.strip():
            continue
        if code_raw[:1].isspace():
            raise UpgradeError(err)
        in_s = in_d = esc = saw_ws = False
        for ch in code_raw:
            if in_s:
                in_s = ch != "'"
            elif esc:
                esc = False
            elif ch == "\\" and not saw_ws:
                esc = True
            elif in_d:
                if ch == '"':
                    in_d = False
                elif ch in "`$":
                    raise UpgradeError(err)
            elif ch.isspace():
                saw_ws = True
            elif saw_ws or ch in ";|&<>()`$":
                raise UpgradeError(err)
            elif ch in ("'", '"'):
                in_s, in_d = (ch == "'"), (ch == '"')
        if in_s or in_d or esc:
            raise UpgradeError(err)


def _update_standalone_pin_ref_in_place(pin_text: str, pin_ref: str) -> str:
    norm = pin_text.replace("\r\n", "\n")
    _validate_standalone_pin_shell_lines(norm, cm_migration.STANDALONE_PIN_RELATIVE_PATH)
    parts = norm.split("\n")
    lines = [] if not norm else ([f"{p}\n" for p in parts[:-1]] + ([] if norm.endswith("\n") else [parts[-1]]))
    out = []
    ref_indices = [idx for idx, ln in enumerate(lines) if (c := _split_pin_comment(ln[:-1] if ln.endswith("\n") else ln)[0].strip()) and "=" in c and _parse_pin_assignment_key(c.partition("=")[0]) == STANDALONE_REF_KEY]
    last_ref_idx = ref_indices[-1] if ref_indices else -1
    has_export_assign = any(EXPORT_KEY_PREFIX_RE.fullmatch(lines[idx].partition("=")[0].strip()) for idx in ref_indices)
    has_standalone_export = any((s := _split_pin_comment(ln[:-1] if ln.endswith("\n") else ln)[0].strip()).startswith(("export ", "export\t")) and "=" not in s and STANDALONE_REF_KEY in s.split()[1:] for ln in lines)
    need_export_line = has_export_assign and not has_standalone_export
    for idx, ln in enumerate(lines):
        eol, line_body = ("\n", ln[:-1]) if ln.endswith("\n") else ("", ln)
        code_ln = _split_pin_comment(line_body)[0].strip()
        key, sep, raw_val = line_body.partition("=")
        if not code_ln or "=" not in code_ln or not sep or _parse_pin_assignment_key(key) != STANDALONE_REF_KEY:
            out.append(ln)
        elif idx == last_ref_idx:
            _, comment = _split_pin_comment(raw_val, at_word_start=False)
            out.append(f'{STANDALONE_REF_KEY}="{pin_ref}"{f" {comment.lstrip()}" if comment else ""}{eol or ("\n" if need_export_line else "")}')
            if need_export_line:
                out.append(f"export {STANDALONE_REF_KEY}\n")
        elif dropped := _split_pin_comment(raw_val, at_word_start=False)[1]:
            out.append(f"{dropped.lstrip()}{eol or '\n'}")
    if not ref_indices:
        out.append(f'{"\n" if out and not out[-1].endswith("\n") else ""}{STANDALONE_REF_KEY}="{pin_ref}"\n')
    return "".join(out)


_ANTIGRAVITY_IDENTITY_ENTRIES: tuple[tuple[str, str, str], ...] = (
    ("labels", "builder:antigravity", "antigravity"),
    ("branch_prefixes", "antigravity/", "antigravity"),
    ("trailers", "CODE_MOWER_BUILDER:antigravity", "antigravity"),
)


def sync_antigravity_builder_identity(text: str) -> tuple[str, bool]:
    """Safely add missing `antigravity` entries to standard block-YAML `builder_identity` mappings."""
    if not isinstance(text, str) or not text or "\r" in text.replace("\r\n", "") or any(ch in text for ch in "\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029") or (yaml_mod := _load_yaml_module()) is None:
        return text, False
    try:
        if any(isinstance(ev, yaml_mod.AliasEvent) or getattr(ev, "anchor", None) for ev in yaml_mod.parse(text, Loader=yaml_mod.BaseLoader)):
            return text, False
        root, before = yaml_mod.compose(text, Loader=yaml_mod.BaseLoader), yaml_mod.safe_load(text)
    except (yaml_mod.YAMLError, ValueError, TypeError, RecursionError):
        return text, False
    def _has_dup(node: Any) -> bool:
        keys = [k.value for k, _ in node.value if isinstance(k, yaml_mod.ScalarNode)]
        return len(keys) != len(node.value) or len(set(keys)) != len(keys)
    def _find_pair(node: Any, key: str) -> tuple[Any, Any] | None:
        hits = [(k, v) for k, v in node.value if isinstance(k, yaml_mod.ScalarNode) and k.value == key]
        return hits[0] if len(hits) == 1 else None
    if not isinstance(root, yaml_mod.MappingNode) or root.flow_style or not isinstance(before, dict) or before.get("version") in (2, "2") or _has_dup(root) or (bi_pair := _find_pair(root, "builder_identity")) is None:
        return text, False
    bi_node = bi_pair[1]
    if not isinstance(bi_node, yaml_mod.MappingNode) or bi_node.flow_style or _has_dup(bi_node) or not isinstance(before.get("builder_identity"), dict):
        return text, False
    eol, lines, insertions, expected_adds = ("\r\n" if "\r\n" in text else "\n"), text.splitlines(keepends=True), [], []
    for sec_name, entry_key, entry_val in _ANTIGRAVITY_IDENTITY_ENTRIES:
        if (sec_pair := _find_pair(bi_node, sec_name)) is None:
            continue
        sec_key, sec_node = sec_pair
        sec_dict = before["builder_identity"].get(sec_name)
        if not isinstance(sec_node, yaml_mod.MappingNode) or sec_node.flow_style or not sec_node.value or _has_dup(sec_node) or not isinstance(sec_dict, dict):
            return text, False
        if sec_name == "trailers":
            matched_vals = [v for k, v in sec_dict.items() if isinstance(k, str) and (m := cm_config._BUILDER_TRAILER_KEY_RE.match(k.strip())) is not None and re.sub(r"[\s_]+", "-", m.group(1).strip().lower()) == "antigravity"]
        else:
            matched_vals = [v for k, v in sec_dict.items() if isinstance(k, str) and k.strip().lower() == entry_key.lower()]
        if matched_vals:
            if any(not isinstance(v, str) or v.strip().lower() != entry_val for v in matched_vals):
                return text, False
            continue
        if any(not isinstance(k, yaml_mod.ScalarNode) or not isinstance(v, yaml_mod.ScalarNode) for k, v in sec_node.value):
            return text, False
        last_k, last_v = sec_node.value[-1]
        indent, line_idx = last_k.start_mark.column, last_k.start_mark.line
        if (indent <= sec_key.start_mark.column or sec_key.start_mark.line >= line_idx or last_k.end_mark.line != line_idx or last_v.start_mark.line != line_idx or last_v.end_mark.line != line_idx or last_k.style not in (None, "", "'", '"') or last_v.style not in (None, "", "'", '"') or any(k.start_mark.column != indent for k, _ in sec_node.value) or line_idx >= len(lines) or not lines[line_idx].startswith(" " * indent) or len(lines[line_idx]) <= indent or lines[line_idx][indent] in (" ", "\t", "?")):
            return text, False
        insertions.append((line_idx, f"{' ' * indent}{entry_key}: {entry_val}{eol}"))
        expected_adds.append((sec_name, entry_key, entry_val))
    if not insertions:
        return text, False
    for line_idx, new_line in sorted(insertions, key=lambda item: item[0], reverse=True):
        if not lines[line_idx].endswith(("\n", "\r\n")): lines[line_idx] += eol  # noqa: E701
        lines.insert(line_idx + 1, new_line)
    updated = "".join(lines)
    try: after_root, after = yaml_mod.compose(updated, Loader=yaml_mod.BaseLoader), yaml_mod.safe_load(updated)  # noqa: E701
    except (yaml_mod.YAMLError, ValueError, TypeError, RecursionError): return text, False  # noqa: E701
    expected = copy.deepcopy(before)
    for sec_name, entry_key, entry_val in expected_adds: expected["builder_identity"][sec_name][entry_key] = entry_val  # noqa: E701
    if not isinstance(after, dict) or after != expected or not isinstance(after_root, yaml_mod.MappingNode) or _has_dup(after_root): return text, False  # noqa: E701
    if (after_bi := _find_pair(after_root, "builder_identity")) is None or not isinstance(after_bi[1], yaml_mod.MappingNode) or _has_dup(after_bi[1]): return text, False  # noqa: E701
    if any((as_p := _find_pair(after_bi[1], sn)) is None or not isinstance(as_p[1], yaml_mod.MappingNode) or _has_dup(as_p[1]) for sn, _, _ in expected_adds): return text, False  # noqa: E701
    return updated, True


def _plan_config_antigravity_sync(config_path: Path, config_rel: str | None) -> tuple[Mapping[str, Any] | None, tuple[str, str, str, int, str] | None]:
    if config_rel != "code-mower.yml" or config_path.is_symlink() or not config_path.is_file(): return None, None  # noqa: E701
    raw_bytes = config_path.read_bytes()
    try: raw_cfg = raw_bytes.decode("utf-8")  # noqa: E701
    except UnicodeDecodeError: return None, None  # noqa: E701
    synced_cfg, changed = sync_antigravity_builder_identity(raw_cfg)
    if not changed: return None, None  # noqa: E701
    try:
        synced_loaded = cm_config.load_config_text(synced_cfg)
        if cm_config.validate_config(synced_loaded): return None, None  # noqa: E701
    except (cm_config.ConfigError, ValueError, TypeError):
        return None, None
    eff_mode = _effective_update_mode(stat.S_IMODE(config_path.stat().st_mode), 0o644)
    return synced_loaded, (config_rel, raw_cfg, synced_cfg, eff_mode, hashlib.sha256(raw_bytes).hexdigest())


def _package_version_for_pin_ref(pin_ref: str) -> str | None:
    from .release_identity import version_for_tag
    try:
        return version_for_tag(pin_ref)[0]
    except ValueError:
        return None


def _safe_advisory_pin_version(ver: str) -> str:
    try:
        from packaging.version import InvalidVersion, Version
        if Version(ver).local is None and not any(c.isspace() for c in ver):
            return ver
    except (ImportError, InvalidVersion, ValueError):
        pass
    return "<redacted>"


def _literal_pin_matches_target(ver: str, target_version: str) -> bool:
    try:
        from packaging.version import InvalidVersion, Version
        return Version(ver) == Version(target_version)
    except (ImportError, InvalidVersion, ValueError):
        return ver.lstrip("vV") == target_version


def _matches_known_agent_rules_baseline(
    existing_rules: str, *, max_pr_lines: int, builders: Sequence[str], policy_profile: str, cm_agent_rules: Any, baselines: Mapping[str, Any] | None = None,
) -> bool:
    norm = existing_rules.replace("\r\n", "\n")
    if norm == cm_agent_rules.render_agent_rules_markdown(max_pr_lines=max_pr_lines, builders=builders, policy_profile=policy_profile):
        return True
    tokens, blocking = cm_agent_rules._validate_builders(builders), "/".join(cm_agent_rules.POLICY_PROFILES[policy_profile].blocking_severities)
    builders_line = f"- **Configured builders:** {', '.join(f'`{b}`' for b in tokens)} (each agent must substitute `<vendor>` with its own active vendor identity)." if tokens else "- **Builder vendor:** always substitute `<vendor>` with your own active agent vendor (e.g. `claude`, `codex`, `cursor`, `devin`)."
    fmt_ctx = {"pointer": cm_agent_rules.AGENT_RULES_POINTER, "profile_name": policy_profile, "blocking": blocking, "limit": max_pr_lines, "builders_line": builders_line}
    norm_sha, extra = hashlib.sha256(norm.encode("utf-8")).hexdigest(), (baselines or {}).get("agent_rules")
    for item in (*AGENT_RULES_HISTORICAL_TEMPLATES, *(extra if isinstance(extra, Sequence) and not isinstance(extra, (str, bytes)) else ())):
        if isinstance(item, str):
            if item == norm_sha or item.replace("\r\n", "\n") == norm:
                return True
            try:
                if item.format(**fmt_ctx) == norm:
                    return True
            except (KeyError, ValueError):
                pass
    return False


def _scan_workflow_pin_advisories(text: str, target_version: str, *, rel_path: str) -> list[dict[str, Any]]:
    advisories: list[dict[str, Any]] = []
    seen: set[tuple[int, str]] = set()
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        if raw_line.lstrip().startswith("#"):
            continue
        code_part, _ = _split_yaml_comment(raw_line)
        for m in WORKFLOW_LITERAL_PIN_RE.finditer(code_part):
            found_raw, nxt = m.group("raw"), code_part[m.end() : m.end() + 1]
            if "*" in found_raw or (nxt and nxt not in " \t'\",;)}]|&#") or not (found_raw[0].isdigit() or (found_raw[0] in ("v", "V") and len(found_raw) > 1 and found_raw[1].isdigit())) or COMPOUND_SPEC_TAIL_RE.match(code_part, m.end()) or _literal_pin_matches_target(found_raw, target_version):
                continue
            disp = _safe_advisory_pin_version(found_raw)
            if (lineno, disp) not in seen:
                seen.add((lineno, disp))
                advisories.append({"path": rel_path, "line": lineno, "found_version": disp, "target_version": target_version, "advisory": True, "reason": "advisory: literal code-mower pin in custom workflow (not auto-edited by --pin-only)"})
    return advisories


_GH_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$")
_GH_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$")
_BOT_AUTHOR_VAR_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_SAFE_BOT_AUTHOR_LOGIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*(?:\[bot\])?$")
_SCP_REMOTE_RE = re.compile(r"^[^@\s/:]+@([^:\s/]+):(.+)$")


def _parse_github_remote(remote_url: str) -> tuple[str, str]:
    remote = remote_url.strip()
    if not remote:
        return "", ""
    host, raw_path = "", ""
    if "://" in remote:
        try:
            parsed = urllib.parse.urlsplit(remote)
            scheme = parsed.scheme.lower()
            if scheme not in {"https", "http", "ssh"} or parsed.query or parsed.fragment:
                return "", ""
            port = parsed.port
            if scheme in {"https", "http"} and port not in {None, 80, 443}:
                return "", ""
        except ValueError:
            return "", ""
        host = (parsed.hostname or "").strip().lower()
        raw_path = parsed.path or ""
    elif m := _SCP_REMOTE_RE.match(remote):
        host = m.group(1).strip().lower()
        raw_path = m.group(2)
    else:
        return "", ""
    if not _GH_HOST_RE.fullmatch(host):
        return "", ""
    clean_path = raw_path.strip().strip("/")
    if clean_path.endswith(".git"):
        clean_path = clean_path[:-4]
    parts = [p for p in clean_path.split("/") if p]
    if len(parts) != 2:
        return "", ""
    slug = f"{parts[0]}/{parts[1]}"
    return (host, slug) if _GH_REPO_SLUG_RE.fullmatch(slug) else ("", "")


def _resolve_github_remote(repo_root: Path) -> tuple[str, str]:
    if not (repo_root / ".git").exists():
        return "", ""
    try:
        completed = subprocess.run(
            ["git", "-C", str(repo_root), "config", "--get", "remote.origin.url"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, timeout=5,
        )
        if completed.returncode != 0:
            return "", ""
        raw_out = completed.stdout
        remote_text = raw_out.decode("utf-8") if isinstance(raw_out, (bytes, bytearray)) else str(raw_out)
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError, ValueError):
        return "", ""
    return _parse_github_remote(remote_text)


def _is_trusted_gh_probe_host(host: str) -> bool:
    norm_host = host.strip().lower()
    if not norm_host or not _GH_HOST_RE.fullmatch(norm_host):
        return False
    if norm_host == "github.com":
        return True
    configured_host = (os.environ.get("GH_HOST") or "").strip().lower()
    return bool(configured_host and norm_host == configured_host)


def _gh_api_json_for_host(
    gh_path: str, endpoint: str, *, host: str, http_timeout: int, doctor_github_api: Any,
) -> tuple[Mapping[str, Any] | None, dict[str, Any]]:
    env = {**os.environ, "GH_HOST": host} if host else None
    try:
        completed = subprocess.run(
            [gh_path, "api", endpoint],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, timeout=http_timeout, env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, {"error_type": exc.__class__.__name__}
    stdout_text = (completed.stdout or b"").decode("utf-8", errors="replace")
    stderr_text = (completed.stderr or b"").decode("utf-8", errors="replace")
    if completed.returncode != 0:
        detail: dict[str, Any] = {"returncode": completed.returncode}
        http_status = doctor_github_api._sanitized_http_status(stderr_text, stdout_text)
        if http_status is not None:
            detail["http_status"] = http_status
        return None, detail
    try:
        payload = json.loads(stdout_text or "{}")
    except json.JSONDecodeError:
        return None, {"parse_error": "json"}
    if not isinstance(payload, Mapping):
        return None, {"parse_error": "not_object"}
    return payload, {}


def _probe_org_variables_for_host(
    *, gh_path: str, slug: str, host: str, names: Sequence[str], http_timeout: int, doctor_github_api: Any,
) -> tuple[dict[str, str], bool]:
    wanted = set(names)
    found: dict[str, str] = {}
    seen = 0
    for page in range(1, 11):
        endpoint = (
            f"repos/{slug}/actions/organization-variables?per_page=100"
            if page == 1
            else f"repos/{slug}/actions/organization-variables?per_page=100&page={page}"
        )
        payload, _ = _gh_api_json_for_host(gh_path, endpoint, host=host, http_timeout=http_timeout, doctor_github_api=doctor_github_api)
        if not isinstance(payload, Mapping) or not isinstance(payload.get("variables"), list):
            return found, False
        entries = payload["variables"]
        for item in entries:
            if isinstance(item, Mapping):
                var_name = str(item.get("name") or "")
                if var_name in wanted:
                    found[var_name] = str(item.get("value") or "")
        seen += len(entries)
        if wanted.issubset(found):
            return found, True
        total = payload.get("total_count")
        if isinstance(total, int) and not isinstance(total, bool):
            if seen >= total:
                return found, True
            if not entries:
                return found, False
        elif len(entries) < 100:
            return found, True
    return found, False


def _fetch_bot_author_variables_for_host(
    *, gh_path: str, slug: str, host: str, repo_payload: Mapping[str, Any],
    http_timeout: int, doctor_github_api: Any, doctor_trusted_authors: Any,
) -> tuple[dict[str, str], dict[str, str], list[str]]:
    bot_vars = tuple(getattr(doctor_trusted_authors, "BOT_AUTHOR_VARIABLES", ("CLAUDE_AUDIT_BOT_AUTHORS", "CODEX_BOT_AUTHORS")))
    owner_var = str(getattr(doctor_trusted_authors, "OWNER_LOGIN_VARIABLE", "CODE_MOWER_OWNER_LOGIN"))
    values: dict[str, str] = {}
    scopes: dict[str, str] = {}
    unreadable: list[str] = []
    not_found: list[str] = []
    owner = repo_payload.get("owner") if isinstance(repo_payload, Mapping) else None
    is_org_repo = isinstance(owner, Mapping) and str(owner.get("type") or "").strip().lower() == "organization"
    for name in (*bot_vars, owner_var):
        payload, detail = _gh_api_json_for_host(
            gh_path, f"repos/{slug}/actions/variables/{name}", host=host, http_timeout=http_timeout, doctor_github_api=doctor_github_api,
        )
        if isinstance(payload, Mapping) and "value" in payload:
            values[name] = str(payload.get("value") or "")
            scopes[name] = "repo"
        elif isinstance(detail, Mapping) and detail.get("http_status") == 404:
            not_found.append(name)
        else:
            unreadable.append(name)
    repo_access_confirmed = bool(values)
    if not_found and not repo_access_confirmed:
        list_payload, _ = _gh_api_json_for_host(
            gh_path, f"repos/{slug}/actions/variables?per_page=1", host=host, http_timeout=http_timeout, doctor_github_api=doctor_github_api,
        )
        repo_access_confirmed = isinstance(list_payload, Mapping)
    if not_found:
        if not repo_access_confirmed:
            unreadable.extend(name for name in not_found if name not in unreadable)
        elif is_org_repo:
            org_found, org_complete = _probe_org_variables_for_host(
                gh_path=gh_path, slug=slug, host=host, names=not_found, http_timeout=http_timeout, doctor_github_api=doctor_github_api,
            )
            for name in not_found:
                if name in org_found:
                    values[name] = org_found[name]
                    scopes[name] = "org"
                elif not org_complete and name not in unreadable:
                    unreadable.append(name)
    return values, scopes, unreadable


def _format_bot_authors_upgrade_warning(
    check: Any, slug: str, *, host: str = "",
    variable_values: Mapping[str, str] | None = None,
    variable_scopes: Mapping[str, str] | None = None,
    human_owners: frozenset[str] = frozenset(),
) -> str:
    detail = check.detail if isinstance(getattr(check, "detail", None), Mapping) else {}
    conflicts = [n for n in (detail.get("conflicting_variables") or ()) if isinstance(n, str) and _BOT_AUTHOR_VAR_NAME_RE.fullmatch(n)]
    message = str(getattr(check, "message", "") or "").strip()
    remediation = str(getattr(check, "remediation", "") or "").strip()
    valid_host = host if (host and _GH_HOST_RE.fullmatch(host)) else ""
    repo_target = f"{valid_host}/{slug}" if valid_host else slug
    if conflicts and _GH_REPO_SLUG_RE.fullmatch(slug):
        fix_parts: list[str] = []
        values_map = variable_values or {}
        scopes_map = variable_scopes or {}
        org_name = slug.split("/", 1)[0]
        org_target = f"{valid_host}/{org_name}" if valid_host else org_name
        owners_norm = {login.strip().lower() for login in human_owners if login.strip()}
        for var_name in conflicts:
            scope = scopes_map.get(var_name)
            if scope not in {"repo", "org"}:
                fix_parts.append(
                    f"inspect repository and organization Actions variables for {repo_target} to confirm where "
                    f"{var_name} is defined; if it is org-inherited, verify each listed account's role across "
                    f"all inheriting repositories before changing the shared value, otherwise remove the human "
                    f"owner login at repository scope (preserving any dedicated reviewer accounts)"
                )
                continue
            raw_val = values_map.get(var_name)
            suggested_body: str | None = None
            if isinstance(raw_val, str) and owners_norm:
                entries = [entry.strip() for entry in raw_val.split(",") if entry.strip()]
                matched = [entry for entry in entries if entry.lower() in owners_norm]
                other_entries = [entry for entry in entries if entry.lower() not in owners_norm]
                if matched and all(_SAFE_BOT_AUTHOR_LOGIN_RE.fullmatch(entry) for entry in other_entries):
                    suggested_body = ",".join(other_entries) if other_entries else "github-actions[bot]"
            if scope == "org":
                override_hint = (
                    f'; or if only {repo_target} needs a narrower list, set a repository-level override '
                    f'with `gh variable set {var_name} --repo {repo_target} --body "{suggested_body}"`'
                    if suggested_body is not None
                    else f"; or set a repository-level override on {repo_target} if only this repository needs a narrower list"
                )
                fix_parts.append(
                    f"check which repositories inherit organization Actions variable {var_name} in {org_target} "
                    f"and verify each listed account's role across them before editing the shared value in "
                    f"GitHub organization settings (preserving existing visibility){override_hint}"
                )
                continue
            if suggested_body is not None:
                fix_parts.append(f'gh variable set {var_name} --repo {repo_target} --body "{suggested_body}"')
            else:
                fix_parts.append(
                    f"remove the human owner login from {var_name} (preserving any dedicated reviewer accounts, "
                    f'or use "github-actions[bot]" if none remain) via: '
                    f'gh variable set {var_name} --repo {repo_target} --body "<trusted-bot-authors>"'
                )
        fix_cmds = "; ".join(fix_parts)
        return f"{message.rstrip('.')}. Fix: {fix_cmds}" if message else f"Fix: {fix_cmds}"
    if message and remediation:
        return f"{message.rstrip('.')}. {remediation}"
    return message or remediation


def _check_upgrade_bot_authors(repo_root: Path, config: Mapping[str, Any], *, http_timeout: int = 10) -> list[str]:
    gh_path = shutil.which("gh")
    if not gh_path:
        return []
    host, slug = _resolve_github_remote(repo_root)
    if not slug or not _is_trusted_gh_probe_host(host):
        return []
    try:
        from .doctor_checks import common as doctor_common, github_api as doctor_github_api, github_trusted_authors as doctor_trusted_authors
    except ImportError:
        return []
    try:
        repo_payload, _ = _gh_api_json_for_host(gh_path, f"repos/{slug}", host=host, http_timeout=http_timeout, doctor_github_api=doctor_github_api)
    except Exception:
        return []
    if repo_payload is None:
        return []
    try:
        var_values, var_scopes, unreadable = _fetch_bot_author_variables_for_host(
            gh_path=gh_path, slug=slug, host=host, repo_payload=repo_payload,
            http_timeout=http_timeout, doctor_github_api=doctor_github_api, doctor_trusted_authors=doctor_trusted_authors,
        )
        check = doctor_trusted_authors.check_trusted_bot_authors_human_owner(
            gh_path=gh_path, slug=slug, repo_payload=repo_payload, config=config,
            http_timeout=http_timeout, variable_values=var_values,
        )
    except Exception:
        return []
    status = getattr(check, "status", None)
    if status not in {doctor_common.STATUS_FAIL, doctor_common.STATUS_WARN}:
        if unreadable:
            return [
                f"{slug} could not inspect {', '.join(unreadable)} to verify human owner exclusion. "
                "Verify `gh auth` can read repository Actions variables and rerun `code-mower doctor --adoption`."
            ]
        return []
    owner_var = str(getattr(doctor_trusted_authors, "OWNER_LOGIN_VARIABLE", "CODE_MOWER_OWNER_LOGIN"))
    owners = doctor_trusted_authors.extract_human_owner_logins(
        config=config, repo_payload=repo_payload, owner_login_var_value=var_values.get(owner_var, ""),
    )
    formatted = _format_bot_authors_upgrade_warning(
        check, slug, host=host, variable_values=var_values, variable_scopes=var_scopes, human_owners=owners,
    )
    return [formatted] if formatted else []


def _run_pin_only_upgrade(*, repo_root: Path, mode: str, pin: str | None, builders: str | None, config: str | None, profile: str | None, no_actionlint: bool, replace_wrappers: bool, replace_docs: bool, replace_workflows: bool, force: bool = False, check_bot_authors: bool = True) -> tuple[dict[str, Any], int]:
    """Update standalone pin file (when present) and AGENT_RULES.md; emit read-only workflow pin hints."""
    if bad := [f for f, on in (("--profile", profile is not None), ("--replace-wrappers", replace_wrappers), ("--replace-docs", replace_docs), ("--replace-workflows", replace_workflows)) if on]:
        raise UpgradeError(f"--pin-only cannot be combined with {', '.join(bad)}")
    if pin is None:
        raise UpgradeError("--pin-only requires --pin <tag-or-sha>")
    pin_ref = _validate_pin_ref(pin)
    target_version = _package_version_for_pin_ref(pin_ref)
    from . import agent_rules as cm_agent_rules
    from .policy_profiles import POLICY_PROFILE_NAMES, policy_profile_from_config
    planned_files, writes, warnings, manual_review, preserved, loaded_cfg = [], [], [], [], set(), {}
    cfg_target, cfg_rel = _resolve_config_path(repo_root, config, allow_custom=True) if config is not None else (_validate_managed_path(repo_root, "code-mower.yml"), "code-mower.yml")
    if cfg_target.is_file():
        try:
            loaded_cfg = cm_config.load_config(cfg_target)
        except cm_config.ConfigError as exc:
            detail = _format_yaml_error_safe(exc.__cause__) if (exc.__cause__ is not None and getattr(exc.__cause__, "problem_mark", None) is not None) else _sanitize_lint_error_message(str(exc), ())
            raise UpgradeError(f"invalid config: {detail}") from exc
        except RecursionError as exc:
            raise UpgradeError(f"config YAML exceeds maximum nesting depth: {cfg_rel or 'code-mower.yml'}") from exc
        preserved.add(cfg_rel or "code-mower.yml")
    counts = {"created": 0, "updated": 0, "unchanged": 0, "preserved": 0, "skipped": 0}
    def _record(rel_path: str, existing: str | None, rendered: str, fmode: int, *, mode_drifted: bool = False, extra: Mapping[str, Any] | None = None) -> None:
        if existing is not None and existing == rendered and not mode_drifted:
            counts["unchanged"] += 1
            planned_files.append({"path": rel_path, "status": "unchanged", "added_lines": 0, "removed_lines": 0, **(extra or {})})
            return
        added, removed = (len(rendered.splitlines()), 0) if existing is None else _count_diff_lines(existing, rendered)
        counts["created" if existing is None else "updated"] += 1
        writes.append((rel_path, rendered, fmode))
        planned_files.append({"path": rel_path, "status": "create" if existing is None else "update", "added_lines": added, "removed_lines": removed, **(extra or {})})
    pin_rel, pin_path = cm_migration.STANDALONE_PIN_RELATIVE_PATH, _validate_managed_path(repo_root, cm_migration.STANDALONE_PIN_RELATIVE_PATH)
    if pin_path.is_file():
        existing_pin = _read_utf8(pin_path, pin_rel)
        norm_pin = existing_pin.replace("\r\n", "\n")
        _validate_standalone_pin_shell_lines(norm_pin, pin_rel)
        try:
            for ln in norm_pin.split("\n"):
                if (c := _split_pin_comment(ln)[0].strip()) and "=" in c and _parse_pin_assignment_key(c.partition("=")[0]) == STANDALONE_REF_KEY:
                    if (val := _parse_env_value(ln.partition("=")[2], STANDALONE_REF_KEY)) and not cm_migration._is_standalone_pin_placeholder(val):
                        _validate_pin_ref(val)
        except (UpgradeError, ValueError) as exc:
            raise UpgradeError(f"invalid {STANDALONE_REF_KEY} value in {pin_rel}") from exc
        if any((c := _split_pin_comment(ln)[0].strip()) and ("=" not in c or _parse_pin_assignment_key(c.partition("=")[0]) != STANDALONE_REF_KEY) for ln in norm_pin.split("\n")):
            preserved.add("standalone_pin")
        _record(pin_rel, existing_pin, _update_standalone_pin_ref_in_place(norm_pin, pin_ref), stat.S_IMODE(pin_path.stat().st_mode))
    else:
        counts["skipped"] += 1
        planned_files.append({"path": pin_rel, "status": "skipped", "added_lines": 0, "removed_lines": 0, "reason": "absent"})
    rules_rel, rules_path = cm_agent_rules.AGENT_RULES_PATH, _validate_managed_path(repo_root, cm_agent_rules.AGENT_RULES_PATH)
    agent_rules_ignored = cm_agent_rules.agent_rules_ignored_by_gitignore(repo_root)
    if agent_rules_ignored:
        warnings.append(f"{rules_rel}: currently ignored by .gitignore; replace '.code-mower/' with '**/.code-mower/', '!/.code-mower/', '/.code-mower/*', and '!/.code-mower/AGENT_RULES.md' so the canonical rules file can be tracked in git")
    existing_rules = _read_utf8(rules_path, rules_rel) if rules_path.is_file() else None
    has_cfg_policy = isinstance(loaded_cfg.get("audit"), Mapping) and "policy_profile" in loaded_cfg["audit"]
    try:
        cfg_policy = policy_profile_from_config(loaded_cfg).name if loaded_cfg else cm_agent_rules.DEFAULT_POLICY_PROFILE
    except ValueError as exc:
        raise UpgradeError(f"invalid config: audit.policy_profile must be one of {', '.join(POLICY_PROFILE_NAMES)}") from exc
    policy_profile, max_pr_lines, existing_builders = cfg_policy, cm_agent_rules.DEFAULT_MAX_PR_LINES, ()
    existing_policy, invalid_rules_meta = cm_agent_rules.DEFAULT_POLICY_PROFILE, False
    def _try_meta(fn: Any, default: Any) -> Any:
        nonlocal invalid_rules_meta
        try:
            return fn()
        except ValueError:
            invalid_rules_meta = True
            return default
    if existing_rules is not None:
        if m := AGENT_RULES_POLICY_RE.search(existing_rules):
            existing_policy = _try_meta(lambda: cm_agent_rules._validate_policy_profile(m.group(1).strip()), existing_policy)
            if not has_cfg_policy and not invalid_rules_meta:
                policy_profile = existing_policy
        if m := AGENT_RULES_MAX_LINES_RE.search(existing_rules):
            max_pr_lines = _try_meta(lambda: cm_agent_rules._validate_max_pr_lines(int(m.group(1))), max_pr_lines)
        if m := AGENT_RULES_BUILDERS_RE.search(existing_rules):
            if tokens := re.findall(r"`([^`\r\n]+)`", m.group(1)):
                existing_builders = _try_meta(lambda: cm_agent_rules._validate_builders(tokens), existing_builders)
            else:
                invalid_rules_meta = True
    init_mod = cm_migration._load_init_module()
    builder_lanes = _detect_builders(repo_root, loaded_cfg, builders, init_mod, config_label=cfg_rel or "code-mower.yml", pin_only=True, fallback_builders=existing_builders)
    rendered_rules = cm_agent_rules.render_agent_rules_markdown(max_pr_lines=max_pr_lines, builders=builder_lanes, policy_profile=policy_profile)
    is_canonical = not invalid_rules_meta and (existing_rules is None or force or _matches_known_agent_rules_baseline(existing_rules, max_pr_lines=max_pr_lines, builders=existing_builders, policy_profile=existing_policy, cm_agent_rules=cm_agent_rules, baselines=_load_workflow_baselines(_resolve_template_source_root(init_mod, repo_root), Path(init_mod.__file__).resolve().parent)))
    if existing_rules is not None and not force and not is_canonical:
        counts["preserved"] += 1
        preserved.add(rules_rel)
        planned_files.append({"path": rules_rel, "status": "preserved", "added_lines": 0, "removed_lines": 0, "reason": "locally customized .code-mower/AGENT_RULES.md kept; rerun with --force to overwrite or merge manually"})
        warnings.append(f"{rules_rel}: local customizations detected; preserved untouched (rerun with --force to overwrite or merge manually)")
        manual_review.append({"path": rules_rel, "line": 1, "found_version": "customized", "target_version": target_version, "advisory": True, "reason": "locally customized .code-mower/AGENT_RULES.md preserved; rerun with --force to overwrite or merge manually"})
    else:
        cur_mode = stat.S_IMODE(rules_path.stat().st_mode) if existing_rules is not None else 0o644
        eff_mode = _effective_update_mode(cur_mode, 0o644) if existing_rules is not None else 0o644
        _record(rules_rel, existing_rules, rendered_rules, eff_mode, mode_drifted=(existing_rules is not None and (cur_mode & 0o777) != eff_mode), extra={"gitignore_ignored": True} if agent_rules_ignored else None)
    github_dir, wf_dir = repo_root / ".github", repo_root / ".github" / "workflows"
    if not github_dir.is_symlink() and not wf_dir.is_symlink() and wf_dir.is_dir():
        try:
            custom_wfs = sorted(p for p in wf_dir.iterdir() if p.suffix in {".yml", ".yaml"} and not p.is_symlink() and p.is_file())
        except OSError:
            warnings.append(".github/workflows: skipped advisory workflow scan (unreadable directory)")
            custom_wfs = []
        if custom_wfs:
            preserved.add("custom_workflows")
            wf_reason = "custom workflow not modified by --pin-only (SHA/non-release pin not mapped to PyPI version)" if target_version is None else "custom workflow not modified by --pin-only"
            if target_version is None:
                warnings.append(f"pin ref {pin_ref} is not a release tag; SHA/non-release pins are not mapped to PyPI versions, so custom workflow version hints were skipped")
            for wf in custom_wfs:
                rel_path = f".github/workflows/{wf.name}"
                counts["preserved"] += 1
                planned_files.append({"path": rel_path, "status": "preserved", "added_lines": 0, "removed_lines": 0, "reason": wf_reason})
                if target_version is not None:
                    try:
                        wf_text = wf.read_text(encoding="utf-8")
                    except (UnicodeDecodeError, OSError):
                        warnings.append(f"{rel_path}: skipped advisory workflow scan (unreadable UTF-8)")
                        continue
                    manual_review.extend(_scan_workflow_pin_advisories(wf_text, target_version, rel_path=rel_path))
    planned_files.sort(key=lambda item: item["path"])
    lint_status = "skipped_by_flag" if no_actionlint else "skipped_no_changes"
    if mode == "apply":
        applied_paths: list[str] = []
        try:
            for rel_path, text, file_mode in writes:
                _atomic_write(repo_root, rel_path, text, file_mode)
                applied_paths.append(rel_path)
        except (UpgradeError, OSError) as exc:
            msg = f"{exc} (partial apply; already updated: {', '.join(applied_paths)})" if applied_paths else str(exc)
            raise (UpgradeError(msg, config_valid=True, actionlint=lint_status) if (applied_paths or not isinstance(exc, UpgradeError)) else exc) from exc

    if check_bot_authors:
        warnings.extend(_check_upgrade_bot_authors(repo_root, loaded_cfg))
    has_changes = bool(counts["created"] or counts["updated"])
    return {"schema": UPGRADE_REPORT_SCHEMA, "mode": mode, "pin_only": True, "scope_note": PIN_ONLY_SCOPE_NOTE, "status": "drift" if (mode == "check" and has_changes) else "ok", "repo_root": str(repo_root), "profile": None, "pin_ref": pin_ref, "package_version": target_version, "builders": list(builder_lanes), "preserved_customizations": sorted(preserved), "preserved_overrides": [], "obsolete_managed_workflows": [], "warnings": warnings, "manual_review": manual_review, "summary": counts, "files": planned_files, "validation": {"config_valid": None, "actionlint": lint_status, "agent_rules_ignored_by_gitignore": agent_rules_ignored}}, (EXIT_DRIFT if (mode == "check" and has_changes) else EXIT_OK)

THIN_REUSABLE_GATE_PATH, THIN_REUSABLE_PR_OPS_PATH = ".github/workflows/code-mower-gate.yml", ".github/workflows/code-mower-pr-ops.yml"
THIN_REUSABLE_LOCAL_AUDIT_WORKFLOWS = (".github/workflows/local-cli-audit.yml", ".github/workflows/local-audit-publication.yml")
THIN_REUSABLE_MIN_SEMVER, THIN_REUSABLE_DEFAULT_REF = (1, 14, 0), "v1.14.0"
THIN_REUSABLE_PR_OPS_WORKFLOW = "codemower-ai/code-mower/.github/workflows/code-mower-pr-ops-reusable.yml"
THIN_REUSABLE_PR_OPS_SECRETS = ("dispatch_token", "app_id", "app_private_key")
THIN_REUSABLE_SUPERSEDED_WORKFLOW_STEMS = frozenset({"code-mower-agent-pr-labeler", "local-audit-request"})
THIN_REUSABLE_TOOL_MIRRORS: tuple[str, ...] = ("tools/audit_publication.py", "tools/trailer_comment_labeler.py", "tools/audit_labeler_lib.py", "tools/builder_lineage.py", "tools/decisions.py", "tools/context_review.py", "tools/yaml_subset.py", "tools/file_locks.py", "tools/p2_cap.py", "tools/p2_graduation.py", "tools/p2_gate_bridge.py", "tools/safe_gh_comment.py", "tools/status_report.py", "tools/lane_configs/__init__.py")
RETIRED_TOOL_MIRROR_SHA256S: Mapping[str, frozenset[str]] = {
    "tools/decisions.py": frozenset({
        "cbd9090e36ebc94fc21f558fa1d95ae45e4bb870831df6f26dca9af21a2f366a",
        "37471463e47d30e4054c386e1cf9042247eb6d36903ed2fc3c925494fcb51bef",
        "f5e543ddc78d96a93271798cf892407be2dd39ba1667477af2ea428887b8d5e8",
        "4dd0a279db261c8a76235ef54822a682308ef6d1675894aadb07abad736632e8",
    }),
    "tools/p2_cap.py": frozenset({
        "33cac3d1f9387f5667806eee37b87f5905c6e60a0e63264ae95416e3edcf0ca3",
        "367286ff3c2d7bcb28f2aea99c7979b54f5ba7127b2be97aa865aa4eca92d606",
        "b21fcf51b62bb093024d67d45f904dad1385fe737786fa5f5bd9bfdbdefe2da2",
        "78083720ab5ffac88e475d61987147e8d6988d33d2f4675c4ba9eb4311a17d01",
        "36205751b3bf0dd57530caa5add52f3679e237af44d5eca6cb01c2c2abb9a356",
    }),
    "tools/p2_graduation.py": frozenset({
        "b862279a2b907153c8a0eca314077f2a7d29ec0bd80119571e7b3b32969ed615",
        "434d8ebc5a1344cbf5dac4b5ff59ac9edca9a9633c9c0662e90db0b81c7c2736",
    }),
    "tools/p2_gate_bridge.py": frozenset({
        "fb43c7f0035668f24043253b7de64b9f7d30ad1174b782237d69f554edb395b3",
        "6b20260307ed58985ff62b5daba87482d80fdd2a5c268b5d76c68695fe5b0d45",
        "82c8bbda5a6b6e3bdaa91d58d7a159ab4e6c79e0300a27aa7c5bd01a51ef483e",
        "e70ba6b800603b1c4c14616cc4d84e8c139317273f11bccd88b339e582a4daf5",
        "5fa21ed0e123c21b5fc5b6c42f4019c402a9e21fdacf86797ce66ded114c16b9",
        "8ee0ec2a42fe57828b911f392294a2f49a3468b4064137d3f9fa82e342cb5181",
    }),
}
TOOLS_PATH_ANY_RE = re.compile(r"(?<![A-Za-z0-9_.-])tools/+([A-Za-z0-9_.-]+(?:/+[A-Za-z0-9_.-]+)*)")
TOOLS_PY_MODULE_RE = re.compile(r"\btools\.([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?)")
TOOLS_FROM_IMPORT_RE = re.compile(r"\bfrom\s+tools(?:\.([A-Za-z_][A-Za-z0-9_.]*))?\s+import\s+(?:\(([^)]+)\)|([A-Za-z0-9_, \t]+))")
SCRIPT_DIR_TOOL_RE = re.compile(r"""\$\{?script_dir\}?/([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*)""")
ACTION_PATH_REL_RE = re.compile(r"""(?:\$\{\{\s*github\.action_path\s*\}\}|\$\{?GITHUB_ACTION_PATH\}?)/([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*)""")
TOOLS_WD_RE = re.compile(r"""(?m)(?:['"]?working-directory['"]?\s*:\s*['"]?|\bcd\s+['"]?)(?:\$\{\{\s*github\.workspace\s*\}\}/|\$\{?GITHUB_WORKSPACE\}?['"]?/|\./)?(tools(?:/[A-Za-z0-9_.-]+)*)['"]?""")
BARE_SCRIPT_RE = re.compile(r"(?<![A-Za-z0-9_./-])(?:\./)?([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.(?:py|sh))(?![A-Za-z0-9_.-])")
LOCAL_ACTION_USES_RE = re.compile(r"""(?m)(?:^\s*(?:-\s+)?|\{[^}\n]*)(?:"uses"|'uses'|uses)\s*:\s*['"]?\./([^'"\s#,}]+)['"]?""")
_VAR_TOOL_SCRIPT_RE = re.compile(r"""(?:\$[A-Za-z_][A-Za-z0-9_]*|[})'"])['"]?/+(?:\./)*([A-Za-z0-9_.-]+(?:/+[A-Za-z0-9_.-]+)*\.(?:py|sh))(?![A-Za-z0-9_.-])""")
_TOOLS_VAR_DEF_RE = re.compile(r"""(?m)^\s*(?:export\s+)?(?!run\b|try\b)([A-Za-z_][A-Za-z0-9_]*)\s*(?:[:+?]?=|:)\s*[^\n#]*\btools\b""")


def _resolve_thin_reusable_ref(raw_ref: str | None, init_mod: Any, cm_agent_rules: Any, *, existing_pr_ops: str | None = None, existing_gate: str | None = None) -> str:
    if raw_ref is None:
        pr_ref, gate_det = (em.group(1) if (existing_pr_ops and (em := re.search(rf"""(?m)^\s*uses\s*:\s*['"]?{re.escape(THIN_REUSABLE_PR_OPS_WORKFLOW)}@([A-Za-z0-9._-]+)['"]?\s*(?:#.*)?$""", existing_pr_ops))) else None), None
        if existing_gate:
            with contextlib.suppress(ValueError): gate_det = cm_agent_rules.detect_thin_gate_caller(existing_gate)  # noqa: E701
        gate_ref = str(gate_det.get("reusable_gate_ref") or "").strip() if isinstance(gate_det, Mapping) else None
        if pr_ref and gate_ref and pr_ref != gate_ref: raise UpgradeError(f"existing thin callers pin different refs ({gate_ref!r} vs {pr_ref!r}); pass --reusable-ref explicitly", config_valid=True)  # noqa: E701
        if pr_ref or gate_ref: raw_ref = pr_ref or gate_ref  # noqa: E701
        elif (m := re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", cand := str(init_mod._default_thin_reusable_ref()).strip())) and tuple(int(p) for p in m.groups()) >= THIN_REUSABLE_MIN_SEMVER: return cand  # noqa: E701
        else: raise UpgradeError(f"installed Code Mower version ({cand}) predates {THIN_REUSABLE_DEFAULT_REF}; pass --reusable-ref <40-hex-sha-or-{THIN_REUSABLE_DEFAULT_REF}+> explicitly", config_valid=True)  # noqa: E701
    try: pinned = cm_agent_rules.validate_reusable_ref(str(raw_ref).strip())  # noqa: E701
    except ValueError as exc: raise UpgradeError(f"invalid reusable ref {raw_ref!r}: {exc}", config_valid=True) from exc  # noqa: E701
    if (m := re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", pinned)) and tuple(int(p) for p in m.groups()) < THIN_REUSABLE_MIN_SEMVER: raise UpgradeError(f"reusable ref {pinned!r} predates {THIN_REUSABLE_DEFAULT_REF} and does not include code-mower-pr-ops-reusable.yml; pass {THIN_REUSABLE_DEFAULT_REF}+ or a 40-hex commit SHA", config_valid=True)  # noqa: E701
    return pinned

def _valid_reusable_job(j: Any) -> bool:
    if not isinstance(j, Mapping): return False  # noqa: E701
    if "uses" in j: return isinstance(j["uses"], str) and bool(j["uses"].strip()) and "runs-on" not in j and "steps" not in j  # noqa: E701
    ro, st = j.get("runs-on"), j.get("steps")
    ro_ok = (isinstance(ro, str) and bool(ro.strip())) or (isinstance(ro, list) and bool(ro) and all(isinstance(x, str) and bool(x.strip()) for x in ro)) or (isinstance(ro, Mapping) and bool(ro))
    return ro_ok and isinstance(st, list) and bool(st) and all(isinstance(s, Mapping) and ((isinstance(s.get("run"), str) and bool(s["run"].strip())) ^ (isinstance(s.get("uses"), str) and bool(s["uses"].strip()))) for s in st)

def _wf_runs_text(wf_t: str) -> list[str]:
    if (ym := _load_yaml_module()) is None: return []  # noqa: E701
    with contextlib.suppress(ym.YAMLError):
        if isinstance(doc := _safe_load_yaml(ym, wf_t), Mapping):
            jobs = doc.get("jobs")
            sls = [*((j.get("steps") for j in jobs.values() if isinstance(j, Mapping) and isinstance(j.get("steps"), list)) if isinstance(jobs, Mapping) else ()), *([doc["runs"]["steps"]] if isinstance(doc.get("runs"), Mapping) and isinstance(doc["runs"].get("steps"), list) else ())]
            return [str(st["run"]) for sl in sls for st in sl if isinstance(st, Mapping) and isinstance(st.get("run"), str)]
    return []

_SHELL_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SHELL_ASSIGN_LHS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]\n]+\])?\+?$")
_SHELL_REDIR_RE = re.compile(r"(\d*)(>>|<<-|<<<|<<|>\||<>|>&|<&|[<>])")
_SHELL_CMD_KEYWORDS = frozenset({"if", "then", "elif", "else", "do", "while", "until", "!", "{"})
_SHELL_CMD_RESET_OPS = frozenset({";", ";;", "|", "||", "|&", "&", "&&", "(", ")", "\n"})
_SHELL_WRAPPER_FLAGS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "env": (frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}), frozenset()),
    "command": (frozenset(), frozenset({"-v", "-V"})),
    "exec": (frozenset({"-a"}), frozenset()),
    "nohup": (frozenset(), frozenset()),
    "nice": (frozenset({"-n", "--adjustment"}), frozenset()),
    "setsid": (frozenset(), frozenset()),
    "stdbuf": (frozenset({"-i", "--input", "-o", "--output", "-e", "--error"}), frozenset()),
    "time": (frozenset({"-f", "--format", "-o", "--output"}), frozenset({"-V", "--version", "--help"})),
    "timeout": (frozenset({"-k", "--kill-after", "-s", "--signal"}), frozenset({"--help", "--version"})),
    "flock": (frozenset({"-w", "--timeout", "--wait", "-E", "--conflict-exit-code", "--fd", "--start", "--length"}), frozenset({"-h", "--help", "-V", "--version"})),
    "ionice": (frozenset({"-c", "--class", "-n", "--classdata"}), frozenset({"-p", "-P", "-u", "-h", "--help", "-V", "--version"})),
    "taskset": (frozenset(), frozenset({"-p", "--pid", "-h", "--help", "-V", "--version"})),
    "unbuffer": (frozenset(), frozenset()),
    "caffeinate": (frozenset({"-t", "-w"}), frozenset({"-h", "--help"})),
    "chronic": (frozenset(), frozenset()),
    "eatmydata": (frozenset(), frozenset()),
    "doas": (frozenset({"-u"}), frozenset({"-C"})),
    "xargs": (frozenset({"-a", "--arg-file", "-d", "--delimiter", "-E", "--eof", "-I", "-J", "-L", "--max-lines", "-n", "--max-args", "-P", "--max-procs", "-R", "-S", "-s", "--max-chars"}), frozenset({"--help", "--version"})),
    "sudo": (frozenset({"-u", "--user", "-g", "--group", "-C", "--close-from", "-h", "--host", "-p", "--prompt", "-r", "--role", "-t", "--type", "-T", "--command-timeout", "-U", "--other-user"}), frozenset({"-l", "--list", "-v", "--validate", "-V", "--version", "--help"})),
}
_GHA_CALL_ID_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_YAML12_BOOL_RE = re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")
_YAML12_LOADERS: dict[type[Any], type[Any]] = {}
_REPO_CODE_SKIP_DIRS = frozenset({".git", ".hg", ".svn", ".venv", "venv", ".tox", ".nox", ".mypy_cache", ".pytest_cache", ".ruff_cache", "__pycache__", "node_modules", ".next", ".nuxt", ".eggs", ".cache", ".idea", ".vscode", ".code-mower-standalone-venv"})
_REPO_CODE_FILENAMES = frozenset({"Makefile", "GNUmakefile", "package.json", "pyproject.toml", "tox.ini", "setup.cfg", "pytest.ini", "justfile", "Justfile", ".pre-commit-config.yaml", ".pre-commit-config.yml", "Taskfile.yml", "Taskfile.yaml", "Dockerfile"})
_REPO_CODE_SUFFIXES = frozenset({".py", ".pyi", ".sh", ".bash", ".zsh"})
_REPO_NON_CODE_SUFFIXES = frozenset({".md", ".markdown", ".mdx", ".rst", ".txt", ".adoc", ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".webp", ".woff", ".woff2", ".ttf", ".eot", ".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".whl", ".pyc", ".pyo", ".so", ".dylib", ".dll", ".exe", ".bin", ".lock"})
_TOOLS_PYTHONPATH_RE = re.compile(r"""(?i)(?:PYTHONPATH|pythonpath|sys\.path)[^\n]*tools""")


def _skip_shell_param_exp(script: str, start: int, sub_cmds: list[str] | None = None, *, outer_dq: bool = False) -> int:
    n, k, brace_d, in_sq, in_dq = len(script), start, 1, False, False
    while k < n and brace_d > 0:
        c = script[k]
        if in_sq: in_sq, k = (c != "'"), k + 1  # noqa: E701
        elif c == "\\" and k + 1 < n: k += 2  # noqa: E701
        elif in_dq:
            if script[k : k + 2] == "$(":
                inner, k = _read_shell_subst(script, k + 2, kind="$(")
                if sub_cmds is not None: sub_cmds.append(inner)  # noqa: E701
            elif c == "`":
                inner, k = _read_shell_subst(script, k + 1, kind="`", in_dq=True)
                if sub_cmds is not None: sub_cmds.append(inner)  # noqa: E701
            elif script[k : k + 2] == "${": k = _skip_shell_param_exp(script, k + 2, sub_cmds, outer_dq=True)  # noqa: E701
            else: in_dq, k = (c != '"'), k + 1  # noqa: E701
        elif c == "'" and not outer_dq: in_sq, k = True, k + 1  # noqa: E701
        elif c == '"': in_dq, k = True, k + 1  # noqa: E701
        elif script[k : k + 2] == "$(":
            inner, k = _read_shell_subst(script, k + 2, kind="$(")
            if sub_cmds is not None: sub_cmds.append(inner)  # noqa: E701
        elif c == "`":
            inner, k = _read_shell_subst(script, k + 1, kind="`", in_dq=outer_dq)
            if sub_cmds is not None: sub_cmds.append(inner)  # noqa: E701
        elif script[k : k + 2] == "${": brace_d, k = brace_d + 1, k + 2  # noqa: E701
        elif c == "}": brace_d, k = brace_d - 1, k + 1  # noqa: E701
        else: k += 1  # noqa: E701
    return k


def _read_shell_subst(script: str, start: int, *, kind: str, in_dq: bool = False) -> tuple[str, int]:
    n, k = len(script), start
    if kind == "`":
        while k < n and script[k] != "`": k += 2 if (script[k] == "\\" and k + 1 < n) else 1  # noqa: E701
        inner = script[start:k]
        return (re.sub(r'\\([\\$`"])', r"\1", inner) if in_dq else inner), (k + 1 if k < n else k)
    depth, in_sq, sub_dq, in_word, word_dirty, cmd_pos, in_cond, cond_re, after_coproc, word = 1, False, False, False, False, True, False, False, False, []
    case_stack: list[list[Any]] = []
    sub_heredocs: list[tuple[str, bool]] = []
    def _flush(*, end_word: bool = False) -> None:
        nonlocal cmd_pos, word_dirty, after_coproc
        if not word:
            if end_word and in_word:
                if not in_cond and case_stack and case_stack[-1][0] == depth and case_stack[-1][1] in {"subj", "pat"}:
                    if case_stack[-1][1] == "subj": case_stack[-1][1], cmd_pos = "in", False  # noqa: E701
                    else: case_stack[-1][2] = False  # noqa: E701
                elif cmd_pos: cmd_pos, after_coproc = False, False  # noqa: E701
            word_dirty = not end_word
            return
        w = "".join(word); word.clear()  # noqa: E702
        if not end_word: word_dirty = True; return  # noqa: E701, E702
        word_dirty = False
        if in_cond: return  # noqa: E701
        if case_stack and case_stack[-1][0] == depth:
            st = case_stack[-1][1]
            if st == "subj": case_stack[-1][1], cmd_pos = "in", False; return  # noqa: E701, E702
            if st == "in" and w == "in": case_stack[-1][1], case_stack[-1][2], cmd_pos = "pat", True, False; return  # noqa: E701, E702
            if st == "pat":
                if w == "esac" and case_stack[-1][2]: case_stack.pop(); cmd_pos = False  # noqa: E701, E702
                else: case_stack[-1][2] = False  # noqa: E701
                return
        if cmd_pos:
            if w == "case": case_stack.append([depth, "subj", False]); cmd_pos, after_coproc = False, False  # noqa: E701, E702
            elif w == "esac" and case_stack and case_stack[-1][0] == depth: case_stack.pop(); cmd_pos, after_coproc = False, False  # noqa: E701, E702
            elif w == "coproc" and not after_coproc: after_coproc = True  # noqa: E701
            elif w in _SHELL_CMD_KEYWORDS or w == "time": after_coproc = False  # noqa: E701
            elif after_coproc: after_coproc = False  # noqa: E701
            else: cmd_pos = False  # noqa: E701
    while k < n and depth > 0:
        sc = script[k]
        if in_sq: in_sq, k = (sc != "'"), k + 1  # noqa: E701
        elif sub_dq:
            if sc == "\\" and k + 1 < n: k += 2  # noqa: E701
            elif script[k : k + 3] == "$((": k = _skip_shell_arith(script, k + 3)  # noqa: E701
            elif script[k : k + 2] == "$(": _, k = _read_shell_subst(script, k + 2, kind="$(")  # noqa: E701
            elif sc == "`": _, k = _read_shell_subst(script, k + 1, kind="`", in_dq=True)  # noqa: E701
            elif script[k : k + 2] == "${": k = _skip_shell_param_exp(script, k + 2, outer_dq=True)  # noqa: E701
            else: sub_dq, k = (sc != '"'), k + 1  # noqa: E701
        elif sc == "\\" and k + 1 < n:
            if script[k + 1] in "\r\n": k += 3 if (script[k + 1] == "\r" and k + 2 < n and script[k + 2] == "\n") else 2  # noqa: E701
            else: word.clear(); word_dirty, in_word, k = True, True, k + 2  # noqa: E701, E702
        elif sc == "#" and not in_word:
            nl = script.find("\n", k); k = nl if nl >= 0 else n  # noqa: E702
        elif script[k : k + 3] == "$((":
            _flush(end_word=False); k = _skip_shell_arith(script, k + 3); in_word = True  # noqa: E702
        elif script[k : k + 2] == "$(":
            _flush(end_word=False); _, k = _read_shell_subst(script, k + 2, kind="$("); in_word = True  # noqa: E702
        elif script[k : k + 2] == "${":
            _flush(end_word=False); k = _skip_shell_param_exp(script, k + 2); in_word = True  # noqa: E702
        elif sc == "`":
            _flush(end_word=False); _, k = _read_shell_subst(script, k + 1, kind="`"); in_word = True  # noqa: E702
        elif not in_cond and script[k : k + 2] == "<<" and script[k : k + 3] != "<<<":
            _flush(end_word=True); strip_tabs = script[k : k + 3] == "<<-"; k += 3 if strip_tabs else 2  # noqa: E702
            while k < n and script[k] in " \t": k += 1  # noqa: E701
            dl, had_delim = [], False
            while k < n and script[k] not in " \t\r\n;|&()<>":
                had_delim = True
                if script[k] == "'":
                    k += 1
                    while k < n and script[k] != "'": dl.append(script[k]); k += 1  # noqa: E701, E702
                    k += int(k < n)
                elif script[k] == '"':
                    k += 1
                    while k < n and script[k] != '"':
                        if script[k] == "\\" and k + 1 < n: dl.append(script[k + 1]); k += 2  # noqa: E701, E702
                        else: dl.append(script[k]); k += 1  # noqa: E701, E702
                    k += int(k < n)
                elif script[k] == "\\" and k + 1 < n: dl.append(script[k + 1]); k += 2  # noqa: E701, E702
                else: dl.append(script[k]); k += 1  # noqa: E701, E702
            if had_delim: sub_heredocs.append(("".join(dl), strip_tabs))  # noqa: E701
            in_word = False
        elif not in_word and cmd_pos and not in_cond and script[k : k + 2] == "[[" and (k + 2 == n or script[k + 2] in " \t\r\n"):
            in_cond, cond_re, cmd_pos, after_coproc, k = True, False, False, False, k + 2
        elif in_cond and not in_word and script[k : k + 2] == "]]" and (k + 2 == n or script[k + 2] in " \t\r\n;|&)"):
            in_cond, cond_re, cmd_pos, k = False, False, False, k + 2
        elif in_cond and not in_word and script[k : k + 2] == "=~" and (k + 2 == n or script[k + 2] in " \t\r\n"):
            cond_re, k = True, k + 2
        elif in_cond and cond_re and sc == "[":
            bk = k + 1
            if bk < n and script[bk] == "^": bk += 1  # noqa: E701
            if bk < n and script[bk] == "]": bk += 1  # noqa: E701
            while bk < n and script[bk] not in "]\n":
                if script[bk] == "\\" and bk + 1 < n: bk += 2  # noqa: E701
                elif script[bk : bk + 2] in {"[:", "[.", "[="} and (cl := script.find(script[bk + 1] + "]", bk + 2)) >= 0: bk = cl + 2  # noqa: E701
                else: bk += 1  # noqa: E701
            in_word, k = True, (bk + 1 if (bk < n and script[bk] == "]") else k + 1)
        elif sc.isalnum() or sc in "_!{":
            if not word_dirty: word.append(sc)  # noqa: E701
            in_word, k = True, k + 1
        else:
            is_sep = sc in " \t\r\n;|&()"
            _flush(end_word=is_sep)
            if sc in " \t\r":
                if in_word and cond_re: cond_re = False  # noqa: E701
                in_word = False
            elif sc == "\n":
                in_word, cond_re, cmd_pos, after_coproc, k = False, False, (False if in_cond else True), False, k + 1
                while sub_heredocs and k < n:
                    delim, strip_tabs = sub_heredocs.pop(0)
                    while k < n:
                        nl = script.find("\n", k)
                        body_ln = (script[k:nl] if nl >= 0 else script[k:]).rstrip("\r")
                        k = nl + 1 if nl >= 0 else n
                        if (body_ln.lstrip("\t") if strip_tabs else body_ln) == delim: break  # noqa: E701
                continue
            elif sc == "'": in_sq, in_word = True, True  # noqa: E701
            elif sc == '"': sub_dq, in_word = True, True  # noqa: E701
            elif sc in ";|&":
                in_word, cond_re, cmd_pos, after_coproc = False, False, (False if in_cond else True), False
                if not in_cond and sc == ";" and case_stack and case_stack[-1][0] == depth and case_stack[-1][1] == "body" and script[k : k + 2] in {";;", ";&"}:
                    case_stack[-1][1], case_stack[-1][2], cmd_pos = "pat", True, False
                    k += 2 if script[k : k + 3] == ";;&" else 1
            elif sc == "(":
                if not in_cond and cmd_pos and not in_word and script[k : k + 2] == "((":
                    k = _skip_shell_arith(script, k + 2); cmd_pos, after_coproc, in_word = False, False, False; continue  # noqa: E702
                if not in_cond and case_stack and case_stack[-1][0] == depth and case_stack[-1][1] == "pat" and case_stack[-1][2] and not in_word:
                    case_stack[-1][2], cmd_pos = False, False
                else: depth, cmd_pos, after_coproc = depth + 1, (False if in_cond else True), False  # noqa: E701
                in_word = False
            elif sc == ")":
                in_word, cmd_pos, after_coproc = False, (False if in_cond else True), False
                if not in_cond and case_stack and case_stack[-1][0] == depth and case_stack[-1][1] == "pat": case_stack[-1][1] = "body"  # noqa: E701
                else: depth -= 1  # noqa: E701
            else: in_word = True  # noqa: E701
            k += 1
    return script[start : k - 1 if depth == 0 else k], k


def _skip_shell_arith(script: str, start: int, sub_cmds: list[str] | None = None) -> int:
    k, n, depth, in_sq, in_dq = start, len(script), 0, False, False
    while k < n:
        c = script[k]
        if in_sq: in_sq, k = (c != "'"), k + 1  # noqa: E701
        elif in_dq:
            if c == "\\" and k + 1 < n: k += 2  # noqa: E701
            elif script[k : k + 3] == "$((": k = _skip_shell_arith(script, k + 3, sub_cmds)  # noqa: E701
            elif script[k : k + 2] == "$(": inner, k = _read_shell_subst(script, k + 2, kind="$("); sub_cmds is not None and sub_cmds.append(inner)  # noqa: E701, E702
            elif script[k : k + 2] == "${": k = _skip_shell_param_exp(script, k + 2, sub_cmds, outer_dq=True)  # noqa: E701
            elif c == "`": inner, k = _read_shell_subst(script, k + 1, kind="`", in_dq=True); sub_cmds is not None and sub_cmds.append(inner)  # noqa: E701, E702
            else: in_dq, k = (c != '"'), k + 1  # noqa: E701
        elif c == "\\" and k + 1 < n: k += 2  # noqa: E701
        elif c == "'": in_sq, k = True, k + 1  # noqa: E701
        elif c == '"': in_dq, k = True, k + 1  # noqa: E701
        elif script[k : k + 3] == "$((": k = _skip_shell_arith(script, k + 3, sub_cmds)  # noqa: E701
        elif script[k : k + 2] == "$(": inner, k = _read_shell_subst(script, k + 2, kind="$("); sub_cmds is not None and sub_cmds.append(inner)  # noqa: E701, E702
        elif script[k : k + 2] == "${": k = _skip_shell_param_exp(script, k + 2, sub_cmds)  # noqa: E701
        elif c == "`": inner, k = _read_shell_subst(script, k + 1, kind="`"); sub_cmds is not None and sub_cmds.append(inner)  # noqa: E701, E702
        elif c == "(": depth, k = depth + 1, k + 1  # noqa: E701
        elif c == ")":
            if depth > 0: depth, k = depth - 1, k + 1  # noqa: E701
            elif script[k : k + 2] == "))": return k + 2  # noqa: E701
            else: k += 1  # noqa: E701
        else: k += 1  # noqa: E701
    return k


def _lex_shell_script(script: str) -> tuple[list[tuple[str, str, bool, bool]], list[str], dict[int, str]]:
    toks, sub_cmds, heredocs, hd_bodies, n, k, pending_hd, lex_cmd_pos, skip_redir_w = [], [], [], {}, len(script), 0, None, True, False
    def _cont(pos: int) -> int:
        return (pos + 3 if (script[pos + 1] == "\r" and pos + 2 < n and script[pos + 2] == "\n") else pos + 2) if (script[pos] == "\\" and pos + 1 < n and script[pos + 1] in "\r\n") else pos
    while k < n:
        while k < n and script[k] in " \t\r": k += 1  # noqa: E701
        if k >= n: break  # noqa: E701
        if (nk := _cont(k)) > k: k = nk; continue  # noqa: E701, E702
        if script[k] == "#":
            nl = script.find("\n", k); k = nl if nl >= 0 else n; continue  # noqa: E702
        if script[k] == "\n":
            toks.append(("\n", "op", False, False)); k += 1; pending_hd, lex_cmd_pos, skip_redir_w = None, True, False  # noqa: E702
            while heredocs and k < n:
                delim, strip_tabs, delim_quoted, hd_idx = heredocs.pop(0)
                hd_lines: list[str] = []
                while k < n:
                    nl = script.find("\n", k)
                    body_ln = (script[k:nl] if nl >= 0 else script[k:]).rstrip("\r")
                    k = nl + 1 if nl >= 0 else n
                    if (body_ln.lstrip("\t") if strip_tabs else body_ln) == delim: break  # noqa: E701
                    hd_lines.append(body_ln.lstrip("\t") if strip_tabs else body_ln)
                if hd_lines:
                    hd_body = "\n".join(hd_lines)
                    hd_bodies[hd_idx] = hd_body
                    if not delim_quoted:
                        h_k, h_n = 0, len(hd_body)
                        while h_k < h_n:
                            if hd_body[h_k] == "\\" and h_k + 1 < h_n: h_k += 2  # noqa: E701
                            elif hd_body[h_k : h_k + 3] == "$((": h_k = _skip_shell_arith(hd_body, h_k + 3, sub_cmds)  # noqa: E701
                            elif hd_body[h_k : h_k + 2] == "$(": inner, h_k = _read_shell_subst(hd_body, h_k + 2, kind="$("); sub_cmds.append(inner)  # noqa: E701, E702
                            elif hd_body[h_k] == "`": inner, h_k = _read_shell_subst(hd_body, h_k + 1, kind="`", in_dq=True); sub_cmds.append(inner)  # noqa: E701, E702
                            else: h_k += 1  # noqa: E701
            continue
        ch = script[k]
        if ch in ";|&()":
            pending_hd = None
            if script[k : k + 2] == "((" and (lex_cmd_pos or (toks and toks[-1][:4] == ("for", "word", False, False))):
                k = _skip_shell_arith(script, k + 2, sub_cmds); toks.append(("((", "word", False, False)); lex_cmd_pos, skip_redir_w = False, False  # noqa: E702
            elif ch == "&" and k + 1 < n and script[k + 1] == ">":
                end = k + 3 if (k + 2 < n and script[k + 2] == ">") else k + 2
                toks.append((script[k:end], "redir", False, False)); skip_redir_w = True; k = end  # noqa: E702
            elif script[k : k + 2] in {"&&", "||", ";;", "|&"}: toks.append((script[k : k + 2], "op", False, False)); lex_cmd_pos, skip_redir_w = True, False; k += 2  # noqa: E701, E702
            else: toks.append((ch, "op", False, False)); lex_cmd_pos, skip_redir_w = (ch in _SHELL_CMD_RESET_OPS), False; k += 1  # noqa: E701, E702
            continue
        if (m_red := _SHELL_REDIR_RE.match(script, k)):
            op, k, pending_hd = m_red.group(2), m_red.end(), None
            s = k
            if op in {">&", "<&"} and s < n:
                if script[s] == "-": s += 1  # noqa: E701
                else:
                    while s < n and script[s].isdigit(): s += 1  # noqa: E701
                    if s > k and s < n and script[s] == "-": s += 1  # noqa: E701
            if op in {">&", "<&"} and s > k and (s == n or script[s] in " \t\r\n;|&()<>"):
                toks.append((m_red.group(0) + script[k:s], "redir_self", False, False)); k = s  # noqa: E702
            else:
                toks.append((m_red.group(0), "redir", False, False))
                skip_redir_w = True
                if op in {"<<", "<<-"}: pending_hd = (op == "<<-", len(toks) - 1)  # noqa: E701
            continue
        buf, eq_assign, quoted, br_d, br_ok, br_closed = [], None, False, 0, False, False
        while k < n and (br_d > 0 or script[k] not in " \t\r\n;|&()<>"):
            c = script[k]
            if c == "'":
                quoted, eq_assign, k = True, (False if (eq_assign is None and br_d == 0) else eq_assign), k + 1
                if br_d > 0: br_ok = True  # noqa: E701
                while k < n and script[k] != "'": buf.append(script[k]); k += 1  # noqa: E701, E702
                k += int(k < n)
            elif c == '"':
                quoted, eq_assign, k = True, (False if (eq_assign is None and br_d == 0) else eq_assign), k + 1
                if br_d > 0: br_ok = True  # noqa: E701
                while k < n and script[k] != '"':
                    if (nk := _cont(k)) > k: k = nk  # noqa: E701
                    elif script[k] == "\\" and k + 1 < n and script[k + 1] in {'"', "\\", "$", "`"}: buf.append(script[k + 1]); k += 2  # noqa: E701, E702
                    elif script[k : k + 3] == "$((": end_a = _skip_shell_arith(script, k + 3, sub_cmds); buf.append(script[k:end_a]); k = end_a  # noqa: E701, E702
                    elif script[k : k + 2] == "$(": inner, k = _read_shell_subst(script, k + 2, kind="$("); sub_cmds.append(inner); buf.append(f"$({inner})")  # noqa: E701, E702
                    elif script[k : k + 2] == "${": end_p = _skip_shell_param_exp(script, k + 2, sub_cmds, outer_dq=True); buf.append(script[k:end_p]); k = end_p  # noqa: E701, E702
                    elif script[k] == "`": inner, k = _read_shell_subst(script, k + 1, kind="`", in_dq=True); sub_cmds.append(inner); buf.append(f"`{inner}`")  # noqa: E701, E702
                    else: buf.append(script[k]); k += 1  # noqa: E701, E702
                k += int(k < n)
            elif c == "\\":
                if (nk := _cont(k)) > k: k = nk  # noqa: E701
                else:
                    quoted, eq_assign = True, (False if (eq_assign is None and br_d == 0) else eq_assign)
                    if br_d > 0: br_ok = True  # noqa: E701
                    buf.append(script[k + 1] if k + 1 < n else "\\"); k += 2 if k + 1 < n else 1  # noqa: E702
            elif script[k : k + 3] == "$((":
                end_a = _skip_shell_arith(script, k + 3, sub_cmds); buf.append(script[k:end_a]); k = end_a  # noqa: E702
                if br_d > 0: br_ok = True  # noqa: E701
            elif script[k : k + 2] == "$(":
                inner, k = _read_shell_subst(script, k + 2, kind="$("); sub_cmds.append(inner); buf.append(f"$({inner})")  # noqa: E702
                if br_d > 0: br_ok = True  # noqa: E701
            elif script[k : k + 2] == "${":
                end_p = _skip_shell_param_exp(script, k + 2, sub_cmds); buf.append(script[k:end_p]); k = end_p  # noqa: E702
                if br_d > 0: br_ok = True  # noqa: E701
            elif c == "`":
                inner, k = _read_shell_subst(script, k + 1, kind="`"); sub_cmds.append(inner); buf.append(f"`{inner}`")  # noqa: E702
                if br_d > 0: br_ok = True  # noqa: E701
            else:
                if eq_assign is None and c == "[" and not br_closed and (br_d > 0 or (lex_cmd_pos and not skip_redir_w and bool(_SHELL_ENV_ASSIGN_RE.fullmatch("".join(buf))))):
                    if br_d > 0: br_ok, br_d = True, br_d + 1  # noqa: E701
                    else:
                        sk, sd, s_sq, s_dq = k + 1, 1, False, False
                        while sk < n and sd > 0:
                            sc2 = script[sk]
                            if s_sq: s_sq, sk = (sc2 != "'"), sk + 1  # noqa: E701
                            elif (nsk := _cont(sk)) > sk: sk = nsk  # noqa: E701
                            elif sc2 == "\\" and sk + 1 < n: sk += 2  # noqa: E701
                            elif s_dq:
                                if script[sk : sk + 2] == "$(": _, sk = _read_shell_subst(script, sk + 2, kind="$(")  # noqa: E701
                                elif script[sk : sk + 2] == "${": sk = _skip_shell_param_exp(script, sk + 2, outer_dq=True)  # noqa: E701
                                elif sc2 == "`": _, sk = _read_shell_subst(script, sk + 1, kind="`", in_dq=True)  # noqa: E701
                                else: s_dq, sk = (sc2 != '"'), sk + 1  # noqa: E701
                            elif sc2 == "'": s_sq, sk = True, sk + 1  # noqa: E701
                            elif sc2 == '"': s_dq, sk = True, sk + 1  # noqa: E701
                            elif script[sk : sk + 2] == "$(": _, sk = _read_shell_subst(script, sk + 2, kind="$(")  # noqa: E701
                            elif script[sk : sk + 2] == "${": sk = _skip_shell_param_exp(script, sk + 2)  # noqa: E701
                            elif sc2 == "`": _, sk = _read_shell_subst(script, sk + 1, kind="`")  # noqa: E701
                            elif sc2 == "[": sd, sk = sd + 1, sk + 1  # noqa: E701
                            elif sc2 == "]": sd, sk = sd - 1, sk + 1  # noqa: E701
                            elif sc2 in ";\n": break  # noqa: E701
                            else: sk += 1  # noqa: E701
                        if sd == 0 and sk > k + 2:
                            while sk < n and (nsk := _cont(sk)) > sk: sk = nsk  # noqa: E701
                            if sk < n and script[sk] == "+":
                                sk += 1
                                while sk < n and (nsk := _cont(sk)) > sk: sk = nsk  # noqa: E701
                            if sk < n and script[sk] == "=": br_d = 1  # noqa: E701
                elif eq_assign is None and c == "]" and br_d > 0:
                    br_d -= 1
                    if br_d == 0: br_closed = br_ok  # noqa: E701
                    else: br_ok = True  # noqa: E701
                elif eq_assign is None and br_d > 0:
                    br_ok = True
                elif c == "=" and eq_assign is None and br_d == 0:
                    eq_assign = br_closed or bool(_SHELL_ASSIGN_LHS_RE.fullmatch("".join(buf)))
                elif eq_assign is None and br_closed and c != "+":
                    br_closed = False
                buf.append(c); k += 1  # noqa: E702
        word = "".join(buf)
        toks.append((word, "word", bool(eq_assign), quoted))
        if skip_redir_w: skip_redir_w = False  # noqa: E701
        elif lex_cmd_pos and not eq_assign and (quoted or word not in _SHELL_CMD_KEYWORDS): lex_cmd_pos = False  # noqa: E701
        if pending_hd is not None: heredocs.append((word, pending_hd[0], quoted, pending_hd[1])); pending_hd = None  # noqa: E701, E702
    return toks, sub_cmds, hd_bodies


def _extract_gh_workflow_run_targets(run_text: str, _depth: int = 0) -> set[str]:
    if _depth >= 8: return set()  # noqa: E701
    val_flags, targets = {"-f", "--raw-field", "-F", "--field", "-r", "--ref", "-R", "--repo"}, set()
    toks, sub_cmds, hd_bodies = _lex_shell_script(run_text)
    [targets.update(_extract_gh_workflow_run_targets(sub, _depth + 1)) for sub in sub_cmds]
    stdin_fds: dict[str, str | None] = {"0": None}
    pipe_fds: set[str] = {"1"}
    def _skip_redirs(pos: int, *, track_stdin: bool = False) -> int:
        while pos < len(toks) and toks[pos][1] in {"redir", "redir_self"}:
            rtk, rk = toks[pos][0], toks[pos][1]
            if track_stdin:
                if rtk in {"&>", "&>>"}: pipe_fds.discard("1"); pipe_fds.discard("2")  # noqa: E701, E702
                elif (mr := _SHELL_REDIR_RE.match(rtk)):
                    lhs_fd, rop, tail = (mr.group(1) or ("0" if mr.group(2).startswith("<") else "1")), mr.group(2), rtk[mr.end() :]
                    if rop in {"<<", "<<-"}: stdin_fds[lhs_fd] = hd_bodies.get(pos)  # noqa: E701
                    elif rop == "<<<" and pos + 1 < len(toks) and toks[pos + 1][1] == "word": stdin_fds[lhs_fd] = toks[pos + 1][0]  # noqa: E701
                    elif rop in {"<", "<>"}: stdin_fds[lhs_fd] = None  # noqa: E701
                    if rop in {">", ">>", ">|", "<>"}: pipe_fds.discard(lhs_fd)  # noqa: E701
                    elif rop in {">&", "<&"}:
                        tgt = tail if rk == "redir_self" else (toks[pos + 1][0] if (pos + 1 < len(toks) and toks[pos + 1][1] == "word") else "")
                        mv = tgt.endswith("-") and tgt[:-1].isdigit()
                        src_fd = tgt[:-1] if mv else (tgt if tgt.isdigit() else "")
                        if src_fd and src_fd in pipe_fds: pipe_fds.add(lhs_fd)  # noqa: E701
                        else: pipe_fds.discard(lhs_fd)  # noqa: E701
                        stdin_fds[lhs_fd] = stdin_fds.get(src_fd) if src_fd else None
                        if mv: pipe_fds.discard(src_fd); stdin_fds.pop(src_fd, None)  # noqa: E701, E702
            pos += 1 if rk == "redir_self" else (2 if (pos + 1 < len(toks) and toks[pos + 1][1] == "word") else 1)
        return pos
    def _consume_opt_arg(pos: int, *, track_stdin: bool = False) -> tuple[str | None, int]:
        aj = _skip_redirs(pos, track_stdin=track_stdin)
        return (toks[aj][0], aj + 1) if (aj < len(toks) and toks[aj][1] == "word") else (None, aj)
    def _splice_env_split(start: int, end: int, raw_s: str) -> None:
        nonlocal hd_bodies, group_trailing_stdin
        rep = [(t, "word", e, q) for t, knd, e, q in _lex_shell_script(raw_s)[0] if not (knd == "op" and t == "\n")]
        delta = len(rep) - (end - start)
        toks[start:end] = rep
        if delta and hd_bodies: hd_bodies = {(hk + delta if hk >= end else hk): hv for hk, hv in hd_bodies.items() if not (start <= hk < end)}  # noqa: E701
        if delta and group_trailing_stdin: group_trailing_stdin = {(gk + delta if gk >= end else gk): gv for gk, gv in group_trailing_stdin.items() if not (start <= gk < end)}  # noqa: E701
    def _scan_group_stdin(start_pos: int) -> tuple[bool, str | None]:
        tmp_in: dict[str, str | None] = {}
        has_in, rp = False, start_pos
        while rp < len(toks) and toks[rp][1] in {"redir", "redir_self"}:
            rtk, rk = toks[rp][0], toks[rp][1]
            if (mr := _SHELL_REDIR_RE.match(rtk)):
                lfd, rop, tail = (mr.group(1) or ("0" if mr.group(2).startswith("<") else "1")), mr.group(2), rtk[mr.end() :]
                if rop in {"<<", "<<-"}: tmp_in[lfd] = hd_bodies.get(rp); has_in = has_in or lfd == "0"  # noqa: E701, E702
                elif rop == "<<<" and rp + 1 < len(toks) and toks[rp + 1][1] == "word": tmp_in[lfd] = toks[rp + 1][0]; has_in = has_in or lfd == "0"  # noqa: E701, E702
                elif rop in {"<", "<>"}: tmp_in[lfd] = None; has_in = has_in or lfd == "0"  # noqa: E701, E702
                elif rop in {">&", "<&"}:
                    tgt = tail if rk == "redir_self" else (toks[rp + 1][0] if (rp + 1 < len(toks) and toks[rp + 1][1] == "word") else "")
                    mv = tgt.endswith("-") and tgt[:-1].isdigit()
                    sfd = tgt[:-1] if mv else (tgt if tgt.isdigit() else "")
                    tmp_in[lfd] = tmp_in.get(sfd) if sfd else None
                    if lfd == "0": has_in = True  # noqa: E701
                    if mv: tmp_in.pop(sfd, None)  # noqa: E701
            rp += 1 if rk == "redir_self" else (2 if (rp + 1 < len(toks) and toks[rp + 1][1] == "word") else 1)
        return has_in, tmp_in.get("0")
    group_trailing_stdin: dict[int, str | None] = {}
    g_stk: list[tuple[str, int]] = []
    g_cpos, gi = True, 0
    while gi < len(toks):
        gtk, gkind, _, gq = toks[gi]
        if gkind == "op":
            if gtk == "(" and g_cpos: g_stk.append(("(", gi)); g_cpos = True  # noqa: E701, E702
            elif gtk == ")":
                if g_stk and g_stk[-1][0] == "(":
                    _, op_i = g_stk.pop()
                    has_in, g_val = _scan_group_stdin(gi + 1)
                    if has_in: group_trailing_stdin[op_i] = g_val  # noqa: E701
                g_cpos = True
            else: g_cpos = gtk in _SHELL_CMD_RESET_OPS  # noqa: E701
            gi += 1; continue  # noqa: E702
        if gkind in {"redir", "redir_self"}: gi += 1 if gkind == "redir_self" else (2 if (gi + 1 < len(toks) and toks[gi + 1][1] == "word") else 1); continue  # noqa: E701, E702
        if not gq and gtk == "case" and g_cpos: g_stk.append(("case", -1)); g_cpos = False  # noqa: E701, E702
        elif not gq and gtk == "esac" and g_stk and g_stk[-1][0] == "case": g_stk.pop(); g_cpos = False  # noqa: E701, E702
        elif not gq and gtk == "{" and g_cpos: g_stk.append(("{", gi)); g_cpos = True  # noqa: E701, E702
        elif not gq and gtk == "}" and g_stk and g_stk[-1][0] == "{":
            _, op_i = g_stk.pop()
            has_in, g_val = _scan_group_stdin(gi + 1)
            if has_in: group_trailing_stdin[op_i] = g_val  # noqa: E701
            g_cpos = False
        elif g_cpos and (gq or gtk not in _SHELL_CMD_KEYWORDS): g_cpos = False  # noqa: E701
        gi += 1
    i, cmd_pos, pipe_stdin, next_pipe_stdin, awaiting_pipe_cmd, group_outs, group_ins = 0, True, None, None, False, [], []
    while i < len(toks):
        tk, kind, is_env, quoted = toks[i]
        if kind == "op":
            if tk == "\n" and awaiting_pipe_cmd: cmd_pos, i = True, i + 1; continue  # noqa: E701, E702
            if tk == "(":
                if not awaiting_pipe_cmd: pipe_stdin, stdin_fds["0"] = (group_ins[-1] if group_ins else None), (group_ins[-1] if group_ins else None)  # noqa: E701
                if i in group_trailing_stdin: pipe_stdin, stdin_fds["0"] = group_trailing_stdin[i], group_trailing_stdin[i]  # noqa: E701
                group_outs.append([]); group_ins.append(stdin_fds.get("0"))  # noqa: E702
                next_pipe_stdin = None
                pipe_fds.clear(); pipe_fds.add("1")  # noqa: E702
                cmd_pos, i = True, i + 1; continue  # noqa: E702
            if tk == ")":
                g_out = group_outs.pop() if group_outs else []
                if group_ins: group_ins.pop()  # noqa: E701
                awaiting_pipe_cmd, pipe_stdin = False, (group_ins[-1] if group_ins else None)
                stdin_fds.clear(); stdin_fds["0"] = pipe_stdin  # noqa: E702
                pipe_fds.clear(); pipe_fds.add("1")  # noqa: E702
                i = _skip_redirs(i + 1, track_stdin=True)
                next_pipe_stdin = "\n".join(g_out) if (g_out and "1" in pipe_fds) else None
                if group_outs and next_pipe_stdin: group_outs[-1].append(next_pipe_stdin)  # noqa: E701
                cmd_pos = True; continue  # noqa: E702
            awaiting_pipe_cmd = tk in {"|", "|&"}
            if awaiting_pipe_cmd and group_outs and group_outs[-1] and next_pipe_stdin == group_outs[-1][-1]: group_outs[-1].pop()  # noqa: E701
            pipe_stdin = (next_pipe_stdin if "1" in pipe_fds else None) if awaiting_pipe_cmd else (group_ins[-1] if group_ins else None)
            next_pipe_stdin = None
            stdin_fds.clear(); stdin_fds["0"] = pipe_stdin  # noqa: E702
            pipe_fds.clear(); pipe_fds.add("1")  # noqa: E702
            cmd_pos, i = (tk in _SHELL_CMD_RESET_OPS), i + 1; continue  # noqa: E702
        if kind in {"redir", "redir_self"}: i = _skip_redirs(i, track_stdin=True); continue  # noqa: E701, E702
        if not quoted and tk == "}" and group_outs:
            g_out = group_outs.pop()
            if group_ins: group_ins.pop()  # noqa: E701
            awaiting_pipe_cmd, pipe_stdin = False, (group_ins[-1] if group_ins else None)
            stdin_fds.clear(); stdin_fds["0"] = pipe_stdin  # noqa: E702
            pipe_fds.clear(); pipe_fds.add("1")  # noqa: E702
            i = _skip_redirs(i + 1, track_stdin=True)
            next_pipe_stdin = "\n".join(g_out) if (g_out and "1" in pipe_fds) else None
            if group_outs and next_pipe_stdin: group_outs[-1].append(next_pipe_stdin)  # noqa: E701
            cmd_pos = False; continue  # noqa: E702
        if not cmd_pos or (not quoted and tk in _SHELL_CMD_KEYWORDS):
            if not quoted and tk == "{":
                if i in group_trailing_stdin: pipe_stdin, stdin_fds["0"] = group_trailing_stdin[i], group_trailing_stdin[i]  # noqa: E701
                group_outs.append([]); group_ins.append(stdin_fds.get("0"))  # noqa: E702
            i += 1; continue  # noqa: E702
        awaiting_pipe_cmd = False
        if not quoted and tk in {"function", "coproc"}:
            i += 1
            if tk == "function" and i < len(toks) and toks[i][1] == "word":
                i += 1
                if i + 1 < len(toks) and toks[i][:2] == ("(", "op") and toks[i + 1][:2] == (")", "op"): i += 2  # noqa: E701
            elif tk == "coproc" and i + 1 < len(toks) and toks[i][1] == "word" and (toks[i + 1][:2] == ("(", "op") or (toks[i + 1][1] == "word" and not toks[i + 1][3] and toks[i + 1][0] in {"{", "if", "while", "until", "for", "case", "select", "[["})): i += 1  # noqa: E701
            continue
        if is_env:
            if tk.endswith("=") and i + 1 < len(toks) and toks[i + 1][:2] == ("(", "op"):
                i, depth = i + 2, 1
                while i < len(toks) and depth > 0:
                    if toks[i][:2] == ("(", "op"): depth += 1  # noqa: E701
                    elif toks[i][:2] == (")", "op"): depth -= 1  # noqa: E701
                    i += 1
                continue
            i += 1; continue  # noqa: E702
        wname = tk if tk in {"exec", "builtin", "eval"} else (tk.rsplit("/", 1)[-1] if "/" in tk else tk)
        if tk == "builtin":
            j = _skip_redirs(i + 1)
            if j < len(toks) and toks[j][:2] == ("--", "word"): j = _skip_redirs(j + 1)  # noqa: E701
            cmd_pos, i = (j < len(toks) and toks[j][1] == "word" and toks[j][0] in {"builtin", "command", "exec", "eval"}), j; continue  # noqa: E702
        if tk == "eval":
            j, ev_args, end_opt = i + 1, [], False
            while j < len(toks) and toks[j][1] != "op":
                if toks[j][1] in {"redir", "redir_self"}: j = _skip_redirs(j); continue  # noqa: E701, E702
                if not ev_args and not end_opt and toks[j][0] == "--": end_opt = True; j += 1; continue  # noqa: E701, E702
                ev_args.append(toks[j][0]); j += 1  # noqa: E702
            if ev_args: targets.update(_extract_gh_workflow_run_targets(" ".join(ev_args), _depth + 1))  # noqa: E701
            cmd_pos, i = False, j; continue  # noqa: E702
        if wname in {"echo", "printf", "cat"}:
            j, p_args, p_flags = i + 1, [], (wname == "echo")
            while j < len(toks) and toks[j][1] != "op":
                if toks[j][1] in {"redir", "redir_self"}: j = _skip_redirs(j, track_stdin=True); continue  # noqa: E701, E702
                wtk = toks[j][0]
                if p_flags and wtk.startswith("-") and len(wtk) > 1 and set(wtk[1:]) <= {"n", "e", "E"}: j += 1; continue  # noqa: E701, E702
                if wname == "printf" and not p_args and wtk == "--": j += 1; continue  # noqa: E701, E702
                p_flags = False; p_args.append(wtk); j += 1  # noqa: E702
            if "1" in pipe_fds:
                if wname == "echo": next_pipe_stdin = " ".join(p_args)  # noqa: E701
                elif wname == "printf" and p_args:
                    fmt, fargs = p_args[0].replace("\\n", "\n"), p_args[1:]
                    if not fargs: next_pipe_stdin = fmt  # noqa: E701
                    elif "%s" in fmt:
                        parts, out_p, ai = fmt.split("%s"), [], 0
                        while ai < len(fargs):
                            out_p.append(parts[0])
                            for p_seg in parts[1:]:
                                out_p.append((fargs[ai] if ai < len(fargs) else "") + p_seg)
                                ai += 1
                        next_pipe_stdin = "".join(out_p)
                    else: next_pipe_stdin = fmt  # noqa: E701
                elif wname == "cat" and (not p_args or p_args == ["-"]): next_pipe_stdin = stdin_fds.get("0")  # noqa: E701
                if group_outs and next_pipe_stdin: group_outs[-1].append(next_pipe_stdin)  # noqa: E701
            cmd_pos, i = False, j; continue  # noqa: E702
        if wname in {"sh", "bash", "zsh", "dash", "ksh"}:
            j, saw_c, saw_s, sh_abort = i + 1, False, False, False
            while j < len(toks) and toks[j][1] != "op":
                if toks[j][1] in {"redir", "redir_self"}: j = _skip_redirs(j, track_stdin=True); continue  # noqa: E701, E702
                wtk = toks[j][0]
                if wtk in {"--", "-"}: j += 1; break  # noqa: E701, E702
                if wtk in {"--help", "--version"}: sh_abort = True; j += 1; break  # noqa: E701, E702
                if wtk in {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}:
                    oval, j = _consume_opt_arg(j + 1, track_stdin=True)
                    if wtk == "-o" and oval == "noexec": sh_abort = True  # noqa: E701
                elif wtk.startswith("-") and not wtk.startswith("--") and len(wtk) > 1:
                    if "c" in wtk[1:]: saw_c = True  # noqa: E701
                    if "s" in wtk[1:]: saw_s = True  # noqa: E701
                    if "n" in wtk[1:]: sh_abort = True  # noqa: E701
                    oval, j = _consume_opt_arg(j + 1, track_stdin=True) if wtk[-1] in {"o", "O"} else (None, j + 1)
                    if wtk[-1] == "o" and oval == "noexec": sh_abort = True  # noqa: E701
                elif wtk.startswith("+") and len(wtk) > 1: j += 1  # noqa: E701
                elif wtk.startswith("--"): j += 1  # noqa: E701
                else: break  # noqa: E701
            j = _skip_redirs(j, track_stdin=True)
            pos_arg = toks[j][0] if (j < len(toks) and toks[j][1] == "word") else None
            ej = j + int(pos_arg is not None)
            while ej < len(toks) and toks[ej][1] != "op":
                if toks[ej][1] in {"redir", "redir_self"}: ej = _skip_redirs(ej, track_stdin=True)  # noqa: E701
                else: ej += 1  # noqa: E701
            if not sh_abort and saw_c and pos_arg is not None: targets.update(_extract_gh_workflow_run_targets(pos_arg, _depth + 1))  # noqa: E701
            elif not sh_abort and not saw_c:
                sh_fd = "0" if (saw_s or pos_arg is None or pos_arg == "/dev/stdin") else (pos_arg.rsplit("/", 1)[-1] if pos_arg.startswith(("/dev/fd/", "/proc/self/fd/")) and pos_arg.rsplit("/", 1)[-1].isdigit() else None)
                if sh_fd is not None and (sh_src := stdin_fds.get(sh_fd)): targets.update(_extract_gh_workflow_run_targets(sh_src, _depth + 1))  # noqa: E701
            cmd_pos, i = False, ej; continue  # noqa: E702
        if wname in _SHELL_WRAPPER_FLAGS and (wname != "exec" or tk == wname):
            w_val, w_abort = _SHELL_WRAPPER_FLAGS[wname]
            s_val, s_abort = {f[1] for f in w_val if len(f) == 2 and f[0] == "-"}, {f[1] for f in w_abort if len(f) == 2 and f[0] == "-"}
            j, aborted, split_used, flock_fd, flock_c_opt, flock_nf, flock_cl = i + 1, False, False, False, False, False, False
            while j < len(toks) and toks[j][1] != "op":
                if toks[j][1] in {"redir", "redir_self"}: j = _skip_redirs(j, track_stdin=True); continue  # noqa: E701, E702
                wtk, _, wenv, _ = toks[j]
                if wtk == "--": j += 1; break  # noqa: E701, E702
                if wtk.startswith("--"):
                    if wtk in w_abort: aborted, j = True, j + 1; break  # noqa: E701, E702
                    if wname == "flock":
                        if wtk == "--no-fork": flock_nf, j = True, j + 1; continue  # noqa: E701, E702
                        if wtk == "--close": flock_cl, j = True, j + 1; continue  # noqa: E701, E702
                        if wtk == "--fd" or wtk.startswith("--fd="):
                            flock_fd = True
                            if wtk == "--fd":
                                fd_v, j = _consume_opt_arg(j + 1, track_stdin=True)
                                if fd_v is None: aborted = True; break  # noqa: E701, E702
                            else: j += 1  # noqa: E701
                            continue
                        if wtk == "--command": flock_c_opt, j = True, j + 1; continue  # noqa: E701, E702
                        if wtk.startswith("--command="): aborted, j = True, j + 1; break  # noqa: E701, E702
                    if wname == "env" and not split_used and (wtk == "--split-string" or wtk.startswith("--split-string=")):
                        raw_s, end_j = _consume_opt_arg(j + 1, track_stdin=True) if wtk == "--split-string" else (wtk[15:], j + 1)
                        if raw_s is not None: _splice_env_split(j, end_j, raw_s); split_used = True; continue  # noqa: E701, E702
                    _, j = _consume_opt_arg(j + 1, track_stdin=True) if wtk in w_val else (None, j + 1); continue  # noqa: E702
                if wtk.startswith("-") and len(wtk) > 1:
                    needs_arg, split_now = False, False
                    for ci, ch in enumerate(wtk[1:]):
                        if ch in s_abort: aborted = True; break  # noqa: E701, E702
                        if wname == "flock" and ch == "F": flock_nf = True  # noqa: E701
                        if wname == "flock" and ch == "o": flock_cl = True  # noqa: E701
                        if wname == "flock" and ch == "c": flock_c_opt = True; continue  # noqa: E701, E702
                        if ch in s_val:
                            if wname == "env" and ch == "S" and not split_used:
                                raw_s, end_j = (wtk[ci + 2 :], j + 1) if ci + 2 < len(wtk) else _consume_opt_arg(j + 1, track_stdin=True)
                                if raw_s is not None: _splice_env_split(j, end_j, raw_s); split_used = split_now = True; break  # noqa: E701, E702
                            needs_arg = (ci + 2 == len(wtk)); break  # noqa: E702
                    if aborted: j += 1; break  # noqa: E701, E702
                    if split_now: continue  # noqa: E701
                    _, j = _consume_opt_arg(j + 1, track_stdin=True) if needs_arg else (None, j + 1); continue  # noqa: E702
                if (wname == "env" and wtk == "-") or (wname in {"env", "sudo"} and (wenv or ("=" in wtk and bool(_SHELL_ENV_ASSIGN_RE.fullmatch(wtk.split("=", 1)[0]))))): j += 1  # noqa: E701
                else: break  # noqa: E701
            if wname == "flock" and flock_nf and flock_cl: aborted = True  # noqa: E701
            if not aborted and wname == "flock" and flock_c_opt:
                fc, pj = _consume_opt_arg(j, track_stdin=True)
                pj2 = _skip_redirs(pj, track_stdin=True)
                if flock_fd and fc is not None and (pj2 >= len(toks) or toks[pj2][1] != "word"): targets.update(_extract_gh_workflow_run_targets(fc, _depth + 1))  # noqa: E701
                cmd_pos, i = False, pj; continue  # noqa: E702
            if not aborted and (wname in {"timeout", "taskset"} or (wname == "flock" and not flock_fd)) and (j := _skip_redirs(j, track_stdin=True)) < len(toks) and toks[j][1] == "word": j += 1  # noqa: E701
            if not aborted and wname == "flock" and not flock_fd and (j := _skip_redirs(j, track_stdin=True)) < len(toks) and toks[j][:2] in {("-c", "word"), ("--command", "word")}:
                fc, j = _consume_opt_arg(j + 1, track_stdin=True)
                pj = _skip_redirs(j, track_stdin=True)
                if fc is not None and (pj >= len(toks) or toks[pj][1] != "word"): targets.update(_extract_gh_workflow_run_targets(fc, _depth + 1))  # noqa: E701
                cmd_pos, i = False, j; continue  # noqa: E702
            cmd_pos, i = (not aborted), j; continue  # noqa: E702
        if (tk == "gh" or tk.endswith("/gh")) and (w1 := _skip_redirs(i + 1)) < len(toks) and toks[w1][:2] == ("workflow", "word") and (w2 := _skip_redirs(w1 + 1)) < len(toks) and toks[w2][:2] == ("run", "word"):
            j = w2 + 1
            while j < len(toks) and toks[j][1] != "op":
                if toks[j][1] in {"redir", "redir_self"}: j = _skip_redirs(j); continue  # noqa: E701, E702
                ftk = toks[j][0]
                if ftk == "--": j += 1; break  # noqa: E701, E702
                if ftk in val_flags: _, j = _consume_opt_arg(j + 1)  # noqa: E701
                elif ftk.startswith("-"): j += 1  # noqa: E701
                else: break  # noqa: E701
            if (j := _skip_redirs(j)) < len(toks) and toks[j][1] == "word": targets.add(toks[j][0]); j += 1  # noqa: E701, E702
            cmd_pos, i = False, j; continue  # noqa: E702
        cmd_pos, i = False, i + 1
    return targets


def _yaml12_safe_load(yaml_mod: Any, text: str) -> Any:
    base = _no_date_loader_cls(getattr(yaml_mod, "CSafeLoader", yaml_mod.SafeLoader))
    if (loader := _YAML12_LOADERS.get(base)) is None:
        class _Yaml12Loader(base):
            def construct_mapping(self, node: Any, deep: bool = False) -> dict[Any, Any]:
                seen: set[tuple[type[Any], Any]] = set()
                for k_node, _ in node.value:
                    key = self.construct_object(k_node, deep=deep)
                    try: tag = (type(key), key); dup = tag in seen  # noqa: E701, E702
                    except TypeError as exc: raise yaml_mod.constructor.ConstructorError(None, None, "unhashable key", k_node.start_mark) from exc  # noqa: E701
                    if dup: raise yaml_mod.constructor.ConstructorError(None, None, f"duplicate key {key!r}", k_node.start_mark)  # noqa: E701
                    seen.add(tag)
                return super().construct_mapping(node, deep=deep)
        res = {ch: [(tag, rx) for tag, rx in ents if tag != "tag:yaml.org,2002:bool"] for ch, ents in base.yaml_implicit_resolvers.items()}
        for ch in ("t", "T", "f", "F"): res.setdefault(ch, []).append(("tag:yaml.org,2002:bool", _YAML12_BOOL_RE))  # noqa: E701
        _Yaml12Loader.yaml_implicit_resolvers = res
        loader = _YAML12_LOADERS[base] = _Yaml12Loader
    return yaml_mod.load(text, Loader=loader)


_GHA_DEC_NUM_RE = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_GHA_HEX_NUM_RE = re.compile(r"0x[0-9a-fA-F]+")
_GHA_OCT_NUM_RE = re.compile(r"0o[0-7]+")
_GHA_STR_RE = re.compile(r"'(?:[^']|'')*'")
_GHA_LITERAL_WORDS = frozenset({"true", "false", "null", "NaN", "Infinity"})
_GHA_FN_ARITY: dict[str, tuple[int, int]] = {"case": (3, 255), "contains": (2, 2), "endswith": (2, 2), "format": (1, 255), "join": (1, 2), "startswith": (2, 2), "tojson": (1, 1), "fromjson": (1, 1)}
_GHA_INPUT_DEFAULT_CONTEXTS = frozenset({"github", "inputs", "vars"})
_GHA_CALLER_WITH_CONTEXTS = frozenset({"github", "inputs", "vars", "needs", "strategy", "matrix"})
_GHA_OUTPUT_VALUE_CONTEXTS = frozenset({"github", "inputs", "vars", "jobs"})


def _is_gha_number(tok: str) -> bool:
    if tok == "-Infinity" or _GHA_DEC_NUM_RE.fullmatch(tok): return True  # noqa: E701
    if _GHA_HEX_NUM_RE.fullmatch(tok): return int(tok[2:], 16) <= 0xFFFFFFFF  # noqa: E701
    return bool(_GHA_OCT_NUM_RE.fullmatch(tok)) and int(tok[2:], 8) <= 0xFFFFFFFF


def _valid_gha_expr_body(body: str, *, allowed_contexts: frozenset[str] = _GHA_INPUT_DEFAULT_CONTEXTS) -> bool:
    if len(body) > 21000: return False  # noqa: E701
    toks: list[tuple[str, str]] = []
    pos, n = 0, len(body)
    while pos < n:
        while pos < n and body[pos].isspace(): pos += 1  # noqa: E701
        if pos >= n: break  # noqa: E701
        ch = body[pos]
        expect_num_dot = not toks or toks[-1][0] in {"op", "not"} or toks[-1][1] in {"(", "[", ","}
        if ch == "'":
            if not (m := _GHA_STR_RE.match(body, pos)): return False  # noqa: E701
            toks.append(("lit", m.group(0))); pos = m.end()  # noqa: E702
        elif ch in "()[].,*" and not (ch == "." and expect_num_dot):
            toks.append(("sym", ch)); pos += 1  # noqa: E702
        elif ch in "!><=&|":
            if body[pos : pos + 2] in {"==", "!=", "<=", ">=", "&&", "||"}: toks.append(("op", body[pos : pos + 2])); pos += 2  # noqa: E701, E702
            elif ch == "!": toks.append(("not", "!")); pos += 1  # noqa: E701, E702
            elif ch in "<>": toks.append(("op", ch)); pos += 1  # noqa: E701, E702
            else: return False  # noqa: E701
        elif ch in "+-0123456789" or (ch == "." and expect_num_dot):
            end = pos + 1
            while end < n and body[end] not in "()[],!><=&|" and not body[end].isspace(): end += 1  # noqa: E701
            num = body[pos:end]
            if not _is_gha_number(num): return False  # noqa: E701
            toks.append(("lit", num)); pos = end  # noqa: E702
        else:
            end = pos + 1
            while end < n and body[end] not in "()[],.!><=&|" and not body[end].isspace(): end += 1  # noqa: E701
            w = body[pos:end]
            if not _GHA_CALL_ID_RE.fullmatch(w): return False  # noqa: E701
            toks.append(("word", w)); pos = end  # noqa: E702
    if not toks: return False  # noqa: E701
    idx, nt = 0, len(toks)
    def _parse_expr(depth: int) -> bool:
        nonlocal idx
        if depth > 50 or not _parse_unary(depth): return False  # noqa: E701
        while idx < nt and toks[idx][0] == "op":
            idx += 1
            if not _parse_unary(depth): return False  # noqa: E701
        return True
    def _parse_unary(depth: int) -> bool:
        nonlocal idx
        while idx < nt and toks[idx][0] == "not": idx += 1  # noqa: E701
        return _parse_postfix(depth)
    def _parse_postfix(depth: int) -> bool:
        nonlocal idx
        if idx >= nt: return False  # noqa: E701
        knd, val = toks[idx]
        if knd == "lit" or (knd == "word" and val in _GHA_LITERAL_WORDS):
            idx += 1; return True  # noqa: E702
        if knd == "sym" and val == "(":
            idx += 1
            if not _parse_expr(depth + 1) or idx >= nt or toks[idx] != ("sym", ")"): return False  # noqa: E701
            idx += 1
        elif knd == "word":
            idx += 1
            if idx < nt and toks[idx] == ("sym", "("):
                fn = val.lower()
                if fn not in _GHA_FN_ARITY: return False  # noqa: E701
                idx += 1
                argc = 0
                if idx < nt and toks[idx] != ("sym", ")"):
                    if not _parse_expr(depth + 1): return False  # noqa: E701
                    argc = 1
                    while idx < nt and toks[idx] == ("sym", ","):
                        idx += 1
                        if not _parse_expr(depth + 1): return False  # noqa: E701
                        argc += 1
                lo, hi = _GHA_FN_ARITY[fn]
                if idx >= nt or toks[idx] != ("sym", ")") or not (lo <= argc <= hi) or (fn == "case" and argc % 2 == 0): return False  # noqa: E701
                idx += 1
            elif val.lower() not in allowed_contexts: return False  # noqa: E701
        else: return False  # noqa: E701
        while idx < nt and toks[idx][0] == "sym" and toks[idx][1] in {".", "["}:
            if toks[idx][1] == ".":
                idx += 1
                if idx >= nt or not (toks[idx][0] == "word" or toks[idx] == ("sym", "*")): return False  # noqa: E701
                idx += 1
            else:
                if depth >= 50: return False  # noqa: E701
                idx += 1
                if idx < nt and toks[idx] == ("sym", "*"): idx += 1  # noqa: E701
                elif not _parse_expr(depth + 1): return False  # noqa: E701
                if idx >= nt or toks[idx] != ("sym", "]"): return False  # noqa: E701
                idx += 1
        return True
    return _parse_expr(0) and idx == nt


def _extract_gha_expr_segments(val: str) -> tuple[list[str], bool] | None:
    segs, k, n, full_bounds = [], 0, len(val), None
    while (pos := val.find("${{", k)) >= 0:
        p, in_sq, found = pos + 3, False, False
        while p < n:
            if in_sq:
                if val[p : p + 2] == "''": p += 2  # noqa: E701
                elif val[p] == "'": in_sq, p = False, p + 1  # noqa: E701
                else: p += 1  # noqa: E701
            elif val[p] == "'": in_sq, p = True, p + 1  # noqa: E701
            elif val[p : p + 2] == "}}": segs.append(val[pos + 3 : p]); full_bounds = (pos, p + 2); k, found = p + 2, True; break  # noqa: E701, E702
            else: p += 1  # noqa: E701
        if not found: return None  # noqa: E701
    is_full = len(segs) == 1 and full_bounds is not None and not val[: full_bounds[0]].strip() and not val[full_bounds[1] :].strip()
    return segs, is_full


def _valid_reusable_input_value(val: Any, input_type: str, *, allowed_contexts: frozenset[str] = _GHA_INPUT_DEFAULT_CONTEXTS) -> bool:
    if isinstance(val, str):
        parsed = _extract_gha_expr_segments(val)
        if parsed is None: return False  # noqa: E701
        segs, is_full = parsed
        if is_full: return _valid_gha_expr_body(segs[0], allowed_contexts=allowed_contexts)  # noqa: E701
        return input_type == "string" and all(_valid_gha_expr_body(s, allowed_contexts=allowed_contexts) for s in segs)
    if input_type == "boolean": return isinstance(val, bool)  # noqa: E701
    if input_type == "number": return (isinstance(val, int) and not isinstance(val, bool)) or (isinstance(val, float) and val == val and abs(val) != float("inf"))  # noqa: E701
    return False


def _valid_reusable_workflow_call_schema(wc: Mapping[str, Any]) -> bool:
    if not set(wc) <= {"inputs", "secrets", "outputs"}: return False  # noqa: E701
    if ("inputs" in wc and wc["inputs"] is not None and not isinstance(wc["inputs"], Mapping)) or ("secrets" in wc and wc["secrets"] is not None and not isinstance(wc["secrets"], Mapping)) or ("outputs" in wc and wc["outputs"] is not None and not isinstance(wc["outputs"], Mapping)): return False  # noqa: E701
    for key, spec in (wc.get("inputs") or {}).items():
        if not isinstance(key, str) or not _GHA_CALL_ID_RE.fullmatch(key) or not isinstance(spec, Mapping) or not set(spec) <= {"description", "required", "default", "type"} or not isinstance(in_type := spec.get("type"), str) or in_type not in {"boolean", "number", "string"}: return False  # noqa: E701
        if ("required" in spec and not isinstance(spec["required"], bool)) or ("description" in spec and spec["description"] is not None and not isinstance(spec["description"], str)) or ("default" in spec and not _valid_reusable_input_value(spec["default"], in_type)): return False  # noqa: E701
    for key, spec in (wc.get("secrets") or {}).items():
        if not isinstance(key, str) or not _GHA_CALL_ID_RE.fullmatch(key) or (spec is not None and (not isinstance(spec, Mapping) or not set(spec) <= {"description", "required"} or ("required" in spec and not isinstance(spec["required"], bool)) or ("description" in spec and spec["description"] is not None and not isinstance(spec["description"], str)))): return False  # noqa: E701
    for key, spec in (wc.get("outputs") or {}).items():
        if not isinstance(key, str) or not _GHA_CALL_ID_RE.fullmatch(key) or not isinstance(spec, Mapping) or not set(spec) <= {"description", "value"} or not isinstance(spec.get("value"), str) or not _valid_reusable_input_value(spec["value"], "string", allowed_contexts=_GHA_OUTPUT_VALUE_CONTEXTS) or ("description" in spec and spec["description"] is not None and not isinstance(spec["description"], str)): return False  # noqa: E701
    return True


def _verify_thin_reusable_ref(pinned_ref: str, *, caller_workflows: Sequence[tuple[str, str]], require_verified: bool) -> str | None:
    if (gh_path := shutil.which("gh")) and (yaml_mod := _load_yaml_module()):
        ok_all = True
        for _rel, caller_text in caller_workflows:
            try: c_doc = _yaml12_safe_load(yaml_mod, caller_text)  # noqa: E701
            except yaml_mod.YAMLError as exc: raise UpgradeError(f"rendered caller workflow {_rel} is not valid YAML: {exc}", config_valid=True) from exc  # noqa: E701
            c_job = next((j for j in (c_doc.get("jobs") or {}).values() if isinstance(j, Mapping) and str(j.get("uses") or "").startswith("codemower-ai/code-mower/.github/workflows/")), None) if isinstance(c_doc, Mapping) else None
            if not isinstance(c_job, Mapping): continue  # noqa: E701
            wf = str(c_job["uses"]).split("codemower-ai/code-mower/", 1)[1].split("@", 1)[0]
            try: res = subprocess.run([gh_path, "api", f"repos/codemower-ai/code-mower/contents/{wf}?ref={pinned_ref}"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, timeout=10)  # noqa: E701
            except (OSError, subprocess.TimeoutExpired): ok_all = False; break  # noqa: E701, E702
            if res.returncode != 0:
                if any(tok in ((res.stderr or b"").decode("utf-8", errors="replace") + (res.stdout or b"").decode("utf-8", errors="replace")) for tok in ("404", "Not Found", "No commit found")): raise UpgradeError(f"reusable ref {pinned_ref!r} is missing required reusable workflow {wf} on codemower-ai/code-mower", config_valid=True)  # noqa: E701
                ok_all = False; break  # noqa: E702
            try: raw_wf = base64.b64decode(json.loads((res.stdout or b"{}").decode("utf-8")).get("content", "")).decode("utf-8")  # noqa: E701
            except (ValueError, KeyError, UnicodeDecodeError): ok_all = False; break  # noqa: E701, E702
            try: wf_doc = _yaml12_safe_load(yaml_mod, raw_wf)  # noqa: E701
            except yaml_mod.YAMLError as exc: raise UpgradeError(f"reusable ref {pinned_ref!r} workflow {wf} is not valid YAML: {exc}", config_valid=True) from exc  # noqa: E701
            wc_on = wf_doc.get("on", wf_doc.get(True)) if isinstance(wf_doc, Mapping) else None
            wc = wc_on.get("workflow_call") if isinstance(wc_on, Mapping) else None
            if not isinstance(wc, Mapping) or not isinstance(wf_doc.get("jobs"), Mapping) or not wf_doc["jobs"] or not all(isinstance(k, str) and bool(k.strip()) and _valid_reusable_job(v) for k, v in wf_doc["jobs"].items()): raise UpgradeError(f"reusable ref {pinned_ref!r} workflow {wf} lacks valid workflow_call trigger or jobs", config_valid=True)  # noqa: E701
            if not _valid_reusable_workflow_call_schema(wc): raise UpgradeError(f"reusable ref {pinned_ref!r} workflow {wf} has invalid workflow_call schema", config_valid=True)  # noqa: E701
            up_in, up_sec, p_with, p_sec = (wc.get("inputs") or {}), (wc.get("secrets") or {}), (c_job.get("with") if isinstance(c_job.get("with"), Mapping) else {}), c_job.get("secrets")
            p_in, req_in, req_sec = set(p_with), {k for k, v in up_in.items() if v.get("required") is True}, {k for k, v in up_sec.items() if isinstance(v, Mapping) and v.get("required") is True}
            bad_type = any(not _valid_reusable_input_value(v, up_in[k]["type"], allowed_contexts=_GHA_CALLER_WITH_CONTEXTS) for k, v in p_with.items() if k in up_in)
            if bad_type or (p_in - set(up_in)) or (req_in - p_in) or (isinstance(p_sec, Mapping) and (set(p_sec) - set(up_sec))) or (p_sec != "inherit" and (req_sec - (set(p_sec) if isinstance(p_sec, Mapping) else set()))): raise UpgradeError(f"reusable ref {pinned_ref!r} workflow {wf} contract mismatch with rendered caller", config_valid=True)  # noqa: E701
            prank, c_perms, up_p_maps = {"none": 0, "read": 1, "write": 2}, (c_job.get("permissions") if "permissions" in c_job else c_doc.get("permissions")), [pm for pm in (wf_doc.get("permissions"), *(j.get("permissions") for j in (wf_doc.get("jobs") or {}).values() if isinstance(j, Mapping))) if pm is not None]
            if (isinstance(c_perms, Mapping) and any((isinstance(pm, str) and pm in {"read-all", "write-all"}) or (isinstance(pm, Mapping) and any(prank.get(str(sv).lower(), 3) > prank.get(str(c_perms.get(sk, "none")).lower(), 0) for sk, sv in pm.items())) for pm in up_p_maps)) or (c_perms == "read-all" and any(pm == "write-all" or (isinstance(pm, Mapping) and any(prank.get(str(sv).lower(), 3) > 1 for sv in pm.values())) for pm in up_p_maps)): raise UpgradeError(f"reusable ref {pinned_ref!r} workflow {wf} requires permissions not granted by rendered caller", config_valid=True)  # noqa: E701
        if ok_all: return None  # noqa: E701
    msg = f"could not verify upstream codemower-ai/code-mower@{pinned_ref} reusable caller contract (GitHub API unavailable)"
    if require_verified: raise UpgradeError(f"{msg}; refuse to --apply unverified reusable ref", config_valid=True)  # noqa: E701
    return f"{msg}; --apply will require verification"

def _resolve_thin_reusable_profile(repo_root: Path, cfg: Mapping[str, Any], profile_arg: str | None) -> str:
    if not isinstance(profiles := cfg.get("profiles"), Mapping) or not profiles: raise UpgradeError("config defines no profiles")  # noqa: E701
    if profile_arg is not None:
        if profile_arg in profiles: return profile_arg  # noqa: E701
        raise UpgradeError(f"unknown profile {profile_arg!r}", config_valid=True)
    try: return _resolve_profile(repo_root, cfg, None)  # noqa: E701
    except UpgradeError as exc:
        if (m := re.fullmatch(r"ambiguous active profile \(([^)]+)\); pass --profile <name>", str(exc))) and (matched := [p.strip() for p in m.group(1).split(",") if p.strip() in profiles]) and len({frozenset(str(lid) for lid in (profiles[p].get("lanes") or ())) for p in matched if isinstance(profiles[p], Mapping)}) == 1 and (pick := next((p for p in ("recommended", "thin") if p in matched), None)): return pick  # noqa: E701
        raise

def _parse_workflow_meta(text: str) -> tuple[dict[str, set[str] | None] | None, str | None, set[str]]:
    if (yaml_mod := _load_yaml_module()) is None: return None, None, set()  # noqa: E701
    try: parsed = _safe_load_yaml(yaml_mod, text)  # noqa: E701
    except yaml_mod.YAMLError: return None, None, set()  # noqa: E701
    if not isinstance(parsed, Mapping): return None, None, set()  # noqa: E701
    on_block, name = parsed.get("on", parsed.get(True)), (str(parsed["name"]).strip() if isinstance(parsed.get("name"), str) and parsed["name"].strip() else None)
    ev_map: dict[str, set[str] | None] | None = ({on_block.strip(): None} if on_block.strip() else {}) if isinstance(on_block, str) else ({str(k).strip(): None for k in on_block if str(k).strip()} if isinstance(on_block, list) else ({str(k).strip(): ({str(t).strip() for t in (v["types"] if isinstance(v["types"], list) else [v["types"]]) if str(t).strip()} if (isinstance(v, Mapping) and v.get("types") is not None) else None) for k, v in on_block.items() if str(k).strip()} if isinstance(on_block, Mapping) else None))
    wr = on_block.get("workflow_run") if isinstance(on_block, Mapping) else None
    return ev_map, name, {str(w).strip() for w in (wr.get("workflows") if isinstance(wr, Mapping) and isinstance(wr.get("workflows"), list) else ()) if str(w).strip()}

def _is_verified_code_mower_tool_mirror(rel_path: str, text: str, *, pkg_root: Path, source_root: Path, init_mod: Any) -> bool:
    norm = text.replace("\r\n", "\n")
    known_mirrors = (*getattr(init_mod, "PRODUCT_SUPPORT_FILES", ()), *getattr(init_mod, "RETIRED_PRODUCT_SUPPORT_FILES", ()))
    src_rel = next((str(p) for t, p, *_ in known_mirrors if t == rel_path), rel_path[6:] if (rel_path.startswith("tools/lane_configs/") and rel_path.endswith(".py")) else None)
    for cand in ((b / src_rel for b in (pkg_root, source_root / "src" / "code_mower", source_root)) if src_rel else ()):
        with contextlib.suppress(OSError, UnicodeDecodeError):
            if cand.is_file() and not cand.is_symlink() and cand.read_text(encoding="utf-8").replace("\r\n", "\n") == norm: return True  # noqa: E701
    if (known_hashes := RETIRED_TOOL_MIRROR_SHA256S.get(rel_path)) and hashlib.sha256(norm.encode("utf-8")).hexdigest() in known_hashes:
        return True
    return False

def _is_verified_unmodified_managed_workflow(rel_path: str, wf_text: str, *, entries: Mapping[str, Mapping[str, Any]], init_mod: Any, source_root: Path, pkg_root: Path, baselines: Mapping[str, Any], default_env_vals: Mapping[str, str], default_crons: Mapping[str, str]) -> bool:
    if (entry := entries.get(rel_path)) is None: return False  # noqa: E701
    try: mat = init_mod._materialize_generated_file({**entry, "package_copy_first": True} if entry.get("package_copy_from") else entry, rel_path, Path(rel_path), source_root=source_root)  # noqa: E701
    except (OSError, KeyError, ValueError): return False  # noqa: E701
    if mat.placeholder: return False  # noqa: E701
    if wf_text.replace("\r\n", "\n") == mat.text.replace("\r\n", "\n"): return True  # noqa: E701
    common, ov = {"rel_path": rel_path, "entry": entry, "source_root": source_root, "pkg_root": pkg_root, "replace_workflows": False, "builders_explicit": False, "default_env_vals": default_env_vals, "default_crons": default_crons, "migrated_pin_vals": {}, "pin": None}, []
    with contextlib.suppress(UpgradeError):
        cand, perm_ok = _preserve_workflow_permissions(wf_text, mat.text, rel_path, overrides=ov, allow_removed=False)
        cand, app_ok = _preserve_github_app_token_step(wf_text, cand, rel_path, overrides=ov)
        if not perm_ok and not app_ok and not ov: _validate_existing_workflow_against_target(wf_text, cand, **common); return True  # noqa: E701, E702
    return (pm := _match_prior_workflow_baseline(wf_text, init_mod=init_mod, baselines=baselines, **common)) is not None and not pm[1]

def _superseded_workflow_stems_for_config(cfg: Mapping[str, Any], *, profile_id: str, has_local_cli_lanes: bool) -> set[str]:
    stems, lanes = set(THIN_REUSABLE_SUPERSEDED_WORKFLOW_STEMS) | (set() if has_local_cli_lanes else {"local-cli-audit", "local-audit-publication"}), (cfg.get("lanes") if isinstance(cfg.get("lanes"), Mapping) else {})
    for lane_id in [str(lid) for lid in (((cfg.get("profiles") or {}).get(profile_id) or {}).get("lanes") or ())]:
        if not isinstance(lane := lanes.get(lane_id), Mapping) or lane.get("type") != "audit" or not lane.get("merge_authority"): continue  # noqa: E701
        for raw in (lane_id, lane.get("trailer_lane"), lane.get("provider")):
            if stem := str(raw or "").strip().lower().replace("_", "-"):
                stems.update({f"{stem}-labeler", f"{stem}-audit-labeler", f"{stem}-reviewer-labeler", f"{stem}-clear-stale"})
                [stems.update({f"{stem[:-len(s)]}-audit-labeler", f"{stem[:-len(s)]}-clear-stale"}) for s in ("-audit", "-reviewer") if stem.endswith(s) and len(stem) > len(s)]
        if isinstance(hyg := lane.get("review_hygiene"), Mapping) and isinstance(hyg.get("workflow"), str) and _is_github_workflow_path(hyg["workflow"]) and (hst := Path(hyg["workflow"]).stem).endswith("-clear-stale"): stems.add(hst)  # noqa: E701
    return stems - {"code-mower-gate", "code-mower-pr-ops", "code-mower-gate-health"}


def _collect_retained_tool_references(repo_root: Path, retained_workflows: Mapping[str, str], *, managed_tool_paths: set[str] = frozenset(), pending_writes: Mapping[str, str] | None = None) -> tuple[dict[str, set[str]], bool]:
    refs, scan_ok, repo_exposes_tools, tools_dir, queue, visited, scanned_actions, repo_tools_vars = {}, True, False, repo_root / "tools", [], set(), set(), set()
    has_bootstrap = (tools_dir / "code_mower_bootstrap.py").is_file() and not (tools_dir / "code_mower_bootstrap.py").is_symlink()

    def _safe_rel(raw: str) -> str | None:
        norm = posixpath.normpath(raw.replace("\\", "/"))
        return norm if (norm and norm != "." and not norm.startswith(("/", "../")) and norm != "..") else None
    def _add_ref(rel_path: str, wf_rel: str) -> None:
        if (norm := _safe_rel(rel_path)) and wf_rel not in refs.setdefault(norm, set()):
            refs[norm].add(wf_rel); queue.append((norm, wf_rel))  # noqa: E702
    def _add_mod(mod_name: str, wf_rel: str) -> None:
        parts = [p for p in mod_name.split(".") if p]
        for n in range(1, len(parts) + 1):
            sub = "/".join(parts[:n])
            [_add_ref(c, wf_rel) for c in (f"tools/{sub}.py", f"tools/{sub}/__init__.py") if (repo_root / c).exists() or (repo_root / c).is_symlink()]
            if sub == "lane_configs" and (tools_dir / "lane_configs").is_dir() and not (tools_dir / "lane_configs").is_symlink():
                [_add_ref(f"tools/lane_configs/{c.name}", wf_rel) for c in sorted((tools_dir / "lane_configs").glob("*.py")) if c.is_file() and not c.is_symlink()]
    def _scan_text_refs(text: str, wf_rel: str, *, base_dir: str | None = None) -> None:
        nonlocal repo_exposes_tools
        joined = re.sub(r"\\\r?\n", "", text)
        if _TOOLS_PYTHONPATH_RE.search(joined): repo_exposes_tools = True  # noqa: E701
        [_add_ref(f"tools/{m.group(1)}", wf_rel) for m in TOOLS_PATH_ANY_RE.finditer(joined)]
        [_add_mod(m.group(1), wf_rel) for m in TOOLS_PY_MODULE_RE.finditer(joined)]
        [_add_mod(f"{m.group(1)}.{nm}" if m.group(1) else nm, wf_rel) for m in TOOLS_FROM_IMPORT_RE.finditer(joined) for tok in re.sub(r"#[^\n]*", "", m.group(2) or m.group(3)).split(",") if (nm := (tok.strip().split()[0] if tok.strip() else "")) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", nm)]
        if base_dir is not None: [_add_ref(f"{base_dir}/{m.group(1)}", wf_rel) for rx in (ACTION_PATH_REL_RE, SCRIPT_DIR_TOOL_RE) for m in rx.finditer(joined)]  # noqa: E701
        [_add_ref(c, wf_rel) for rx in ((_VAR_TOOL_SCRIPT_RE, BARE_SCRIPT_RE) if "tools" in joined else (_VAR_TOOL_SCRIPT_RE,)) for bm in rx.finditer(joined) if (c := _safe_rel(f"tools/{bm.group(1)}")) and ((repo_root / c).exists() or (repo_root / c).is_symlink())]
        explicit_wd = {m.group(1).rstrip("/") for m in TOOLS_WD_RE.finditer(joined)} | {m.group(1).rstrip("/") for ln in joined.splitlines() if ("PYTHONPATH" in ln or "sys.path" in ln) for m in re.finditer(r"(?<![A-Za-z0-9_.-])(tools(?:/[A-Za-z0-9_.-]+)*)", ln)}
        tools_vars = repo_tools_vars | ({m.group(1) for m in _TOOLS_VAR_DEF_RE.finditer(joined)} if "tools" in joined else set())
        if ("sys.path" in joined and (re.search(r"\bsys\.path\b[^;]{0,200}\btools\b", joined) or any(re.search(rf"\bsys\.path\b[^;]{0,200}\b{re.escape(v)}\b", joined) for v in tools_vars))) or (tools_vars and any(("PYTHONPATH" in ln or "working-directory" in ln or re.search(r"\bcd\s+", ln)) and any(re.search(rf"(?:\$\{{?|\$\(|\{{\{{\s*|\benv\.){re.escape(v)}\b", ln) for v in tools_vars) for ln in joined.splitlines())):
            explicit_wd.add("tools")
        if explicit_wd:
            repo_exposes_tools = True
            wd_pfxs = {"" if wd == "tools" else wd[6:].replace("/", ".") for wd in explicit_wd}
            [_add_ref(f"{wd}/{bm.group(1)}", wf_rel) for wd in explicit_wd for bm in BARE_SCRIPT_RE.finditer(joined) if (c := _safe_rel(f"{wd}/{bm.group(1)}")) and ((repo_root / c).exists() or (repo_root / c).is_symlink())]
            [_add_mod(f"{p}.{mm.group(1)}" if p else mm.group(1), wf_rel) for p in wd_pfxs for mm in re.finditer(r"""(?:\s+-m\s*|\bimport_module\(\s*)['"]?([A-Za-z_][A-Za-z0-9_.]*)['"]?""", joined)]
            [_add_mod(f"{p}.{nm}" if p else nm, wf_rel) for p in wd_pfxs for mm in re.finditer(r"""(?:^|[;:'"\n])[ \t]*import[ \t]+([A-Za-z0-9_., \t]+)""", joined) for tok in mm.group(1).split(",") if (nm := (tok.strip().split()[0] if tok.strip() else "")) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", nm)]
            for mm in re.finditer(r"\bfrom\s+([A-Za-z_][A-Za-z0-9_.]*)\s+import\s+(?:\(([^)]+)\)|([A-Za-z0-9_, \t]+))", joined):
                [_add_mod(f"{p}.{mm.group(1)}" if p else mm.group(1), wf_rel) for p in wd_pfxs]
                [_add_mod(f"{p}.{mm.group(1)}.{nm}" if p else f"{mm.group(1)}.{nm}", wf_rel) for p in wd_pfxs for tok in re.sub(r"#[^\n]*", "", mm.group(2) or mm.group(3)).split(",") if (nm := (tok.strip().split()[0] if tok.strip() else "")) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", nm)]
    def _scan_yaml(text: str, wf_rel: str, *, action_dir: str | None = None) -> None:
        nonlocal scan_ok
        _scan_text_refs(text + ("\n" + "\n".join(rt) if (rt := _wf_runs_text(text)) else ""), wf_rel, base_dir=action_dir)
        [_add_ref(norm, wf_rel) for sup in _extract_workflow_support_paths(text) if (norm := _safe_rel(sup)) and ((repo_root / norm).exists() or (repo_root / norm).is_symlink())]
        for m in LOCAL_ACTION_USES_RE.finditer(text):
            if not (act_rel := _safe_rel(m.group(1))): scan_ok = False; continue  # noqa: E701, E702
            if (act_rel, wf_rel) in scanned_actions: continue  # noqa: E701
            scanned_actions.add((act_rel, wf_rel))
            act_dir = repo_root / act_rel
            manifest = act_dir if (act_rel.endswith((".yml", ".yaml")) and not act_dir.is_symlink() and act_dir.is_file()) else (next((act_dir / nm for nm in ("action.yml", "action.yaml") if (act_dir / nm).exists() or (act_dir / nm).is_symlink()), None) if (not act_dir.is_symlink() and act_dir.is_dir()) else None)
            try:
                if manifest is None or manifest.is_symlink() or not manifest.is_file(): scan_ok = False  # noqa: E701
                else:
                    m_txt = manifest.read_text(encoding="utf-8")
                    if re.search(r"(?m)^\s*using\s*:\s*['\"]?(?:node\d+|docker)['\"]?\s*$", m_txt): scan_ok = False  # noqa: E701
                    _scan_yaml(m_txt, wf_rel, action_dir=None if manifest == act_dir else act_rel)
            except (OSError, UnicodeDecodeError):
                scan_ok = False
    def _walk_err(_exc: OSError) -> None:
        nonlocal scan_ok
        scan_ok = False
    scan_tokens = {"tools", "lane_configs", *(Path(p).stem for p in managed_tool_paths if Path(p).stem != "__init__")}
    resolved_root = repo_root.resolve()
    for dirpath, dirnames, filenames in os.walk(repo_root, followlinks=False, onerror=_walk_err):
        cur_dir = Path(dirpath)
        rel_dir = cur_dir.relative_to(repo_root).as_posix()
        for d in dirnames:
            if (dp := cur_dir / d).is_symlink():
                try:
                    if (rr := dp.resolve(strict=True).relative_to(resolved_root).as_posix()) == "tools" or rr.startswith("tools/"): scan_ok = False  # noqa: E701
                except (FileNotFoundError, ValueError): pass  # noqa: E701
                except (OSError, RuntimeError): scan_ok = False  # noqa: E701
        dirnames[:] = sorted(d for d in dirnames if d not in _REPO_CODE_SKIP_DIRS and not d.endswith(".egg-info") and not (cur_dir / d).is_symlink() and not (rel_dir == ".code-mower" and d in {"standalone", "standalone-venvs"}))
        for fname in sorted(filenames):
            p = cur_dir / fname
            if p.is_symlink():
                try:
                    rr = p.resolve(strict=True).relative_to(resolved_root).as_posix()
                    if rr == "tools": scan_ok = False  # noqa: E701
                    elif rr.startswith("tools/"): _add_ref(rr, p.relative_to(repo_root).as_posix())  # noqa: E701
                except (FileNotFoundError, ValueError): pass  # noqa: E701
                except (OSError, RuntimeError): scan_ok = False  # noqa: E701
                continue
            if not p.is_file() or (rel_dir == ".github/workflows" and p.suffix in {".yml", ".yaml"}): continue  # noqa: E701
            rel_posix = p.relative_to(repo_root).as_posix()
            if rel_posix in managed_tool_paths: continue  # noqa: E701
            is_build = fname in _REPO_CODE_FILENAMES or fname.startswith("Dockerfile.")
            if not (is_build or p.suffix in _REPO_CODE_SUFFIXES) and p.suffix.lower() in _REPO_NON_CODE_SUFFIXES: continue  # noqa: E701
            try:
                with p.open("rb") as fh:
                    head_b = fh.read(8192)
                    if b"\x00" in head_b: continue  # noqa: E701
                    raw_b = head_b + fh.read()
            except OSError: scan_ok = False; continue  # noqa: E701, E702
            raw_t = raw_b.decode("utf-8", errors="replace")
            if "tools" in raw_t:
                repo_tools_vars.update(m.group(1) for m in _TOOLS_VAR_DEF_RE.finditer(raw_t))
                if _TOOLS_PYTHONPATH_RE.search(raw_t) or any(m in raw_t for m in ("PYTHONPATH", "pythonpath", "sys.path")): repo_exposes_tools = True  # noqa: E701
            if not is_build and not (rel_dir in {".", "scripts", "tools"} or rel_dir.startswith(("scripts/", "tools/"))) and not any(tok in raw_t for tok in scan_tokens): continue  # noqa: E701
            _add_ref(rel_posix, rel_posix)
    [_scan_yaml(wf_text, wf_rel) for wf_rel, wf_text in sorted(retained_workflows.items())]
    while queue:
        file_rel, wf_rel = queue.pop(0)
        if (file_rel, wf_rel) in visited: continue  # noqa: E701
        visited.add((file_rel, wf_rel))
        target, parts = repo_root / file_rel, Path(file_rel).parts
        if target.is_symlink() or any((repo_root / Path(*parts[:i + 1])).is_symlink() for i in range(len(parts))): scan_ok = False; continue  # noqa: E701, E702
        if pending_writes is not None and file_rel in pending_writes:
            raw_bytes = pending_writes[file_rel].encode("utf-8")
        else:
            if not target.is_file(): continue  # noqa: E701
            try: raw_bytes = target.read_bytes()  # noqa: E701
            except OSError: scan_ok = False; continue  # noqa: E701, E702
        try:
            if file_rel.endswith((".py", ".pyi")):
                tree = ast.parse(raw_bytes, filename=file_rel)
                body = raw_bytes.decode("utf-8", errors="replace")
            else:
                body = raw_bytes.decode("utf-8")
                try: tree = ast.parse(raw_bytes, filename=file_rel)  # noqa: E701
                except SyntaxError: tree = None  # noqa: E701
        except (OSError, UnicodeDecodeError, SyntaxError):
            scan_ok = False; continue  # noqa: E702
        base_dir = None if (parent_rel := Path(file_rel).parent.as_posix()) == "." else parent_rel
        if tree is not None:
            is_tools_file = file_rel.startswith("tools/")
            allow_bare_tools = is_tools_file or repo_exposes_tools or ("tools" in body)
            rel_parts = parts[1:-1] if is_tools_file else ()
            tools_aliases: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for a in node.names:
                        if a.name == "tools":
                            tools_aliases.add(a.asname or "tools")
                            if (tools_dir / "__init__.py").exists() or (tools_dir / "__init__.py").is_symlink(): _add_ref("tools/__init__.py", wf_rel)  # noqa: E701
                        elif a.name.startswith("tools."): _add_mod(a.name.removeprefix("tools."), wf_rel)  # noqa: E701
                        elif allow_bare_tools: _add_mod(a.name, wf_rel)  # noqa: E701
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        if not is_tools_file: continue  # noqa: E701
                        base = ".".join((*rel_parts[: max(0, len(rel_parts) - (node.level - 1))], *([node.module] if node.module else ())))
                    elif node.module == "tools":
                        base = ""
                        if (tools_dir / "__init__.py").exists() or (tools_dir / "__init__.py").is_symlink(): _add_ref("tools/__init__.py", wf_rel)  # noqa: E701
                        if any(a.name == "*" for a in node.names): scan_ok = False  # noqa: E701
                    elif (node.module or "").startswith("tools."):
                        base = (node.module or "").removeprefix("tools.")
                    elif allow_bare_tools:
                        base = node.module or ""
                    else:
                        continue
                    base and _add_mod(base, wf_rel)
                    [_add_mod(f"{base}.{a.name}" if base else a.name, wf_rel) for a in node.names if a.name != "*"]
                elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value:
                    _scan_text_refs(node.value, wf_rel, base_dir=base_dir)
                    if base_dir and (val := node.value.strip()) and re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", val) and (cand := _safe_rel(f"{base_dir}/{val}")) and ((repo_root / cand).is_file() or (repo_root / cand).is_symlink()):
                        _add_ref(cand, wf_rel)
            if tools_aliases:
                [_add_mod(node.attr, wf_rel) for node in ast.walk(tree) if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in tools_aliases]
            str_consts = {v.strip() for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str) and (v := node.value.strip())}
            has_tools_str = any((ns := posixpath.normpath(s.replace("\\", "/"))) == "tools" or ns.endswith("/tools") for s in str_consts)
            if has_tools_str or ((allow_bare_tools or repo_tools_vars) and any(re.search(r"(?:^|\s)-m(?:\s|\w|$)", s) for s in str_consts)):
                [_add_mod(m_s, wf_rel) for s in str_consts for m_s in re.findall(r"(?:-m)?([A-Za-z_][A-Za-z0-9_.]*)", s)]
            if has_tools_str:
                [_add_ref(c, wf_rel) for s in str_consts for tok in re.findall(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.(?:py|sh)", s) for base_t in ("tools", *(f"tools/{d}" for d in str_consts if re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", d) and (repo_root / "tools" / d).is_dir())) if (c := _safe_rel(f"{base_t}/{tok}")) and ((repo_root / c).is_file() or (repo_root / c).is_symlink())]
        if not file_rel.endswith((".py", ".pyi")):
            scan_b = body.split('if [ ! -f "${script_dir}/code_mower_bootstrap.py" ]', 1)[0] if (file_rel == "tools/code_mower" and file_rel in managed_tool_paths and not has_bootstrap) else body
            _scan_text_refs(scan_b, wf_rel, base_dir=base_dir)
            if base_dir:
                [_add_ref(c, wf_rel) for bm in BARE_SCRIPT_RE.finditer(scan_b) if (c := _safe_rel(f"{base_dir}/{bm.group(1)}")) and ((repo_root / c).exists() or (repo_root / c).is_symlink())]
    return refs, scan_ok


def _render_thin_reusable_gate_workflow(*, repo_root: Path, existing_gate: str | None, loaded_cfg: Mapping[str, Any], profile_id: str, portable_config_path: str, reusable_ref: str, init_mod: Any, cm_agent_rules: Any) -> str:
    alt_gate = _validate_managed_path(repo_root, ".github/workflows/code-mower-gate.yaml")
    if alt_gate.exists() or alt_gate.is_symlink(): raise UpgradeError(f"existing .github/workflows/code-mower-gate.yaml conflicts with {THIN_REUSABLE_GATE_PATH}; remove or rename it manually", config_valid=True)  # noqa: E701
    if existing_gate is not None:
        try: gate_det = cm_agent_rules.detect_thin_gate_caller(existing_gate)  # noqa: E701
        except ValueError as exc: raise UpgradeError(f"existing {THIN_REUSABLE_GATE_PATH} is an unsupported thin gate caller: {exc}", config_valid=True) from exc  # noqa: E701
        if gate_det is None and not any(m in existing_gate for m in ("code-mower/gate", "CODE_MOWER_GATE_LANES_JSON")): raise UpgradeError(f"existing {THIN_REUSABLE_GATE_PATH} is not a recognized Code Mower workflow; reconcile manually", config_valid=True)  # noqa: E701
    eff_cfg, render_prof = loaded_cfg, profile_id
    if profile_id == getattr(init_mod, "THIN_PROFILE_ID", "thin"):
        profiles, render_prof = (loaded_cfg.get("profiles") if isinstance(loaded_cfg.get("profiles"), Mapping) else {}), "cm-thin-upgrade"
        while render_prof in profiles: render_prof += "x"  # noqa: E701
        eff_cfg = {**loaded_cfg, "profiles": {**profiles, render_prof: profiles[profile_id]}}
    try: plan = init_mod.render_init_plan(eff_cfg, profile_id=render_prof, config_path=portable_config_path, package_command="code-mower", builders=(), repo_root=repo_root, source_kind="explicit_repository_config", reusable_gate_ref=reusable_ref)  # noqa: E701
    except cm_config.ConfigError as exc: raise UpgradeError(str(exc), config_valid=True) from exc  # noqa: E701
    if not (rendered := next((e["rendered_text"] for e in (plan.data.get("generated_files") or ()) if str(e.get("path")) == THIN_REUSABLE_GATE_PATH and isinstance(e.get("rendered_text"), str)), None)): raise UpgradeError(f"profile {profile_id!r} produced no {THIN_REUSABLE_GATE_PATH} caller (requires at least one merge-authority lane)", config_valid=True)  # noqa: E701
    return rendered.replace(f'      lane_profile: "{render_prof}"\n', f'      lane_profile: "{profile_id}"\n', 1) if render_prof != profile_id else rendered

def _render_and_validate_pr_ops_workflow(*, existing_text: str | None, reusable_ref: str, config_path: str, profile_id: str, runner_var: str, dispatch_secret: str, cm_pr_ops: Any, cm_agent_rules: Any) -> str:
    if not cm_config.SAFE_ENV_NAME_RE.fullmatch(dispatch_secret): raise UpgradeError(f"invalid owner_surface.dispatch_token_env: {dispatch_secret!r}", config_valid=True)  # noqa: E701
    try: valid_prof, rendered = cm_agent_rules._validate_lane_profile(profile_id), cm_pr_ops.render_pr_ops_caller_workflow(reusable_ref=reusable_ref, config_path=config_path, runner_enabled_var=runner_var)  # noqa: E701
    except ValueError as exc: raise UpgradeError(str(exc), config_valid=True) from exc  # noqa: E701
    if (cfg_line := f'      config_path: "{config_path}"\n') in rendered and "      lane_profile:" not in rendered: rendered = rendered.replace(cfg_line, f'{cfg_line}      lane_profile: "{valid_prof}"\n', 1)  # noqa: E701
    if dispatch_secret != "DISPATCH_TOKEN": rendered = rendered.replace("dispatch_token: ${{ secrets.DISPATCH_TOKEN }}", f"dispatch_token: ${{{{ secrets.{dispatch_secret} }}}}", 1)  # noqa: E701
    if existing_text is None: return rendered  # noqa: E701
    if (yaml_mod := _load_yaml_module()) is None: raise UpgradeError(f"cannot validate existing {THIN_REUSABLE_PR_OPS_PATH} without PyYAML; reconcile manually", config_valid=True)  # noqa: E701
    try: ex_doc, gen_doc = _safe_load_yaml(yaml_mod, existing_text), _safe_load_yaml(yaml_mod, rendered)  # noqa: E701
    except yaml_mod.YAMLError as exc: raise UpgradeError(f"existing {THIN_REUSABLE_PR_OPS_PATH} is invalid YAML; reconcile manually", config_valid=True) from exc  # noqa: E701
    ex_jobs = ex_doc.get("jobs") if isinstance(ex_doc, Mapping) else None
    ex_job, gen_job = (ex_jobs.get("pr-ops") if isinstance(ex_jobs, Mapping) and set(ex_jobs) == {"pr-ops"} else None), gen_doc["jobs"]["pr-ops"]
    if not isinstance(ex_job, Mapping) or not str(ex_job.get("uses") or "").startswith(f"{THIN_REUSABLE_PR_OPS_WORKFLOW}@"): raise UpgradeError(f"existing {THIN_REUSABLE_PR_OPS_PATH} is not a recognized Code Mower PR ops caller; reconcile manually", config_valid=True)  # noqa: E701
    if "with" in ex_job and not isinstance(ex_job["with"], Mapping): raise UpgradeError(f"existing {THIN_REUSABLE_PR_OPS_PATH} has invalid with: mapping; reconcile manually", config_valid=True)  # noqa: E701
    ex_with = ex_job.get("with") or {}
    if (set(ex_doc) - {"name", "on", True, "permissions", "jobs"}) or ex_doc.get("name") != gen_doc.get("name") or ex_doc.get("on", ex_doc.get(True)) != gen_doc.get("on", gen_doc.get(True)) or ex_doc.get("permissions") != gen_doc.get("permissions") or ex_job.get("name") != gen_job.get("name") or ex_job.get("if") != gen_job.get("if") or (set(ex_job) - {"uses", "with", "secrets", "if", "name"}) or (set(ex_with) - set(gen_job["with"])) or any(ex_with.get(k) != gen_job["with"][k] for k in gen_job["with"] if k not in {"runtime_ref", "lane_profile"} and k in ex_with) or (str(ex_with.get("lane_profile") or "").strip() not in {"", valid_prof}): raise UpgradeError(f"existing {THIN_REUSABLE_PR_OPS_PATH} customizes triggers, permissions, or inputs; reconcile manually", config_valid=True)  # noqa: E701
    head, sep, _ = rendered.partition("    secrets:\n")
    if "secrets" not in ex_job: return head if sep else rendered  # noqa: E701
    if not isinstance(raw_sec := ex_job.get("secrets"), Mapping) or (set(raw_sec) - set(THIN_REUSABLE_PR_OPS_SECRETS)): raise UpgradeError(f"existing {THIN_REUSABLE_PR_OPS_PATH} has unsupported secrets configuration; reconcile manually", config_valid=True)  # noqa: E701
    try: sec_lines = [f"      {k}: {cm_agent_rules._validate_gha_expr(raw_sec[k], field=f'secrets.{k}')}\n" for k in THIN_REUSABLE_PR_OPS_SECRETS if k in raw_sec]  # noqa: E701
    except ValueError as exc: raise UpgradeError(f"existing {THIN_REUSABLE_PR_OPS_PATH} has invalid secret expression; reconcile manually", config_valid=True) from exc  # noqa: E701
    return f"{head}{sep}{''.join(sec_lines)}" if (sep and sec_lines) else (head if sep else rendered)

def _run_thin_reusable_upgrade(*, repo_root: Path, mode: str, config: str | None, profile: str | None, reusable_ref: str | None, pin: str | None, builders: str | None, no_actionlint: bool, replace_wrappers: bool, replace_docs: bool, replace_workflows: bool, pin_only: bool, force: bool, check_bot_authors: bool = True, sync_builder_identity: bool = False) -> tuple[dict[str, Any], int]:
    if bad := [f for f, on in (("--pin-only", pin_only), ("--force", force), ("--builders", builders is not None), ("--replace-wrappers", replace_wrappers), ("--replace-docs", replace_docs), ("--replace-workflows", replace_workflows)) if on]: raise UpgradeError(f"--to-thin-reusable cannot be combined with {', '.join(bad)}")  # noqa: E701
    if reusable_ref is not None and pin is not None: raise UpgradeError("--reusable-ref cannot be combined with --pin")  # noqa: E701
    config_path, config_rel = _resolve_config_path(repo_root, config)
    try: loaded_cfg = cm_config.load_config(config_path)  # noqa: E701
    except cm_config.ConfigError as exc: raise UpgradeError(f"invalid config: {_format_yaml_error_safe(exc.__cause__) if (exc.__cause__ is not None and getattr(exc.__cause__, 'problem_mark', None) is not None) else _sanitize_lint_error_message(str(exc), ())}") from exc  # noqa: E701
    if issues := cm_config.validate_config(loaded_cfg): raise UpgradeError(f"invalid config:\n{cm_config._format_issues(issues)}")  # noqa: E701
    _, cfg_sync = _plan_config_antigravity_sync(config_path, config_rel) if sync_builder_identity else (None, None)
    from . import agent_rules as cm_agent_rules, pr_ops as cm_pr_ops
    init_mod, alt_pr_ops = cm_migration._load_init_module(), _validate_managed_path(repo_root, ".github/workflows/code-mower-pr-ops.yaml")
    if alt_pr_ops.exists() or alt_pr_ops.is_symlink(): raise UpgradeError(f"existing .github/workflows/code-mower-pr-ops.yaml conflicts with {THIN_REUSABLE_PR_OPS_PATH}; remove or rename it manually", config_valid=True)  # noqa: E701
    caller_snap: dict[str, tuple[str | None, bytes | None, int]] = {}
    for rel_p in (THIN_REUSABLE_GATE_PATH, THIN_REUSABLE_PR_OPS_PATH):
        if (t := _validate_managed_path(repo_root, rel_p)).is_file():
            try: raw = t.read_bytes(); caller_snap[rel_p] = (raw.decode("utf-8").replace("\r\n", "\n"), raw, stat.S_IMODE(t.stat().st_mode))  # noqa: E701, E702
            except UnicodeDecodeError as exc: raise UpgradeError(f"cannot read {rel_p} as UTF-8: {exc}", config_valid=True) from exc  # noqa: E701
        else: caller_snap[rel_p] = (None, None, 0o644)  # noqa: E701
    existing_gate, existing_pr_ops = caller_snap[THIN_REUSABLE_GATE_PATH][0], caller_snap[THIN_REUSABLE_PR_OPS_PATH][0]
    pinned_ref, profile_id = _resolve_thin_reusable_ref(reusable_ref if reusable_ref is not None else pin, init_mod, cm_agent_rules, existing_pr_ops=existing_pr_ops, existing_gate=existing_gate), _resolve_thin_reusable_profile(repo_root, loaded_cfg, profile)
    lanes_map, prof_lanes = (loaded_cfg.get("lanes") if isinstance(loaded_cfg.get("lanes"), Mapping) else {}), [str(lid) for lid in (((loaded_cfg.get("profiles") or {}).get(profile_id) or {}).get("lanes") or ())]
    has_local_cli, portable_config_path = any(isinstance(lanes_map.get(lid), Mapping) and str(lanes_map[lid].get("driver") or "").strip() == "local_cli" for lid in prof_lanes), (config_rel or init_mod.ADOPTION_CONFIG_PATH)
    owner_surf = loaded_cfg.get("owner_surface") if isinstance(loaded_cfg.get("owner_surface"), Mapping) else {}
    rendered_gate = _render_thin_reusable_gate_workflow(repo_root=repo_root, existing_gate=existing_gate, loaded_cfg=loaded_cfg, profile_id=profile_id, portable_config_path=portable_config_path, reusable_ref=pinned_ref, init_mod=init_mod, cm_agent_rules=cm_agent_rules)
    rendered_pr_ops = _render_and_validate_pr_ops_workflow(existing_text=existing_pr_ops, reusable_ref=pinned_ref, config_path=portable_config_path, profile_id=profile_id, runner_var=str(owner_surf.get("local_audit_runner_enabled_var") or "CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED").strip(), dispatch_secret=str(owner_surf.get("dispatch_token_env") or "DISPATCH_TOKEN").strip(), cm_pr_ops=cm_pr_ops, cm_agent_rules=cm_agent_rules)
    source_root, pkg_root = _resolve_template_source_root(init_mod, repo_root), Path(init_mod.__file__).resolve().parent
    baselines, default_env_vals, default_crons, std_entries = _load_workflow_baselines(source_root, pkg_root), _default_owner_surface_env_values(init_mod), _default_owner_surface_crons(init_mod), {}
    thin_prof_id = getattr(init_mod, "THIN_PROFILE_ID", "thin")
    std_prof = profile_id if profile_id != thin_prof_id else next((k for k in (loaded_cfg.get("profiles") or ()) if k != thin_prof_id), None)
    for cfg_cand, only_paths in ((loaded_cfg, None), ({**loaded_cfg, "lanes": {lid: ({**lv, "driver": "local_cli"} if isinstance(lv, Mapping) and lv.get("type") == "audit" and lid in prof_lanes else lv) for lid, lv in lanes_map.items()}}, (*THIN_REUSABLE_LOCAL_AUDIT_WORKFLOWS, ".github/workflows/local-audit-request.yml")) if (not has_local_cli and any((repo_root / p).is_file() for p in (*THIN_REUSABLE_LOCAL_AUDIT_WORKFLOWS, ".github/workflows/local-audit-request.yml"))) else (None, None)):
        if std_prof and cfg_cand is not None:
            with contextlib.suppress(cm_config.ConfigError):
                for e in init_mod.render_init_plan(cfg_cand, profile_id=std_prof, config_path=portable_config_path, package_command="code-mower", builders=(), repo_root=repo_root, source_kind="explicit_repository_config").data["generated_files"]:
                    if (ep := str(e["path"])) and _is_github_workflow_path(ep) and (only_paths is None or ep in only_paths) and ep not in std_entries: std_entries[ep] = e  # noqa: E701
    if existing_gate is not None and cm_agent_rules.detect_thin_gate_caller(existing_gate) is None:
        if not _is_verified_unmodified_managed_workflow(THIN_REUSABLE_GATE_PATH, existing_gate, entries=std_entries, init_mod=init_mod, source_root=source_root, pkg_root=pkg_root, baselines=baselines, default_env_vals=default_env_vals, default_crons=default_crons): raise UpgradeError(f"existing {THIN_REUSABLE_GATE_PATH} has local customizations; reconcile manually before --to-thin-reusable", config_valid=True)  # noqa: E701
        if (g_ent := std_entries.get(THIN_REUSABLE_GATE_PATH)) and (g_mat := init_mod._materialize_generated_file({**g_ent, "package_copy_first": True} if g_ent.get("package_copy_from") else g_ent, THIN_REUSABLE_GATE_PATH, Path(THIN_REUSABLE_GATE_PATH), source_root=source_root)) and not g_mat.placeholder:
            p2_pred = lambda k: k in {"CODE_MOWER_P2_CAP_JSON", "CODE_MOWER_BLOCKER_SEVERITIES"}  # noqa: E731
            if _extract_workflow_env_map_matching(existing_gate, p2_pred) != _extract_workflow_env_map_matching(g_mat.text, p2_pred): raise UpgradeError(f"existing {THIN_REUSABLE_GATE_PATH} P2 policy differs from code-mower.yml; reconcile P2 policy before --to-thin-reusable", config_valid=True)  # noqa: E701
    planned_files, writes, removals, warnings, files_written, files_removed, files_retained = [], [], [], [], [], [], []
    counts = {"created": 0, "updated": 0, "removed": 0, "unchanged": 0, "preserved": 0, "retained": 0, "written": 0}
    def _retain(rel_p: str, reason: str, *, warn: bool = False) -> None:
        warn and warnings.append(f"{rel_p}: {reason}")
        counts["retained"] += 1; counts["preserved"] += 1; files_retained.append(rel_p); planned_files.append({"path": rel_p, "status": "retained", "added_lines": 0, "removed_lines": 0, "reason": reason})  # noqa: E702
    def _remove(rel_p: str, reason: str, raw_bytes: bytes, line_count: int) -> None:
        counts["removed"] += 1; removals.append((rel_p, reason, hashlib.sha256(raw_bytes).hexdigest())); files_removed.append(rel_p); planned_files.append({"path": rel_p, "status": "remove", "added_lines": 0, "removed_lines": line_count, "reason": reason})  # noqa: E702
    for rel_path, rendered in ((THIN_REUSABLE_GATE_PATH, rendered_gate), (THIN_REUSABLE_PR_OPS_PATH, rendered_pr_ops)):
        existing, raw_bytes, cur_mode = caller_snap[rel_path]
        if existing is None or raw_bytes is None:
            counts["created"] += 1; counts["written"] += 1; writes.append((rel_path, rendered, 0o644, None)); files_written.append(rel_path); planned_files.append({"path": rel_path, "status": "create", "added_lines": len(rendered.splitlines()), "removed_lines": 0}); continue  # noqa: E702
        eff_mode = _effective_update_mode(cur_mode, 0o644)
        if existing == rendered and (cur_mode & 0o777) == eff_mode:
            counts["unchanged"] += 1; files_retained.append(rel_path); planned_files.append({"path": rel_path, "status": "unchanged", "added_lines": 0, "removed_lines": 0, "reason": "already migrated thin caller"})  # noqa: E702
        else:
            added, removed = _count_diff_lines(existing, rendered)
            counts["updated"] += 1; counts["written"] += 1; writes.append((rel_path, rendered, eff_mode, hashlib.sha256(raw_bytes).hexdigest())); files_written.append(rel_path); planned_files.append({"path": rel_path, "status": "update", "added_lines": added, "removed_lines": removed})  # noqa: E702
    superseded_stems, pr_ops_ev_map = _superseded_workflow_stems_for_config(loaded_cfg, profile_id=profile_id, has_local_cli_lanes=has_local_cli), (_parse_workflow_meta(rendered_pr_ops)[0] or {})
    hygiene_wfs = set() if profile_id == thin_prof_id else {str(hyg.get("workflow") or "").strip().lstrip("./") for lid in prof_lanes if isinstance(ln := lanes_map.get(lid), Mapping) and ln.get("merge_authority") and isinstance(hyg := ln.get("review_hygiene"), Mapping) and hyg.get("workflow")}
    retained_workflows, wf_candidates, workflows_before, wf_scan_ok = {THIN_REUSABLE_GATE_PATH: rendered_gate, THIN_REUSABLE_PR_OPS_PATH: rendered_pr_ops}, {}, 0, True
    github_dir, wf_dir = repo_root / ".github", repo_root / ".github" / "workflows"
    if not github_dir.is_symlink() and not wf_dir.is_symlink() and wf_dir.is_dir():
        for wf in sorted(p for p in wf_dir.iterdir() if p.suffix in {".yml", ".yaml"}):
            rel, workflows_before = f".github/workflows/{wf.name}", workflows_before + 1
            if rel in {THIN_REUSABLE_GATE_PATH, THIN_REUSABLE_PR_OPS_PATH}: continue  # noqa: E701
            if wf.is_symlink() or not wf.is_file(): wf_scan_ok = False; _retain(rel, "symlink or non-regular file; refused to delete", warn=True); continue  # noqa: E701, E702
            try: wf_bytes = wf.read_bytes(); wf_text = wf_bytes.decode("utf-8")  # noqa: E701, E702
            except (OSError, UnicodeDecodeError): wf_scan_ok = False; _retain(rel, "unreadable UTF-8 workflow; refused to delete and skipped tools/ pruning", warn=True); continue  # noqa: E701, E702
            if wf.stem not in superseded_stems: retained_workflows[rel] = wf_text; _retain(rel, "required for configured local_cli audit lanes" if (wf.stem in {"local-cli-audit", "local-audit-publication"} and has_local_cli) else ("not superseded by reusable gate/pr-ops callers; retained for scheduled gate-health monitoring" if wf.stem == "code-mower-gate-health" else "unrelated or non-superseded workflow")); continue  # noqa: E701, E702
            is_local_disabled = wf.stem in {"local-cli-audit", "local-audit-publication"} and not has_local_cli
            wf_ev_map, wf_name, _ = _parse_workflow_meta(wf_text)
            uncovered = sorted(ev for ev, tps in (wf_ev_map or {}).items() if ev not in pr_ops_ev_map or (pr_ops_ev_map[ev] is not None and (tps is None or not tps <= pr_ops_ev_map[ev]))) if (wf_ev_map is not None and not is_local_disabled) else []
            has_non_auth_local = wf.stem == "local-audit-request" and any(isinstance(ln := lanes_map.get(lid), Mapping) and str(ln.get("driver") or "").strip() == "local_cli" and not ln.get("merge_authority") for lid in prof_lanes)
            if rel in hygiene_wfs or has_non_auth_local: retained_workflows[rel] = wf_text; _retain(rel, "required for non-authority local_cli lane dispatch; retained fail-closed" if has_non_auth_local else "referenced by lane review_hygiene.workflow in code-mower.yml (required by code-mower doctor for non-thin profile); retained fail-closed", warn=True)  # noqa: E701, E702
            elif wf_ev_map is None or uncovered: retained_workflows[rel] = wf_text; _retain(rel, "unparseable workflow triggers; refused to delete" if wf_ev_map is None else f"handles event(s) ({', '.join(uncovered)}) not subscribed by code-mower-pr-ops.yml; retained fail-closed", warn=True)  # noqa: E701, E702
            elif _is_verified_unmodified_managed_workflow(rel, wf_text, entries=std_entries, init_mod=init_mod, source_root=source_root, pkg_root=pkg_root, baselines=baselines, default_env_vals=default_env_vals, default_crons=default_crons): wf_candidates[rel] = (wf_text, wf_bytes, wf_name, "no local_cli lanes configured; superseded by thin reusable callers" if is_local_disabled else "superseded by thin reusable PR ops caller")  # noqa: E701
            else: retained_workflows[rel] = wf_text; _retain(rel, "customized or non-baseline workflow; refused to delete", warn=True)  # noqa: E701, E702
    default_wr, changed = set(getattr(cm_agent_rules, "DEFAULT_WORKFLOW_RUN_WORKFLOWS", ())), wf_scan_ok
    if not wf_scan_ok:
        for rel, (wf_text, *_) in sorted(wf_candidates.items()): retained_workflows[rel] = wf_text; _retain(rel, "retained fail-closed because another workflow could not be read cleanly")  # noqa: E701, E702
        wf_candidates.clear()
    while changed and wf_candidates:
        changed = False
        ret_meta = {r: (_parse_workflow_meta(t)[2], "\n".join(ln for ln in t.splitlines() if not ln.lstrip().startswith("#")), {tg for rs in _wf_runs_text(t) for tg in _extract_gh_workflow_run_targets(rs)}) for r, t in retained_workflows.items()}
        for rel in list(wf_candidates):
            wf_text, _, wf_name, _ = wf_candidates[rel]
            bname, bname_re = Path(rel).name, re.compile(rf"(?<![A-Za-z0-9_.-]){re.escape(Path(rel).name)}(?![A-Za-z0-9_.-])")
            if dep_wfs := sorted(r for r, (wr_ns, body_nc, disp_tgts) in ret_meta.items() if bname_re.search(body_nc) or any(tg in {bname, rel, f"./{rel}", wf_name} or tg.endswith(f"/{bname}") for tg in disp_tgts) or (wf_name and wf_name in (wr_ns - (default_wr if (r == THIN_REUSABLE_GATE_PATH and not has_local_cli) else set())))):
                wf_candidates.pop(rel); retained_workflows[rel] = wf_text; _retain(rel, f"referenced by retained workflow(s): {', '.join(dep_wfs)}; retained fail-closed", warn=True); changed = True  # noqa: E702
    for rel, (wf_text, wf_bytes, _, reason) in sorted(wf_candidates.items()): _remove(rel, reason, wf_bytes, len(wf_text.splitlines()))  # noqa: E701
    auth_local_needs = {str((ln.get("labels") or {}).get("needs") or "").strip().lower() for lid in prof_lanes if isinstance(ln := lanes_map.get(lid), Mapping) and ln.get("merge_authority") and str(ln.get("driver") or "").strip() == "local_cli" and isinstance(ln.get("labels"), Mapping)} - {""}
    has_auth_local = any(isinstance(ln := lanes_map.get(lid), Mapping) and ln.get("merge_authority") and str(ln.get("driver") or "").strip() == "local_cli" for lid in prof_lanes)
    has_non_auth_local_cfg = any(isinstance(ln := lanes_map.get(lid), Mapping) and not ln.get("merge_authority") and str(ln.get("driver") or "").strip() == "local_cli" for lid in prof_lanes)
    def _is_non_auth_only_local_disp(wf_t: str) -> bool:
        if not has_non_auth_local_cfg: return False  # noqa: E701
        if not has_auth_local: return True  # noqa: E701
        if ((_parse_workflow_meta(wf_t)[0] or {}).get("pull_request_target") or set()) != {"labeled"}: return False  # noqa: E701
        raw_j = _extract_workflow_env_map_matching(wf_t, lambda k: k == "LOCAL_AUDIT_LANE_LABELS_JSON").get("LOCAL_AUDIT_LANE_LABELS_JSON")
        with contextlib.suppress(ValueError, TypeError):
            if isinstance(data := json.loads(raw_j) if isinstance(raw_j, str) else None, Mapping) and data: return {str(k).strip().lower() for k in data}.isdisjoint(auth_local_needs)  # noqa: E701
        return False
    def _is_renamed_prt_dispatcher(wf_t: str) -> bool:
        if "pull_request_target" not in (_parse_workflow_meta(wf_t)[0] or {}): return False  # noqa: E701
        if _extract_workflow_env_map_matching(wf_t, lambda k: k == "CODE_MOWER_AGENT_PR_RULES_JSON"): return True  # noqa: E701
        if _is_non_auth_only_local_disp(wf_t): return False  # noqa: E701
        if _extract_workflow_env_map_matching(wf_t, lambda k: k == "LOCAL_AUDIT_LANE_LABELS_JSON"): return True  # noqa: E701
        return any(("code-mower-local-review" in rt and "/dispatches" in rt) or any(tg in {"local-cli-audit.yml", "local-cli-audit.yaml", ".github/workflows/local-cli-audit.yml", "./.github/workflows/local-cli-audit.yml", "Code Mower Local CLI Audits"} or tg.endswith(("/local-cli-audit.yml", "/local-cli-audit.yaml")) for tg in _extract_gh_workflow_run_targets(rt)) for rt in _wf_runs_text(wf_t))
    if overlap_disp := sorted(r for r, t in retained_workflows.items() if r not in {THIN_REUSABLE_GATE_PATH, THIN_REUSABLE_PR_OPS_PATH} and ((Path(r).stem in THIN_REUSABLE_SUPERSEDED_WORKFLOW_STEMS and not (Path(r).stem == "local-audit-request" and _is_non_auth_only_local_disp(t))) or _is_renamed_prt_dispatcher(t))):
        ov_msg = f"retained dispatcher workflow(s) ({', '.join(overlap_disp)}) overlap with {THIN_REUSABLE_PR_OPS_PATH}; reconcile or remove them before applying --to-thin-reusable"
        if mode == "apply": raise UpgradeError(ov_msg, config_valid=True)  # noqa: E701
        warnings.append(ov_msg)
    tools_dir, lane_cfg_dir = repo_root / "tools", repo_root / "tools" / "lane_configs"
    if tools_dir.is_symlink(): warnings.append("tools/: symlinked tools directory; skipped obsolete tools/*.py pruning (fail closed)")  # noqa: E701
    else:
        managed_tools = {p for p in (*THIN_REUSABLE_TOOL_MIRRORS, *(str(t) for t, *_ in getattr(init_mod, "PRODUCT_SUPPORT_FILES", ())), *(f"tools/lane_configs/{c.name}" for c in (sorted(lane_cfg_dir.glob("*.py")) if (not lane_cfg_dir.is_symlink() and lane_cfg_dir.is_dir()) else ()))) if not ((tp := repo_root / p).is_file() and not tp.is_symlink() and not _is_verified_code_mower_tool_mirror(p, tp.read_text(encoding="utf-8", errors="ignore"), pkg_root=pkg_root, source_root=source_root, init_mod=init_mod))}
        tool_refs, tool_scan_ok = _collect_retained_tool_references(repo_root, retained_workflows, managed_tool_paths=managed_tools)
        can_prune_tools = wf_scan_ok and tool_scan_ok
        not tool_scan_ok and warnings.append("tools/: skipped obsolete tools/*.py pruning because a retained workflow, composite action, or script could not be parsed cleanly (fail closed)")
        for rel_tool in sorted(dict.fromkeys([*THIN_REUSABLE_TOOL_MIRRORS, *([f"tools/lane_configs/{c.name}" for c in sorted(lane_cfg_dir.glob("*.py"))] if (not lane_cfg_dir.is_symlink() and lane_cfg_dir.is_dir()) else ())])):
            target = repo_root / rel_tool
            if not (target.exists() or target.is_symlink()): continue  # noqa: E701
            if target.is_symlink() or not target.is_file(): _retain(rel_tool, "symlink or non-regular file; refused to delete", warn=True); continue  # noqa: E701, E702
            try: tool_bytes = target.read_bytes(); tool_text = tool_bytes.decode("utf-8")  # noqa: E701, E702
            except (OSError, UnicodeDecodeError): _retain(rel_tool, "unreadable UTF-8 file; refused to delete", warn=True); continue  # noqa: E701, E702
            if ref_wfs := sorted(tool_refs.get(rel_tool, ())): _retain(rel_tool, f"referenced by retained workflow(s): {', '.join(ref_wfs)}")  # noqa: E701
            elif not can_prune_tools: _retain(rel_tool, "retained fail-closed because workflow/tool dependency scan was incomplete")  # noqa: E701
            elif _is_verified_code_mower_tool_mirror(rel_tool, tool_text, pkg_root=pkg_root, source_root=source_root, init_mod=init_mod): _remove(rel_tool, "obsolete Code Mower tools/*.py mirror unused by retained workflows", tool_bytes, len(tool_text.splitlines()))  # noqa: E701
            else: _retain(rel_tool, "locally modified or non-Code-Mower file; refused to delete", warn=True)  # noqa: E701
    if cfg_sync is not None:
        mac_p = repo_root / "tools" / "lanes" / "run_mac_lane.sh"
        has_embedded = (not wf_scan_ok) or tools_dir.is_symlink() or (repo_root / "tools" / "lanes").is_symlink() or mac_p.exists() or mac_p.is_symlink() or any(any(tok in wf_t for tok in ("CODE_MOWER_AUTHOR_EXCLUSION_JSON", "CODE_MOWER_AGENT_PR_RULES_JSON")) for wf_t in retained_workflows.values())
        if has_embedded:
            raise UpgradeError("--sync-builder-identity cannot update code-mower.yml while retained workflows or tools/lanes/run_mac_lane.sh embed builder identity rules; reconcile them first", config_valid=True)
        cfg_rp, cfg_old, cfg_new, cfg_mode, cfg_sha = cfg_sync
        cfg_add, cfg_rem = _count_diff_lines(cfg_old, cfg_new)
        counts["updated"] += 1; counts["written"] += 1; writes.append((cfg_rp, cfg_new, cfg_mode, cfg_sha)); files_written.append(cfg_rp); planned_files.append({"path": cfg_rp, "status": "update", "added_lines": cfg_add, "removed_lines": cfg_rem})  # noqa: E702
    wf_after = workflows_before - sum(1 for p, *_ in removals if _is_github_workflow_path(p)) + sum(1 for item in planned_files if item["status"] == "create" and _is_github_workflow_path(item["path"]))
    net_reduction = workflows_before - wf_after
    counts.update({"workflows_before": workflows_before, "workflows_after": wf_after, "net_workflow_reduction": net_reduction})
    removed_dirs = ["tools/lane_configs"] if (not tools_dir.is_symlink() and not lane_cfg_dir.is_symlink() and lane_cfg_dir.is_dir() and any(p.startswith("tools/lane_configs/") for p in files_removed) and all(f"tools/lane_configs/{c.name}" in files_removed for c in lane_cfg_dir.iterdir())) else []
    planned_files.sort(key=lambda item: item["path"]); files_written.sort(); files_removed.sort(); files_retained.sort()  # noqa: E702
    workflows_to_lint, lint_status = [(THIN_REUSABLE_GATE_PATH, rendered_gate), (THIN_REUSABLE_PR_OPS_PATH, rendered_pr_ops)], "skipped_by_flag"
    if ref_warn := _verify_thin_reusable_ref(pinned_ref, caller_workflows=workflows_to_lint, require_verified=(mode == "apply" and bool(writes or removals))): warnings.append(ref_warn)  # noqa: E701
    if not no_actionlint:
        try: from . import workflow_actionlint as wf_lint; wf_lint.run_actionlint_on_workflows([wf_lint.GeneratedWorkflow(path=p, text=t) for p, t in workflows_to_lint]); lint_status = "passed"  # noqa: E701, E702
        except ImportError: lint_status = "skipped_not_installed"  # noqa: E701
        except Exception as exc:
            if type(exc).__name__ == "WorkflowLintUnavailable": lint_status = "skipped_not_installed"  # noqa: E701
            elif type(exc).__name__ == "WorkflowLintError": raise UpgradeError(_sanitize_lint_error_message(str(exc), workflows_to_lint), config_valid=True, actionlint="failed") from exc  # noqa: E701
            else: raise  # noqa: E701
    if mode == "apply":
        applied_paths: list[str] = []
        def _chk_w(rp: str, sha: str | None) -> Path:
            if (sha is None and ((t := _validate_managed_path(repo_root, rp)).exists() or t.is_symlink())) or (sha is not None and (not (t := _validate_managed_path(repo_root, rp)).is_file() or t.is_symlink() or hashlib.sha256(t.read_bytes()).hexdigest() != sha)): raise UpgradeError(f"refusing to write {rp}: file changed on disk after planning", config_valid=True)  # noqa: E701
            return t
        def _chk_r(rp: str, sha: str) -> Path:
            if (t := _validate_managed_path(repo_root, rp)).is_symlink() or not t.is_file() or hashlib.sha256(t.read_bytes()).hexdigest() != sha: raise UpgradeError(f"refusing to delete {rp}: file changed or became non-regular after planning", config_valid=True)  # noqa: E701
            return t
        [_chk_w(rp, sha) for rp, _, _, sha in writes]; [_chk_r(rp, sha) for rp, _, sha in removals]  # noqa: E702
        try:
            for rp, text, fm, sha in writes: _chk_w(rp, sha); _atomic_write(repo_root, rp, text, fm); applied_paths.append(rp)  # noqa: E701, E702
            for rp, _, sha in removals: _chk_r(rp, sha).unlink(); applied_paths.append(rp)  # noqa: E701, E702
            for rel_d in removed_dirs:
                with contextlib.suppress(OSError): (repo_root / rel_d).rmdir()  # noqa: E701
        except (UpgradeError, OSError) as exc: raise (UpgradeError(f"{exc} (partial apply; already mutated: {', '.join(applied_paths)})", config_valid=True, actionlint=lint_status) if applied_paths else (exc if isinstance(exc, UpgradeError) else UpgradeError(str(exc), config_valid=True, actionlint=lint_status))) from exc  # noqa: E701
    check_bot_authors and warnings.extend(_check_upgrade_bot_authors(repo_root, loaded_cfg))
    has_changes = bool(files_written or files_removed)
    return {"schema": UPGRADE_REPORT_SCHEMA, "mode": mode, "to_thin_reusable": True, "status": "drift" if (mode == "check" and has_changes) else "ok", "repo_root": str(repo_root), "profile": profile_id, "pin_ref": pinned_ref, "reusable_ref": pinned_ref, "has_local_cli_lanes": has_local_cli, "builders": [], "preserved_customizations": sorted({*([] if cfg_sync is not None else [portable_config_path]), *(r for r in THIN_REUSABLE_LOCAL_AUDIT_WORKFLOWS if r in files_retained)}), "preserved_overrides": [], "obsolete_managed_workflows": [], "files_written": files_written, "files_removed": files_removed, "files_retained": files_retained, "removed_dirs": removed_dirs, "net_workflow_reduction": net_reduction, "warnings": warnings, "summary": counts, "files": planned_files, "validation": {"config_valid": True, "actionlint": lint_status}}, (EXIT_DRIFT if (mode == "check" and has_changes) else EXIT_OK)


def _plan_retired_tool_pruning(repo_root: Path, *, managed_workflows: Sequence[tuple[str, str]], pending_writes: Mapping[str, str], pkg_root: Path, source_root: Path, init_mod: Any) -> tuple[list[tuple[str, str]], list[dict[str, Any]], list[str]]:
    retired_paths = tuple(str(t) for t, *_ in getattr(init_mod, "RETIRED_PRODUCT_SUPPORT_FILES", ()))
    if not retired_paths or not any((repo_root / p).exists() or (repo_root / p).is_symlink() for p in retired_paths): return [], [], []  # noqa: E701
    warnings, tools_dir, lane_cfg_dir = [], repo_root / "tools", repo_root / "tools" / "lane_configs"
    if tools_dir.is_symlink(): return [], [], ["tools/: symlinked tools directory; skipped obsolete tools/*.py pruning (fail closed)"]  # noqa: E701
    retained_workflows, wf_dir, wf_scan_ok = dict(managed_workflows), repo_root / ".github" / "workflows", True
    if (repo_root / ".github").is_symlink() or wf_dir.is_symlink(): wf_scan_ok = False  # noqa: E701
    elif wf_dir.is_dir():
        for wf_path in sorted(wf_dir.iterdir()):
            if wf_path.suffix not in {".yml", ".yaml"} or (rel_wf := f".github/workflows/{wf_path.name}") in retained_workflows: continue  # noqa: E701
            if wf_path.is_symlink() or not wf_path.is_file(): wf_scan_ok = False; continue  # noqa: E701, E702
            try: retained_workflows[rel_wf] = wf_path.read_text(encoding="utf-8")  # noqa: E701
            except (OSError, UnicodeDecodeError): wf_scan_ok = False  # noqa: E701
    def _is_verified_managed_tool_file(rel_path: str) -> bool:
        tp = repo_root / rel_path
        if not (tp.exists() or tp.is_symlink()): return True  # noqa: E701
        if tp.is_symlink() or not tp.is_file(): return False  # noqa: E701
        try: content = tp.read_bytes().decode("utf-8")  # noqa: E701
        except (OSError, UnicodeDecodeError): return False  # noqa: E701
        return _is_verified_code_mower_tool_mirror(rel_path, content, pkg_root=pkg_root, source_root=source_root, init_mod=init_mod)
    managed_tools = {p for p in (*THIN_REUSABLE_TOOL_MIRRORS, *(str(t) for t, *_ in getattr(init_mod, "PRODUCT_SUPPORT_FILES", ())), *retired_paths, *(f"tools/lane_configs/{c.name}" for c in (sorted(lane_cfg_dir.glob("*.py")) if (not lane_cfg_dir.is_symlink() and lane_cfg_dir.is_dir()) else ()))) if p in pending_writes or _is_verified_managed_tool_file(p)}
    tool_refs, tool_scan_ok = _collect_retained_tool_references(repo_root, retained_workflows, managed_tool_paths=managed_tools, pending_writes=pending_writes)
    can_prune = wf_scan_ok and tool_scan_ok
    if not can_prune: warnings.append("tools/: skipped obsolete tools/*.py pruning because a retained workflow, composite action, or script could not be parsed cleanly (fail closed)")  # noqa: E701
    removals, planned = [], []
    for rel_tool in retired_paths:
        target = repo_root / rel_tool
        if not (target.exists() or target.is_symlink()): continue  # noqa: E701
        if target.is_symlink() or not target.is_file(): warnings.append(f"{rel_tool}: symlink or non-regular file; refused to delete"); continue  # noqa: E701, E702
        target = _validate_managed_path(repo_root, rel_tool)
        try: tool_bytes = target.read_bytes(); tool_text = tool_bytes.decode("utf-8")  # noqa: E701, E702
        except (OSError, UnicodeDecodeError): warnings.append(f"{rel_tool}: unreadable UTF-8 file; refused to delete"); continue  # noqa: E701, E702
        if (tool_refs.get(rel_tool, set()) - {rel_tool}) or not can_prune: continue  # noqa: E701
        if _is_verified_code_mower_tool_mirror(rel_tool, tool_text, pkg_root=pkg_root, source_root=source_root, init_mod=init_mod):
            removals.append((rel_tool, hashlib.sha256(tool_bytes).hexdigest()))
            planned.append({"path": rel_tool, "status": "remove", "added_lines": 0, "removed_lines": len(tool_text.splitlines()), "reason": "obsolete vendored Code Mower tool mirror"})
        else: warnings.append(f"{rel_tool}: locally modified or non-Code-Mower file; refused to delete")  # noqa: E701
    return removals, planned, warnings


def _zero_workflow_config(
    repo_root: Path, config: str | None, profile: str | None, *, keep_local_cli_audits: bool = False,
) -> tuple[str, Mapping[str, Any] | None, str | None, bool, tuple[str, ...]]:
    from . import agent_rules as cm_agent_rules, policy_spec

    policy = _validate_managed_path(repo_root, policy_spec.POLICY_SPEC_PATH)
    has_policy = policy.exists()
    if has_policy:
        try:
            spec = policy_spec.load_policy_spec(policy)
        except policy_spec.PolicySpecError as exc:
            raise UpgradeError(str(exc)) from exc
        if spec.gate_publisher != "cloud_app":
            raise UpgradeError(f"{policy_spec.POLICY_SPEC_PATH} has gate_publisher: {spec.gate_publisher}, expected cloud_app")
    if config is not None:
        legacy, source = _resolve_config_path(repo_root, config, allow_custom=True)
    else:
        legacy = _validate_managed_path(repo_root, "code-mower.yml")
        source = policy_spec.POLICY_SPEC_PATH if has_policy else "code-mower.yml"
        if not legacy.exists():
            if has_policy:
                return source, None, None, False, ()
            raise UpgradeError(f"missing {policy_spec.POLICY_SPEC_PATH} or code-mower.yml with gate.publisher: cloud_app")
    if not legacy.is_file():
        raise UpgradeError(f"expected a regular config file: {legacy}")
    try:
        cfg = cm_config.load_config(legacy)
        if issues := cm_config.validate_config(cfg):
            raise UpgradeError(f"invalid config:\n{cm_config._format_issues(issues)}")
        if config is not None or not has_policy or "publisher" in (cfg.get("gate") or {}):
            if cm_config.gate_publisher_from_config(cfg) != "cloud_app":
                raise UpgradeError(f"{legacy.name} requires gate.publisher: cloud_app for --to-zero-workflow")
    except (cm_config.ConfigError, ValueError, TypeError) as exc:
        raise UpgradeError(f"invalid config: {_sanitize_lint_error_message(str(exc), ())}") from exc
    lanes = cfg["lanes"]
    try:
        profile_id = _resolve_profile(repo_root, cfg, profile)
    except UpgradeError as exc:
        if profile is not None or not str(exc).startswith(("cannot infer active profile", "ambiguous active profile")):
            raise
        profile_id = None
        active = [name for name, lane in lanes.items() if lane.get("enabled_by_default") is not False]
    else:
        active = cfg["profiles"][profile_id]["lanes"]
    if profile is None:
        for rel in cm_agent_rules.GATE_WORKFLOW_RELPATHS:
            gate = repo_root / rel
            if gate.is_symlink() or not gate.is_file():
                continue
            text = _read_utf8(_validate_managed_path(repo_root, rel), rel)
            for name in _extract_workflow_env_scalars(text, "CODE_MOWER_PROFILE", include_expressions=True):
                if name not in cfg["profiles"]:
                    raise UpgradeError(f"existing gate workflow references unknown profile {name!r}", config_valid=True)
            if profile_id is None:
                _, parsed = _extract_workflow_env_json(text, "CODE_MOWER_GATE_LANES_JSON")
                if isinstance(parsed, list):
                    active.extend(str(item["id"]) for item in parsed if isinstance(item, Mapping) and item.get("id"))
    active_local_cli = [name for name in active if lanes.get(name, {}).get("driver") == "local_cli"]
    if not keep_local_cli_audits and active_local_cli:
        raise UpgradeError(f"--to-zero-workflow cannot remove workflows needed by active local_cli lane {active_local_cli[0]}")
    return source or str(legacy), cfg, profile_id, bool(active_local_cli), tuple(dict.fromkeys(active))


def _zero_workflow_standard_entries(
    repo_root: Path, init_mod: Any, loaded_cfg: Mapping[str, Any] | None, profile_id: str | None,
    active_lanes: Sequence[str] = (),
) -> tuple[list[dict[str, Mapping[str, Any]]], dict[str, Mapping[str, Any]] | None]:
    from . import package

    # Reconstruct pre-migration workflows without changing the validated cloud config.
    candidates: list[tuple[Mapping[str, Any], str, bool]] = []
    if loaded_cfg is not None:
        resolved_exact = bool(profile_id and profile_id != init_mod.THIN_PROFILE_ID)
        selected = profile_id if resolved_exact else "recommended"
        if resolved_exact and selected in loaded_cfg["profiles"]:
            cfg = {**loaded_cfg, "gate": {"publisher": "actions"}}
            candidates.append((cfg, selected, True))
        else:
            if active_lanes and all(lane in loaded_cfg["lanes"] for lane in active_lanes):
                exact_prof = "__zero_workflow_active__"
                exact_cfg = {
                    **loaded_cfg,
                    "gate": {"publisher": "actions"},
                    "profiles": {**loaded_cfg["profiles"], exact_prof: {"description": "resolved active lanes", "lanes": list(active_lanes)}},
                }
                candidates.append((exact_cfg, exact_prof, True))
            if selected in loaded_cfg["profiles"]:
                cfg = {**loaded_cfg, "gate": {"publisher": "actions"}}
                candidates.append((cfg, selected, False))
        if selected in loaded_cfg["profiles"]:
            cfg = {**loaded_cfg, "gate": {"publisher": "actions"}}
            active = cfg["profiles"][selected]["lanes"]
            local_lanes = {
                name: {**lane, "driver": "local_cli"} if name in active and lane["type"] == "audit" else lane
                for name, lane in cfg["lanes"].items()
            }
            if local_lanes != cfg["lanes"]:
                candidates.append(({**cfg, "lanes": local_lanes}, selected, False))
    candidates.append((cm_config.load_config(package.packaged_starter_config_path()), "recommended", False))

    variants, primary_entries = [], None
    for cfg, selected, is_primary in candidates:
        # Existing thin callers or alternate filenames can prevent repo-aware rendering.
        for root in (repo_root, None):
            try:
                plan = init_mod.render_init_plan(
                    cfg, profile_id=selected, config_path=init_mod.ADOPTION_CONFIG_PATH,
                    repo_root=root, source_kind="explicit_repository_config",
                )
            except cm_config.ConfigError:
                continue
            entries = {
                entry["path"]: entry for entry in plan.data["generated_files"]
                if _is_github_workflow_path(entry["path"]) and entry["source"] != "thin-reusable-gate-caller"
            }
            variants.append(entries)
            if is_primary:
                primary_entries = entries
            break
    return variants, primary_entries


def _zero_workflow_thin_caller(canonical: str, wf_text: str) -> bool:
    from . import agent_rules as cm_agent_rules

    yaml_mod = _load_yaml_module()
    if yaml_mod is None:
        return False
    try:
        doc = _safe_load_yaml(yaml_mod, wf_text)
        jobs = doc.get("jobs") if isinstance(doc, Mapping) else None
        if not isinstance(jobs, Mapping) or len(jobs) != 1:
            return False
        job = next(iter(jobs.values()))
        if not isinstance(job, Mapping) or "steps" in job or not isinstance(job.get("uses"), str):
            return False
        if canonical == "code-mower-pr-ops.yml" and job["uses"].startswith(f"{THIN_REUSABLE_PR_OPS_WORKFLOW}@"):
            return True
        return cm_agent_rules.detect_thin_gate_caller(wf_text) is not None
    except (yaml_mod.YAMLError, ValueError):
        return False


def _workflow_dispatched_gate_filenames(wf_text: str) -> list[str]:
    found: list[str] = []
    for run_text in _wf_runs_text(wf_text):
        for target in _extract_gh_workflow_run_targets(run_text):
            raw = target.strip()
            lower = raw.lower()
            if lower.startswith("./"):
                raw, lower = raw[2:], lower[2:]
            if lower.startswith(".github/workflows/"):
                raw, lower = raw[len(".github/workflows/"):], lower[len(".github/workflows/"):]
            if lower in {"code-mower-gate.yml", "code-mower-gate.yaml"} and raw not in found:
                found.append(raw)
    return found


def _run_zero_workflow_upgrade(
    repo_root: Path, mode: str, config: str | None, profile: str | None, *, keep_local_cli_audits: bool = False,
) -> tuple[dict[str, Any], int]:
    from .onboarding_v2 import ZERO_WORKFLOW_LOCAL_CLI_AUDIT_WORKFLOWS, ZERO_WORKFLOW_OBSOLETE_WORKFLOWS

    directory = repo_root / ".github/workflows"
    if directory.parent.is_symlink() or directory.is_symlink():
        raise UpgradeError("refusing symlink at .github or .github/workflows")
    source, loaded_cfg, profile_id, has_active_local_cli, active_lanes = _zero_workflow_config(
        repo_root, config, profile, keep_local_cli_audits=keep_local_cli_audits,
    )
    init_mod = cm_migration._load_init_module()
    source_root = _resolve_template_source_root(init_mod, repo_root)
    pkg_root = Path(init_mod.__file__).resolve().parent
    baselines = _load_workflow_baselines(source_root, pkg_root)
    default_env_vals = _default_owner_surface_env_values(init_mod)
    default_crons = _default_owner_surface_crons(init_mod)
    variants, primary_entries = _zero_workflow_standard_entries(repo_root, init_mod, loaded_cfg, profile_id, active_lanes)

    def retention_reason(canonical: str, raw: bytes) -> str | None:
        try:
            wf_text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return "non-UTF-8 workflow; retained for manual review"
        if _zero_workflow_thin_caller(canonical, wf_text):
            return None
        canonical_rel = f".github/workflows/{canonical}"
        for std_entries in variants:
            if _is_verified_unmodified_managed_workflow(
                canonical_rel, wf_text, entries=std_entries, init_mod=init_mod, source_root=source_root,
                pkg_root=pkg_root, baselines=baselines, default_env_vals=default_env_vals, default_crons=default_crons,
            ):
                return None
        return "customized or non-Code-Mower workflow; retained for manual review"

    removals, retained, warnings, files = {}, [], [], []
    obsolete_names = ZERO_WORKFLOW_OBSOLETE_WORKFLOWS | {"code-mower.yml"}
    if keep_local_cli_audits:
        obsolete_names -= ZERO_WORKFLOW_LOCAL_CLI_AUDIT_WORKFLOWS
    workflow_entries = [
        entry for entry in (sorted(directory.iterdir()) if directory.is_dir() else ())
        if entry.suffix.lower() in {".yml", ".yaml"}
    ]
    regular_canonicals = {
        f"{entry.stem.lower()}.yml" for entry in workflow_entries
        if not entry.is_symlink() and entry.is_file()
    }
    needs_local_dispatcher = keep_local_cli_audits and (
        has_active_local_cli or "local-cli-audit.yml" in regular_canonicals
    )
    local_audit_request_covers_all = False
    if needs_local_dispatcher and primary_entries is not None and ".github/workflows/local-audit-request.yml" in primary_entries:
        for entry in workflow_entries:
            if entry.is_symlink() or not entry.is_file() or f"{entry.stem.lower()}.yml" != "local-audit-request.yml":
                continue
            rel = entry.relative_to(repo_root).as_posix()
            try:
                req_text = _validate_managed_path(repo_root, rel).read_bytes().decode("utf-8")
            except UnicodeDecodeError:
                continue
            if _is_verified_unmodified_managed_workflow(
                ".github/workflows/local-audit-request.yml", req_text, entries=primary_entries,
                init_mod=init_mod, source_root=source_root, pkg_root=pkg_root,
                baselines=baselines, default_env_vals=default_env_vals, default_crons=default_crons,
            ):
                local_audit_request_covers_all = True
                break
    kept_local_audit_texts: list[tuple[str, str]] = []
    remaining_regular_names: set[str] = set()
    for entry in workflow_entries:
        path = entry.relative_to(repo_root).as_posix()
        canonical = f"{entry.stem.lower()}.yml"
        warn = False
        if keep_local_cli_audits and canonical in ZERO_WORKFLOW_LOCAL_CLI_AUDIT_WORKFLOWS:
            if entry.is_symlink() or not entry.is_file():
                reason = "symlink or non-regular workflow"
                warn = True
            else:
                remaining_regular_names.add(entry.name)
                reason = "retained self-hosted local_cli audit workflow (--keep-local-cli-audits)"
                if canonical == "local-cli-audit.yml":
                    try:
                        kept_local_audit_texts.append((path, _validate_managed_path(repo_root, path).read_bytes().decode("utf-8")))
                    except UnicodeDecodeError:
                        reason = "non-UTF-8 workflow; retained for manual review"
                        warn = True
        elif needs_local_dispatcher and not local_audit_request_covers_all and canonical == "code-mower-pr-ops.yml":
            if entry.is_symlink() or not entry.is_file():
                reason = "symlink or non-regular workflow"
            else:
                remaining_regular_names.add(entry.name)
                reason = "retained local_cli audit dispatcher because local-audit-request.yml is absent or does not cover all active local_cli lanes; update or restore local-audit-request.yml before removing"
            warn = True
        elif canonical not in obsolete_names:
            if not entry.is_symlink() and entry.is_file():
                remaining_regular_names.add(entry.name)
            reason = "unrelated workflow"
        elif entry.is_symlink() or not entry.is_file():
            reason = "symlink or non-regular workflow"
            warn = True
        else:
            raw = _validate_managed_path(repo_root, path).read_bytes()
            reason = retention_reason(canonical, raw)
            if reason is None:
                removals[path] = hashlib.sha256(raw).digest()
                files.append({"path": path, "status": "remove", "added_lines": 0, "removed_lines": len(raw.splitlines()),
                              "reason": "obsolete control-plane workflow superseded by cloud_app zero-workflow"})
                continue
            remaining_regular_names.add(entry.name)
            warn = True
        if warn:
            warnings.append(f"{path}: {reason}")
        retained.append(path)
        files.append({"path": path, "status": "retained", "reason": reason, "added_lines": 0, "removed_lines": 0})
    for path, wf_text in kept_local_audit_texts:
        missing_gates = [name for name in _workflow_dispatched_gate_filenames(wf_text) if name not in remaining_regular_names]
        if missing_gates:
            warnings.append(
                f"{path}: dispatches deleted or missing {', '.join(missing_gates)} on audit failure (recompute_gate); "
                "remove recompute_gate for cloud_app zero-workflow"
            )
    if mode == "apply":
        def checked_removal(path: str) -> Path:
            target = _validate_managed_path(repo_root, path)
            if target.is_symlink() or not target.is_file() or hashlib.sha256(target.read_bytes()).digest() != removals[path]:
                raise UpgradeError(f"refusing to delete {path}: file changed after planning", config_valid=True)
            return target
        for path in removals:
            checked_removal(path)
        for path in removals:
            checked_removal(path).unlink()
    drift = mode == "check" and bool(removals)
    return {
        "schema": UPGRADE_REPORT_SCHEMA, "mode": mode, "to_zero_workflow": True,
        "keep_local_cli_audits": keep_local_cli_audits, "status": "drift" if drift else "ok",
        "repo_root": str(repo_root), "config_source": source, "gate_publisher": "cloud_app",
        "files_removed": list(removals), "files_retained": retained, "warnings": warnings, "files": files,
        "summary": {"removed": len(removals), "retained": len(retained),
                    "workflows_before": len(files), "workflows_after": len(retained)},
        "validation": {"config_valid": True, "actionlint": "skipped"},
    }, EXIT_DRIFT if drift else EXIT_OK


def run_upgrade(
    *, repo: str | Path = ".", config: str | None = None, profile: str | None = None, pin: str | None = None,
    builders: str | None = None, dry_run: bool = False, check: bool = False, apply: bool = False,
    no_actionlint: bool = False, replace_wrappers: bool = False, replace_docs: bool = False,
    replace_workflows: bool = False, pin_only: bool = False, force: bool = False,
    to_thin_reusable: bool = False, reusable_ref: str | None = None, check_bot_authors: bool = True,
    to_zero_workflow: bool = False, keep_local_cli_audits: bool = False, sync_builder_identity: bool = False,
) -> tuple[dict[str, Any], int]:
    if sum(bool(x) for x in (apply, dry_run, check)) > 1:
        raise UpgradeError("cannot combine --apply, --dry-run, and --check")
    if keep_local_cli_audits and not to_zero_workflow:
        raise UpgradeError("--keep-local-cli-audits is only supported with --to-zero-workflow")
    raw_repo = Path(repo).expanduser()
    if raw_repo.is_symlink() or not raw_repo.is_dir():
        raise UpgradeError(f"invalid or symlinked repo root: {raw_repo}")
    repo_root = raw_repo.resolve()
    if to_zero_workflow:
        conflicts = {"--to-thin-reusable": to_thin_reusable, "--pin-only": pin_only, "--force": force,
                     "--reusable-ref": reusable_ref is not None, "--pin": pin is not None, "--builders": builders is not None,
                     "--replace-wrappers": replace_wrappers, "--replace-docs": replace_docs, "--replace-workflows": replace_workflows,
                     "--sync-builder-identity": sync_builder_identity}
        if bad := [flag for flag, enabled in conflicts.items() if enabled]:
            raise UpgradeError(f"--to-zero-workflow cannot be combined with {', '.join(bad)}")
        mode = "check" if check else "apply" if apply else "dry-run"
        return _run_zero_workflow_upgrade(repo_root, mode, config, profile, keep_local_cli_audits=keep_local_cli_audits)
    if to_thin_reusable:
        return _run_thin_reusable_upgrade(repo_root=repo_root, mode="check" if check else ("apply" if apply else "dry-run"), config=config, profile=profile, reusable_ref=reusable_ref, pin=pin, builders=builders, no_actionlint=no_actionlint, replace_wrappers=replace_wrappers, replace_docs=replace_docs, replace_workflows=replace_workflows, pin_only=pin_only, force=force, check_bot_authors=check_bot_authors, sync_builder_identity=sync_builder_identity)
    if reusable_ref is not None:
        raise UpgradeError("--reusable-ref is only supported with --to-thin-reusable")
    mode = "check" if check else ("dry-run" if dry_run else "apply")
    if pin_only:
        if sync_builder_identity:
            raise UpgradeError("--pin-only cannot be combined with --sync-builder-identity")
        return _run_pin_only_upgrade(repo_root=repo_root, mode=mode, pin=pin, builders=builders, config=config, profile=profile, no_actionlint=no_actionlint, replace_wrappers=replace_wrappers, replace_docs=replace_docs, replace_workflows=replace_workflows, force=force, check_bot_authors=check_bot_authors)
    if force:
        raise UpgradeError("--force is only supported with --pin-only")
    pr_ops_p = repo_root / THIN_REUSABLE_PR_OPS_PATH
    if not (repo_root / ".github").is_symlink() and not (repo_root / ".github" / "workflows").is_symlink() and not pr_ops_p.is_symlink() and pr_ops_p.is_file() and (ym := _load_yaml_module()) is not None:
        pr_doc = None
        with contextlib.suppress(ym.YAMLError): pr_doc = _safe_load_yaml(ym, _read_utf8(pr_ops_p, THIN_REUSABLE_PR_OPS_PATH))  # noqa: E701
        if any(isinstance(j, Mapping) and str(j.get("uses") or "").startswith(f"{THIN_REUSABLE_PR_OPS_WORKFLOW}@") for j in ((pr_doc.get("jobs") or {}).values() if isinstance(pr_doc, Mapping) and isinstance(pr_doc.get("jobs"), Mapping) else ())): raise UpgradeError(f"repository is already migrated to thin reusable callers ({THIN_REUSABLE_PR_OPS_PATH} present); rerun with --to-thin-reusable (add --apply to write/prune) so removed workflows are not recreated", config_valid=True)  # noqa: E701
    config_path, config_rel = _resolve_config_path(repo_root, config)
    try:
        loaded_cfg = cm_config.load_config(config_path)
    except cm_config.ConfigError as exc:
        detail = (
            _format_yaml_error_safe(exc.__cause__)
            if (exc.__cause__ is not None and getattr(exc.__cause__, "problem_mark", None) is not None)
            else _sanitize_lint_error_message(str(exc), ())
        )
        raise UpgradeError(f"invalid config: {detail}") from exc
    if issues := cm_config.validate_config(loaded_cfg):
        raise UpgradeError(f"invalid config:\n{cm_config._format_issues(issues)}")
    orig_loaded_cfg = loaded_cfg
    synced_loaded, cfg_sync = _plan_config_antigravity_sync(config_path, config_rel) if sync_builder_identity else (None, None)
    if synced_loaded is not None:
        loaded_cfg = synced_loaded
    init_mod = cm_migration._load_init_module()
    profile_id = _resolve_profile(repo_root, loaded_cfg, profile)
    is_thin_profile = profile_id == getattr(init_mod, "THIN_PROFILE_ID", "thin")
    if is_thin_profile and builders is not None:
        raise UpgradeError("--builders is not supported with --profile thin", config_valid=True)
    builder_lanes = () if is_thin_profile else _detect_builders(repo_root, loaded_cfg, builders, init_mod)
    owner_cfg = loaded_cfg.get("owner_surface")
    builders_explicit = builders is not None or (
        isinstance(owner_cfg, Mapping) and "lane_runner_builders" in owner_cfg
    )
    portable_config_path = config_rel or init_mod.ADOPTION_CONFIG_PATH
    try:
        plan = init_mod.render_init_plan(
            loaded_cfg,
            profile_id=profile_id,
            config_path=portable_config_path,
            package_command="code-mower",
            builders=builder_lanes,
            repo_root=repo_root,
            source_kind="explicit_repository_config",
            reusable_gate_ref=pin if is_thin_profile and pin else None,
        )
    except cm_config.ConfigError as exc:
        raise UpgradeError(str(exc), config_valid=True) from exc

    source_root = _resolve_template_source_root(init_mod, repo_root)
    pkg_root = Path(init_mod.__file__).resolve().parent
    workflow_baselines = _load_workflow_baselines(source_root, pkg_root)
    entries = {str(e["path"]): e for e in plan.data["generated_files"]}
    pre_sync_entries: dict[str, Mapping[str, Any]] = {}
    if cfg_sync is not None:
        with contextlib.suppress(cm_config.ConfigError):
            pre_plan = init_mod.render_init_plan(
                orig_loaded_cfg, profile_id=profile_id, config_path=portable_config_path, package_command="code-mower",
                builders=builder_lanes, repo_root=repo_root, source_kind="explicit_repository_config",
                reusable_gate_ref=pin if is_thin_profile and pin else None,
            )
            pre_sync_entries = {str(e["path"]): e for e in pre_plan.data["generated_files"] if _is_github_workflow_path(str(e["path"])) or str(e["path"]) == getattr(init_mod, "LANE_MAC_RUNNER_SCRIPT_PATH", "tools/lanes/run_mac_lane.sh")}
    managed_workflow_names = {Path(p).name for p in entries if _is_github_workflow_path(p)}
    pin_ref, existing_url, extra_pin_settings, pin_preserved = (None, None, (), False) if is_thin_profile else _detect_standalone_pin(repo_root, pin, managed_workflows=managed_workflow_names)
    migrated_pin_vals: dict[str, str] = {}
    if pin_ref is not None:
        migrated_pin_vals[STANDALONE_REF_KEY] = pin_ref
    if existing_url is not None:
        migrated_pin_vals[STANDALONE_REPO_URL_KEY] = existing_url
    if (pin_src := dict(extra_pin_settings).get("CODE_MOWER_STANDALONE_SOURCE_DIR")) is not None:
        migrated_pin_vals["CODE_MOWER_STANDALONE_SOURCE_DIR"] = pin_src
    default_env_vals = _default_owner_surface_env_values(init_mod)
    default_crons = _default_owner_surface_crons(init_mod)
    starter_paths = {item[0] for item in init_mod.STARTER_DATA_FILES}
    skip_paths = {init_mod.ADOPTION_CONFIG_PATH, *([config_rel] if config_rel else [])}
    preserved = {*([] if cfg_sync is not None else [config_rel or init_mod.ADOPTION_CONFIG_PATH]), *(["standalone_pin"] if pin_preserved else [])}
    preserved_overrides: list[dict[str, str]] = []
    override_secrets: set[str] = set()
    override_vars: set[str] = set()
    planned_files, workflows, writes, chmods, counts = [], [], [], [], {"created": 0, "updated": 0, "removed": 0, "unchanged": 0, "preserved": 0}
    if cfg_sync is not None:
        cfg_rp, cfg_old, cfg_new, cfg_mode, _ = cfg_sync
        cfg_add, cfg_rem = _count_diff_lines(cfg_old, cfg_new)
        counts["updated"] += 1
        writes.append((cfg_rp, cfg_new, cfg_mode))
        planned_files.append({"path": cfg_rp, "status": "update", "added_lines": cfg_add, "removed_lines": cfg_rem})
    for rel_path in sorted(p for p in entries if p not in skip_paths):
        entry = entries[rel_path]
        target = _validate_managed_path(repo_root, rel_path)
        if _is_github_workflow_path(rel_path):
            alt_rel = (rel_path[:-4] + ".yaml") if rel_path.endswith(".yml") else (rel_path[:-5] + ".yml")
            if alt_rel not in entries:
                alt_target = _validate_managed_path(repo_root, alt_rel)
                if alt_target.exists():
                    raise UpgradeError(
                        f"managed workflow {rel_path} conflicts with existing {alt_rel}; rename or reconcile manually",
                        config_valid=True,
                    )
        existing = _read_utf8(target, rel_path) if target.is_file() else None
        upgrade_entry = {**entry, "package_copy_first": True} if entry.get("package_copy_from") else entry
        try:
            mat = init_mod._materialize_generated_file(upgrade_entry, rel_path, Path(rel_path), source_root=source_root)
        except (OSError, KeyError, ValueError) as exc:
            raise UpgradeError(f"failed to materialize managed file {rel_path}: {exc}", config_valid=True) from exc
        if mat.placeholder:
            if _is_github_workflow_path(rel_path):
                raise UpgradeError(
                    f"missing packaged workflow template for {rel_path}; cannot validate or upgrade workflow",
                    config_valid=True,
                )
            if existing is not None:
                counts["preserved"] += 1
                preserved.add(rel_path)
                planned_files.append({"path": rel_path, "status": "preserved", "added_lines": 0, "removed_lines": 0})
                continue
            raise UpgradeError(f"refusing to materialize placeholder content for {rel_path} (missing packaged template)", config_valid=True)
        rendered, target_mode = mat.text, (0o755 if entry.get("mode") == "0755" else 0o644)
        if rel_path == cm_migration.STANDALONE_PIN_RELATIVE_PATH:
            exported_keys = _parse_exported_pin_keys(existing) if existing is not None else set()
            rendered_keys: set[str] = set()
            if existing_url:
                rendered = re.sub(rf"(?m)^{STANDALONE_REPO_URL_KEY}=.*$", lambda _m: f'{STANDALONE_REPO_URL_KEY}="{existing_url}"', rendered)
                rendered_keys.add(STANDALONE_REPO_URL_KEY)
            if pin_ref:
                rendered = re.sub(rf"(?m)^{STANDALONE_REF_KEY}=.*$", lambda _m: f'{STANDALONE_REF_KEY}="{pin_ref}"', rendered)
                rendered_keys.add(STANDALONE_REF_KEY)
            for extra_k, extra_v in extra_pin_settings:
                if re.search(rf"(?m)^{re.escape(extra_k)}=", rendered):
                    rendered = re.sub(rf"(?m)^{re.escape(extra_k)}=.*$", lambda _m, k=extra_k, v=extra_v: f'{k}="{v}"', rendered)
                else:
                    if rendered and not rendered.endswith("\n"):
                        rendered += "\n"
                    rendered += f'{extra_k}="{extra_v}"\n'
                rendered_keys.add(extra_k)
            for exp_k in sorted(exported_keys):
                if rendered and not rendered.endswith("\n"):
                    rendered += "\n"
                rendered += f"export {exp_k}\n"
        if existing is not None and existing != rendered and _is_github_workflow_path(rel_path):
            raw_rendered = rendered
            base_secrets = set(GHA_SECRET_REF_RE.findall(raw_rendered))
            base_vars = set(GHA_VAR_REF_RE.findall(raw_rendered))
            head_overrides: list[dict[str, str]] = []
            head_exc: UpgradeError | None = None
            head_rendered = raw_rendered
            perm_ok = False
            app_ok = False
            try:
                head_rendered, perm_ok = _preserve_workflow_permissions(
                    existing,
                    head_rendered,
                    rel_path,
                    overrides=head_overrides,
                    allow_removed=replace_workflows,
                )
                if entry.get("source") not in {"thin-workflow-template", "thin-reusable-gate-caller"}:
                    head_rendered, app_ok = _preserve_github_app_token_step(
                        existing,
                        head_rendered,
                        rel_path,
                        overrides=head_overrides,
                    )
                pre_wf_env: Mapping[Any, str] | None = None
                if (ps_ent := pre_sync_entries.get(rel_path)) is not None:
                    with contextlib.suppress(OSError, KeyError, ValueError):
                        ps_mat = init_mod._materialize_generated_file({**ps_ent, "package_copy_first": True} if ps_ent.get("package_copy_from") else ps_ent, rel_path, Path(rel_path), source_root=source_root)
                        if not ps_mat.placeholder:
                            pre_wf_env = _extract_workflow_all_env_map(ps_mat.text)
                _validate_existing_workflow_against_target(
                    existing,
                    head_rendered,
                    rel_path=rel_path,
                    entry=entry,
                    source_root=source_root,
                    pkg_root=pkg_root,
                    replace_workflows=replace_workflows,
                    builders_explicit=builders_explicit,
                    default_env_vals=default_env_vals,
                    default_crons=default_crons,
                    migrated_pin_vals=migrated_pin_vals,
                    pin=pin,
                    pre_sync_env=pre_wf_env,
                )
            except UpgradeError as exc:
                head_exc = exc

            use_prior_recompute = False
            prior_match = None
            prior_perm_scopes: set[str] = set()
            prior_token_bindings: set[tuple[str, str]] = set()
            prior_app_scopes: set[str] = set()
            prior_base_top_perms: Any = None
            if head_exc is not None:
                prior_match = _match_prior_workflow_baseline(
                    existing,
                    rel_path=rel_path,
                    entry=pre_sync_entries.get(rel_path, entry),
                    init_mod=init_mod,
                    source_root=source_root,
                    pkg_root=pkg_root,
                    baselines=workflow_baselines,
                    replace_workflows=replace_workflows,
                    builders_explicit=builders_explicit,
                    default_env_vals=default_env_vals,
                    default_crons=default_crons,
                    migrated_pin_vals=migrated_pin_vals,
                    pin=pin,
                )
                if prior_match is None:
                    raise head_exc
                _, prior_ov, prior_base_top_perms = prior_match
                prior_perm_scopes, prior_token_bindings, prior_app_scopes = _override_scope_keys(prior_ov)
                use_prior_recompute = True
            elif head_overrides:
                prior_match = _match_prior_workflow_baseline(
                    existing,
                    rel_path=rel_path,
                    entry=pre_sync_entries.get(rel_path, entry),
                    init_mod=init_mod,
                    source_root=source_root,
                    pkg_root=pkg_root,
                    baselines=workflow_baselines,
                    replace_workflows=False,
                    builders_explicit=builders_explicit,
                    default_env_vals=default_env_vals,
                    default_crons=default_crons,
                    migrated_pin_vals=migrated_pin_vals,
                    pin=pin,
                )
                if prior_match is not None:
                    _, prior_ov, matched_base_top_perms = prior_match
                    prior_keys = _override_scope_keys(prior_ov)
                    head_keys = _override_scope_keys(head_overrides)
                    if prior_keys != head_keys or (matched_base_top_perms is not None and "top-level" in prior_keys[0]):
                        prior_perm_scopes, prior_token_bindings, prior_app_scopes = prior_keys
                        prior_base_top_perms = matched_base_top_perms
                        use_prior_recompute = True

            if use_prior_recompute:
                rendered = raw_rendered
                final_overrides: list[dict[str, str]] = []
                perm_ok = False
                app_ok = False
                # Even an unmodified v1.16 binding needs its destination checked.
                if prior_match is not None and prior_match[0] == "v1.16.0" and rel_path.replace("\\", "/") == AGENT_LABELER_PATH:
                    prior_token_bindings.add(("job:label", "GH_TOKEN"))
                if prior_perm_scopes:
                    rendered, perm_ok = _preserve_workflow_permissions(
                        existing,
                        rendered,
                        rel_path,
                        overrides=final_overrides,
                        allowed_scopes=prior_perm_scopes,
                        baseline_top_perms=prior_base_top_perms,
                    )
                if prior_token_bindings or prior_app_scopes:
                    rendered, app_ok = _preserve_github_app_token_step(
                        existing,
                        rendered,
                        rel_path,
                        overrides=final_overrides,
                        allowed_token_bindings=prior_token_bindings,
                        allowed_app_step_scopes=prior_app_scopes,
                    )
                preserved_overrides.extend(final_overrides)
            else:
                rendered = head_rendered
                preserved_overrides.extend(head_overrides)

            if perm_ok:
                preserved.add("workflow_permissions")
            if app_ok:
                preserved.add("github_app_token_step")
            override_secrets.update((set(GHA_SECRET_REF_RE.findall(rendered)) - base_secrets) - {"GITHUB_TOKEN"})
            override_vars.update(set(GHA_VAR_REF_RE.findall(rendered)) - base_vars)
        if _is_github_workflow_path(rel_path):
            workflows.append((rel_path, rendered))
        file_extra: dict[str, Any] = {}
        if existing is None:
            status, added, removed = "create", len(rendered.splitlines()), 0
            counts["created"] += 1
            writes.append((rel_path, rendered, target_mode))
        elif rel_path in starter_paths:
            status, added, removed = ("unchanged" if existing == rendered else "preserved"), 0, 0
            counts["unchanged" if status == "unchanged" else "preserved"] += 1
            if status == "preserved":
                preserved.add(rel_path)
        elif existing.replace("\r\n", "\n") != rendered and _is_wrapper_path(rel_path, entry) and not replace_wrappers:
            mac_rel = getattr(init_mod, "LANE_MAC_RUNNER_SCRIPT_PATH", "tools/lanes/run_mac_lane.sh")
            pre_mac_unmodified = False
            if rel_path == mac_rel and (ps_mac := pre_sync_entries.get(rel_path)) is not None:
                with contextlib.suppress(OSError, KeyError, ValueError):
                    ps_mat = init_mod._materialize_generated_file({**ps_mac, "package_copy_first": True} if ps_mac.get("package_copy_from") else ps_mac, rel_path, Path(rel_path), source_root=source_root)
                    pre_mac_unmodified = not ps_mat.placeholder and existing.replace("\r\n", "\n") == ps_mat.text
            if pre_mac_unmodified:
                cur_mode = stat.S_IMODE(target.stat().st_mode)
                added, removed = _count_diff_lines(existing, rendered)
                status = "update"
                counts["updated"] += 1
                writes.append((rel_path, rendered, _effective_update_mode(cur_mode, target_mode)))
            else:
                if rel_path == mac_rel:
                    _validate_preserved_mac_runner_script(existing, rendered, entry, rel_path)
                cur_mode = stat.S_IMODE(target.stat().st_mode)
                mode_drifted = (cur_mode & 0o777) != _effective_update_mode(cur_mode, target_mode)
                preserved.add(rel_path)
                counts["preserved"] += 1
                if mode_drifted:
                    status, added, removed = "chmod", 0, 0
                    counts["updated"] += 1
                    chmods.append((rel_path, target_mode))
                    file_extra = {"content_preserved": True}
                else:
                    status, added, removed = "preserved_custom", 0, 0
        elif existing.replace("\r\n", "\n") != rendered and _is_lane_doc_path(rel_path) and not replace_docs:
            reconciled_readme = False
            if rel_path == getattr(init_mod, "LANE_STANDING_README_PATH", "docs/lanes/README.md"):
                def _canonical_rows_for_lanes(lanes: tuple[str, ...]) -> dict[str, str]:
                    out_rows: dict[str, str] = {}
                    try:
                        ref_plan = init_mod.render_init_plan(
                            loaded_cfg,
                            profile_id=profile_id,
                            config_path=portable_config_path,
                            package_command="code-mower",
                            builders=lanes,
                            repo_root=repo_root,
                            source_kind="explicit_repository_config",
                        )
                    except cm_config.ConfigError:
                        return out_rows
                    readme_key = getattr(init_mod, "LANE_STANDING_README_PATH", "docs/lanes/README.md")
                    for gen_e in ref_plan.data.get("generated_files") or ():
                        if str(gen_e.get("path")) == readme_key:
                            for r_ln in str(gen_e.get("builder_lane_rows") or "").splitlines():
                                r_str = r_ln.strip()
                                if rm := LANE_README_ROW_RE.match(r_str):
                                    try:
                                        out_rows[init_mod._canonical_builder_lane(rm.group(2))] = r_str
                                    except cm_config.ConfigError:
                                        pass
                            break
                    return out_rows

                spliced_readme, reconciled_readme = _reconcile_lane_readme_table(
                    existing,
                    rendered,
                    builder_lanes,
                    init_mod,
                    rel_path,
                    canonical_rows_for_lanes=_canonical_rows_for_lanes,
                )
            if reconciled_readme:
                cur_mode = stat.S_IMODE(target.stat().st_mode)
                added, removed = _count_diff_lines(existing, spliced_readme)
                status = "update"
                counts["updated"] += 1
                if spliced_readme != rendered:
                    preserved.add(rel_path)
                writes.append((rel_path, spliced_readme, _effective_update_mode(cur_mode, target_mode)))
            else:
                status, added, removed = "preserved_custom", 0, 0
                counts["preserved"] += 1
                preserved.add(rel_path)
        else:
            cur_mode = stat.S_IMODE(target.stat().st_mode)
            mode_drifted = (cur_mode & 0o777) != _effective_update_mode(cur_mode, target_mode)
            if existing == rendered and not mode_drifted:
                status, added, removed = "unchanged", 0, 0
                counts["unchanged"] += 1
            else:
                added, removed = _count_diff_lines(existing, rendered)
                status = "update"
                counts["updated"] += 1
                writes.append((rel_path, rendered, _effective_update_mode(cur_mode, target_mode)))
        planned_files.append({"path": rel_path, "status": status, "added_lines": added, "removed_lines": removed, **file_extra})

    summary_files = {
        "labels.txt": ("\n".join(plan.data["labels"]) + "\n", 0o644),
        "required-secrets.txt": ("\n".join(plan.data["required_secrets"]) + "\n", 0o644),
        "required-variables.txt": ("\n".join(plan.data["required_variables"]) + "\n", 0o644),
        "smoke-tests.sh": (
            "#!/usr/bin/env bash\nset -euo pipefail\n\n" + "\n".join(plan.data["smoke_tests"]) + "\n",
            0o755,
        ),
    }
    for rel_path in sorted(summary_files):
        if rel_path in entries or rel_path in skip_paths:
            continue
        target = _validate_managed_path(repo_root, rel_path)
        if not target.is_file():
            continue
        rendered, target_mode = summary_files[rel_path]
        existing = _read_utf8(target, rel_path)
        if rel_path == "labels.txt":
            rendered, has_extra_summary = _merge_summary_lines(existing, plan.data["labels"])
            if has_extra_summary:
                preserved.add(rel_path)
        elif rel_path == "required-secrets.txt":
            rendered, has_extra_summary = _merge_summary_lines(
                existing,
                plan.data["required_secrets"],
                extra_items=sorted(override_secrets),
            )
            if has_extra_summary:
                preserved.add(rel_path)
        elif rel_path == "required-variables.txt":
            rendered, has_extra_summary = _merge_summary_lines(
                existing,
                plan.data["required_variables"],
                extra_items=sorted(override_vars),
            )
            if has_extra_summary:
                preserved.add(rel_path)
        cur_mode = stat.S_IMODE(target.stat().st_mode)
        mode_drifted = (cur_mode & 0o777) != _effective_update_mode(cur_mode, target_mode)
        file_extra = {}
        if rel_path == "smoke-tests.sh" and existing.replace("\r\n", "\n") != rendered and not replace_wrappers:
            preserved.add(rel_path)
            counts["preserved"] += 1
            if mode_drifted:
                status, added, removed = "chmod", 0, 0
                counts["updated"] += 1
                chmods.append((rel_path, target_mode))
                file_extra = {"content_preserved": True}
            else:
                status, added, removed = "preserved_custom", 0, 0
        elif existing == rendered and not mode_drifted:
            status, added, removed = "unchanged", 0, 0
            counts["unchanged"] += 1
        else:
            added, removed = _count_diff_lines(existing, rendered)
            status = "update"
            counts["updated"] += 1
            writes.append((rel_path, rendered, _effective_update_mode(cur_mode, target_mode)))
        planned_files.append({"path": rel_path, "status": status, "added_lines": added, "removed_lines": removed, **file_extra})

    removals, planned_removals, prune_warnings = _plan_retired_tool_pruning(
        repo_root,
        managed_workflows=workflows,
        pending_writes={rp: text for rp, text, _ in writes},
        pkg_root=pkg_root,
        source_root=source_root,
        init_mod=init_mod,
    )
    planned_files.extend(planned_removals)
    counts["removed"] = len(removals)
    planned_files.sort(key=lambda item: item["path"])
    preserved_overrides.sort(key=lambda item: (item["path"], item["kind"], item["scope"], item["field"]))

    lint_status = "skipped_by_flag"
    if not no_actionlint:
        try:
            from . import workflow_actionlint as wf_lint
        except ImportError:
            lint_status = "skipped_not_installed"
        else:
            try:
                wf_lint.run_actionlint_on_workflows([wf_lint.GeneratedWorkflow(path=p, text=t) for p, t in workflows])
                lint_status = "passed"
            except wf_lint.WorkflowLintUnavailable:
                lint_status = "skipped_not_installed"
            except wf_lint.WorkflowLintError as exc:
                raise UpgradeError(
                    _sanitize_lint_error_message(str(exc), workflows),
                    config_valid=True,
                    actionlint="failed",
                ) from exc
    if mode == "apply":
        applied_paths: list[str] = []
        def _chk_r(rp: str, sha: str) -> Path:
            t = _validate_managed_path(repo_root, rp)
            if t.is_symlink() or not t.is_file() or hashlib.sha256(t.read_bytes()).hexdigest() != sha:
                raise UpgradeError(f"refusing to delete {rp}: file changed or became non-regular after planning", config_valid=True, actionlint=lint_status)
            return t
        for rel_path, sha in removals:
            _chk_r(rel_path, sha)
        if cfg_sync is not None:
            cfg_t = _validate_managed_path(repo_root, cfg_sync[0])
            if cfg_t.is_symlink() or not cfg_t.is_file() or hashlib.sha256(cfg_t.read_bytes()).hexdigest() != cfg_sync[4]:
                raise UpgradeError(f"refusing to write {cfg_sync[0]}: file changed or became non-regular after planning", config_valid=True, actionlint=lint_status)
        try:
            for rel_path, text, file_mode in writes:
                _atomic_write(repo_root, rel_path, text, file_mode)
                applied_paths.append(rel_path)
            for rel_path, file_mode in chmods:
                _repair_mode(repo_root, rel_path, file_mode)
                applied_paths.append(rel_path)
            for rel_path, sha in removals:
                _chk_r(rel_path, sha).unlink()
                applied_paths.append(rel_path)
        except (UpgradeError, OSError) as exc:
            if applied_paths:
                raise UpgradeError(
                    f"{exc} (partial apply; already updated: {', '.join(applied_paths)})",
                    config_valid=True,
                    actionlint=lint_status,
                ) from exc
            if isinstance(exc, UpgradeError):
                raise
            raise UpgradeError(str(exc), config_valid=True, actionlint=lint_status) from exc
    obsolete_managed_workflows = _detect_obsolete_managed_workflows(
        repo_root,
        set(entries),
        source_root,
        Path(init_mod.__file__).resolve().parent,
        init_mod,
        loaded_cfg,
    )
    warnings = [*prune_warnings, *(_check_upgrade_bot_authors(repo_root, loaded_cfg) if check_bot_authors else [])]
    files_removed = sorted(rp for rp, _ in removals)
    has_changes = bool(counts["created"] or counts["updated"] or counts["removed"] or obsolete_managed_workflows)
    return {
        "schema": UPGRADE_REPORT_SCHEMA, "mode": mode, "status": "drift" if (mode == "check" and has_changes) else "ok",
        "repo_root": str(repo_root), "profile": profile_id, "pin_ref": pin_ref, "builders": list(builder_lanes),
        "preserved_customizations": sorted(preserved), "preserved_overrides": preserved_overrides,
        "obsolete_managed_workflows": obsolete_managed_workflows,
        "files_removed": files_removed,
        "warnings": warnings,
        "summary": counts, "files": planned_files,
        "validation": {"config_valid": True, "actionlint": lint_status},
    }, (EXIT_DRIFT if (mode == "check" and has_changes) else EXIT_OK)


def render_upgrade_text(report: Mapping[str, Any]) -> str:
    s, v = report["summary"], report["validation"]
    if report.get("to_zero_workflow"):
        mode_label = "to-zero-workflow, keep-local-cli-audits" if report.get("keep_local_cli_audits") else "to-zero-workflow"
        return "\n".join([
            f"Code Mower upgrade ({report['mode']}, {mode_label})  cloud_app via {report['config_source']}",
            f"Workflows {s['workflows_before']} -> {s['workflows_after']} ({s['removed']} removed, {s['retained']} retained)",
            *(f"  {item['status'].upper()} {item['path']}" for item in report["files"]),
            *(f"  WARNING {warning}" for warning in report["warnings"]),
        ]) + "\n"
    if report.get("to_thin_reusable"):
        written, removed, retained, warnings = [f for f in report["files"] if f["status"] in {"create", "update"}], [f for f in report["files"] if f["status"] == "remove"], [f for f in report["files"] if f["status"] in {"retained", "unchanged"}], (report.get("warnings") or [])
        next_line = "repository is already migrated to thin reusable callers; no changes needed." if not (written or removed) else ("review `git diff` and open a single repo-level PR with these thin reusable callers." if report["mode"] == "apply" else "rerun the same command with --apply to write thin callers and remove superseded files, then review `git diff` and open a single repo-level PR.")
        return "\n".join([f"Code Mower upgrade ({report['mode']}, to-thin-reusable)", f"Repo: {report['repo_root']} (profile: {report['profile']}, reusable_ref: {report['reusable_ref']}, local_cli: {'yes' if report.get('has_local_cli_lanes') else 'no'})", f"Validation: config={'valid' if v['config_valid'] else 'invalid'}, actionlint={v['actionlint']}", f"Summary: {s['written']} written ({s['created']} created, {s['updated']} updated), {s['removed']} removed, {s['retained']} retained, {s['unchanged']} unchanged; workflows {s['workflows_before']} -> {s['workflows_after']} (net_workflow_reduction={report['net_workflow_reduction']})", *([f"Files written ({len(written)}):", *(f"  {f['status'].upper()} {f['path']} (+{f['added_lines']}/-{f['removed_lines']})" for f in written)] if written else []), *([f"Files removed ({len(removed)}):", *(f"  REMOVE {f['path']} ({f.get('reason', 'superseded')})" for f in removed)] if removed else []), *([f"Files retained ({len(retained)}):", *(f"  RETAIN {f['path']} ({f.get('reason', 'retained')})" for f in retained)] if retained else []), *([f"Warnings ({len(warnings)}):", *(f"  WARNING {w}" for w in warnings)] if warnings else []), f"Next: {next_line}"]) + "\n"
    is_pin_only = bool(report.get("pin_only"))
    changed = [f for f in report["files"] if f["status"] in {"create", "update", "chmod", "remove"}]
    preserved_files = [f for f in report["files"] if f["status"] == "preserved" and f.get("reason")]
    custom_wrappers = [f for f in report["files"] if f["status"] == "preserved_custom"]
    skipped_files = [f for f in report["files"] if f["status"] == "skipped"]
    warnings = report.get("warnings") or []
    manual_review = report.get("manual_review") or []
    overrides = report.get("preserved_overrides") or []
    obsolete = report.get("obsolete_managed_workflows") or []
    next_map = {
        "apply": "review `git diff` and open a single repo-level PR with these upgraded files.",
        "dry-run": "rerun the same command without --dry-run to apply, then review `git diff` and open a single repo-level PR.",
        "check": "rerun the same command without --check to apply, then review `git diff` and open a single repo-level PR.",
    }
    if changed:
        next_line = next_map[report["mode"]]
    elif obsolete:
        next_line = "review and remove obsolete managed workflow(s) manually, then rerun --check."
    elif is_pin_only and manual_review:
        next_line = "managed pin-only files are up to date; review advisory workflow hint(s) above manually if needed."
    else:
        next_line = "repository is already up to date; no changes needed."
    repo_scope = "mode: pin-only" if is_pin_only else f"profile: {report['profile']}"
    config_state = "not-required" if is_pin_only else ("valid" if v["config_valid"] else "invalid")
    summary_line = f"Summary: {s['created']} created, {s['updated']} updated, {s['unchanged']} unchanged, {s['preserved']} preserved"
    if s.get("removed"):
        summary_line += f", {s['removed']} removed"
    if "skipped" in s:
        summary_line += f", {s['skipped']} skipped"
    return "\n".join([
        f"Code Mower upgrade ({report['mode']}{', pin-only' if is_pin_only else ''})",
        f"Repo: {report['repo_root']} ({repo_scope})",
        f"Builders: {', '.join(report['builders']) or 'none'}", f"Pin ref: {report['pin_ref'] or 'none'}",
        f"Preserved: {', '.join(report['preserved_customizations']) or 'none'}",
        f"Validation: config={config_state}, actionlint={v['actionlint']}",
        *([f"Note: {report['scope_note']}"] if report.get("scope_note") else []),
        summary_line,
        *(f"  {f['status'].upper()} {f['path']} (+{f['added_lines']}/-{f['removed_lines']})" for f in changed),
        *(f"  PRESERVED {f['path']} ({f['reason']})" for f in preserved_files),
        *(f"  SKIPPED {f['path']} ({f.get('reason', 'skipped')})" for f in skipped_files),
        *(f"  PRESERVED_CUSTOM {f['path']} (local edits kept; pass {'--replace-docs' if _is_lane_doc_path(f['path']) else '--replace-wrappers'} to overwrite)" for f in custom_wrappers),
        *([f"Warnings ({len(warnings)}):", *(f"  WARNING {w}" for w in warnings)] if warnings else []),
        *([f"Advisory manual review hints ({len(manual_review)}):", *(f"  ADVISORY {m['path']}:{m['line']}: found {m['found_version']}" + (f" (target {m['target_version']})" if m.get("target_version") else "") + f"; {m['reason']}" for m in manual_review)] if manual_review else []),
        *(
            [
                f"Preserved overrides ({len(overrides)}):",
                *(
                    f"  OVERRIDE {o['path']} [{o['scope']} {o['field']}]: kept {o['preserved']} (displaced template: {o['displaced']})"
                    for o in overrides
                ),
            ]
            if overrides
            else []
        ),
        *(
            [
                "Obsolete managed workflows (review/remove manually):",
                *(f"  OBSOLETE {p}" for p in obsolete),
            ]
            if obsolete
            else []
        ),
        f"Next: {next_line}",
    ]) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="code-mower upgrade", description="Upgrade managed Code Mower workflows while preserving custom repo config.")
    for flag, default, h in (("--repo", None, "Target repo root"), ("--config", None, "Path to code-mower.yml"), ("--profile", None, "Config profile to render"), ("--pin", None, "Standalone version tag or commit SHA"), ("--reusable-ref", None, "Pinned 40-hex SHA or SemVer tag vX.Y.Z for reusable callers (with --to-thin-reusable)"), ("--builders", None, "Comma-separated builder lanes")):
        p.add_argument(flag, default=default, help=h)
    mg = p.add_mutually_exclusive_group()
    mg.add_argument("--dry-run", action="store_true", help="Preview changes without modifying disk")
    mg.add_argument("--check", action="store_true", help="Exit 1 on drift without modifying disk")
    p.add_argument("--to-zero-workflow", action="store_true", help="Preview obsolete cloud_app workflow removals, or delete them with --apply")
    p.add_argument("--keep-local-cli-audits", action="store_true", help="With --to-zero-workflow, retain self-hosted local_cli audit workflows (local-cli-audit.yml, local-audit-request.yml, local-audit-publication.yml)")
    mg.add_argument("--apply", action="store_true", help="Apply planned changes to disk (required to write/delete with --to-thin-reusable)")
    p.add_argument("--to-thin-reusable", action="store_true", help="Migrate copied workflows to 2 thin reusable callers (code-mower-gate.yml + code-mower-pr-ops.yml) and prune superseded label-bus workflows and unused tools/*.py mirrors; defaults to dry-run preview until --apply is passed.")
    p.add_argument("--pin-only", action="store_true", help="Update only tools/code_mower_standalone_pin.env (when present) and .code-mower/AGENT_RULES.md without requiring code-mower.yml. Custom workflows are never modified; any manual_review entries are advisory best-effort hints and do not affect --check exit status.")
    p.add_argument("--force", action="store_true", help="Overwrite locally customized .code-mower/AGENT_RULES.md during --pin-only upgrades")
    p.add_argument("--json", action="store_true", help="Emit JSON report")
    p.add_argument("--no-actionlint", action="store_true", help="Skip actionlint validation")
    p.add_argument("--replace-wrappers", action="store_true", help="Overwrite customized tools/ wrapper scripts")
    p.add_argument("--replace-docs", action="store_true", help="Overwrite customized docs/lanes/*.md standing instructions")
    p.add_argument("--replace-workflows", action="store_true", help="Overwrite managed workflows with custom or modified run: step bodies")
    p.add_argument("--sync-builder-identity", action="store_true", help="Safely add missing antigravity entries to code-mower.yml builder_identity")
    for fl, kw in (("--fleet", {"action": "store_true", "help": "Run Day-2 fleet upgrade (dry-run until --apply)"}), ("--version", {"default": None, "help": "Target PyPI version X.Y.Z (with --fleet)"}), ("--local-cli", {"action": argparse.BooleanOptionalAction, "default": None, "help": "Upgrade local code-mower CLI install (with --fleet; default enabled)"}), ("--railway-service", {"default": None, "help": "Railway service name to redeploy (with --fleet)"}), ("--railway-env", {"default": None, "help": "Railway environment name for redeploy (with --fleet)"}), ("--railway-commit", {"default": None, "help": "40-char hex git commit SHA for railway redeploy --commit (with --fleet)"}), ("--control-plane-url", {"default": None, "help": "Cloud Gate base URL to poll /readyz until healthy (with --fleet)"}), ("--worker-host", {"action": "append", "default": None, "help": "Worker host to self-update and smoke-test; repeatable (with --fleet)"}), ("--skip-doctor", {"action": "store_true", "help": "Skip final `code-mower doctor --fleet --json` check (with --fleet)"}), ("--skip-version-check", {"action": "store_true", "help": "Allow legacy Cloud Gate /readyz without a version field when --version is set (with --fleet)"}), ("--timeout", {"type": float, "default": None, "help": "Per-step / readyz timeout in seconds (with --fleet)"})):
        p.add_argument(fl, **kw)
    args = p.parse_args(argv)
    fleet_flags_used = (args.local_cli is not None) or any(v is not None and v is not False for v in (args.version, args.railway_service, args.railway_env, args.railway_commit, args.control_plane_url, args.worker_host, args.skip_doctor, args.skip_version_check, args.timeout))
    if args.fleet:
        from . import fleet_upgrade as cm_fleet_upgrade
        if any((args.repo is not None, args.check, args.to_thin_reusable, args.to_zero_workflow, args.pin_only, args.config, args.profile, args.pin, args.builders, args.reusable_ref, args.force, args.no_actionlint, args.replace_wrappers, args.replace_docs, args.replace_workflows, args.sync_builder_identity, args.keep_local_cli_audits)):
            msg = "--fleet cannot be combined with repository workflow upgrade options"
            print(json.dumps({"schema_version": cm_fleet_upgrade.SCHEMA_VERSION, "status": "error", "ok": False, "error": msg}, indent=2, sort_keys=True) if args.json else f"error: {msg}", file=sys.stdout if args.json else sys.stderr)
            return EXIT_ERROR
        try:
            report = cm_fleet_upgrade.run_fleet_upgrade(version=args.version, local_cli=(True if args.local_cli is None else bool(args.local_cli)), railway_service=args.railway_service, railway_env=args.railway_env, railway_commit=args.railway_commit, control_plane_url=args.control_plane_url, worker_hosts=args.worker_host, skip_doctor=bool(args.skip_doctor), skip_version_check=bool(args.skip_version_check), apply=bool(args.apply), timeout=args.timeout)
        except cm_fleet_upgrade.FleetUpgradeError as exc:
            print(json.dumps({"schema_version": cm_fleet_upgrade.SCHEMA_VERSION, "status": "error", "ok": False, "error": str(exc)}, indent=2, sort_keys=True) if args.json else f"error: {exc}", file=sys.stdout if args.json else sys.stderr)
            return EXIT_ERROR
        print(json.dumps(report, indent=2, sort_keys=True) if args.json else cm_fleet_upgrade.render_fleet_upgrade_text(report), end="\n" if args.json else "")
        return EXIT_OK if report["ok"] else EXIT_DRIFT
    if fleet_flags_used:
        msg = "fleet upgrade options (--version, --local-cli/--no-local-cli, --railway-service, --railway-env, --railway-commit, --control-plane-url, --worker-host, --skip-doctor, --skip-version-check, --timeout) require --fleet"
        print(json.dumps({"schema": UPGRADE_REPORT_SCHEMA, "mode": "error", "status": "error", "error": msg}, indent=2, sort_keys=True) if args.json else f"error: {msg}", file=sys.stdout if args.json else sys.stderr)
        return EXIT_ERROR
    mode = "check" if args.check else ("apply" if args.apply else ("dry-run" if (args.dry_run or args.to_thin_reusable or args.to_zero_workflow) else "apply"))
    try:
        report, code = run_upgrade(repo=(args.repo or "."), config=args.config, profile=args.profile, pin=args.pin, builders=args.builders, dry_run=args.dry_run, check=args.check, apply=args.apply, no_actionlint=args.no_actionlint, replace_wrappers=args.replace_wrappers, replace_docs=args.replace_docs, replace_workflows=args.replace_workflows, pin_only=args.pin_only, force=args.force, to_thin_reusable=args.to_thin_reusable, reusable_ref=args.reusable_ref, to_zero_workflow=args.to_zero_workflow, keep_local_cli_audits=args.keep_local_cli_audits, sync_builder_identity=args.sync_builder_identity)
    except (UpgradeError, OSError) as exc:
        cfg_ok, lint_st = (exc.config_valid, exc.actionlint) if isinstance(exc, UpgradeError) else (False, "skipped")
        if args.json:
            print(json.dumps({"schema": UPGRADE_REPORT_SCHEMA, "mode": mode, "status": "error", "error": str(exc), "validation": {"config_valid": cfg_ok, "actionlint": lint_st}}, indent=2, sort_keys=True))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else render_upgrade_text(report), end="\n" if args.json else "")
    return code


if __name__ == "__main__":
    raise SystemExit(main())

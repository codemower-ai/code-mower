"""Per-repository inspection, file/pagination, policy spec, and pin helpers for `doctor --fleet`."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib import parse as url_parse
import base64
import re
import yaml

from . import config as cm_config, onboarding_v2, policy_spec
from .doctor_checks.github_branch import DEFAULT_GATE_STATUS_CONTEXT, GITHUB_ACTIONS_APP_ID
from .doctor_checks.models import STATUS_FAIL, STATUS_PASS, STATUS_SKIP, STATUS_WARN, DoctorCheck
from .fleet_health_checks import MAX_API_PAGES, GhApiFn
from .fleet_legacy_scan import _is_legacy_cm_workflow_name, _workflow_has_cm_invocation
from .fleet_thin_upgrade import (
    MAX_WORKFLOW_FILES,
    STANDALONE_PIN_PATH,
    _REQ_RUNTIME_REUSABLES,
    _SHA40_RE,
    _STANDALONE_OVR_KEYS,
    _UPSTREAM_URLS,
    _safe_ref,
    _verify_regular_git_path,
)
from .fleet_web_metadata import _norm_ver as _norm_ver, _vers_equal as _vers_equal, check_web_metadata

PruneBranchFn = Callable[[str, str, str, float, str], str | None]
MAX_FILE_BYTES = 512 * 1024
CREDENTIAL_SECRET_NAMES = ("CODE_MOWER_APP_ID", "CODE_MOWER_APP_PRIVATE_KEY", "DISPATCH_TOKEN")
LABELER_WORKFLOW_NAMES = frozenset({"code-mower-agent-pr-labeler.yml", "code-mower-agent-pr-labeler.yaml"})
CREDENTIAL_WORKFLOW_NAMES = LABELER_WORKFLOW_NAMES | frozenset({"code-mower.yml", "code-mower.yaml", "code-mower-gate.yml", "code-mower-gate.yaml", "code-mower-pr-ops.yml", "code-mower-pr-ops.yaml", "code-mower-gate-health.yml", "code-mower-gate-health.yaml", "local-audit-request.yml", "local-audit-request.yaml", "local-cli-audit.yml", "local-cli-audit.yaml"})
_LABELER_APP_ID_RE = re.compile(r"\$\{\{[^}]*\bsecrets\.CODE_MOWER_APP_ID\b[^}]*\}\}", re.IGNORECASE | re.DOTALL)
_LABELER_APP_KEY_RE = re.compile(r"\$\{\{[^}]*\bsecrets\.CODE_MOWER_APP_PRIVATE_KEY\b[^}]*\}\}", re.IGNORECASE | re.DOTALL)
MAX_COMPARE_CHECKS = 20
CONSISTENT_REPO_VARS, RETIRED_REPO_VARS = ("CODE_MOWER_DECISION_AUTHORITIES", "CODE_MOWER_OWNER_LOGIN"), ("CODE_MOWER_CANDIDATE_RUN_ID",)
MAX_BRANCH_PR_LOOKUPS, CLOSED_PR_LOOKUP_PER_PAGE = MAX_COMPARE_CHECKS, 10
_WORKFLOW_USES_RE = re.compile(r"""(?m)(?:^\s*(?:-\s+)?|[{,]\s*)['"]?uses['"]?\s*:\s*(?P<q>['"]?)(?i:codemower-ai/code-mower)/\.github/workflows/[A-Za-z0-9._-]+\.ya?ml@(?P<ref>[^\s'"#,}]+)(?P=q)[ \t]*(?:#[ \t]*(?P<comment>\S+)(?:[ \t].*)?)?""")
_RUNTIME_REF_RE = re.compile(r"""(?m)(?:^\s*|[{,]\s*)['"]?runtime_ref['"]?\s*:\s*(?P<q>['"]?)(?P<ref>[^\s'"#,}]+)(?P=q)[ \t]*(?:#[ \t]*(?P<comment>\S+)(?:[ \t].*)?)?""")
_STANDALONE_REF_RE = re.compile(r"""(?m)^\s*(?:export[ \t]+)?CODE_MOWER_STANDALONE_REF\s*[:=]\s*(?P<q>['"]?)(?P<ref>[^\s'"#]+)(?P=q)[ \t]*(?:#.*)?$""")
_STANDALONE_URL_RE = re.compile(r"""(?m)^\s*(?:export[ \t]+)?CODE_MOWER_STANDALONE_REPO_URL\s*[:=]\s*(?P<q>['"]?)(?P<url>[^\s'"#]+)(?P=q)[ \t]*(?:#.*)?$""")
_STANDALONE_OVR_RE = re.compile(r"""(?m)^\s*(?:export[ \t]+)?CODE_MOWER_STANDALONE_(?:COMMAND|PATH|SOURCE_DIR)\s*=\s*(?:'[^'\r\n]*\S[^'\r\n]*'|"[^"\r\n]*\S[^"\r\n]*"|[^\s'"#]+)[ \t]*(?:#.*)?$""")
_PYPROJECT_NAME_RE, _PYPROJECT_VER_RE = re.compile(r"""(?m)^\s*name\s*=\s*["']code-mower["']"""), re.compile(r"""(?m)^\s*version\s*=\s*["']([^"']+)["']""")

_POLICY_YAML_ERR_MAP = (
    ("anchors and aliases", "YAML anchors/aliases are not allowed"),
    ("explicit yaml tag", "explicit YAML tags are not allowed"),
    ("duplicate yaml key", "duplicate YAML mapping key"),
    ("mapping key must be a scalar", "YAML mapping keys must be strings"),
    ("exceeds maximum allowed size", "exceeds maximum allowed size"),
)
_POLICY_SCHEMA_ERR_MAP = (
    ("exceeds maximum allowed size", "exceeds maximum allowed size"), ("top-level document must be a mapping", "top-level document must be a mapping"),
    ("unknown policy spec key", "unknown policy spec key(s)"), ("unknown blocking key", "unknown blocking key(s)"),
    ("unknown budgets key", "unknown budgets key(s)"), ("unknown auto_approve key", "unknown auto_approve key(s)"),
    ("version must be", f"version must be {policy_spec.POLICY_SPEC_VERSION}"), ("blocking.severities", "invalid blocking.severities"),
    ("blocking.p2_round_limit", "invalid blocking.p2_round_limit"), ("blocking must be", "blocking must be a mapping"),
    ("lanes", "invalid lanes configuration"), ("gate_publisher", "invalid gate_publisher (expected cloud_app or github_actions)"),
    ("auto_approve", "invalid auto_approve configuration"), ("protected_paths", "invalid protected_paths"),
    ("budgets.max_diff_bytes", "invalid budgets.max_diff_bytes"), ("budgets.max_pr_lines", "invalid budgets.max_pr_lines"),
    ("budgets.max_budget_usd", "invalid budgets.max_budget_usd"), ("budgets", "invalid budgets configuration"),
    ("preset", "invalid preset (expected solo, team, or regulated)"),
)
_ZERO_WORKFLOW_AUTO_REMOVABLE = frozenset({*onboarding_v2.ZERO_WORKFLOW_OBSOLETE_WORKFLOWS, "code-mower.yml"})


def _gh_paginated(gh_api: GhApiFn, endpoint: str, *, timeout: float, item_key: str | None = None, max_pages: int = MAX_API_PAGES, empty_first_page_statuses: tuple[int, ...] = ()) -> tuple[list[Any] | None, bool, str | None]:
    items, sep = [], ("&" if "?" in endpoint else "?")
    for page in range(1, max_pages + 1):
        payload, status, err = gh_api(f"{endpoint}{sep}per_page=100&page={page}", timeout=timeout)
        if page == 1 and any(status == code or (status is None and err == f"HTTP {code}") for code in empty_first_page_statuses):
            return [], False, None
        batch = payload.get(item_key) if (err is None and item_key and isinstance(payload, Mapping)) else payload
        if err is not None or not isinstance(batch, list):
            return None, False, err or "unexpected API payload shape"
        items.extend(batch)
        if len(batch) < 100:
            return items, False, None
    return items, True, None


def _fetch_file_with_sha(gh_api: GhApiFn, repo: str, path: str, *, timeout: float, ref: str | None = None, strict_utf8: bool = False) -> tuple[str | None, str | None, int | None, str | None]:
    q = f"?ref={url_parse.quote(ref, safe='')}" if ref else ""
    payload, status, err = gh_api(f"repos/{repo}/contents/{url_parse.quote(path, safe='/')}{q}", timeout=timeout)
    if err is not None or isinstance(payload, str):
        return (payload[:MAX_FILE_BYTES], None, 200, None) if err is None else (None, None, status, err)
    if not isinstance(payload, Mapping):
        return None, None, status, "missing or invalid file content"
    if ((ftype := payload.get("type")) is not None and ftype != "file") or payload.get("target") is not None:
        return None, None, status, f"non-regular file type: {ftype or 'symlink'}"
    if not isinstance(raw := payload.get("content"), str):
        return None, None, status, "missing or invalid file content"
    blob_sha = raw_sha.lower() if isinstance(raw_sha := payload.get("sha"), str) and _SHA40_RE.fullmatch(raw_sha) else None
    if payload.get("encoding") != "base64":
        return raw[:MAX_FILE_BYTES], blob_sha, 200, None
    with suppress(ValueError, UnicodeEncodeError):
        decoded = base64.b64decode(raw.encode("ascii"), validate=False)
        if len(decoded) > MAX_FILE_BYTES:
            return None, blob_sha, status, "file exceeds size limit"
        if strict_utf8:
            try:
                return decoded.decode("utf-8"), blob_sha, 200, None
            except UnicodeDecodeError:
                return None, blob_sha, status, "invalid UTF-8 content"
        return decoded.decode("utf-8", errors="replace"), blob_sha, 200, None
    return None, blob_sha, status, "invalid base64 content"


def _fetch_file(gh_api: GhApiFn, repo: str, path: str, *, timeout: float) -> tuple[str | None, int | None, str | None]:
    text, _, status, err = _fetch_file_with_sha(gh_api, repo, path, timeout=timeout)
    return text, status, err


def _sanitize_policy_error(exc: BaseException) -> str:
    msg = " ".join(str(exc).split())
    low = msg.lower()
    if isinstance(exc, yaml.YAMLError) or msg.startswith(f"{policy_spec.POLICY_SPEC_PATH}:"):
        return next((safe for needle, safe in _POLICY_YAML_ERR_MAP if needle in low), "YAML parse error")
    return next((safe for needle, safe in _POLICY_SCHEMA_ERR_MAP if needle in low), "schema validation failed")


def _fetch_policy_spec(gh_api: GhApiFn, repo: str, *, timeout: float, default_branch: str | None = None, ref: str | None = None, base_tree: str | None = None, tree_cache: dict[str, Mapping[str, Mapping[str, Any]]] | None = None) -> tuple[policy_spec.PolicySpec | None, str | None, bool, str | None]:
    pol_text, _, pol_st, pol_err = _fetch_file_with_sha(gh_api, repo, policy_spec.POLICY_SPEC_PATH, timeout=timeout, ref=ref, strict_utf8=True)
    if pol_err is not None:
        return (None, None, False, ref) if pol_st == 404 else (None, pol_err, False, ref)
    verified_ref, eff_tree = ref, base_tree
    if eff_tree is None and default_branch:
        ref_obj, _, ref_err = gh_api(f"repos/{repo}/git/ref/heads/{url_parse.quote(default_branch, safe='/')}", timeout=timeout)
        head_sha = str((ref_obj.get("object") or {}).get("sha") or "") if (ref_err is None and isinstance(ref_obj, Mapping) and isinstance(ref_obj.get("object"), Mapping)) else ""
        if ref_err is not None or not _SHA40_RE.fullmatch(head_sha):
            return None, f"cannot verify {policy_spec.POLICY_SPEC_PATH} git tree ({ref_err or 'invalid head ref'})", False, None
        bc_obj, _, bc_err = gh_api(f"repos/{repo}/git/commits/{head_sha}", timeout=timeout)
        eff_tree = str((bc_obj.get("tree") or {}).get("sha") or "") if (bc_err is None and isinstance(bc_obj, Mapping) and isinstance(bc_obj.get("tree"), Mapping)) else ""
        if bc_err is not None or not _SHA40_RE.fullmatch(eff_tree):
            return None, f"cannot verify {policy_spec.POLICY_SPEC_PATH} git tree ({bc_err or 'invalid commit payload'})", False, head_sha
        verified_ref = head_sha
    if eff_tree is not None:
        pol_mode, pol_tree_err = _verify_regular_git_path(gh_api, repo, eff_tree, policy_spec.POLICY_SPEC_PATH, tree_cache=(tree_cache if tree_cache is not None else {}), timeout=timeout)
        if pol_tree_err is not None or pol_mode is None:
            return None, pol_tree_err or "non-regular file", False, verified_ref
        if verified_ref != ref:
            pol_text, _, _, pol_err = _fetch_file_with_sha(gh_api, repo, policy_spec.POLICY_SPEC_PATH, timeout=timeout, ref=verified_ref, strict_utf8=True)
            if pol_err is not None:
                return None, pol_err, False, verified_ref
    if pol_text is None:
        return None, "missing or invalid file content", False, verified_ref
    try:
        return policy_spec.load_policy_spec_text(pol_text), None, False, verified_ref
    except (policy_spec.PolicySpecError, cm_config.ConfigError, ValueError) as exc:
        return None, _sanitize_policy_error(exc), True, verified_ref


def _check_legacy_config_conflict(gh_api: GhApiFn, repo: str, *, timeout: float, ref: str | None = None) -> str | None:
    _, _, leg_st, leg_err = _fetch_file_with_sha(gh_api, repo, cm_config.LEGACY_CONFIG_REL_PATH, timeout=timeout, ref=ref)
    if leg_err is None or (isinstance(leg_err, str) and leg_err.startswith("non-regular file type:")):
        return f"ambiguous repo configuration: both {policy_spec.POLICY_SPEC_PATH} and {cm_config.LEGACY_CONFIG_REL_PATH} exist"
    if leg_st != 404:
        return f"cannot verify {cm_config.LEGACY_CONFIG_REL_PATH} absence: {leg_err}"
    return None


def _has_legacy_cm_workflows_at_ref(gh_api: GhApiFn, repo: str, base_sha: str, *, timeout: float) -> tuple[bool, str | None]:
    wf_entries, wf_st, wf_err = gh_api(f"repos/{repo}/contents/.github/workflows?ref={url_parse.quote(base_sha, safe='')}", timeout=timeout)
    if wf_err is not None:
        return (False, None) if wf_st == 404 else (False, f"cannot inspect .github/workflows: {wf_err}")
    if not isinstance(wf_entries, list):
        return False, "cannot inspect .github/workflows: invalid response"
    if any(isinstance(e, Mapping) and e.get("type") != "file" and isinstance(e.get("path"), str) and e["path"].lower().endswith((".yml", ".yaml")) for e in wf_entries):
        return False, "non-regular workflow entry in .github/workflows"
    wfs = [str(e["path"]) for e in wf_entries if isinstance(e, Mapping) and e.get("type") == "file" and isinstance(e.get("path"), str) and e["path"].lower().endswith((".yml", ".yaml"))]
    if len(wfs) > MAX_WORKFLOW_FILES:
        return False, f"workflow count ({len(wfs)}) exceeds scan limit"
    for wf_p in wfs:
        if _is_legacy_cm_workflow_name(wf_p):
            return True, None
        wf_t, _, _, err = _fetch_file_with_sha(gh_api, repo, wf_p, timeout=timeout, ref=base_sha, strict_utf8=True)
        if err is not None or wf_t is None:
            return False, f"unreadable {wf_p}: {err or 'empty'}"
        try:
            doc = yaml.load(wf_t, Loader=yaml.BaseLoader)
        except (yaml.YAMLError, ValueError, TypeError, RecursionError):
            return False, f"invalid YAML in {wf_p}"
        if _workflow_has_cm_invocation(doc):
            return True, None
    return False, None


def _sanitize_wf_path(path: str) -> str:
    cleaned = "".join(ch for ch in path if ch.isprintable() and ch not in "\r\n\t")
    return cleaned or "<redacted>"


def _is_zero_workflow_auto_removable(path: str) -> bool:
    name = Path(path).name.lower()
    if not name.endswith((".yml", ".yaml")):
        return False
    canonical = f"{name[:-5] if name.endswith('.yaml') else name[:-4]}.yml"
    return canonical in _ZERO_WORKFLOW_AUTO_REMOVABLE


def _evaluate_pins(repo: str, pins: Sequence[Mapping[str, str | None]], read_errors: Mapping[str, str], target_ver: str, target_sha: str | None, *, zero_workflow_policy: policy_spec.PolicySpec | None = None, policy_invalid_error: str | None = None, policy_spec_obj: policy_spec.PolicySpec | None = None, legacy_workflows: Sequence[str] = ()) -> DoctorCheck:
    cname, safe_ref = f"fleet.repo.{repo}.version_pin", (lambda r: r if (_SHA40_RE.fullmatch(r) or _norm_ver(r) is not None) else "<redacted>")
    safe_pins = [{"source": str(p.get("source") or ""), "ref": safe_ref(str(p.get("ref") or "")), "comment": _norm_ver(p.get("comment")), "kind": str(p.get("kind") or "version")} for p in pins]
    if policy_invalid_error is not None and not read_errors:
        return DoctorCheck(
            cname, STATUS_FAIL, f"invalid {policy_spec.POLICY_SPEC_PATH}: {policy_invalid_error}",
            detail={"repo": repo, "mode": "policy_v2_invalid", "policy_path": policy_spec.POLICY_SPEC_PATH, "policy_error": policy_invalid_error, "read_errors": {policy_spec.POLICY_SPEC_PATH: policy_invalid_error}, "pins": safe_pins},
            remediation=f"Fix `{policy_spec.POLICY_SPEC_PATH}` or regenerate it with `code-mower init --zero-workflow`.",
        )
    all_errors = dict(read_errors)
    if policy_invalid_error is not None:
        all_errors.setdefault(policy_spec.POLICY_SPEC_PATH, f"invalid policy spec: {policy_invalid_error}")
    if all_errors:
        return DoctorCheck(cname, STATUS_FAIL, f"unreadable pin file(s): {', '.join(f'{k} ({v})' for k, v in all_errors.items())}", detail={"repo": repo, "read_errors": all_errors, "pins": safe_pins})
    if zero_workflow_policy is not None and not pins:
        return DoctorCheck(
            cname, STATUS_PASS,
            f"managed via {policy_spec.POLICY_SPEC_PATH} (Cloud Gate + worker, preset={zero_workflow_policy.preset}; zero workflow/pin files required)",
            detail={"repo": repo, "mode": "cloud_zero_workflow", "policy_path": policy_spec.POLICY_SPEC_PATH, "policy_preset": zero_workflow_policy.preset, "gate_publisher": zero_workflow_policy.gate_publisher, "lanes": list(zero_workflow_policy.lanes), "pins": []},
        )
    if not pins:
        raw_legacy = sorted({w for w in legacy_workflows if isinstance(w, str) and w})
        if policy_spec_obj is not None and policy_spec_obj.gate_publisher == "cloud_app" and raw_legacy:
            clean_legacy = sorted({_sanitize_wf_path(w) for w in raw_legacy})
            preview = ", ".join(Path(w).name or "<redacted>" for w in clean_legacy[:4]) + (f" (+{len(clean_legacy) - 4} more)" if len(clean_legacy) > 4 else "")
            auto_count = sum(_is_zero_workflow_auto_removable(w) for w in raw_legacy)
            if auto_count == len(raw_legacy):
                rem = "Retire managed legacy workflow(s) with `code-mower upgrade --to-zero-workflow --apply` (or remove/pin them if customized or intentionally kept)."
            elif auto_count > 0:
                rem = "Run `code-mower upgrade --to-zero-workflow --apply` for obsolete managed workflows and remove or pin the remaining legacy/custom workflow(s) manually."
            else:
                rem = "Remove the remaining legacy/custom Code Mower workflow(s) manually (or pin them if intentionally kept)."
            return DoctorCheck(
                cname, STATUS_WARN,
                f"managed via {policy_spec.POLICY_SPEC_PATH} (Cloud Gate), but unretired legacy workflow(s) remain: {preview}",
                detail={"repo": repo, "mode": "cloud_hybrid_legacy_workflows", "policy_path": policy_spec.POLICY_SPEC_PATH, "policy_preset": policy_spec_obj.preset, "gate_publisher": policy_spec_obj.gate_publisher, "legacy_workflows": clean_legacy, "pins": []},
                remediation=rem,
            )
        if policy_spec_obj is not None and policy_spec_obj.gate_publisher != "cloud_app":
            return DoctorCheck(
                cname, STATUS_WARN,
                f"managed via {policy_spec.POLICY_SPEC_PATH} (gate_publisher={policy_spec_obj.gate_publisher}), but no Code Mower workflow or standalone pin found",
                detail={"repo": repo, "mode": "policy_v2_unpinned", "policy_path": policy_spec.POLICY_SPEC_PATH, "policy_preset": policy_spec_obj.preset, "gate_publisher": policy_spec_obj.gate_publisher, "pins": []},
            )
        return DoctorCheck(cname, STATUS_WARN, "no Code Mower workflow or standalone pin found", detail={"repo": repo, "pins": []})
    mismatches, unverified, shas_seen = [], [], set()
    for pin in pins:
        ref, src, comment, kind = str(pin.get("ref") or ""), str(pin.get("source") or ""), _norm_ver(pin.get("comment")), str(pin.get("kind") or "version")
        if _SHA40_RE.fullmatch(ref):
            shas_seen.add(ref.lower())
            if target_sha and ref.lower() != target_sha.lower():
                mismatches.append(f"{src}@{ref[:8]}" + (f" (# v{comment})" if comment else ""))
            elif comment and not _vers_equal(comment, target_ver):
                mismatches.append(f"{src}@{ref[:8]} (# v{comment} != v{target_ver})")
            elif not target_sha:
                unverified.append(f"{src}@{ref[:8]}")
        elif kind == "git_ref":
            if ref != f"v{target_ver}":
                mismatches.append(f"{src}@{safe_ref(ref)} != v{target_ver}")
            elif not target_sha:
                unverified.append(f"{src}@{safe_ref(ref)}")
        elif not (ver := _norm_ver(ref)) or not _vers_equal(ver, target_ver):
            mismatches.append(f"{src}@{safe_ref(ref)} != v{target_ver}")
    if len(shas_seen) > 1 and not mismatches:
        mismatches.append("conflicting commit SHA pins across files")
    detail = {"repo": repo, "target_version": target_ver, "target_sha": target_sha, "pins": safe_pins, "mismatches": mismatches}
    if mismatches:
        return DoctorCheck(cname, STATUS_FAIL, f"version/pin drift vs v{target_ver}: {', '.join(mismatches)}", detail=detail, remediation="Run `code-mower upgrade` in this repository to align pins.")
    if unverified:
        return DoctorCheck(cname, STATUS_WARN, f"SHA pin unverified (target commit SHA unknown): {', '.join(unverified)}", detail=detail)
    return DoctorCheck(cname, STATUS_PASS, f"pins match v{target_ver}", detail=detail)


def _yaml_job_comments(text: str) -> dict[tuple[str, str], str]:
    root, lines = yaml.compose(text, Loader=yaml.BaseLoader), text.splitlines()
    mget = lambda n, k: next((v for kn, v in n.value if isinstance(kn, yaml.ScalarNode) and kn.value == k), None) if isinstance(n, yaml.MappingNode) else None  # noqa: E731
    jobs = mget(root, "jobs")
    return {(jk.value, fld): m.group(1) for jk, jv in (jobs.value if isinstance(jobs, yaml.MappingNode) else ()) if isinstance(jk, yaml.ScalarNode) for fld, nd in (("uses", mget(jv, "uses")), ("runtime_ref", mget(mget(jv, "with"), "runtime_ref"))) if isinstance(nd, yaml.ScalarNode) and nd.end_mark.line < len(lines) and (m := re.match(r"^[ \t]*#[ \t]*(\S+)", lines[nd.end_mark.line][nd.end_mark.column:]))}


def _check_web_metadata(gh_api: GhApiFn, repo: str, target_ver: str, *, timeout: float) -> DoctorCheck | None:
    return check_web_metadata(
        repo,
        target_ver,
        fetch_file=lambda path: _fetch_file(gh_api, repo, path, timeout=timeout),
    )


def _scan_closed_prs_for_branches(
    gh_api: GhApiFn,
    repo: str,
    default_branch: str,
    candidate_pairs: Sequence[tuple[str, str]] | set[tuple[str, str]],
    *,
    timeout: float,
    owner_login: str | None = None,
    max_lookups: int = MAX_BRANCH_PR_LOOKUPS,
) -> tuple[dict[tuple[str, str], str], int, int, int, int, str | None]:
    ordered = sorted({(name, sha.lower()) for name, sha in candidate_pairs})
    if not ordered:
        return {}, 0, 0, 0, 0, None
    eff_owner = (owner_login or repo.split("/", 1)[0]).strip()
    q_base = url_parse.quote(default_branch, safe="")
    limit = max(0, max_lookups)
    to_lookup = ordered[:limit]
    skipped_branches = len(ordered) - len(to_lookup)
    merged_commits: dict[tuple[str, str], str] = {}
    scanned_prs, lookups_made, branch_truncated = 0, 0, 0
    for branch_name, expected_sha in to_lookup:
        q_head = url_parse.quote(f"{eff_owner}:{branch_name}", safe="")
        batch, _, err = gh_api(
            f"repos/{repo}/pulls?state=closed&head={q_head}&base={q_base}&per_page={CLOSED_PR_LOOKUP_PER_PAGE}",
            timeout=timeout,
        )
        if err is not None or not isinstance(batch, list):
            return merged_commits, scanned_prs, lookups_made, skipped_branches, branch_truncated, err or "unexpected API payload shape"
        lookups_made, scanned_prs = lookups_made + 1, scanned_prs + len(batch)
        matched = False
        for pr in batch:
            if (
                isinstance(pr, Mapping)
                and pr.get("merged_at")
                and isinstance(head := pr.get("head"), Mapping)
                and isinstance(base := pr.get("base"), Mapping)
                and str(base.get("ref") or "") == default_branch
                and isinstance(hrepo := head.get("repo"), Mapping)
                and str(hrepo.get("full_name") or "").lower() == repo.lower()
                and str(head.get("ref") or "") == branch_name
                and _SHA40_RE.fullmatch(hsha := str(head.get("sha") or "").lower())
                and hsha == expected_sha
                and _SHA40_RE.fullmatch(msha := str(pr.get("merge_commit_sha") or "").lower())
            ):
                merged_commits.setdefault((branch_name, expected_sha), msha)
                matched = True
                break
        if not matched and len(batch) >= CLOSED_PR_LOOKUP_PER_PAGE:
            branch_truncated += 1
    return merged_commits, scanned_prs, lookups_made, skipped_branches, branch_truncated, None


def _check_branch_protection(gh_api: GhApiFn, repo: str, default_branch: str, *, timeout: float) -> DoctorCheck:
    cname, qbr = f"fleet.repo.{repo}.branch_protection", url_parse.quote(default_branch, safe="")
    prot, st, err = gh_api(f"repos/{repo}/branches/{qbr}/protection", timeout=timeout)
    has_classic, classic_unreadable = (err is None and isinstance(prot, Mapping)), (err is not None or not isinstance(prot, Mapping)) and st != 404
    rules, r_st, r_err = gh_api(f"repos/{repo}/rules/branches/{qbr}", timeout=timeout)
    rules_unreadable = (r_err is not None or not isinstance(rules, list)) and r_st != 404
    active = [r for r in rules if isinstance(r, Mapping)] if (not rules_unreadable and isinstance(rules, list)) else []
    classic_15368 = has_classic and isinstance(rsc := prot.get("required_status_checks"), Mapping) and isinstance(chk := rsc.get("checks"), list) and any(isinstance(c, Mapping) and str(c.get("context") or "") == DEFAULT_GATE_STATUS_CONTEXT and c.get("app_id") == GITHUB_ACTIONS_APP_ID for c in chk)
    ruleset_15368 = any(r.get("type") == "required_status_checks" and isinstance(p := r.get("parameters"), Mapping) and any(isinstance(c, Mapping) and str(c.get("context") or "") == DEFAULT_GATE_STATUS_CONTEXT and c.get("integration_id") == GITHUB_ACTIONS_APP_ID for c in (p.get("required_status_checks") or [])) for r in active)
    deadlock_15368 = classic_15368 or ruleset_15368
    if (classic_unreadable or rules_unreadable) and not deadlock_15368:
        return DoctorCheck(cname, STATUS_WARN, f"could not inspect {default_branch} branch protection: {(err if classic_unreadable else r_err) or 'invalid response'}", detail={"repo": repo, "default_branch": default_branch, "http_status": st if classic_unreadable else r_st})
    if not has_classic and not active:
        return DoctorCheck(cname, STATUS_FAIL, f"{default_branch} branch is unprotected (HTTP 404)", detail={"repo": repo, "default_branch": default_branch, "protected": False, "http_status": 404}, remediation=f"Run `code-mower doctor --repo {repo} --fix-branch-protection --dry-run` to bootstrap branch protection.")
    partial = classic_unreadable or rules_unreadable
    classic_blocks_fp = has_classic and not (isinstance(afp := prot.get("allow_force_pushes"), Mapping) and afp.get("enabled") is True)
    force_push = not (classic_blocks_fp or any(r.get("type") == "non_fast_forward" for r in active))
    issues = [*([f"force pushes enabled on {default_branch}"] if (force_push and not partial) else []), *([f"{DEFAULT_GATE_STATUS_CONTEXT} locked to GitHub Actions (app_id={GITHUB_ACTIONS_APP_ID})"] if deadlock_15368 else [])]
    detail = {"repo": repo, "default_branch": default_branch, "protected": True, "protection_source": "classic+ruleset" if (has_classic and active) else ("ruleset" if active else "classic"), "allow_force_pushes": force_push if not partial else None, "gate_app_id_15368_deadlock": deadlock_15368, "issues": issues, **({"ruleset_error": r_err or "invalid response"} if rules_unreadable else {}), **({"classic_error": err or "invalid response"} if classic_unreadable else {})}
    if issues:
        rem = [*([f"Run `code-mower doctor --repo {repo} --fix-branch-protection` to repair `{DEFAULT_GATE_STATUS_CONTEXT}` binding."] if classic_15368 else []), *([f"Update the active branch ruleset on `{repo}@{default_branch}` to unbind `{DEFAULT_GATE_STATUS_CONTEXT}` from GitHub Actions."] if ruleset_15368 else []), *([f"Manually disable `allow_force_pushes` on `{repo}@{default_branch}` in GitHub branch protection settings."] if (force_push and not partial) else [])]
        return DoctorCheck(cname, STATUS_FAIL, f"{default_branch} branch protection issue(s): {', '.join(issues)}", detail=detail, remediation=" ".join(rem))
    return DoctorCheck(cname, STATUS_PASS, f"{default_branch} branch protection OK", detail=detail)


def _workflow_has_app_secrets(parsed_wf: Any) -> bool:
    seen, stack, found_id, found_key = set(), [parsed_wf], False, False
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            found_id = found_id or bool(_LABELER_APP_ID_RE.search(cur))
            found_key = found_key or bool(_LABELER_APP_KEY_RE.search(cur))
            if found_id and found_key:
                return True
        elif isinstance(cur, (Mapping, list)) and (oid := id(cur)) not in seen:
            seen.add(oid)
            stack.extend(cur.values() if isinstance(cur, Mapping) else cur)
    return False


def _check_repo_credentials(gh_api: GhApiFn, repo: str, *, timeout: float, has_cm_workflows: bool = True, legacy_pat_labeler: bool = False, cloud_zero_workflow: bool = False) -> DoctorCheck:
    cname = f"fleet.credentials.{repo}"
    if not has_cm_workflows:
        if cloud_zero_workflow:
            return DoctorCheck(cname, STATUS_SKIP, "skipped (zero-workflow Cloud Gate repo; no legacy Actions credentials required)", detail={"repo": repo, "mode": "cloud_zero_workflow"})
        return DoctorCheck(cname, STATUS_SKIP, "skipped (no Code Mower workflows found)", detail={"repo": repo, "mode": "not_applicable"})
    raw_secrets, trunc, err = _gh_paginated(gh_api, f"repos/{repo}/actions/secrets", timeout=timeout, item_key="secrets")
    if err is not None or raw_secrets is None:
        return DoctorCheck(cname, STATUS_WARN, f"could not inspect repository secrets: {err or 'unreadable'}", detail={"repo": repo, "mode": "unreadable", "error": err or "unreadable"})
    names = {name for item in raw_secrets if isinstance(item, Mapping) and isinstance(name := item.get("name"), str) and name in CREDENTIAL_SECRET_NAMES}
    org_err: str | None = None
    if not (set(CREDENTIAL_SECRET_NAMES) <= names):
        # Personal repositories have no inherited secrets. Later pages must still succeed.
        org_raw, org_trunc, org_err = _gh_paginated(
            gh_api, f"repos/{repo}/actions/organization-secrets", timeout=timeout,
            item_key="secrets", empty_first_page_statuses=(404, 422),
        )
        if org_err is None and org_raw is not None:
            names.update(n for item in org_raw if isinstance(item, Mapping) and isinstance(n := item.get("name"), str) and n in CREDENTIAL_SECRET_NAMES)
            trunc = trunc or org_trunc
    present, has_id, has_key, has_pat = sorted(names), ("CODE_MOWER_APP_ID" in names), ("CODE_MOWER_APP_PRIVATE_KEY" in names), ("DISPATCH_TOKEN" in names)
    has_app = has_id and has_key
    partial_app = has_id != has_key
    incompatible_labeler = legacy_pat_labeler and has_app and not has_pat
    if (trunc or org_err) and (partial_app or incompatible_labeler or not (has_app or has_pat)):
        return DoctorCheck(cname, STATUS_WARN, f"could not inspect inherited org secrets ({org_err})" if org_err else "repository secrets list truncated; credential readiness incomplete", detail={"repo": repo, "mode": "unreadable" if org_err else "truncated", "present": present})
    if partial_app:
        missing = "CODE_MOWER_APP_PRIVATE_KEY" if has_id else "CODE_MOWER_APP_ID"
        return DoctorCheck(cname, STATUS_FAIL, f"partial GitHub App credential config (missing {missing})", detail={"repo": repo, "mode": "partial_github_app", "present": present, "missing": [missing]}, remediation="Set both CODE_MOWER_APP_ID and CODE_MOWER_APP_PRIVATE_KEY, or remove the partial secret.")
    if incompatible_labeler:
        return DoctorCheck(cname, STATUS_FAIL, "legacy code-mower-agent-pr-labeler.yml requires DISPATCH_TOKEN (only GitHub App secrets configured)", detail={"repo": repo, "mode": "incompatible_legacy_labeler", "present": present}, remediation="Upgrade code-mower-agent-pr-labeler.yml to v1.17.0+ for zero-PAT App support or set DISPATCH_TOKEN.")
    if has_app and has_pat:
        return DoctorCheck(cname, STATUS_PASS, "labeler credentials ready (mode: both)", detail={"repo": repo, "mode": "both", "present": present})
    if has_app:
        return DoctorCheck(cname, STATUS_PASS, "labeler credentials ready (mode: github_app)", detail={"repo": repo, "mode": "github_app", "present": present, **({"truncated": True} if trunc else {})})
    if has_pat:
        return DoctorCheck(cname, STATUS_PASS, "labeler credentials ready (mode: dispatch_token_pat)", detail={"repo": repo, "mode": "dispatch_token_pat", "present": present, **({"truncated": True} if trunc else {})})
    return DoctorCheck(cname, STATUS_FAIL, "missing labeler credentials (set CODE_MOWER_APP_ID + CODE_MOWER_APP_PRIVATE_KEY or DISPATCH_TOKEN)", detail={"repo": repo, "mode": "none", "present": []}, remediation="Configure CODE_MOWER_APP_ID + CODE_MOWER_APP_PRIVATE_KEY (zero-PAT) or legacy DISPATCH_TOKEN.")


def _evaluate_fleet_vars(repo_results: Sequence[Mapping[str, Any]]) -> list[DoctorCheck]:
    valid, failed = [(r["repo"], r["vars"]) for r in repo_results if isinstance(r.get("vars"), Mapping)], {r["repo"]: r.get("vars_error") or "failed" for r in repo_results if r.get("vars") is None}
    checks = [DoctorCheck("fleet.vars.fetch", STATUS_FAIL, f"failed to inspect repo variables for: {', '.join(sorted(failed))}", detail={"errors": failed})] if failed else []
    if not valid:
        return checks
    for var_name in CONSISTENT_REPO_VARS:
        per_repo = {repo: (",".join(sorted({t.strip().lower() for t in (vmap.get(var_name) or "").split(",") if t.strip()})) if var_name == "CODE_MOWER_DECISION_AUTHORITIES" else (vmap.get(var_name) or "").strip().lower()) for repo, vmap in valid}
        st, msg, rem = (STATUS_WARN, f"{var_name} is unset across all inspected repos", None) if (distinct := set(per_repo.values())) == {""} else ((STATUS_PASS, f"{var_name} is consistent across {len(per_repo)} repo(s)", None) if len(distinct) == 1 else (STATUS_FAIL, f"{var_name} diverges across fleet repos", f"Align {var_name} across fleet repos with `gh variable set {var_name} --repo owner/repo`."))
        checks.append(DoctorCheck(f"fleet.vars.{var_name}", st, msg, detail={"values": per_repo}, remediation=rem))
    retired_hits = {repo: [rv for rv in RETIRED_REPO_VARS if rv in vmap] for repo, vmap in valid if any(rv in vmap for rv in RETIRED_REPO_VARS)}
    checks.append(DoctorCheck("fleet.vars.retired", STATUS_FAIL, f"retired repo variable(s) still set: {', '.join(f'{r} ({', '.join(ns)})' for r, ns in retired_hits.items())}", detail={"retired": retired_hits}, remediation="Remove retired variables with `gh variable delete <NAME> --repo owner/repo`.") if retired_hits else DoctorCheck("fleet.vars.retired", STATUS_PASS, "no retired repo variables found", detail={"checked": list(RETIRED_REPO_VARS)}))
    return checks


def _format_orphan_summary(conf_names: Sequence[str], squash_only: Sequence[str], incomplete: Sequence[str]) -> tuple[str, str | None]:
    found = [*conf_names, *squash_only]
    if not found:
        msg = f"0 confirmed merged orphan branches; scan incomplete: {'; '.join(incomplete)}" if incomplete else "no confirmed already-merged orphan branches"
        return msg, None
    breakdown = ", ".join(p for p in (f"{len(conf_names)} confirmed" if conf_names else "", f"{len(squash_only)} squash" if squash_only else "") if p)
    preview = ", ".join(found[:5]) + (f" (+{len(found) - 5} more)" if len(found) > 5 else "")
    summary = f"{len(found)} merged orphan branch(es) ({breakdown}): {preview}"
    msg = f"{summary} ({'; '.join(incomplete)})" if incomplete else summary
    if conf_names and squash_only:
        rem = "Rerun with --fix-orphans (or --prune-merged-branches) to delete confirmed merged branches; review squash-merged branches manually."
    elif conf_names:
        rem = "Rerun with --fix-orphans (or --prune-merged-branches) to delete ancestor-verified merged branches."
    else:
        rem = "Squash-merged orphan branch(es) require manual review before deletion."
    return msg, rem


def _inspect_repo(repo: str, *, target_ver: str, target_sha: str | None, prune_merged_branches: bool, timeout: float, gh_host: str, gh_api: GhApiFn, prune_branch: PruneBranchFn) -> dict[str, Any]:
    checks: list[DoctorCheck] = []
    def _add(suffix: str, st: str, msg: str, **kw: Any) -> None:
        checks.append(DoctorCheck(f"fleet.repo.{repo}.{suffix}", st, msg, **kw))
    meta, _, meta_err = gh_api(f"repos/{repo}", timeout=timeout)
    if meta_err is not None or not isinstance(meta, Mapping):
        _add("access", STATUS_FAIL, f"cannot inspect {repo}: {meta_err or 'invalid response'}", detail={"repo": repo})
        return {"repo": repo, "checks": checks, "vars": None, "vars_error": meta_err or "repo metadata unavailable"}
    default_branch, owner_login, owner_type, has_forks, pins, pin_errs, legacy_pat_labeler = str(meta.get("default_branch") or "main"), repo.split("/", 1)[0], (str(meta["owner"].get("type") or "").strip().lower() if isinstance(meta.get("owner"), Mapping) else ""), (bool(meta.get("fork")) or int(meta.get("forks_count") or 0) > 0), [], {}, False
    clone_host = (url_parse.urlsplit(str(meta.get("clone_url") or meta.get("html_url") or "")).hostname or "").lower()
    wf_entries, wf_st, wf_err = gh_api(f"repos/{repo}/contents/.github/workflows", timeout=timeout)
    wf_list_ok = wf_err is None and isinstance(wf_entries, list)
    all_wf = sorted(str(e["path"]) for e in wf_entries if isinstance(e, Mapping) and e.get("type") == "file" and isinstance(e.get("path"), str) and e["path"].lower().endswith((".yml", ".yaml"))) if wf_list_ok else []
    non_regular_wfs = sorted(str(e["path"]) for e in wf_entries if isinstance(e, Mapping) and e.get("type") != "file" and isinstance(e.get("path"), str) and e["path"].lower().endswith((".yml", ".yaml"))) if wf_list_ok else []
    has_non_regular_wf = bool(non_regular_wfs)
    if (wf_err is not None and wf_st != 404) or (wf_err is None and not isinstance(wf_entries, list)) or has_non_regular_wf or len(all_wf) > MAX_WORKFLOW_FILES:
        pin_errs[".github/workflows"] = (
            wf_err if (wf_err is not None and wf_st != 404)
            else ("unexpected .github/workflows listing" if (wf_err is None and not isinstance(wf_entries, list))
                  else ("non-regular workflow entry in .github/workflows" if has_non_regular_wf
                        else f"workflow count ({len(all_wf)}) exceeds scan limit ({MAX_WORKFLOW_FILES})"))
        )
    has_standalone_pin, has_step_cm_uses, legacy_cm_wfs_set = False, False, set(non_regular_wfs)
    legacy_cm_wfs_set.update(wf for wf in all_wf if _is_legacy_cm_workflow_name(wf))
    for path in [*all_wf[:MAX_WORKFLOW_FILES], STANDALONE_PIN_PATH]:
        text, st_code, err = _fetch_file(gh_api, repo, path, timeout=timeout)
        if err is not None and (st_code != 404 or path != STANDALONE_PIN_PATH):
            pin_errs[path] = err
            if Path(path).name.lower() in LABELER_WORKFLOW_NAMES: legacy_pat_labeler = True  # noqa: E701
        elif err is None and text is not None:
            if path == STANDALONE_PIN_PATH:
                has_standalone_pin = True
            non_cmt = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
            if path.endswith(".env"):
                if any(um.group("url").rstrip("/").lower() not in _UPSTREAM_URLS for um in _STANDALONE_URL_RE.finditer(non_cmt)):
                    pin_errs[f"{path}:source_url"] = "unexpected standalone repo URL"
                if _STANDALONE_OVR_RE.search(non_cmt):
                    pin_errs[f"{path}:standalone_override"] = "unpinned standalone command/path override"
                pins.extend({"source": path, "ref": m.group("ref"), "comment": None, "kind": "git_ref"} for m in _STANDALONE_REF_RE.finditer(non_cmt))
            else:
                is_lbl_wf = Path(path).name.lower() in LABELER_WORKFLOW_NAMES
                try:
                    parsed_wf, job_cmts = yaml.load(text, Loader=yaml.BaseLoader), _yaml_job_comments(text)
                except (yaml.YAMLError, ValueError, TypeError, RecursionError) as exc:
                    pin_errs[path] = f"YAML parse error ({exc.__class__.__name__})"
                    if is_lbl_wf: legacy_pat_labeler = True  # noqa: E701
                    continue
                if is_lbl_wf and not _workflow_has_app_secrets(parsed_wf):
                    legacy_pat_labeler = True
                if _workflow_has_cm_invocation(parsed_wf):
                    has_step_cm_uses = True
                    legacy_cm_wfs_set.add(path)
                if isinstance(parsed_wf, Mapping) and isinstance(jobs := parsed_wf.get("jobs"), Mapping):
                    wf_pins = []
                    for jn, j in jobs.items():
                        if isinstance(j, Mapping) and isinstance(u := j.get("uses"), str) and u.lower().startswith("codemower-ai/code-mower/.github/workflows/") and "@" in u:
                            u_path, r = (p.strip() for p in u.rsplit("@", 1))
                            rr = str(j["with"]["runtime_ref"]).strip() if (isinstance(j.get("with"), Mapping) and j["with"].get("runtime_ref") is not None) else ""
                            wf_pins.append({"source": path, "ref": r, "comment": job_cmts.get((str(jn), "uses")), "kind": "git_ref"})
                            if rr: wf_pins.append({"source": path, "ref": rr, "comment": job_cmts.get((str(jn), "runtime_ref")), "kind": "git_ref"})  # noqa: E701
                            elif u_path.lower() in _REQ_RUNTIME_REUSABLES: pin_errs[f"{path}:{jn}.runtime_ref"] = "missing required runtime_ref"  # noqa: E701
                    env_maps = [e for e in (parsed_wf.get("env"), *(j.get("env") for j in jobs.values() if isinstance(j, Mapping)), *(s.get("env") for j in jobs.values() if isinstance(j, Mapping) and isinstance(j.get("steps"), list) for s in j["steps"] if isinstance(s, Mapping))) if isinstance(e, Mapping)]
                    for em in env_maps:
                        if any(isinstance(em.get(k), str) and em[k].strip() for k in _STANDALONE_OVR_KEYS):
                            pin_errs[f"{path}:standalone_override"] = "unpinned standalone command/path override"
                        if isinstance(su := em.get("CODE_MOWER_STANDALONE_REPO_URL"), str) and (su_c := su.strip()):
                            if "${{" in su_c or su_c.rstrip("/").lower() not in _UPSTREAM_URLS:
                                pin_errs[f"{path}:source_url"] = "unverifiable or unexpected standalone repo URL"
                        if isinstance(sr := em.get("CODE_MOWER_STANDALONE_REF"), str) and (sr_c := sr.strip()):
                            if "${{" in sr_c: pin_errs[f"{path}:standalone_ref"] = "unverifiable dynamic standalone ref"  # noqa: E701
                            else: wf_pins.append({"source": path, "ref": sr_c, "comment": None, "kind": "git_ref"})  # noqa: E701
                else:
                    wf_uses = [{"source": path, "ref": m.group("ref"), "comment": m.group("comment"), "kind": "git_ref"} for m in _WORKFLOW_USES_RE.finditer(non_cmt)]
                    wf_pins = wf_uses + ([{"source": path, "ref": m.group("ref"), "comment": m.group("comment"), "kind": "git_ref"} for m in _RUNTIME_REF_RE.finditer(non_cmt)] if wf_uses else [])
                pins.extend(wf_pins)
    pol_spec, pol_err, pol_invalid, pol_ref = _fetch_policy_spec(gh_api, repo, timeout=timeout, default_branch=default_branch)
    if pol_err is not None and not pol_invalid:
        pin_errs[policy_spec.POLICY_SPEC_PATH] = pol_err
    elif pol_spec is not None and (conflict_err := _check_legacy_config_conflict(gh_api, repo, timeout=timeout, ref=pol_ref)):
        if conflict_err.startswith("ambiguous"):
            pol_err, pol_invalid = conflict_err, True
        else:
            pin_errs[cm_config.LEGACY_CONFIG_REL_PATH] = conflict_err
        pol_spec = None
    legacy_cm_wfs_set.update(str(p.get("source") or "") for p in pins if str(p.get("source") or "").startswith(".github/workflows/"))
    legacy_cm_wfs = sorted(legacy_cm_wfs_set)
    has_legacy_cm_wf = (".github/workflows" in pin_errs) or has_non_regular_wf or has_step_cm_uses or bool(legacy_cm_wfs)
    if (
        pol_spec is not None
        and pol_err is None
        and pol_spec.gate_publisher == "cloud_app"
        and pol_ref is not None
        and not has_legacy_cm_wf
        and not has_standalone_pin
        and not pins
        and not pin_errs
    ):
        _, _, pin_ref_st, pin_ref_err = _fetch_file_with_sha(gh_api, repo, STANDALONE_PIN_PATH, timeout=timeout, ref=pol_ref)
        if pin_ref_err is None or (isinstance(pin_ref_err, str) and pin_ref_err.startswith("non-regular file type:")):
            pin_errs[STANDALONE_PIN_PATH] = "standalone pin detected at policy revision (repository changed during inspection)"
        elif pin_ref_st != 404:
            pin_errs[STANDALONE_PIN_PATH] = pin_ref_err
        else:
            has_wf_at_ref, wf_ref_err = _has_legacy_cm_workflows_at_ref(gh_api, repo, pol_ref, timeout=timeout)
            if wf_ref_err is not None:
                pin_errs[".github/workflows"] = wf_ref_err
            elif has_wf_at_ref:
                pin_errs[".github/workflows"] = "legacy workflow detected at policy revision (repository changed during inspection)"
    is_pure_zero_workflow = (
        pol_spec is not None
        and pol_err is None
        and pol_spec.gate_publisher == "cloud_app"
        and pol_ref is not None
        and not has_legacy_cm_wf
        and not has_standalone_pin
        and not pins
        and not pin_errs
    )
    if not is_pure_zero_workflow and not pins and not pin_errs and not pol_invalid:
        py_text, py_st, py_err = _fetch_file(gh_api, repo, "pyproject.toml", timeout=timeout)
        if py_err is not None and py_st != 404:
            pin_errs["pyproject.toml"] = py_err
        elif py_err is None and py_text and _PYPROJECT_NAME_RE.search(py_text) and (m := _PYPROJECT_VER_RE.search(py_text)):
            pins.append({"source": "pyproject.toml", "ref": m.group(1), "comment": None})
    has_cm_workflows = (".github/workflows" in pin_errs) or any(str(p.get("source") or "").startswith(".github/workflows/") for p in pins) or any(Path(wf).name.lower() in CREDENTIAL_WORKFLOW_NAMES for wf in all_wf)
    checks.extend([
        _evaluate_pins(
            repo, pins, pin_errs, target_ver, target_sha,
            zero_workflow_policy=(pol_spec if is_pure_zero_workflow else None),
            policy_invalid_error=(pol_err if pol_invalid else None),
            policy_spec_obj=pol_spec,
            legacy_workflows=legacy_cm_wfs,
        ),
        _check_branch_protection(gh_api, repo, default_branch, timeout=timeout),
        _check_repo_credentials(gh_api, repo, timeout=timeout, has_cm_workflows=has_cm_workflows, legacy_pat_labeler=legacy_pat_labeler, cloud_zero_workflow=is_pure_zero_workflow),
        *([w] if (w := _check_web_metadata(gh_api, repo, target_ver, timeout=timeout)) else []),
    ])
    raw_vars, vars_trunc, vars_err = _gh_paginated(gh_api, f"repos/{repo}/actions/variables", timeout=timeout, item_key="variables")
    vars_err, repo_vars = ("repo variables list truncated", None) if vars_trunc else (vars_err, ({str(v["name"]): str(v.get("value", "")).strip() for v in raw_vars if isinstance(v, Mapping) and isinstance(v.get("name"), str)} if (vars_err is None and raw_vars is not None) else None))
    open_prs, open_trunc, open_err = _gh_paginated(gh_api, f"repos/{repo}/pulls?state=open", timeout=timeout)
    open_refs, open_items = set(), []
    if open_err is not None or open_prs is None:
        _add("open_prs", STATUS_FAIL, f"failed to list open PRs: {open_err}", detail={"repo": repo})
    else:
        for pr in (p for p in open_prs if isinstance(p, Mapping)):
            h_ref, b_ref = (str((pr.get("head") or {}).get("ref") or "") if isinstance(pr.get("head"), Mapping) else ""), (str((pr.get("base") or {}).get("ref") or "") if isinstance(pr.get("base"), Mapping) else "")
            open_refs.update(r for r in (h_ref, b_ref) if r)
            open_items.append({"number": pr.get("number"), "head_ref": h_ref, "base_ref": b_ref, "draft": bool(pr.get("draft", False))})
        pr_nums = ", ".join(f"#{p['number']}" for p in open_items[:5] if p.get("number") is not None)
        _add("open_prs", STATUS_WARN if open_items else STATUS_PASS, (f"{len(open_items)} open PR(s): {pr_nums}" + ("..." if len(open_items) > 5 else "")) if open_items else "0 open PRs", detail={"repo": repo, "count": len(open_items), "truncated": open_trunc, "pull_requests": open_items})
    branches, br_trunc, br_err = _gh_paginated(gh_api, f"repos/{repo}/branches", timeout=timeout)
    if br_err is not None or branches is None or open_err is not None:
        _add("orphan_branches", STATUS_FAIL, f"cannot inspect branches safely: {br_err or open_err}", detail={"repo": repo})
    else:
        candidates = [
            (name, sha)
            for name, sha in sorted(((str(b.get("name") or ""), str((b.get("commit") or {}).get("sha") or "").lower() if isinstance(b.get("commit"), Mapping) else "") for b in branches if isinstance(b, Mapping) and not bool(b.get("protected"))), key=lambda pair: pair[0])
            if _safe_ref(name) and name != default_branch and name not in open_refs and _SHA40_RE.fullmatch(sha)
        ]
        merged_commits, closed_prs_scanned, closed_pages_scanned, closed_skipped, closed_per_branch_trunc, closed_err = _scan_closed_prs_for_branches(gh_api, repo, default_branch, candidates, owner_login=owner_login, timeout=timeout)
        closed_trunc = bool(closed_skipped or closed_per_branch_trunc)
        confirmed, squash_only, cmp_calls, cmp_errors, cmp_skipped, unconfirmed = [], [], 0, 0, 0, 0
        for name, sha in candidates:
            if (msha := merged_commits.get((name, sha))) is None: unconfirmed += 1; continue  # noqa: E701, E702
            if cmp_calls >= MAX_COMPARE_CHECKS or not _safe_ref(default_branch): cmp_skipped += 1; continue  # noqa: E701, E702
            cmp_calls += 1
            cd, _, ce = gh_api(f"repos/{repo}/compare/{url_parse.quote(default_branch, safe='/')}...{sha}", timeout=timeout)
            if ce is not None or not isinstance(cd, Mapping): cmp_errors += 1  # noqa: E701
            elif cd.get("status") in {"behind", "identical"} and cd.get("ahead_by") == 0: confirmed.append((name, sha))  # noqa: E701
            elif cmp_calls >= MAX_COMPARE_CHECKS: cmp_skipped += 1  # noqa: E701
            else:
                cmp_calls += 1
                mcd, _, mce = gh_api(f"repos/{repo}/compare/{url_parse.quote(default_branch, safe='/')}...{msha}", timeout=timeout)
                if mce is not None or not isinstance(mcd, Mapping): cmp_errors += 1  # noqa: E701
                elif mcd.get("status") in {"behind", "identical"} and mcd.get("ahead_by") == 0: squash_only.append(name)  # noqa: E701
        incomplete, conf_names = [
            *([f"closed PR lookup failed ({closed_err})"] if closed_err else []),
            *(["branch list truncated"] if br_trunc else []),
            *([f"{cmp_errors} compare call(s) failed"] if cmp_errors else []),
            *([f"{cmp_skipped} branch(es) exceeded compare cap"] if cmp_skipped else []),
            *([f"closed PR lookup capped at {MAX_BRANCH_PR_LOOKUPS} branch(es); {closed_skipped} candidate branch(es) skipped"] if closed_skipped else []),
            *([f"closed PR lookup capped at {CLOSED_PR_LOOKUP_PER_PAGE} PR(s) per branch; {closed_per_branch_trunc} candidate branch(es) unmatched"] if closed_per_branch_trunc else []),
        ], [n for n, _ in confirmed]
        scan_meta = {"candidate_branches": len(candidates), "closed_prs_scanned": closed_prs_scanned, "closed_pr_pages_scanned": closed_pages_scanned, "closed_pr_history_truncated": closed_trunc, "unconfirmed_branches": unconfirmed}
        if prune_merged_branches and confirmed and (open_trunc or closed_err):
            _add("orphan_branches", STATUS_FAIL, "refusing to prune branches because open PR list was truncated" if open_trunc else f"refusing to prune branches because closed PR lookup failed ({closed_err})", detail={"repo": repo, "confirmed_merged": conf_names, "squash_merged": squash_only, "incomplete": incomplete, **scan_meta})
        elif prune_merged_branches and confirmed:
            pruned, prune_errors, eff_host = [], {}, (clone_host or gh_host)
            for bname, exp_sha in confirmed:
                err_msg: str | None = (f"host mismatch ({clone_host} != {gh_host})" if (clone_host and clone_host != gh_host.lower()) else ("automatic pruning disabled on forks or forked repos (may back cross-repo PRs)" if has_forks else None))
                if err_msg is None:
                    live_meta, _, lm_err = gh_api(f"repos/{repo}", timeout=timeout)
                    ok_m = lm_err is None and isinstance(live_meta, Mapping)
                    live_def, live_full, live_owner = (str(live_meta.get("default_branch") or ""), str(live_meta.get("full_name") or ""), str((live_meta.get("owner") or {}).get("login") or owner_login) if isinstance(live_meta.get("owner"), Mapping) else owner_login) if ok_m else ("", "", owner_login)
                    if not ok_m or not live_def or live_def != default_branch or bname == live_def or bool(live_meta.get("fork")) or int(live_meta.get("forks_count") or 0) > 0 or (live_full and live_full.lower() != repo.lower()):
                        err_msg = lm_err or "repo metadata changed before prune"
                    else:
                        (live_def_br, _, ld_err), (live_prot, _, lp_err), (live_br, _, lb_err) = gh_api(f"repos/{repo}/branches/{url_parse.quote(live_def, safe='')}", timeout=timeout), gh_api(f"repos/{repo}/branches/{url_parse.quote(live_def, safe='')}/protection", timeout=timeout), gh_api(f"repos/{repo}/branches/{url_parse.quote(bname, safe='')}", timeout=timeout)
                        prot_ok = lp_err is None and isinstance(live_prot, Mapping) and isinstance(afp := live_prot.get("allow_force_pushes"), Mapping) and afp.get("enabled") is False and isinstance(adl := live_prot.get("allow_deletions"), Mapping) and adl.get("enabled") is False and isinstance(ea := live_prot.get("enforce_admins"), Mapping) and ea.get("enabled") is True
                        if ld_err is not None or not isinstance(live_def_br, Mapping) or not bool(live_def_br.get("protected")) or not prot_ok or lb_err is not None or not isinstance(live_br, Mapping) or bool(live_br.get("protected")) or str((live_br.get("commit") or {}).get("sha") or "").lower() != exp_sha:
                            err_msg = ld_err or lp_err or lb_err or "default branch lacks non-rewritable protection or branch state changed before prune"
                        else:
                            q_h, q_b = url_parse.quote(f"{live_owner}:{bname}", safe=""), url_parse.quote(bname, safe="")
                            (oh, _, ohe), (ob, _, obe), (live_cmp, _, lc_err) = gh_api(f"repos/{repo}/pulls?state=open&head={q_h}&per_page=1", timeout=timeout), gh_api(f"repos/{repo}/pulls?state=open&base={q_b}&per_page=1", timeout=timeout), gh_api(f"repos/{repo}/compare/{url_parse.quote(live_def, safe='/')}...{exp_sha}", timeout=timeout)
                            err_msg = (ohe or obe or lc_err or "live prune safety recheck failed") if (ohe is not None or obe is not None or lc_err is not None or not isinstance(oh, list) or not isinstance(ob, list) or not isinstance(live_cmp, Mapping)) else ("commit no longer contained in protected default branch" if (live_cmp.get("status") not in {"behind", "identical"} or live_cmp.get("ahead_by") != 0) else ("branch referenced by open PR" if (oh or ob) else prune_branch(repo, bname, exp_sha, timeout, eff_host)))
                (prune_errors.__setitem__(bname, err_msg) if err_msg else pruned.append(bname))
            prune_notes = [*([f"{len(squash_only)} squash-merged retained for manual review"] if squash_only else []), *incomplete]
            prune_msg = (f"pruned {len(pruned)} merged branch(es); {len(prune_errors)} failed" if prune_errors else f"pruned {len(pruned)} confirmed already-merged branch(es)") + (f" ({'; '.join(prune_notes)})" if prune_notes else "")
            _add("orphan_branches", STATUS_FAIL if (prune_errors or closed_err or cmp_errors) else (STATUS_WARN if (incomplete or squash_only) else STATUS_PASS), prune_msg, detail={"repo": repo, "confirmed_merged": conf_names, "squash_merged": squash_only, "pruned": pruned, "prune_errors": prune_errors, "incomplete": incomplete, **scan_meta})
        else:
            st = STATUS_FAIL if (closed_err or cmp_errors) else (STATUS_WARN if (confirmed or squash_only or incomplete) else STATUS_PASS)
            msg, rem = _format_orphan_summary(conf_names, squash_only, incomplete)
            _add("orphan_branches", st, msg, detail={"repo": repo, "confirmed_merged": conf_names, "squash_merged": squash_only, "pruned": [], "incomplete": incomplete, **scan_meta}, remediation=rem)
    return {"repo": repo, "owner_type": owner_type, "checks": checks, "vars": repo_vars, "vars_error": vars_err}

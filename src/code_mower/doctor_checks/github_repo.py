"""GitHub repository metadata and permission doctor checks."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import stat
from typing import Any, Mapping
import urllib.parse

import yaml

from code_mower import config as code_mower_config

from .common import DoctorCheck, OBSERVER_ADOPTION_POSTURES, STATUS_FAIL, STATUS_PASS, STATUS_WARN
from .github_api import _github_api_json, _github_api_list


@dataclass(frozen=True)
class GitHubRepoMetadata:
    slug: str
    is_private: bool
    default_branch: str
    payload: Mapping[str, Any]


def check_repo_metadata(
    *,
    gh_path: str,
    slug: str,
    configured_default_branch: str,
    http_timeout: int,
) -> tuple[DoctorCheck, GitHubRepoMetadata | None]:
    repo_payload, repo_detail = _github_api_json(
        gh_path,
        f"repos/{slug}",
        http_timeout=http_timeout,
    )
    if repo_payload is None:
        return (
            DoctorCheck(
                name="github.repo.metadata",
                status=STATUS_WARN,
                message=f"could not read GitHub repository metadata for {slug}",
                detail={"repo": slug, **repo_detail},
                remediation=(
                    "Verify gh auth can read this repo. Private repos need "
                    "a token or GitHub App installation with repository access."
                ),
            ),
            None,
        )

    is_private = bool(repo_payload.get("private"))
    default_branch = str(
        repo_payload.get("default_branch") or configured_default_branch or "main"
    )
    return (
        DoctorCheck(
            name="github.repo.metadata",
            status=STATUS_PASS,
            message=(
                f"{slug} is reachable "
                f"({'private' if is_private else 'public'} repository)"
            ),
            detail={
                "repo": slug,
                "private": is_private,
                "visibility": str(repo_payload.get("visibility") or ""),
                "default_branch": str(repo_payload.get("default_branch") or ""),
                "archived": bool(repo_payload.get("archived")),
                "fork": bool(repo_payload.get("fork")),
            },
        ),
        GitHubRepoMetadata(
            slug=slug,
            is_private=is_private,
            default_branch=default_branch,
            payload=repo_payload,
        ),
    )


def check_repo_permissions(*, slug: str, repo_payload: Mapping[str, Any]) -> DoctorCheck:
    permissions = repo_payload.get("permissions")
    if isinstance(permissions, Mapping):
        write_like = any(
            bool(permissions.get(name))
            for name in ("admin", "maintain", "push", "triage")
        )
        return DoctorCheck(
            name="github.repo.permissions",
            status=STATUS_PASS if write_like else STATUS_WARN,
            message=(
                f"{slug} token has repository write-adjacent permission"
                if write_like
                else f"{slug} token appears read-only for repository metadata"
            ),
            detail={
                "repo": slug,
                "admin": bool(permissions.get("admin")),
                "maintain": bool(permissions.get("maintain")),
                "push": bool(permissions.get("push")),
                "triage": bool(permissions.get("triage")),
                "pull": bool(permissions.get("pull")),
            },
            remediation=(
                None
                if write_like
                else (
                    "Configure a fine-grained PAT or GitHub App token with "
                    "Issues read/write and Pull requests read before expecting "
                    "Code Mower to apply labels or comments."
                )
            ),
        )

    return DoctorCheck(
        name="github.repo.permissions",
        status=STATUS_WARN,
        message=f"{slug} metadata did not include token permissions",
        detail={"repo": slug},
        remediation=(
            "If label writes fail, configure the lane token secrets "
            "documented by the provider matrix."
        ),
    )


def check_repo_auto_merge(
    *,
    slug: str,
    repo_payload: Mapping[str, Any],
    adoption: bool = False,
    adoption_posture: str = "reviewer-gate",
) -> DoctorCheck:
    if "allow_auto_merge" not in repo_payload:
        return DoctorCheck(
            name="github.repo.auto_merge",
            status=STATUS_WARN,
            message=f"{slug} metadata did not include auto-merge posture",
            detail={
                "repo": slug,
                "owner_action": not adoption,
                "promotion_todo": adoption,
                "promotion_todo_kind": "repo_auto_merge_visibility",
                "owner_action_kind": "repo_auto_merge_visibility",
                "adoption_posture": adoption_posture,
            },
            remediation=(
                "Verify repository auto-merge manually before relying on the "
                "generated Code Mower gate to call enablePullRequestAutoMerge."
            ),
        )

    allow_auto_merge = bool(repo_payload.get("allow_auto_merge"))
    blocked = (
        not allow_auto_merge
        and not adoption
        and adoption_posture not in OBSERVER_ADOPTION_POSTURES
    )
    return DoctorCheck(
        name="github.repo.auto_merge",
        status=STATUS_PASS if allow_auto_merge else (STATUS_FAIL if blocked else STATUS_WARN),
        message=(
            f"{slug} has auto-merge enabled"
            if allow_auto_merge
            else f"{slug} does not allow auto-merge"
        ),
        detail={
            "repo": slug,
            "allow_auto_merge": allow_auto_merge,
            "owner_action": not allow_auto_merge and not adoption,
            "promotion_todo": adoption and not allow_auto_merge,
            "promotion_todo_kind": "repo_auto_merge",
            "owner_action_kind": "repo_auto_merge",
            "adoption_posture": adoption_posture,
        },
        remediation=(
            None
            if allow_auto_merge
            else (
                "During an informational pilot this is expected; enable "
                "repository auto-merge only when a reviewer lane meets "
                "docs/lane-promotion-policy.md and code-mower/gate is required. "
                f"Promotion command: `gh api -X PATCH repos/{slug} -f allow_auto_merge=true`."
            )
        ),
    )


def check_commit_statuses_read(*, gh_path: str, slug: str, default_branch: str, http_timeout: int) -> DoctorCheck:
    encoded_branch = urllib.parse.quote(default_branch, safe="")
    payload, detail = _github_api_json(gh_path, f"repos/{slug}/commits/{encoded_branch}/status", http_timeout=http_timeout)
    if payload is not None:
        return DoctorCheck(
            name="github.repo.commit_statuses", status=STATUS_PASS,
            message=f"{slug}@{default_branch} commit statuses are readable",
            detail={"repo": slug, "default_branch": default_branch, "state": str(payload.get("state") or ""), "total_count": int(payload.get("total_count") or 0)},
        )
    if detail.get("http_status") == 403:
        reason = detail.get("http_403_reason")
        if reason == "token_scope":
            return DoctorCheck(
                name="github.repo.commit_statuses", status=STATUS_WARN,
                message=f"{slug}@{default_branch} commit statuses returned HTTP 403 (missing Commit statuses: Read-only permission)",
                detail={"repo": slug, "default_branch": default_branch, "owner_action": True, "owner_action_kind": "commit_statuses_permission", "missing_permission": "Commit statuses: Read-only", **detail},
                remediation="Grant `Commit statuses: Read-only` repository permission on the active fine-grained PAT (`GH_TOKEN` / `CODE_MOWER_GITHUB_TOKEN`) so agents and Code Mower can inspect `code-mower/gate` commit statuses without HTTP 403.",
            )
        reason_label = {"rate_limit": "API rate limit exceeded", "saml_sso": "SAML SSO authorization required"}.get(str(reason or ""), "access forbidden")
        return DoctorCheck(
            name="github.repo.commit_statuses", status=STATUS_WARN,
            message=f"{slug}@{default_branch} commit statuses returned HTTP 403 ({reason_label})",
            detail={"repo": slug, "default_branch": default_branch, **detail},
            remediation=f"Resolve the HTTP 403 ({reason_label}) before relying on `repos/{slug}/commits/{encoded_branch}/status`.",
        )
    return DoctorCheck(
        name="github.repo.commit_statuses", status=STATUS_WARN,
        message=f"could not read commit statuses for {slug}@{default_branch}",
        detail={"repo": slug, "default_branch": default_branch, **detail},
        remediation=f"Verify the active GitHub token can read `repos/{slug}/commits/{encoded_branch}/status`.",
    )


_SHA40_RE, _SEMVER_REF_RE = re.compile(r"^[0-9a-f]{40}$"), re.compile(r"@v(\d+)\.(\d+)(?:\.(\d+))?$")
_ACTIONS_RUN_URL_RE = re.compile(r"^https://github\.com/[^/\s]+/[^/\s]+/actions/runs/[1-9][0-9]*(?:/|$)", re.IGNORECASE)
_HOSTED_CLOUD_GATE_BOTS = frozenset({"code-mower-gate[bot]", "code-mower-cloud-gate[bot]", "code-mower-app[bot]"})

def _is_actions_gate_status(item: Mapping[str, Any], login: str) -> bool:
    low, url = login.strip().lower(), str(item.get("target_url") or "").strip()
    return low in {"github-actions[bot]", "code-mower-actions-gate[bot]"} or low.endswith("-actions-gate[bot]") or _ACTIONS_RUN_URL_RE.match(url) is not None

def _scan_reusable_caller_gate_publishers(repo_root: Path | None) -> tuple[frozenset[str | None], bool, bool, bool]:
    if repo_root is None:
        return frozenset(), False, False, False
    wf_dir = repo_root / ".github" / "workflows"
    try:
        if wf_dir.parent.is_symlink() or wf_dir.is_symlink():
            return frozenset(), False, False, True
        entries = sorted(wf_dir.iterdir())
    except FileNotFoundError:
        return frozenset(), False, False, False
    except OSError:
        return frozenset(), False, False, True
    pubs: set[str | None] = set()
    has_standalone = has_legacy_reusable = unreadable = False
    for wf in entries:
        if wf.suffix.lower() not in {".yml", ".yaml"}:
            continue
        try:
            mode = wf.lstat().st_mode
            if stat.S_ISLNK(mode):
                unreadable = True
                continue
            if not stat.S_ISREG(mode):
                continue
            text = wf.read_text(encoding="utf-8")
            parsed = yaml.safe_load(text)
        except (OSError, UnicodeError, yaml.YAMLError):
            unreadable = True
            continue
        reusable = [j for j in (parsed.get("jobs").values() if isinstance(parsed, Mapping) and isinstance(parsed.get("jobs"), Mapping) else ()) if isinstance(j, Mapping) and "code-mower-gate-reusable.yml" in str(j.get("uses") or "")]
        pubs.update((str(w["gate_publisher"]).strip() or None) if isinstance(w := j.get("with"), Mapping) and w.get("gate_publisher") is not None else None for j in reusable)
        has_legacy_reusable = has_legacy_reusable or any((m := _SEMVER_REF_RE.search(str(j.get("uses") or "").strip())) is not None and (int(m.group(1)), int(m.group(2))) < (1, 14) for j in reusable)
        has_standalone = has_standalone or (wf.name in {"code-mower-gate.yml", "code-mower-gate.yaml"} and not reusable and "Deferred to Hosted Cloud Gate" not in text)
    return frozenset(pubs), has_standalone, has_legacy_reusable, unreadable


def _reusable_caller_gate_publishers(repo_root: Path | None) -> tuple[frozenset[str | None], bool, bool]:
    pubs, has_standalone, has_legacy_reusable, unreadable = _scan_reusable_caller_gate_publishers(repo_root)
    return (pubs | frozenset({"__unresolved__"}) if unreadable else pubs), has_standalone, has_legacy_reusable


def check_gate_dual_writer(
    *, gh_path: str, slug: str, default_branch: str, config: Mapping[str, Any], http_timeout: int, gate_context: str = "code-mower/gate", repo_root: Path | None = None, unknown_gate_publisher: bool = False,
) -> DoctorCheck:
    """Fail red when >1 writer posts code-mower/gate on any active PR head SHA or publisher/writer mismatch."""
    def _chk(status: str, message: str, detail: dict[str, Any], remediation: str | None = None) -> DoctorCheck:
        return DoctorCheck(name="github.gate.single_writer", status=status, message=message, detail={"repo": slug, "gate_context": gate_context, **detail}, remediation=remediation)
    known_pubs, has_standalone, has_legacy_reusable, unreadable_workflows = _scan_reusable_caller_gate_publishers(repo_root)
    dynamic_pub = any(p and "${{" in p for p in known_pubs)
    unreadable_var, gate_publisher, publisher_source = None, None, "workflow_input"
    eff_known_pub: str | None = None
    eff_known_src = "workflow_input"
    if not unknown_gate_publisher:
        try:
            fallback_pub, fallback_src = None, "workflow_input"
            if (not known_pubs or None in known_pubs) and (not unreadable_workflows or None in known_pubs or has_standalone or has_legacy_reusable):
                var_payload, var_detail = _github_api_json(gh_path, f"repos/{slug}/actions/variables/CODE_MOWER_GATE_PUBLISHER", http_timeout=http_timeout)
                if var_payload is None and var_detail.get("http_status") != 404:
                    unreadable_var = var_detail
                elif raw_var := (str(var_payload.get("value") or "").strip() if isinstance(var_payload, Mapping) else ""):
                    fallback_pub, fallback_src = code_mower_config.parse_gate_publisher(raw_var, field_name="CODE_MOWER_GATE_PUBLISHER"), "repo_variable"
                else:
                    fallback_pub, fallback_src = code_mower_config.gate_publisher_from_config(config), ("config" if isinstance(config, Mapping) and isinstance(config.get("gate"), Mapping) and "publisher" in config["gate"] else "default")
            resolved_pubs = {
                code_mower_config.parse_gate_publisher(p, field_name="gate_publisher") if p is not None else fallback_pub
                for p in known_pubs
                if (p is None and unreadable_var is None and fallback_pub is not None) or (p is not None and "${{" not in p)
            }
        except ValueError as exc:
            return _chk(STATUS_FAIL, f"{slug} has invalid gate publisher configuration: {exc}", {"owner_action": True}, "Set `gate.publisher` (or `CODE_MOWER_GATE_PUBLISHER`) to `actions` or `cloud_app`.")
        if len(resolved_pubs) > 1:
            return _chk(STATUS_FAIL, f"{slug} has conflicting gate_publisher settings across reusable gate workflows", {"publisher_source": "workflow_input", "owner_action": True, "owner_action_kind": "gate_publisher_conflict"}, "Ensure all reusable gate callers resolve to the same `gate_publisher` setting.")
        eff_known_pub = next(iter(resolved_pubs)) if resolved_pubs else (str(fallback_pub) if (unreadable_var is None and fallback_pub is not None and not dynamic_pub) else None)
        eff_known_src = "workflow_input" if (known_pubs and None not in known_pubs and not dynamic_pub) else fallback_src
        if eff_known_pub == "cloud_app" and (has_standalone or has_legacy_reusable):
            return _chk(STATUS_FAIL, f"{slug} sets gate.publisher=cloud_app while an Actions gate workflow without cloud deferral is still active", {"gate_publisher": "cloud_app", "publisher_source": eff_known_src, "standalone_actions_gate_active": has_standalone, "legacy_reusable_gate_active": has_legacy_reusable, "owner_action": True, "owner_action_kind": "standalone_gate_conflict"}, "Upgrade to `code-mower-gate-reusable.yml@v1.14.0+` (which honors `gate.publisher: cloud_app`) or remove `.github/workflows/code-mower-gate.yml`.")
        if not dynamic_pub and not unreadable_workflows and unreadable_var is None:
            gate_publisher, publisher_source = eff_known_pub, eff_known_src
    pulls, pulls_detail = _github_api_list(gh_path, f"repos/{slug}/pulls?state=open&sort=updated&direction=desc&per_page=5", http_timeout=http_timeout)
    if pulls is None:
        return _chk(STATUS_WARN, f"could not list pull requests to inspect {gate_context} commit statuses for {slug}", {"gate_publisher": gate_publisher, **pulls_detail}, f"Verify the active GitHub token can read pull requests and commit statuses for `{slug}`.")
    open_prs = [pr for pr in pulls if isinstance(pr, Mapping) and str(pr.get("state") or "open").lower() == "open" and _SHA40_RE.fullmatch(str(((pr.get("head") or {}).get("sha")) or "").strip().lower())]
    refs = list(dict.fromkeys(str(((pr.get("head") or {}).get("sha")) or "").strip().lower() for pr in ([pr for pr in open_prs if not pr.get("draft")] + [pr for pr in open_prs if pr.get("draft")])[:5])) or [urllib.parse.quote(default_branch, safe="")]
    eff_pub, eff_src = (gate_publisher or eff_known_pub), (publisher_source if gate_publisher is not None else eff_known_src)
    def _mismatch_check(inspected: list[str]) -> DoctorCheck | None:
        base_m = {"gate_publisher": gate_publisher, "publisher_source": publisher_source, "observed_creators": sorted(all_writers), "inspected_refs": inspected}
        if eff_pub == "cloud_app" and all_actions:
            return _chk(STATUS_FAIL, f"{slug} sets gate.publisher=cloud_app but Actions Gate wrote {gate_context} ({', '.join(sorted(all_actions))})", {**base_m, "gate_publisher": "cloud_app", "publisher_source": eff_src, "cloud_gate_active": bool(all_cloud), "dual_writer_detected": False, "mixed_rollout_detected": bool(all_cloud), "publisher_mismatch": True, "owner_action": True, "owner_action_kind": "gate_publisher_mismatch"}, "Ensure all active PRs defer Actions Gate to Hosted Cloud Gate (`code-mower-gate-reusable.yml@v1.14.0+`) and re-run on affected PR heads.")
        if eff_pub == "actions" and all_cloud:
            return _chk(STATUS_FAIL, f"{slug} sets gate.publisher=actions but {gate_context} was written by Hosted Cloud Gate ({', '.join(sorted(all_cloud))})", {**base_m, "gate_publisher": "actions", "publisher_source": eff_src, "dual_writer_detected": False, "publisher_mismatch": True, "owner_action": True, "owner_action_kind": "gate_publisher_mismatch"}, "Set `gate.publisher: cloud_app` in `code-mower.yml` (or `CODE_MOWER_GATE_PUBLISHER=cloud_app`), or disable Hosted Cloud Gate for this repository.")
        if all_actions and all_cloud:
            return _chk(STATUS_FAIL, f"{slug} detected mixed Actions Gate and Hosted Cloud Gate writers for {gate_context} ({', '.join(sorted(all_actions | all_cloud))})", {**base_m, "cloud_gate_active": True, "dual_writer_detected": False, "mixed_rollout_detected": True, "publisher_mismatch": True, "owner_action": True, "owner_action_kind": "gate_publisher_mismatch"}, "Enforce a single writer for `code-mower/gate` across all open PRs.")
        return None
    ctx_low, all_writers, all_actions, all_cloud = gate_context.strip().lower(), set(), set(), set()
    for idx, ref in enumerate(refs):
        statuses, status_detail = _github_api_list(gh_path, f"repos/{slug}/commits/{ref}/statuses?per_page=100", http_timeout=http_timeout)
        if statuses is None:
            if (mm := _mismatch_check(refs[:idx])) is not None: return mm  # noqa: E701
            return _chk(STATUS_WARN, f"could not inspect {gate_context} commit statuses on {ref[:12]} for {slug}", {"gate_publisher": gate_publisher, "failed_ref": ref, **status_detail}, f"Verify the active GitHub token can read commit statuses for `{slug}`.")
        rows = [(login, is_act, (not is_act and (login in _HOSTED_CLOUD_GATE_BOTS or (login.endswith("[bot]") and "code-mower" in login and any(k in login for k in ("gate", "cloud", "app"))) or (isinstance(config, Mapping) and isinstance(surf := config.get("owner_surface"), Mapping) and isinstance(gid := surf.get("gate_app_id"), int) and isinstance(item.get("app"), Mapping) and item["app"].get("id") == gid)))) for item in statuses if isinstance(item, Mapping) and str(item.get("context") or "").strip().lower() == ctx_low and isinstance(creator := item.get("creator"), Mapping) and (login := str(creator.get("login") or "").strip().lower()) and ((is_act := _is_actions_gate_status(item, login)) or True)]
        ref_writers, ref_actions, ref_non_actions = {r[0] for r in rows}, {r[0] for r in rows if r[1]}, {r[0] for r in rows if not r[1]}
        all_writers, all_actions, all_cloud = all_writers | ref_writers, all_actions | ref_actions, all_cloud | {r[0] for r in rows if r[2]}
        if len(ref_writers) > 1 or (ref_actions and ref_non_actions):
            return _chk(STATUS_FAIL, f"{slug} detected dual writers for {gate_context} on {ref[:12]}: {', '.join(sorted(ref_writers))}", {"gate_publisher": gate_publisher, "publisher_source": publisher_source, "observed_creators": sorted(ref_writers), "inspected_refs": refs[: idx + 1], "dual_writer_detected": True, "collision_ref": ref, "bot_creators": sorted(ref_writers), "mixed_actions_and_app_writers": bool(ref_actions and ref_non_actions), "owner_action": True, "owner_action_kind": "gate_dual_writer"}, "Enforce a single writer for `code-mower/gate`: set `gate.publisher: cloud_app` in `code-mower.yml` (or `CODE_MOWER_GATE_PUBLISHER=cloud_app`) when Hosted Cloud Gate is active, or disable Hosted Cloud Gate when using Actions Gate (push a new commit after cutover if this SHA predates the switch).")
    if (mm := _mismatch_check(refs)) is not None:
        return mm
    base = {"gate_publisher": gate_publisher, "publisher_source": publisher_source, "observed_creators": sorted(all_writers), "inspected_refs": refs}
    if eff_pub == "cloud_app" and not all_cloud:
        return _chk(STATUS_FAIL, f"{slug} sets gate.publisher=cloud_app without an active Hosted Cloud Gate writer for {gate_context}", {**base, "gate_publisher": "cloud_app", "publisher_source": eff_src, "cloud_gate_active": False, "owner_action": True, "owner_action_kind": "cloud_gate_inactive"}, "Verify the Hosted Cloud Gate GitHub App is installed and actively publishing `code-mower/gate` for this repository, or set `gate.publisher: actions` in `code-mower.yml`.")
    if unreadable_var is not None or dynamic_pub or unreadable_workflows or unknown_gate_publisher:
        msg = (
            f"could not inspect .github/workflows for {slug}; cannot statically confirm effective publisher"
            if unreadable_workflows
            else (
                f"could not verify effective gate publisher for {slug}"
                if unknown_gate_publisher
                else (f"could not read CODE_MOWER_GATE_PUBLISHER variable for {slug}" if unreadable_var is not None else f"{slug} uses a dynamic workflow expression for gate_publisher; cannot statically confirm effective publisher")
            )
        )
        return _chk(STATUS_WARN, msg, {**base, **(unreadable_var or {})}, "Ensure `.github/workflows` is readable and non-symlinked, or verify `CODE_MOWER_GATE_PUBLISHER` / `gate_publisher` manually.")
    if gate_publisher == "cloud_app":
        return _chk(STATUS_PASS, f"{slug} single-writer gate verified (publisher=cloud_app, writer={', '.join(sorted(all_cloud))})", {**base, "cloud_gate_active": True, "dual_writer_detected": False})
    return _chk(STATUS_PASS, f"{slug} single-writer gate verified (publisher=actions)" if all_writers else f"{slug} no {gate_context} statuses observed yet (publisher=actions)", {**base, "dual_writer_detected": False})

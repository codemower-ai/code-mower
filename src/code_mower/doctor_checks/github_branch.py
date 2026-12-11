"""GitHub branch protection doctor checks."""

from __future__ import annotations

import json
import re
import urllib.parse
from typing import Any, Mapping

from .common import DoctorCheck, STATUS_FAIL, STATUS_PASS, STATUS_WARN
from .github_api import _github_api_json, _github_api_patch_json

GITHUB_ACTIONS_APP_ID = 15368
ANY_SOURCE_PATCH_APP_ID = -1
DEFAULT_GATE_STATUS_CONTEXT = "code-mower/gate"


def validate_gate_app_id(
    value: Any,
    *,
    label: str = "gate_app_id",
    allow_numeric_string: bool = False,
) -> tuple[int | None, str | None]:
    if value is None:
        return None, None
    if isinstance(value, bool):
        return None, f"invalid {label} {value!r}; must be a positive GitHub App ID other than {GITHUB_ACTIONS_APP_ID} (GitHub Actions)"
    if isinstance(value, int):
        parsed = value
    elif allow_numeric_string and isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        parsed = int(value.strip())
    else:
        return None, f"invalid {label} {value!r}; must be a positive GitHub App ID integer"
    if parsed <= 0 or parsed == GITHUB_ACTIONS_APP_ID:
        return None, f"invalid {label} {parsed}; must be a positive GitHub App ID other than {GITHUB_ACTIONS_APP_ID} (GitHub Actions)"
    return parsed, None


def build_required_status_checks_patch(
    required_checks: Mapping[str, Any],
    *,
    required_status_context: str,
    target_app_id: int | None = None,
) -> dict[str, Any]:
    strict = required_checks.get("strict")
    if not isinstance(strict, bool):
        raise ValueError("required_status_checks.strict must be a boolean")
    validated_target, target_error = validate_gate_app_id(target_app_id, label="target_app_id")
    if target_error is not None:
        raise ValueError(target_error)
    effective_target = ANY_SOURCE_PATCH_APP_ID if validated_target is None else validated_target
    patched: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, Any]] = set()
    seen_contexts: set[str] = set()
    for check in required_checks.get("checks") or []:
        if isinstance(check, Mapping) and (ctx := str(check.get("context") or "")):
            raw_app_id = check.get("app_id")
            preserved_app_id = ANY_SOURCE_PATCH_APP_ID if raw_app_id is None else raw_app_id
            app_id = effective_target if ctx == required_status_context else preserved_app_id
            pair = (ctx, app_id)
            seen_contexts.add(ctx)
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                patched.append({"context": ctx, "app_id": app_id})
    for item in required_checks.get("contexts") or []:
        if (ctx := str(item)) and ctx not in seen_contexts:
            app_id = effective_target if ctx == required_status_context else ANY_SOURCE_PATCH_APP_ID
            seen_contexts.add(ctx)
            seen_pairs.add((ctx, app_id))
            patched.append({"context": ctx, "app_id": app_id})
    return {"strict": strict, "checks": patched}


def check_branch_protection(
    *,
    gh_path: str,
    slug: str,
    default_branch: str,
    http_timeout: int,
    required_status_context: str | None = None,
    adoption: bool = False,
    github_app_configured: bool = False,
    github_app_secrets_present: bool = False,
    gate_app_id: int | None = None,
    fix_branch_protection: bool = False,
    dry_run: bool = False,
) -> DoctorCheck:
    validated_gate_app_id, gate_app_id_error = validate_gate_app_id(gate_app_id)
    if gate_app_id_error is not None:
        return DoctorCheck(
            name="github.branch_protection",
            status=STATUS_FAIL,
            message=f"{slug}@{default_branch} aborted branch protection check: {gate_app_id_error}",
            detail={
                "repo": slug,
                "default_branch": default_branch,
                "invalid_gate_app_id": True,
                "fix_aborted": bool(fix_branch_protection),
            },
            remediation=(
                f"Pass a positive GitHub App ID other than {GITHUB_ACTIONS_APP_ID}, "
                "or omit `gate_app_id` to allow Any source."
            ),
        )
    gate_app_id = validated_gate_app_id
    if (fix_branch_protection or gate_app_id is not None) and not (required_status_context or "").strip():
        required_status_context = DEFAULT_GATE_STATUS_CONTEXT
    encoded_branch = urllib.parse.quote(default_branch, safe="")
    protection_payload, protection_detail = _github_api_json(
        gh_path,
        f"repos/{slug}/branches/{encoded_branch}/protection",
        http_timeout=http_timeout,
    )
    if protection_payload is None:
        return DoctorCheck(
            name="github.branch_protection",
            status=STATUS_FAIL if fix_branch_protection else STATUS_WARN,
            message=f"could not confirm branch protection for {slug}@{default_branch}",
            detail={
                "repo": slug,
                "default_branch": default_branch,
                **({"fix_aborted": True} if fix_branch_protection else {}),
                **protection_detail,
            },
            remediation=(
                "Before enabling autonomous merge, protect the default branch "
                "and make required checks explicit."
            ),
        )

    required_checks = protection_payload.get("required_status_checks")
    contexts: list[str] = []
    check_bindings: list[dict[str, object]] = []
    if isinstance(required_checks, Mapping):
        raw_contexts = required_checks.get("contexts")
        if isinstance(raw_contexts, list):
            contexts.extend(str(item) for item in raw_contexts)
        raw_checks = required_checks.get("checks")
        if isinstance(raw_checks, list):
            for check in raw_checks:
                if isinstance(check, Mapping) and check.get("context"):
                    context = str(check["context"])
                    contexts.append(context)
                    check_bindings.append(
                        {"context": context, "app_id": check.get("app_id")}
                    )
    contexts = list(dict.fromkeys(contexts))
    gate_bindings = [b for b in check_bindings if b.get("context") == required_status_context]
    wrong_gate_bindings = [
        binding
        for binding in gate_bindings
        if binding.get("app_id") == GITHUB_ACTIONS_APP_ID
        or (gate_app_id is None and binding.get("app_id") is not None)
        or (gate_app_id is not None and binding.get("app_id") != gate_app_id)
    ]
    if required_status_context and gate_app_id is not None and required_status_context in contexts and not gate_bindings:
        wrong_gate_bindings.append({"context": required_status_context, "app_id": None})
    if required_status_context and wrong_gate_bindings:
        app_ids = sorted({str(b.get("app_id")) for b in wrong_gate_bindings if b.get("app_id") is not None})
        actions_locked = str(GITHUB_ACTIONS_APP_ID) in app_ids
        github_app_deadlock = actions_locked and github_app_configured
        source_description = "GitHub Actions" if actions_locked else ("a specific GitHub App" if app_ids else "Any source")
        expected_label = "Any source" if gate_app_id is None else f"GitHub App {gate_app_id}"
        patch_endpoint = f"repos/{slug}/branches/{encoded_branch}/protection/required_status_checks"
        target_label = "Any source (app_id: null)" if gate_app_id is None else f"GitHub App {gate_app_id}"
        fix_flag = f"--fix-branch-protection --gate-app-id {gate_app_id}" if gate_app_id is not None else "--fix-branch-protection"
        if fix_branch_protection and isinstance(required_checks, Mapping):
            base_detail = {"repo": slug, "default_branch": default_branch, "patch_endpoint": patch_endpoint, "required_status_context": required_status_context}
            if not isinstance(required_checks.get("strict"), bool):
                return DoctorCheck(
                    name="github.branch_protection",
                    status=STATUS_FAIL,
                    message=f"{slug}@{default_branch} aborted branch protection repair: required_status_checks.strict is missing or not a boolean",
                    detail={**base_detail, "fix_aborted": True, "reason": "strict_mode_unknown"},
                    remediation=f"Inspect `{patch_endpoint}` to confirm the `strict` setting before patching `{required_status_context}`.",
                )
            patch_payload = build_required_status_checks_patch(required_checks, required_status_context=required_status_context, target_app_id=gate_app_id)
            if dry_run:
                payload_preview = json.dumps(patch_payload, sort_keys=True)
                dry_run_status = STATUS_FAIL if (github_app_deadlock or not adoption) else STATUS_WARN
                return DoctorCheck(
                    name="github.branch_protection",
                    status=dry_run_status,
                    message=f"dry-run: would PATCH {patch_endpoint} to rebind {required_status_context} to {target_label}: {payload_preview}",
                    detail={
                        **base_detail,
                        "dry_run": True,
                        "owner_action": dry_run_status == STATUS_WARN,
                        "owner_action_kind": "branch_protection_gate_binding",
                        "planned_patch": patch_payload,
                        "github_app_deadlock": github_app_deadlock,
                    },
                    remediation=f"Rerun with `{fix_flag}` without `--dry-run` to apply PATCH `{patch_endpoint}`.",
                )
            patched, patch_detail = _github_api_patch_json(gh_path, patch_endpoint, payload=patch_payload, http_timeout=http_timeout)
            if patched is not None:
                verified_doc: Mapping[str, Any] = patched
                if not isinstance(patched.get("checks"), list) or "strict" not in patched:
                    refreshed, _ = _github_api_json(gh_path, patch_endpoint, http_timeout=http_timeout)
                    if isinstance(refreshed, Mapping):
                        verified_doc = refreshed
                result_checks = verified_doc.get("checks")
                verified_strict = verified_doc.get("strict")
                verified_bindings = [
                    {"context": str(c["context"]), "app_id": c.get("app_id")}
                    for c in (result_checks if isinstance(result_checks, list) else ())
                    if isinstance(c, Mapping) and c.get("context")
                ]
                expected_pairs = {
                    (str(c["context"]), None if c.get("app_id") == ANY_SOURCE_PATCH_APP_ID else c.get("app_id"))
                    for c in patch_payload["checks"]
                }
                actual_pairs = {(str(b["context"]), b["app_id"]) for b in verified_bindings}
                if (
                    isinstance(verified_strict, bool)
                    and verified_strict == patch_payload["strict"]
                    and len(verified_bindings) == len(patch_payload["checks"])
                    and actual_pairs == expected_pairs
                ):
                    return DoctorCheck(
                        name="github.branch_protection",
                        status=STATUS_PASS,
                        message=f"{slug}@{default_branch} updated {required_status_context} binding to {target_label}",
                        detail={**base_detail, "fixed": True, "strict": verified_strict, "required_status_contexts": [str(b["context"]) for b in verified_bindings], "required_status_check_count": len(verified_bindings), "required_status_check_bindings": verified_bindings},
                    )
                return DoctorCheck(
                    name="github.branch_protection",
                    status=STATUS_FAIL,
                    message=f"PATCH succeeded for {slug}@{default_branch} but resulting checks or strict setting did not verify",
                    detail={**base_detail, "fix_attempted": True, "verified": False, "strict": verified_strict, "required_status_check_bindings": verified_bindings, "planned_patch": patch_payload},
                    remediation=f"Inspect `{patch_endpoint}` and verify `strict` and all required checks match the planned PATCH.",
                )
            return DoctorCheck(
                name="github.branch_protection",
                status=STATUS_FAIL,
                message=f"failed to patch {required_status_context} branch protection binding for {slug}@{default_branch}",
                detail={**base_detail, "fix_attempted": True, "fix_error": patch_detail, "planned_patch": patch_payload},
                remediation=f"Ensure `gh auth` has admin permission, then PATCH `{patch_endpoint}` so `{required_status_context}` uses {target_label}.",
            )

        status = STATUS_FAIL if github_app_deadlock else (STATUS_WARN if adoption else STATUS_FAIL)
        promotion_todo = adoption and not github_app_deadlock
        message = (
            f"{slug}@{default_branch} locks {required_status_context} to GitHub Actions (app_id={GITHUB_ACTIONS_APP_ID}), deadlocking commit statuses posted by the configured GitHub App"
            if github_app_deadlock
            else f"{slug}@{default_branch} requires {required_status_context} from {source_description} instead of {expected_label}"
        )
        if gate_app_id is not None:
            remediation = (
                f"`app_id={GITHUB_ACTIONS_APP_ID}` deadlocks commit statuses posted by the GitHub App; bind `{required_status_context}` to GitHub App {gate_app_id} (`app_id: {gate_app_id}`). Run `code-mower doctor --adoption --repo {slug} {fix_flag}` or PATCH `{patch_endpoint}`."
                if github_app_deadlock
                else f"Rebind `{required_status_context}` in branch protection to GitHub App {gate_app_id} (`app_id: {gate_app_id}`), not {source_description}. Run `code-mower doctor --adoption --repo {slug} {fix_flag}` or PATCH `{patch_endpoint}`."
            )
        else:
            remediation = (
                f"`app_id={GITHUB_ACTIONS_APP_ID}` deadlocks commit statuses posted by the GitHub App; `{required_status_context}` requires Any source (`app_id: null`) or the exact Gate App ID. Run `code-mower doctor --adoption --repo {slug} {fix_flag}` or PATCH `{patch_endpoint}`."
                if github_app_deadlock
                else (
                    f"GitHub App secrets are present on {slug}; if the deployed gate uses the GitHub App, `app_id={GITHUB_ACTIONS_APP_ID}` will deadlock merges. Rebind `{required_status_context}` to Any source (`app_id: null`) with `code-mower doctor --adoption --repo {slug} {fix_flag}` or PATCH `{patch_endpoint}`."
                    if actions_locked and github_app_secrets_present
                    else f"Rebind `{required_status_context}` in branch protection to Any source, not {source_description}. In the API response, the `checks[]` entry for `{required_status_context}` should have `app_id: null`; `app_id: 15368` means GitHub is evaluating the Actions job check-run instead of the Code Mower commit status."
                )
            )
        return DoctorCheck(
            name="github.branch_protection",
            status=status,
            message=message,
            detail={
                "repo": slug,
                "default_branch": default_branch,
                "patch_endpoint": patch_endpoint,
                "promotion_todo": promotion_todo,
                "promotion_todo_kind": "branch_protection_gate_binding",
                "owner_action_kind": "branch_protection_gate_binding",
                "github_app_configured": github_app_configured,
                "github_app_secrets_present": github_app_secrets_present,
                "github_app_deadlock": github_app_deadlock,
                "required_status_context": required_status_context,
                "required_status_contexts": contexts,
                "required_status_check_count": len(contexts),
                "required_status_check_bindings": check_bindings,
            },
            remediation=remediation,
        )
    if required_status_context and required_status_context not in contexts:
        expected_source = (
            f"GitHub App {gate_app_id} (`app_id: {gate_app_id}`)"
            if gate_app_id is not None
            else "Any source"
        )
        return DoctorCheck(
            name="github.branch_protection",
            status=STATUS_FAIL if fix_branch_protection else STATUS_WARN,
            message=(
                f"{slug}@{default_branch} does not require {required_status_context}"
                + (" (aborted --fix-branch-protection)" if fix_branch_protection else "")
            ),
            detail={
                "repo": slug,
                "default_branch": default_branch,
                "patch_endpoint": f"repos/{slug}/branches/{encoded_branch}/protection/required_status_checks",
                "promotion_todo": adoption and not fix_branch_protection,
                "promotion_todo_kind": "branch_protection_gate_requirement",
                "owner_action_kind": "branch_protection_gate_requirement",
                **({"fix_aborted": True} if fix_branch_protection else {}),
                "required_status_context": required_status_context,
                "required_status_check_count": len(contexts),
                "required_status_contexts": contexts,
            },
            remediation=(
                "Require the generated Code Mower gate status before enabling "
                "unattended merge. Inspect existing checks with "
                f"`gh api repos/{slug}/branches/{encoded_branch}/protection/required_status_checks`, "
                "then PATCH that endpoint with all existing contexts plus "
                f"`{required_status_context}` from {expected_source}."
            ),
        )
    return DoctorCheck(
        name="github.branch_protection",
        status=STATUS_PASS,
        message=(
            f"{slug}@{default_branch} requires {required_status_context}"
            if required_status_context
            else f"{slug}@{default_branch} branch protection is inspectable"
        ),
        detail={
            "repo": slug,
            "default_branch": default_branch,
            "required_status_check_count": len(contexts),
            "required_status_contexts": contexts,
            "required_status_check_bindings": check_bindings,
        },
    )

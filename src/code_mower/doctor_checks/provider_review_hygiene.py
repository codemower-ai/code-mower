"""Review-hygiene checks for merge-authority provider lanes."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping

from .common import (
    DoctorCheck,
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_SKIP,
    STATUS_WARN,
    as_sequence,
)


def _is_parsed_gate_publisher(text: str) -> bool:
    from .. import agent_rules as cm_agent_rules
    try:
        if cm_agent_rules.detect_thin_gate_caller(text) is not None:
            return True
    except ValueError:
        return True
    try:
        import yaml
        parsed = yaml.safe_load(text)
    except Exception:
        return False
    jobs = parsed.get("jobs") if isinstance(parsed, Mapping) else None
    if not isinstance(jobs, Mapping):
        return False
    write_verbs = ("-X POST", "-XPOST", "--method POST", "--method=POST", "createCommitStatus", '"POST"', "'POST'")
    gate_ctx_re = re.compile(r"(?:^|[^A-Za-z0-9_./-])(?:code-mower/gate|CODE_MOWER_GATE_CONTEXT)(?:$|[^A-Za-z0-9_./-])")
    for job in jobs.values():
        if not isinstance(job, Mapping) or cm_agent_rules._is_disabled_gha_if(job.get("if")):
            continue
        for step in job.get("steps") if isinstance(job.get("steps"), list) else ():
            if not isinstance(step, Mapping) or cm_agent_rules._is_disabled_gha_if(step.get("if")):
                continue
            run_text = step.get("run")
            if not isinstance(run_text, str):
                continue
            active_lines = "\n".join(ln for ln in run_text.splitlines() if not ln.lstrip().startswith("#"))
            for cmd in re.split(r"(?:\r?\n|&&|\|\||;)", re.sub(r"\\\r?\n", " ", active_lines)):
                if "/statuses/" in cmd and gate_ctx_re.search(cmd):
                    explicit_post = any(v in cmd for v in write_verbs)
                    gh_post = "gh api" in cmd and not any(g in cmd for g in ("-X GET", "-XGET", "--method GET", "--method=GET")) and any(f in cmd for f in (" -f ", " -f\"", " -f'", " -F ", " -F\"", " -F'", "--field", "--raw-field", "--input"))
                    curl_post = "curl " in cmd and not any(g in cmd for g in ("-X GET", "-XGET", "--request GET", " -G ")) and any(f in cmd for f in (" -d ", " -d'", " -d\"", "--data", "--json"))
                    if explicit_post or gh_post or curl_post:
                        return True
    return False


def _inspect_gate_workflows(repo_root: Path) -> tuple[list[str], list[str]]:
    from .. import agent_rules as cm_agent_rules
    if (repo_root / ".github").is_symlink() or (repo_root / ".github" / "workflows").is_symlink():
        return [], []
    found, unreadable = [], []
    for rel in (*cm_agent_rules.GATE_WORKFLOW_RELPATHS, *cm_agent_rules.THIN_WORKFLOW_RELPATHS):
        path = repo_root / rel
        if path.is_symlink() or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            unreadable.append(rel)
            continue
        if _is_parsed_gate_publisher(text):
            found.append(rel)
    return found, unreadable


def check_review_hygiene(
    lane_id: str,
    lane: Mapping[str, Any],
    *,
    effective_lane: Mapping[str, Any] | None = None,
    repo_root: Path | None = None,
    missing_workflow_is_warning: bool = False,
    shareable: bool = False,
    profile_id: str | None = None,
    config: Mapping[str, Any] | None = None,
) -> DoctorCheck:
    """Verify that merge-authority lanes have stale terminal-label protection."""

    merge_authority_lane = effective_lane if effective_lane is not None else lane
    if not bool(merge_authority_lane.get("merge_authority", False)):
        return DoctorCheck(
            name="provider.review_hygiene",
            status=STATUS_SKIP,
            lane=lane_id,
            message="lane is not merge authority; stale terminal-label guard is optional",
        )
    unreadable_workflows: list[str] = []
    if repo_root is not None:
        gate_workflows, unreadable_workflows = _inspect_gate_workflows(repo_root)
        if len(gate_workflows) > 1:
            return DoctorCheck(name="provider.review_hygiene", status=STATUS_FAIL, lane=lane_id, message="competing Code Mower gate workflows are co-installed: " + ", ".join(gate_workflows), detail={"merge_authority": True, "competing_gate_workflows": gate_workflows}, remediation="Remove duplicate gate workflows so only one workflow publishes code-mower/gate.")

    def _with_unreadable_warning(check: DoctorCheck) -> DoctorCheck:
        if check.status != STATUS_PASS or not unreadable_workflows:
            return check
        return DoctorCheck(name="provider.review_hygiene", status=STATUS_WARN, lane=lane_id, message="unable to read candidate gate workflow file(s) to verify competing publishers: " + ", ".join(unreadable_workflows), detail={**(check.detail or {}), "merge_authority": True, "unreadable_gate_workflows": unreadable_workflows}, remediation="Restore readable UTF-8 permissions/contents on the candidate gate workflow file(s), then rerun doctor.")

    thin_prof = config.get("profiles").get("thin") if profile_id is None and isinstance(config, Mapping) and isinstance(config.get("profiles"), Mapping) else None
    if (profile_id == "thin" or (profile_id is None and isinstance(thin_prof, Mapping) and isinstance(thin_prof.get("lanes"), (list, tuple)) and lane_id in thin_prof["lanes"])) and repo_root is not None:
        from .. import agent_rules as cm_agent_rules
        try:
            det = cm_agent_rules.detect_thin_gate_caller_in_repo(repo_root)
        except ValueError:
            det = None
        if det and det.get("lane_profile") == "thin" and bool(det.get("runtime_ref")) and bool(det.get("has_required_triggers")) and det.get("job_if") == cm_agent_rules._STD_GATE_JOB_IF_SIMPLE and not any(det.get(k) for k in ("invalid_secrets", "invalid_author_inputs", "invalid_permissions", "invalid_job_if", "invalid_workflow_run_workflows", "invalid_lane_profile", "invalid_policy_profile")):
            return _with_unreadable_warning(DoctorCheck(name="provider.review_hygiene", status=STATUS_PASS, lane=lane_id, message="thin profile uses reusable gate revision-bound verdict verification", detail={"merge_authority": True, "thin_gate_caller": True}))

    review_hygiene = lane.get("review_hygiene")
    if not isinstance(review_hygiene, Mapping):
        review_hygiene = {}

    workflow = str(review_hygiene.get("workflow") or "").strip()
    token_env = str(review_hygiene.get("token_env") or "").strip()
    dispatch_workflow = str(review_hygiene.get("dispatch_workflow") or "").strip()
    trusted_authors = tuple(str(author) for author in as_sequence(review_hygiene.get("trusted_authors", [])))
    missing: list[str] = []
    if not workflow:
        missing.append("workflow")
    if not token_env:
        missing.append("token_env")

    detail = {
        "workflow": workflow,
        "token_env": token_env,
        "dispatch_workflow": dispatch_workflow,
        "trusted_authors": list(trusted_authors),
        "merge_authority": True,
    }

    if missing:
        return DoctorCheck(
            name="provider.review_hygiene",
            status=STATUS_FAIL,
            lane=lane_id,
            message=(
                "merge-authority lane is missing stale terminal-label guard config: "
                + ", ".join(missing)
            ),
            detail={**detail, "missing": missing},
            remediation=(
                "Add review_hygiene.workflow and review_hygiene.token_env to this "
                "lane, or regenerate workflows with `code-mower init --easy --apply`."
            ),
        )

    if token_env != "GITHUB_TOKEN":
        return DoctorCheck(
            name="provider.review_hygiene",
            status=STATUS_FAIL,
            lane=lane_id,
            message=(
                "merge-authority lane uses unsupported stale terminal-label token_env: "
                f"{token_env}"
            ),
            detail={**detail, "supported_token_env": "GITHUB_TOKEN"},
            remediation=(
                "Use review_hygiene.token_env: GITHUB_TOKEN, or update the generated "
                "clear-stale workflow template before relying on a custom token."
            ),
        )

    if repo_root is None:
        return DoctorCheck(
            name="provider.review_hygiene",
            status=STATUS_WARN,
            lane=lane_id,
            message=(
                "stale terminal-label guard is configured, but workflow file "
                f"presence was not verified: {workflow}"
            ),
            detail={**detail, "workflow_exists": None},
            remediation=(
                "Run doctor from the repository root after applying generated "
                "workflows, or pass the repository code-mower.yml so doctor can "
                "verify the workflow file before promotion."
            ),
        )

    workflow_path = Path(workflow)
    if not workflow_path.is_absolute():
        workflow_path = repo_root / workflow_path
    if not workflow_path.is_file():
        status = STATUS_WARN if missing_workflow_is_warning else STATUS_FAIL
        message = (
            "starter config names stale terminal-label workflow, but it is not "
            f"present in this checkout yet: {workflow}"
            if missing_workflow_is_warning
            else "merge-authority lane stale terminal-label workflow is "
            f"configured but missing from the repo: {workflow}"
        )
        remediation = (
            "This is expected before generated workflows are applied. Run "
            "`code-mower init --easy --apply` from the repository root, review "
            "and commit the generated clear-stale workflow, then rerun doctor."
            if missing_workflow_is_warning
            else "Run `code-mower init --easy --apply` from the repository "
            "root, commit the generated clear-stale workflow, then rerun "
            "doctor before relying on this lane as merge authority."
        )
        missing_detail = {
            **detail,
            "workflow_exists": False,
            "missing_workflow_is_warning": missing_workflow_is_warning,
        }
        if not shareable:
            missing_detail["workflow_path"] = str(workflow_path)
        return DoctorCheck(
            name="provider.review_hygiene",
            status=status,
            lane=lane_id,
            message=message,
            detail=missing_detail,
            remediation=remediation,
        )
    detail = {
        **detail,
        "workflow_exists": True,
    }
    if not shareable:
        detail["workflow_path"] = str(workflow_path)

    return _with_unreadable_warning(
        DoctorCheck(
            name="provider.review_hygiene",
            status=STATUS_PASS,
            lane=lane_id,
            message=f"stale terminal-label guard configured via {workflow}",
            detail=detail,
        )
    )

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


_CANONICAL_REUSABLE_GATE_PREFIX = "codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@"
_RELEASE_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)\Z")
_SHA40_RE = re.compile(r"^[0-9a-f]{40}\Z", re.IGNORECASE)
_GATE_CTX_RE = re.compile(r"(?:^|[^A-Za-z0-9_./-])(?:code-mower/gate|CODE_MOWER_GATE_CONTEXT)(?:$|[^A-Za-z0-9_./-])")
_JS_STATUS_CALL_RE = re.compile(r"\b(createCommitStatus|request|fetch)\s*\(")
_JS_GATE_CTX_ARG_RE = re.compile(
    r"""(?:['"]context['"]|\bcontext)\s*:\s*(?:['"`]code-mower/gate['"`]|process\.env\.CODE_MOWER_GATE_CONTEXT\b)"""
)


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


def _has_direct_gate_status_post(parsed: Any) -> bool:
    jobs = parsed.get("jobs") if isinstance(parsed, Mapping) else None
    if not isinstance(jobs, Mapping):
        return False
    write_verbs = ("-X POST", "-XPOST", "--method POST", "--method=POST", "createCommitStatus", '"POST"', "'POST'")
    for job in jobs.values():
        if not isinstance(job, Mapping) or _is_disabled_gha_if(job.get("if")):
            continue
        for step in job.get("steps") if isinstance(job.get("steps"), list) else ():
            if not isinstance(step, Mapping) or _is_disabled_gha_if(step.get("if")):
                continue
            run_text = step.get("run")
            if not isinstance(run_text, str):
                continue
            active_lines = "\n".join(ln for ln in run_text.splitlines() if not ln.lstrip().startswith("#"))
            for cmd in re.split(r"(?:\r?\n|&&|\|\||;)", re.sub(r"\\\r?\n", " ", active_lines)):
                if "/statuses/" in cmd and _GATE_CTX_RE.search(cmd):
                    explicit_post = any(v in cmd for v in write_verbs)
                    gh_post = "gh api" in cmd and not any(g in cmd for g in ("-X GET", "-XGET", "--method GET", "--method=GET")) and any(f in cmd for f in (" -f ", " -f\"", " -f'", " -F ", " -F\"", " -F'", "--field", "--raw-field", "--input"))
                    curl_post = "curl " in cmd and not any(g in cmd for g in ("-X GET", "-XGET", "--request GET", " -G ")) and any(f in cmd for f in (" -d ", " -d'", " -d\"", "--data", "--json"))
                    if explicit_post or gh_post or curl_post:
                        return True
    return False


def _iter_js_call_args(script: str) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []
    n = len(script)
    for match in _JS_STATUS_CALL_RE.finditer(script):
        name, idx, depth, quote = match.group(1), match.end(), 1, ""
        start = idx
        while idx < n and depth > 0:
            ch = script[idx]
            if quote:
                if ch == "\\" and idx + 1 < n:
                    idx += 2
                    continue
                if ch == quote:
                    quote = ""
            elif ch in ("'", '"', "`"):
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
            idx += 1
        calls.append((name, script[start:idx]))
    return calls


def _classify_github_script_status_api(parsed: Any) -> str | None:
    jobs = parsed.get("jobs") if isinstance(parsed, Mapping) else None
    if not isinstance(jobs, Mapping):
        return None
    saw_unverified = False
    for job in jobs.values():
        if not isinstance(job, Mapping) or _is_disabled_gha_if(job.get("if")):
            continue
        for step in job.get("steps") if isinstance(job.get("steps"), list) else ():
            if not isinstance(step, Mapping) or _is_disabled_gha_if(step.get("if")):
                continue
            uses = str(step.get("uses") or "").strip().lower()
            if not uses.startswith("actions/github-script@") and uses != "actions/github-script":
                continue
            script_text = step.get("with").get("script") if isinstance(step.get("with"), Mapping) else None
            if not isinstance(script_text, str):
                continue
            js_active = "\n".join(ln for ln in script_text.splitlines() if not ln.lstrip().startswith("//"))
            if "createCommitStatus" not in js_active and "/statuses/" not in js_active:
                continue
            for name, call_args in _iter_js_call_args(js_active):
                if (name == "createCommitStatus" or "/statuses/" in call_args) and _JS_GATE_CTX_ARG_RE.search(call_args):
                    return "competing"
            saw_unverified = True
    return "unverified" if saw_unverified else None


def _is_parsed_gate_publisher(text: str) -> bool:
    try:
        import yaml
        parsed = yaml.safe_load(text)
    except Exception:
        return False
    jobs = parsed.get("jobs") if isinstance(parsed, Mapping) else None
    if isinstance(jobs, Mapping) and any(
        isinstance(j, Mapping) and not _is_disabled_gha_if(j.get("if")) and "code-mower-gate-reusable.yml" in str(j.get("uses") or "").lower()
        for j in jobs.values()
    ):
        return True
    return _has_direct_gate_status_post(parsed)


def _classify_cloud_app_workflow(rel: str, text: str) -> str:
    from .. import agent_rules as cm_agent_rules
    try:
        import yaml
        parsed = yaml.safe_load(text)
    except Exception:
        return "competing" if rel in (*cm_agent_rules.GATE_WORKFLOW_RELPATHS, *cm_agent_rules.THIN_WORKFLOW_RELPATHS) else "ok"
    if _has_direct_gate_status_post(parsed):
        return "competing"
    js_verdict = _classify_github_script_status_api(parsed)
    if js_verdict == "competing":
        return "competing"
    jobs = parsed.get("jobs") if isinstance(parsed, Mapping) else None
    if not isinstance(jobs, Mapping):
        return "ok"
    enabled_jobs = [j for j in jobs.values() if isinstance(j, Mapping) and not _is_disabled_gha_if(j.get("if"))]
    reusable_jobs = [j for j in enabled_jobs if "code-mower-gate-reusable.yml" in str(j.get("uses") or "").lower()]
    if reusable_jobs:
        needs_verify = False
        for job in reusable_jobs:
            uses_str = str(job.get("uses") or "").strip()
            if not uses_str.lower().startswith(_CANONICAL_REUSABLE_GATE_PREFIX):
                return "competing"
            ref = uses_str[len(_CANONICAL_REUSABLE_GATE_PREFIX) :]
            raw_with = job.get("with")
            if raw_with is not None and not isinstance(raw_with, Mapping):
                return "competing"
            with_map = raw_with if isinstance(raw_with, Mapping) else {}
            raw_pub = with_map.get("gate_publisher")
            if raw_pub is not None and (not isinstance(raw_pub, str) or (raw_pub.strip() and raw_pub.strip() != "cloud_app")):
                return "competing"
            m = _RELEASE_TAG_RE.match(ref)
            if m is not None:
                if (int(m.group(1)), int(m.group(2))) < (1, 14):
                    return "competing"
            elif _SHA40_RE.match(ref):
                needs_verify = True
            else:
                return "competing"
            raw_rr = with_map.get("runtime_ref")
            if raw_rr is not None:
                if not isinstance(raw_rr, str):
                    return "competing"
                rr = raw_rr.strip()
                if rr:
                    rm = _RELEASE_TAG_RE.match(rr)
                    if rm is not None:
                        if (int(rm.group(1)), int(rm.group(2))) < (1, 14):
                            return "competing"
                    elif _SHA40_RE.match(rr):
                        needs_verify = True
                    else:
                        return "competing"
        return "unverified" if (needs_verify or js_verdict == "unverified") else "ok"
    if rel in cm_agent_rules.GATE_WORKFLOW_RELPATHS and enabled_jobs and "Deferred to Hosted Cloud Gate" not in text:
        return "competing"
    return "unverified" if js_verdict == "unverified" else "ok"


def _inspect_cloud_app_gate_workflows(repo_root: Path) -> tuple[list[str], list[str], list[str]]:
    gh_dir = repo_root / ".github"
    wf_dir = gh_dir / "workflows"
    try:
        if gh_dir.is_symlink() or wf_dir.is_symlink():
            return [], [], [".github/workflows"]
        if not wf_dir.exists():
            return [], [], []
        if not wf_dir.is_dir():
            return [], [], [".github/workflows"]
        entries = sorted(wf_dir.iterdir())
    except OSError:
        return [], [], [".github/workflows"]
    competing, unverified, unreadable = [], [], []
    for path in entries:
        if path.suffix.lower() not in {".yml", ".yaml"}:
            continue
        rel = f".github/workflows/{path.name}"
        try:
            if path.is_symlink():
                unreadable.append(rel)
                continue
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            unreadable.append(rel)
            continue
        verdict = _classify_cloud_app_workflow(rel, text)
        if verdict == "competing":
            competing.append(rel)
        elif verdict == "unverified":
            unverified.append(rel)
    return competing, unverified, unreadable


_STD_THIN_GATE_JOB_IF = (
    "(github.event_name != 'pull_request_target' || github.event.pull_request.head.repo.full_name == github.repository) && "
    "(github.event_name != 'issue_comment' || github.event.issue.pull_request)"
)


def _has_valid_thin_reusable_gate(repo_root: Path) -> bool:
    from .. import agent_rules as cm_agent_rules
    try:
        import yaml
    except Exception:
        return False
    if (repo_root / ".github").is_symlink() or (repo_root / ".github" / "workflows").is_symlink():
        return False
    for rel in (*cm_agent_rules.GATE_WORKFLOW_RELPATHS, *cm_agent_rules.THIN_WORKFLOW_RELPATHS):
        p = repo_root / rel
        if p.is_symlink() or not p.is_file():
            continue
        try:
            parsed = yaml.safe_load(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(parsed, Mapping) or not isinstance(jobs := parsed.get("jobs"), Mapping):
            continue
        on_block = parsed.get("on") if "on" in parsed else parsed.get(True)
        if not isinstance(on_block, Mapping) or "pull_request_target" not in on_block:
            continue
        prt = on_block.get("pull_request_target")
        if prt is not None:
            if not isinstance(prt, Mapping):
                continue
            raw_types = prt.get("types")
            if raw_types is not None:
                types_list = [raw_types] if isinstance(raw_types, str) else list(raw_types) if isinstance(raw_types, list) else []
                if not ({"opened", "reopened", "synchronize"} <= {str(t).strip() for t in types_list}):
                    continue
        for job in jobs.values():
            if not isinstance(job, Mapping) or _is_disabled_gha_if(job.get("if")):
                continue
            raw_if = job.get("if")
            if raw_if is not None:
                if not isinstance(raw_if, str):
                    continue
                norm_if = " ".join(raw_if.split())
                if norm_if.startswith("${{") and norm_if.endswith("}}"):
                    norm_if = norm_if[3:-2].strip()
                if norm_if != _STD_THIN_GATE_JOB_IF:
                    continue
            uses = str(job.get("uses") or "").strip()
            if not uses.lower().startswith(_CANONICAL_REUSABLE_GATE_PREFIX):
                continue
            ref = uses[len(_CANONICAL_REUSABLE_GATE_PREFIX) :]
            if not (_RELEASE_TAG_RE.match(ref) or _SHA40_RE.match(ref)):
                continue
            with_map = job.get("with") if isinstance(job.get("with"), Mapping) else {}
            rt = with_map.get("runtime_ref")
            if with_map.get("lane_profile") == "thin" and isinstance(rt, str) and rt.strip() == ref:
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
    gate_publisher: str | None = None
    if config is not None:
        from .. import config as cm_config
        try:
            gate_publisher = cm_config.gate_publisher_from_config(config)
        except ValueError:
            gate_publisher = None

    gate_workflows: list[str] = []
    unverified_workflows: list[str] = []
    unreadable_workflows: list[str] = []
    if repo_root is not None:
        if gate_publisher == "cloud_app":
            gate_workflows, unverified_workflows, unreadable_workflows = _inspect_cloud_app_gate_workflows(repo_root)
        else:
            gate_workflows, unreadable_workflows = _inspect_gate_workflows(repo_root)

    def _with_unreadable_warning(check: DoctorCheck) -> DoctorCheck:
        if check.status != STATUS_PASS or not unreadable_workflows:
            return check
        return DoctorCheck(name="provider.review_hygiene", status=STATUS_WARN, lane=lane_id, message="unable to read candidate gate workflow file(s) to verify competing publishers: " + ", ".join(unreadable_workflows), detail={**(check.detail or {}), "merge_authority": True, "unreadable_gate_workflows": unreadable_workflows}, remediation="Restore readable UTF-8 permissions/contents on the candidate gate workflow file(s), then rerun doctor.")

    if gate_publisher == "cloud_app":
        if gate_workflows:
            return DoctorCheck(
                name="provider.review_hygiene",
                status=STATUS_FAIL,
                lane=lane_id,
                message=(
                    "gate.publisher=cloud_app conflicts with competing Actions "
                    "gate workflow(s): " + ", ".join(gate_workflows)
                ),
                detail={
                    "merge_authority": True,
                    "gate_publisher": "cloud_app",
                    "competing_gate_workflows": gate_workflows,
                },
                remediation=(
                    "Remove the competing Actions gate workflow(s) or switch "
                    "gate.publisher to `actions`, then rerun doctor."
                ),
            )
        if unverified_workflows:
            detail: dict[str, Any] = {
                "merge_authority": True,
                "gate_publisher": "cloud_app",
                "unverified_gate_workflows": unverified_workflows,
            }
            if unreadable_workflows:
                detail["unreadable_gate_workflows"] = unreadable_workflows
            return DoctorCheck(
                name="provider.review_hygiene",
                status=STATUS_WARN,
                lane=lane_id,
                message=(
                    "unable to verify offline whether workflow(s) compete with "
                    "gate.publisher=cloud_app: " + ", ".join(unverified_workflows)
                ),
                detail=detail,
                remediation=(
                    "Pin reusable gate callers to a release tag >= v1.14.0, "
                    "confirm actions/github-script status calls do not target code-mower/gate, "
                    "or verify live writers with `code-mower doctor --github`."
                ),
            )
        return _with_unreadable_warning(
            DoctorCheck(
                name="provider.review_hygiene",
                status=STATUS_PASS,
                lane=lane_id,
                message=(
                    "Hosted Cloud Gate (gate.publisher=cloud_app) handles "
                    "revision-bound verification and stale terminal-label cleanup"
                ),
                detail={"merge_authority": True, "gate_publisher": "cloud_app"},
            )
        )

    if len(gate_workflows) > 1:
        return DoctorCheck(name="provider.review_hygiene", status=STATUS_FAIL, lane=lane_id, message="competing Code Mower gate workflows are co-installed: " + ", ".join(gate_workflows), detail={"merge_authority": True, "competing_gate_workflows": gate_workflows}, remediation="Remove duplicate gate workflows so only one workflow publishes code-mower/gate.")

    thin_prof = config.get("profiles").get("thin") if profile_id is None and isinstance(config, Mapping) and isinstance(config.get("profiles"), Mapping) else None
    if (profile_id == "thin" or (profile_id is None and isinstance(thin_prof, Mapping) and isinstance(thin_prof.get("lanes"), (list, tuple)) and lane_id in thin_prof["lanes"])) and repo_root is not None and _has_valid_thin_reusable_gate(repo_root):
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
                "lane, or migrate to zero-workflow Cloud Gate by generating "
                "`.code-mower/policy.yml` with `code-mower init --preset team --apply`, "
                "preserving custom settings from `code-mower.yml`, and removing "
                "legacy `code-mower.yml` and stale workflows."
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
            "This is expected before generated workflows are applied. For "
            "zero-workflow Cloud Gate, generate `.code-mower/policy.yml` with "
            "`code-mower init --preset team --apply`, preserve custom settings "
            "from `code-mower.yml`, remove legacy `code-mower.yml`, and rerun doctor."
            if missing_workflow_is_warning
            else "Commit the configured clear-stale workflow, or migrate to "
            "zero-workflow Cloud Gate by generating `.code-mower/policy.yml` "
            "with `code-mower init --preset team --apply`, preserving custom "
            "settings from `code-mower.yml`, and removing legacy "
            "`code-mower.yml` and stale workflows."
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

"""Opt-in GitHub-hosted ubuntu-latest cloud audit lane renderer and selector."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

from packaging.version import InvalidVersion, Version
import yaml

from . import __version__, audit_labeler_lib, audit_limits, audit_publication, builder_lineage, vendor_families
from .config import load_config

CLOUD_AUDIT_WORKFLOW_PATH = ".github/workflows/cloud-audit-ubuntu.yml"
CLOUD_AUDIT_WORKFLOW_TEMPLATE = "templates/workflows/cloud-audit-ubuntu.yml.j2"
CLOUD_AUDIT_ENABLED_VAR = "CODE_MOWER_CLOUD_AUDIT_UBUNTU_ENABLED"
CLOUD_AUDIT_DISPATCH_EVENT = "code-mower-cloud-review"
SUPPORTED_CLOUD_LANES: tuple[str, ...] = ("codex", "claude")
MIN_CLOUD_AUDIT_VERSION = Version("1.15.0")
DEFAULT_CLOUD_TIMEOUT_MINUTES, DEFAULT_PYTHON_VERSION = 30, "3.12"
DEFAULT_LANE_META: Mapping[str, Mapping[str, str]] = {
    "codex": {"needs_label": "needs-codex-audit", "secret_env": "OPENAI_API_KEY", "default_model": "", "npm_spec": "@openai/codex@0.169.0"},
    "claude": {"needs_label": "needs-claude-audit", "secret_env": "ANTHROPIC_API_KEY", "default_model": "sonnet", "npm_spec": "@anthropic-ai/claude-code@2.1.332"},
}
_REVIEWER_FLOOR_ACCOUNTS: Mapping[str, tuple[str, ...]] = {"codex": ("chatgpt-codex-connector[bot]", "codex[bot]"), "claude": ("claude[bot]", "claude-code[bot]")}
_VAR_NAME_RE, _PYTHON_VERSION_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$"), re.compile(r"^3\.(?:1[2-9]|[2-9][0-9])(?:\.[0-9]+)?$")
_NPM_SPEC_RE, _MODEL_RE = re.compile(r"^@(?:openai/codex|anthropic-ai/claude-code)@[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?$"), re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")
_WHEEL_SPEC_RE = re.compile(r"^(?:[A-Za-z0-9_./-]+/)?code_mower-([A-Za-z0-9.!+_]+)-[^/\s]+\.whl$")
_GIT_PIN_RE = re.compile(r"^code-mower\s*@\s*git\+https://github\.com/codemower-ai/code-mower\.git@[0-9a-f]{40}$")
_PINNED_USES_RE, _PLACEHOLDER_RE = re.compile(r"^[^@\s]+@[0-9a-f]{40}$"), re.compile(r"__[A-Z0-9_]+__")
_SECRET_ECHO_RE = re.compile(r"\becho\b[^\n]*\$\{?(?:OPENAI_API_KEY|ANTHROPIC_API_KEY|GITHUB_TOKEN|GH_TOKEN)\b")
_RUN_MARKER_RE = re.compile(r"CODE_MOWER_AUDIT_RUN:\s*run_id=([0-9]+)")


def _is_self_code_mower_repo(config: Mapping[str, Any] | None) -> bool:
    repos = config.get("repositories") if isinstance(config, Mapping) else None
    return isinstance(repos, Sequence) and any(isinstance(r, Mapping) and str(r.get("slug") or "").strip().lower() == "codemower-ai/code-mower" for r in repos)


def default_cloud_package_spec(config: Mapping[str, Any] | None = None) -> str:
    if (current := Version(__version__)) >= MIN_CLOUD_AUDIT_VERSION:
        return f"code-mower=={current}"
    if _is_self_code_mower_repo(config):
        return "."
    raise ValueError(f"code-mower>={MIN_CLOUD_AUDIT_VERSION} is not released yet; pass an explicit commit-pinned git URL or >={MIN_CLOUD_AUDIT_VERSION} wheel via package_spec")


def _validate_package_spec(spec: str, *, allow_self_source: bool = False) -> str:
    cleaned = spec.strip()
    if (allow_self_source and cleaned == ".") or _GIT_PIN_RE.fullmatch(cleaned):
        return cleaned
    raw_ver = cleaned.removeprefix("code-mower==") if cleaned.startswith("code-mower==") else ((m.group(1) if (m := _WHEEL_SPEC_RE.fullmatch(cleaned)) and ".." not in cleaned.split("/") else None))
    if raw_ver is not None:
        try:
            if Version(raw_ver) >= MIN_CLOUD_AUDIT_VERSION:
                return cleaned
        except InvalidVersion as exc:
            raise ValueError(f"invalid version in package_spec: {spec!r}") from exc
        raise ValueError(f"package_spec version must be >= {MIN_CLOUD_AUDIT_VERSION}: {spec!r}")
    raise ValueError("package_spec must be pinned 'code-mower==<ver>=1.15.0', commit-pinned git URL, or >=1.15.0 wheel")


def _discover_config_cloud_lanes(config: Mapping[str, Any] | None) -> tuple[dict[str, Mapping[str, Any]], bool]:
    discovered, saw_cloud_cfg = {}, False
    if isinstance(raw_lanes := (config.get("lanes") if isinstance(config, Mapping) else None), Mapping):
        for lane_id, lane_cfg in raw_lanes.items():
            if not isinstance(lane_cfg, Mapping) or lane_cfg.get("type") != "audit":
                continue
            if canonical := next((c for cand in (lane_cfg.get("trailer_lane"), lane_cfg.get("provider"), lane_id) for norm in (str(cand or "").strip().lower(),) for c in (("codex",) if norm in {"codex", "codex_audit"} else ("claude",) if norm in {"claude", "claude_audit"} else ())), None):
                saw_cloud_cfg = True
                if lane_cfg.get("enabled_by_default") is not False and lane_cfg.get("trigger_policy") != "manual" and lane_cfg.get("informational") is not True and lane_cfg.get("merge_authority") is not False and canonical not in discovered:
                    discovered[canonical] = lane_cfg
    return discovered, saw_cloud_cfg


def extract_cloud_audit_lanes(config: Mapping[str, Any] | None = None, *, lanes: Sequence[str] | None = None, codex_model: str | None = None, claude_model: str | None = None, codex_npm_spec: str | None = None, claude_npm_spec: str | None = None) -> tuple[dict[str, str], ...]:
    """Resolve enabled cloud audit lane specs from a Code Mower config."""
    requested = tuple(str(x).strip().lower() for x in lanes) if lanes is not None else None
    if requested is not None and (not requested or any(x not in SUPPORTED_CLOUD_LANES for x in requested)):
        raise ValueError(f"lanes must be a non-empty subset of {SUPPORTED_CLOUD_LANES}")
    limits, (discovered, saw_cloud_cfg) = audit_limits.audit_limits_from_config(config or {}), _discover_config_cloud_lanes(config)
    if requested is None and saw_cloud_cfg and not discovered:
        raise ValueError("all configured cloud audit lanes are disabled; enable a lane or pass lanes explicitly")
    entries: list[dict[str, str]] = []
    for lane in tuple(dict.fromkeys(requested or tuple(discovered) or SUPPORTED_CLOUD_LANES)):
        cfg, meta = discovered.get(lane, {}), DEFAULT_LANE_META[lane]
        labels, pconf = (cfg.get("labels") if isinstance(cfg.get("labels"), Mapping) else {}), (cfg.get("provider_config") if isinstance(cfg.get("provider_config"), Mapping) else {})
        m_ov, npm_ov = (codex_model, codex_npm_spec) if lane == "codex" else (claude_model, claude_npm_spec)
        model = (m_ov if m_ov is not None else str(pconf.get("default_model") or meta["default_model"])).strip()
        if model and not _MODEL_RE.fullmatch(model):
            raise ValueError(f"invalid {lane}_model value: {model!r}")
        npm_spec, prefix = (npm_ov or meta["npm_spec"]).strip(), ("@openai/codex@" if lane == "codex" else "@anthropic-ai/claude-code@")
        if not npm_spec.startswith(prefix) or not _NPM_SPEC_RE.fullmatch(npm_spec):
            raise ValueError(f"invalid npm spec for {lane}: {npm_spec!r}")
        entries.append({"lane": lane, "needs_label": str(labels.get("needs") or meta["needs_label"]), "secret_env": meta["secret_env"], "npm_spec": npm_spec, "codex_model": model if lane == "codex" else "", "claude_model": model if lane == "claude" else "", "audit_budget_usd": str(limits.budget_usd), "audit_max_diff_bytes": str(limits.max_diff_bytes), "audit_max_diff_hard_limit_bytes": str(limits.max_diff_hard_limit_bytes)})
    return tuple(entries)


def render_cloud_audit_workflow(config: Mapping[str, Any] | None = None, *, lanes: Sequence[str] | None = None, package_spec: str | None = None, enabled_var: str = CLOUD_AUDIT_ENABLED_VAR, timeout_minutes: int = DEFAULT_CLOUD_TIMEOUT_MINUTES, python_version: str = DEFAULT_PYTHON_VERSION, codex_model: str | None = None, claude_model: str | None = None, codex_npm_spec: str | None = None, claude_npm_spec: str | None = None) -> str:
    """Render the opt-in ubuntu-latest cloud audit workflow YAML."""
    if not isinstance(enabled_var, str) or not _VAR_NAME_RE.fullmatch(enabled_var):
        raise ValueError(f"invalid enabled_var identifier: {enabled_var!r}")
    if type(timeout_minutes) is not int or not (5 <= timeout_minutes <= 120):
        raise ValueError("timeout_minutes must be an integer between 5 and 120")
    if not isinstance(python_version, str) or not _PYTHON_VERSION_RE.fullmatch(python_version):
        raise ValueError(f"python_version must be >=3.12 (got {python_version!r})")
    pinned_spec = _validate_package_spec(package_spec if package_spec is not None else default_cloud_package_spec(config), allow_self_source=_is_self_code_mower_repo(config))
    lane_entries = extract_cloud_audit_lanes(config, lanes=lanes, codex_model=codex_model, claude_model=claude_model, codex_npm_spec=codex_npm_spec, claude_npm_spec=claude_npm_spec)
    rendered = (Path(__file__).resolve().parent / CLOUD_AUDIT_WORKFLOW_TEMPLATE).read_text(encoding="utf-8")
    for key, value in (("__CLOUD_AUDIT_ENABLED_VAR__", enabled_var), ("__CLOUD_AUDIT_TIMEOUT_MINUTES__", str(timeout_minutes)), ("__PYTHON_VERSION_YAML__", json.dumps(python_version)), ("__CODE_MOWER_PACKAGE_SPEC_YAML__", json.dumps(pinned_spec)), ("__CLOUD_AUDIT_LANES_JSON_YAML__", json.dumps(json.dumps(list(lane_entries), separators=(",", ":"), sort_keys=True))), ("__CLOUD_AUDIT_LANE_LABELS_JSON_YAML__", json.dumps(json.dumps({e["needs_label"]: e["lane"] for e in lane_entries}, separators=(",", ":"), sort_keys=True)))):
        rendered = rendered.replace(key, value)
    if leftover := sorted(set(_PLACEHOLDER_RE.findall(rendered))):
        raise ValueError(f"unreplaced placeholders in cloud audit template: {leftover}")
    return rendered


def validate_cloud_audit_workflow(yaml_text: str, *, enabled_var: str = CLOUD_AUDIT_ENABLED_VAR) -> list[str]:
    """Validate security and contract invariants of rendered cloud-audit-ubuntu YAML."""
    try:
        parsed = yaml.safe_load(yaml_text)
    except yaml.YAMLError as exc:
        return [f"invalid YAML: {exc}"]
    if not isinstance(parsed, Mapping) or not isinstance(jobs := parsed.get("jobs"), Mapping):
        return ["workflow YAML must define jobs"]
    errors, guard_expr = [f"missing required job {n!r}" for n in ("request", "prepare", "audit") if n not in jobs], f"vars.{enabled_var} == 'true'"
    for job_id, job in ((k, v) for k, v in jobs.items() if isinstance(v, Mapping)):
        if job.get("runs-on") != "ubuntu-latest":
            errors.append(f"job {job_id!r} must run on ubuntu-latest")
        if guard_expr not in str(job.get("if") or ""):
            errors.append(f"job {job_id!r} missing opt-in guard {guard_expr!r}")
        if isinstance(job_env := job.get("env"), Mapping) and any("runner." in str(v) for v in job_env.values()):
            errors.append(f"job {job_id!r} job-level env must not reference runner.*")
        for step in (s for s in (job.get("steps") or ()) if isinstance(s, Mapping)):
            if isinstance(uses := step.get("uses"), str) and not _PINNED_USES_RE.fullmatch(uses.strip()):
                errors.append(f"job {job_id!r} uses unpinned action {uses!r}")
            if _SECRET_ECHO_RE.search(str(step.get("run") or "")):
                errors.append(f"job {job_id!r} echoes a secret variable")
    req_if = str((jobs.get("request") or {}).get("if") or "")
    errors.extend(msg for frag, msg in (("github.event.pull_request.head.repo.full_name == github.repository", "request job missing same-repo PR guard"), ("github.event.pull_request.base.ref == github.event.repository.default_branch", "request job missing default-branch base guard")) if frag not in req_if)
    if (jobs.get("audit") or {}).get("name") != "audit (${{ matrix.lane.lane }})":
        errors.append("audit job name must match audit_publication source job contract")
    return errors + [f"workflow missing required contract element ({frag!r})" for frag in ("code_mower.cloud_audit_lane select-lanes", "code_mower.cloud_audit_lane is-published", '--base-ref "origin/${DEFAULT_BRANCH}"', "mktemp -d", "chmod 700", "code_mower.audit_publication prepare-seal", "Code Mower reviewer seal ${{ steps.prepare_seal.outputs.digest }}", "code_mower.audit_publication submit-staged") if frag not in yaml_text]


def select_cloud_audit_lanes(candidate_lanes: Sequence[Mapping[str, Any]], *, config: Mapping[str, Any] | None = None, pr_author: str = "", pr_labels: Iterable[str] = (), pr_head_ref: str = "", commit_messages: Iterable[str] = (), requested_lane: str = "", published_lanes: Iterable[str] = (), pr_comments: Sequence[Mapping[str, Any]] | None = None, repo_slug: str = "", pr_number: int | None = None, head_sha: str = "") -> list[dict[str, Any]]:
    """Filter candidate cloud lanes using strict author-exclusion, verified handoffs, and live config."""
    cfg = {**dict(config), "merge_authority_excludes_author": True} if isinstance(config, Mapping) else {"merge_authority_excludes_author": True}
    discovered, saw_cloud_cfg = _discover_config_cloud_lanes(cfg)
    if saw_cloud_cfg and not discovered:
        return []
    labels_t, head_ref = tuple(str(lbl) for lbl in pr_labels if str(lbl).strip()), pr_head_ref.strip()
    try:
        identity = audit_labeler_lib.lineage_identity(cfg)
        for reviewer, accounts in _REVIEWER_FLOOR_ACCOUNTS.items():
            identity = identity.with_reviewer_floor(reviewer, accounts)
        if pr_comments is not None:
            _, lineage = audit_labeler_lib.lineage_decision(builder_lineage.Target(repo=repo_slug, pr_number=pr_number, branch=head_ref, head_sha=head_sha), identity, audit_labeler_lib.lineage_authorities(cfg), builder_lineage.History(list(pr_comments)), author=pr_author, labels=labels_t, commit_messages=tuple(str(m) for m in commit_messages))
        else:
            lineage = builder_lineage.resolve_identity_only(identity, pr_author, labels_t, head_ref or "main", commit_messages=tuple(str(m) for m in commit_messages))
    except builder_lineage.ContractError:
        return []
    extra = {low.removeprefix("builder:").strip() for lbl in labels_t if (low := lbl.strip().lower()).startswith("builder:")} | ({head_ref.split("/", 1)[0].strip().lower()} if "/" in head_ref else set()) | {pr_author.strip().lower().removesuffix("[bot]")} - {""}
    done, req = {str(x).strip().lower() for x in published_lanes if str(x).strip()}, requested_lane.strip().lower()
    return [dict(item) for item in candidate_lanes if isinstance(item, Mapping) and (lane := str(item.get("lane") or "").strip().lower()) in SUPPORTED_CLOUD_LANES and (not saw_cloud_cfg or lane in discovered) and lane not in done and (not req or lane == req) and builder_lineage.admit(lineage, lane) and not any(vendor_families.same_vendor_family(sig, lane) for sig in extra)]


def _published_lanes_for_head(io: audit_publication.GitHub, pr_number: int, head_sha: str, *, comments: Sequence[Mapping[str, Any]] | None = None, repository: Mapping[str, Any] | None = None) -> set[str]:
    lanes, repo_obj = set(), (dict(repository) if isinstance(repository, Mapping) else io.request(""))
    for item in (comments if comments is not None else io.pages(f"/issues/{pr_number}/comments")):
        if not isinstance(item, Mapping) or (item.get("user") or {}).get("login") != "github-actions[bot]" or audit_publication.MARKER not in (body := str(item.get("body") or "")) or (m := _RUN_MARKER_RE.search(body)) is None:
            continue
        try:
            meta = audit_publication.metadata(body)
            if meta.get("pr_number") != pr_number or meta.get("head_sha_start") != head_sha or meta.get("lane") not in SUPPORTED_CLOUD_LANES:
                continue
            run = audit_publication.load_run(io, m.group(1))
            if audit_publication.attested(body=body, comment_id=item.get("id"), repo=io.repo, issue_number=pr_number, head_sha=head_sha, run=run, repository=repo_obj):
                lanes.add(str(meta["lane"]))
        except Exception:
            continue
    return lanes


def cloud_audit_workflow_entry(config: Mapping[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    lane_entries = extract_cloud_audit_lanes(config, lanes=kwargs.get("lanes"))
    return {"path": CLOUD_AUDIT_WORKFLOW_PATH, "source": "cloud-audit-ubuntu-workflow", "copy_from": CLOUD_AUDIT_WORKFLOW_TEMPLATE, "package_copy_from": CLOUD_AUDIT_WORKFLOW_TEMPLATE, "rendered_text": render_cloud_audit_workflow(config, **kwargs), "enabled_var": str(kwargs.get("enabled_var") or CLOUD_AUDIT_ENABLED_VAR), "required_secrets": [e["secret_env"] for e in lane_entries], "lanes": [e["lane"] for e in lane_entries]}


def _run_select_lanes_cli() -> int:
    env = os.environ
    io, pr_number, expected_sha = audit_publication.GitHub(env["GITHUB_REPOSITORY"], env["GH_TOKEN"]), int(env["PR_NUMBER"]), env.get("PR_HEAD_SHA", "").strip()
    pr, repo_obj = io.request(f"/pulls/{pr_number}"), io.request("")
    head = pr.get("head") if isinstance(pr.get("head"), Mapping) else {}
    head_repo = (head.get("repo") or {}).get("full_name") if isinstance(head.get("repo"), Mapping) else ""
    head_sha, expected_commits, selected = str(head.get("sha") or ""), pr.get("commits"), []
    if head_repo == env["GITHUB_REPOSITORY"] and (not expected_sha or head_sha == expected_sha) and type(expected_commits) is int and 0 < expected_commits <= builder_lineage.MAX_COMMIT_MESSAGES:
        raw_commits = [c for c in io.pages(f"/pulls/{pr_number}/commits") if isinstance(c, Mapping)]
        if len(raw_commits) == expected_commits and raw_commits[-1].get("sha") == head_sha:
            cfg_path, raw_comments = Path(env.get("CODE_MOWER_CONFIG_PATH") or "code-mower.yml"), [c for c in io.pages(f"/issues/{pr_number}/comments") if isinstance(c, Mapping)]
            pub_lanes = set() if env.get("FORCE_RERUN", "").strip().lower() == "true" else _published_lanes_for_head(io, pr_number, head_sha, comments=raw_comments, repository=repo_obj)
            selected = select_cloud_audit_lanes(json.loads(env["CLOUD_AUDIT_LANES_JSON"]), config=load_config(cfg_path) if cfg_path.is_file() else {}, pr_author=str((pr.get("user") or {}).get("login") or ""), pr_labels=[str(lbl.get("name") or "") for lbl in (pr.get("labels") or ()) if isinstance(lbl, Mapping)], pr_head_ref=str(head.get("ref") or ""), commit_messages=[str((c.get("commit") or {}).get("message") or "") for c in raw_commits], requested_lane=env.get("REQUESTED_LANE", ""), published_lanes=pub_lanes, pr_comments=raw_comments, repo_slug=env["GITHUB_REPOSITORY"], pr_number=pr_number, head_sha=head_sha)
    with Path(env["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as out:
        out.write(f"lanes_json={json.dumps(selected, separators=(',', ':'), sort_keys=True)}\nready={'true' if selected else 'false'}\n")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["select-lanes"]:
        return _run_select_lanes_cli()
    if args == ["is-published"]:
        env = os.environ
        if env.get("FORCE_RERUN", "").strip().lower() == "true":
            return 1
        return 0 if env.get("CODE_MOWER_LOCAL_AUDIT_LANE", "").strip().lower() in _published_lanes_for_head(audit_publication.GitHub(env["GITHUB_REPOSITORY"], env["GH_TOKEN"]), int(env["PR_NUMBER"]), env["PR_HEAD_SHA"].strip()) else 1
    print("usage: python -m code_mower.cloud_audit_lane {select-lanes|is-published}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

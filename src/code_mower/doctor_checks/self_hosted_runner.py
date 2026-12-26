"""Self-hosted macOS runner doctor checks."""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import xml.parsers.expat
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .models import STATUS_FAIL, STATUS_PASS, STATUS_SKIP, DoctorCheck
from .privacy import auth_probe_output_detail
from .provider_local_cli_commands import candidate_local_cli_commands
from .provider_probe import evaluate_json_probe, local_cli_probe_remediation
from .provider_probe_trust import checkout_root, minimal_probe_env, trusted_cli_spec, which_trusted

try:  # pragma: no cover - fallback supports extracted tools shims.
    from code_mower import config as code_mower_config
    from code_mower.workflow_actionlint import (
        BUILTIN_SELF_HOSTED_LABELS,
        GeneratedWorkflow,
        WorkflowLintError,
        custom_self_hosted_runner_labels,
        run_actionlint_on_workflows,
        self_hosted_runs_on_labels,
    )
except ImportError:  # pragma: no cover - direct tools execution fallback.
    from tools import code_mower_config
    from tools.workflow_actionlint import (
        BUILTIN_SELF_HOSTED_LABELS,
        GeneratedWorkflow,
        WorkflowLintError,
        custom_self_hosted_runner_labels,
        run_actionlint_on_workflows,
        self_hosted_runs_on_labels,
    )


REQUIRED_RUNNER_ENV = ("USER", "LOGNAME", "SHELL", "LANG")
RUNNER_LABEL_ENV_NAMES = (
    "CODE_MOWER_RUNNER_LABELS",
    "ACTIONS_RUNNER_LABELS",
    "RUNNER_LABELS",
)
RUNNER_ROOT_ENV_NAMES = ("CODE_MOWER_RUNNER_ROOT", "ACTIONS_RUNNER_ROOT", "RUNNER_ROOT")
PS_LISTENER_RE = re.compile(
    r"^\s*(?P<pid>\d+)\s+"
    r"(?P<start>[A-Z][a-z]{2}\s+[A-Z][a-z]{2}\s+\d+\s+\d{2}:\d{2}:\d{2}\s+\d{4})\s+"
    r"(?P<command>.+)$"
)
RUNNER_LISTENER_START_TIME_PRECISION = timedelta(seconds=1)

RunFn = Callable[..., subprocess.CompletedProcess[str]]
WhichFn = Callable[[str], str | None]


def load_runner_environment(
    path: Path,
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Load one private service env file over a copy of the ambient environment."""

    file_stat = path.lstat()
    if path.is_symlink() or not stat.S_ISREG(file_stat.st_mode):
        raise ValueError("runner env file must be a regular, non-symlink file")
    if stat.S_IMODE(file_stat.st_mode) & 0o077:
        raise ValueError("runner env file must not grant group or other permissions")

    try:
        from code_mower.provider_credentials import parse_env_file
    except ImportError:  # pragma: no cover - extracted tools shim.
        from tools.provider_credentials import parse_env_file

    parsed = parse_env_file(path)
    merged = dict(os.environ if environ is None else environ)
    for name in RUNNER_ROOT_ENV_NAMES:
        merged.pop(name, None)
    merged.update(parsed)
    if not any(str(parsed.get(name, "")).strip() for name in RUNNER_ROOT_ENV_NAMES):
        merged["CODE_MOWER_RUNNER_ROOT"] = str(path.resolve().parent)
    return merged


@dataclass(frozen=True)
class RunnerListenerProcess:
    pid: int
    start_time: datetime
    command: str


def check_runner_launchagent(
    *,
    home: Path | None = None,
    platform: str = sys.platform,
    runner_root: Path | None = None,
) -> DoctorCheck:
    if platform != "darwin":
        return DoctorCheck(
            name="runtime.runner_launchagent",
            status=STATUS_SKIP,
            message="runner LaunchAgent check skipped on this platform",
        )

    try:
        home_dir = home or Path.home()
    except RuntimeError as exc:
        return DoctorCheck(
            name="runtime.runner_launchagent",
            status=STATUS_FAIL,
            message="could not resolve home directory for runner LaunchAgent check",
            detail={"error": str(exc)},
            remediation="Set HOME for the runner account, then rerun `code-mower doctor --runner`.",
        )

    launch_agents = home_dir / "Library" / "LaunchAgents"
    plists = sorted(launch_agents.glob("actions.runner.*.plist"))
    if not plists:
        return DoctorCheck(
            name="runtime.runner_launchagent",
            status=STATUS_SKIP,
            message="no GitHub Actions runner LaunchAgent plist found",
            detail={"glob": str(launch_agents / "actions.runner.*.plist")},
        )

    target_root = os.path.realpath(str(runner_root)) if runner_root is not None else None
    matched_plists: list[Path] = []
    bad: list[str] = []
    unreadable: list[str] = []
    for plist_path in plists:
        try:
            with plist_path.open("rb") as handle:
                payload = plistlib.load(handle)
        except (OSError, plistlib.InvalidFileException, xml.parsers.expat.ExpatError, ValueError):
            unreadable.append(str(plist_path))
            continue
        if target_root is not None:
            wd = ""
            if isinstance(payload, dict):
                if isinstance(payload.get("WorkingDirectory"), str) and payload["WorkingDirectory"].strip():
                    wd = payload["WorkingDirectory"].strip()
                elif isinstance(payload.get("ProgramArguments"), list) and payload["ProgramArguments"] and isinstance(payload["ProgramArguments"][0], str):
                    wd = str(Path(payload["ProgramArguments"][0]).parent)
            if not wd or os.path.realpath(wd) != target_root:
                continue
        matched_plists.append(plist_path)
        if isinstance(payload, dict) and payload.get("SessionCreate") is True:
            bad.append(str(plist_path))
    if bad:
        return DoctorCheck(
            name="runtime.runner_launchagent",
            status=STATUS_FAIL,
            message="runner LaunchAgent has SessionCreate=true",
            detail={"session_create_plists": bad, "unreadable_plists": unreadable},
            remediation=(
                "Remove the `SessionCreate` key from actions.runner.*.plist, "
                "unload and reload the LaunchAgent, then rerun the Claude prompt "
                "smoke from a runner job."
            ),
        )
    if unreadable and (target_root is None or not matched_plists):
        return DoctorCheck(
            name="runtime.runner_launchagent",
            status=STATUS_FAIL,
            message="could not inspect every runner LaunchAgent plist",
            detail={"unreadable_plists": unreadable},
            remediation="Fix permissions on the unreadable plist(s), then rerun doctor.",
        )
    if target_root is not None and not matched_plists:
        return DoctorCheck(
            name="runtime.runner_launchagent",
            status=STATUS_SKIP,
            message="no GitHub Actions runner LaunchAgent plist matched the targeted runner directory",
            detail={"runner_root": target_root},
        )
    return DoctorCheck(
        name="runtime.runner_launchagent",
        status=STATUS_PASS,
        message="runner LaunchAgent plists do not set SessionCreate=true",
        detail={"plists": [str(path) for path in (matched_plists if target_root is not None else plists)]},
    )


def check_runner_required_env(
    *,
    environ: Mapping[str, str] | None = None,
) -> DoctorCheck:
    env = os.environ if environ is None else environ
    missing = [name for name in REQUIRED_RUNNER_ENV if not str(env.get(name, "")).strip()]
    if missing:
        return DoctorCheck(
            name="runtime.runner_env",
            status=STATUS_FAIL,
            message="runner service environment is missing required variables",
            detail={"missing": missing, "required": list(REQUIRED_RUNNER_ENV)},
            remediation=(
                "Set USER, LOGNAME, SHELL, and LANG in the runner `.env`, then "
                "fully recycle the Runner.Listener process."
            ),
        )
    return DoctorCheck(
        name="runtime.runner_env",
        status=STATUS_PASS,
        message="runner service environment exposes USER, LOGNAME, SHELL, and LANG",
        detail={"required": list(REQUIRED_RUNNER_ENV)},
    )


def _provider_name(lane: Mapping[str, Any]) -> str:
    return str(lane.get("provider") or "").replace("_", "-")


def _provider_lanes(
    lanes: Sequence[tuple[str, Mapping[str, Any]]],
) -> dict[str, tuple[str, Mapping[str, Any]]]:
    selected: dict[str, tuple[str, Mapping[str, Any]]] = {}
    for lane_id, lane in lanes:
        if lane.get("driver") != "local_cli":
            continue
        provider = _provider_name(lane)
        if provider in {"codex", "claude"}:
            selected.setdefault(provider, (lane_id, lane))
    return selected


def _missing_cli_probe(command: str, provider: str, lane_id: str) -> DoctorCheck:
    return DoctorCheck(
        name="runtime.runner_cli_auth",
        status=STATUS_FAIL,
        lane=lane_id,
        message=f"{command} was not found for {provider} auth probe",
        detail={"command": command, "provider": provider},
        remediation=f"Install {command}, authenticate it as the runner user, and ensure it is on PATH.",
    )


_RUNNER_NETWORK_ENV_ALLOWLIST = frozenset({
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
})
_RUNNER_AUTH_PROBE_ENV_ALLOWLIST: Mapping[str, frozenset[str]] = {
    "codex": frozenset({"OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "OPENAI_ORG_ID", "OPENAI_PROJECT"}),
    "claude": frozenset({"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_API_KEY"}),
}
_CLAUDE_RUNNER_AUTH_PROBE_ARGS: tuple[str, ...] = (
    "--print", "--output-format", "json", "--no-session-persistence",
    "--setting-sources", "", "--strict-mcp-config",
    "--mcp-config", '{"mcpServers":{}}', "--disable-slash-commands",
    "--tools", "", "--model", "sonnet", "--max-budget-usd", "0.25",
    "Reply with exactly: ok",
)
_CLAUDE_RUNNER_AUTH_PROBE_CONFIG: Mapping[str, Any] = {
    "doctor_probe_expect_json": True,
    "doctor_probe_expect_json_field": "result",
    "doctor_probe_expect_json_value": "ok",
    "doctor_probe_error_fields": ("is_error", "api_error_status"),
    "doctor_probe_auth_status_fields": ("api_error_status",),
}
_CLAUDE_RUNNER_AUTH_PROBE_TIMEOUT_SECONDS = 30


def _resolve_trusted_runner_cli(
    provider: str, *, environ: Mapping[str, str], root: Path | None,
) -> tuple[Mapping[str, Any], tuple[str, str] | None, dict[str, str]]:
    trusted_lane = trusted_cli_spec(provider, environ=environ)
    if trusted_lane is None:
        raise ValueError(f"unsupported runner CLI auth probe provider: {provider}")
    child_env = minimal_probe_env(
        root,
        environ=environ,
        extra_allowlist=_RUNNER_NETWORK_ENV_ALLOWLIST | _RUNNER_AUTH_PROBE_ENV_ALLOWLIST.get(provider, frozenset()),
    )
    resolved_pair = next(
        ((c, os.path.join(os.path.realpath(os.path.dirname(r) or "."), os.path.basename(r))) for c in candidate_local_cli_commands(trusted_lane, env=environ) if (r := which_trusted(c, path=child_env["PATH"], root=root))),
        None,
    )
    return trusted_lane, resolved_pair, child_env


def _check_codex_auth_probe(
    lane_id: str,
    lane: Mapping[str, Any],
    *,
    run: RunFn = subprocess.run,
    timeout_seconds: int = 60,
    environ: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
) -> DoctorCheck:
    del lane
    env = os.environ if environ is None else environ
    trusted_lane, resolved_pair, child_env = _resolve_trusted_runner_cli(
        "codex",
        environ=env,
        root=checkout_root(repo_root),
    )
    if resolved_pair is None:
        return _missing_cli_probe(
            str(trusted_lane["provider_config"].get("command") or "codex"),
            "codex",
            lane_id,
        )
    command, resolved = resolved_pair
    env_detail: dict[str, Any] = {"probe_env": "allowlisted"}
    with tempfile.TemporaryDirectory(prefix="code-mower-codex-runner-probe-") as raw:
        output_path = Path(raw) / "last-message.txt"
        args = (
            "exec",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--output-last-message",
            str(output_path),
            "Reply with exactly: ok",
        )
        try:
            completed = run(
                [resolved, *args],
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout_seconds,
                env=child_env,
                cwd=raw,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return DoctorCheck(
                name="runtime.runner_cli_auth",
                status=STATUS_FAIL,
                lane=lane_id,
                message=f"{command} auth prompt probe failed to run: {exc}",
                detail={
                    "command": command,
                    "path": resolved,
                    "args": list(args[:-1]),
                    "timeout_seconds": timeout_seconds,
                    **env_detail,
                },
                remediation="Run `codex login status`, refresh Codex auth if needed, then rerun doctor.",
            )
        output = ""
        try:
            output = output_path.read_text(encoding="utf-8").strip()
        except OSError:
            output = (completed.stdout or completed.stderr or "").strip()
    status = STATUS_PASS if completed.returncode == 0 and output.lower() == "ok" else STATUS_FAIL
    return DoctorCheck(
        name="runtime.runner_cli_auth",
        status=status,
        lane=lane_id,
        message=(
            f"{command} auth prompt probe succeeded"
            if status == STATUS_PASS
            else f"{command} auth prompt probe did not return the expected sentinel"
        ),
        detail={
            "command": command,
            "path": resolved,
            "args": list(args[:-1]),
            "timeout_seconds": timeout_seconds,
            "returncode": completed.returncode,
            "expected_sentinel": "ok",
            "sentinel_matched": output.lower() == "ok",
            **env_detail,
            **auth_probe_output_detail(output or completed.stdout or completed.stderr or ""),
        },
        remediation=(
            None
            if status == STATUS_PASS
            else "Run `codex login status`, refresh Codex auth if needed, then rerun doctor."
        ),
    )


def _check_claude_auth_probe(
    lane_id: str,
    lane: Mapping[str, Any],
    *,
    run: RunFn = subprocess.run,
    http_timeout: int,
    environ: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
) -> DoctorCheck:
    del lane
    env = os.environ if environ is None else environ
    trusted_lane, resolved_pair, child_env = _resolve_trusted_runner_cli(
        "claude",
        environ=env,
        root=checkout_root(repo_root),
    )
    if resolved_pair is None:
        return _missing_cli_probe(
            str(trusted_lane["provider_config"].get("command") or "claude"),
            "claude",
            lane_id,
        )
    command, resolved = resolved_pair
    probe_args = _CLAUDE_RUNNER_AUTH_PROBE_ARGS
    timeout_seconds = max(1, _CLAUDE_RUNNER_AUTH_PROBE_TIMEOUT_SECONDS, int(http_timeout))
    env_detail: dict[str, Any] = {"probe_env": "allowlisted"}
    try:
        with tempfile.TemporaryDirectory(prefix="code-mower-claude-runner-probe-") as raw:
            completed = run(
                [resolved, *probe_args],
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout_seconds,
                env=child_env,
                cwd=raw,
            )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return DoctorCheck(
            name="runtime.runner_cli_auth",
            status=STATUS_FAIL,
            lane=lane_id,
            message=f"{command} auth prompt probe failed to run: {exc}",
            detail={
                "command": command,
                "path": resolved,
                "args": list(probe_args),
                "timeout_seconds": timeout_seconds,
                **env_detail,
            },
            remediation=local_cli_probe_remediation(
                command,
                probe_args,
                trusted_lane,
                auth_error_detected=True,
            ),
        )
    output = (completed.stdout or completed.stderr or "").strip()
    status, json_message, json_detail = evaluate_json_probe(
        _CLAUDE_RUNNER_AUTH_PROBE_CONFIG,
        output,
        returncode=completed.returncode,
    )
    passed = status == STATUS_PASS
    return DoctorCheck(
        name="runtime.runner_cli_auth",
        status=STATUS_PASS if passed else STATUS_FAIL,
        lane=lane_id,
        message=(
            f"{command} {json_message}"
            if passed and json_message
            else f"{command} auth prompt probe succeeded"
            if passed
            else f"{command} auth prompt probe failed"
        ),
        detail={
            "command": command,
            "path": resolved,
            "args": list(probe_args),
            "timeout_seconds": timeout_seconds,
            "returncode": completed.returncode,
            **env_detail,
            **json_detail,
            **auth_probe_output_detail(output),
        },
        remediation=(
            None
            if passed
            else local_cli_probe_remediation(
                command,
                probe_args,
                trusted_lane,
                auth_error_detected=bool(json_detail.get("auth_error_detected")),
            )
        ),
    )


def check_runner_cli_auth(
    lanes: Sequence[tuple[str, Mapping[str, Any]]],
    *,
    run: RunFn = subprocess.run,
    http_timeout: int,
    environ: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
) -> tuple[DoctorCheck, ...]:
    provider_lanes = _provider_lanes(lanes)
    checks: list[DoctorCheck] = []
    for provider in ("codex", "claude"):
        lane_pair = provider_lanes.get(provider)
        if lane_pair is None:
            checks.append(
                DoctorCheck(
                    name="runtime.runner_cli_auth",
                    status=STATUS_SKIP,
                    message=f"no selected local {provider} lane requires a runner auth probe",
                    detail={"provider": provider},
                )
            )
            continue
        lane_id, lane = lane_pair
        if provider == "codex":
            checks.append(
                _check_codex_auth_probe(
                    lane_id,
                    lane,
                    run=run,
                    environ=environ,
                    repo_root=repo_root,
                )
            )
        else:
            checks.append(
                _check_claude_auth_probe(
                    lane_id,
                    lane,
                    run=run,
                    http_timeout=http_timeout,
                    environ=environ,
                    repo_root=repo_root,
                )
            )
    return tuple(checks)


def _synthetic_all_lanes_profile(
    config: Mapping[str, Any],
) -> tuple[Mapping[str, Any], str]:
    profile_id = "doctor-runner"
    lanes = config.get("lanes", {})
    lane_ids = sorted(str(lane_id) for lane_id in lanes) if isinstance(lanes, Mapping) else []
    profiles = dict(config.get("profiles", {}) if isinstance(config.get("profiles"), Mapping) else {})
    while profile_id in profiles:
        profile_id += "-all"
    profiles[profile_id] = {
        "description": "doctor runner all selected lanes",
        "lanes": lane_ids,
    }
    return {**dict(config), "profiles": profiles}, profile_id


def generated_workflows_from_config(
    *,
    config: Mapping[str, Any],
    profile: str | None,
    config_path: Path,
    source_root: Path,
) -> tuple[GeneratedWorkflow, ...]:
    del profile, source_root
    owner_surface = config.get("owner_surface") if isinstance(config.get("owner_surface"), Mapping) else {}
    lanes = config.get("lanes") if isinstance(config.get("lanes"), Mapping) else {}
    workflows: list[GeneratedWorkflow] = []
    wf_dir = config_path.parent / ".github" / "workflows"
    if wf_dir.is_dir() and not wf_dir.is_symlink():
        for wf_path in sorted(wf_dir.iterdir()):
            if wf_path.is_symlink() or not wf_path.is_file() or wf_path.suffix.lower() not in {".yml", ".yaml"}:
                continue
            try:
                text = wf_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            workflows.append(GeneratedWorkflow(path=f".github/workflows/{wf_path.name}", text=text))
    if workflows:
        return tuple(workflows)
    # Synthesize minimal runs-on descriptors from config owner_surface when no workflows exist on disk.
    has_local_cli = any(isinstance(lane, Mapping) and lane.get("driver") == "local_cli" for lane in lanes.values())
    raw_audit_labels = owner_surface.get("local_audit_runner_labels")
    raw_audit_label = str(owner_surface.get("local_audit_runner_label") or "").strip()
    if has_local_cli:
        if isinstance(raw_audit_labels, list) and raw_audit_labels:
            audit_labels = [str(item).strip() for item in raw_audit_labels if str(item).strip()]
        elif isinstance(raw_audit_labels, str) and raw_audit_labels.strip():
            audit_labels = [item.strip() for item in raw_audit_labels.split(",") if item.strip()]
        elif raw_audit_label:
            audit_labels = ["self-hosted", raw_audit_label]
        else:
            audit_labels = ["self-hosted", "code-mower-audit"]
        if audit_labels and "self-hosted" not in {lbl.lower() for lbl in audit_labels}:
            audit_labels = ["self-hosted", *audit_labels]
        workflows.append(
            GeneratedWorkflow(
                path=".github/workflows/local-cli-audit.yml",
                text=f"jobs:\n  audit:\n    runs-on: {json.dumps(audit_labels, ensure_ascii=False)}\n",
            )
        )
    raw_lane_labels = owner_surface.get("lane_runner_labels")
    if isinstance(raw_lane_labels, list) and raw_lane_labels:
        lane_labels = [str(item).strip() for item in raw_lane_labels if str(item).strip()]
    elif isinstance(raw_lane_labels, str) and raw_lane_labels.strip():
        lane_labels = [item.strip() for item in raw_lane_labels.split(",") if item.strip()]
    else:
        lane_labels = []
    if lane_labels and "self-hosted" in {lbl.lower() for lbl in lane_labels}:
        workflows.append(
            GeneratedWorkflow(
                path=".github/workflows/lane-mac-runner.yml",
                text=f"jobs:\n  lane:\n    runs-on: {json.dumps(lane_labels, ensure_ascii=False)}\n",
            )
        )
    return tuple(workflows)


def _env_runner_labels(environ: Mapping[str, str]) -> tuple[str, ...]:
    for name in RUNNER_LABEL_ENV_NAMES:
        raw = str(environ.get(name, "")).strip()
        if raw:
            return tuple(label.strip() for label in raw.split(",") if label.strip())
    return ()


def _configured_repo_slug(config: Mapping[str, Any]) -> str:
    repositories = config.get("repositories", [])
    if not isinstance(repositories, list):
        return ""
    for repo in repositories:
        if isinstance(repo, Mapping) and repo.get("slug"):
            return str(repo["slug"])
    return ""


def _github_slug_from_remote(remote: str) -> str:
    normalized = remote.strip().rstrip("/")
    if normalized.endswith(".git"):
        normalized = normalized[:-4]
    if "github.com:" in normalized:
        slug = normalized.rsplit("github.com:", 1)[1]
    elif "github.com/" in normalized:
        slug = normalized.rsplit("github.com/", 1)[1]
    else:
        return ""
    parts = [part for part in slug.split("/") if part]
    if len(parts) < 2:
        return ""
    return "/".join(parts[:2])


def _remote_repo_slug(
    repo_root: Path,
    *,
    run: RunFn = subprocess.run,
) -> str:
    try:
        completed = run(
            ["git", "remote", "get-url", "origin"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if completed.returncode != 0:
        return ""
    return _github_slug_from_remote(completed.stdout.strip())


def _runner_labels_from_github(
    *,
    config: Mapping[str, Any],
    repo_root: Path,
    environ: Mapping[str, str],
    run: RunFn = subprocess.run,
    which: WhichFn = shutil.which,
) -> tuple[str, ...]:
    runner_name = str(environ.get("RUNNER_NAME", "")).strip()
    if not runner_name:
        return ()
    repo_slug = _configured_repo_slug(config) or _remote_repo_slug(repo_root, run=run)
    if not repo_slug or which("gh") is None:
        return ()
    page = 1
    while True:
        try:
            completed = run(
                ["gh", "api", f"repos/{repo_slug}/actions/runners?per_page=100&page={page}"],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            return ()
        if completed.returncode != 0:
            return ()
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError:
            return ()
        runners = payload.get("runners", []) if isinstance(payload, Mapping) else []
        if not isinstance(runners, list):
            return ()
        for runner in runners:
            if not isinstance(runner, Mapping) or str(runner.get("name") or "") != runner_name:
                continue
            labels = runner.get("labels", [])
            if not isinstance(labels, list):
                return ()
            return tuple(
                str(label.get("name") or "")
                for label in labels
                if isinstance(label, Mapping) and str(label.get("name") or "")
            )
        if len(runners) < 100:
            return ()
        page += 1


def _discover_runner_labels(
    *,
    config: Mapping[str, Any],
    repo_root: Path,
    environ: Mapping[str, str],
    run: RunFn = subprocess.run,
    which: WhichFn = shutil.which,
) -> tuple[str, ...]:
    return _env_runner_labels(environ) or _runner_labels_from_github(
        config=config,
        repo_root=repo_root,
        environ=environ,
        run=run,
        which=which,
    )


def check_runner_workflow_labels(
    *,
    config: Mapping[str, Any],
    profile: str | None,
    config_path: Path,
    repo_root: Path,
    source_root: Path,
    environ: Mapping[str, str] | None = None,
    actual_labels: Sequence[str] | None = None,
    run: RunFn = subprocess.run,
    which: WhichFn = shutil.which,
) -> DoctorCheck:
    env = os.environ if environ is None else environ
    try:
        workflows = generated_workflows_from_config(
            config=config,
            profile=profile,
            config_path=config_path,
            source_root=source_root,
        )
    except code_mower_config.ConfigError as exc:
        return DoctorCheck(
            name="runtime.runner_workflow_labels",
            status=STATUS_FAIL,
            message="could not render generated workflows to inspect runs-on labels",
            detail={"error": str(exc)},
            remediation="Fix the Code Mower config, then rerun `code-mower doctor --runner`.",
        )
    expected_custom = custom_self_hosted_runner_labels(workflows)
    required_sets: list[tuple[str, ...]] = []
    seen_sets: set[frozenset[str]] = set()
    for workflow in workflows:
        for label_set in self_hosted_runs_on_labels(workflow.text):
            key = frozenset(label.lower() for label in label_set)
            if key and key not in seen_sets:
                seen_sets.add(key)
                required_sets.append(tuple(label_set))
    if not required_sets:
        return DoctorCheck(
            name="runtime.runner_workflow_labels",
            status=STATUS_SKIP,
            message="no generated self-hosted workflow runner labels found",
        )
    labels = tuple(actual_labels) if actual_labels is not None else _discover_runner_labels(
        config=config,
        repo_root=repo_root,
        environ=env,
        run=run,
        which=which,
    )
    if not labels:
        return DoctorCheck(
            name="runtime.runner_workflow_labels",
            status=STATUS_FAIL,
            message="could not discover this runner's registered labels",
            detail={
                "expected_label_sets": [list(label_set) for label_set in required_sets],
                "expected_custom_labels": list(expected_custom),
            },
            remediation=(
                "Run doctor inside a runner job with CODE_MOWER_RUNNER_LABELS set, "
                "or run it on the runner host with RUNNER_NAME and `gh api` access "
                "to the repository runner inventory."
            ),
        )
    actual_lower = {label.lower() for label in labels}

    def _custom_lower(label_set: tuple[str, ...]) -> set[str]:
        return {
            label.lower()
            for label in label_set
            if label.lower() not in BUILTIN_SELF_HOSTED_LABELS
        }

    def _missing_for(label_set: tuple[str, ...]) -> list[str]:
        return sorted(label for label in label_set if label.lower() not in actual_lower)

    matched_sets = [
        label_set for label_set in required_sets if not _missing_for(label_set)
    ]
    advertised_custom = {
        custom
        for label_set in required_sets
        for custom in _custom_lower(label_set)
        if custom in actual_lower
    }
    satisfied_custom = {
        custom
        for label_set in matched_sets
        for custom in _custom_lower(label_set)
    }
    unsatisfied_advertised = advertised_custom - satisfied_custom

    if matched_sets and not unsatisfied_advertised:
        missing = []
    elif unsatisfied_advertised:
        missing_set: set[str] = set()
        for custom in sorted(unsatisfied_advertised):
            role_sets = [
                label_set
                for label_set in required_sets
                if custom in _custom_lower(label_set)
            ]
            closest = min(role_sets, key=lambda label_set: len(_missing_for(label_set)))
            missing_set.update(_missing_for(closest))
        missing = sorted(missing_set)
    else:
        closest = min(required_sets, key=lambda label_set: len(_missing_for(label_set)))
        missing = _missing_for(closest)

    if missing:
        return DoctorCheck(
            name="runtime.runner_workflow_labels",
            status=STATUS_FAIL,
            message="runner labels do not match generated workflow runs-on labels",
            detail={
                "expected_label_sets": [list(label_set) for label_set in required_sets],
                "expected_custom_labels": list(expected_custom),
                "actual_labels": sorted(labels),
                "missing_labels": missing,
            },
            remediation=(
                "Add the missing label(s) to the self-hosted runner or update "
                "owner_surface.local_audit_runner_label / owner_surface.local_audit_runner_labels "
                "and regenerate workflows."
            ),
        )
    return DoctorCheck(
        name="runtime.runner_workflow_labels",
        status=STATUS_PASS,
        message="runner labels match generated workflow runs-on labels",
        detail={
            "expected_label_sets": [list(label_set) for label_set in required_sets],
            "expected_custom_labels": list(expected_custom),
            "actual_labels": sorted(labels),
        },
    )


def check_runner_actionlint_available(
    *,
    actionlint_bin: str = "actionlint",
    which: WhichFn = shutil.which,
) -> DoctorCheck:
    resolved = which(actionlint_bin)
    if not resolved and Path(actionlint_bin).expanduser().is_file():
        resolved = str(Path(actionlint_bin).expanduser().resolve())
    if resolved:
        return DoctorCheck(
            name="runtime.runner_actionlint",
            status=STATUS_PASS,
            message="actionlint executable found",
            detail={"actionlint_bin": resolved},
        )
    return DoctorCheck(
        name="runtime.runner_actionlint",
        status=STATUS_FAIL,
        message="actionlint executable was not found",
        detail={"actionlint_bin": actionlint_bin},
        remediation="Install actionlint, for example `brew install actionlint`, then rerun doctor.",
    )


def check_runner_generated_workflows_actionlint(
    *,
    config: Mapping[str, Any],
    profile: str | None,
    config_path: Path,
    source_root: Path,
    actionlint_bin: str = "actionlint",
    run: RunFn = subprocess.run,
    which: WhichFn = shutil.which,
) -> DoctorCheck:
    try:
        workflows = generated_workflows_from_config(
            config=config,
            profile=profile,
            config_path=config_path,
            source_root=source_root,
        )
        result = run_actionlint_on_workflows(
            workflows,
            actionlint_bin=actionlint_bin,
            run=run,
            which=which,
        )
    except (WorkflowLintError, code_mower_config.ConfigError) as exc:
        return DoctorCheck(
            name="runtime.runner_generated_workflows",
            status=STATUS_FAIL,
            message="generated workflows did not pass actionlint",
            detail={"error": str(exc)},
            remediation=(
                "Fix the workflow syntax error and rerun actionlint, or retire "
                "legacy Actions workflows by migrating to `.code-mower/policy.yml` "
                "(`code-mower init --preset team --apply`, transfer custom "
                "settings, and remove legacy `code-mower.yml` and stale workflows)."
            ),
        )
    if result.workflow_count == 0:
        return DoctorCheck(
            name="runtime.runner_generated_workflows",
            status=STATUS_SKIP,
            message="no generated workflow files found to lint",
        )
    return DoctorCheck(
        name="runtime.runner_generated_workflows",
        status=STATUS_PASS,
        message=f"actionlint passed for {result.workflow_count} generated workflows",
        detail=result.as_dict(),
    )


def parse_runner_listener_processes(ps_output: str) -> tuple[RunnerListenerProcess, ...]:
    processes: list[RunnerListenerProcess] = []
    for line in ps_output.splitlines():
        if "Runner.Listener" not in line:
            continue
        match = PS_LISTENER_RE.match(line)
        if not match:
            continue
        try:
            start_time = datetime.strptime(match.group("start"), "%a %b %d %H:%M:%S %Y")
        except ValueError:
            continue
        processes.append(
            RunnerListenerProcess(
                pid=int(match.group("pid")),
                start_time=start_time,
                command=match.group("command"),
            )
        )
    return tuple(processes)


def _ps_runner_listener_processes(
    *,
    run: RunFn = subprocess.run,
) -> tuple[RunnerListenerProcess, ...]:
    try:
        completed = run(
            ["ps", "-axo", "pid=,lstart=,command="],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ()
    if completed.returncode != 0:
        return ()
    return parse_runner_listener_processes(completed.stdout)


def _runner_root_from_command(command: str) -> Path | None:
    marker = "/bin/Runner.Listener"
    marker_index = command.find(marker)
    if marker_index == -1:
        return None
    path_start = command[:marker_index].rfind(" /")
    if path_start == -1:
        path_start = command.find("/")
    else:
        path_start += 1
    if path_start == -1:
        return None
    path_end = marker_index + len(marker)
    return Path(command[path_start:path_end]).parent.parent


def _runner_roots(
    *,
    environ: Mapping[str, str],
    processes: Sequence[RunnerListenerProcess],
) -> tuple[Path, ...]:
    roots: list[Path] = []
    for name in RUNNER_ROOT_ENV_NAMES:
        raw = str(environ.get(name, "")).strip()
        if raw:
            roots.append(Path(raw).expanduser())
    for process in processes:
        root = _runner_root_from_command(process.command)
        if root is not None:
            roots.append(root)
    return tuple(dict.fromkeys(roots))


def _env_file_for_process(
    process: RunnerListenerProcess,
    env_files_by_root: Mapping[Path, Path],
    *,
    listener_count: int,
) -> Path | None:
    root = _runner_root_from_command(process.command)
    if root is not None:
        env_path = env_files_by_root.get(root)
        if env_path is not None:
            return env_path
        for candidate_root, candidate_env in env_files_by_root.items():
            try:
                if root.resolve() == candidate_root.resolve():
                    return candidate_env
            except OSError:
                continue
        return None
    if listener_count == 1 and len(env_files_by_root) == 1:
        return next(iter(env_files_by_root.values()))
    return None


def check_runner_listener_env_freshness(
    *,
    environ: Mapping[str, str] | None = None,
    processes: Sequence[RunnerListenerProcess] | None = None,
    run: RunFn = subprocess.run,
) -> DoctorCheck:
    env = os.environ if environ is None else environ
    listener_processes = tuple(processes) if processes is not None else _ps_runner_listener_processes(run=run)
    roots = _runner_roots(environ=env, processes=listener_processes)
    env_files_by_root = {root: root / ".env" for root in roots if (root / ".env").is_file()}
    env_files = tuple(env_files_by_root.values())
    if not env_files:
        return DoctorCheck(
            name="runtime.runner_listener_env",
            status=STATUS_SKIP,
            message="no runner .env file found to compare with Runner.Listener start time",
            detail={"runner_roots": [str(root) for root in roots]},
        )
    if not listener_processes:
        return DoctorCheck(
            name="runtime.runner_listener_env",
            status=STATUS_FAIL,
            message="runner .env exists but no Runner.Listener process was found",
            detail={"env_files": [str(path) for path in env_files]},
            remediation="Fully start the GitHub Actions runner listener, then rerun doctor.",
        )
    env_mtimes = {path: datetime.fromtimestamp(path.stat().st_mtime) for path in env_files}
    process_env_files = {
        process: env_path
        for process in listener_processes
        if (
            env_path := _env_file_for_process(
                process,
                env_files_by_root,
                listener_count=len(listener_processes),
            )
        )
        is not None
    }
    if not process_env_files:
        return DoctorCheck(
            name="runtime.runner_listener_env",
            status=STATUS_SKIP,
            message="no Runner.Listener process could be associated with a runner .env file",
            detail={
                "env_files": [str(path) for path in env_files],
                "listener_start_times": {
                    str(process.pid): process.start_time.isoformat()
                    for process in listener_processes
                },
            },
        )
    stale = [
        process
        for process, env_path in process_env_files.items()
        if process.start_time + RUNNER_LISTENER_START_TIME_PRECISION
        <= env_mtimes[env_path]
    ]
    if stale:
        return DoctorCheck(
            name="runtime.runner_listener_env",
            status=STATUS_FAIL,
            message="Runner.Listener started before the runner .env was last edited",
            detail={
                "env_files": [str(path) for path in env_files],
                "env_mtimes": {
                    str(path): env_mtime.isoformat() for path, env_mtime in env_mtimes.items()
                },
                "listener_env_files": {
                    str(process.pid): str(env_path)
                    for process, env_path in process_env_files.items()
                },
                "stale_listener_pids": [process.pid for process in stale],
                "listener_start_times": {
                    str(process.pid): process.start_time.isoformat()
                    for process in listener_processes
                },
            },
            remediation=(
                "Fully recycle Runner.Listener and verify the old PID exited; "
                "`svc.sh stop/start` alone may leave stale process environment."
            ),
        )
    return DoctorCheck(
        name="runtime.runner_listener_env",
        status=STATUS_PASS,
        message="Runner.Listener processes started after their runner .env mtimes",
        detail={
            "env_files": [str(path) for path in env_files],
            "env_mtimes": {
                str(path): env_mtime.isoformat() for path, env_mtime in env_mtimes.items()
            },
            "listener_env_files": {
                str(process.pid): str(env_path)
                for process, env_path in process_env_files.items()
            },
            "listener_start_times": {
                str(process.pid): process.start_time.isoformat()
                for process in listener_processes
            },
        },
    )


def check_self_hosted_runner(
    *,
    config: Mapping[str, Any],
    profile: str | None,
    config_path: Path,
    lanes: Sequence[tuple[str, Mapping[str, Any]]],
    repo_root: Path,
    provider_templates_root: Path,
    http_timeout: int,
    actionlint_bin: str = "actionlint",
    environ: Mapping[str, str] | None = None,
) -> tuple[DoctorCheck, ...]:
    runner_env = os.environ if environ is None else environ
    runner_root = next(
        (Path(raw).expanduser() for name in RUNNER_ROOT_ENV_NAMES if (raw := str(runner_env.get(name, "")).strip())),
        None,
    )
    return (
        check_runner_launchagent(runner_root=runner_root),
        check_runner_required_env(environ=runner_env),
        *check_runner_cli_auth(
            lanes,
            http_timeout=http_timeout,
            environ=runner_env,
            repo_root=repo_root,
        ),
        check_runner_workflow_labels(
            config=config,
            profile=profile,
            config_path=config_path,
            repo_root=repo_root,
            source_root=provider_templates_root,
            environ=runner_env,
        ),
        check_runner_actionlint_available(actionlint_bin=actionlint_bin),
        check_runner_generated_workflows_actionlint(
            config=config,
            profile=profile,
            config_path=config_path,
            source_root=provider_templates_root,
            actionlint_bin=actionlint_bin,
        ),
        check_runner_listener_env_freshness(),
    )

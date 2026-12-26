"""Provider catalog coverage and runtime check orchestration."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from .common import (
    OBSERVER_ADOPTION_POSTURES,
    DoctorCheck,
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_SKIP,
    STATUS_WARN,
    as_mapping,
    as_sequence,
    code_mower_config,
)
from .provider_api_model import check_api_model
from .provider_env import check_required_env, check_token_env
from .provider_local_cli import (
    check_local_cli,
    check_local_cli_probe,
)
from .provider_probe_trust import checkout_root, minimal_probe_env, trusted_legacy_cli_lane
from .provider_local_audit_setup import check_local_audit_wrapper_setup
from .provider_probe import (
    evaluate_json_probe,
    local_cli_probe_remediation,
)
from .provider_review_hygiene import check_review_hygiene
from ..provider_capabilities import lane_transport

__all__ = [
    "check_lane_runtime",
    "check_review_hygiene",
    "effective_lane",
    "evaluate_json_probe",
    "local_cli_probe_remediation",
    "provider_template_coverage",
    "selected_lanes",
]

LOCAL_CLI_SKIP_POSTURES = OBSERVER_ADOPTION_POSTURES


def selected_lanes(
    config: Mapping[str, Any],
    profile: str | None,
) -> tuple[str, ...]:
    lanes = as_mapping(config.get("lanes"), "lanes")
    if not profile:
        return tuple(str(lane_id) for lane_id in sorted(lanes))
    profiles = as_mapping(config.get("profiles", {}), "profiles")
    profile_config = profiles.get(profile)
    if not isinstance(profile_config, Mapping):
        known = ", ".join(sorted(str(item) for item in profiles))
        raise code_mower_config.ConfigError(
            f"unknown profile {profile!r}; known profiles: {known}"
        )
    return tuple(str(lane_id) for lane_id in as_sequence(profile_config.get("lanes", [])))


def provider_template_coverage(
    lanes: tuple[str, ...],
    templates: Mapping[str, Any],
) -> DoctorCheck:
    provider_templates = as_mapping(
        templates.get("provider_templates"),
        "provider_templates",
    )
    missing = sorted(set(lanes) - set(str(item) for item in provider_templates))
    if missing:
        return DoctorCheck(
            name="provider_templates.coverage",
            status=STATUS_FAIL,
            message=f"provider templates missing selected lanes: {', '.join(missing)}",
            detail={"missing_lanes": missing},
            remediation=(
                "Add these lane ids to the provider catalog or remove them from "
                "the selected profile before running audits."
            ),
        )
    return DoctorCheck(
        name="provider_templates.coverage",
        status=STATUS_PASS,
        message="provider templates cover selected lanes",
    )


def _merge_mapping_defaults(
    defaults: Mapping[str, Any],
    overrides: Mapping[str, Any],
) -> dict[str, Any]:
    merged = dict(defaults)
    merged.update(overrides)
    return merged


def effective_lane(
    lane_id: str,
    lane: Mapping[str, Any],
    provider_templates: Mapping[str, Any],
) -> Mapping[str, Any]:
    template = provider_templates.get(lane_id, {})
    if not isinstance(template, Mapping):
        template = {}
    merged = _merge_mapping_defaults(template, lane)
    for key in ("labels", "provider_config", "review_hygiene"):
        template_value = template.get(key, {})
        lane_value = lane.get(key, {})
        if isinstance(template_value, Mapping) and isinstance(lane_value, Mapping):
            merged[key] = _merge_mapping_defaults(template_value, lane_value)
    return merged


def _skip_local_cli_checks(
    lane_id: str,
    lane: Mapping[str, Any],
    *,
    adoption_posture: str,
) -> list[DoctorCheck]:
    provider = str(lane.get("provider") or lane_id)
    detail = {
        "adoption_posture": adoption_posture,
        "driver": "local_cli",
        "provider": provider,
    }
    return [
        DoctorCheck(
            name="runtime.local_audit",
            status=STATUS_SKIP,
            lane=lane_id,
            message=(
                "direct local-audit wrapper checks skipped for "
                f"{adoption_posture} posture"
            ),
            detail=detail,
            remediation=(
                "Use the default reviewer-gate posture on machines that will "
                "run local audit wrappers."
            ),
        ),
        DoctorCheck(
            name="runtime.local_cli",
            status=STATUS_SKIP,
            lane=lane_id,
            message=(
                f"{provider} local CLI discovery skipped for "
                f"{adoption_posture} posture"
            ),
            detail=detail,
            remediation=(
                f"Install {provider} locally and rerun doctor without "
                "hosted-builder/orchestrator-only posture if this machine will "
                "execute the lane."
            ),
        ),
        DoctorCheck(
            name="runtime.local_cli.probe",
            status=STATUS_SKIP,
            lane=lane_id,
            message=(
                f"{provider} local CLI probe skipped for "
                f"{adoption_posture} posture"
            ),
            detail=detail,
        ),
    ]


def _untrusted_local_cli_lookup(lane_id: str, lane: Mapping[str, Any]) -> DoctorCheck:
    provider = str(lane.get("provider") or lane_id)
    return DoctorCheck(
        name="runtime.local_cli",
        status=STATUS_WARN,
        lane=lane_id,
        message=(
            f"{provider} has no built-in local CLI spec; doctor does not resolve "
            "commands or command_env from repository config"
        ),
        detail={"provider": provider, "trusted_probe": False},
    )


def _untrusted_local_cli_probe(
    lane_id: str, lane: Mapping[str, Any], probe_runtime: bool
) -> DoctorCheck:
    provider = str(lane.get("provider") or lane_id)
    return DoctorCheck(
        name="runtime.local_cli.probe",
        status=STATUS_SKIP,
        lane=lane_id,
        message=(
            f"{provider} local CLI probe skipped: legacy doctor runs only built-in "
            "codex, claude, and antigravity version probes, never repository commands"
            if probe_runtime
            else "local CLI probing skipped; pass --probe-runtime to run a harmless version/help command"
        ),
        detail={"provider": provider, "trusted_probe": False},
        remediation=(
            f"Run the {provider} CLI's version command yourself to confirm it is installed."
            if probe_runtime
            else None
        ),
    )


def _capability_remediation(brief: Mapping[str, Any]) -> str:
    """Describe the lane's real capability posture from its declared modes.

    Naming a fixed set of gaps contradicts the transport whose modes the same
    finding reports, so the sentence is derived: a mode the transport supports is
    named as supported, and only a truly `unavailable` capability is named as a
    gap.
    """
    capabilities = brief.get("capabilities", {})
    modes = capabilities if isinstance(capabilities, Mapping) else {}
    gaps = [str(name) for name in brief.get("capability_gaps", ())]
    supported = [
        f"{name}={modes[name]}"
        for name in ("message", "cancel", "structured_results", "context")
        if isinstance(modes.get(name), str) and modes[name] != "unavailable"
    ]
    parts = ["Use only declared capability modes"]
    if supported:
        parts.append("this transport supports " + ", ".join(supported))
    if gaps:
        parts.append(
            "unavailable capabilities (" + ", ".join(gaps) + ") pause dependent work; "
            "report them instead of substituting another product"
        )
    parts.append(
        "authorized context reaches only the hosted builder input, never the local CLI "
        "reviewer, and review stays informational: selection does not grant merge "
        "authority"
    )
    return "; ".join(parts) + "."


def check_lane_runtime(
    lane_id: str,
    lane: Mapping[str, Any],
    *,
    source_lane: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
    repo_root: Path | None = None,
    probe_runtime: bool,
    http_timeout: int,
    adoption_posture: str = "reviewer-gate",
    missing_workflow_is_warning: bool = False,
    check_checkout_files: bool = True,
    quiet_local_skips: bool = False,
    shareable: bool = False,
    profile_id: str | None = None,
) -> list[DoctorCheck]:
    hygiene_source = source_lane if source_lane is not None else lane
    checks = []
    if check_checkout_files:
        checks.append(
            check_review_hygiene(
                lane_id,
                hygiene_source,
                effective_lane=lane,
                repo_root=repo_root,
                missing_workflow_is_warning=missing_workflow_is_warning,
                shareable=shareable,
                profile_id=profile_id,
                config=config,
            )
        )
    try:
        transport = lane_transport(lane_id, hygiene_source, config=config)
    except code_mower_config.ConfigError as exc:
        checks.append(DoctorCheck(
            name="provider.capabilities", status=STATUS_FAIL, lane=lane_id,
            message=str(exc),
            remediation="Correct the Devin product/transport declaration and informational review policy, then rerun doctor.",
        ))
        return checks
    if transport:
        brief = transport.brief()
        checks.append(DoctorCheck(
            name="provider.capabilities", status=STATUS_WARN, lane=lane_id,
            message=f"{transport.product} via {transport.transport}: unavailable capabilities: " + ", ".join(brief["capability_gaps"]),
            detail=brief,
            remediation=_capability_remediation(brief),
        ))
    driver = str(lane.get("driver", ""))
    skip_local_cli_runtime = (
        driver == "local_cli" and adoption_posture in LOCAL_CLI_SKIP_POSTURES
    )
    if not skip_local_cli_runtime:
        checks.extend(check_token_env(lane_id, lane))
        checks.extend(check_required_env(lane_id, lane))
    if driver == "local_cli":
        if skip_local_cli_runtime:
            if not quiet_local_skips:
                checks.extend(
                    _skip_local_cli_checks(
                        lane_id,
                        lane,
                        adoption_posture=adoption_posture,
                    )
                )
            return checks
        checks.extend(
            check_local_audit_wrapper_setup(
                lane_id,
                lane,
                repo_root=repo_root,
            )
        )
        trusted_lane = trusted_legacy_cli_lane(lane)
        cfg = trusted_lane["provider_config"] if trusted_lane is not None else {}
        has_probe = "doctor_probe_args" in cfg
        if trusted_lane is None:
            checks.append(_untrusted_local_cli_lookup(lane_id, lane))
        else:
            checks.append(
                check_local_cli(
                    lane_id,
                    trusted_lane,
                    detect_version=has_probe,
                    version_env=minimal_probe_env(checkout_root(repo_root)),
                    checkout_root=checkout_root(repo_root),
                )
            )
        if not has_probe:
            checks.append(_untrusted_local_cli_probe(lane_id, lane, probe_runtime))
        else:
            checks.append(
                check_local_cli_probe(
                    lane_id,
                    trusted_lane,
                    probe_runtime=probe_runtime,
                    http_timeout=http_timeout,
                    minimal_env=True,
                    checkout_root=checkout_root(repo_root),
                )
            )
    elif driver == "api_model":
        checks.extend(
            check_api_model(
                lane_id,
                lane,
                probe_runtime=probe_runtime,
                http_timeout=http_timeout,
                trusted_inputs_only=True,
            )
        )
    elif driver in {"manual", "hosted_bridge", "saas_event"}:
        checks.append(
            DoctorCheck(
                name="runtime.probe",
                status=STATUS_SKIP,
                lane=lane_id,
                message=f"{driver} lanes do not have a local runtime probe yet",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                name="runtime.probe",
                status=STATUS_WARN,
                lane=lane_id,
                message=f"unknown driver {driver!r}; no runtime probe available",
                remediation=(
                    "Use a supported driver: local_cli, api_model, hosted_bridge, "
                    "saas_event, or manual."
                ),
            )
        )
    return checks

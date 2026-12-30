"""Doctor check registry primitives.

The public CLI remains ``code-mower doctor``. This package keeps the
check/report data model independent from the large command adapter so runtime,
GitHub, provider, cloud, and output checks can move behind registries without
changing the CLI contract.
"""

from .audit_limits import check_local_pr_budget
from .cloud import (
    DEFAULT_CLOUD_TOKEN_DIR,
    DEFAULT_CLOUD_TOKEN_ENV,
    check_cloud_token_surface,
    token_file_mentions_cloud_token,
)
from .adoption import (
    config_with_repository_target,
    detect_repo_slug,
    normalize_repo_slug,
    repo_slug_from_remote,
)
from .campaign_auth import (
    CAMPAIGN_AUTH_CHECK_NAME,
    CAMPAIGN_AUTH_PROBE_ENV,
    check_campaign_auth_readiness,
)
from .common import (
    ACTIONS_COST_SAMPLE_DEFAULT,
    ACTIONS_COST_SAMPLE_MAX,
    load_inputs,
)
from .container import (
    CONTAINER_HYDRATED_SECRET_FILE_VARS,
    CONTAINER_POSTURES,
    CONTAINER_PROFILES,
    DEFAULT_CONTAINER_DATA_DIR,
    DEFAULT_CONTAINER_POSTURE,
    DEFAULT_CONTAINER_PROFILE,
    DEFAULT_GITHUB_API_URL,
    DEFAULT_MAX_CLOCK_SKEW_SECONDS,
    ContainerSecretHydrationError,
    check_container_clock,
    check_container_github_cli,
    check_container_github_identity,
    check_container_hygiene,
    check_container_network,
    check_container_non_root,
    check_container_posture,
    check_container_providers,
    check_container_storage,
    hydrate_container_secret_env,
    run_container_doctor,
    sanitize_container_report,
    scrub_container_secrets,
)
from .devin import check_devin_readiness, devin_readiness_selected
from .github import check_github_setup
from .github_branch import (
    GITHUB_ACTIONS_APP_ID,
    build_required_status_checks_patch,
    check_branch_protection,
)
from .github_config import check_repository_posture
from .github_repo import check_commit_statuses_read, check_gate_dual_writer
from .jira import (
    JIRA_CONFIG_CHECK,
    JIRA_CREDENTIALS_CHECK,
    JIRA_MUTATIONS_CHECK,
    JIRA_READ_CHECK,
    check_jira_tracker_readiness,
)
from .github_human_token import (
    check_gate_automerge_token,
    check_human_automation_token,
    gate_automerge_token_config,
    human_automation_token_config,
    human_automation_token_required,
    probe_github_app_secrets,
)
from .github_trusted_authors import (
    check_trusted_bot_authors_human_owner,
    trusted_author_variable_probe,
    trusted_author_variable_statuses,
)
from .groups import GROUP_LABELS, doctor_check_group_id
from .models import (
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_SKIP,
    STATUS_WARN,
    DoctorCheck,
    DoctorReport,
    is_promotion_todo_check,
)
from .output import doctor_output_group, render_doctor_summary, render_doctor_text
from .policy_v2 import run_policy_v2_doctor
from .presets import (
    apply_first_run_defaults,
    resolve_doctor_config_path,
    resolve_doctor_config_path_for_script,
    resolve_doctor_provider_templates_path,
)
from .providers import (
    check_lane_runtime,
    check_review_hygiene,
    effective_lane,
    provider_template_coverage,
    selected_lanes,
)
from .provider_probe import evaluate_json_probe, local_cli_probe_remediation
from .privacy import auth_probe_output_detail
from .registry import (
    DEFAULT_CHECK_GROUPS,
    BASE_DOCTOR_STAGES,
    OPTIONAL_DOCTOR_STAGES,
    DoctorCheckGroup,
    DoctorCheckStage,
    build_doctor_run_plan,
    default_check_group_ids,
)
from .runtime import (
    check_github_auth_surface,
    check_macos_runner_launchagent,
    check_pytest,
    check_python_runtime,
    check_ripgrep,
)
from .supervised_pilot import (
    check_supervised_pilot,
    check_supervised_pilot_board_visibility,
    check_supervised_pilot_mode,
    check_supervised_pilot_readiness,
    check_supervised_pilot_runner_posture,
)
from .share_safe import (
    LOCAL_PATH_REDACTION,
    doctor_report_payload,
    redact_local_path_text,
    redact_local_paths,
    share_safe_doctor_report,
)
from .runner import run_doctor

__all__ = [
    "DEFAULT_CHECK_GROUPS",
    "GROUP_LABELS",
    "BASE_DOCTOR_STAGES",
    "OPTIONAL_DOCTOR_STAGES",
    "ACTIONS_COST_SAMPLE_DEFAULT",
    "ACTIONS_COST_SAMPLE_MAX",
    "CAMPAIGN_AUTH_CHECK_NAME",
    "CAMPAIGN_AUTH_PROBE_ENV",
    "DEFAULT_CLOUD_TOKEN_DIR",
    "DEFAULT_CLOUD_TOKEN_ENV",
    "DoctorCheck",
    "DoctorCheckGroup",
    "DoctorCheckStage",
    "DoctorReport",
    "LOCAL_PATH_REDACTION",
    "STATUS_FAIL",
    "STATUS_PASS",
    "STATUS_SKIP",
    "STATUS_WARN",
    "apply_first_run_defaults",
    "auth_probe_output_detail",
    "build_doctor_run_plan",
    "check_cloud_token_surface",
    "check_local_pr_budget",
    "CONTAINER_HYDRATED_SECRET_FILE_VARS",
    "CONTAINER_POSTURES",
    "CONTAINER_PROFILES",
    "DEFAULT_CONTAINER_DATA_DIR",
    "DEFAULT_CONTAINER_POSTURE",
    "DEFAULT_CONTAINER_PROFILE",
    "DEFAULT_GITHUB_API_URL",
    "DEFAULT_MAX_CLOCK_SKEW_SECONDS",
    "ContainerSecretHydrationError",
    "check_container_clock",
    "check_container_github_cli",
    "check_container_github_identity",
    "check_container_hygiene",
    "check_container_network",
    "check_container_non_root",
    "check_container_posture",
    "check_container_providers",
    "check_container_storage",
    "hydrate_container_secret_env",
    "run_container_doctor",
    "sanitize_container_report",
    "scrub_container_secrets",
    "check_devin_readiness",
    "devin_readiness_selected",
    "check_campaign_auth_readiness",
    "check_github_auth_surface",
    "check_macos_runner_launchagent",
    "check_github_setup",
    "JIRA_CONFIG_CHECK",
    "JIRA_CREDENTIALS_CHECK",
    "JIRA_MUTATIONS_CHECK",
    "JIRA_READ_CHECK",
    "check_jira_tracker_readiness",
    "GITHUB_ACTIONS_APP_ID",
    "build_required_status_checks_patch",
    "check_branch_protection",
    "check_commit_statuses_read",
    "check_gate_dual_writer",
    "check_gate_automerge_token",
    "check_human_automation_token",
    "check_trusted_bot_authors_human_owner",
    "probe_github_app_secrets",
    "trusted_author_variable_probe",
    "trusted_author_variable_statuses",
    "check_repository_posture",
    "check_lane_runtime",
    "check_review_hygiene",
    "check_supervised_pilot",
    "check_supervised_pilot_board_visibility",
    "check_supervised_pilot_mode",
    "check_supervised_pilot_readiness",
    "check_supervised_pilot_runner_posture",
    "check_pytest",
    "check_python_runtime",
    "check_ripgrep",
    "config_with_repository_target",
    "default_check_group_ids",
    "detect_repo_slug",
    "doctor_check_group_id",
    "doctor_output_group",
    "doctor_report_payload",
    "effective_lane",
    "evaluate_json_probe",
    "gate_automerge_token_config",
    "human_automation_token_config",
    "human_automation_token_required",
    "is_promotion_todo_check",
    "load_inputs",
    "local_cli_probe_remediation",
    "normalize_repo_slug",
    "provider_template_coverage",
    "redact_local_path_text",
    "redact_local_paths",
    "render_doctor_summary",
    "render_doctor_text",
    "resolve_doctor_config_path",
    "resolve_doctor_config_path_for_script",
    "resolve_doctor_provider_templates_path",
    "repo_slug_from_remote",
    "run_doctor",
    "run_policy_v2_doctor",
    "selected_lanes",
    "share_safe_doctor_report",
    "token_file_mentions_cloud_token",
]

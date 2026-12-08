"""Doctor check registry primitives.

The public CLI remains ``code-mower doctor``. This package keeps the
check/report data model independent from the large command adapter so runtime,
GitHub, provider, cloud, and output checks can move behind registries without
changing the CLI contract.
"""

from .cloud import (
    DEFAULT_CLOUD_TOKEN_DIR,
    DEFAULT_CLOUD_TOKEN_ENV,
    check_cloud_token_surface,
    token_file_mentions_cloud_token,
)
from .adoption import (
    DEFAULT_CAMPAIGN_PROVIDERS,
    campaign_readiness_providers,
    check_adoption_campaign_readiness,
    check_adoption_posture_guidance,
    check_adoption_setup,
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
from .devin import check_devin_readiness, devin_readiness_selected
from .github import check_github_setup
from .github_actions_policies import check_pull_request_target_policy
from .github_config import check_repository_posture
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
)
from .github_trusted_authors import (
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
from .self_hosted_runner import (
    check_runner_actionlint_available,
    check_runner_cli_auth,
    check_runner_generated_workflows_actionlint,
    check_runner_launchagent,
    check_runner_listener_env_freshness,
    check_runner_required_env,
    check_runner_workflow_labels,
    check_self_hosted_runner,
    load_runner_environment,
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
    "check_devin_readiness",
    "devin_readiness_selected",
    "DEFAULT_CAMPAIGN_PROVIDERS",
    "campaign_readiness_providers",
    "check_adoption_campaign_readiness",
    "check_campaign_auth_readiness",
    "check_adoption_posture_guidance",
    "check_adoption_setup",
    "check_github_auth_surface",
    "check_macos_runner_launchagent",
    "check_github_setup",
    "check_pull_request_target_policy",
    "JIRA_CONFIG_CHECK",
    "JIRA_CREDENTIALS_CHECK",
    "JIRA_MUTATIONS_CHECK",
    "JIRA_READ_CHECK",
    "check_jira_tracker_readiness",
    "check_gate_automerge_token",
    "check_human_automation_token",
    "trusted_author_variable_probe",
    "trusted_author_variable_statuses",
    "check_repository_posture",
    "check_lane_runtime",
    "check_review_hygiene",
    "check_runner_actionlint_available",
    "check_runner_cli_auth",
    "check_runner_generated_workflows_actionlint",
    "check_runner_launchagent",
    "check_runner_listener_env_freshness",
    "check_runner_required_env",
    "check_runner_workflow_labels",
    "check_self_hosted_runner",
    "load_runner_environment",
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
    "selected_lanes",
    "share_safe_doctor_report",
    "token_file_mentions_cloud_token",
]

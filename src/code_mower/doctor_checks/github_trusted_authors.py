"""GitHub repository variable checks for trusted audit-comment authors."""

from __future__ import annotations

from collections.abc import Iterable
import json
from typing import Any, Mapping

from .common import DoctorCheck, STATUS_FAIL, STATUS_PASS, STATUS_SKIP, STATUS_WARN
from .github_api import _github_api_json

BOT_AUTHOR_VARIABLES = ("CLAUDE_AUDIT_BOT_AUTHORS", "CODEX_BOT_AUTHORS")
OWNER_LOGIN_VARIABLE = "CODE_MOWER_OWNER_LOGIN"
_OWNER_LOGIN_PLACEHOLDER = "todo_owner_login"


def parse_author_list(raw_value: str) -> tuple[str, ...]:
    return tuple(author.strip() for author in raw_value.split(",") if author.strip())


def extract_human_owner_logins(
    *, config: Mapping[str, Any] | None = None, repo_payload: Mapping[str, Any] | None = None, owner_login_var_value: str = ""
) -> frozenset[str]:
    candidates: list[str] = []
    owner = repo_payload.get("owner") if isinstance(repo_payload, Mapping) else None
    if isinstance(owner, Mapping) and str(owner.get("type") or "").strip().lower() == "user" and owner.get("login"):
        candidates.append(str(owner["login"]))
    surface = config.get("owner_surface") if isinstance(config, Mapping) else None
    if isinstance(surface, Mapping) and surface.get("owner_login"):
        candidates.append(str(surface["owner_login"]))
    if owner_login_var_value.strip():
        candidates.append(owner_login_var_value)
    return frozenset(
        login.lower()
        for raw in candidates
        if (login := raw.strip()) and login.lower() != _OWNER_LOGIN_PLACEHOLDER and not login.lower().endswith("[bot]")
    )


def find_human_owner_in_bot_authors(variable_values: Mapping[str, str], human_owner_logins: Iterable[str]) -> list[str]:
    owners = {login.strip().lower() for login in human_owner_logins if login.strip()}
    return sorted(
        name for name in BOT_AUTHOR_VARIABLES
        if owners and ({entry.lower() for entry in parse_author_list(str(variable_values.get(name) or ""))} & owners)
    )


def _author_exclusion_disabled(
    config: Mapping[str, Any] | None,
    variable_values: Mapping[str, str] | None = None,
) -> bool:
    if isinstance(variable_values, Mapping) and "CODE_MOWER_AUTHOR_EXCLUSION_JSON" in variable_values:
        raw_json = str(variable_values["CODE_MOWER_AUTHOR_EXCLUSION_JSON"] or "").strip()
        if raw_json:
            try:
                parsed = json.loads(raw_json)
            except ValueError:
                parsed = None
            if isinstance(parsed, Mapping) and isinstance(parsed.get("enabled"), bool):
                return parsed["enabled"] is False
    return isinstance(config, Mapping) and config.get("merge_authority_excludes_author") is False


def _probe_org_inherited_variables(
    *, gh_path: str, slug: str, names: Iterable[str], http_timeout: int
) -> tuple[dict[str, str], bool]:
    wanted = set(names)
    found: dict[str, str] = {}
    seen = 0
    for page in range(1, 11):
        endpoint = (
            f"repos/{slug}/actions/organization-variables?per_page=100"
            if page == 1
            else f"repos/{slug}/actions/organization-variables?per_page=100&page={page}"
        )
        payload, _ = _github_api_json(gh_path, endpoint, http_timeout=http_timeout)
        if not isinstance(payload, Mapping) or not isinstance(payload.get("variables"), list):
            return found, False
        entries = payload["variables"]
        for item in entries:
            if isinstance(item, Mapping):
                var_name = str(item.get("name") or "")
                if var_name in wanted:
                    found[var_name] = str(item.get("value") or "")
        seen += len(entries)
        if wanted.issubset(found):
            return found, True
        total = payload.get("total_count")
        if isinstance(total, int) and not isinstance(total, bool):
            if seen >= total:
                return found, True
            if not entries:
                return found, False
        elif len(entries) < 100:
            return found, True
    return found, False


def check_trusted_bot_authors_human_owner(
    *, gh_path: str, slug: str, repo_payload: Mapping[str, Any], config: Mapping[str, Any],
    http_timeout: int, variable_values: Mapping[str, str] | None = None,
) -> DoctorCheck:
    values: dict[str, str] = {}
    checked: list[str] = []
    unreadable: list[str] = []
    not_found: list[str] = []
    owner = repo_payload.get("owner") if isinstance(repo_payload, Mapping) else None
    is_org_repo = isinstance(owner, Mapping) and str(owner.get("type") or "").strip().lower() == "organization"
    for name in (*BOT_AUTHOR_VARIABLES, OWNER_LOGIN_VARIABLE):
        if variable_values is not None:
            if name not in variable_values:
                continue
            values[name] = str(variable_values[name] or "")
        else:
            payload, detail = _github_api_json(gh_path, f"repos/{slug}/actions/variables/{name}", http_timeout=http_timeout)
            if payload is None:
                if detail.get("http_status") == 404:
                    not_found.append(name)
                else:
                    unreadable.append(name)
                continue
            values[name] = str(payload.get("value") or "")
        if name in BOT_AUTHOR_VARIABLES:
            checked.append(name)
    repo_access_confirmed = bool(values)
    if variable_values is None and not_found and not repo_access_confirmed:
        list_payload, _ = _github_api_json(gh_path, f"repos/{slug}/actions/variables?per_page=1", http_timeout=http_timeout)
        repo_access_confirmed = isinstance(list_payload, Mapping)
    if variable_values is None and not_found:
        if not repo_access_confirmed:
            unreadable.extend(name for name in not_found if name not in unreadable)
        elif is_org_repo:
            org_found, org_complete = _probe_org_inherited_variables(
                gh_path=gh_path, slug=slug, names=not_found, http_timeout=http_timeout
            )
            for name in not_found:
                if name in org_found:
                    values[name] = org_found[name]
                    if name in BOT_AUTHOR_VARIABLES:
                        checked.append(name)
                elif not org_complete and name not in unreadable:
                    unreadable.append(name)
    owners = extract_human_owner_logins(config=config, repo_payload=repo_payload, owner_login_var_value=values.get(OWNER_LOGIN_VARIABLE, ""))
    conflicts = find_human_owner_in_bot_authors(values, owners) if checked else []
    if conflicts:
        joined = ", ".join(conflicts)
        if _author_exclusion_disabled(config, variable_values):
            return DoctorCheck(
                name="github.trusted_authors.human_owner",
                status=STATUS_WARN,
                message=f"{slug} lists a human repository owner login in {joined} (author exclusion is currently disabled via merge_authority_excludes_author: false)",
                detail={
                    "repo": slug,
                    "checked_variables": checked,
                    "conflicting_variables": conflicts,
                    "human_owner_in_bot_authors": True,
                    "author_exclusion_enabled": False,
                    "owner_action": False,
                    "value_hidden": True,
                },
                remediation=f"Author exclusion is currently disabled so human-opened PRs are not blocked as self-audits right now, but removing the human owner login from {joined} and using `github-actions[bot]` or dedicated bot accounts via `local-audit-publication.yml` is still recommended.",
            )
        return DoctorCheck(
            name="github.trusted_authors.human_owner",
            status=STATUS_FAIL,
            message=f"{slug} lists a human repository owner login in {joined}; v1.8+ author exclusion will treat human-opened PRs as self-audits",
            detail={"repo": slug, "checked_variables": checked, "conflicting_variables": conflicts, "human_owner_in_bot_authors": True, "author_exclusion_enabled": True, "value_hidden": True},
            remediation=f"Remove the human owner login from {joined}: v1.8+ author exclusion treats every PR opened by that human as a self-audit and silently skips applying terminal audit labels. Use `github-actions[bot]` or dedicated bot accounts via `local-audit-publication.yml`.",
        )
    if unreadable:
        return DoctorCheck(
            name="github.trusted_authors.human_owner",
            status=STATUS_WARN,
            message=f"{slug} could not inspect {', '.join(unreadable)} to verify human owner exclusion",
            detail={"repo": slug, "checked_variables": checked, "unreadable_variables": unreadable, "value_hidden": True},
            remediation="Verify `gh auth` can read repository Actions variables and rerun `code-mower doctor --adoption`.",
        )
    if not checked:
        return DoctorCheck(name="github.trusted_authors.human_owner", status=STATUS_SKIP, message=f"{slug} bot author variables were not present to inspect for human owner logins", detail={"repo": slug, "checked_variables": [], "value_hidden": True})
    if not owners:
        return DoctorCheck(
            name="github.trusted_authors.human_owner",
            status=STATUS_SKIP,
            message=f"{slug} human owner login could not be established; configure owner_surface.owner_login or CODE_MOWER_OWNER_LOGIN to verify bot author variables",
            detail={"repo": slug, "checked_variables": checked, "reason": "human_owner_unknown", "value_hidden": True},
        )
    return DoctorCheck(name="github.trusted_authors.human_owner", status=STATUS_PASS, message=f"{slug} bot author variables do not include a human owner login", detail={"repo": slug, "checked_variables": checked, "conflicting_variables": [], "value_hidden": True})


def trusted_author_variable_probe(
    *,
    gh_path: str,
    slug: str,
    variables: Iterable[str],
    http_timeout: int,
) -> dict[str, Any]:
    """Return safe probe results for trusted-author repository variables."""

    statuses: dict[str, str] = {}
    read_errors: dict[str, dict[str, Any]] = {}
    for variable in variables:
        name = str(variable).strip()
        if not name:
            continue
        payload, _detail = _github_api_json(
            gh_path,
            f"repos/{slug}/actions/variables/{name}",
            http_timeout=http_timeout,
        )
        if payload is None:
            statuses[name] = "not_confirmed"
            read_errors[name] = {
                key: value
                for key, value in _detail.items()
                if key
                in {
                    "endpoint",
                    "returncode",
                    "error_type",
                    "parse_error",
                    "output_redacted",
                    "output_line_count",
                }
            }
        elif str(payload.get("value") or "").strip():
            statuses[name] = "present"
        else:
            statuses[name] = "empty"
    return {"statuses": statuses, "read_errors": read_errors}


def trusted_author_variable_statuses(
    *,
    gh_path: str,
    slug: str,
    variables: Iterable[str],
    http_timeout: int,
) -> dict[str, str]:
    """Return safe presence statuses for trusted-author repository variables."""

    probe = trusted_author_variable_probe(
        gh_path=gh_path,
        slug=slug,
        variables=variables,
        http_timeout=http_timeout,
    )
    statuses = probe.get("statuses")
    return dict(statuses) if isinstance(statuses, dict) else {}


__all__ = (
    "BOT_AUTHOR_VARIABLES",
    "check_trusted_bot_authors_human_owner",
    "extract_human_owner_logins",
    "find_human_owner_in_bot_authors",
    "parse_author_list",
    "trusted_author_variable_probe",
    "trusted_author_variable_statuses",
)

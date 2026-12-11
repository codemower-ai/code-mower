"""GitHub repository variable checks for trusted audit-comment authors."""

from __future__ import annotations

from collections.abc import Iterable
import re
from typing import Any, Mapping

from .common import DoctorCheck, STATUS_FAIL, STATUS_PASS, STATUS_SKIP
from .github_api import _github_api_json

BOT_AUTHOR_VARIABLES = ("CLAUDE_AUDIT_BOT_AUTHORS", "CODEX_BOT_AUTHORS")
OWNER_LOGIN_VARIABLE = "CODE_MOWER_OWNER_LOGIN"
_OWNER_LOGIN_PLACEHOLDER = "todo_owner_login"
_AUTHOR_SPLIT_RE = re.compile(r"[\s,]+")


def parse_author_list(raw_value: str) -> tuple[str, ...]:
    return tuple(item.lstrip("@") for item in _AUTHOR_SPLIT_RE.split(raw_value.strip()) if item.lstrip("@"))


def extract_human_owner_logins(
    *, config: Mapping[str, Any] | None = None, repo_payload: Mapping[str, Any] | None = None, owner_login_var_value: str = ""
) -> frozenset[str]:
    candidates: list[str] = []
    owner = repo_payload.get("owner") if isinstance(repo_payload, Mapping) else None
    if isinstance(owner, Mapping) and str(owner.get("type") or "").strip().casefold() == "user" and owner.get("login"):
        candidates.append(str(owner["login"]))
    surface = config.get("owner_surface") if isinstance(config, Mapping) else None
    if isinstance(surface, Mapping) and surface.get("owner_login"):
        candidates.append(str(surface["owner_login"]))
    if owner_login_var_value.strip():
        candidates.append(owner_login_var_value)
    return frozenset(
        login.casefold()
        for raw in candidates
        if (login := raw.strip().lstrip("@")) and login.casefold() != _OWNER_LOGIN_PLACEHOLDER and not login.casefold().endswith("[bot]")
    )


def find_human_owner_in_bot_authors(variable_values: Mapping[str, str], human_owner_logins: Iterable[str]) -> list[str]:
    owners = {login.strip().lstrip("@").casefold() for login in human_owner_logins if login.strip()}
    return sorted(
        name for name in BOT_AUTHOR_VARIABLES
        if owners and ({entry.casefold() for entry in parse_author_list(str(variable_values.get(name) or ""))} & owners)
    )


def check_trusted_bot_authors_human_owner(
    *, gh_path: str, slug: str, repo_payload: Mapping[str, Any], config: Mapping[str, Any],
    http_timeout: int, variable_values: Mapping[str, str] | None = None,
) -> DoctorCheck:
    values: dict[str, str] = {}
    checked: list[str] = []
    for name in (*BOT_AUTHOR_VARIABLES, OWNER_LOGIN_VARIABLE):
        if variable_values is not None:
            if name not in variable_values:
                continue
            values[name] = str(variable_values[name] or "")
        else:
            payload, _ = _github_api_json(gh_path, f"repos/{slug}/actions/variables/{name}", http_timeout=http_timeout)
            if payload is None:
                continue
            values[name] = str(payload.get("value") or "")
        if name in BOT_AUTHOR_VARIABLES:
            checked.append(name)
    if not checked:
        return DoctorCheck(name="github.trusted_authors.human_owner", status=STATUS_SKIP, message=f"{slug} bot author variables were not present to inspect for human owner logins", detail={"repo": slug, "checked_variables": [], "value_hidden": True})
    owners = extract_human_owner_logins(config=config, repo_payload=repo_payload, owner_login_var_value=values.get(OWNER_LOGIN_VARIABLE, ""))
    if not owners:
        return DoctorCheck(
            name="github.trusted_authors.human_owner",
            status=STATUS_SKIP,
            message=f"{slug} human owner login could not be established; configure owner_surface.owner_login or CODE_MOWER_OWNER_LOGIN to verify bot author variables",
            detail={"repo": slug, "checked_variables": checked, "reason": "human_owner_unknown", "value_hidden": True},
        )
    conflicts = find_human_owner_in_bot_authors(values, owners)
    if conflicts:
        joined = ", ".join(conflicts)
        return DoctorCheck(
            name="github.trusted_authors.human_owner",
            status=STATUS_FAIL,
            message=f"{slug} lists a human repository owner login in {joined}; v1.8+ author exclusion will treat human-opened PRs as self-audits",
            detail={"repo": slug, "checked_variables": checked, "conflicting_variables": conflicts, "human_owner_in_bot_authors": True, "value_hidden": True},
            remediation=f"Remove the human owner login from {joined}: v1.8+ author exclusion treats every PR opened by that human as a self-audit and silently skips applying terminal audit labels. Use `github-actions[bot]` or dedicated bot accounts via `local-audit-publication.yml`.",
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

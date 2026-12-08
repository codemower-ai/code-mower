"""GitHub Actions public-repo pull_request_target policy doctor checks."""

from __future__ import annotations

from dataclasses import dataclass
import fnmatch
import json
from pathlib import Path
import re
import shlex
from typing import Any, Mapping, Sequence

from .common import (
    OBSERVER_ADOPTION_POSTURES,
    DoctorCheck,
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_SKIP,
    STATUS_WARN,
)
from .github_api import _github_api_json, _github_api_payload

PULL_REQUEST_TARGET_EVENT = "pull_request_target"
DEFAULT_REQUIRED_POLICY_EVENTS: tuple[str, ...] = (
    "pull_request_target",
    "issue_comment",
    "workflow_run",
    "workflow_dispatch",
)
KNOWN_PRT_WORKFLOW_REQUIRED_EVENTS: dict[str, tuple[str, ...]] = {
    ".github/workflows/code-mower-gate.yml": (
        "pull_request_target",
        "issue_comment",
        "workflow_run",
        "workflow_dispatch",
    ),
    ".github/workflows/local-audit-request.yml": (
        "pull_request_target",
    ),
    ".github/workflows/claude-clear-stale.yml": (
        "pull_request_target",
        "workflow_dispatch",
    ),
    ".github/workflows/codex-clear-stale.yml": (
        "pull_request_target",
        "workflow_dispatch",
    ),
}
_POLICY_SELF_LINK_RE = re.compile(
    r"^https://api\.github\.com/((?:repos/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+|orgs/[A-Za-z0-9._-]+)/actions/policies/\d+)$"
)
_POLICY_PAGE_SIZE = 100
_MAX_POLICY_PAGES = 5


@dataclass(frozen=True)
class InstalledPrtWorkflow:
    """One installed workflow file that triggers on pull_request_target."""

    path: str
    triggers: tuple[str, ...]

    @property
    def required_events(self) -> tuple[str, ...]:
        if self.triggers:
            return tuple(dict.fromkeys((PULL_REQUEST_TARGET_EVENT, *self.triggers)))
        known = KNOWN_PRT_WORKFLOW_REQUIRED_EVENTS.get(
            self.path,
            (PULL_REQUEST_TARGET_EVENT,),
        )
        return tuple(dict.fromkeys((PULL_REQUEST_TARGET_EVENT, *known)))


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    for index, char in enumerate(line):
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif char == "#" and not in_single and not in_double:
            if index == 0 or line[index - 1].isspace():
                return line[:index]
    return line


def _clean_yaml_scalar(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        text = text[1:-1].strip()
    return text


_PYYAML_UNAVAILABLE = object()


def _extract_triggers_with_pyyaml(content: str) -> tuple[str, ...] | None | object:
    try:
        import yaml
    except ImportError:
        return _PYYAML_UNAVAILABLE
    try:
        parsed = yaml.safe_load(content)
    except (yaml.YAMLError, ValueError):
        return None
    if not isinstance(parsed, Mapping):
        return ()
    # YAML 1.1 (used by PyYAML) parses unquoted `on:` as boolean True.
    on_value: Any = None
    if "on" in parsed:
        on_value = parsed["on"]
    else:
        for key, value in parsed.items():
            if key is True:
                on_value = value
                break
    if on_value is None:
        return ()
    events: list[str] = []
    if isinstance(on_value, str):
        name = on_value.strip()
        if name:
            events.append(name)
    elif isinstance(on_value, list):
        for item in on_value:
            if isinstance(item, str) and item.strip():
                events.append(item.strip())
    elif isinstance(on_value, Mapping):
        for key in on_value:
            if isinstance(key, str) and key.strip():
                events.append(key.strip())
    return tuple(dict.fromkeys(events))


def _extract_balanced_flow(
    lines: Sequence[str],
    start_index: int,
    inline_value: str,
    open_ch: str,
    close_ch: str,
) -> str | None:
    """Return inner text of a balanced ``[...]`` or ``{...}`` flow construct, or ``None``."""

    chunks = [inline_value]
    cursor = start_index + 1
    while True:
        combined = "\n".join(chunks)
        in_single = False
        in_double = False
        escaped = False
        depth = 0
        index = 0
        length = len(combined)
        while index < length:
            ch = combined[index]
            if in_single:
                if ch == "'":
                    if index + 1 < length and combined[index + 1] == "'":
                        index += 2
                        continue
                    in_single = False
            elif in_double:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_double = False
            else:
                if ch == "'":
                    in_single = True
                elif ch == '"':
                    in_double = True
                elif ch == open_ch:
                    depth += 1
                elif ch == close_ch:
                    depth -= 1
                    if depth == 0:
                        trailing = combined[index + 1 :].strip()
                        if trailing:
                            return None
                        return combined[1:index]
                    if depth < 0:
                        return None
            index += 1
        if cursor >= len(lines):
            return None
        chunks.append(_strip_yaml_comment(lines[cursor]).strip())
        cursor += 1


def _split_top_level_flow_items(inner: str) -> list[str] | None:
    """Split flow sequence/mapping items on top-level commas, respecting nesting and quotes."""

    items: list[str] = []
    current: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    brace_depth = 0
    bracket_depth = 0
    index = 0
    length = len(inner)
    while index < length:
        ch = inner[index]
        if in_single:
            current.append(ch)
            if ch == "'":
                if index + 1 < length and inner[index + 1] == "'":
                    current.append(inner[index + 1])
                    index += 2
                    continue
                in_single = False
        elif in_double:
            current.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        else:
            if ch == "'":
                in_single = True
                current.append(ch)
            elif ch == '"':
                in_double = True
                current.append(ch)
            elif ch == "{":
                brace_depth += 1
                current.append(ch)
            elif ch == "}":
                brace_depth -= 1
                if brace_depth < 0:
                    return None
                current.append(ch)
            elif ch == "[":
                bracket_depth += 1
                current.append(ch)
            elif ch == "]":
                bracket_depth -= 1
                if bracket_depth < 0:
                    return None
                current.append(ch)
            elif ch == "," and brace_depth == 0 and bracket_depth == 0:
                items.append("".join(current))
                current = []
            else:
                current.append(ch)
        index += 1
    if in_single or in_double or brace_depth != 0 or bracket_depth != 0:
        return None
    tail = "".join(current)
    if tail.strip():
        items.append(tail)
    return items


def _flow_mapping_entry_key(entry: str) -> str | None:
    in_single = False
    in_double = False
    escaped = False
    brace_depth = 0
    bracket_depth = 0
    index = 0
    length = len(entry)
    while index < length:
        ch = entry[index]
        if in_single:
            if ch == "'":
                if index + 1 < length and entry[index + 1] == "'":
                    index += 2
                    continue
                in_single = False
        elif in_double:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        else:
            if ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
            elif ch == "{":
                brace_depth += 1
            elif ch == "}":
                brace_depth -= 1
            elif ch == "[":
                bracket_depth += 1
            elif ch == "]":
                bracket_depth -= 1
            elif ch == ":" and brace_depth == 0 and bracket_depth == 0:
                return _clean_yaml_scalar(entry[:index])
        index += 1
    return None


def _extract_triggers_stdlib_checked(content: str) -> tuple[str, ...] | None:
    lines = content.splitlines()
    on_index: int | None = None
    inline_value = ""
    for index, raw_line in enumerate(lines):
        cleaned = _strip_yaml_comment(raw_line).rstrip()
        if not cleaned.strip():
            continue
        if cleaned != cleaned.lstrip():
            continue
        match = re.match(r"^(?:on|'on'|\"on\")\s*:(.*)$", cleaned)
        if match:
            on_index = index
            inline_value = match.group(1).strip()
            break
    if on_index is None:
        return ()

    events: list[str] = []
    if inline_value:
        if inline_value.startswith("["):
            inner = _extract_balanced_flow(lines, on_index, inline_value, "[", "]")
            if inner is None:
                return None
            items = _split_top_level_flow_items(inner)
            if items is None:
                return None
            for item in items:
                name = _clean_yaml_scalar(item)
                if name:
                    events.append(name)
        elif inline_value.startswith("{"):
            inner = _extract_balanced_flow(lines, on_index, inline_value, "{", "}")
            if inner is None:
                return None
            items = _split_top_level_flow_items(inner)
            if items is None:
                return None
            for entry in items:
                if not entry.strip():
                    continue
                key = _flow_mapping_entry_key(entry)
                if key is None:
                    return None
                if key:
                    events.append(key)
        else:
            if inline_value.startswith(("&", "*", "|", ">", "?", "!")):
                return None
            name = _clean_yaml_scalar(inline_value)
            if not name or any(ch.isspace() for ch in name):
                return None
            events.append(name)
        return tuple(dict.fromkeys(events))

    block_kind: str | None = None
    child_indent: int | None = None
    for offset, raw_line in enumerate(lines[on_index + 1 :], start=on_index + 1):
        cleaned = _strip_yaml_comment(raw_line).rstrip()
        stripped = cleaned.lstrip()
        if not stripped:
            continue
        indent = len(cleaned) - len(stripped)
        if indent == 0 and not (
            stripped.startswith("-") and block_kind in {None, "sequence"}
        ):
            break
        if child_indent is None:
            child_indent = indent
            if stripped.startswith("["):
                inner = _extract_balanced_flow(lines, offset, stripped, "[", "]")
                if inner is None:
                    return None
                items = _split_top_level_flow_items(inner)
                if items is None:
                    return None
                for item in items:
                    name = _clean_yaml_scalar(item)
                    if name:
                        events.append(name)
                return tuple(dict.fromkeys(events))
            if stripped.startswith("{"):
                inner = _extract_balanced_flow(lines, offset, stripped, "{", "}")
                if inner is None:
                    return None
                items = _split_top_level_flow_items(inner)
                if items is None:
                    return None
                for entry in items:
                    if not entry.strip():
                        continue
                    key = _flow_mapping_entry_key(entry)
                    if key is None:
                        return None
                    if key:
                        events.append(key)
                return tuple(dict.fromkeys(events))
        if indent < child_indent:
            return None
        if indent > child_indent:
            if block_kind == "scalar":
                return None
            continue
        if stripped.startswith("-") and (len(stripped) == 1 or stripped[1].isspace()):
            if block_kind not in {None, "sequence"}:
                return None
            block_kind = "sequence"
            item = _clean_yaml_scalar(stripped[1:])
            if (
                not item
                or any(ch in item for ch in "{}[]")
                or item.startswith(("&", "*", "|", ">", "?", "!"))
            ):
                return None
            events.append(item)
        elif ":" in stripped:
            if block_kind not in {None, "mapping"}:
                return None
            block_kind = "mapping"
            key = _clean_yaml_scalar(stripped.split(":", 1)[0])
            if not key or key.startswith(("&", "*", "?", "!")):
                return None
            events.append(key)
        else:
            if block_kind is not None:
                return None
            if stripped.startswith(("&", "*", "|", ">", "?", "!")):
                return None
            scalar = _clean_yaml_scalar(stripped)
            if not scalar or any(ch.isspace() for ch in scalar):
                return None
            block_kind = "scalar"
            events.append(scalar)
    return tuple(dict.fromkeys(events))


def _extract_triggers_stdlib(content: str) -> tuple[str, ...]:
    parsed = _extract_triggers_stdlib_checked(content)
    return () if parsed is None else parsed


def _extract_workflow_triggers_checked(content: str) -> tuple[str, ...] | None:
    parsed = _extract_triggers_with_pyyaml(content)
    if parsed is _PYYAML_UNAVAILABLE:
        return _extract_triggers_stdlib_checked(content)
    if parsed is None:
        return None
    assert isinstance(parsed, tuple)
    return parsed


def extract_workflow_triggers(content: str) -> tuple[str, ...]:
    """Return top-level GitHub Actions trigger event names from workflow YAML.

    Uses PyYAML (``yaml.safe_load``) when available so multiline flow sequences,
    nested flow mappings, zero-indented block sequences, and YAML 1.1 ``on`` /
    ``True`` keys parse reliably, with a pure-stdlib fallback for environments
    without PyYAML.
    """

    parsed = _extract_workflow_triggers_checked(content)
    return () if parsed is None else parsed


def scan_pull_request_target_workflows(
    repo_root: Path,
) -> tuple[tuple[InstalledPrtWorkflow, ...], list[dict[str, str]]]:
    """Scan ``.github/workflows`` for ``pull_request_target`` workflows and read errors."""

    workflows_dir = repo_root / ".github" / "workflows"
    try:
        is_workflows_dir = workflows_dir.is_dir()
    except OSError as exc:
        return (), [{"workflow": ".github/workflows", "error_type": exc.__class__.__name__}]
    if not is_workflows_dir:
        return (), []
    discovered: list[InstalledPrtWorkflow] = []
    unreadable: list[dict[str, str]] = []
    try:
        entries = list(workflows_dir.iterdir())
    except OSError as exc:
        return (), [{"workflow": ".github/workflows", "error_type": exc.__class__.__name__}]
    candidates: list[Path] = []
    for path in sorted(entries, key=lambda item: item.name):
        if path.suffix.lower() not in {".yml", ".yaml"}:
            continue
        rel_path = f".github/workflows/{path.name}"
        try:
            is_file = path.is_file()
        except OSError as exc:
            unreadable.append(
                {"workflow": rel_path, "error_type": exc.__class__.__name__}
            )
            continue
        if is_file:
            candidates.append(path)
    for workflow_file in candidates:
        rel_path = f".github/workflows/{workflow_file.name}"
        try:
            content = workflow_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            unreadable.append(
                {"workflow": rel_path, "error_type": exc.__class__.__name__}
            )
            continue
        triggers = _extract_workflow_triggers_checked(content)
        if triggers is None:
            unreadable.append(
                {"workflow": rel_path, "error_type": "WorkflowParseError"}
            )
            continue
        if PULL_REQUEST_TARGET_EVENT not in triggers:
            continue
        discovered.append(InstalledPrtWorkflow(path=rel_path, triggers=triggers))
    return tuple(discovered), unreadable


def discover_pull_request_target_workflows(
    repo_root: Path,
) -> tuple[InstalledPrtWorkflow, ...]:
    """Scan ``.github/workflows`` for workflows triggered by ``pull_request_target``."""

    discovered, _unreadable = scan_pull_request_target_workflows(repo_root)
    return discovered


def _normalize_workflow_path(path: str) -> str:
    text = str(path or "").strip()
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")


def _workflow_pattern_matches(pattern: str, workflow_path: str) -> bool:
    raw = str(pattern or "").strip()
    if not raw:
        return False
    if raw == "~ALL":
        return True
    normalized_pattern = _normalize_workflow_path(raw)
    normalized_path = _normalize_workflow_path(workflow_path)
    return normalized_path == normalized_pattern or fnmatch.fnmatchcase(
        normalized_path,
        normalized_pattern,
    )


def _policy_matches_workflow(policy: Mapping[str, Any], workflow_path: str) -> bool:
    conditions = policy.get("conditions")
    if not isinstance(conditions, Mapping):
        return False
    workflow_condition = conditions.get("workflow_path")
    if not isinstance(workflow_condition, Mapping):
        return False
    includes = workflow_condition.get("include")
    if not isinstance(includes, Sequence) or isinstance(includes, (str, bytes)):
        return False
    if not any(_workflow_pattern_matches(str(pattern), workflow_path) for pattern in includes):
        return False
    excludes = workflow_condition.get("exclude")
    if isinstance(excludes, Sequence) and not isinstance(excludes, (str, bytes)):
        if any(_workflow_pattern_matches(str(pattern), workflow_path) for pattern in excludes):
            return False
    return True


def _policy_allowed_events_sets(policy: Mapping[str, Any]) -> list[set[str]]:
    rules = policy.get("rules")
    if not isinstance(rules, list):
        return []
    allowed_sets: list[set[str]] = []
    for rule in rules:
        if not isinstance(rule, Mapping):
            continue
        if str(rule.get("type") or "").strip() != "restrict_action_events":
            continue
        parameters = rule.get("parameters")
        if not isinstance(parameters, Mapping):
            continue
        raw_events = parameters.get("allowed_events")
        if isinstance(raw_events, Sequence) and not isinstance(raw_events, (str, bytes)):
            allowed_sets.append(
                {str(event).strip() for event in raw_events if str(event).strip()}
            )
    return allowed_sets


def _policy_has_inline_definition(policy: Mapping[str, Any]) -> bool:
    return isinstance(policy.get("conditions"), Mapping) and isinstance(
        policy.get("rules"), list
    )


def _policy_detail_endpoint(slug: str, summary: Mapping[str, Any]) -> str | None:
    links = summary.get("_links")
    if isinstance(links, Mapping):
        self_link = links.get("self")
        if isinstance(self_link, Mapping):
            href = str(self_link.get("href") or "").strip()
            match = _POLICY_SELF_LINK_RE.match(href)
            if match:
                return match.group(1)
    policy_id = summary.get("id")
    if isinstance(policy_id, int) and policy_id > 0:
        return f"repos/{slug}/actions/policies/{policy_id}"
    if isinstance(policy_id, str) and policy_id.isdigit() and int(policy_id) > 0:
        return f"repos/{slug}/actions/policies/{policy_id}"
    return None


def _extract_policy_list(payload: Any) -> tuple[list[Mapping[str, Any]] | None, int | None]:
    if isinstance(payload, list):
        if any(not isinstance(item, Mapping) for item in payload):
            return None, None
        return list(payload), None
    if isinstance(payload, Mapping):
        raw_policies = payload.get("policies")
        if isinstance(raw_policies, list):
            if any(not isinstance(item, Mapping) for item in raw_policies):
                return None, None
            total_count = payload.get("total_count")
            total = (
                int(total_count)
                if isinstance(total_count, int) and not isinstance(total_count, bool)
                else None
            )
            return list(raw_policies), total
    return None, None


def _policy_identity_key(policy: Mapping[str, Any]) -> str | None:
    policy_id = policy.get("id")
    if isinstance(policy_id, int) and not isinstance(policy_id, bool):
        return f"id:{policy_id}"
    if isinstance(policy_id, str) and policy_id.strip():
        return f"id:{policy_id.strip()}"
    node_id = policy.get("node_id")
    if isinstance(node_id, str) and node_id.strip():
        return f"node_id:{node_id.strip()}"
    return None


def _fetch_repo_actions_policies(
    *,
    gh_path: str,
    slug: str,
    http_timeout: int,
    per_page: int | None = None,
) -> tuple[list[Mapping[str, Any]] | None, dict[str, Any]]:
    page_size = _POLICY_PAGE_SIZE if per_page is None else per_page
    payload, detail = _github_api_payload(
        gh_path,
        f"repos/{slug}/actions/policies?per_page={page_size}",
        http_timeout=http_timeout,
    )
    if payload is None:
        return None, detail
    policies, total_count = _extract_policy_list(payload)
    if policies is None:
        detail["parse_error"] = "missing_policies_list"
        return None, detail

    unique_policies: list[Mapping[str, Any]] = []
    seen_keys: set[str] = set()
    missing_identity = False

    def _record_page(items: Sequence[Mapping[str, Any]]) -> int:
        nonlocal missing_identity
        added = 0
        for item in items:
            key = _policy_identity_key(item)
            if key is None:
                missing_identity = True
                continue
            if key in seen_keys:
                continue
            seen_keys.add(key)
            unique_policies.append(item)
            added += 1
        return added

    _record_page(policies)
    expected_total = total_count
    last_page_count = len(policies)
    page = 2
    truncation_reason = ""
    if missing_identity:
        truncation_reason = "missing_policy_identity"
    elif (
        expected_total is not None
        and len(unique_policies) < expected_total
        and last_page_count == 0
    ):
        truncation_reason = "empty_first_page"

    def _more_pages_expected() -> bool:
        if expected_total is not None:
            return len(unique_policies) < expected_total
        return last_page_count >= page_size

    while not truncation_reason and _more_pages_expected() and page <= _MAX_POLICY_PAGES:
        page_payload, page_detail = _github_api_payload(
            gh_path,
            f"repos/{slug}/actions/policies?per_page={page_size}&page={page}",
            http_timeout=http_timeout,
        )
        if page_payload is None:
            return None, page_detail
        page_items, page_total = _extract_policy_list(page_payload)
        if page_items is None:
            page_detail["parse_error"] = "missing_policies_list"
            return None, page_detail
        if page_total is not None:
            expected_total = (
                page_total
                if expected_total is None
                else max(expected_total, page_total)
            )
        if not page_items:
            if expected_total is not None:
                truncation_reason = "empty_page_before_total_count"
            last_page_count = 0
            break
        added = _record_page(page_items)
        if missing_identity:
            truncation_reason = "missing_policy_identity"
            break
        if added == 0:
            truncation_reason = "duplicate_policy_page"
            break
        last_page_count = len(page_items)
        page += 1
    if truncation_reason or _more_pages_expected():
        detail["truncated"] = True
        detail["loaded_policy_count"] = len(unique_policies)
        if expected_total is not None:
            detail["total_count"] = expected_total
        detail["truncation_reason"] = truncation_reason or "page_limit_reached"
        return None, detail
    return unique_policies, detail


def recommended_pull_request_target_policy(
    workflows: Sequence[InstalledPrtWorkflow],
) -> dict[str, Any]:
    """Build the minimal scoped GitHub Actions policy payload for installed workflows."""

    workflow_paths = [workflow.path for workflow in workflows]
    discovered_events: list[str] = []
    for workflow in workflows:
        for event in workflow.required_events:
            if event not in discovered_events:
                discovered_events.append(event)
    events: list[str] = [
        event for event in DEFAULT_REQUIRED_POLICY_EVENTS if event in discovered_events
    ]
    for event in discovered_events:
        if event not in events:
            events.append(event)
    if not events:
        events.append(PULL_REQUEST_TARGET_EVENT)
    return {
        "name": "Allow Code Mower pull_request_target workflows",
        "target": "actions",
        "enforcement": "active",
        "conditions": {
            "workflow_path": {
                "include": workflow_paths,
                "exclude": [],
            }
        },
        "rules": [
            {
                "type": "restrict_action_events",
                "parameters": {
                    "allowed_events": events,
                },
            }
        ],
    }


def _describe_conflicting_policy(conflict: Mapping[str, Any]) -> str:
    policy_id = conflict.get("id")
    name = str(conflict.get("name") or "").strip()
    label = f"policy #{policy_id}" if policy_id not in (None, "") else "unnamed policy"
    if name:
        label = f"{label} ({name!r})"
    excluded = conflict.get("excluded_events") or []
    if excluded:
        label = f"{label} excluding {', '.join(str(item) for item in excluded)}"
    return label


def _policy_remediation(
    *,
    slug: str,
    recommended_policy: Mapping[str, Any],
    api_unavailable: bool = False,
    conflicting_policies: Sequence[Mapping[str, Any]] = (),
    missing_workflows: Sequence[str] = (),
) -> str:
    if conflicting_policies:
        conflict_summary = "; ".join(
            _describe_conflicting_policy(conflict) for conflict in conflicting_policies
        )
        required_events = recommended_policy["rules"][0]["parameters"]["allowed_events"]
        missing_note = (
            f" Also ensure uncovered workflow(s) ({', '.join(missing_workflows)}) are covered "
            "by an active policy."
            if missing_workflows
            else ""
        )
        return (
            f"Existing active Actions policy/policies restrict required workflow events "
            f"({conflict_summary}). Because active GitHub Actions policies intersect, "
            "creating another policy will not override an existing restriction. Update or "
            "review the conflicting policy at "
            f"https://github.com/{slug}/settings/actions/rules (or organization Actions "
            "policies if inherited) so `restrict_action_events.allowed_events` includes "
            f"{', '.join(required_events)}.{missing_note} (see docs/github-setup.md)."
        )
    policy_json = json.dumps(recommended_policy, separators=(",", ":"))
    endpoint_arg = shlex.quote(f"repos/{slug}/actions/policies")
    policy_arg = shlex.quote(policy_json)
    prefix = (
        f"Could not read GitHub Actions policies for {slug}; verify with a "
        f"repository admin token via `gh api {endpoint_arg}`. "
        if api_unavailable
        else ""
    )
    return (
        f"{prefix}Starting 2026-12-02, GitHub blocks `pull_request_target` "
        "workflows on public repositories by default unless an active repository "
        "or organization Actions policy allows them. Create an active scoped "
        f"policy at https://github.com/{slug}/settings/actions/rules or via "
        f"`gh api -X POST {endpoint_arg} --input - <<< {policy_arg}` "
        "(see docs/github-setup.md)."
    )


def _evaluate_active_policies(
    workflows: Sequence[InstalledPrtWorkflow],
    active_policies: Sequence[Mapping[str, Any]],
) -> tuple[
    list[str],
    list[str],
    dict[str, list[str]],
    list[int | str],
    list[dict[str, Any]],
]:
    covered_workflows: list[str] = []
    missing_workflows: list[str] = []
    missing_events_by_workflow: dict[str, list[str]] = {}
    matching_policy_ids: list[int | str] = []
    conflicts_by_key: dict[tuple[Any, str], dict[str, Any]] = {}

    for workflow in workflows:
        effective_allowed: set[str] | None = None
        matched_ids: list[int | str] = []
        for policy in active_policies:
            target = str(policy.get("target") or "actions").strip()
            if target and target != "actions":
                continue
            if not _policy_matches_workflow(policy, workflow.path):
                continue
            allowed_sets = _policy_allowed_events_sets(policy)
            if not allowed_sets:
                continue
            policy_id = policy.get("id")
            if isinstance(policy_id, (int, str)) and policy_id != "":
                matched_ids.append(policy_id)
            policy_effective: set[str] | None = None
            for allowed in allowed_sets:
                policy_effective = (
                    set(allowed)
                    if policy_effective is None
                    else (policy_effective & allowed)
                )
                effective_allowed = (
                    set(allowed)
                    if effective_allowed is None
                    else (effective_allowed & allowed)
                )
            assert policy_effective is not None
            excluded = [
                event
                for event in workflow.required_events
                if event not in policy_effective
            ]
            if excluded:
                policy_name = str(policy.get("name") or "")
                key = (policy_id, policy_name)
                entry = conflicts_by_key.setdefault(
                    key,
                    {
                        "id": policy_id,
                        "name": policy_name,
                        "source_type": str(policy.get("source_type") or ""),
                        "workflows": [],
                        "excluded_events": [],
                    },
                )
                if workflow.path not in entry["workflows"]:
                    entry["workflows"].append(workflow.path)
                for event in excluded:
                    if event not in entry["excluded_events"]:
                        entry["excluded_events"].append(event)
        if effective_allowed is None:
            missing_workflows.append(workflow.path)
            continue
        missing_events = [
            event for event in workflow.required_events if event not in effective_allowed
        ]
        if missing_events:
            missing_events_by_workflow[workflow.path] = missing_events
        else:
            covered_workflows.append(workflow.path)
            for policy_id in matched_ids:
                if policy_id not in matching_policy_ids:
                    matching_policy_ids.append(policy_id)
    return (
        covered_workflows,
        missing_workflows,
        missing_events_by_workflow,
        matching_policy_ids,
        list(conflicts_by_key.values()),
    )


def check_pull_request_target_policy(
    *,
    gh_path: str,
    slug: str,
    is_private: bool,
    repo_root: Path | None,
    http_timeout: int,
    adoption: bool = False,
    adoption_posture: str = "reviewer-gate",
) -> DoctorCheck:
    """Verify public repos have an active GitHub Actions policy for pull_request_target."""

    if is_private:
        return DoctorCheck(
            name="github.actions.pull_request_target_policy",
            status=STATUS_SKIP,
            message=(
                f"{slug} is private; GitHub's public-repo pull_request_target "
                "default policy block does not apply"
            ),
            detail={
                "repo": slug,
                "private": True,
                "reason": "private_repository",
            },
        )

    if not slug or not gh_path:
        return DoctorCheck(
            name="github.actions.pull_request_target_policy",
            status=STATUS_SKIP,
            message=(
                "skipped pull_request_target Actions policy check "
                "(GitHub repository slug or gh CLI unavailable)"
            ),
            detail={
                "repo": slug,
                "private": False,
                "reason": "missing_github_target",
            },
        )

    if repo_root is None:
        return DoctorCheck(
            name="github.actions.pull_request_target_policy",
            status=STATUS_SKIP,
            message=(
                f"{slug} skipped pull_request_target Actions policy check "
                "(no local checkout to inspect .github/workflows)"
            ),
            detail={
                "repo": slug,
                "private": False,
                "reason": "no_local_checkout",
            },
        )

    workflows, unreadable_workflows = scan_pull_request_target_workflows(repo_root)
    if not workflows:
        if unreadable_workflows:
            return DoctorCheck(
                name="github.actions.pull_request_target_policy",
                status=STATUS_WARN,
                message=(
                    f"could not read {len(unreadable_workflows)} workflow file(s) "
                    f"for {slug} to check pull_request_target policy requirements"
                ),
                detail={
                    "repo": slug,
                    "private": False,
                    "owner_action": True,
                    "owner_action_kind": "github_actions_pull_request_target_workflow_discovery",
                    "installed_workflows": [],
                    "unreadable_workflows": unreadable_workflows,
                },
                remediation=(
                    "Fix unreadable or non-UTF-8 workflow files under "
                    ".github/workflows/, then rerun `code-mower doctor --github`."
                ),
            )
        return DoctorCheck(
            name="github.actions.pull_request_target_policy",
            status=STATUS_SKIP,
            message=f"{slug} has no pull_request_target workflows installed",
            detail={
                "repo": slug,
                "private": False,
                "reason": "no_pull_request_target_workflows",
                "installed_workflows": [],
            },
        )

    installed_paths = [workflow.path for workflow in workflows]
    recommended_policy = recommended_pull_request_target_policy(workflows)
    required_events = list(recommended_policy["rules"][0]["parameters"]["allowed_events"])
    base_detail: dict[str, Any] = {
        "repo": slug,
        "private": False,
        "installed_workflows": installed_paths,
        "required_events": required_events,
    }
    if unreadable_workflows:
        base_detail["unreadable_workflows"] = unreadable_workflows

    policy_summaries, list_detail = _fetch_repo_actions_policies(
        gh_path=gh_path,
        slug=slug,
        http_timeout=http_timeout,
    )
    if policy_summaries is None:
        http_status = list_detail.get("http_status")
        if list_detail.get("truncated"):
            loaded = list_detail.get("loaded_policy_count", 0)
            total = list_detail.get("total_count")
            reason_text = (
                f"incomplete policy listing: loaded {loaded} of {total} policies"
                if total is not None
                else f"incomplete policy listing: loaded {loaded} policies before reaching page limit"
            )
        elif http_status == 403:
            reason_text = "HTTP 403; repository Administration read permission may be required"
        elif http_status == 404:
            reason_text = "HTTP 404; Actions policies API unavailable or insufficient token scope"
        else:
            reason_text = "GitHub Actions policies API could not be queried"
        return DoctorCheck(
            name="github.actions.pull_request_target_policy",
            status=STATUS_WARN,
            message=(
                f"could not inspect GitHub Actions policies for {slug} ({reason_text})"
            ),
            detail={
                **base_detail,
                "owner_action": True,
                "owner_action_kind": "github_actions_pull_request_target_policy_visibility",
                "policies_check": list_detail,
                "recommended_policy": recommended_policy,
            },
            remediation=_policy_remediation(
                slug=slug,
                recommended_policy=recommended_policy,
                api_unavailable=True,
            ),
        )

    active_policies: list[Mapping[str, Any]] = []
    inactive_policies: list[dict[str, Any]] = []
    incomplete_policy_checks: list[dict[str, Any]] = []
    for summary in policy_summaries:
        enforcement = str(summary.get("enforcement") or "").strip().lower()
        if enforcement != "active":
            inactive_policies.append(
                {
                    "id": summary.get("id"),
                    "name": str(summary.get("name") or ""),
                    "enforcement": enforcement or "unknown",
                }
            )
            continue
        if _policy_has_inline_definition(summary):
            active_policies.append(summary)
            continue
        endpoint = _policy_detail_endpoint(slug, summary)
        if not endpoint:
            incomplete_policy_checks.append(
                {"id": summary.get("id"), "reason": "missing_policy_endpoint"}
            )
            continue
        full_policy, policy_detail = _github_api_json(
            gh_path,
            endpoint,
            http_timeout=http_timeout,
        )
        if full_policy is None:
            incomplete_policy_checks.append(
                {
                    "id": summary.get("id"),
                    **policy_detail,
                }
            )
            continue
        if not _policy_has_inline_definition(full_policy):
            incomplete_policy_checks.append(
                {
                    "id": summary.get("id"),
                    "endpoint": endpoint,
                    "reason": "incomplete_policy_definition",
                }
            )
            continue
        active_policies.append(full_policy)

    (
        covered_workflows,
        missing_workflows,
        missing_events_by_workflow,
        matching_policy_ids,
        conflicting_policies,
    ) = _evaluate_active_policies(workflows, active_policies)

    if incomplete_policy_checks:
        return DoctorCheck(
            name="github.actions.pull_request_target_policy",
            status=STATUS_WARN,
            message=(
                f"could not inspect {len(incomplete_policy_checks)} active GitHub "
                f"Actions policy definition(s) for {slug}"
            ),
            detail={
                **base_detail,
                "owner_action": True,
                "owner_action_kind": "github_actions_pull_request_target_policy_visibility",
                "policy_count": len(policy_summaries),
                "active_policy_count": len(active_policies),
                "inactive_policy_count": len(inactive_policies),
                "covered_workflows": covered_workflows,
                "missing_workflows": missing_workflows,
                "missing_events_by_workflow": missing_events_by_workflow,
                "conflicting_policies": conflicting_policies,
                "incomplete_policy_checks": incomplete_policy_checks,
                "recommended_policy": recommended_policy,
            },
            remediation=_policy_remediation(
                slug=slug,
                recommended_policy=recommended_policy,
                api_unavailable=True,
                conflicting_policies=conflicting_policies,
                missing_workflows=missing_workflows,
            ),
        )

    if not missing_workflows and not missing_events_by_workflow:
        if unreadable_workflows:
            return DoctorCheck(
                name="github.actions.pull_request_target_policy",
                status=STATUS_WARN,
                message=(
                    f"{slug} active GitHub Actions policy covers readable "
                    f"pull_request_target workflow(s), but {len(unreadable_workflows)} "
                    "workflow file(s) could not be read"
                ),
                detail={
                    **base_detail,
                    "owner_action": True,
                    "owner_action_kind": "github_actions_pull_request_target_workflow_discovery",
                    "policy_count": len(policy_summaries),
                    "active_policy_count": len(active_policies),
                    "inactive_policy_count": len(inactive_policies),
                    "matching_policy_ids": matching_policy_ids,
                    "covered_workflows": covered_workflows,
                    "missing_workflows": [],
                    "missing_events_by_workflow": {},
                    "conflicting_policies": [],
                },
                remediation=(
                    "Fix unreadable or non-UTF-8 workflow files under "
                    ".github/workflows/, then rerun `code-mower doctor --github`."
                ),
            )
        return DoctorCheck(
            name="github.actions.pull_request_target_policy",
            status=STATUS_PASS,
            message=(
                f"{slug} has an active GitHub Actions policy allowing all "
                f"{len(workflows)} installed pull_request_target workflow(s)"
            ),
            detail={
                **base_detail,
                "policy_count": len(policy_summaries),
                "active_policy_count": len(active_policies),
                "inactive_policy_count": len(inactive_policies),
                "matching_policy_ids": matching_policy_ids,
                "covered_workflows": covered_workflows,
                "missing_workflows": [],
                "missing_events_by_workflow": {},
                "conflicting_policies": [],
            },
        )

    status = (
        STATUS_WARN
        if (adoption or adoption_posture in OBSERVER_ADOPTION_POSTURES)
        else STATUS_FAIL
    )
    problems: list[str] = []
    if not active_policies:
        if inactive_policies:
            problems.append(
                f"found {len(inactive_policies)} Actions policy/policies, but none "
                "have enforcement=active"
            )
        else:
            problems.append("no active Actions policy allows pull_request_target workflows")
    else:
        if missing_workflows:
            problems.append(
                "uncovered workflow(s): " + ", ".join(missing_workflows)
            )
        if missing_events_by_workflow:
            event_gaps = [
                f"{path} missing {', '.join(events)}"
                for path, events in missing_events_by_workflow.items()
            ]
            problems.append("missing allowed_events: " + "; ".join(event_gaps))
        if conflicting_policies:
            conflict_labels = ", ".join(
                _describe_conflicting_policy(conflict)
                for conflict in conflicting_policies
            )
            problems.append(f"conflicting active policy: {conflict_labels}")

    return DoctorCheck(
        name="github.actions.pull_request_target_policy",
        status=status,
        message=(
            f"{slug} public-repo pull_request_target workflows may fail with "
            f"startup_failure: {'; '.join(problems)}"
        ),
        detail={
            **base_detail,
            "owner_action": status == STATUS_WARN,
            "owner_action_kind": "github_actions_pull_request_target_policy",
            "adoption_posture": adoption_posture,
            "policy_count": len(policy_summaries),
            "active_policy_count": len(active_policies),
            "inactive_policy_count": len(inactive_policies),
            "inactive_policies": inactive_policies,
            "matching_policy_ids": matching_policy_ids,
            "covered_workflows": covered_workflows,
            "missing_workflows": missing_workflows,
            "missing_events_by_workflow": missing_events_by_workflow,
            "conflicting_policies": conflicting_policies,
            "recommended_policy": recommended_policy,
        },
        remediation=_policy_remediation(
            slug=slug,
            recommended_policy=recommended_policy,
            conflicting_policies=conflicting_policies,
            missing_workflows=missing_workflows,
        ),
    )


__all__ = (
    "DEFAULT_REQUIRED_POLICY_EVENTS",
    "InstalledPrtWorkflow",
    "KNOWN_PRT_WORKFLOW_REQUIRED_EVENTS",
    "PULL_REQUEST_TARGET_EVENT",
    "check_pull_request_target_policy",
    "discover_pull_request_target_workflows",
    "extract_workflow_triggers",
    "recommended_pull_request_target_policy",
    "scan_pull_request_target_workflows",
)

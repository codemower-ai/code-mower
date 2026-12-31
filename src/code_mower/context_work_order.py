"""Minimal retained work-order session-brief helpers for guided context preparation.

Decouples ``context_prepare`` from the frozen legacy ``work_orders`` module so
guided context sessions remain self-contained when ``work_orders`` is retired.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import __version__

WORK_ORDER_SCHEMA = "code_mower.workOrder.v1"
BENCHMARK_EVENT_SCHEMA = "code_mower.benchmarkEvent.v1"
DEFAULT_WORK_ORDER_DIR = Path(".code-mower/work-orders")
DEFAULT_ROLE_LENSES = ("implementation",)
DEFAULT_REVIEW_LANES = ("codex-audit", "claude-audit")
DEFAULT_MAX_WORK_ORDER_BATCH_ITEMS = 10

_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_ACTION_RE = re.compile(
    r"\b(add|build|cap|change|create|delete|document|fix|implement|limit|move|"
    r"record|refactor|reject|remove|rename|replace|ship|support|update|validate|wire)\b",
    re.IGNORECASE,
)
_ACCEPTANCE_RE = re.compile(r"\b(acceptance|assert|criteria|must|pass(?:es)?|test|verify)\b", re.IGNORECASE)
_STUB_REFERENCE_RE = re.compile(r"^\s*(?:see|refer to|per|as described in)\b", re.IGNORECASE)
_BATCH_HEADING_RE = re.compile(r"^\s{0,3}#{1,4}\s+(?:work[- ]?order|task|issue|\d+[.) :-])\b", re.IGNORECASE)
_BATCH_LIST_RE = re.compile(
    r"^\s*(?:[-*]|\d+[.)])\s+(?:\[[ xX]\]\s*)?"
    r"(?:work[- ]?order|task|issue|add|build|create|fix|implement|refactor|update)\b",
    re.IGNORECASE,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _safe_slug(value: Any, fallback: str = "work-order") -> str:
    text = _SAFE_SLUG_RE.sub("-", str(value or "").strip()).strip("._-").lower()
    while ".." in text:
        text = text.replace("..", ".")
    return text or fallback


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _work_order_source_rows(source: Mapping[str, Any] | None) -> list[str]:
    if not source:
        return []
    rows = ["", "## Source", "", f"- Source type: `{source.get('type') or 'unknown'}`"]
    for label, key in (("Repository", "repo"), ("Builder", "builder")):
        value = str(source.get(key) or "").strip()
        if value:
            rows.append(f"- {label}: `{value}`")
    issue_url = str(source.get("issue_url") or "").strip()
    issue_number = str(source.get("issue_number") or "").strip()
    if issue_url:
        rows.append(f"- Issue: {issue_url}")
    elif issue_number:
        rows.append(f"- Issue: `{issue_number}`")
    issue_plan_file = str(source.get("issue_plan_file") or "").strip()
    if issue_plan_file:
        rows.append(f"- Issue plan file: `{issue_plan_file}`")
    return rows


def build_work_order_cloud_event(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Build a source-free cloud metadata event for a drafted work order."""
    source = manifest.get("source")
    source = source if isinstance(source, Mapping) else {}
    role_lenses = list(manifest.get("role_lenses") or [])
    review_lanes = list(manifest.get("review_lanes") or [])
    seed = "|".join([
        "code-mower-work-order",
        str(manifest.get("repo") or ""),
        str(source.get("issue_url") or source.get("issue_number") or ""),
        str(manifest.get("slug") or manifest.get("title") or ""),
    ])
    return {
        "schema": BENCHMARK_EVENT_SCHEMA,
        "event_id": str(uuid.uuid5(uuid.NAMESPACE_URL, seed)),
        "event_type": "work_order",
        "created_at": str(manifest.get("created_at") or _utc_now()),
        "repo_slug": str(manifest.get("repo") or source.get("repo") or ""),
        "team_id": "",
        "install_id": "",
        "source": "code-mower-work-order",
        "provider": "code-mower",
        "lens": "planning",
        "status": "drafted",
        "tool": {
            "role": "planner",
            "tool_name": "code-mower",
            "tool_version": __version__,
            "provider": "code-mower",
            "model": "",
            "model_source": "not_applicable",
            "version_source": "package_version",
            "integration": "work-order",
            "lens": "planning",
            "source": "code-mower-work-order",
        },
        "metrics": {"role_lens_count": len(role_lenses), "review_lane_count": len(review_lanes)},
        "dimensions": {
            "source_type": str(source.get("type") or ""),
            "issue_repo": str(source.get("repo") or ""),
            "issue_number": str(source.get("issue_number") or ""),
            "issue_url": str(source.get("issue_url") or ""),
            "issue_plan_file": str(source.get("issue_plan_file") or ""),
            "work_order_file": Path(str(manifest.get("output_path") or "")).name,
            "work_order_manifest_file": Path(str(manifest.get("manifest_path") or "")).name,
            "work_order_slug": str(manifest.get("slug") or ""),
            "role_lenses": role_lenses,
            "review_lanes": review_lanes,
        },
    }


def _is_stub_work_order_body(source_text: str) -> bool:
    text = re.sub(r"[`*_>#\[\]():/]+", " ", source_text)
    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9_.-]*", text)
    if _STUB_REFERENCE_RE.search(source_text) and len(words) < 12:
        return True
    if re.fullmatch(r"\s*(?:todo|tbd|stub|placeholder)\s*[:.]?\s*", text, re.IGNORECASE):
        return True
    return len(words) < 4 and not _ACTION_RE.search(text) and not _ACCEPTANCE_RE.search(text)


def validate_work_order_source_text(
    source_text: str,
    *,
    max_batch_items: int = DEFAULT_MAX_WORK_ORDER_BATCH_ITEMS,
) -> int:
    if max_batch_items < 1:
        raise ValueError("--max-batch-items must be at least 1")
    stripped = source_text.strip()
    if not stripped:
        raise ValueError("work-order draft body is empty; add task detail before drafting")
    lines = stripped.splitlines()
    batch_items = max(
        1,
        sum(1 for line in lines if _BATCH_HEADING_RE.search(line)),
        sum(1 for line in lines if _BATCH_LIST_RE.search(line)),
    )
    if batch_items > max_batch_items:
        raise ValueError(
            f"work-order draft appears to describe {batch_items} tasks; "
            f"split it into <= {max_batch_items} work orders or raise --max-batch-items intentionally"
        )
    if _is_stub_work_order_body(stripped):
        raise ValueError(
            "work-order draft body looks like a stub; include concrete task detail "
            "or acceptance evidence instead of a pointer-only body"
        )
    return batch_items


def render_work_order(
    *,
    title: str,
    source_text: str,
    repo: str = "",
    role_lenses: Sequence[str] = (),
    review_lanes: Sequence[str] = (),
    source: Mapping[str, Any] | None = None,
    context_packet: str | None = None,
) -> str:
    context_rows = ["- TODO: add project-context or external-context manifest paths."]
    if context_packet is not None:
        from .context_packets import _handle

        _handle(context_packet)
        context_rows.extend([
            f"- Context packet: `{context_packet}`",
            "- Obtain private evidence with `code-mower context deliver` as the approved participant; this reference alone grants no access.",
        ])
    lenses = tuple(role_lenses) or DEFAULT_ROLE_LENSES
    lanes = tuple(review_lanes) or DEFAULT_REVIEW_LANES
    lens_blocks = [
        f"### {lens}\n\n"
        "- What would this role add, constrain, or challenge before implementation?\n"
        "- What risks would this role want reviewed before merge?"
        for lens in lenses
    ]
    source_block = "\n".join(_work_order_source_rows(source))
    header = f"# Work Order: {title}\n\nSchema: `{WORK_ORDER_SCHEMA}`\nRepository: `{repo or 'TODO'}`"
    if source_block:
        header = f"{header}\n{source_block}"
    return (
        f"{header}\n\n"
        f"## Objective\n\n{source_text.strip() or 'TODO: describe the work.'}\n\n"
        "## Context\n\n" + "\n".join(context_rows) + "\n\n"
        "## Role/Lens Passes\n\n" + "\n\n".join(lens_blocks) + "\n\n"
        "## Implementation Contract\n\n"
        "- Keep the change scoped to this work order.\n"
        "- Prefer existing repo patterns and native checks.\n"
        "- Record assumptions and unresolved questions explicitly.\n"
        "- Do not use reviewer output as builder input until the builder declares the run complete.\n\n"
        "## Acceptance Criteria\n\n"
        "- TODO: add observable acceptance criteria.\n"
        "- Native repo checks pass.\n"
        "- Code Mower merge bar is clean before merge.\n\n"
        "## Review Lanes\n\n" + "\n".join(f"- {lane}" for lane in lanes) + "\n\n"
        "## Builder Prompt\n\n"
        "Implement the work order above. Use the context files intentionally, preserve the implementation contract, and stop only for a true blocker.\n"
    )


def draft_work_order(
    *,
    title: str,
    source_text: str,
    repo: str = "",
    role_lenses: Sequence[str] = (),
    review_lanes: Sequence[str] = (),
    source: Mapping[str, Any] | None = None,
    output: Path | None = None,
    force: bool = False,
    max_batch_items: int = DEFAULT_MAX_WORK_ORDER_BATCH_ITEMS,
    context_packet: str | None = None,
) -> dict[str, Any]:
    title = title.strip() or next(
        (line.lstrip("#").strip() for line in source_text.splitlines() if line.strip().startswith("#") and line.lstrip("#").strip()),
        "Untitled work order",
    )
    batch_items = validate_work_order_source_text(source_text, max_batch_items=max_batch_items)
    output = output or (DEFAULT_WORK_ORDER_DIR / f"{_safe_slug(title)}.md")
    if output.suffix.lower() == ".json":
        raise ValueError("work-order draft --output must be a Markdown path, not .json")
    manifest_path = output.with_suffix(".json")
    cloud_event_path = output.with_name(f"{output.stem}.cloud-event.json")
    for path in (output, manifest_path, cloud_event_path):
        if path.exists() and not force:
            raise ValueError(f"{path} already exists; pass --force to overwrite")
    effective_lenses = tuple(role_lenses) or DEFAULT_ROLE_LENSES
    effective_lanes = tuple(review_lanes) or DEFAULT_REVIEW_LANES
    source_metadata = dict(source or {})
    if repo and not source_metadata.get("repo"):
        source_metadata["repo"] = repo
    markdown = render_work_order(
        title=title,
        source_text=source_text,
        repo=repo,
        role_lenses=effective_lenses,
        review_lanes=effective_lanes,
        source=source_metadata,
        context_packet=context_packet,
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(markdown, encoding="utf-8")
    manifest = {
        "mode": "work-order-draft",
        "schema": WORK_ORDER_SCHEMA,
        "created_at": _utc_now(),
        "title": title,
        "slug": _safe_slug(title),
        "repo": repo,
        "output_path": str(output),
        "context_manifest": "",
        **({"context_packet": context_packet} if context_packet is not None else {}),
        "role_lenses": list(effective_lenses),
        "review_lanes": list(effective_lanes),
        "max_batch_items": max_batch_items,
        "batch_item_estimate": batch_items,
        "source": source_metadata,
        "cloud_event_path": str(cloud_event_path),
        "manifest_path": str(manifest_path),
    }
    _write_json(manifest_path, manifest)
    _write_json(cloud_event_path, build_work_order_cloud_event(manifest))
    return manifest

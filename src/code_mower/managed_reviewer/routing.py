"""Dual-vendor author-exclusion and provenance-aware lane routing."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from code_mower.vendor_families import normalize_vendor_token, resolve_vendor_family, same_vendor_family

VALID_EVALUATION_KINDS = frozenset({"live_shadow", "live_enforced", "historical_replay"})
PROVIDER_LANES: Mapping[str, str] = {"openai": "codex", "anthropic": "claude"}
_BOT_ALIASES: Mapping[str, str] = {
    "chatgpt-codex-connector": "codex",
    "chatgpt-codex": "codex",
    "claude-code-action": "claude",
}


@dataclass(frozen=True, slots=True)
class LaneSelection:
    status: str
    lanes: tuple[str, ...]
    provenance_status: str
    evaluation_kind: str
    reason: str | None = None


def _normalize_builder_alias(raw: str) -> str:
    cleaned = raw.strip()
    lower = cleaned.lower()
    for prefix in ("code_mower_builder:", "builder:"):
        if lower.startswith(prefix):
            cleaned = cleaned[len(prefix) :].strip()
            break
    if cleaned.lower().endswith("[bot]"):
        cleaned = cleaned[:-5].strip()
    norm = normalize_vendor_token(cleaned.rstrip("/"))
    return _BOT_ALIASES.get(norm, norm)


def select_managed_lanes(
    *,
    builder_vendors: str | Iterable[str] | None,
    evaluation_kind: str | None,
    available_providers: Sequence[str] = ("openai", "anthropic"),
) -> LaneSelection:
    """Select eligible managed reviewer lanes with author-exclusion and provenance policy."""
    if not isinstance(evaluation_kind, str) or evaluation_kind not in VALID_EVALUATION_KINDS:
        return LaneSelection("blocked", (), "unverified", str(evaluation_kind or ""), "invalid_evaluation_kind")

    providers = tuple(dict.fromkeys(p for p in available_providers if isinstance(p, str) and p in PROVIDER_LANES))
    raw_items: tuple[object, ...] = (
        () if builder_vendors is None else ((builder_vendors,) if isinstance(builder_vendors, str) else tuple(builder_vendors))
    )
    known: list[str] = []
    is_unknown = not raw_items
    for item in raw_items:
        if not isinstance(item, str):
            is_unknown = True
            continue
        norm = _normalize_builder_alias(item)
        if not norm or norm == "unknown" or resolve_vendor_family(norm) is None:
            is_unknown = True
        else:
            known.append(norm)

    eligible = tuple(p for p in providers if not any(same_vendor_family(PROVIDER_LANES[p], b) for b in known))
    if is_unknown:
        if evaluation_kind == "live_enforced":
            if set(eligible) >= {"openai", "anthropic"}:
                return LaneSelection("ok", ("openai", "anthropic"), "unverified", evaluation_kind)
            return LaneSelection("blocked", (), "unverified", evaluation_kind, "unverified_provenance_requires_dual_vendor")
        return LaneSelection("ok", eligible, "unverified", evaluation_kind) if eligible else LaneSelection("blocked", (), "unverified", evaluation_kind, "no_eligible_vendor_lane")
    return LaneSelection("ok", eligible, "verified", evaluation_kind) if eligible else LaneSelection("blocked", (), "verified", evaluation_kind, "no_eligible_vendor_lane")

"""Canonical vendor-family and builder/reviewer alias registry (stdlib-only)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
from types import MappingProxyType
from typing import Any


@dataclass(frozen=True, slots=True)
class VendorSpec:
    canonical_lane: str | None
    vendor_family: str
    preflight_provider: str
    aliases: tuple[str, ...]


_TOKEN_SEP_RE = re.compile(r"[\s_]+")

# Cursor rebranded to Grok Build under xAI: cursor*/grok-bot and grok-build/grok/xai
# unify under vendor family "xai" and canonical lane "cursor" while keeping distinct
# preflight/telemetry IDs and permanent backward compatibility.
VENDOR_SPECS: tuple[VendorSpec, ...] = (
    VendorSpec("codex", "openai", "codex", ("codex", "codex-cli", "codex-audit", "codex-review", "openai", "openai-codex", "gpt", "chatgpt")),
    VendorSpec("claude", "anthropic", "claude", ("claude", "claude-code", "claude-cli", "claude-audit", "claude-review", "anthropic")),
    VendorSpec("antigravity", "google", "antigravity", ("antigravity", "agy", "antigravity-cli", "antigravity-audit", "google")),
    VendorSpec("gemini", "google", "gemini", ("gemini", "gemini-cli", "gemini-audit", "google-gemini")),
    VendorSpec("cursor", "xai", "cursor", ("cursor", "cursor-agent", "cursor-cloud-agent", "cursor-bugbot", "cursor-grok-bot", "grok-bot")),
    VendorSpec("cursor", "xai", "grok-build", ("grok", "grok-build", "grok-cli", "grok-audit", "grok-build-audit", "xai")),
    VendorSpec("devin", "cognition", "devin", ("devin", "devin-cli", "devin-cloud", "devin-api-v3", "devin-audit", "cognition")),
    VendorSpec("muse", "muse", "muse", ("muse", "muse-cli", "muse-audit")),
    VendorSpec("hermes", "hermes", "hermes", ("hermes", "hermes-cli", "hermes-audit")),
    VendorSpec("gitar", "gitar", "gitar", ("gitar",)),
    VendorSpec("greptile", "greptile", "greptile", ("greptile",)),
    VendorSpec("qodo", "qodo", "qodo", ("qodo",)),
    VendorSpec("coderabbit", "coderabbit", "coderabbit", ("coderabbit", "coderabbit-cli")),
    VendorSpec("acp", "acp", "acp", ("acp", "acp-bridge")),
    VendorSpec("local-llm", "local", "local-llm", ("local-llm", "openai-compatible")),
    VendorSpec("aider", "aider", "aider", ("aider",)),
    VendorSpec(None, "human", "human", ("human", "operator")),
)

VENDOR_FAMILIES: Mapping[str, str] = MappingProxyType({a: s.vendor_family for s in VENDOR_SPECS for a in s.aliases})
CANONICAL_LANES: Mapping[str, str | None] = MappingProxyType({a: s.canonical_lane for s in VENDOR_SPECS for a in s.aliases})
_PREFLIGHT_BUILDER_LANES = frozenset({"codex", "claude", "antigravity", "gemini", "cursor", "devin", "muse", "hermes", None})
PREFLIGHT_PROVIDERS: Mapping[str, tuple[str, str]] = MappingProxyType(
    {a: (s.preflight_provider, s.vendor_family) for s in VENDOR_SPECS if s.canonical_lane in _PREFLIGHT_BUILDER_LANES for a in s.aliases}
)
LANE_AUTHOR_ALIASES: Mapping[str, str] = MappingProxyType(
    {a: s.canonical_lane for s in VENDOR_SPECS if s.canonical_lane is not None for a in s.aliases if a != s.canonical_lane}
)

# Default Grok Build (formerly Cursor) bot/provenance constants; Wave 2 wires
# GROK_BUILD_FIX_ROUND_MENTIONS and defaults into init.py/config.py.
GROK_BUILD_BOT_AUTHORS: tuple[str, ...] = ("cursor[bot]", "cursor", "grok-build[bot]")
GROK_BUILD_FIX_ROUND_MENTIONS: tuple[str, ...] = ("@Build", "@cursor")
GROK_BUILD_DEFAULT_LABELS: Mapping[str, str] = MappingProxyType({"builder:cursor": "cursor", "builder:grok-bot": "cursor", "builder:grok-build": "cursor"})
GROK_BUILD_DEFAULT_AUTHORS: Mapping[str, str] = MappingProxyType({"cursor[bot]": "cursor", "grok-bot[bot]": "cursor", "grok-build[bot]": "cursor"})
GROK_BUILD_DEFAULT_BRANCH_PREFIXES: Mapping[str, str] = MappingProxyType({"cursor/": "cursor", "grok-build/": "cursor"})
GROK_BUILD_DEFAULT_TRAILERS: Mapping[str, str] = MappingProxyType(
    {"CODE_MOWER_BUILDER:cursor": "cursor", "CODE_MOWER_BUILDER:grok-bot": "cursor", "CODE_MOWER_BUILDER:grok-build": "cursor"}
)


def normalize_vendor_token(raw: object) -> str:
    return _TOKEN_SEP_RE.sub("-", raw.strip().lower()) if isinstance(raw, str) else ""


def resolve_vendor(raw: object) -> tuple[str | None, str] | None:
    token = normalize_vendor_token(raw)
    return (CANONICAL_LANES[token], VENDOR_FAMILIES[token]) if token in VENDOR_FAMILIES else None


def resolve_vendor_family(raw: object) -> str | None:
    return VENDOR_FAMILIES.get(normalize_vendor_token(raw))


def resolve_canonical_lane(raw: object) -> str | None:
    return CANONICAL_LANES.get(normalize_vendor_token(raw))


def resolve_preflight_vendor(raw: object) -> tuple[str, str] | None:
    return PREFLIGHT_PROVIDERS.get(normalize_vendor_token(raw))


def canonicalize_lane_alias(lane: object) -> str:
    if not isinstance(lane, str):
        return ""
    stripped = lane.strip().lower()
    canonical = CANONICAL_LANES.get(normalize_vendor_token(stripped))
    return canonical if canonical is not None else stripped


def same_vendor_family(left: object, right: object) -> bool:
    lt, rt = normalize_vendor_token(left), normalize_vendor_token(right)
    if not lt or not rt:
        return False
    if lt == rt:
        return True
    lf, rf = VENDOR_FAMILIES.get(lt), VENDOR_FAMILIES.get(rt)
    return lf is not None and lf != "human" and lf == rf


def reconciler_lane_aliases(reference_providers: Mapping[str, Any]) -> dict[str, str]:
    """Build normalized lane/provider/label-stem -> canonical-lane aliases for reconcilers."""
    aliases: dict[str, str] = dict(LANE_AUTHOR_ALIASES)
    suffixes = ("-audit-done", "-audit-blocked", "-review-done", "-review-blocked", "-audit", "-review")
    for lane_id, spec in reference_providers.items():
        nl, np = normalize_vendor_token(lane_id), normalize_vendor_token(getattr(spec, "provider", ""))
        canonical = CANONICAL_LANES.get(nl) or CANONICAL_LANES.get(np) or np or nl
        for token in (nl, np):
            if token and token != canonical:
                aliases[token] = canonical
        if (labels := getattr(spec, "labels", None)) is not None:
            for raw_label in (labels.needs, labels.done, labels.blocked):
                stem = raw_label.strip().lower().removeprefix("needs-")
                for suffix in suffixes:
                    if stem.endswith(suffix):
                        stem = stem[: -len(suffix)]
                        break
                if stem and stem != canonical:
                    aliases[stem] = canonical
    return aliases

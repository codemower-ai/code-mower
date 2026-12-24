"""Tier-appropriate `docs/SECURITY.md` threat-model templates for `code-mower init`."""

from __future__ import annotations

import re
from collections.abc import Mapping
from types import MappingProxyType

SECURITY_THREAT_MODEL_PATH = "docs/SECURITY.md"
MAX_SECURITY_THREAT_MODEL_BYTES = 8192

SECURITY_PRESET_TIERS: Mapping[str, str] = MappingProxyType(
    {
        "solo": "Tier 1 — Personal / Internal Tool / Prototype",
        "team": "Tier 2 — Public OSS / Team Production Service",
        "regulated": "Tier 3 — Regulated / High-Assurance / Multi-Tenant System",
    }
)

_REPO_SLUG_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,38}/[A-Za-z0-9_.-]{1,100}\Z")

_TEMPLATE_BODIES: Mapping[str, str] = MappingProxyType(
    {
        "solo": """\
## 1. Assets To Protect

1. **Credentials and API keys:** Local `.env` files, personal tokens, and third-party API keys must never enter git history, logs, PR comments, or error traces.
2. **Workspace and repo data integrity:** Commands and file writes must stay within intended directories and avoid unintended destructive edits.
3. **Outbound network safety:** Only send sensitive data to explicitly configured endpoints.

## 2. Untrusted Inputs

- **External payloads and files:** Treat downloaded files, webhook bodies, and third-party API responses as untrusted; validate schemas, sizes, and paths before acting on them.
- **Subprocess and filesystem paths:** Pass `argv` lists (never `shell=True`) and reject path traversal or unexpected symlinks when processing external input.
- **PR diffs and unmerged branch config:** Do not trust unmerged PR edits to alter merge-gate or security controls.

## 3. Trusted Actors & Boundaries

- **Repository owner / local developer:** Trusted on their own workstation (already has local shell and filesystem access).
- **CI and automation runners:** Trusted to execute default-branch workflows with repo-scoped credentials.

## 4. Explicit Non-Goals (Do Not File Blocking Findings For These)

- **Malicious local user attacking their own workstation:** Local CLI tools assume the operator already has shell access.
- **Multi-tenant SaaS isolation, enterprise RBAC, or formal compliance frameworks:** Out of scope for a single-owner or internal tool.
- **Volumetric L3/L4 DDoS or host-root compromise:** Handled outside application code.
- **Speculative crypto upgrades or theoretical side channels** on non-secret identifiers.
""",
        "team": """\
## 1. Assets To Protect

1. **Authentication secrets and signing keys:** OAuth/session tokens, webhook HMAC secrets, API keys, and private keys must never leak into git history, logs, responses, or traces.
2. **Application and user data:** Protect confidentiality and integrity of persisted state and prevent unauthorized reads or mutations.
3. **CI/CD and merge-gate integrity:** Default-branch policies, workflows, and release artifacts require authorized review and fail-closed validation.
4. **Service stability:** Enforce timeouts and bounded payload sizes on untrusted network boundaries.

## 2. Untrusted Inputs

- **HTTP, RPC, and webhook ingress:** Verify authentication and webhook signatures in constant time before parsing or mutating state, and bound request sizes.
- **User-supplied parameters, paths, URLs, and uploads:** Validate strictly against allowlists, use parameterized queries, reject path traversal/symlinks, and prevent SSRF/injection.
- **PR diffs, comments, and unmerged config:** Treat as untrusted for prompt injection, forged markers, and policy bypass; load authoritative policy from the default branch.
- **Third-party API responses:** Enforce timeouts, schema checks, and fail-closed defaults.

## 3. Trusted Actors & Boundaries

- **Repository maintainers and admins:** Trusted to manage branch protection, releases, secrets, and protected-path approvals.
- **Authenticated production operators and services:** Trusted within their scoped, least-privilege credentials.
- **Local CLI users:** Trusted on their own workstation when running developer subcommands.

## 4. Explicit Non-Goals (Do Not File Blocking Findings For These)

- **Host-root or cloud-account admin compromise:** Defending against an attacker who already controls the host OS or cloud root account is out of scope.
- **Malicious local CLI user attacking their own workstation:** Local developer tools assume existing shell access.
- **Volumetric L3/L4 DDoS:** Mitigated upstream by CDN, WAF, or platform ingress.
- **Speculative crypto upgrades or theoretical side channels** on non-secret identifiers.
""",
        "regulated": """\
## 1. Assets To Protect

1. **Tenant isolation boundaries:** Strictly enforce tenant scoping on every query, cache key, queue message, and storage object (prevent IDOR/BOLA and cross-tenant data leakage).
2. **Regulated PII, PHI, and financial data:** Protect confidentiality and integrity in transit and at rest; never emit raw regulated fields to logs, metrics, or error payloads.
3. **Cryptographic keys, credentials, and audit trails:** Enforce least-privilege short-lived credentials, KMS/HSM boundaries, and tamper-evident audit logging for privileged actions.
4. **Change-control and protected paths:** Changes to `auth/`, `security/`, `migrations/`, CI workflows, and merge-gate policy require explicit human approval.

## 2. Untrusted Inputs

- **All external and cross-tenant requests:** Authenticate, authorize against explicit tenant/role checks, verify webhook/IdP signatures in constant time, and enforce replay and size limits.
- **Serialization, archives, queries, and file paths:** Use strict schemas, parameterized queries, `argv`-only subprocesses, and symlink-safe path containment.
- **PR diffs, branches, and unmerged policy/threat-model edits:** Never trust unmerged branch changes to weaken policy, suppress findings, or bypass approvals.
- **Upstream APIs and identity providers:** Fail closed on timeouts, ambiguous claims, missing signatures, or malformed responses.

## 3. Trusted Actors & Boundaries

- **Designated security/compliance approvers and break-glass admins:** Trusted for audited dual-control approvals, policy changes, and incident overrides.
- **Attested production workloads:** Trusted only within their scoped service identity and short-lived credentials.
- **Default-branch CI and merge-gate enforcement:** Authoritative source for policy, builds, and release verification.

## 4. Explicit Non-Goals (Do Not File Blocking Findings For These)

- **Physical data-center compromise or compromised hardware/KMS root of trust:** Out of scope for application-layer code.
- **Volumetric network-layer DDoS:** Mitigated upstream by edge/WAF/infrastructure controls.
- **Non-security stylistic preferences** in non-critical documentation or comments.
""",
    }
)


def sanitize_repo_slug(repo_slug: str | None) -> str | None:
    """Return a validated `owner/repo` slug, or `None` if empty or unsafe."""
    if not isinstance(repo_slug, str) or any(ch in repo_slug for ch in "\r\n"):
        return None
    slug = repo_slug.strip()
    if not _REPO_SLUG_RE.fullmatch(slug):
        return None
    owner, _, repo = slug.partition("/")
    if owner in {".", ".."} or repo in {".", ".."}:
        return None
    return slug


def render_security_threat_model(
    preset: str,
    *,
    repo_slug: str | None = None,
    has_root_security_policy: bool = False,
) -> str:
    """Render a concise (<8 KB) tier-appropriate `docs/SECURITY.md` threat model."""
    if not isinstance(preset, str):
        raise ValueError("preset must be one of: solo, team, regulated")
    key = preset.strip().lower()
    if key not in _TEMPLATE_BODIES:
        raise ValueError(f"unknown security template preset {preset!r}; expected one of: solo, team, regulated")
    clean_slug = sanitize_repo_slug(repo_slug)
    heading = f"# Security Threat Model (`{clean_slug}`)" if clean_slug else "# Security Threat Model"
    reporting_note = (
        "> For vulnerability reporting, see the repository's `SECURITY.md` or `.github/SECURITY.md`.\n\n"
        if has_root_security_policy
        else (
            "\n## Vulnerability Reporting\n\n"
            "Report security vulnerabilities privately via GitHub Security Advisories "
            "(or your organization's security contact) rather than public issues. "
            "GitHub displays `docs/SECURITY.md` as the repository Security Policy when "
            "neither `SECURITY.md` nor `.github/SECURITY.md` exists; add a root "
            "`SECURITY.md`, delete `docs/SECURITY.md` before committing, or rerun with "
            "`--no-security-md` to avoid shadowing an inherited organization policy.\n"
        )
    )
    rendered = (
        f"{heading}\n\n"
        f"> **{SECURITY_PRESET_TIERS[key]}**\n"
        "> Kept intentionally under 8 KB so human reviewers and automated Code Mower\n"
        "> peer audits calibrate findings against real trust boundaries.\n"
        + (reporting_note if has_root_security_policy else "\n")
        + _TEMPLATE_BODIES[key]
        + ("" if has_root_security_policy else reporting_note)
    )
    if len(rendered.encode("utf-8")) > MAX_SECURITY_THREAT_MODEL_BYTES:
        raise ValueError(f"rendered {SECURITY_THREAT_MODEL_PATH} exceeds {MAX_SECURITY_THREAT_MODEL_BYTES} bytes")
    return rendered

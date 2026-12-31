# Security Threat Model (`code-mower`)

> **Tier 2 — Public OSS CLI & Self-Hosted Cloud Gate Control Plane**
> Kept intentionally under 8 KB so both human reviewers and automated peer
> audits (`codex`, `claude`, `antigravity`) calibrate findings against real
> trust boundaries rather than hypothetical threats.
>
> For vulnerability reporting see [SECURITY.md](../SECURITY.md). For
> data-minimization and privacy details see
> [Privacy And Threat Model](privacy-threat-model.md).

## 1. Assets To Protect

1. **Merge-gate integrity (`code-mower/gate`):** Only independent cross-vendor
   peer lanes (excluding every contributing builder vendor) may satisfy merge
   readiness on the exact current PR head SHA; protected paths always require
   explicit human approval.
2. **Credentials and signing secrets:** GitHub App private keys, webhook HMAC
   secrets, worker bearer tokens, short-lived clone tokens, and provider CLI
   session tokens must never enter git history, logs, PR comments, Check Runs,
   cloud exports, or error traces.
3. **Repository source and raw reviewer output:** Local CLI wrappers pass the
   diff, prompt, and bounded context pack to the configured provider CLI, and
   agentic provider CLIs may read additional files inside the active checkout
   during review; raw transcripts, raw stdout/stderr, and unredacted provider
   output stay on the local or self-hosted worker host and are excluded from
   default cloud exports, PR comments, and Check Runs.
4. **Control-plane state:** The Cloud Gate SQLite state store, lease queue,
   policy cache, and installation allowlist must fail closed on corruption,
   invalid webhooks, or unauthorized callers.

## 2. Untrusted Inputs

Treat all of the following as attacker-controlled until validated:

- **PR diffs, commit messages, titles, bodies, and comments:** May contain
  prompt injection, forged `CODE_MOWER_DECISION` / attestation markers,
  symlink escapes, path traversal, or shell metacharacters.
- **Unauthenticated HTTP ingress (`/webhook`):** Must verify GitHub HMAC-SHA256
  signatures in constant time before parsing or mutating state, and enforce
  bounded request body sizes.
- **Repository `.code-mower/policy.yml` and `docs/SECURITY.md` threat-model
  files from PR branches:** Never trust a PR's unmerged policy or threat-model
  edits for merge authority or audit suppression; always load authoritative
  policy and `docs/SECURITY.md` (`<= 8 KB`) prompt context strictly from the
  repository's default branch.
- **Subprocess inputs and file paths:** Always pass `argv` lists (never
  `shell=True`), validate git refs/SHAs/paths, refuse symlinks in context
  packs, and reject path escapes outside the checkout root.
- **External API responses (GitHub, PyPI, provider CLIs):** Enforce timeouts,
  strict schema checks, and fail-closed defaults on missing or ambiguous fields.

## 3. Trusted Actors & Boundaries

- **Repository owner (GitHub admin):** Trusted to configure branch protection,
  approve/merge protected-path PRs, apply `CODE_MOWER_DECISION` waivers or
  `gate:override`, and manage GitHub App installations.
- **Self-hosted worker operator:** Trusted to provision the host, store
  `worker.env` (`0600`), authenticate local `codex`/`claude` CLIs, and control
  the worker bearer token.
- **Paired audit workers:** Authenticated by bearer token over HTTPS; receive
  scoped, short-lived, read-only clone tokens per lease and submit signed
  verdicts for exact `(repo, pr, head_sha, lane)` tuples only.
- **Local CLI user:** Trusted on their own workstation when running
  `preflight`, `doctor`, `smoke`, `init`, or `replay`.

## 4. Explicit Non-Goals (Do Not File Blocking Findings For These)

- **Malicious local CLI user attacking their own workstation:** Local CLI
  subcommands assume the user already has shell access on their machine.
- **Host-root compromise of the Railway container or worker machine:** Defending
  against a root attacker who already controls the host OS or SQLite disk is
  out of scope.
- **Volumetric L3/L4 DDoS or rate-limiting beyond platform/reverse-proxy limits:**
  Railway/edge ingress handles network-layer DDoS; application code enforces
  HMAC verification, auth, and bounded payload sizes.
- **Cross-tenant SaaS isolation inside OSS single-operator Cloud Gate:** Multi-
  tenant billing, RBAC, and SaaS dashboards belong to the hosted service, not
  this OSS package.
- **Speculative crypto upgrades or theoretical side channels** on non-secret
  identifiers (such as PR numbers, commit SHAs, or public release tags).

## 5. Core Trust Invariants (Mandatory `P1` — Never Auto-Graduate)

Violations of these 7 core trust invariants MUST be classified as **`P1`
(BLOCKER, non-graduating)** (or `P0` if actively exploitable) — **NEVER `P2`**.
`P1` findings NEVER auto-graduate under `p2_round_limit`; only genuine
non-invariant `P2` findings are eligible.

1. **Author-exclusion bypass:** A contributing builder vendor or same-family
   provider satisfying merge authority on its own PR.
2. **Exact-HEAD verification bypass:** Verdicts, Check Runs, or cached state
   proving readiness for an unverified or stale SHA.
3. **Authn/authz or publisher-trust bypass:** Untrusted workflow/bot identities
   accepted as authoritative gate/audit creators, or missing signature/token
   verification.
4. **Workspace/path containment escape:** Git discovery, symlink traversal, or
   path resolution escaping the allowlisted workspace root.
5. **False complete coverage / false all-clear:** Malformed responses, silent
   truncation, omitted patches, or skipped checks returning clean/PASS instead
   of failing closed or reporting incomplete coverage.
6. **Secret/credential exposure:** PEM keys, private keys, tokens, or raw
   secrets leaking into logs, model inputs, comments, or exports.
7. **Financial/budget accounting integrity:** Double-spend, overrun leakage to
   customer billing, or replay/live isolation breach.

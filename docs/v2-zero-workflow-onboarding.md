# Code Mower v2.0 Zero-Workflow Onboarding & Policy Guide

This guide takes a cold adopter from an unprotected repository to an enforced
`code-mower/gate` merge bar in under 15 minutes, without copying control-plane
workflows into the repository. Verify the v4.2.0 tag and `code-mower==4.2.0` on
the selected index before following [Install And Bootstrap](install.md).
For prepublication work, use the [contributor checkout](install.md#contributor-checkout).
The direction behind these defaults is in
[v2 Strategy Synthesis](v2-strategy-synthesis.md). Replace `<vendor>` with your
active builder vendor (for example `claude` or `codex`).

## Under-15-Minute Cloud-First Cold Adopter Flow

### Step 1: Install the Hosted GitHub App

The Hosted GitHub App replaces per-repository control-plane workflows. It is a
**gate evaluator**: it evaluates attested peer audit verdicts and publishes
`code-mower/gate`; it does not run reviewers itself. Its security posture is
fixed by [GitHub App Setup](github-app-setup.md):

- **Zero personal PATs.** The App uses short-lived installation tokens only.
- **Zero `contents` permission by default.** In `active` and base
  `active_pr_ops`, neither `contents: read` nor `contents: write` is requested,
  so the App cannot read repo files, clone, push, or merge. Operators on
  `active_pr_ops` can explicitly opt into bounded `contents: read` for
  default-branch `.code-mower/policy.yml` auto-read
  (`CODE_MOWER_GITHUB_APP_ALLOW_POLICY_AUTO_READ=1`, plus `push` webhook
  subscription for cache invalidation) and/or per-lease worker clone tokens
  (`CODE_MOWER_GITHUB_APP_ALLOW_WORKER_CLONE_TOKENS=1`), or bounded single-repo
  `contents: write` solely for opt-in non-protected squash auto-merge
  (`CODE_MOWER_GITHUB_APP_ALLOW_AUTO_MERGE=1` plus per-repo
  `auto_merge.enabled: true`).
- **Zero copied control-plane workflows** in the repository.
- **Client-boundary diff stripping.** The client strips `patch` and
  `diff_hunk` keys at JSON decode.
- **Status publication only in `active`.** In the `active` profile, the only
  remote write is idempotent `code-mower/gate` commit-status publication keyed
  on `(repo_id, pr_number, head_sha)`.

For bounded label and comment writes, owner notifications, audit dispatch, and
the explicit `active_pr_ops` opt-ins above (`--allow-policy-auto-read`,
`--allow-worker-clone-tokens`, `--allow-auto-merge`), operators select
`active_pr_ops` with `issues: write` and `pull_requests: write` (plus the
corresponding GitHub App installation permissions and webhook subscriptions).
Keep a single gate publisher. Check the selected profile before installing.

```sh
code-mower github-app profile-check --profile active --json
code-mower github-app profile-check --profile active_pr_ops --json
```

You must also connect independent reviewer publishers, or the gate has no
verdicts to evaluate. Choose one path from
[GitHub App Setup](github-app-setup.md):

- **Paired `code-mower worker`** publishing exact-HEAD Check Runs through the
  Cloud Gate GitHub App (`active_pr_ops`), and/or **dedicated external reviewer
  GitHub Apps** allowlisted via
  `CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_APP_SLUGS` (check runs only; v4.0
  dropped legacy Actions publication-comment attestation and commit-status
  audit fallbacks). In `v4.1.0`, `CODE_MOWER_GITHUB_APP_REPO_ALLOWLIST` and
  `CODE_MOWER_GITHUB_APP_ACTIVE_REPOS` also accept `owner/*` wildcards (with
  exact `owner/repo` entries overriding `owner/*`) so newly added repositories
  under an allowlisted owner activate without redeploying the Cloud Gate.

### Step 2: Commit `.code-mower/policy.yml` (The 6 Control Knobs)

As of `v3.0.0`, `code-mower init --preset <solo|team|regulated>` (and bare
`code-mower init`) emits zero-workflow `.code-mower/policy.yml` exclusively
(`--v2` remains accepted as a hidden compatibility no-op alias, while legacy
multi-workflow scaffolding flags `--thin`, `--legacy-v1`, `--easy`,
`--interactive`, `--with`, and `--graphify` were removed in `v3.0.0`).

Preview `code-mower init --preset team` in a new checkout, then review the plan
before adding `--apply`. When no PR CI workflow is detected, `code-mower init`
surfaces a warning and lets you scaffold a minimal SHA-pinned starter workflow
(`code-mower init --preset team --with-starter-ci --apply`) or opt a pure
docs/notes repository out of required CI (`code-mower init --preset solo --no-ci-required --apply`,
which sets `ci_required: false`). For an existing repository on legacy
`code-mower.yml`, migrate to `.code-mower/policy.yml` via `code-mower init`,
verify Check Run reviewer coverage, and remove legacy `code-mower.yml` and
copied Code Mower workflows before
upgrading an enforced Cloud Gate instance to `v4.2.0` (`v4.0+` Cloud Gate drops
v1 `code-mower.yml` parsing).

Set `version: 2`. The six controls are `preset`, `blocking`, `lanes`,
`gate_publisher`, `protected_paths` and `budgets`. The optional `auto_approve`
contract defaults to off. Validation rejects unknown or duplicate keys,
YAML anchors, aliases and explicit tags. This example uses the `team` preset.

```yaml
version: 2
preset: team
blocking:
  severities: [P0, P1, P2]
  p2_round_limit: 4
lanes: [codex, claude]
gate_publisher: cloud_app
protected_paths:
  - "infra/"
  - "billing/"
budgets:
  max_diff_bytes: 180000
  max_pr_lines: 600
  max_budget_usd: "5.00"
```

Knob rules:

- `preset`: `solo`, `team` (default), or `regulated`.
- `blocking.severities` may add to the preset but never weaken it; only `P0`,
  `P1`, and `P2` can block. Omitting `blocking.p2_round_limit` in a hand-written
  `.code-mower/policy.yml` defaults to `2` for `solo`, `4` for `team`, and `6`
  for `regulated`. `code-mower init --preset solo` explicitly emits
  `p2_round_limit: null` because `P2` is advisory. On non-protected,
  non-owner-gated PRs with 2+ required peer lanes, consecutive single-lane P2
  progress rounds (`2` for `solo`, `3` for `team`, with `P0=0`, `P1=0`, CI
  green, and every other required lane clean) converge without waiting for a
  higher `p2_round_limit`.
- `lanes` (default `[codex, claude]`; `antigravity` also allowed) must span the
  preset's minimum number of independent vendor families.
- `gate_publisher`: `cloud_app` (default) or `github_actions`.
- `protected_paths` extend the preset baseline (never replace it) and use only
  `[A-Za-z0-9._/+-]`.
- `budgets` default to `max_diff_bytes: 180000` and `max_pr_lines: 600`;
  optional `max_budget_usd` allows at most two decimal places.
- `ci_required` (optional boolean, default `true`): set `ci_required: false`
  (or pass `--no-ci-required` to `code-mower init`) for pure docs/notes
  repositories without PR CI so the gate does not hold on `ci_missing`. Any
  failing or pending CI check still blocks or waits when present.

| Preset | Blocking | Advisory | Min independent peer families | P2 round limit / owner check-in | Baseline protected paths | Audit evidence |
| --- | --- | --- | --- | --- | --- | --- |
| `solo` | `P0`, `P1` | `P2`, `P3` | 1 | `null` from `init` (advisory `P2`), `2` if omitted (2-round single-lane convergence) / owner not required | Defaults | Not required |
| `team` (default) | `P0`, `P1`, `P2` | `P3` | 2 | `4` (3-round single-lane convergence); owner not required | Defaults | Not required |
| `regulated` | `P0`, `P1`, `P2` | `P3` | 2 | `6`; owner required (no auto-graduation) | Defaults plus `migrations/`, `auth/`, `security/` | Required (declared target) |

Validation enforces the peer-family minimum on `lanes`; audit evidence is
declared preset metadata. Default protected paths: `.github/workflows/`,
`code-mower.yml`, `CODEOWNERS`, `.github/CODEOWNERS`, `docs/CODEOWNERS`, `.code-mower/`.

Validate the file and inspect the effective knobs:

```sh
code-mower policy validate
code-mower policy show
code-mower policy show --cloud-projection
```

`--cloud-projection` only prints this repository's projection object
(`p2_round_limit`, `p2_limit_require_owner`, `protected_paths`,
`decision_authorities`, `owner_logins`, `gate_publisher`) to stdout; it does
not change the Hosted GitHub App. The compact projection omits budgets and
auto-approval. The App also accepts a v2 policy object or an extended
projection with explicit limits (`max_pr_lines` and `max_pr_files`).
`max_pr_files` is a projection field, outside the v2 YAML `budgets` keys.
To load policy into the Hosted Cloud Gate, enable automatic
`.code-mower/policy.yml` reading:

- Grant `contents: read` and subscribe to `push` webhooks on the GitHub App
  installation, then enable `--allow-policy-auto-read` /
  `CODE_MOWER_GITHUB_APP_ALLOW_POLICY_AUTO_READ=1` on `active_pr_ops`. The App
  reads default-branch `.code-mower/policy.yml` via the GitHub App API, caches
  the compiled projection in SQLite (`CODE_MOWER_GATE_STATE_DB`), and
  invalidates it on default-branch `push` webhooks. (`POST /policy-sync`,
  `CODE_MOWER_POLICY_SYNC_TOKEN`, and
  `CODE_MOWER_GITHUB_APP_REPO_POLICIES_JSON` /
  `CODE_MOWER_GITHUB_APP_REPO_POLICIES_FILE` are removed; setting the removed
  `REPO_POLICIES` env vars now fails closed at startup.)

Also set `CODE_MOWER_GITHUB_APP_OWNER_LOGINS` on the Hosted Cloud Gate so
repository owner approvals can unblock protected-path guardrails (since `v4.1.0`,
Cloud Gate reads `.code-mower/policy.yml` exclusively; v1 `code-mower.yml`
parsing was removed). Owners post exact-HEAD waivers and overrides with
`code-mower decide` (supporting repeatable `--waive` and
`--resolves protected_path|pr_size|test_integrity`) or via authenticated S2S
`POST /internal/decisions`.

### Step 3 (Optional): Preview Existing Governance Translation

Repositories that already use `CODEOWNERS` or `.claude/approvals.yml` can
preview a translation into `.code-mower/policy.yml` without writing files:

```sh
code-mower policy preview-translate
code-mower policy preview-translate --json
```

Only the active `CODEOWNERS` file is read (the first of `.github/CODEOWNERS`,
`CODEOWNERS`, `docs/CODEOWNERS`). Every preview sets
`merge_authority_excludes_author: true`: strict cross-vendor author-seat
exclusion, so a builder vendor never satisfies merge authority on its own PR.

Gaps are reported fail-closed. Glob wildcards, single-level `/*` wildcards,
and unanchored CODEOWNERS patterns are listed under `unmapped_patterns` with a
reason instead of being widened; review them before committing.

### Step 4: Lock 2-Stage Branch Protection & Run Seeded-Defect Verification

Run `code-mower doctor` in the repository root to discover
`.code-mower/policy.yml` and check zero-workflow posture. The branch
protection commands below explicitly select the packaged starter for the
bootstrap. The default `--branch-protection-stage auto` checks Stage 1 first.

**CI prerequisite.** By default (`ci_required: true`), the repository needs at
least one PR CI check that is not a Code Mower check and that passes on every
PR head. Stage 1 can lock baseline protection on a zero-CI repository when run
from a local checkout, but the Hosted GitHub App holds `code-mower/gate` in
`pending` (`ci_missing`) until a non-Code Mower CI check passes on the head —
unless you add a PR CI workflow (for example via `code-mower init --with-starter-ci --apply`
during Step 2, or `--output-dir .code-mower.generated` to copy `.github/workflows/ci.yml`
when `.code-mower/policy.yml` already exists) or explicitly set
`ci_required: false` in `.code-mower/policy.yml` (or pass `--no-ci-required`
during Step 2) for a pure docs/notes repository without CI (failing or pending
checks still block even when `ci_required: false`).

**1. Lock Stage 1 (`ci`).** Preview, then apply, protection on the unprotected
default branch (HTTP 404). The PUT requires the CI checks already passing:

```sh
code-mower doctor --packaged-starter --repo owner/repo --fix-branch-protection --dry-run
code-mower doctor --packaged-starter --repo owner/repo --fix-branch-protection
```

**2. Run seeded-defect verification.** `code-mower smoke` seeds a
command-injection defect (`red`), applies the fix, and expects `green`.
`smoke --live` passes `--label builder:<vendor>` to `gh pr create`, so the
target repository must already have that label:

```sh
code-mower smoke
code-mower smoke --runner preflight --builder <vendor>
gh label create "builder:<vendor>" --repo owner/repo
code-mower smoke --live --repo owner/repo --builder <vendor> --dry-run
code-mower smoke --live --repo owner/repo --builder <vendor>
```

- The default run is offline, local, and deterministic, in a temporary
  repository that is removed afterwards.
- `--runner preflight` uses the real cross-vendor preflight lanes.
- `--live` opens a disposable PR, waits for `code-mower/gate` to report
  `failure` then `success` (`red -> fixed -> green`), and then closes the PR
  and deletes the smoke branch automatically (`--keep-pr` keeps it).
  `--dry-run` only prints the plan. It defaults to `--base main`; pass
  `--base <default-branch>` if the default branch differs.
- `--live` reads the `red` step from structured audit finding comments
  (`codex`/`claude` lanes). If your reviewer Apps publish only check runs or
  statuses, use the local runs above and verify live gating on an open PR.
- The Hosted GitHub App requires a recognized builder provenance signal on
  **every** PR it evaluates, not only `smoke --live` PRs. Label ordinary
  verification PRs too: `builder:<vendor>` for agent-authored PRs, or
  `builder:human` for human-authored PRs (it records non-agent provenance
  without excluding any AI audit lane); verified `dependabot[bot]` and
  `renovate[bot]` PRs are recognized automatically as `builder:external-bot`.
  Create the label on the target repository first (`gh label create "builder:human" --repo owner/repo`).
  Without recognized provenance, the App holds `code-mower/gate` in `pending`
  (`builder_provenance_missing`).

**3. Lock Stage 2 (`gate`).** `--packaged-starter` defaults to the Actions gate
publisher, and a `.code-mower/policy.yml`-only repository has no Actions gate
workflows. Before automatic promotion, point `doctor` at the cloud publisher by
setting the repository Actions variable `CODE_MOWER_GATE_PUBLISHER`:

```sh
gh variable set CODE_MOWER_GATE_PUBLISHER --body cloud_app --repo owner/repo
```

Without it, `--branch-protection-stage auto` cannot resolve the gate publisher
and aborts Stage 2 with `gate_publisher_unresolved`. Run `doctor` from a local
checkout of `owner/repo` for the same reason: outside one, the publisher stays
unresolved.

Once the **most recently created** open or merged PR targeting the default
branch has a latest `code-mower/gate` status of `success`, re-run `doctor`.
Closed, unmerged PRs, such as a cleaned-up `smoke --live` PR, are skipped, and
a passing gate on an older PR does not count. `auto` then selects Stage 2; to
promote immediately, force it with `--branch-protection-stage gate`. Either way
`doctor` will PATCH `code-mower/gate` in as a required
status. Pass your Hosted GitHub App's numeric App ID so the requirement binds
to the App that publishes `code-mower/gate`:

```sh
code-mower doctor --packaged-starter --repo owner/repo --gate-app-id <app-id> --fix-branch-protection
```

## Slimmed v2 Core CLI Surface

`code-mower --help` lists the 13 core commands:

| Command | Purpose |
| --- | --- |
| `init` | Render safe easy-mode setup output (`.code-mower/policy.yml`, tier-appropriate `docs/SECURITY.md` templates, and optional `--with-starter-ci` / `--no-ci-required`). |
| `doctor` | Check runtime, GitHub access, reviewer setup, fleet alignment, and privacy settings. |
| `policy` | Inspect and validate the 6 core control knobs plus optional `effort`, `steward`, `publication`, `auto_approve`, `auto_merge`, and `ci_required`. |
| `preflight` | Run local cross-vendor pre-flight audit (non-merge-authority). |
| `council` | Run zero-config collaborative design and roadmap reviews across local AI CLIs. |
| `app` | Provision a self-hosted Cloud Gate GitHub App (`code-mower app create`). |
| `worker` | Pair, initialize, smoke-test, upgrade, and manage the outbound-HTTPS audit worker daemon. |
| `upgrade` | Orchestrate a full Day-2 fleet upgrade (`code-mower upgrade --fleet`, verifying `PATH` CLI shadowing). |
| `gate` | Explain a PR's current gate verdict or record an audit decision. |
| `replay` | Run read-only local retroactive PR replay on recent commits. |
| `board` | Serve, record, or manage a persistent local lane visibility board. |
| `mcp` | Run the read-only MCP server or look up sanitized local audit verdicts. |
| `smoke` | Verify end-to-end red -> fixed -> green seeded-defect gate enforcement. |

Run `code-mower --help-all` to list `decide` (`--waive`,
`--resolves protected_path|pr_size|test_integrity`), optional plugin-ready
integrations (`slack`, `tracker`, `context-graph`, `context-packs`, `cloud`,
`calibration`, `release`, `builder-experiment`, `telemetry`, `productivity`,
`reviewer-metrics`) and the legacy/internal workflow commands. Optional
integrations load lazily. A missing integration reports which one to install
instead of breaking the core CLI. Cloud-first v2 workflows do not require
the local Board LaunchAgent daemon.

## Calibration-Earned Auto-Approve & Optional Self-Hosted Runners

### Calibration-earned auto-approve

- **Off by default.** Every PR needs the configured independent peer review.
- **Earned, not assumed.** Only low-risk paths qualify, and only after
  published per-repository calibration clears an owner-set bar (including
  known-defect recall controls) and the owner opts in to an explicit, versioned
  contract.
- **Protected paths remain permanently human-mandatory.** No calibration
  result makes a protected path eligible.
- **Automatic demotion.** Eligibility reverts to human-mandatory on
  calibration drift, an escaped defect, or an uncalibrated model or harness
  change.
- **Advisory only.** The CLI and Hosted GitHub App
  evaluate eligibility. The App reports it as advisory and still requires
  independent peer review.

### Optional Mac Studio / self-hosted audit worker

Hosted review needs no local hardware. To attach a dedicated audit host (such as
a Mac Studio) to a Hosted Cloud Gate with `GateStateStore`, enable worker
dispatch and check-run publication on the Cloud Gate (`active_pr_ops`,
`CODE_MOWER_GITHUB_APP_ALLOW_CHECKS_WRITE=true`, the App's slug in
`CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_APP_SLUGS`, `CODE_MOWER_GATE_STATE_DB`, and
`CODE_MOWER_WORKER_TOKEN`; see [GitHub App Setup](github-app-setup.md)), then
run the single outbound-HTTPS `code-mower worker` daemon instead of registering
one GitHub Actions runner per repository.

**Initial setup:** `worker init --apply` creates mode-`0600`
`~/.config/code-mower/worker.env` (generating `CODE_MOWER_WORKER_TOKEN` if
absent; pass `--import-env <path>` to import provider credentials), installs the
LaunchAgent, and runs provider smoke probes. Copy the generated
`CODE_MOWER_WORKER_TOKEN` into the Hosted Cloud Gate environment (for example
using the `Railway sync:` command printed by `worker init`) so the worker and
control plane share the same HMAC token, then restart the service if needed:

```sh
code-mower worker init --control-plane-url https://<your-gate-host> --lanes codex,claude --apply
```

**Day-2 lifecycle & manual operations:**

```sh
# Re-run provider smoke probes or inspect/restart/reinstall the LaunchAgent:
code-mower worker smoke
code-mower worker service status
code-mower worker service restart
code-mower worker service install --control-plane-url https://<your-gate-host> --lanes codex,claude

# Orchestrate a Day-2 fleet upgrade from a workstation with SSH + CODE_MOWER_WORKER_TOKEN (globally drains worker pool '*' before upgrading the SSH worker):
code-mower upgrade --fleet --worker-host <worker-host> --version 4.2.0
code-mower upgrade --fleet --worker-host <worker-host> --version 4.2.0 --apply

# Upgrade code-mower directly on the worker host and restart the LaunchAgent:
code-mower worker self-update --apply

# Run in the foreground without LaunchAgent (e.g., Linux/Docker or debugging):
code-mower worker run --control-plane-url https://<your-gate-host>

# Teardown only (unloads and removes the LaunchAgent plist; add --remove-env to also delete worker.env):
code-mower worker service remove
```

Verify worker liveness, version alignment, and provider smoke health across the
fleet with `code-mower doctor --fleet`, which reports `fleet.worker_online`,
`fleet.worker_version`, and `fleet.worker_smoke` checks (while Cloud Gate
separately streams periodic signed `worker_heartbeat` / `lane_health` events to
CodeMower.com when enabled). Supply
`--cloud-gate-url` (or persist `cloud_gate_url` and `worker_host` in
`~/.config/code-mower/fleet.json` via
`code-mower fleet init-config --cloud-gate-url https://<your-gate-host> --worker-host <worker-host>`,
or export `CODE_MOWER_CLOUD_GATE_URL`) so `doctor --fleet` queries `/readyz`
instead of skipping worker checks, and pass `--worker-host <worker-host>` (or
rely on `fleet.json:worker_host`) when running from a different machine than the
worker host so `fleet.worker_smoke` runs remotely (omit `--worker-host` and leave
`fleet.json:worker_host` unset when running on the worker host itself;
`--runners-host` remains a legacy fallback only):

```sh
code-mower doctor --fleet --cloud-gate-url https://<your-gate-host> --worker-host <worker-host>
```

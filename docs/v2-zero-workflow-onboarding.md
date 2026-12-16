# Code Mower v2.0 Zero-Workflow Onboarding & Policy Guide

This guide takes a cold adopter from an unprotected repository to an enforced
`code-mower/gate` merge bar in under 15 minutes, without copying control-plane
workflows into the repository. The v2.0 commands used here (`policy`, `smoke`,
and the slimmed core CLI) are not in the published `code-mower==1.17.0` pin.
Until v2.0 is on PyPI, install from a source checkout of this repository using
the editable venv in
[Install And Bootstrap: Contributor Checkout](install.md#contributor-checkout).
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
- **Zero `contents` permission.** Neither `contents: read` nor
  `contents: write` is granted, so the App cannot clone, push, or merge.
- **Zero copied control-plane workflows** in the repository.
- **Client-boundary diff stripping.** The client strips `patch` and
  `diff_hunk` keys at JSON decode.
- **Status publication only.** In the `active` profile, the only remote write
  is idempotent `code-mower/gate` commit-status publication keyed on
  `(repo_id, pr_number, head_sha)`.

Confirm the permission set before installing:

```sh
code-mower github-app profile-check --profile active --json
```

You must also connect independent reviewer publishers, or the gate has no
verdicts to evaluate. Choose one path from
[GitHub App Setup](github-app-setup.md):

- **Dedicated external reviewer GitHub Apps** (strict minimal 4-permission
  profile, zero `actions` permission), allowlisted via
  `CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_APP_SLUGS` (check runs) and/or
  `CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_CREATORS` (commit statuses).
- **Opt-in read-only `actions: read`** to attest workflow-published or
  self-hosted runner audit comments.

### Step 2: Commit `.code-mower/policy.yml` (The 6 Control Knobs)

The policy file accepts exactly six control knobs plus `version: 2`:
`preset`, `blocking`, `lanes`, `gate_publisher`, `protected_paths`, and
`budgets`. Unknown keys, YAML anchors, aliases, explicit tags, and duplicate
keys are rejected fail-closed. This `team` example validates strictly:

```yaml
version: 2
preset: team
blocking:
  severities: [P0, P1, P2]
  p2_round_limit: 6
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
  `P1`, and `P2` can block. `blocking.p2_round_limit` defaults to `6`.
- `lanes` (default `[codex, claude]`; `antigravity` also allowed) must span the
  preset's minimum number of independent vendor families.
- `gate_publisher`: `cloud_app` (default) or `github_actions`.
- `protected_paths` extend the preset baseline (never replace it) and use only
  `[A-Za-z0-9._/+-]`.
- `budgets` default to `max_diff_bytes: 180000` and `max_pr_lines: 600`;
  optional `max_budget_usd` allows at most two decimal places.

| Preset | Blocking | Advisory | Min independent peer families | P2 round limit / owner check-in | Baseline protected paths | Audit evidence |
| --- | --- | --- | --- | --- | --- | --- |
| `solo` | `P0`, `P1` | `P2`, `P3` | 1 | `6`; owner not required | Defaults | Not required |
| `team` (default) | `P0`, `P1`, `P2` | `P3` | 2 | `6`; owner not required | Defaults | Not required |
| `regulated` | `P0`, `P1`, `P2` | `P3` | 2 | `6`; owner required | Defaults plus `migrations/`, `auth/`, `security/` | Required (declared target) |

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
not change the Hosted GitHub App. The App reads only those projected fields;
other knobs (such as `blocking.severities`, `lanes`, and `budgets`) are
validated locally by the CLI and are not enforced remotely by the App. To load policy into the App with zero
`contents: read`, the operator supplies a `{"owner/repo": <projection>}` JSON
map via `CODE_MOWER_GITHUB_APP_REPO_POLICIES_JSON` or
`CODE_MOWER_GITHUB_APP_REPO_POLICIES_FILE`. Populate `owner_logins` and
`decision_authorities` in that projection, or set owner logins with
`CODE_MOWER_GITHUB_APP_OWNER_LOGINS`.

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

A `.code-mower/policy.yml`-only repository has no `code-mower.yml`, so pass
`--packaged-starter` to give `doctor` its baseline config. The default
`--branch-protection-stage auto` never runs Stage 2 before Stage 1.

**CI prerequisite.** The repository needs at least one PR CI check that is not
a Code Mower check and that passes on every PR head. Stage 1 can lock baseline
protection on a zero-CI repository when run from a local checkout, but the
Hosted GitHub App holds `code-mower/gate` in `pending` (`ci_missing`) until a
non-Code Mower CI check passes on the head. Without one, live gate
verification and Stage 2 promotion cannot pass.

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
- The Hosted GitHub App requires a recognized `builder:<lane>` label on
  **every** PR it evaluates, not only `smoke --live` PRs. Label ordinary
  verification PRs too: `builder:<vendor>` for agent-authored PRs, or
  `builder:human` for human-authored PRs (it records non-agent provenance
  without excluding any AI audit lane). Create the label on the target
  repository first (`gh label create "builder:human" --repo owner/repo`).
  Without a recognized label, the App holds `code-mower/gate` in `pending`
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

## Slimmed v2.0 Core CLI Surface

`code-mower --help` lists only the 11 core commands:

| Command | Purpose |
| --- | --- |
| `init` | Render safe easy-mode setup output. |
| `doctor` | Check runtime, GitHub access, reviewer setup, and privacy settings. |
| `policy` | Inspect the effective 6 control knobs. |
| `preflight` | Run local cross-vendor pre-flight audit (non-merge-authority). |
| `upgrade` | Upgrade managed workflows in place while preserving repository settings. |
| `gate` | Explain a PR's current gate verdict or record an audit decision. |
| `replay` | Run read-only local retroactive PR replay on recent commits. |
| `runners` | Inspect, upgrade, and onboard self-hosted audit runners. |
| `board` | Serve, record, or manage a persistent local lane visibility board. |
| `mcp` | Run the read-only MCP server or look up sanitized local audit verdicts. |
| `smoke` | Verify end-to-end red -> fixed -> green seeded-defect gate enforcement. |

Run `code-mower --help-all` to list the optional plugin-ready integrations
(`slack`, `tracker`, `context-graph`, `context-packs`, `cloud`, `calibration`,
`release`, `builder-experiment`, `telemetry`, `productivity`,
`reviewer-metrics`) and the legacy/internal workflow commands. Optional
integrations load lazily. A missing integration reports which one to install
instead of breaking the core CLI. Cloud-first v2.0 workflows do not require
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
- **Evaluated, not yet enforced live.** The fail-closed contract evaluator
  lives in the CLI/policy layer. The Hosted GitHub App's live merge gate still
  requires peer review and does not auto-approve PRs.

### Optional Mac Studio / self-hosted runners

Hosted review needs no local hardware. To add a dedicated audit host such as a
Mac Studio, follow [Self-Hosted Mac Audit Runner](self-hosted-mac-runner.md):

```sh
code-mower runners smoke --host <host>
code-mower runners status --host <host>
code-mower runners add --host <host> --repo owner/repo --name <name>
```

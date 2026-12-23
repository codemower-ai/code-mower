# Code Mower Quickstart

This is the reference for Code Mower's first-user command surface. For the two
guided starts, use [Try Code Mower In 10 Minutes](try-in-10-minutes.md) for the
reviewer gate or [Build Loop In 30 Minutes](build-loop-in-30-minutes.md) for
builders plus orchestration. Code Mower is supervised-pilot
software; start on one repository and keep reviewer lanes
manual until the output is useful on your codebase.

To see the value loop before you touch a product repository, open the
[Demo Calibration Example](../examples/demo-calibration/README.md), the
[Board Demo Rehearsal](../examples/board-demo/README.md), and the
[First-User Demo Transcript](first-user-demo-transcript.md) (a v1.4.0
illustrative shape, not the v3.0.0 source pin).

## 1. Install

Code Mower requires Python 3.12 or newer. Use the full
[Install And Bootstrap](install.md) matrix when you are choosing between
laptop, hosted-agent, CI, and contributor installs.

For hosted agents, minimal Linux boxes, and CI-style runners, `uv tool install`
is the first-class isolated path:

```bash
uv python install 3.12
uv tool install --python 3.12 code-mower==3.0.0
code-mower --version
```

For a laptop or workstation that already uses pipx:

```bash
python3.12 --version
export CODE_MOWER_PYTHON="$(command -v python3.12)"
pipx install --python "$CODE_MOWER_PYTHON" code-mower==3.0.0
code-mower --version
```

`3.0.0` is the supervised-pilot release line. Confirm it is visible on the
selected package index before using these pinned commands. Release qualification
uses the exact wheel described by
[the candidate runbook](v300-release-runbook.md). If you want a future prerelease instead
of this exact release target, use:

```bash
pipx install --python "$CODE_MOWER_PYTHON" --pip-args="--pre" code-mower
```

For a Code Mower source checkout, use `scripts/dev-python` and the editable
venv path documented in [Install And Bootstrap](install.md#contributor-checkout).

For upgrades, do not assume the command on `PATH` changed. Run
`command -v code-mower` and `code-mower --version` before and after reinstall,
and follow [Cold Install Vs Upgrade](install.md#cold-install-vs-upgrade) when
moving between pipx and uv.

If `code-mower` is not on your path:

```bash
pipx ensurepath
exec "$SHELL" -l
```

For the reference multi-agent adoption loop, the agent hosting the session is
the default orchestrator. Codex, Claude Code, and Grok Build (formerly Cursor;
legacy `cursor*` identifiers remain permanently supported) are qualified session
hosts; the default builder and peer-review pair remains Claude Code plus Codex.
Other providers are opt-in selections configured in `.code-mower/policy.yml`
(`lanes`) or passed via `code-mower session start --with ...`, and retain their
existing calibration and promotion requirements. See
[Participants And Sessions](sessions.md) for the role and transport
distinctions. On shared machines, read
[Multi-Agent Coexistence](install.md#multi-agent-coexistence) before running
multiple builders against the same repository.

An eligible `session start` creates a mutating lease with a 12-hour default.
Discover its holder with `code-mower session show --current` or `code-mower
session lease show`; both are read-only. Save the session ID. A later process
can renew with `code-mower session lease renew --session-id SESSION_ID` or,
after writers stop, release with `code-mower session lease release --session-id
SESSION_ID`. Use `session start --dry-run` for a preview or `--no-lease` for a
saved read-only brief. Devin orchestration is unqualified and acquires no lease.

Graphify is a shipped optional local repository-graph provider. It is
separately installed into an operator-owned environment, explicitly activated,
and outside the base dependency set. `code-mower context-graph doctor` and
`code-mower context-graph status --json` check readiness without adding any
dependency, indexing step, or default context. See
[Optional Graphify Setup](graphify-setup.md) for the ramp-up flow.

For a Hosted GitHub App setup without copied control-plane workflows, follow
[Zero-Workflow Onboarding](v2-zero-workflow-onboarding.md). As of `v3.0.0`,
`code-mower init --preset <solo|team|regulated>` emits zero-workflow
`.code-mower/policy.yml` exclusively (preview `code-mower init --preset team`
before applying changes; legacy multi-workflow scaffolding was removed in
`v3.0.0`).

## 2. Authenticate GitHub

Code Mower remains GitHub-first. Jira Cloud is an optional work tracker; GitHub
pull requests, checks, and merge gates remain authoritative.

```bash
gh auth login -h github.com -s repo,workflow,read:org
gh auth status >/dev/null 2>&1 && echo "gh auth ok" || { echo "gh auth NOT ready"; false; }
```

For a private repository, verify access before continuing:

```bash
gh repo view OWNER/REPO
```

## 3. Install The Default Local Reviewers

The recommended first reviewers are local Codex and Claude CLI audits.

Verify Codex:

```bash
codex --version
codex login status >/dev/null 2>&1 && echo "codex auth ok" || { echo "codex auth NOT ready"; false; }
codex exec --skip-git-repo-check --sandbox read-only "Reply with exactly: ok"
```

For non-interactive runner or hosted-agent auth, load the API key from a secret
store and pipe it into Codex without printing it:

```bash
printf '%s\n' "$OPENAI_API_KEY" | codex login --with-api-key
codex login status >/dev/null 2>&1 && echo "codex auth ok" || { echo "codex auth NOT ready"; false; }
codex exec --skip-git-repo-check --sandbox read-only "Reply with exactly: ok"
```

Do not paste raw provider auth/status output into issues, pull requests, chats,
or logs. Use quiet probes like these or `code-mower doctor` so account and
credential-adjacent details stay local.

Verify Claude:

```bash
claude auth status >/dev/null 2>&1 && echo "claude auth ok" || { echo "claude auth NOT ready"; false; }
claude -p "Reply with exactly: ok" --output-format json
```

The prompt smoke is the real readiness check. If `claude auth status` says
logged in but the prompt returns an auth error, follow
[Troubleshooting](troubleshooting.md#claude-code-reports-logged-in-but-audits-fail).

## 4. Optional: Prepare Automation Tokens

Skip this section for the first manual audit. Easy Mode, adoption doctor, local
audits, and manual merges work without automation tokens. Add these values only
when you are ready to let generated workflows dispatch builders, post labels or
comments, and rearm audit lanes:

- `DISPATCH_TOKEN`: a human-owned fine-grained PAT stored as a repository
  Actions secret.
- `DISPATCH_TOKEN_EXPIRES_AT`: a repository Actions variable with the PAT
  expiry date in `YYYY-MM-DD` format, or `never` when the PAT has no
  expiration date.

Use a human account or explicitly delegated machine user. The default
`DISPATCH_TOKEN` needs:

- Contents: read
- Issues: read/write
- Pull requests: read/write

Set the secret and expiry metadata:

```bash
gh secret set DISPATCH_TOKEN --repo OWNER/REPO
gh variable set DISPATCH_TOKEN_EXPIRES_AT --repo OWNER/REPO --body YYYY-MM-DD
# or, for a non-expiring PAT:
gh variable set DISPATCH_TOKEN_EXPIRES_AT --repo OWNER/REPO --body never
```

In adoption mode, a missing or placeholder expiry variable is reported as an
owner action warning so setup can continue. A missing `DISPATCH_TOKEN` secret
still prevents generated dispatch workflows from posting human-authored labels,
comments, or builder mentions.

If `doctor --adoption` reports trusted-author variables as `not_confirmed`, it
could not read the repository Actions variable through GitHub. Confirm `gh auth`
has access to the target repo, then set `CLAUDE_AUDIT_BOT_AUTHORS` and
`CODEX_BOT_AUTHORS` to the GitHub logins that may post trusted audit verdicts.

Why this is required: comments, labels, and mentions posted by the built-in
`GITHUB_TOKEN` are bot-authored. GitHub does not trigger downstream workflows
from those events, and tools such as Grok Build (formerly Cursor) ignore
bot-authored `@Build` / `@cursor` mentions. Code Mower uses the human-owned
token for generated agent PR labels, fix-round comments, and audit rearming so
the automation actually fires.

Keep these per-lane names only as compatibility fallbacks when an existing
install already uses separate credentials:

- `CODEX_AUDIT_LABEL_TOKEN`
- `CLAUDE_AUDIT_LABEL_TOKEN`

The generated templates prefer `DISPATCH_TOKEN`, then fall back to per-lane
tokens, then to `GITHUB_TOKEN` only where GitHub token inertness is acceptable.

## Optional: Create Planning Context

You do not need this for the first audit. Use it when a change needs product
requirements, architecture constraints, or multiple-agent plan critique before
implementation:

```bash
code-mower project-context init --project-name "My Product"
code-mower context add --external ~/Downloads/product-requirements.md
code-mower plan from-github-issue owner/repo#123 --post \
  --output .code-mower/work-orders/feature-plan.md
code-mower work-order draft \
  --issue-plan .code-mower/work-orders/feature-plan.md \
  --output .code-mower/work-orders/feature.md
code-mower work-order attach-delivery \
  .code-mower/work-orders/feature.cloud-event.json \
  --pr owner/repo#124 \
  --from-github
code-mower cloud export \
  --event work_order=.code-mower/work-orders/feature.cloud-event.json \
  --output-dir .code-mower/cloud-benchmark-bundle \
  --repo-slug owner/repo
```

The GitHub issue remains the source of truth, while the local plan file is a
derived working copy. The work-order command writes a metadata-only
`feature.cloud-event.json` sidecar so CodeMower.com can tie future
builder/reviewer evidence back to the issue without receiving the issue body,
source code, diffs, or transcripts. `attach-delivery` adds PR, reviewer-check,
and merge identifiers only. `work-order draft` rejects pointer-only stubs and
large accidental batches by default. For private/offline drafting:

```bash
code-mower plan from-issue --title "Feature" --body-file issue-body.md \
  --output .code-mower/work-orders/feature-plan.md
code-mower work-order draft \
  --issue-plan .code-mower/work-orders/feature-plan.md \
  --output .code-mower/work-orders/feature.md
```

Details: [Planning And Work Orders](planning-work-orders.md).

## Optional: Use organizational context in a session

Install the optional provider dependencies and select a generic repository
connection. Account and workspace identity remain in the private connection;
do not put them in repository configuration.

```bash
PIP_NO_CACHE_DIR=1 pipx install --force --python "$CODE_MOWER_PYTHON" \
  'code-mower[coworker]==3.0.0'
code-mower context connect coworker --connection example-context
code-mower context doctor --connection example-context --online --json
```

In a legacy `code-mower.yml` repo, add `context:` (`schema: code_mower.contextPolicy.v1`,
`connection: example-context`, `policy_version: v1`, `required: false`) inside
that validated config. In a `.code-mower/policy.yml` repo, do not also create a
root `code-mower.yml` (dual-config fails closed); pass a separate valid config
via `--config PATH` to `session start` and `session context *` (see
[context-setup.md](context-setup.md) and [context-delivery.md](context-delivery.md)).

Then let the session carry repository, ticket, participants, connection,
packet and review revision through the existing work-order and review flow:

```bash
code-mower session start --repo OWNER/REPO --host codex --work-item EXAMPLE-123
code-mower session context prepare .code-mower/sessions/SESSION.json
code-mower session context deliver .code-mower/sessions/SESSION.json
# build and open PR 42
code-mower session context attach .code-mower/sessions/SESSION.json --pr 42
# run the selected independent review
code-mower session context feedback .code-mower/sessions/SESSION.json \
  --reviewer claude
```

Use `--host claude` when Claude starts the session. The host is the implicit
orchestrator and default builder. Explicit refresh and fresh authorization
checks remain in force. See [Optional organizational context setup](context-setup.md)
and [Context delivery](context-delivery.md).

Keep optional hosted reviewers such as Gitar, Cursor BugBot, CodeRabbit, Qodo,
and Greptile informational/manual until your own calibration data supports
promotion. Gitar is informational and quota-bound. Automatic processing can
pause until the provider quota resets, and a manual `Gitar review` comment may
be needed to refresh its signal. It is never required for the default Code
Mower gate. Devin's hosted transport is a builder lane; `devin_cli` can run
local build or audit commands, but it remains informational until calibrated.

## 5. Initialize Zero-Workflow Policy

From a clean checkout of the repository you want to pilot:

```bash
code-mower init --preset team
code-mower init --preset team --apply --output-dir .code-mower.generated
code-mower smoke
code-mower next-steps --profile recommended --repo OWNER/REPO
```

`code-mower init` is non-mutating by default. `--apply` writes `.code-mower/policy.yml`
under `--output-dir` for review; it does not edit live workflows or trigger
paid providers. Review the preset (`solo`, `team`, or `regulated`), lanes, and
protected paths before copying `.code-mower/policy.yml` into the repository
root and validating with `code-mower policy validate`.
When `doctor --adoption --github` can read the repository, it verifies the
trusted-author repository variables by name/status only and never prints their
values.
If this repository already has legacy `code-mower.yml` or generated workflows,
use [Upgrade An Existing Repository](upgrade-existing-repo.md) to migrate cleanly
to `.code-mower/policy.yml`.

For multi-repository rollouts, commit `.code-mower/policy.yml` in each target
repository and verify the fleet with
`code-mower doctor --fleet --fleet-repos OWNER/REPO,OWNER/OTHER_REPO --cloud-gate-url https://YOUR_GATE_HOST --gate-app-slug YOUR_APP_SLUG`.

## 6. Configure Branch Protection And Auto-Merge

When the Cloud Gate GitHub App is installed and active, it publishes the
`code-mower/gate` commit status on every PR head. Both `auto_approve` and
`auto_merge` are **off by default** in `.code-mower/policy.yml`:

- **Default (status-only):** Leave `auto_merge.enabled: false` (or omitted).
  The gate publishes `code-mower/gate` and humans (or explicitly authorized
  automation) merge manually after green CI and peer audits.
- **Opt-in Cloud Gate squash auto-merge:** Setting `auto_merge: { enabled: true }`
  in `.code-mower/policy.yml` (on a control plane running `--profile active_pr_ops`
  with `CODE_MOWER_GITHUB_APP_ALLOW_AUTO_MERGE=1` and the GitHub App granted
  `contents: write` plus `pull_requests: write`) lets Cloud Gate squash-merge
  non-protected PRs automatically once `code-mower/gate`, required CI, and the
  required `builder:<vendor>` PR label (matching the `CODE_MOWER_BUILDER:<vendor>`
  commit trailer) pass. When
  `auto_merge.require_label` is omitted, no extra per-PR `code-mower:auto-merge`
  label is required (set `auto_merge.require_label` to opt into per-PR label
  gating). Protected paths always fail closed and require human approval.
  Withholding `code-mower:auto-merge` only prevents label-gated auto-merge; it
  does not override `auto_merge.enabled: true` when `require_label` is unset.

During the initial informational pilot, leave branch protection enforcement as
a promotion step: do not require `code-mower/gate`, keep `auto_merge.enabled: false`,
and merge manually only after clean audit evidence for the current PR head.
Promote enforcement only after your reviewer lanes meet
[Lane Promotion Policy](lane-promotion-policy.md).

When ready to enforce on the default branch, bind `code-mower/gate` directly to
your **Code Mower GitHub App** publisher (never GitHub Actions `app_id: 15368`,
and do not leave it on `"app_id": null` / **Any source**, which weakens source
enforcement):

1. Open GitHub repository settings → Branches → edit the default branch
   protection rule.
2. Enable **Require status checks to pass before merging**.
3. Add your CI checks (bound to GitHub Actions) and `code-mower/gate` bound to
   your Code Mower GitHub App after a live PR has received a `code-mower/gate`
   status from the App (see
   [Zero-Workflow Onboarding](v2-zero-workflow-onboarding.md)).

Verify the exact API binding:

```bash
gh api repos/OWNER/REPO/branches/main/protection/required_status_checks
```

For `code-mower/gate`, `checks[]` should show your Code Mower GitHub App's
numeric `app_id` (never `15368` and not `null`).

Now run policy and fleet diagnostics:

```bash
code-mower policy validate
code-mower doctor --concise
code-mower doctor --fleet --fleet-repos OWNER/REPO --cloud-gate-url https://YOUR_GATE_HOST --gate-app-slug YOUR_APP_SLUG
```

`code-mower policy validate` validates `.code-mower/policy.yml`, `code-mower doctor`
checks local runtime and provider readiness, and `code-mower doctor --fleet`
verifies that `code-mower/gate` is required (and not bound to GitHub Actions
`app_id: 15368`), Cloud Gate health, and worker readiness across repositories
(use the `gh api` check above to confirm the exact numeric `app_id` binding). For legacy
`code-mower.yml` repositories still migrating to zero-workflow policy,
`doctor --adoption --repo OWNER/REPO --json --share-safe` and
`doctor --supervised-pilot` remain available (with `--orchestrator-only` or
`--hosted-builders` on observer hosts, and `--strict` when warnings should fail
a bootstrap job). For auth-specific doctor failures, see
[Troubleshooting](troubleshooting.md).
When default adoption output shows local provider setup gaps on an observer
host, doctor includes the same posture commands as next-step hints in text and
JSON.
`doctor --supervised-pilot` adds a compact readiness rollup. Manual pilot
mode separates blockers from warnings and promotion to-dos, while
`--promoted-pilot` treats a missing required `code-mower/gate`, repository
auto-merge, or merge-capable gate credential as a blocker before green audits
may drive merge.
On a self-hosted Mac audit host, add `--runner` to include runner launch and
wrapper checks in the same proof.

When setup is visible enough to start work, use one command to check live lane
state:

```bash
code-mower lanes status --repo OWNER/REPO
```

It reports open Code Mower PR lanes, audit/gate labels, major checks, recent
Code Mower workflows, local board/process hints when present, and the next
operator action. It does not upload data or require any external viewer.
Local cwd paths are redacted by default; pass `--show-local-paths` only when you
are debugging on your own machine.
When a PR needs the gate recomputed manually, the text and JSON output include a
copy-pasteable dispatch command with `pr_number` and the current `head_sha`.
When you want a concise effectiveness snapshot for a status comment, run:

```bash
code-mower productivity report --repo OWNER/REPO
```

The report reads metadata-only local Board history and
`.code-mower/reviewer-spend.json`, and can also include aggregate
`productivity_summary` event files with `--cloud-event PATH`. It reports recent
PR/lane counts, observed reviewer PASS/BLOCKED signals, fix rounds, owner
actions, provider scorecards, promotion caveats, cost/tokens, and
cloud-provided merge/cycle metrics where known. Missing metrics mean unknown,
not zero, and scorecard recommendations stay advisory until reviewed against
[Lane Promotion Policy](lane-promotion-policy.md).

For built-in, privacy-safe ROI telemetry across recent pull requests, run:

```bash
code-mower stats --repo OWNER/REPO
```

Pass `--json` or `--markdown` for machine-readable or copyable output.

For a browser view of the same local-first metadata, run:

```bash
code-mower board serve --repo OWNER/REPO
```

The board serves only on loopback by default. It is read-only, does not upload
data, and uses the same local-path redaction as `lanes status`. If the default
port is busy, it picks a nearby free loopback port and prints the URL to open;
an explicit `--port` fails with a friendly conflict instead. The printed URL is
local to that machine or VM unless you create your own tunnel. `lanes status`
discovers local Board listeners best-effort across common macOS and Linux tools;
if listener inventory is restricted, GitHub PR/check status still reports.
Use `code-mower board list --repo OWNER/REPO --json` to see only Boards whose
`/api/identity` response verifies that repository. Omit `--repo` for the global
inventory, including legacy and unresponsive listeners. `board list` and
`lanes status` report the invoking, serving, and installed versions, compute
restart posture from invoking/serving parity, and identify managed services.
Identity-verified transient rows include a copyable `promotion_command`; stale
managed rows include their exact `restart_command`. Use
`code-mower board stop --repo OWNER/REPO --yes`, `code-mower board stop --port
PORT --yes`, or `code-mower board stop --pid PID --yes` only when you want to
stop a listener that the inventory identified as a high-confidence Code Mower
Board process. Selectors must agree: an ambiguous, duplicate, or contradicting
repository/port/PID selection stops nothing, and a port that a keepalive-managed
service would immediately reclaim is refused instead of being reported as
stopped. To keep one Board running across logout and reboot, install it as a
persistent service -- macOS only, through launchd -- with
`code-mower board service`; see
[Board Service Lifecycle](board-service-lifecycle.md).
Visible Board timestamps render in the browser's local timezone and keep the
original UTC value in hover text for precise handoffs.
The Board header shows the Code Mower version currently serving the page and
flags when a restart would pick up a newer installed package.
When you want the Recent Local History panel to fill while the board is open,
start it explicitly with:

```bash
code-mower board serve --repo OWNER/REPO --record-events
```

Live recording writes metadata-only snapshots to `.code-mower/board/events.jsonl`
at most once every 60 seconds by default. The Board also shows an owner queue,
and it summarizes reviewer verdict history and spend/latency from local board
events plus `.code-mower/reviewer-spend.json` when those files exist. Use
`code-mower board doctor --repo OWNER/REPO` to diagnose Board inputs, local
history, gate alerts, and optional agent cards without showing local paths by
default. Use `code-mower board reset --repo OWNER/REPO --yes` only when you want
to clear the local Board history file. Local
agents can publish opt-in status cards by writing metadata-only JSON files to
`.code-mower/board/agents/*.json`; the Board redacts local paths by default and
does not upload those cards.
For an explicit CodeMower.com Board mirror, use
`code-mower cloud board-snapshot --repo-slug OWNER/REPO --json` to inspect one
zero-report, metadata-only event. Add `--yes` only after reviewing the dry run.

## 7. Rehearse The Package Install Path

This proves Code Mower can be installed fresh and run the starter workflow in a
toy repository. It now also leaves the first-user evidence artifacts behind: a
starter calibration plan, reviewer metrics, lane policy, value report, cloud
export bundle, upload dry run, and CodeMower.com dogfood dry run.

```bash
code-mower migration package-install-rehearsal \
  --package-spec code-mower==3.0.0 \
  --allow-package-index \
  --python "$(command -v python3.12)" \
  --json
```

Use `--repo-path /path/to/repo` to validate the installed Code Mower CLI
against a real repository; if `tools/code_mower` exists, the rehearsal also
runs wrapper parity for mirror-removal, otherwise it detects and dry-runs the
repo's native checks.

See [First-User Install Rehearsal](first-user-install-rehearsal.md) for the
release-gate version of this command and the expected output artifacts.

## 8. Generate A Local Value Report

The starter corpus is only a command-path proof. It proves that the commands
run and the report path works. It does not prove that a reviewer should gate
merges. Replace it with your own known-clean and known-blocked PRs before
making lane promotion decisions, and use the
[Lane Promotion Policy](lane-promotion-policy.md) before giving any lane merge
authority.

```bash
code-mower calibration auto-discover \
  --repo OWNER/REPO \
  --last-n 20 \
  --output .code-mower/draft-calibration-corpus.json

code-mower calibration value-report .code-mower/draft-calibration-corpus.json \
  --output .code-mower/reviewer-value-report.md \
  --html-output .code-mower/reviewer-value-report.html
```

Zero-workflow `code-mower init` writes only `.code-mower/policy.yml`, so use
`calibration auto-discover` on repositories with merged PR history. On a fresh
repository with no merged PRs yet, inspect the starter value report emitted by
Step 7's `package-install-rehearsal` (or pass
`examples/demo-calibration/calibration-corpus.json` from a Code Mower source
checkout).

The Markdown report is easy to commit or paste into a PR. The optional HTML
report is a local, self-contained dashboard-style view for sharing with a team
before opting into CodeMower.com uploads.

## 9. Optional Cloud Export

Local-first is the default. To prepare an inspectable bundle for optional
cloud sharing:

```bash
code-mower cloud export \
  --report value-report=.code-mower/reviewer-value-report.md \
  --output-dir .code-mower/cloud-benchmark-bundle \
  --anonymous \
  --json
```

Preview an upload without sending data:

```bash
code-mower cloud upload .code-mower/cloud-benchmark-bundle --dry-run --json
```

Check endpoint, token, and bundle readiness:

```bash
code-mower cloud doctor .code-mower/cloud-benchmark-bundle --json
```

When you want to verify the hosted service too:

```bash
code-mower cloud doctor .code-mower/cloud-benchmark-bundle --probe-service --json
```

`--probe-service` calls the endpoint's health route, includes the dashboard URL,
and returns token-safe next-step commands.

Nothing uploads unless you pass `--yes`.

You do not need Supabase, Vercel, OAuth-app, DNS, service-role, database, or
hosted-secret setup to use Code Mower or opt into cloud sharing. Those are
CodeMower.com operator responsibilities.

To upload to Code Mower Cloud, create a team ingest token from:

```text
https://codemower.com/login
https://codemower.com/dashboard
```

Then configure the token locally:

```bash
code-mower cloud setup \
  --token-stdin \
  --team-id "YOUR_TEAM_SLUG" \
  --install-id "your-laptop" \
  --out ~/.config/code-mower/tokens/your-laptop.env

code-mower cloud upload .code-mower/cloud-benchmark-bundle --yes --json
```

`cloud setup` writes a private `0600` env file and prints only a token prefix.
Paste the dashboard token when prompted by stdin, then press Ctrl-D. The command
also records the file as the current local cloud profile, so future cloud upload
commands can load it after a shell or app restart. If the machine has multiple
stored profiles and no current profile, pass `--install-id your-laptop`,
`--token-file ~/.config/code-mower/tokens/your-laptop.env`, or source the file
before rerunning. Use `--force` only when intentionally replacing an existing token file.
Operator-issued tokens remain a fallback for teams that cannot use the
self-service dashboard yet.

For routine dogfooding after the one-off bundle preview, prefer:

```bash
code-mower cloud dogfood --json
code-mower cloud dogfood --yes --json
```

`cloud dogfood` auto-detects the current GitHub repo when possible, includes
common shareable reports if they exist, adds a metadata-only `dogfood_upload`
event, and is the easiest way to make the CodeMower.com dashboard useful over
time. Reviewer-run uploads automatically include `.code-mower/reviewer-spend.json`
when present, so routine dashboard refreshes do not need a separate spend-only
command.

To catch up recent GitHub Actions history after the token is configured:

```bash
code-mower cloud catch-up --repo-slug OWNER/REPO --limit 50 --json
code-mower cloud catch-up --repo-slug OWNER/REPO --limit 50 --yes --json
```

`cloud catch-up` stores only sanitized workflow metadata and `workflow_run`
events. It omits branch names and commit SHAs by default; add
`--include-git-ref` only after reviewing that privacy tradeoff.

## First Pilot Definition Of Done

One repository is ready for broader Code Mower use when:

- `code-mower policy validate`, `code-mower doctor`, and (after cutover)
  `code-mower doctor --fleet` have no unexplained failures.
- Codex and Claude can both run audits.
- A small PR can be reviewed cleanly without copied control-plane workflows.
- Private-repo GitHub Actions cost is understood.
- Cloud export output has been inspected before any upload.
- If cloud upload is enabled, the team token was created intentionally and is
  stored outside source control.
- If unattended non-protected squash merges are enabled, `code-mower/gate` is
  required and bound to your Code Mower GitHub App (`app_id`),
  `auto_merge.enabled: true` is set in `.code-mower/policy.yml`, and the Cloud
  Gate control plane runs `--profile active_pr_ops` with
  `CODE_MOWER_GITHUB_APP_ALLOW_AUTO_MERGE=1` and App `contents: write` +
  `pull_requests: write` permissions (legacy Actions-gated repositories instead
  used `CODE_MOWER_GATE_AUTOMERGE_TOKEN`).

For a concise map of which commands are launch-safe versus advanced/operator
surfaces, see [Launch Command Surface](launch-command-surface.md).

## What To Read Next

Read in this order when moving from a first reviewer gate to a real build loop:

- [Try Code Mower In 10 Minutes](try-in-10-minutes.md)
- [Build Loop In 30 Minutes](build-loop-in-30-minutes.md)
- [Orchestrator Prompt Pack](orchestrator-prompt-pack.md)
- [Quickstart Reference](quickstart.md)
- [Planning And Work Orders](planning-work-orders.md)
- [Builder Providers: Grok Build (formerly Cursor)](builders-grok-cursor.md)
- [Self-Hosted Mac Runner](self-hosted-mac-runner.md)
- [Build Loop Operations](build-loop.md)
- [Local Audit Runner](local-audit-runner.md)
- [Provider Matrix](provider-matrix.md)
- [GitHub Setup](github-setup.md)
- [Optional Slack Setup](slack-setup.md)

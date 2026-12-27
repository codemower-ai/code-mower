# Upgrade An Existing Repository

Use this flow when a repository already has Code Mower generated workflows,
wrappers, labels, or support files. Keep the upgrade as one reviewed PR so
setup drift is visible before it can affect lanes.

## 1. Record The Current Install

Run these from the machine that will operate the repository:

```bash
command -v code-mower
code-mower --version
```

If multiple agents share the machine, decide which installer owns this command
before upgrading it. Use the install matrix in [Install And Bootstrap](install.md)
for pipx, uv, and contributor-checkout paths.
When a hosted or peer agent performs the upgrade rehearsal, give it the
universal prompt in [Orchestrator Prompt Pack](orchestrator-prompt-pack.md) so
it reports the same active command, exact version, posture-specific doctor,
lanes status, and owner click-list as the primary orchestrator.

## 2. Upgrade The Tool To v3.5.0

Upgrade the installer that owns the active command before generating or
comparing setup. Running `setup-drift` under an older release only compares the
repository with that older release's packaged files.

Confirm `v3.5.0` is published on canonical PyPI and the
[v3.5.0 GitHub Release](https://github.com/codemower-ai/code-mower/releases/tag/v3.5.0),
and that `code-mower==3.5.0` resolves on your selected package index before
running either upgrade block.

For an existing pipx install:

```bash
python3.12 --version
export CODE_MOWER_PYTHON="$(command -v python3.12)"
PIP_NO_CACHE_DIR=1 pipx install --force --python "$CODE_MOWER_PYTHON" code-mower==3.5.0
hash -r
command -v code-mower
code-mower --version
```

For an existing uv tool install:

```bash
uv python install 3.12
uv tool install --python 3.12 --reinstall --refresh-package code-mower code-mower==3.5.0
hash -r
command -v code-mower
code-mower --version
```

Run only the block for the installer that should keep owning the command. The
final line must print `code-mower 3.5.0`, and `command -v` must still identify
that installer. If it does not, resolve the competing pipx/uv/checkout path
before changing repository files. This is the tool upgrade; the reviewed
repository setup upgrade follows below.

For existing `pipx`, `uv`, or `pip` installs, `code-mower self-update --version 3.5.0 --sync-rules`
automates the CLI upgrade, optional local runner-venv sync, and global agent rule sync.

### Day-2 Fleet Upgrade (Cloud Gate + Remote SSH Worker)

For repositories already running Pure Cloud Gate (`.code-mower/policy.yml` with zero copied workflows)
and a remote SSH audit worker host, preview and execute the full Day-2 fleet upgrade from a workstation
with SSH access to `<ssh-host>`, your Cloud Gate URL (`--cloud-gate-url` or `~/.config/code-mower/fleet.json`),
and the shared `CODE_MOWER_WORKER_TOKEN` (from `~/.config/code-mower/worker.env` / `--env-file`, or
set via `CODE_MOWER_WORKER_TOKEN` alongside matching `CODE_MOWER_CONTROL_PLANE_URL`).
`upgrade --fleet --apply` verifies Cloud Gate `/readyz`, updates the local CLI, **globally drains the
entire worker pool (`worker_id: "*"`) via `POST /worker/drain`**, upgrades and resumes the target SSH
worker, and runs installed-CLI `doctor --fleet`:

```bash
code-mower upgrade --fleet --worker-host <ssh-host> --version 3.5.0
code-mower upgrade --fleet --worker-host <ssh-host> --version 3.5.0 --apply
```

For migration to the Hosted GitHub App, preview
`code-mower upgrade --to-zero-workflow` (add `--keep-local-cli-audits` when
retaining self-hosted local-CLI audit workflows) separately. Follow the
[zero-workflow guide](v2-zero-workflow-onboarding.md) to verify the gate
publisher, CI and independent reviewers before removing any workflow.

## 3. Inspect Setup Drift

Run the read-only drift report:

```bash
code-mower migration setup-drift --repo-path . --json
code-mower migration setup-drift --repo-path .
```

If the repository already has generated builder or dispatch files, pass the
current builder set so the comparison includes those files instead of reporting
them as repo-only upgrade noise:

```bash
code-mower migration setup-drift --repo-path . --builders codex,claude,cursor
```

Run setup-drift from the full repository checkout. Thin workspaces, empty
directories, or paths without git tracking can make every generated file appear
`new`; the report prints a repo path hint when that posture is likely. If the
repo only has reviewer-lane workflows and no builder-dispatch files, the
builder hint says so and you should pass `--builders` only when builder lanes
are actually part of that repository.

The report classifies paths only; it does not include source, diffs,
transcripts, issue body text, auth output, local secret values, or secrets.

It compares exactly two operands, and both the text and JSON reports name them:

- source: the generated setup from the installed Code Mower package, for the
  config and profile the report names;
- target: the tracked repository files under `--repo-path`.

Each classification is defined on those operands, by presence and bytes:

- `same`: present on both sides with identical bytes.
- `differs`: present on both sides with different bytes. Review the file before
  copying the generated replacement.
- `new`: present in the generated setup only, not tracked in this repository.
- `repo-only`: tracked in this repository only; the current setup output does
  not generate it.
- `missing-from-output`: named by the setup plan but not readable from the
  installed package, so no comparison was made for that path.

A `differs` entry does not prove which side is newer — content alone cannot show
that. Check the installed package version the report names and the repository
history for the file before deciding which side to keep.

Do not delete `repo-only` or `missing-from-output` files automatically. They may
be product-specific shims, pinned wrappers, hand-written docs, or rollback
support. Keep, edit, or remove them only as an explicit review decision.

The JSON report includes a `standalone_pin` block and the text report prints a
concise standalone pin line even when the pin file is absent. A warning there
means the checked-in standalone ref is missing, placeholder, unreadable, or
different from the currently running Code Mower package. Treat it as an upgrade
review item: decide whether the repo should keep its current reviewed pin or
move the pin in the same upgrade PR.

When builder files are tracked but `--builders` was omitted, the report prints a
builder hint with the safest inferred `--builders` option. Rerun with that option
before copying generated setup if those builder lanes are still enabled.

## 4. Generate Fresh Setup Output

In v3.5.0, legacy copied-workflow and thin-reusable repositories migrate to
zero-workflow Cloud Gate (`.code-mower/policy.yml`) rather than regenerating
copied Actions workflows (`code-mower init` no longer accepts legacy `--easy`
or `--profile` flags):

```bash
code-mower policy show
code-mower init --dry-run
code-mower init --apply --output-dir .code-mower.generated
```

Use `code-mower policy show` to review your existing `code-mower.yml` settings
(and `code-mower policy preview-translate` if translating `CODEOWNERS` or
`.claude/approvals.yml`), then choose one clean end state (keeping both
`.code-mower/policy.yml` and root `code-mower.yml` fails closed as ambiguous):

- **Pure zero-workflow Cloud Gate + `code-mower worker` (recommended):** copy or
  merge `.code-mower/policy.yml` in step 5, carrying over supported settings
  (`preset`, `blocking`, `lanes` — `codex`, `claude`, `antigravity` only —
  `protected_paths`, `budgets`, `publication`, `auto_merge`). Before running
  `code-mower upgrade --to-zero-workflow` / `--apply`, update legacy
  `code-mower.yml` to set `gate.publisher: cloud_app` (if explicitly set to
  `github_actions`/`direct`) and retire active `driver: local_cli` lanes — or
  remove `code-mower.yml` once `.code-mower/policy.yml` (`gate_publisher: cloud_app`)
  is in place and no custom lane workflows remain — then remove any remaining
  legacy `code-mower.yml` before committing or running `code-mower doctor`.
- **Retaining legacy `local-cli-audit.yml` (`--keep-local-cli-audits`):** keep
  `code-mower.yml` (with `gate.publisher: cloud_app`), run
  `code-mower upgrade --to-zero-workflow --keep-local-cli-audits --apply`, and
  do **not** commit `.code-mower/policy.yml` until `local-cli-audit.yml` is
  retired (retained `local_cli` workflows still read `code-mower.yml`).

To update only `tools/code_mower_standalone_pin.env`, run
`code-mower upgrade --pin-only --pin v3.5.0 --apply` separately (add `--force`
to create or overwrite `.code-mower/AGENT_RULES.md`; otherwise any customized
`.code-mower/AGENT_RULES.md` is preserved unchanged).

## 5. Copy Only Intended Files

Open a branch for the upgrade PR, inspect `.code-mower.generated/`, and copy or
merge only the intended files (do not blindly overwrite an existing
`.code-mower/policy.yml`, and skip copying it when keeping `code-mower.yml`
with `--keep-local-cli-audits`):

```bash
git switch -c chore/code-mower-upgrade
ls -la .code-mower.generated/.code-mower/
# Review and copy/merge .code-mower.generated/.code-mower/policy.yml when adopting pure zero-workflow.
git status --short
```

Review the diff before committing. Carry repository-specific policy settings
into `.code-mower/policy.yml` (or keep `code-mower.yml` alone when using
`--keep-local-cli-audits`), and preserve custom local wrapper files, workflow
permissions, and owner-surface labels unless this upgrade intentionally changes
them.

## 6. Check Builder And Reviewer Identity

Confirm the generated builder identity matches how agents actually open PRs:

- `builder:<lane>` labels are the strongest merge-gate signal.
- authenticated PR authors are trusted when configured in `builder_identity`.
- `builder_identity.branch_prefixes` can infer labels such as `builder:cursor`.
- PR-body trailers are useful for provenance experiments, but are not trusted
  as merge-authority author-exclusion input.

For audit comments, set trusted author repository variables such as
`CLAUDE_AUDIT_BOT_AUTHORS` and `CODEX_BOT_AUTHORS` to the GitHub logins that
may post manual pilot verdicts. `doctor --adoption --github` verifies only
variable names and presence status; it never prints variable values.

## 7. Check Wrapper And Pin Drift

If the product repository uses standalone support wrappers, inspect:

- `tools/code_mower`
- `tools/code_mower_standalone_shadow.sh`
- `tools/code_mower_standalone_pin.env`
- `tools/run_codex_audit_pr.sh`
- `tools/run_claude_audit_pr.sh`

The pin file should point at a reviewed Code Mower release, tag, or package
source. Product wrappers should delegate to the pinned standalone package unless
the repository is intentionally keeping a local fallback. For deeper migrations,
use [Mirror-Removal Runbook](mirror-removal-runbook.md).

## 8. Verify And Open The PR

Run:

```bash
# Validate policy and run built-in offline smoke check:
code-mower policy validate
code-mower smoke

# Zero-workflow migration check (add --keep-local-cli-audits if retained in step 4):
code-mower upgrade --to-zero-workflow --check

code-mower doctor --adoption --repo OWNER/REPO --concise
code-mower doctor --adoption --repo OWNER/REPO --json
code-mower lanes status --repo OWNER/REPO
```

`--concise` is the maintained reading order for this verification.
It changes nothing about coverage — every check still runs — and the summary
leads with active failures and owner actions, then counts the
remaining warnings by group. Attach the `--json` output to the
upgrade PR when you need the complete evidence, and use `--advanced` (or plain
`doctor --adoption`) for the full text list of every check.

Then commit the reviewed setup changes and open the upgrade PR. Run the usual
peer audits and merge only when the current head has clean audit evidence and
`code-mower/gate` is green for repositories where the gate is required.

After merge, record the installed path/version again:

```bash
command -v code-mower
code-mower --version
```

## Devin Provider Identity And Compatibility

Code Mower now distinguishes these Devin identities:

- `devin` — the canonical hosted Devin lane. It now uses the Devin Sessions API
  v3 instead of GitHub issue-comment triggering. Read credentials from
  `DEVIN_API_KEY` and `DEVIN_ORG_ID`; require the exact repository in
  `CODE_MOWER_DEVIN_REPOSITORIES` before dispatch.
- `devin_cloud` — an accepted alias that resolves to the same `devin` hosted
  lane. It uses the same API credentials and response timeout.
- `devin_cli` — the local Devin CLI lane, informational and not merge authority.

Existing `code-mower.yml` files that select `devin` continue to work unchanged.
The builder provenance identity stays `builder:devin` for hosted and local
identities, so branch ownership, trailer prefixes, and dispatch label logic keep
working.

To adopt the new identities:

| Goal | Action |
|---|---|
| Keep using hosted Devin | Leave `devin` in `code-mower.yml` as-is. |
| Make hosted Devin explicit | Select `devin` in your profile; set service-user `DEVIN_API_KEY`, opaque `DEVIN_ORG_ID`, and the exact `OWNER/REPO` in `CODE_MOWER_DEVIN_REPOSITORIES`. The `devin_cloud` alias resolves to the same lane in campaigns and telemetry. |
| Try local Devin CLI | Select `devin_cli` in your profile, install `devin` on PATH, and set `CODE_MOWER_DEVIN_CLI_MODEL` or `DEVIN_CLI_MODEL`. |

`devin_cli` remains disabled by default and reports version and auth status with
bounded, privacy-safe output. Doctor never persists raw `devin auth status`
output or account identity, and records only the executable basename for this
lane, never a local filesystem path. Because Devin CLI uses the ambient login
state, doctor describes the auth probe as the ambient Devin CLI session rather
than an isolated campaign home. It participates in release campaigns through
the maintained `code_mower.campaign_adapters` adapter and is eligible for the
local audit and builder runner when explicitly selected. Install `devin` on
PATH, run `devin auth login` in a trusted environment, and set
`CODE_MOWER_DEVIN_CLI_MODEL` or `DEVIN_CLI_MODEL` before enabling it.

`devin` is now an API-first campaign transport. The `--issue` parameter is
optional and only records an audit marker; the `DEVIN_API_KEY` and
`DEVIN_ORG_ID` credentials are the dispatch trigger. The full slug must also
appear in `CODE_MOWER_DEVIN_REPOSITORIES`; a same-name personal fork therefore
cannot satisfy the intended organization target. The opaque `org-*`
`DEVIN_ORG_ID` is not compared with the GitHub owner name.

### Check One Devin Posture Before Assigning Work

Devin stays optional: Claude + Codex remain the default pair, and a repository
that never selected Devin sees no Devin checks. After selecting it, run one
command for the whole optional setup:

```bash
code-mower doctor --profile recommended --devin --repo OWNER/REPO --json
```

Pin the profile you selected in place of `recommended`, so a configuration with
more than one Devin lane is reported for that profile only. The `--devin` flag
also works before selection and prints the local CLI, hosted
API, and unavailable postures with the next action for each. Doctor reports the
selected transport, which authentication belongs to it, the create/view/manage
permissions the account owner must grant, the capabilities the transport does
not support, and the lifecycle recovery commands. It never reports credential
values, the service-user identity, the organization identifier, the configured
repository inventory, a local path, or raw provider output.

Pick exactly one posture; the two authentications are not interchangeable.

| Posture | Selection | Authentication | Next action when not ready |
|---|---|---|---|
| Local CLI | Select canonical lane `devin_cli` in legacy `code-mower.yml` profiles (replacing `devin` rather than repurposing `lanes.devin`), set `session_defaults.transports.devin: devin_cli`, and update any Devin alias in `session_defaults.participants` to `devin-cli` | the ambient Devin Desktop/CLI login on this machine | install `devin` on PATH (or set `CODE_MOWER_DEVIN_CLI_COMMAND`), then run `devin auth login` in a trusted environment |
| Hosted API | Select canonical lane `devin` in legacy `code-mower.yml` profiles (replacing `devin_cli` rather than repurposing `lanes.devin_cli`), set `session_defaults.transports.devin: devin_api_v3`, and update any Devin alias in `session_defaults.participants` to `devin-api-v3` | dedicated service-user credentials plus exact repository scope | set `DEVIN_API_KEY` and `org-*` `DEVIN_ORG_ID`, and add the exact `OWNER/REPO` to `CODE_MOWER_DEVIN_REPOSITORIES` |
| Unavailable | keep the default pair | none | report the unavailable capability and hand the work to a selected participant instead of substituting another product |

In v3, `code-mower init` initializes zero-workflow `.code-mower/policy.yml` only
and no longer accepts legacy `--profile` or `--set-transport` flags. For
repositories retaining a legacy `code-mower.yml` with canonical Devin lanes, keep
canonical lane identities separate (`lanes.devin_cli` is always local
`provider: devin_cli` / `transport: devin_cli` / `driver: local_cli`;
`lanes.devin` is always hosted `provider: devin` / `transport: devin_api_v3` /
`driver: hosted_bridge` — repurposing a canonical lane ID to the opposite
transport fails validation). Switch each affected profile's `lanes:` entry
between `devin_cli` and `devin`, align `session_defaults.transports.devin` and
any Devin participant alias (`devin-cli` vs `devin-api-v3`) across every profile
that selects Devin, leave unrelated participants and lanes unchanged, validate
with `code-mower config validate code-mower.yml`, review the diff in a normal
PR, and only then rerun `code-mower doctor <config> --profile <name> --devin` —
until the updated configuration is merged, the active posture is still the old
one.

A profile whose Devin lanes are custom-named is retargeted by editing those lanes
yourself: set `product: devin`, `provider: devin_cli` (hosted: `provider: devin`),
`transport: devin_cli` or `devin_api_v3`, and the matching `driver: local_cli` or
`hosted_bridge` on each named lane. Drop each lane's `capabilities` block to use the
maintained defaults for the new transport (or restate them for it) and retarget any
`provider_config.campaign_transport`, otherwise validation rejects declarations that
disagree with the transport. The saved selection is repository-wide, so inspect
every profile that selects Devin and retarget its named lanes the same way before
setting `session_defaults.transports.devin` and replacing any Devin participant
alias (`devin-cli` local, `devin-api-v3` hosted); a stale selection keeps choosing
the old transport, and a selection aligned for one profile alone contradicts
another profile's named lane. If your profiles intentionally keep different Devin
transports, save no `session_defaults.transports.devin` and no transport-specific
alias — name the product as `devin` and let each profile's lane declaration select
its own transport. Leave every other lane field, participant, and profile lane as
configured, review the diff, then rerun the pinned doctor command.
No generated command can retarget a lane your repository named, and the participant
picker would rebuild the profile around the lanes it knows.

Hosted credentials do not enable local execution, and a local login does not
authorize hosted sessions. Hosted Devin also cannot coordinate a session: use
`devin_cli`, Codex, or Claude as the host.

## Local Devin Builder Lane

Separately from the `devin_cli` reviewer contract above, `devin` can now also
run as a local **builder** lane on the self-hosted Mac lane runner, alongside
`codex` and `claude`. This reuses the same engine as those lanes: trusted-author
work-order filtering, one-issue/one-PR selection, single-writer pre-push
branch protection, and peer-audit dispatch.

To adopt it in a new or existing repo:

1. Install the `devin` CLI on the runner's `PATH` (or set
   `CODE_MOWER_DEVIN_CLI_COMMAND` to an absolute path) and authenticate it
   ahead of time; the lane runner never handles interactive login.
2. Add `devin` to your repository's self-hosted Mac lane runner configuration
   and workflow, provision the `builder:devin` and `dispatched:devin` labels,
   and maintain any repo-specific runbook notes (for example in
   `docs/lanes/devin.md`). In v3, `code-mower init` emits zero-workflow
   `.code-mower/policy.yml` only and no longer accepts `--builders` (use
   `code-mower migration setup-drift --repo-path . --builders codex,claude,devin`
   when inspecting legacy runner drift).
3. Optionally set `CODE_MOWER_DEVIN_CLI_MODEL` (or `DEVIN_CLI_MODEL`/
   `DEVIN_MODEL`) to record which model Devin CLI is running, and
   `LANE_DEVIN_EXTRA_FLAGS` for owner-approved extra CLI flags. The runner
   refuses to start if that override includes `--export`, `--continue`/`-c`,
   `--resume`/`-r`, or an attempt to override `--permission-mode`,
   `--sandbox`, `--prompt-file`, `--print`, `--respect-workspace-trust`, or
   `--config` (including their `--flag=value` forms).

Permission posture: the runner invokes the Devin CLI's non-interactive
`--print` mode with `--sandbox --permission-mode autonomous`. The Devin CLI's
own OS sandbox — not the lane's dedicated, disposable checkout by itself — is
the actual security boundary; the checkout-scoping is the same one used for
Codex and Claude, but a dedicated cwd alone is never described as a safety
boundary here. Autonomous mode auto-approves shell commands but still
requires interactive confirmation for Devin's dedicated file write/edit
tools, which a noninteractive `--print` run cannot answer and which would
abort the run, so the frozen work-order prompt explicitly instructs Devin to
perform every file creation and edit through shell commands only and never
call those dedicated tools. The frozen work order is written to a mode-0600
prompt file and passed with `--prompt-file`, never piped over stdin (the CLI
is invoked with stdin closed) and never inlined as prompt text in argv. The
runner never invokes `--export`, `--continue`, or `--resume`, and there is no
session continuation or export in this lane; it never uploads the prompt,
transcript, source, diff, issue body, raw stdout/stderr, auth output, or
local paths. After a successful build or fix round it records only bounded
provenance (provider/executor, model, tool version, elapsed time,
intervention count of zero, PR/head identity, and status) via `code-mower
builder record`, using `--provider devin_cli --executor devin_cli` — a
distinct local identity from a hosted Devin session (`devin`/`devin_cloud`),
even though both share the `builder:devin` label.

`code-mower lanes status` and the Board's local process discovery recognize
a running `devin` process as the Devin lane, reporting only its checkout
path (redacted by default) — never the prompt file path or prompt text.

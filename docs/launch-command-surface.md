# Launch Command Surface

Code Mower has more machinery than a first-time user should need to think
about. This page separates the launch-safe path from advanced/operator
commands.

## Initial Commands

Start with Claude + Codex by default. Choose the install path from
[Install And Bootstrap](install.md), then follow
[Try Code Mower In 10 Minutes](try-in-10-minutes.md) for the first peer audits.
The default `code-mower next-steps` and `code-mower --help` focus on this path.

| Command | Purpose | Writes? | Network? |
| --- | --- | --- | --- |
| `code-mower --version` | Confirm install. | no | no |
| `code-mower init --preset team` | Preview zero-workflow `.code-mower/policy.yml` (`solo`, `team`, or `regulated`; add `--apply` to write). | no | no |
| `code-mower init --preset team --apply --output-dir .code-mower.generated` | Stage `.code-mower/policy.yml` for review before copying into the repository root. | local files only | no |
| `code-mower smoke` | Verify end-to-end `red -> fixed -> green` seeded-defect gate enforcement offline by default. | temporary scratch dir | no |
| `code-mower preflight --builder BUILDER` | Run a local cross-vendor pre-flight audit against `origin/main...HEAD` (non-merge-authority; defaults to `180s` timeout for `codex`/`claude` and `900s` for `antigravity` per `#1548`, override with `--timeout`). | local round ledger (`~/.cache/code-mower-audits/preflight-rounds/`) | provider CLIs |
| `code-mower session start --repo OWNER/REPO --with claude,codex,devin --host codex` | Save an operating brief for the current agent and selected participants. | local session file | no |
| `code-mower session show --current` | Resolve this checkout's live orchestrator lease to its saved brief; nonzero with bounded guidance when none is current. | no | no |
| `code-mower lanes status --repo OWNER/REPO` | Show active PR lanes, gate/check state, local board/process hints, stale audit requeue guidance, and the next action. | no | GitHub optional |
| `code-mower productivity report --repo OWNER/REPO` | Summarize local Board history, reviewer spend, provider scorecards, promotion caveats, quality catches, fix rounds, owner actions, and optional cloud aggregate productivity events. | no | no |
| `code-mower board serve --repo OWNER/REPO` | Serve redacted lane status plus owner queue and local verdict/spend timelines in a local read-only browser board. | no | GitHub optional |
| `code-mower doctor --adoption --repo OWNER/REPO --json --share-safe` | Check Python, GitHub, provider CLIs, cloud token posture, and private-repo cost traps with local paths redacted. | no | optional GitHub/provider probes |
| `code-mower next-steps --profile recommended --repo OWNER/REPO` | Print the next recommended setup actions. | no | no |

## Later Workflows

These are optional after the initial peer-review loop works. Use
`code-mower next-steps --advanced` for calibration, migration, package rehearsal,
and cloud guidance, or `code-mower --help-all` for the full command inventory.
Select any additional builder or reviewer explicitly.

| Command | Purpose | Writes? | Network? |
| --- | --- | --- | --- |
| `code-mower app create --webhook-url https://gate.example.com/webhook --profile active_pr_ops --allow-checks-write --allow-actions-read --allow-contents-read` | Preview (or `--apply` to run) the local GitHub App Manifest flow and optional Railway deployment bootstrap. | local env / manifest preview (writes credentials with `--apply`) | GitHub App Manifest API with `--apply` |
| `code-mower project-context init --project-name "My Product"` | Create editable local project doctrine docs. | yes, local only | no |
| `code-mower context add --external path/to/doc.md` | Record external planning context as a metadata-only local manifest. | yes, local only | no |
| `code-mower plan from-github-issue owner/repo#123 --post` | Turn a GitHub issue into a plan and post a structured plan comment back to the issue. | optional local output | GitHub |
| `code-mower plan from-issue ...` | Turn copied issue text into a local/offline planning artifact. | yes, local only | no |
| `code-mower work-order draft ...` | Create an implementation contract from a plan or prompt, plus a metadata-only `*.cloud-event.json` sidecar. | yes, local only | no |
| `code-mower work-order attach-delivery ...` | Attach PR, reviewer-check, and merge identifiers to a work-order sidecar without source, diffs, transcripts, or issue bodies. | yes, local only | no |
| `code-mower builder record --provider grok_bot --executor cursor_cloud_agent ...` | Record source-free builder provenance after an agent opens a branch or PR. | yes, local only | no |
| `code-mower lanes status --repo OWNER/REPO --show-local-paths` | Include local cwd paths in the status snapshot for local debugging. | no | GitHub optional |
| `code-mower productivity report --repo OWNER/REPO --cloud-event PATH --json` | Include metadata-only `productivity_summary` aggregate event files and print the stable report JSON. | no | no |
| `code-mower board serve --repo OWNER/REPO --record-events` | Serve the board and append throttled metadata-only local history snapshots while it is open. | yes, local only | GitHub optional |
| `code-mower board serve --repo OWNER/REPO --agent-adapters-path PATH` | Read opt-in local agent cards from a custom metadata-only adapter directory. | no | no |
| `code-mower board serve --repo OWNER/REPO --observations-path PATH` | Render local `code_mower.boardObservation.v1` records from a custom read-only directory. The Board consumes that contract and never writes one. | no | no |
| `code-mower board list --repo OWNER/REPO --json` | List only identity-verified local Boards for a repository, with invoking/serving/installed versions, service identity, restart posture, copyable service guidance, ports, and redacted cwd paths by default. Omit `--repo` for the global inventory. | no | no |
| `code-mower board stop --port PORT --yes` | Stop a local Board listener that the inventory identified as Code Mower. | local process signal | no |
| `code-mower board record --repo OWNER/REPO` | Append one redacted status snapshot to `.code-mower/board/events.jsonl` for local board history. | yes, local only | GitHub optional |
| `code-mower board events` | Print recent local board-history events without calling GitHub. | no | no |
| `code-mower board doctor --repo OWNER/REPO` | Diagnose Board inputs, local history, gate alerts, owner queue, and optional agent cards with redacted local paths by default. | no | GitHub optional |
| `code-mower board reset --repo OWNER/REPO --yes` | Delete only the local Board history file after explicit confirmation. | yes, local only | no |
| `code-mower doctor --adoption --hosted-builders --repo OWNER/REPO --json --share-safe` | Check hosted-builder or orchestrator setup without requiring local Codex/Claude CLIs on this machine; local paths stay redacted. | no | optional GitHub/provider probes |
| `code-mower doctor --adoption --repo OWNER/REPO --json --include-local-paths` | Restore local diagnostic path values for private debugging; do not attach or upload this output. | no | optional GitHub/provider probes |
| `code-mower doctor --supervised-pilot --repo OWNER/REPO --json` | Summarize manual-pilot readiness with blockers, owner actions, warnings, promotion to-dos, cloud token, and Board visibility. | no | optional GitHub/provider probes |
| `code-mower doctor --promoted-pilot --repo OWNER/REPO --json` | Check the stricter posture needed before green audits may drive auto-merge. | no | optional GitHub/provider probes |
| `code-mower policy validate` | Validate `.code-mower/policy.yml` schema and preset rules before committing or upgrading (pair with `code-mower doctor --fleet` for repo and Cloud Gate drift checks). | no | no |
| `code-mower migration package-install-rehearsal ...` | Prove install, toy repo, starter report, and cloud dry-run path. | yes, scratch workspace | no uploads |
| `code-mower policy show --cloud-projection` | Print the compact Cloud Gate projection (`p2_round_limit`, `p2_limit_require_owner`, `protected_paths`, `decision_authorities`, `owner_logins`, `gate_publisher`; omits `max_pr_lines`, `pr_ops_config`, `auto_approve`, and `auto_merge`). Cloud Gate reads `.code-mower/policy.yml` automatically when `--allow-policy-auto-read` is enabled (`POST /policy-sync` and `policy sync-cloud` were removed). | no | no |
| `code-mower worker pair --control-plane-url https://gate.example.com` | Preview (or `--apply` to pair) a worker host against Cloud Gate `/worker/status`, install the LaunchAgent, and run smoke probes (supply the active token via an existing `worker.env`, `--token-stdin`, or `--token-file PATH`, or pass `--rotate-token --sync-railway --railway-service SERVICE --railway-env ENV` with `--apply` to write or rotate a new token on Railway). | local files & LaunchAgent with `--apply` (plus Railway variable with `--sync-railway`) | Cloud Gate HTTPS / provider CLIs; optional Railway CLI with `--sync-railway` |
| `code-mower worker init --control-plane-url https://gate.example.com` | Preview (or `--apply` to initialize) 0600 `worker.env`, LaunchAgent service, and provider smoke probes (`worker run`, `worker smoke`, `worker self-update`, `worker service install\|status\|restart\|remove`). | local files & LaunchAgent with `--apply` | Cloud Gate HTTPS / provider CLIs |
| `code-mower fleet init-config --cloud-gate-url https://gate.example.com --worker-host <host>` | Write `~/.config/code-mower/fleet.json` (mode `0600`) with shared defaults (`cloud_gate_url`, `worker_host`, plus optional `--repos` and `--gate-app-slug`) for zero-flag fleet commands. | local `fleet.json` (`0600`) | no |
| `code-mower doctor --fleet --worker-host <host>` | Audit fleet consistency across repos, builder rules, Cloud Gate `/readyz`, and remote SSH worker liveness, version, and provider smoke checks (reads `fleet.json:worker_host` when omitted). | no | GitHub, Cloud Gate HTTPS, SSH worker |
| `code-mower upgrade --fleet --worker-host <host>` | Preview (or `--apply` to run) a Day-2 fleet upgrade: verify Cloud Gate `/readyz`, update the local CLI, globally drain worker pool `'*'` on Cloud Gate (`--worker-id '*'`), upgrade the remote SSH worker, and run `doctor --fleet`. | local CLI, Cloud Gate pool `'*'` drain/undrain state, & remote worker with `--apply` | PyPI, Cloud Gate HTTPS, SSH worker |
| `code-mower self-update --refresh` | Check or update the packaged `code-mower` CLI while bypassing PyPI HTTP caches (`Cache-Control: no-cache`, `pip --no-cache-dir`, and bounded PEP 691 propagation retry; add `--check` or `--dry-run` to inspect without mutating). | local CLI install & local shared `audit-runner-venv` if present (none with `--check`/`--dry-run` or `--skip-runner-venv` for the venv) | PyPI |
| `code-mower stats --repo OWNER/REPO` | Report privacy-safe repository ROI telemetry (merge latency, Round-1 pass rate, confirmed P0/P1 per kLOC, revert/hotfix rate; supports `--since`, `--last`, `--json`, `--markdown`). | no | GitHub API via `gh` |
| `code-mower calibration bench --list` | Inspect the offline 51-case seeded calibration suite; pass `--live`, `--save-baseline`, `--gate`, or `--check-version-bump` to run and gate reviewer models/harnesses. | optional baseline file with `--save-baseline` | only with `--live` |
| `code-mower calibration auto-discover --repo OWNER/REPO --last-n 20 --output .code-mower/draft-calibration-corpus.json` | Bootstrap a draft corpus from recent merged PRs and review signals. | yes, local output file | GitHub |
| `code-mower calibration value-report ...` | Generate a local reviewer value report. | yes, local output file | no |
| `code-mower cloud export --event work_order=...` | Build an inspectable metadata bundle, including issue/work-order provenance when supplied. | yes, local output dir | no |
| `code-mower cloud upload ... --dry-run` | Preview upload payload without sending it. | no | no upload |
| `code-mower cloud dogfood --json` | Preview routine metadata upload. | no | no upload |
| `code-mower cloud dogfood --yes --json` | Upload sanitized metadata after explicit confirmation. | no | yes |
| `code-mower cloud board-snapshot --repo-slug OWNER/REPO --json` | Preview a metadata-only Board mirror event with zero reports. | no | no upload |
| `code-mower cloud board-snapshot --repo-slug OWNER/REPO --yes --json` | Upload the explicit Board mirror event after inspection. | no | yes |

## Optional Hosted Slack

For an ordinary hosted installation, a Code Mower team administrator opens
**Setup → Manage Slack integration** in the dashboard and completes Slack OAuth
for one private workspace. No CLI manifest command, local Slack credential, or
self-hosted service is required. After an administrator binds an exact member,
repository alias, and private unshared channel, users can run `/codemower help`,
`start`, `status`, `answer`, and `cancel`. The qualified supervisor still owns
execution, review, and provider lifecycle; Slack grants none of those powers.

The following CLI commands belong to operator/self-host preparation and
readiness inspection. They are not first-user setup commands.

| Command | Purpose | Writes? | Network? |
| --- | --- | --- | --- |
| `code-mower slack setup --manifest slack-app.json --interactive` | Generate the static hosted-app manifest for an operator-owned Slack app after terminal confirmation. | new mode-0600 local file | no |
| `code-mower slack setup --manifest slack-app.json --yes` | Generate the same manifest for an explicitly opted-in script. | new mode-0600 local file | no |
| `code-mower slack doctor` | Show closed, redacted readiness states without contacting a host. | no | no |
| `code-mower doctor --slack --json` | Run the same Slack-only default doctor and emit its closed JSON schema. | no | no |
| `code-mower slack doctor --probe /absolute/operator/probe --json` | Ask an explicitly selected trusted private-host adapter for fresh, redacted readiness observations. | no | operator probe may use its existing authenticated interfaces |

The manifest command does not create a Slack app, perform OAuth, fetch
credentials, change hosted policy, or deploy a service. See
[Optional Slack setup](slack-setup.md) for the separate hosted and operator
paths, supported private-workspace behavior, and privacy boundaries.

## Advanced Or Operator Commands

These commands are real, but they are not the first-user spine.

- Provider runners: `codex-audit`, `claude-audit`, `gemini-cli`,
  `antigravity-cli`, `hermes-cli`, `coderabbit-cli`, `local-llm`.
- Workflow helpers: `trailer-comment-labeler`, `saas-reviewer-labeler`,
  `clear-stale`, `blind-review`, `decide`.
- Migration and packaging internals: `package`, `bootstrap`, advanced
  `migration` subcommands.
- Planning and authoring-intelligence surfaces: `work-order`, `builder`,
  `builder-experiment`, `telemetry`, future ACP or orchestrator bridges.

The planning commands are local-first and safe to try early, but they are not
required for a first audit. See [planning-work-orders.md](planning-work-orders.md)
when a team wants project doctrine, issue-derived plans, or builder experiment
seeds before implementation starts.

Treat these as opt-in after the launch-safe commands are boring in one
repository.

## Promotion Rule

Manual and informational lanes can be tried early. Merge-gating lanes should
wait until:

1. `doctor --adoption --repo OWNER/REPO` has no unexplained failures;
2. the provider can run a real prompt or audit smoke;
3. known-clean controls stay quiet;
4. known-blocked controls are caught; and
5. the value report supports promotion.

That rule is what keeps Code Mower from becoming a pile of bots with labels.

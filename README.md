# Code Mower

Code Mower adds a supervised operating layer around AI coding agents. It helps
teams give one builder ownership of a change, obtain independent reviews on the
current pull-request head, recover stalled work, and measure which builder and
reviewer combinations are useful on their own codebase.

Code Mower is supervised-pilot, bring-your-own-agent-loop software.
It is not a drop-in unattended merge gate. Humans still own credentials,
repository policy, reviewer promotion, and exceptional decisions.

<!-- code-mower:release-facts:start -->
This source defines Code Mower `v2.3.0`, with package spec
`code-mower==2.3.0`. Confirm the release tag on GitHub Releases and the package
version on the selected index before using an index install command; source version
and publication state are separate facts.
Python 3.12 or newer is required.
See the [release notes](https://github.com/codemower-ai/code-mower/blob/main/docs/v230-release-notes.md)
and [qualification contract](https://github.com/codemower-ai/code-mower/blob/main/docs/v230-qualification.md).
<!-- code-mower:release-facts:end -->
Historical v1.4.x artifacts and qualification records remain unchanged.
The v1.4.2 release did not claim the bounded hosted Devin canary tracked by
[#951](https://github.com/codemower-ai/code-mower/issues/951); that result is
not claimed by its immutable qualification record.

Documentation on `main` follows the source on `main`. For an installed
release, read its immutable versioned guide. After v2.3.0 publication, use the
[`v2.3.0` guide](https://github.com/codemower-ai/code-mower/blob/v2.3.0/docs/try-in-10-minutes.md).
Confirm the tag and package exist before using pinned install commands.

## What Code Mower Adds

You can run Claude Code, Codex, Devin, or another coding agent directly. Code
Mower supplies the shared workflow around them:

- one orchestrator and one writer per branch;
- provider-neutral work orders, handoffs, status, and recovery;
- independent, structured reviews bound to the current PR head;
- repository-specific calibration before a reviewer gains merge authority;
- local reports for quality, latency, cost, interventions, and outcomes;
- setup diagnostics for provider auth, GitHub permissions, and private-repo
  Actions cost; and
- optional, explicitly authorized organizational context and metadata sharing.

The default setup is deliberately small: Claude Code and Codex. Additional
participants are opt-in and keep their own execution, privacy, cost, and
promotion requirements.

### What's New In v2.3.0

- **Multi-installation Cloud Gate, auto-read `.code-mower/policy.yml`, and opt-in squash auto-merge.**
  Hosted Cloud Gate supports multiple GitHub App installations with isolated
  token/halt/rate-limit state, automatically reads `.code-mower/policy.yml`
  with SQLite caching and push-webhook invalidation (retiring
  `POST /policy-sync`), and supports opt-in squash auto-merge for
  non-protected PRs using an uncached single-repo token and strict
  `CODE_MOWER_BUILDER:<vendor>` trailer preservation.
- **Zero-PAT worker clone tokens, `worker pair`, and blocked Check Run findings.**
  `POST /worker/claim` can mint short-lived per-lease read-only clone tokens
  (`--allow-worker-clone-tokens`), `code-mower worker pair` automates
  control-plane pairing and smoke checks, blocked `code-mower/audit/<lane>`
  Check Runs render sanitized structured findings and annotations when opted in
  via `publication.include_structured_findings` (supported in both
  `code-mower.yml` and `.code-mower/policy.yml`), and macOS workers fall back
  cleanly to headless LaunchAgent sessions.
- **Gate reliability, conditional multi-workflow P2 cap, and fleet/CI hardening.**
  Conditional (`paths:`/`branches:`) CI workflows participate in fail-closed P2
  cap evaluation, `doctor --fleet` recognizes pure zero-workflow
  `.code-mower/policy.yml` Cloud Gate repos, gate evaluation auto-retries once
  on transient comment-pagination drift, and CI adds docs-only fast paths plus
  automated offline `calibration bench` verification.

### Core v2.0 Platform Highlights

- **6 Control Knobs** fit in about 20 lines of `.code-mower/policy.yml`
  (`preset`, `blocking`, `lanes`, `gate_publisher`, `protected_paths`, and `budgets`).
  Use `code-mower policy show` to inspect the policy, `code-mower policy validate`
  to check it, and `code-mower policy preview-translate` to preview a conversion
  from existing rules.
- **Zero-workflow Hosted Cloud App.** The App publishes `code-mower/gate`
  without copied control-plane workflows. With `active_pr_ops` enabled, it dispatches
  independent audits. `IdempotentAuditDispatcher` prevents duplicate requests
  and `/audit-verdicts` verifies submissions. Preview migration with
  `code-mower upgrade --to-zero-workflow`.
- **One-command verification.** `code-mower smoke` seeds a defect and verifies
  its fix offline by default (`red -> fixed -> green`). On a self-hosted runner,
  `code-mower runners smoke` runs an isolated Claude/Codex canary.
- **11 core CLI commands** appear in `code-mower --help` (`init`, `doctor`,
  `policy`, `preflight`, `upgrade`, `gate`, `replay`, `runners`, `board`, `mcp`, and
  `smoke`). Use `code-mower --help-all` to find lazy-loaded integrations such as
  `slack`, `tracker`, `context-graph`, `cloud`, and `calibration`.
- **PR-size guardrails.** `preflight` warns above 75% of the line budget and
  fails closed on oversized PRs. `code-mower agent install-hooks` adds a local
  `pre-push` check. The hosted gate enforces configured `max_pr_lines` and
  `max_pr_files` before dispatching audits.
- **Calibration-earned `auto_approve`** is off by default. Eligibility is
  advisory and requires repository calibration. Protected paths always require
  human approval.

## Start Here

Use the maintained journey for the task you are doing:

1. [Install And Bootstrap](https://github.com/codemower-ai/code-mower/blob/main/docs/install.md) with the supported pipx, uv, or
   contributor path.
2. [Run the first repository setup](https://github.com/codemower-ai/code-mower/blob/main/docs/quickstart.md) and keep the initial
   Claude + Codex reviewer gate manual.
3. For an existing integration, follow the
   [upgrade guide](https://github.com/codemower-ai/code-mower/blob/main/docs/upgrade-existing-repo.md) before copying generated files.
4. Operate the local Board through the
   [service lifecycle guide](https://github.com/codemower-ai/code-mower/blob/main/docs/board-service-lifecycle.md).
5. Use [troubleshooting](https://github.com/codemower-ai/code-mower/blob/main/docs/troubleshooting.md) when a check or provider is
   not ready.

For a cloud gate without copied control-plane workflows, follow the
[zero-workflow onboarding guide](https://github.com/codemower-ai/code-mower/blob/main/docs/v2-zero-workflow-onboarding.md).
Preview `code-mower init --v2 --preset team` and run `code-mower smoke` locally
before enabling branch protection.

The install guide owns exact package commands. The quickstart owns the first
repository workflow. Supporting runbooks link to those contracts instead of
copying version-sensitive setup blocks.

To inspect representative output before installing, use the
[synthetic calibration example](https://github.com/codemower-ai/code-mower/blob/main/examples/demo-calibration/README.md) and
[Board demo](https://github.com/codemower-ai/code-mower/blob/main/examples/board-demo/README.md).

## Participants And Sessions

Choose participants interactively or explicitly:

```bash
code-mower init --interactive
code-mower init --with claude,codex,devin
```

Both commands preview by default. Add `--apply` only when you are ready to
write the generated setup.

The agent that starts a session is the implicit orchestrator:

```bash
code-mower session start \
  --repo OWNER/REPO \
  --with claude,codex,devin \
  --host codex
```

`session start` saves an operating brief and takes the local single-orchestrator
lease. It does not launch every selected product. The host uses the execution
paths available for each participant and records explicit handoffs where Code
Mower has no automatic transport. Later, from anywhere in the checkout,
`code-mower session show --current` finds the brief the live lease names and
`code-mower session lease show` reports the lease itself; neither changes state.
The default is 12 hours. A later process can renew or release the same session
ID with `session lease renew --session-id SESSION_ID` or `session lease release
--session-id SESSION_ID`; stop its writers before release. Use `session start
--dry-run` or `--no-lease` for read-only work.

Codex, Claude Code, Grok Build (formerly Cursor), and Antigravity (owner-directed)
are qualified for session coordination, telemetry, and the local lease.
Code Mower recognizes Devin, Grok Bot, Muse, and custom hosts for briefs and
provenance. These hosts require an explicit handoff or provider-specific
transport for execution. See
[Participants And Sessions](https://github.com/codemower-ai/code-mower/blob/main/docs/sessions.md) and the
[Provider Matrix](https://github.com/codemower-ai/code-mower/blob/main/docs/provider-matrix.md).

## Optional Organizational Context

The base installation works without an organizational-memory provider. The
optional Coworker integration gives approved Claude, Codex, and Devin roles the same
bounded, cited evidence through an explicitly selected private account. Account
identity and credentials stay outside the repository.

After installing the optional dependencies and connecting an approved account,
the guided path carries one work item through retrieval, builder delivery,
current-head attachment, independent review, and private feedback:

```bash
code-mower session start --repo OWNER/REPO --host codex --work-item EXAMPLE-123
code-mower session context prepare .code-mower/sessions/SESSION.json
code-mower session context deliver .code-mower/sessions/SESSION.json
code-mower session context attach .code-mower/sessions/SESSION.json --pr 42
code-mower session context feedback .code-mower/sessions/SESSION.json \
  --reviewer claude
```

Every delivery and feedback read reauthorizes online. Private evidence and
private review findings must not be copied into tracked files or public logs.
Start with [Optional Organizational Context Setup](https://github.com/codemower-ai/code-mower/blob/main/docs/context-setup.md).

## Roles

- **Orchestrator:** the hosting agent by default; coordinates the work item,
  assignments, evidence, reviews, recovery, and owner actions.
- **Builder:** the only writer for its PR branch.
- **Reviewer:** an independent current-head audit. A builder's own review does
  not satisfy the peer-review requirement.
- **Merge authority:** repository policy. Selecting a participant never grants
  it.
- **Context provider:** supplies approved evidence; it cannot build, review,
  orchestrate, write to the tracker, or merge.

Code Mower records builder provenance for Claude Code, Codex, Cursor-style
hosted builders, Devin, and other authoring lanes. Its generated templates now
support the supervised issue-to-merge loop end to end, with provider-specific
adapters handling product differences.

## What Calibration Does And Does Not Prove

The generated starter corpus proves that the command and report paths work. It
does not prove that a reviewer should gate merges.

Bootstrap a draft from recent repository history:

```bash
code-mower calibration auto-discover \
  --repo OWNER/REPO \
  --last-n 20 \
  --output .code-mower/draft-calibration-corpus.json
```

Review every proposed disposition. Promote a lane only after known-clean and
known-blocked evidence satisfies the
[lane promotion policy](https://github.com/codemower-ai/code-mower/blob/main/docs/lane-promotion-policy.md).

## Local Status And Board

`lanes status` is the concise terminal view. The optional Board serves the same
redacted metadata on loopback:

```bash
code-mower lanes status --repo OWNER/REPO
code-mower productivity report --repo OWNER/REPO
code-mower board serve --repo OWNER/REPO
```

Plain `board serve` is read-only. Add `--record-events` to append throttled,
metadata-only local history:

```bash
code-mower board serve --repo OWNER/REPO --record-events
code-mower board record --repo OWNER/REPO
code-mower board events
code-mower board doctor --repo OWNER/REPO
code-mower board reset --repo OWNER/REPO --yes
```

The Board includes the owner queue, reviewer verdict history and spend/latency
when those local inputs exist. It binds to loopback only. Local paths are
redacted by default. The Board does not upload data.

To keep one Board running across logout and reboot, install it as a persistent
local service. macOS is the supported platform, through launchd; every other
platform refuses rather than calling a transient process a service:

```bash
code-mower board service render --repo OWNER/REPO --repo-path . --port 5332
code-mower board service install --repo OWNER/REPO --repo-path . --port 5332
code-mower board service status --json
code-mower board service restart --repo OWNER/REPO --repo-path . --port 5332
code-mower board service remove --repo OWNER/REPO --yes
```

`render` prints the exact definition before anything is applied. `board stop
--repo OWNER/REPO` resolves one exact known binding and refuses an ambiguous,
duplicate, or contradicting selection, and it refuses a port a keepalive-managed
service would immediately reclaim. See
[Board Service Lifecycle](https://github.com/codemower-ai/code-mower/blob/main/docs/board-service-lifecycle.md) for the serving gate,
delayed health, and the fail-closed refusals.

## Optional Cloud Sharing

The OSS package works without CodeMower.com. Cloud sharing is an explicit,
dry-run-first path for sanitized metadata and selected reports:

```bash
code-mower cloud dogfood --json
code-mower cloud board-snapshot --repo-slug OWNER/REPO --json
```

Neither command uploads without `--yes`. Default bundles exclude source code,
raw diffs, model transcripts, raw stdout/stderr, auth output, issue body text,
local secret values, and secrets. See [Cloud Sharing](https://github.com/codemower-ai/code-mower/blob/main/docs/cloud-sharing.md)
and the [Cloud Data Contract](https://github.com/codemower-ai/code-mower/blob/main/docs/cloud-data-contract.md).

## Optional Hosted Slack

v2.3.0 retains the basic Slack control surface introduced in v1.5.0 for one
private workspace and one authorized private, unshared channel. A Code Mower
team administrator opens
**Setup → Manage Slack integration** in the hosted dashboard and completes OAuth
as a Slack workspace administrator. Ordinary hosted setup does not require a
local manifest, Slack app creation, or Slack credentials on the user's machine.

The app requests only the bot `commands` scope. It does not request message or
channel history, posting, files, email, user tokens, Events API subscriptions,
Socket Mode, or an organization-wide install. An administrator binds exact
Slack user, repository alias, and private-channel identities before users can
run `/codemower help`, `start`, `status`, `answer`, or `cancel`. Replies are
requester-private.

Slack is an authenticated request surface, not an agent or authority. The
qualified supervisor reauthorizes execution and owns the provider lifecycle,
independent review, and completion/cancellation evidence. Slack cannot approve
provider permissions, change safe mode, or grant merge authority. Command and
modal text cross from Slack to the hosted service and may be sent to the
configured supervisor/builder for an authorized task; credentials, routing
identifiers, raw payloads, and private bindings are excluded from logs, Board,
cloud exports, and public diagnostics.

App/deployment operators have a separate manifest and redacted readiness path.
See [Optional Slack Setup](https://github.com/codemower-ai/code-mower/blob/main/docs/slack-setup.md)
for both workflows, supported behavior, and the trust boundary.

## Current Capabilities And Limits

| Area | v2.3.0 posture |
| --- | --- |
| Default builders and reviewers | Claude Code + Codex (plus opt-in calibrated Antigravity reviewer lane) |
| Qualified session hosts | Codex, Claude Code, Grok Build (formerly Cursor), and Antigravity (owner-directed) |
| Other session hosts | Devin, Grok Bot, Muse, and custom hosts are recognized for briefs and provenance. Execution requires an explicit handoff or provider-specific transport. |
| Devin | Maintained local builder lane and an exact PR-bound hosted work-order library seam (`code_mower.devin_work_orders`, no packaged CLI command); local review remains informational and Devin is not yet a qualified peer orchestrator |
| Organizational context | Optional Coworker delivery to approved Claude/Codex/Devin/Antigravity roles |
| Work trackers | GitHub Issues by default; Jira Cloud is optional and guarded |
| Forge and merge gate | GitHub |
| Cloud | Optional metadata/report upload; no upload by default |
| Graphify | Optional bounded local repository-graph provider behind the packet contract; no default dependency and no network access for the provider |
| Slack | Optional hosted OAuth and `/codemower` control surface for one private workspace/channel; exact bindings, qualified supervisor, and numeric caps gate work; metadata-only lifecycle summaries require exact hosted capability acceptance |

GitLab, Bitbucket, broad unattended rollout, uncalibrated merge gates, Devin
peer-orchestrator/reviewer parity, a hosted work-order CLI, a required Graphify
dependency, Slack-to-Board links, and rich Slack UX are outside v2.3.0. The current priorities
and boundaries are recorded in
[Current State And Roadmap](https://github.com/codemower-ai/code-mower/blob/main/docs/current-state-and-roadmap.md).

## Optional Repository Context Graph

Graphify's optional bounded provider foundation landed in v1.4.0; its complete
qualified integration, scorecard and query behavior shipped in v1.4.1 and
remain available in v2.3.0. It is separately installed into an operator-owned
environment, explicitly activated, and outside the base dependency set: a
default Claude + Codex install adds no Graphify dependency, no indexer, no
background service, and no watcher.

```bash
code-mower init --graphify
code-mower context-graph doctor
code-mower context-graph status --json
```

`init --graphify` only renders acquisition and pin guidance; it installs and
indexes nothing. Start with
[Optional Graphify Setup](https://github.com/codemower-ai/code-mower/blob/main/docs/graphify-setup.md) for the acquisition and
ramp-up flow, [Local Repository Graph Lifecycle](https://github.com/codemower-ai/code-mower/blob/main/docs/context-graph-lifecycle.md)
for what a build is allowed to see and where its state lives, and
[Bounded Queries And Context Packets](https://github.com/codemower-ai/code-mower/blob/main/docs/context-graph-queries.md) for the
four questions and the packet contract.

The v1.5.x line includes #1007's bounded 16 MiB provider-manifest reader,
`doc_ref` non-code exclusions, JavaScript/TypeScript related-test conventions
and import relationships, plus parser/runtime/single-worker guidance. #1031 makes search
readiness agree with the installed query reader and preserves usable bounded
partial answers. The accepted `graphifyy==0.9.58` pin is unchanged. Upgrade does
not repair existing graphs: explicitly refresh affected/partial generations,
such as an older partial frontend generation. Inspect
`code-mower context-graph status --json`; a generation it already reports usable
does not need rebuilding. See
[Graphify upgrade guidance](https://github.com/codemower-ai/code-mower/blob/main/docs/graphify-setup.md#v150-compatibility-and-existing-generations).

## Documentation

The generated [documentation index](https://github.com/codemower-ai/code-mower/blob/main/docs/README.md) lists every canonical guide
and identifies supporting and historical material. The maintained user journey
is [install](https://github.com/codemower-ai/code-mower/blob/main/docs/install.md), [first repository setup](https://github.com/codemower-ai/code-mower/blob/main/docs/quickstart.md),
[upgrade](https://github.com/codemower-ai/code-mower/blob/main/docs/upgrade-existing-repo.md), [Board operation](https://github.com/codemower-ai/code-mower/blob/main/docs/board-service-lifecycle.md),
and [troubleshooting](https://github.com/codemower-ai/code-mower/blob/main/docs/troubleshooting.md).

For architecture, sessions, Graphify, Slack, Jira, provider selection, release
operations, and the roadmap, use that index rather than a second hand-maintained
link catalog here. See [Contributing](https://github.com/codemower-ai/code-mower/blob/main/CONTRIBUTING.md), [Support](https://github.com/codemower-ai/code-mower/blob/main/SUPPORT.md),
[Security Policy](https://github.com/codemower-ai/code-mower/blob/main/SECURITY.md), and the [Code of Conduct](https://github.com/codemower-ai/code-mower/blob/main/CODE_OF_CONDUCT.md)
for repository participation and support boundaries.

## License

The Code Mower open-source core is licensed under Apache-2.0. Hosted reporting,
managed integrations, private telemetry and benchmark products, enterprise
controls, and support are separate commercial surfaces unless licensed
otherwise.

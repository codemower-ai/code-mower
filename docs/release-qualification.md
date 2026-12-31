# Release Qualification

Examples use `vX.Y.Z`, `code-mower==X.Y.Z`, and
`campaign-vX.Y.Z`. Replace them with the exact candidate tag, package spec,
and campaign id for the release being qualified.

The `code-mower release qualify` command runs local release qualification with a stable adoption-result schema.

Release qualification proves that an exact package can be installed and can
exercise Code Mower's operational surfaces in a provider environment. It does
not compare builder quality, calibrate reviewer findings, justify lane
promotion, or measure model cost. Use [Builder Experiments](builder-experiments.md)
and the [Lane Promotion Policy](lane-promotion-policy.md) for those decisions.

## Usage

```bash
code-mower release qualify \
  --release-tag vX.Y.Z \
  --package-spec code-mower==X.Y.Z \
  --output result.json \
  --qualification-context cold_install \
  --execute
```

Omit `--execute` for a non-mutating preview. Preview results use
`execution_state: planned` and `outcome: incomplete`; they are not evidence that
the package qualified. Runs use the current directory by default. Specify
`--repo-path` to qualify a different checkout.

To rehearse an upgrade in one isolated environment, pass
`--qualification-context upgrade --starting-version <installed-version>`.

To qualify an exact TestPyPI candidate before it is announced or marked
current on production PyPI, add `--package-source testpypi`:

```bash
code-mower release qualify \
  --release-tag vX.Y.Z \
  --package-spec code-mower==X.Y.Z \
  --output result.json \
  --qualification-context cold_install \
  --package-source testpypi \
  --execute
```

`--package-source` is a closed vocabulary: `pypi` (the default) or `testpypi`.
It never accepts an arbitrary index URL. Pip does not prioritize
`--index-url` over `--extra-index-url`: a single install command naming both
the canonical TestPyPI simple index and production PyPI cannot prove which
one actually supplied the candidate, since an identical version already on
production PyPI could silently satisfy it instead. `testpypi` therefore runs
a closed two-stage install: it first downloads the exact candidate wheel
with the canonical TestPyPI simple index (`https://test.pypi.org/simple/`)
as the *only* configured index, `--no-deps`, and `--only-binary :all:`,
verifies exactly one wheel came back and that its filename names the
requested package identity and version -- failing closed on zero, multiple,
malformed, non-wheel, or mismatched artifacts -- and only then installs that
verified local wheel file, resolving its dependencies (which are not part of
this release candidate) from production PyPI (`https://pypi.org/simple/`).
Runtime qualification is wheel-only because even a `--no-deps` sdist download
makes pip prepare PEP 517 metadata and fetch the declared `setuptools>=77`
build backend from the only configured index, which TestPyPI does not carry;
the sdist is verified separately by the release runbook
([docs/pypi-release.md](pypi-release.md)), which installs the build backend
from canonical PyPI first and then downloads the sdist from TestPyPI alone
with `--no-binary :all:`, `--no-build-isolation`, and
`--check-build-dependencies`. Both steps run
pip in isolated mode with ambient pip index variables and configuration
disabled, so a workstation's extra indexes cannot widen either source. Omit the flag,
or pass `--package-source pypi` explicitly, for the production-PyPI default,
which applies no index override at all. TestPyPI installs reuse the same
bounded pip-install retry behavior as any other package-index install (see
[Cache Bypass And Propagation Triage](pypi-release.md#cache-bypass-and-propagation-triage)).

## Schema

`code_mower.adoptionResult.v1` includes:

- `schema`: Schema version
- `timestamp_utc`: UTC timestamp
- `release_tag`: Exact tag
- `package_identity`: Normalized (PEP 503) package name the result qualifies
- `normalized_version`: Normalized version
- `qualification_context`: Context (cold_install/upgrade/unknown)
- `starting_version`: Exact preinstalled version for upgrade runs
- `ending_version`: Version after rehearsal
- `provider`, `executor`: Safe identifiers
- `host_class`, `runtime_class`: Environment classification
- `elapsed_seconds`: Total time
- `execution_state`: planned/executed
- `outcome`: incomplete/pass/pass_with_warnings/fail
- `steps`: List with id, status, elapsed_seconds, warning_count, owner_action_count, and
  optional `failure_reason` (see below)

No local paths, secrets, commands, or raw output.
Codex receives an API-compatible subset of the schema (without `if`/`then`/`else` conditionals, with `failure_reason` as a required nullable field) because the OpenAI structured-output endpoint rejects conditional keywords and optional object properties; the full closed local validator remains authoritative and strips `null` values before validating.

### Package Install Failure Classification

When `package_install` fails, the step may include an optional `failure_reason`
field classifying the failure into one of these closed categories:

- **network**: DNS resolution, connection refused/timeout, SSL certificate errors,
  proxy errors, or HTTP 5xx server errors
- **package_index**: HTTP 404, package not found, index propagation delay, or
  malformed index response
- **runtime**: Python version incompatibility, missing system libraries, import
  errors, or dependency conflicts
- **sandbox_permission**: Permission denied, disk full, read-only filesystem, or
  OS-level sandbox restrictions
- **unknown**: Unclassifiable failures

Certificate-validation failures always classify as `network` -- never
`sandbox_permission`, never `package_index`. The certificate indicators are
checked ahead of every other category, so the reason stays `network` even when
the platform reports the failure with permission-shaped wording (macOS
trust-store evaluation inside a strict OS sandbox returns `OSStatus -26276`) or
alongside index wording: trust could not be established for the connection.
`package_index` remains the reason for an index response that is not a
certificate failure (404, missing version, propagation delay, malformed
response). See
[macOS Claude sandbox certificate path](#macos-claude-sandbox-certificate-path).

The reason is derived from error messages and exception types during the install
attempt. It is always one stable identifier from this vocabulary and never
includes raw command output, file paths, authentication details, or secrets.
Remote qualification reports only this bounded reason word as failure evidence: a failed `package_install` must carry exactly one closed `failure_reason`, with `unknown` reserved for a command that was actually attempted and cannot be classified from local diagnostics.

**Operators can infer:**
- Whether a failure was likely environmental (network/sandbox) vs. package-related
  (package_index/runtime)
- Whether a retry after index propagation or environment repair might succeed

**Operators cannot infer:**
- The exact command that failed or its full output
- Specific package versions that conflicted (dependency conflicts return `runtime`,
  not the conflicting versions)
- Local file paths or authentication credentials
- Whether a transient network failure was a timeout, DNS issue, or connection refusal
  (all map to `network`)

Existing adoption results without `failure_reason` remain valid and are treated
as unclassified failures.

## Validation

- Tag must match `v<major>.<minor>.<patch>[-<stage>.<num>]`
- Package must be an exact index spec: `<name>==<version>`, e.g. `code-mower==X.Y.Z`.
  The package identity is derived from that spec and normalized the way a
  package index normalizes it, so `Code_Mower`, `code.mower`, and `code-mower`
  are one identity. Paths, URLs, VCS specs, and inexact requirements are
  rejected: they name no single package a result could be bound to
- `code-mower release qualify` (the built-in runner) additionally accepts only
  the `code-mower` package, because it installs the distribution into a clean
  virtualenv and reads the installed version back through the `code-mower`
  console script. Campaigns are not limited this way -- see below
- Tag and spec versions must match
- Provider/executor must be safe identifiers: `^[a-z][a-z0-9_]{0,31}$`
- Context must be: cold_install, upgrade, or unknown
- Upgrade runs require a normalized `starting_version` lower than the target
- An executed `pass`/`pass_with_warnings` result must report `ending_version`
  exactly equal to `normalized_version`; planned/incomplete results may leave
  it empty
- Executed results are timestamp-bounded: `timestamp_utc` must not predate
  `2020-01-01T00:00:00Z` and must not be more than 300 seconds in the future
  (deterministic clock-skew tolerance). Planned previews are exempt
- Step ids use the built-in taxonomy (`board`, `doctor`, `lanes_status`,
  `overhead`, `package_install`) or an explicit namespaced provider extension
  `<namespace>__<name>` with both halves safe identifiers; arbitrary
  unnamespaced ids are rejected
- All timings are finite and non-negative, and the step `elapsed_seconds`
  values must sum to within 1.0 second of the total. The built-in runner records
  setup and serialization time outside named checks as the metadata-only
  `overhead` step; the tolerance covers only rounding.
- Owner-action counts agree with the outcome: a step with status `pass` must
  report `owner_action_count: 0`, and outcome `pass` requires zero owner
  actions overall
- `failure_reason` is only accepted for a failed `package_install` step. It must
  be one of the closed taxonomy values (network, package_index, runtime,
  sandbox_permission, unknown) and is rejected on steps with any other `id` or
  any `status` other than `fail`

## Release Campaigns

The `code-mower release campaign` command coordinates multi-provider qualification across Claude, Codex, Antigravity, Muse, Cursor Cloud Agent, Devin, and Devin CLI:

```bash
code-mower release campaign \
  --release-tag vX.Y.Z \
  --package-spec code-mower==X.Y.Z \
  --qualification-context cold_install
```

### Required vs Informational Provider Posture

Release campaigns support partitioning selected providers into closed **required** and **informational** postures using the `--required-providers` CLI option.

- **Required providers:** Providers whose qualification is mandatory for campaign success. A required provider failure (`blocked`) or unavailable prerequisite (`unavailable`) blocks the campaign (`blocked required evidence`).
- **Informational providers:** Selected providers outside the `--required-providers` subset provide non-blocking qualification signals. An informational provider failure or unavailable result remains visible evidence across status, watch, Board, and uploads, but does not block campaign completion when required providers pass (`success with informational findings`).
- **Backward compatibility:** When `--required-providers` is omitted, every selected provider is treated as required, exactly as in previous releases.
- **Fixed posture:** An existing campaign's provider posture cannot be modified when resuming or dispatching; posture mismatches and invalid required-provider names are rejected.
- **Option scope:** `--required-providers` is valid for campaign creation (`create` or omitted action) and for mutating resume/dispatch actions (`resume`, `dispatch`) where it verifies stored posture against incoming arguments. It is rejected for read-only actions (`status`, `watch`, `upload`, including legacy `--status`).

Example: Requiring Claude and Codex while running Antigravity, Muse, Cursor Cloud Agent, Devin, and Devin CLI as informational:

```bash
code-mower release campaign \
  --release-tag vX.Y.Z \
  --package-spec code-mower==X.Y.Z \
  --providers claude,codex,antigravity,muse,cursor_cloud_agent,devin,devin_cli \
  --required-providers claude,codex \
  --apply
```

### TestPyPI candidates

Add `--package-source testpypi` to qualify an exact TestPyPI candidate before
it is announced or marked current on production PyPI:

```bash
code-mower release campaign \
  --release-tag vX.Y.Z \
  --package-spec code-mower==X.Y.Z \
  --qualification-context cold_install \
  --package-source testpypi
```

`--package-source` is closed to `pypi` (the default) or `testpypi` -- never an
arbitrary index URL or credential. It is bound into the campaign the same way
`--package-spec` and `--qualification-context` are:

- it is part of every provider's idempotency key, so a dispatch/result pair
  for one source can never satisfy a same-tag campaign from a different
  source;
- local adapters receive it (as `{package_source}`) and construct the same
  source-exclusive two-stage install the qualification command runs: download
  the exact candidate wheel from the canonical TestPyPI simple index
  (`https://test.pypi.org/simple/`) as the only configured index with
  `--no-deps --only-binary :all:` (never a source archive), verify that
  exactly one wheel with the requested package identity and version came
  back, then install that verified local wheel file while resolving its
  dependencies from
  production PyPI (`https://pypi.org/simple/`); the indexes are never
  combined in one command;
- a hosted dispatch comment states the source (and, for `testpypi`, the
  candidate index, the dependency index, and that wheel-only two-stage
  requirement) in
  its machine-readable marker and human-facing instructions, so a remote
  provider never has to guess where to install from; a reply's own declared
  source must match, or it is ignored like any other unbound comment;
- resuming or dispatching an existing campaign with a different
  `--package-source` is rejected as an identity conflict, exactly like a
  conflicting `--qualification-context`.

A campaign created without `--package-source` -- including one stored before
this field existed -- reads back as `pypi`, the default production behavior.
TestPyPI installs reuse the same bounded pip-install retry behavior as any
other package-index install; see
[Cache Bypass And Propagation Triage](pypi-release.md#cache-bypass-and-propagation-triage).

- **Dry-run by default, applied once and for all:** Omit `--apply` for a safe preview. Add `--apply` for live local execution, GitHub comment dispatch, or paid runs. `applied` is a *monotonic* transition: a dry-run campaign becomes applied the first time it is dispatched with `--apply`, and nothing moves it back. A later `resume` or `--status` poll that simply omits `--apply` is not a claim that the dispatches and attempts already made never happened, so it leaves the campaign (and each dispatched provider's `dispatch_mode`) applied -- in stored state, in the rendered text, and on the Board. Previously such a poll relabelled real evidence as a dry-run preview and regressed the aggregate status to "run with --apply to dispatch providers" for providers that had already been dispatched. A poll still never dispatches anything: only `--apply` does that. The aggregate headline of a preview is held to the same standard as the individual providers it summarizes: `queued` / "run with --apply to dispatch providers" is only reported while at least one provider is genuinely dispatchable. When every provider that is not already complete is `unavailable` -- for a missing `--issue`, a missing `--repo-slug`, missing credentials, or an unconfigured adapter alike -- the campaign reports `unavailable` and the actionable "configure prerequisites for unavailable providers: ..." next action instead of pointing at an `--apply` run that could dispatch nothing. A mixed preview stays `queued`, and its detail line still counts the queued and unavailable providers separately.
- **Provider diversity:** Tracks Claude, Codex, Antigravity, Muse, Cursor Cloud Agent, Devin, and Devin CLI. Missing tools, tokens, or adapters -- and a `code-mower.yml` that configures one lane under two spellings -- degrade gracefully to `unavailable` without failing the campaign. Each provider may appear at most once: `--providers` is canonicalized before any participant is built, so naming the same provider twice -- directly, or through two aliases of one lane such as `cursor` and `cursor_cloud_agent` -- is rejected with an explicit error instead of creating two participants that share a single idempotency key and result path (which would let one provider's evidence count twice).
- **Idempotent resume:** Pass `--resume` to re-poll running providers or advance queued participants without duplicating dispatch or re-invoking an adapter that already completed. Once a provider's applied dispatch/adapter has been attempted (even if it failed or its outcome was uncertain), ordinary resume never repeats it automatically -- pass `--retry-provider <provider>` to explicitly retry that one provider. `--retry-provider` is rejected unless the named provider is already part of the campaign.
- **A hosted dispatch is checkpointed as pollable before it is posted:** Posting the dispatch comment is an external side effect that the campaign cannot undo and cannot re-observe, so everything a later resume needs is persisted *first*: the attempt (`attempted_at`), the `running` state, the issue the comment is addressed to (in `dispatch_ref`), the applied dispatch mode, and the matching campaign status and next action. A process killed anywhere around the post therefore leaves a campaign that an ordinary `--resume` polls to a conclusion against the original issue -- accepting the trusted, identity-bound result if the comment did get posted and answered -- and that never reposts on its own. Previously the campaign recorded only `attempted_at` and stayed `queued` until the post returned, which resume neither polled (not running) nor redispatched (already attempted): the provider stalled until an explicit retry posted a second comment for a dispatch that may well have succeeded. The checkpoint never claims the post succeeded -- `dispatched_at` is stamped and `dispatch_ref` is replaced with the returned dispatch metadata only when the post returns successfully; a dispatch that fails in-process records the usual `github_dispatch_failed` unavailable result. If nothing was ever posted, resume simply keeps polling and finds nothing, and dispatching again still requires an explicit `--retry-provider` (which, being explicit, may post a second comment). A retry that cannot dispatch for a prerequisite reason -- no `--issue`, missing credentials -- leaves an outstanding dispatch `running` and pollable rather than demoting it to `unavailable`, since refusing to dispatch reveals nothing about the comment already posted.
- **Never reinitialized:** An existing campaign is never replaced by a fresh queued one. Repeating the same invocation (same `--release-tag` or `--campaign-id`, with or without `--resume`) advances the stored campaign under resume semantics, so a repeated `--apply` never reruns a local adapter, reposts a hosted dispatch, or discards recorded provider state and evidence. The explicit `create` action fails when that campaign already exists, and `resume`/`dispatch` fail when it does not -- neither falls through to creating one. A request that asks for two actions at once is refused rather than resolved to one of them: an action may be spelled with the equivalent legacy flag (`status` with `--status`, `resume`/`dispatch` with `--resume`), but combining an action with a flag naming a *different* action -- `create --resume` above all -- exits non-zero with a bounded conflict message before any campaign lookup, directory creation, lock, state write, adapter run, dispatch, or poll, so the rejected request leaves nothing behind. Previously `create --resume` reached the command body with both intents live and was answered by whichever branch tested its flag first, reporting "no existing campaign to resume" for an explicit `create`. Creation arguments that describe a different campaign (`--package-spec`, `--providers`, `--qualification-context`, `--starting-version`, `--package-source`, or a `--campaign-id`/`--release-tag` pair that disagree) are rejected explicitly rather than silently ignored. `--qualification-context` and `--package-source` are each compared whenever supplied, including an explicit `--qualification-context cold_install` or `--package-source pypi` against a stored campaign with the same value: neither flag has a default value of its own, so an omitted flag (which advances the stored campaign under its own context/source, and creates a `cold_install`/`pypi` campaign when there is none) is distinguishable from an explicitly requested default, and an explicit default is never silently ignored. A campaign created without `--package-source` (or an explicit `pypi`) stays `pypi`; resuming it with `--package-source testpypi` is rejected as an identity conflict, not a resume, exactly like a conflicting `--qualification-context`. A campaign stored before this field existed reads back as `pypi`, its documented default. `--repo-slug` is the one field an existing campaign can still be *completed* with: a campaign created without a repository slug has nowhere to dispatch, so supplying `--repo-slug` on a later `resume`/`dispatch` fills the empty stored value and persists it before any hosted dispatch uses it. A `--repo-slug` that disagrees with a non-empty stored slug is rejected like any other identity change -- an in-flight campaign is never repointed at a different repository.
- **Serialized mutations, lock-free reads:** Every *mutating* `code-mower release campaign` invocation -- create, implicit create/advance, `resume`, `dispatch`, `--record-result`, `--retry-provider`, and the repository-slug fill -- takes an exclusive OS lock on the campaign directory and holds it across the whole sequence: reading stored state, claiming a provider attempt by stamping `attempted_at`, invoking a local adapter or posting a hosted dispatch, and writing the campaign back. Two such commands launched at the same time therefore run one after the other, and the second one reloads *after* the first has finished, so it sees the recorded `attempted_at` and declines the repeat exactly as a sequential resume would -- concurrency can never duplicate a local adapter run or a paid/hosted dispatch. The lock lives in `.code-mower/campaigns/.campaigns.lock`; because it is an OS lock on an open file descriptor, it is released automatically when a command exits, crashes, or is killed, so there is no stale-lock file to clean up and a dead run never blocks the next one. The lock is taken through one shared portable helper (`code_mower.file_locks`) used by the Board event store as well: POSIX `flock` where `fcntl` exists, and a `msvcrt` byte-range lock on Windows, retried on a bounded sleeping schedule rather than a spin. Both backends release on descriptor close, and neither module imports `fcntl` unconditionally any more, so the package imports on Windows. An invalid `--campaign-id` is rejected before the lock is taken, so it creates no directory, no lock file, and no campaign state. Reads are deliberately *not* serialized: `--status` and the Board projection take no lock at all, so they answer against a read-only campaign directory and complete while a long applied run holds the lock. That is safe because status is *strictly* read-only: `--status` (or the `status` action) combined with a mutating intent -- `--retry-provider`, `--record-result`, `--apply`, `--resume`, or a conflicting non-status action -- is rejected with a bounded non-zero error before any lock, mutation, poll, or dispatch. A mutation is never executed under a read-only spelling (which would also run it outside the serialization contract), and never silently dropped while the command reports success, as `--status --retry-provider` previously did. Campaign files are published with a single atomic rename from a per-write temporary file, so a lock-free read never observes a half-written or blended campaign.
- **One-to-one campaign ids:** A campaign id is its storage key: it is used verbatim as the stem of `.code-mower/campaigns/<campaign-id>.json`, with no substitution. `--campaign-id` accepts only lowercase ASCII letters, digits, `.`, `_`, and `-`, starting with a letter or digit, up to 64 characters; anything else is rejected before any lookup or save with a bounded error and no traceback. Lowercase-only keeps ids stable on case-insensitive volumes -- APFS on macOS is case-insensitive by default -- where `Campaign-A` and `campaign-a` would otherwise be one file holding two campaigns' state. The leading letter-or-digit rule excludes `.`, `..`, and every dotfile spelling (including the `.tmp.` write-staging prefix and the directory lock file), and the alphabet excludes path separators, so an id can neither traverse out of the campaign directory nor address internal storage. The generated default, `campaign-<release-tag>`, always satisfies this contract. Previously ids were sanitized to fit a filename, which made `campaign/a` and `campaign_a` collide on one file so naming either could advance and overwrite the other.
- **Bounded status lookups:** `--status` with an explicit `--campaign-id` or `--release-tag` reports that campaign or exits non-zero with a bounded "no campaign found" message -- it never falls back to an unrelated campaign's data. Only an unqualified `--status` (no identifier) reports the most recently updated campaign.
- **Campaign ids resolve by campaign id:** An explicit `--campaign-id` reads only `.code-mower/campaigns/<campaign-id>.json`, and accepts it only when the `campaign_id` stored *inside* it is exactly the id that was asked for. There is no directory scan and no fallback, so naming an id that no campaign is stored under reports "no campaign found" rather than resolving to some other campaign that merely carries that text as its *release tag* -- which status would have reported, and which `resume`/`dispatch` would have advanced and paid for. A file whose name and stored id disagree (hand-edited, copied, or restored from elsewhere) is likewise not treated as that campaign.
- **Release tags resolve by release tag:** A campaign id is a storage key; a release tag is not. Whenever `--release-tag` alone identifies the campaign -- for `status`, `resume`, `dispatch`, or an implicit advance -- the lookup matches only campaigns whose stored `release_tag` field is exactly that tag, and ignores filenames entirely. A tag that also happens to be a well-formed campaign id (`vX.Y.Z` is one) therefore cannot select a campaign someone stored under that text as a custom `--campaign-id` for a *different* release. If more than one campaign carries the tag (possible only via custom ids), the request is rejected as ambiguous with a bounded error naming at most a few ids and asking for `--campaign-id`, rather than resolved to whichever file the directory happened to list first. Supplying both `--campaign-id` and `--release-tag` still requires both fields to match. Because creation resolves by tag, the id a new campaign would be created under is checked against the campaign directory first: an id already occupied by a stored file is refused instead of overwritten.
- **Local resilience:** Campaign files stay in `.code-mower/campaigns/` of the checkout that wrote them, or in an explicit `--campaigns-dir`. Writes never copy, merge, or rewrite another checkout's campaign files merely to discover them. A metadata-only user-level index under `$CODE_MOWER_STATE_DIR/campaign-discovery` (default `~/.cache/code-mower/campaign-discovery`) records repository identity, campaign ids, timestamps, and the directory needed to reopen storage. `status`, `watch`, `upload`, and Board then resolve the same campaign set from another worktree or clone of that repository without an explicit path. `--campaigns-dir` remains authoritative for that invocation. If more than one campaign matches a tag or the same campaign id is stored in more than one directory, the command fails closed and names only safe campaign ids -- never local paths. A missing or malformed index is ignored and the current checkout's repo-local files remain readable. Status against a read-only campaign directory still writes nothing to campaign files. The index is not uploaded.
- **Board visibility:** Active campaigns surface directly on Code Mower Board with release, provider, environment, elapsed time, state, and actionable next steps. In-flight local CLI adapters checkpointed with attempted_at while still persisted queued render as running on Board only while plausibly live within their effective adapter timeout; once that bounded window is exceeded without completion evidence, Board projects an actionable queued state with retry guidance rather than running indefinitely.
- **Adoption doctor:** Run `code-mower doctor --adoption` to validate release campaign readiness across configured providers, adapters, credentials, authentication, writable storage, and Board visibility before dispatching.
- **Bound to this campaign's package:** A campaign is created from an exact package-index spec, and every result it accepts -- a local drop-in file, an adapter's own output, a trusted GitHub comment, or `--record-result` -- must report the normalized package identity derived from *that spec*. A result for a different distribution is refused through the same bounded `adapter_result_invalid` path as any other schema failure, and never enters campaign state. Because the expected identity comes from the campaign's own spec rather than a hard-coded package name, a campaign for a package other than Code Mower is neither refused at creation nor satisfiable by a Code Mower result.
- **Never fabricated:** A provider can only reach `complete` when its own adapter command actually ran (argv only, never a shell) and produced a result file that passes closed-schema validation and matches the campaign's provider, release tag, package identity, and (for GitHub comment results) idempotency key. The idempotency key itself is derived from the campaign id, provider, release tag, qualification context, and starting version, so an upgrade campaign from one starting version can never be satisfied by a same-tag dispatch from a different starting version. For GitHub comment results, the embedded adoption result's own `qualification_context` and `starting_version` are also checked directly against the campaign's expected values -- this holds even if a wrapper's idempotency key were copied or generated incorrectly. Code Mower never runs its own local qualification and relabels the result as another provider's.

### Provider Adapter Setup (one-time, per provider)

Local CLI providers (`local_cli` driver) only run automatically if a `campaign_adapter_argv` is configured for that provider's lane. Four lanes ship a maintained adapter (`src/code_mower/campaign_adapters.py`, invoked as `{python} -m code_mower.campaign_adapters ...` with `shell=False`); every other local CLI lane (e.g. aider) ships none and stays `unavailable`/manual rather than faking a result.

| Lane | Adapter provider | Verified CLI surface |
|---|---|---|
| `codex` | `codex` | `codex exec` with stdin (`-`), `--ephemeral`, `--approve-for-me`, a Code Mower-owned root-deny/workspace-write profile, an explicit keyring (default) or file credential store, `--skip-git-repo-check`, `--json`, `--output-schema`, `--output-last-message`, `-C` (codex-cli 0.147.0) |
| `claude_audit` | `claude` | `claude --print` with stdin, `--output-format json`, strict OS sandbox and PyPI allowlist, `--json-schema` (Claude Code 2.1.258) |
| `antigravity_cli` | `antigravity` | `agy --print` with a prompt file, `--sandbox`, noninteractive permission approval, `--new-project`, `--add-dir`, `--print-timeout` |
| `muse_cli` | `muse` | `muse exec` with `--json`, `--prompt-file`, `--workspace` (Muse Code 1.0.3) |

Newer CLIs keep working while the flags exist; a removed flag fails closed. Prompts travel on stdin or a prompt file, never through a shell. Provider children receive an allowlisted environment with home/config locations for their stored login, but no ambient GitHub, Code Mower cloud, or provider API keys; Muse's explicit API key travels on stdin only. Provider stdout/stderr are parsed transiently and never persisted: only a closed, validated `code_mower.adoptionResult.v1` document is written to `{output}`. Codex gets outbound network access inside its ephemeral workspace-write sandbox for package downloads; its CLI does not provide a domain allowlist here. Claude requires its OS sandbox, disables the unsandboxed escape hatch, denies Bash access to the operator's home directory, and allows package-download network access only to PyPI. Antigravity runs with its CLI sandbox retained, `--new-project` passed on every campaign run for project boundary isolation (strictly excluding continue or resume semantics: `--continue`, `-c`, `--conversation`, `--resume`, `-i`, `--prompt-interactive`), and noninteractive permission prompts auto-approved inside that sandbox; this is required because headless `agy --print` cannot answer command prompts. Before writing prompt input or invoking provider work, the adapter checks installed `agy` CLI capability via `--help` for `--new-project` support and fails closed if unsupported. Antigravity/Muse refuse without their ambient-home opt-in (`ANTIGRAVITY_CLI_USE_AMBIENT_HOME` / `MUSE_CLI_USE_AMBIENT_HOME`) or a provider key, mirroring the audit wrappers. On macOS only, a Claude campaign run additionally pins pip to its TLS-verifying legacy certificate path -- see [macOS Claude sandbox certificate path](#macos-claude-sandbox-certificate-path).

Timeout model: each maintained lane sets `campaign_adapter_timeout_seconds: 900`. The campaign passes the outer timeout minus `ADAPTER_INNER_TIMEOUT_MARGIN_SECONDS` (30s) as the adapter's `{adapter_timeout}`, so the adapter's own provider budget always fires first. `{python}` resolves to the running interpreter (launching the adapter); `{target_python}` to the deterministically resolved Python 3.12+ runtime binary passed to `--python-bin`; `{command}` to the installed provider CLI (the campaign refuses to run when it is missing).

**Adopters: override or disable per-repo in `code-mower.yml`.** `campaign_adapter_argv` replaces the maintained template wholesale (same placeholders plus `{python}`, `{target_python}`, and `{adapter_timeout}`); `campaign_adapter_enabled: false` disables the lane's adapter so the provider degrades to `unavailable`/manual. Only `campaign_adapter_argv`, `campaign_adapter_timeout_seconds`, and `campaign_adapter_enabled` are read here.

**Adopters: configure this per-repo in `code-mower.yml` at the repository root.** This is the recommended setup and does not require editing installed Python:

```yaml
lanes:
  muse_cli:                      # canonical lane_id, or a provider alias (e.g. "muse")
    provider_config:
      campaign_adapter_argv:
        - "{command}"
        - qualify
        - --release-tag
        - "{release_tag}"
        - --package-spec
        - "{package_spec}"
        - --output
        - "{output}"
      campaign_adapter_timeout_seconds: 60
```

`campaign_adapter_timeout_seconds` must be a positive integer number of seconds, written as one: a fractional value such as `1.9` is rejected with the bounded `adapter_configuration_invalid` error rather than truncated to a shorter budget than was configured, as are `0`, negatives, non-finite numbers, and booleans. Omitting it uses the built-in default.

Supported placeholders: `{command}` (resolved binary), `{release_tag}`, `{package_spec}`, `{qualification_context}`, `{starting_version}`, `{package_source}`, `{output}`, `{repo_path}`, `{python}` (running interpreter), `{target_python}` (resolved Python 3.12+ binary), `{target_runtime}`, `{adapter_timeout}`. The maintained adapters pass `{package_source}` straight through to `code_mower.campaign_adapters`, which tells the provider CLI which closed index to install the candidate from (see [TestPyPI candidates](#testpypi-candidates) below); the adoption-result schema itself carries no separate source field, since it does not change which package or version a result is bound to. The adapter command must write a `code_mower.adoptionResult.v1` JSON document to the `{output}` path whose `provider` and `executor` both match the invoked provider, and whose `release_tag`, `qualification_context`, and `starting_version` fields all match the campaign's -- a cold-install result cannot complete an upgrade campaign, and an upgrade result must match the campaign's exact starting version. Anything else (extra fields, mismatched identity, no file, non-zero exit, or a timeout) leaves the provider `unavailable`/`blocked` with a bounded error code -- never a fabricated pass. A local drop-in result file and `--record-result` are bound the same way. Install the provider's CLI binary on PATH and verify local authentication.

Codex campaign runs use an isolated `CODEX_HOME` at `~/.config/code-mower/provider-homes/codex` (override with `CODE_MOWER_CODEX_CAMPAIGN_HOME`). Code Mower creates its non-secret restricted config automatically. The default keyring mode refuses a readable `auth.json`; explicit file mode requires that path to be a private regular file and refuses links or other file types. On a desktop-keyring host, authenticate the default home once with `CODEX_HOME="$HOME/.config/code-mower/provider-homes/codex" codex login --device-auth -c 'cli_auth_credentials_store="keyring"' --enable secret_auth_storage`; the explicit login flags make Codex store that home-specific credential in the OS keyring even before Code Mower has created the config file. The adapter preserves the real OS `HOME` only so the platform keyring can locate the user's login keychain; Codex configuration and state remain isolated under `CODEX_HOME`, ambient token variables are removed, and the root-deny policy lets the agent write only its disposable workspace. Network remains available for package installation. A previous result file is removed before every adapter attempt, and a failed run never leaves stale evidence for a caller to accept. Headless hosts can select the file-backed source below.

#### Headless Linux campaign authentication

The keyring-backed home above needs an OS keyring, which a headless Linux host
with no desktop session does not have: ordinary `codex`/`claude` logins keep
working there while the isolated campaign lane stays unavailable. Set
`CODE_MOWER_CODEX_CAMPAIGN_AUTH_MODE` to select which supported isolated
credential source that home uses:

| Value | Credential source | When to use it |
| --- | --- | --- |
| unset or `keyring` (default) | OS keyring, via `cli_auth_credentials_store = "keyring"` | Any host with a desktop session keyring. Unchanged from previous releases. |
| `file` | `$CODEX_HOME/auth.json`, via `cli_auth_credentials_store = "file"` | Headless Linux, where no keyring exists. |

Nothing else is accepted. The maintained Codex CLI also defines `auto` and
`ephemeral`; Code Mower refuses both, because `auto` silently falls back
between two credential sources and `ephemeral` cannot outlive the login step.
Any unrecognized value fails closed: the adapter refuses to run and doctor
reports `campaign_auth_unsupported_mode` as an owner action, so an unsupported
mode can never become a readiness pass.

To set up file mode on a headless host:

1. `export CODE_MOWER_CODEX_CAMPAIGN_AUTH_MODE=file` for every shell that runs
   Code Mower campaigns or doctor, and export it in the service/runner
   environment too. Doctor and the adapter must see the same value.
2. Prepare the isolated campaign home directory:
   `mkdir -p "$HOME/.config/code-mower/provider-homes/codex" && chmod 700 "$HOME/.config/code-mower/provider-homes/codex"`,
   and pass `-c 'cli_auth_credentials_store="file"'` during login in step 3
   so the credential is written to `$CODEX_HOME/auth.json` even on a home
   carried over from keyring mode. (Historically, prior to `v4.1.0`,
   `code-mower doctor --adoption --campaign` — retired in `v4.1.0`, failing
   closed with `doctor.campaign.retired` — wrote that restricted configuration
   for the selected mode first and reported the credential source as `missing`
   until step 3.)
3. Authenticate that home once, with the credential on **stdin**:

   ```bash
   export CODEX_HOME="$HOME/.config/code-mower/provider-homes/codex"
   printf '%s\n' "$OPENAI_API_KEY" | codex login --with-api-key -c 'cli_auth_credentials_store="file"'
   ```

   Or use the device-code flow, which needs a browser on some other machine
   but none on this host:

   ```bash
   CODEX_HOME="$HOME/.config/code-mower/provider-homes/codex" \
     codex login --device-auth -c 'cli_auth_credentials_store="file"'
   ```

4. Verify the isolated home is authenticated with
   `CODEX_HOME="$HOME/.config/code-mower/provider-homes/codex" codex login status -c 'cli_auth_credentials_store="file"'`
   and run `code-mower release campaign` directly (note: legacy
   `code-mower doctor --adoption --campaign` was retired in `v4.1.0` and fails
   closed with `doctor.campaign.retired`).

What file mode does and does not change:

- **The credential boundary is the same one keyring mode had.** The isolated
  home stays `0700`, Code Mower forces the credential file to `0600` and
  refuses a symlink or any non-regular file in its place, and the restricted
  provider configuration is byte-for-byte the same: `default_permissions =
  "campaign"`, `":root" = "deny"`, `":minimal" = "read"`, and write access only
  to the disposable workspace. The campaign home is never inside that
  workspace, and the credential is never copied into it.
- **There is no silent fallback.** File mode is entered only by that explicit
  variable. Ambient `OPENAI_API_KEY`/`CODEX_API_KEY`, ambient homes, and
  GitHub or cloud tokens are still stripped from the adapter's child
  environment in both modes, and `codex login status` deliberately ignores the
  ambient API-key environment, so a readiness pass always reflects the isolated
  home's own stored credential.
- **No secret travels through argv.** `codex login --with-api-key` reads the
  key from stdin. Code Mower never reads, copies, or logs the credential: the
  only thing it derives from it is the bounded word `present`, `missing`, or
  `unusable`, which is all that reaches doctor JSON, reports, or generated
  setup.
- **The keyring session variables are dropped.** `DBUS_SESSION_BUS_ADDRESS`
  and `XDG_RUNTIME_DIR` reach the child only in keyring mode, since file mode
  never consults a Secret Service.
- **Keyring mode is untouched.** An adopter who never sets the variable keeps
  the released behaviour exactly, including the refusal to run against a home
  that contains a readable `auth.json`.

Remaining operator actions on a headless host: install the Codex CLI, run the
login in step 3 whenever the credential is first created, rotated, or revoked,
and keep the exported variable in the campaign environment. Normal CLI login,
transport installation, and campaign readiness stay separate concerns --
ordinary adoption with no campaign intent still reports a non-blocking
`not_requested` skip and asks the owner for nothing.

An explicit `--retry-provider` never accepts a pre-existing result file for that provider -- the stale file is removed before the new attempt runs, so a retry can only be satisfied by fresh evidence. A retry advances only the retried provider: every other participant keeps its recorded state, evidence, and attempt, dispatch, and completion timestamps (aggregate campaign fields still recompute), and newly arrived evidence for them waits for the next ordinary resume. The superseded attempt leaves one bounded metadata-only summary per retry (`attempt_history`, most recent 5: timestamps, state, outcome, error code, elapsed time, and -- when the superseded result was discovered on a linked surface -- its `result_source` -- never results, output, paths, or secrets). Retained entries are rebuilt from those allowed fields on every retry, so a malformed or hand-edited stored history is sanitized (unknown/nested fields dropped, malformed entries discarded, an unusable `result_source` dropped) rather than copied verbatim.

### macOS Claude sandbox certificate path

Claude Code 2.1.258 on macOS cannot complete pip's default certificate verification inside the maintained strict sandbox: pip 24.2+ verifies through the platform trust store, that path calls Security.framework, and the sandbox denies the call with `OSStatus -26276` even though `pypi.org` and `files.pythonhosted.org` are allowlisted. The same install succeeds outside the sandbox and on every other campaign adapter, so this is the upstream Claude Code macOS sandbox certificate-validation defect rather than a Code Mower index, network, or packaging problem.

Every pip command in a **macOS Claude** qualification prompt therefore runs as `env -u PIP_INDEX_URL -u PIP_EXTRA_INDEX_URL PIP_CONFIG_FILE=/dev/null .venv/bin/python -m pip --isolated --use-deprecated=legacy-certs ...`. What that does and does not change:

The provider stays in the disposable workspace Code Mower already created; it
must not create or change into another system temporary directory outside the
sandbox's allowed workspace.

- **TLS verification stays on.** `--use-deprecated=legacy-certs` only moves pip back to its bundled certifi trust store, which needs no Security.framework call. No `--trusted-host`, no `--cert` bypass, no disabled verification, and no unsandboxed command is introduced.
- **The sandbox posture is unchanged.** The Claude campaign run keeps `sandbox.enabled`, `failIfUnavailable`, the disabled unsandboxed escape hatch (`allowUnsandboxedCommands: false`), the home read/write denials, and the closed package-index domain allowlist for the requested `--package-source`.
- **The disposable pip process inherits no ambient pip configuration.** The `env -u`/`PIP_CONFIG_FILE=/dev/null` prefix plus pip's own `--isolated` mode mean the certificate path (and the index) is chosen by the adapter, not by whatever pip configuration the host happens to carry. Provider child environments still exclude ambient GitHub, cloud, provider-token, and pip settings.
- **The scope is exactly macOS plus Claude.** Linux Claude runs, and Codex/Antigravity/Muse/Devin CLI on any platform, keep pip's default certificate path and their existing command text (`code_mower.campaign_adapters.claude_macos_certificate_path_required`).
- **Old pip builds degrade cleanly.** pip added `legacy-certs` in 24.2, the same release that made the platform trust store the default; a pip that rejects the option predates the defect, and the prompt instructs the agent to rerun the identical command without the flag and change nothing else.
- **A remaining certificate failure is a network failure.** Both the prompt and `classify_package_install_failure` classify blocked trust-store evaluation as `network` -- never `sandbox_permission` (the permission-shaped wording macOS returns describes a trust evaluation, not a filesystem denial) and never `package_index` (nothing was served over a connection that was never trusted). A separate index response that is not a certificate failure, such as a 404 or a missing version, still classifies as `package_index`.

Release-qualification note: a macOS Claude cold install of an exact PyPI release is expected to pass inside the maintained restricted sandbox. If it fails certificate verification again, treat it as a provider-sandbox regression: the campaign result reports `package_install` `fail` with `failure_reason: network`, and the evidence stays metadata-only as with any other failure.

### Campaign Authentication & Runtime Readiness

An installed CLI and a valid argv contract do not prove the isolated home the adapter runs under is authenticated: without this check, a campaign is dispatched and only then fails with a generic adapter error, after paid work has started.

- **Codex isolated auth probe**: Where Codex exposes `codex login status` (20s budget), doctor probes the isolated home. Authenticated passes; confirmed logged-out produces an actionable warning and removes Codex from `ready_providers`. Timeouts or probe errors degrade safely to a skip.
- **Codex isolated credential source**: Doctor resolves `CODE_MOWER_CODEX_CAMPAIGN_AUTH_MODE` through the same helper the adapter uses, so both apply one readiness rule (see [Headless Linux campaign authentication](#headless-linux-campaign-authentication)). An unsupported value, or a `file`-mode home whose credential is missing or is not a private regular file, is an actionable warning that removes Codex from `ready_providers` -- never a skip that would leave it ready. A missing credential still prepares the isolated home for the selected mode before that warning is reported (`campaign_auth_home_prepared`), because the documented login runs against the configuration doctor writes; an unsupported value prepares nothing, and a home whose credential is not a private regular file is refused rather than rewritten. On a headless Linux host in keyring mode, the remediation now names `CODE_MOWER_CODEX_CAMPAIGN_AUTH_MODE=file` alongside the existing desktop-keyring, `--hosted-builders`/`--orchestrator-only`, and probe-off options. Detail carries only the bounded `campaign_auth_mode` and `campaign_auth_source` words: no path, no account, no credential.
- **Antigravity & Muse ambient-home opt-ins**: Antigravity and Muse require trusted ambient-home opt-ins (`ANTIGRAVITY_CLI_USE_AMBIENT_HOME=1`, `MUSE_CLI_USE_AMBIENT_HOME=1` or `META_API_KEY`/`META_API_KEY_FILE`). Doctor models these requirements directly: missing opt-ins produce an actionable warning and prevent the provider from being reported `campaign-ready`.
- **Antigravity campaign isolation & --new-project capability**: Every maintained Antigravity campaign invocation includes `--new-project` and excludes continue/resume flags (`--continue`, `-c`, `--conversation`, `--resume`, `-i`, `--prompt-interactive`) to guarantee session isolation inside a fresh project boundary. Both the adapter and doctor campaign readiness call the same bounded capability check (`agy --help`) before writing prompts, invoking provider work, or declaring Antigravity ready. When `--new-project` is unsupported, doctor excludes Antigravity from `ready_providers` with bounded actionable metadata and remediation instructing to upgrade to a version whose `--help` exposes `--new-project` (without claiming an unverified minimum version). Probe output, prompts, paths, and secrets are strictly excluded from evidence.
- **Structured-result capability**: Doctor distinguishes executable/auth readiness from structured-result capability using a bounded offline fixture (zero token spend, zero network). `doctor.campaign.readiness` detail breaks down `command`, `auth`, and `structured_result` per provider without leaking paths or command output.
- **Deterministic Python 3.12+ runtime resolution**: Before invoking local provider adapters, the campaign runner resolves a supported Python 3.12+ executable and passes exact `--python-bin` and `--target-runtime` arguments. An explicit `CODE_MOWER_PYTHON` remains authoritative. Automatic selection prefers versioned PATH runtimes outside the user home before falling back to Code Mower's running interpreter or another home-contained runtime; this lets a pipx- or uv-installed CLI use a Homebrew/system Python that remains readable inside Claude's strict macOS sandbox while preserving hosted environments that have no system runtime. Providers must not pick ambient `python3`. If no supported runtime exists, the dispatch fails closed with `python_runtime_unavailable` and actionable remediation. Result validators enforce `runtime_class >= python_3.12`.

Probe stdout/stderr is never persisted: only bounded status tokens, registered error codes, and non-content output shape reach doctor JSON, so account names, tokens, credential contents, and local paths cannot leak. `hosted-builders` and `orchestrator-only` postures already skip local adapter checks, so no probe runs there. Set `CODE_MOWER_CAMPAIGN_AUTH_PROBE=0` to leave every local adapter capability-only for a doctor run.

**Campaign intent rule (historical pre-v4.1.0):** Prior to `v4.1.0` (when
`code-mower doctor --campaign` / `doctor --adoption --campaign` were retired and
now fail closed with `doctor.campaign.retired`), release-campaign authentication
was part of adoption doctor only when the run had campaign intent, decided by
one provider-neutral rule reported as `doctor.campaign.intent`: the operator
asked explicitly (legacy `code-mower doctor --campaign`, which implied
`--adoption`), `code-mower.yml` configured a campaign adapter for at least one
lane, or `.code-mower/campaigns` held a campaign whose status was not
`complete`. Ordinary reviewer/orchestrator adoption of a repository with none of
those reported every local provider's `doctor.campaign.auth` as a non-blocking
`not_requested` skip, ran no login probe, and raised no owner action for an
unused release capability. When intent was present, every selected campaign
provider was checked with the authenticated/unauthenticated/unknown/skipped
semantics above; Claude and Codex shared those semantics.

**Headless Linux.** Codex defaults to the keyring-backed isolated campaign
home declared by `campaign_auth_keyring_required`, but v1.5.0 also supports the
explicit file-backed source described in
[Headless Linux campaign authentication](#headless-linux-campaign-authentication).
When a Codex probe confirms logged out on a Linux host with no desktop session
(`DISPLAY`/`WAYLAND_DISPLAY` absent) while keyring mode is selected, doctor says
so and recommends selecting `CODE_MOWER_CODEX_CAMPAIGN_AUTH_MODE=file` or using
one of the other supported routes: dispatch from a host with a desktop-session
keyring, run doctor with `--hosted-builders` or `--orchestrator-only`, or set
`CODE_MOWER_CAMPAIGN_AUTH_PROBE=0` to leave the lane capability-only. Doctor
reports the missing desktop session as a fact and never guesses whether a
headless keyring daemon happens to exist; an authenticated probe still passes
on any host. Claude's local adapter carries no Codex credential-store
requirement.

This overlays only `campaign_adapter_argv` and `campaign_adapter_timeout_seconds` onto the matching lane's built-in `provider_config`; every other key in `code-mower.yml` is ignored for this purpose, so it cannot widen the general config contract. A missing `code-mower.yml`, a missing `lanes` key, or a lane with no matching entry is treated as no override. Configure each lane under **exactly one** spelling: `muse` and `muse_cli` (or `claude` and `claude_code`) name one lane with one adapter command, so a config that declares more than one of them is *ambiguous*, not merely redundant -- the entries may carry two different `campaign_adapter_argv` values and there is no correct choice between two adapter commands. That is rejected with the bounded `adapter_configuration_invalid` error code and a detail naming the conflicting spellings (drawn only from the built-in alias table, so the message never echoes config text), rather than silently running whichever spelling happened to be looked up first. An existing repo config that fails to load, or is structurally malformed (a non-mapping `lanes`, lane, or `provider_config` entry), degrades to the safe `adapter_configuration_invalid` error code and an actionable status message, never a crash or a leaked template/traceback. `campaign_adapter_argv` must be a YAML list of non-empty scalar tokens (no shell strings; the adapter still runs with `shell=False`).

Code Mower maintainers shipping a built-in adapter for a provider instead add `campaign_adapter_argv` (and optionally `campaign_adapter_timeout_seconds`) directly to the provider's `provider_config` in `src/code_mower/provider_registry.py`, using the same placeholders and contract described above. Most adopters do not need to touch this file.

Hosted / SaaS providers (`hosted_bridge`/`saas_event` driver: Devin, Cursor Cloud Agent) use provider-specific remote transports instead of a local adapter. Every hosted dispatch follows a closed five-check profile: auth, exact repository installation/scope, trigger, trusted result return, and a bounded response wait. Doctor reports each check independently, and a dry-run with an unverified transport or result-return path reports the provider `unavailable` with exact remediation instead of previewing it queued. Only an explicit `--apply` dispatches; silence past the deadline becomes `hosted_response_timeout` evidence, and only an explicit `--retry-provider` may dispatch again. Paid work is never retried automatically.

- Cursor Cloud Agent uses a GitHub issue comment. Configure `CURSOR_CLOUD_AGENT_AUDIT_LABEL_TOKEN` (or `GITHUB_TOKEN`), supply `--issue <number>` and `--repo-slug <OWNER/REPO>`, and acknowledge its verified App transport as described below. Without both identifiers, no comment is posted. Dry-run judges the same prerequisite as `--apply`. Add `--release-pr <number>` to link the release pull request as a second allowed result surface (see below); dispatch and trigger comments still go only to the campaign issue.
- Hosted Devin uses the Sessions API v3. Configure `DEVIN_API_KEY`, `DEVIN_ORG_ID`, and `CODE_MOWER_DEVIN_REPOSITORIES`; supply `--repo-slug <OWNER/REPO>`. An issue number is optional audit evidence and never triggers the session. See Devin Setup below.

For issue-comment transports such as Cursor Cloud Agent:

- **Credentials and issue binding:** an issue-comment transport dispatches by invoking `gh` itself, so when none of the lane's token variables (`CURSOR_CLOUD_AGENT_AUDIT_LABEL_TOKEN`, `GITHUB_TOKEN`) is exported, Code Mower falls back to a bounded, read-only `gh auth token` probe and treats an already authenticated CLI as valid credentials; the probe reports only success or failure, and the token itself is never printed, logged, returned, or persisted. Exported token variables keep strict precedence and skip the probe entirely, and the fallback is limited to these GitHub-comment transports -- Devin's API credential resolution is unchanged. The `--issue <number>` you create or first complete a campaign with is *bound* to that campaign, so dispatch, resume, watch, retry, and result discovery all reuse it without the flag; a later `--issue` naming a different issue is rejected before any comment is posted or campaign state is written, and a campaign stored before issue binding existed simply carries none and is completed once by the next `--issue`.
- The dispatch comment states exactly what will be accepted and includes a shell-quoted `code-mower release qualify` command carrying the campaign's exact release tag, package spec/source, qualification context, provider/executor, repository, and starting version when applicable. The provider embeds the complete generated adoption-result object unchanged in its bound reply rather than recreating that schema by hand. For an upgrade campaign the comment also carries the exact `starting_version` in the machine-readable `code_mower.releaseCampaignDispatch.v1` marker, so a remote runner never has to guess which starting version to qualify from. Cold-install (and `unknown`) campaigns have no starting version and omit the field. An upgrade campaign whose stored `starting_version` is missing is never dispatched at all: the provider stays `unavailable` with the bounded `campaign_identity_incomplete` error code and no comment is posted.
- The provider's reply comment must embed a `CODE_MOWER_ADOPTION_RESULT` marker as a single-line HTML comment on a line of its own (`<!-- CODE_MOWER_ADOPTION_RESULT: {...} -->`), wrapping schema `code_mower.releaseCampaignResult.v1` with `campaign_id`, `provider`, `release_tag`, and `idempotency_key` matching the original dispatch, plus a validated `adoption_result`. A bare or unbound result is ignored so a stale or unrelated comment can never be replayed as evidence. The embedded `adoption_result`'s own `qualification_context` and `starting_version` must also match the campaign's exactly, independent of the wrapper's idempotency key -- a cold-install result cannot complete an upgrade campaign, and an upgrade result from one starting version cannot complete a same-tag upgrade campaign from a different starting version. The marker line is matched end to end and its JSON is captured through the object's own final brace, so a literal `-->` inside a permitted string value cannot truncate an otherwise valid trusted result; a marker whose JSON is genuinely malformed is still ignored (fail-closed), never guessed at.
- These identity fields are visible in the public dispatch comment, so binding alone does not prove authorship -- anyone could reply with a matching marker. A result marker is only ever accepted from a GitHub comment author present in the lane's `provider_config.bot_authors` list, the campaign's provider-scoped `--trusted-result-author` additions, or the comma-separated login list in the environment variable named by `provider_config.bot_authors_env`. A lane with no trusted authors configured trusts nobody; an untrusted or spoofed author's comment is ignored and the provider keeps running. Trusting an author never relaxes exact result-marker or embedded adoption-result validation.
- A hosted provider may answer on the campaign issue **or** on the release pull request the campaign links with `--release-pr <number>`. Those two explicitly linked surfaces are the only places a result is ever looked for: discovery never searches other repository issues or pull requests, never follows a link found inside a comment, and always reads both surfaces in the campaign's own `--repo-slug` repository. A result found on the linked release PR is held to the identical trusted-author, marker schema, campaign id, provider, release tag, idempotency key, package identity, package source, qualification context, and exact starting-version checks as one found on the campaign issue -- being posted on the release PR grants it nothing.
- The campaign issue takes precedence, and a provider that posts the same result on both surfaces is deduplicated: identical evidence completes the provider once and records no superseded attempt. The provider entry keeps a metadata-only `result_source` (`surface`, `number`, and the counts of additional surfaces carrying identical or differing evidence). No issue body, pull request body, or comment text is ever stored. `result_source` always describes the attempt whose result the entry currently holds: when a later attempt supersedes that result, the earlier source is archived with it in `attempt_history` rather than left behind, so issue-versus-pull-request provenance stays auditable across a retry, a redispatch, or a `--record-result` recovery.
- Surface failures stay non-fatal and diagnosable. An unreadable surface is recorded as the retryable `github_poll_unavailable` error (which `watch` reports as `remote_unavailable`), never as a rejected result; a valid result visible on the other surface is still accepted even while one surface is unreachable. Unrelated comments on either surface are ignored, and a trusted-but-mismatched marker still reports `hosted_result_rejected` with its bounded field-level reason.

#### Cursor Cloud Agent Setup

Cursor Cloud Agent is a hosted async builder using the `hosted_bridge` driver.

**Prerequisites:**
- GitHub App authorization for Cursor in your repository
- `CURSOR_CLOUD_AGENT_AUDIT_LABEL_TOKEN` (or `GITHUB_TOKEN` as fallback) for applying audit labels
- `GITHUB_TOKEN` for posting dispatch comments
- After verifying that the installed App answers campaign issue comments, set
  `CODE_MOWER_CURSOR_CLOUD_AGENT_CAMPAIGN_TRANSPORT_READY=1`. Without it, doctor
  and the campaign dry-run report the transport as unverified (`unavailable`
  with the exact remediation) before any dispatch; an explicit `--apply` may
  still dispatch it under the response deadline below. Token presence alone
  proves comment permission, not that the App supports this transport.

**Trusted authors (default):**
- `cursor[bot]`
- `cursor`

**Environment override:**
Set `CURSOR_CLOUD_AGENT_BOT_AUTHORS` to a comma-separated list of additional trusted GitHub logins. This extends (does not replace) the default trusted authors, allowing self-hosted or alternative Cursor integrations to be trusted.

**Durable campaign author trust:**
Cursor Cloud Agent may post its result under the installing user's GitHub
identity. After verifying that identity, record it explicitly when creating the
campaign. Replace `verified-installer` below with that exact GitHub login and
`OWNER/REPO` with the campaign repository:

```bash
code-mower release campaign create \
  --campaign-id cursor-v1.1.0-qualification \
  --release-tag v1.1.0 \
  --providers cursor_cloud_agent \
  --repo-slug OWNER/REPO \
  --trusted-result-author cursor_cloud_agent=verified-installer

# After inspecting the preview and meeting the prerequisites above:
code-mower release campaign dispatch \
  --campaign-id cursor-v1.1.0-qualification --issue 123 --apply
code-mower release campaign watch --campaign-id cursor-v1.1.0-qualification
```

Use the actual campaign issue number in place of `123`. No author environment
variable is needed on dispatch, resume, or watch: the additions are persisted
in the local campaign file and reused for hosted dispatch checks and result
discovery on both allowed surfaces. Each login is trusted only for its named
provider. Repeat `--trusted-result-author PROVIDER=LOGIN` to add more authors.

Provider names must resolve to a selected campaign provider. Aliases such as
`cursor`, case, surrounding spaces, and provider hyphen/underscore spellings
normalize to the canonical key. Logins use 1–39 ASCII letters/digits with
single internal hyphens and an optional literal `[bot]` suffix; case is
normalized, but `example` and `example[bot]` remain separate identities.
URLs, `@` prefixes, wildcards, control characters, and comma-separated entries
are rejected. There are at most 128 entries and 32 distinct logins per provider;
duplicate normalized entries count as one stored author.

The explicit additions are immutable campaign identity, including an empty
list. On resume or dispatch, omit the option or repeat the **entire** stored
list (order and duplicates do not matter). A different list is rejected before
polling, recording results, linking a PR, or dispatching. Create a new campaign
id to change trust; legacy campaigns without the field have no stored additions.
Built-in authors and the existing environment-variable additions still work;
environment additions remain invocation-scoped and are not saved automatically.
Trusted login values remain in local state: command JSON reports only their
aggregate count, and Board, dispatch comments, and campaign uploads omit them.

**Trigger comments (real builder contract):**
- `@cursor`

The `@cursor` mention is the dispatch-lanes builder trigger (see
`docs/lanes/cursor.md`). Never use BugBot/reviewer trigger text (`bugbot run`,
`@cursor review`) for release qualification.

**Role and capability:**
- `role: builder`
- `capability: work_order_execution`
- Can execute work orders and package-install campaigns

**Response timeout:**
- 3600 seconds (1 hour)

**Campaign dispatch:**
The campaign posts a GitHub issue comment with schema `code_mower.releaseCampaignDispatch.v1` containing:
- `campaign_id`
- `provider`: `cursor_cloud_agent`
- `release_tag`
- `package_spec`
- `qualification_context` (cold_install/upgrade/unknown)
- `starting_version` (for upgrade campaigns only)
- `idempotency_key`

Cursor Cloud Agent replies with a comment containing `<!-- CODE_MOWER_ADOPTION_RESULT: {...} -->` wrapping schema `code_mower.releaseCampaignResult.v1`. The embedded `adoption_result` must match the campaign's provider, release tag, package identity, qualification context, and (for upgrades) starting version.

**Linked release PR results:**
The hosted agent sometimes answers on the release pull request linked to the campaign rather than on the campaign issue. Record that pull request with `--release-pr <number>` and `watch` discovers a trusted result on either surface, with no manual prompt copying or result transcription:

```bash
code-mower release campaign dispatch \
  --release-tag vX.Y.Z \
  --providers cursor_cloud_agent \
  --issue 123 \
  --release-pr 124 \
  --repo-slug owner/repo \
  --apply
```

`--release-pr` may also be supplied on a later `resume`/`dispatch` to fill a campaign created before the release PR existed. Like `--repo-slug`, it is fixed once set: a value that disagrees with the stored one is rejected rather than repointing an in-flight campaign at another pull request. It is a write, so it is refused on the read-only `status`, `watch`, and `upload` actions -- record it first, then watch. Only a positive pull request number is accepted (no URLs), and a stored value outside that grammar is ignored rather than polled. Spelling it alongside `--record-result` is honored on the same terms rather than dropped: the pull request is validated and linked first, then the manual result is recorded, so a provider settled by hand and the providers still outstanding on the linked PR can be handled in one invocation.

**Trusted authors:**
- `cursor[bot]`, `cursor` (registry defaults)
- Override via `CURSOR_CLOUD_AGENT_BOT_AUTHORS` environment variable

**Example dispatch:**
```bash
code-mower release campaign \
  --release-tag vX.Y.Z \
  --package-spec code-mower==X.Y.Z \
  --providers cursor_cloud_agent \
  --issue 123 \
  --repo-slug owner/repo \
  --apply
```

**Aliases:**
- `cursor` → `cursor_cloud_agent`
- `cursor_cloud_agent` → `cursor_cloud_agent`

**Note:** Cursor Cloud Agent is an opt-in paid provider (`enabled_by_default: false`, `trigger_policy: manual`, `spend_policy: paid`). It must be explicitly requested via `--providers cursor_cloud_agent` or `--providers cursor`.

#### Cursor BugBot / Grok Bot Setup

Cursor BugBot and Grok Bot are **review-only** hosted providers using the `saas_event` driver. They provide code review and cannot execute package-install qualification campaigns.

**Prerequisites:**
- `CURSOR_BUGBOT_AUDIT_LABEL_TOKEN` (or `GITHUB_TOKEN` as fallback) for applying audit labels
- `GITHUB_TOKEN` for posting review trigger comments

**Trigger comments** (for review, not campaigns):
- `bugbot run`
- `@cursor review`

**Trusted authors:**
- `cursor[bot]`, `cursor` (registry defaults)
- Override via `CURSOR_BUGBOT_BOT_AUTHORS` environment variable

**Aliases:**
- `cursor_bugbot` → `cursor_bugbot`
- `cursor_grok_bot` → `cursor_bugbot`
- `grok_bot` → `cursor_bugbot`

**Note:** Cursor BugBot is an opt-in paid review provider. It is review-only with `role: reviewer` and `capability: code_review`. It cannot participate in release qualification campaigns.

#### Historical Note

Before v1.0.8, `cursor_bugbot` was used for both builder and review capabilities. As of v1.0.8, `cursor_cloud_agent` is the builder identity and `cursor_bugbot` is review-only.

#### Devin Setup

Devin is a hosted paid provider using the `hosted_bridge` driver and the Devin
Sessions API v3.

**Prerequisites:**
- A Devin service-user API credential in `DEVIN_API_KEY` with the
  `UseDevinSessions` and `ViewOrgSessions` organization permissions, plus its opaque
  `org-*` identifier in `DEVIN_ORG_ID`. These are separate from `devin auth
  login`; values are read but never printed or persisted. Follow Devin's
  [Teams API quick start](https://docs.devin.ai/api-reference/getting-started/teams-quickstart)
  to create the service user and key.
- The exact target repository in both `--repo-slug OWNER/REPO` and the
  comma-separated `CODE_MOWER_DEVIN_REPOSITORIES` (or `DEVIN_REPOSITORIES`) acknowledgement. Matching is
  against the full slug, so a same-name personal fork does not satisfy an
  organization repository target. `DEVIN_ORG_ID` is not a GitHub owner name.
- A one-hour response deadline is configured by default.

##### Persistent Provider Credentials

For long-running campaigns or process restarts, Devin credentials can be stored
in a protected local configuration file instead of requiring ambient environment
variables across every process.

**File Location and Naming:**
- Code Mower checks `~/.config/code-mower/` (or the directory given by `--provider-config-dir`, `CODE_MOWER_PROVIDER_CONFIG_DIR`, or legacy compatibility alias `CODE_MOWER_CONFIG_DIR`).
- The default profile is `devin.env`.
- Named profiles follow `devin.<profile>.env` or `<profile>.env` (for example, `devin.prod.env`).

**Resolution Precedence:**
1. **Ambient Environment:** Explicit environment variables (`DEVIN_API_KEY`, `DEVIN_ORG_ID`, `CODE_MOWER_DEVIN_REPOSITORIES` or `DEVIN_REPOSITORIES`) take highest precedence. Repository-scope aliases are normalized before merging so ambient repository scope overrides stored profiles consistently. If any required credential variable is present in the ambient environment, discovery is bypassed: the ambient set must be complete and valid. If the ambient set is partial or invalid, resolution fails closed with actionable remediation and does not consult or mix in stored profile values.
2. **Explicit Profile or Credential File:** Configured via CLI flags (`--provider-credential-file <path>`, `--provider-profile <name>`) or environment variables (`CODE_MOWER_DEVIN_CREDENTIAL_FILE`, `CODE_MOWER_DEVIN_PROFILE`).
3. **Safe Automatic Discovery:** If neither ambient env nor explicit options are provided, Code Mower inspects `~/.config/code-mower/` for matching profile files.

**Required Permissions (Fail-Closed):**
- Credential files must be owner-protected (POSIX mode `0600` or `0400`).
- Any profile file readable or writable by group or other (`st_mode & 0o077 != 0`) is rejected with an `insecure_permissions` warning or error.
- Remediate with:
  ```bash
  chmod 600 ~/.config/code-mower/devin.env
  ```

**Ambiguous Profiles:**
- If multiple candidate files match during automatic discovery without an explicit profile name, Code Mower fails closed (`ambiguous`). It reports candidate filenames only (never secret contents or local user paths) and requests disambiguation via `--provider-profile <name>` or `--provider-credential-file <path>`.

**Security & Rotation:**
- Resolved credentials remain in-memory only. They are never written to campaign state JSON, never uploaded, and never leaked in doctor reports or CLI output.
- Loaded profile assignments are strictly restricted to that provider spec's required and optional variables (`DEVIN_API_KEY`, `DEVIN_ORG_ID`, `CODE_MOWER_DEVIN_REPOSITORIES`, `DEVIN_REPOSITORIES`). Unrelated assignments in a profile (such as `GITHUB_TOKEN` or other lane settings) are ignored and cannot alter other lanes or enter the environment.
- Credentials are scoped exclusively to Devin API checks, dispatch, and polling. They never enter subprocess environments for Codex, Claude, Muse, Antigravity, Cursor, or any other provider, and campaigns that do not select Devin perform no Devin credential discovery.
- To rotate credentials, update the values in `~/.config/code-mower/devin.env` or switch profiles.

New Devin campaign sessions have a 10 ACU ceiling. Before a paid create,
Code Mower saves a unique attempt tag and organization reference locally.
After a timeout or interruption, resume searches up to five pages of 100
sessions in that organization. Exactly one matching session is reused. Zero
matches, multiple matches, incomplete pagination, or denied access leave the
attempt unresolved; none triggers another paid create. Older attempts without
a saved tag still require manual reconciliation.

Session requests use the official HTTPS API host, reject redirects, cap request
and response bodies at 512 KiB, and use a 30-second socket timeout with a
remaining-time budget while reading the response. Local DNS resolution follows
the operating system's timeout. Credentials and task/message text are never
added to campaign checkpoints or uploaded events. Session termination is
irreversible; sending a message can resume a suspended session. These follow
[Devin's session lifecycle](https://docs.devin.ai/api-reference/v3/sessions/delete-organizations-sessions).

The API call, not a GitHub comment, is the execution trigger. If `--issue` is
supplied, Code Mower posts the existing campaign marker to the issue as audit
evidence, but it does not post `@devin run` or rely on a bot comment. The
dispatch works without an issue number.

**Example dispatch:**
```bash
code-mower release campaign \
  --release-tag vX.Y.Z \
  --package-spec code-mower==X.Y.Z \
  --providers devin \
  --repo-slug codemower-ai/code-mower \
  --apply
```

To also record an optional issue marker:
```bash
code-mower release campaign \
  --release-tag vX.Y.Z \
  --package-spec code-mower==X.Y.Z \
  --providers devin \
  --repo-slug codemower-ai/code-mower \
  --issue 123 \
  --apply
```

A resume (`--resume` or `watch`) polls the stored Devin session id and never
creates another paid session. `--retry-provider devin --apply` creates a new
session only after the prior session is known terminal or its response deadline
has expired; an active or owner-blocked session is polled but never duplicated.
Every accepted retry preserves bounded attempt history.

Devin can return the requested structured result while the session still reports
`running` / `waiting_for_user`. Code Mower treats that result as complete unless
the API also reports an explicit terminal failure.

If an informational Devin attempt remains active but cannot be completed, an
operator may record a terminal, metadata-only disposition without inventing a
result or contacting Devin again:

```bash
code-mower release campaign dispose \
  --campaign-id campaign-vX.Y.Z \
  --dispose-provider devin \
  --unavailable-reason provider_transport_unavailable \
  --apply
```

**Note:** Devin is an opt-in paid repository lane (`enabled_by_default: false`,
`trigger_policy: manual`, `spend_policy: paid`). Release qualification has a
separate default provider set that includes Devin. Campaign creation is still a
dry-run unless `--apply` is supplied; use `--providers` to restrict a live
campaign before applying it.

#### Devin CLI Setup

`devin_cli` runs the local Devin CLI as an informational release-campaign
participant. It is not merge authority until calibrated.

**Prerequisites:**
- Install `devin` on PATH and authenticate with `devin auth login` in a trusted
  environment.
- Set `CODE_MOWER_DEVIN_CLI_MODEL` (preferred) or `DEVIN_CLI_MODEL` to choose
  the model for qualification runs.
- Optional: override the binary with `CODE_MOWER_DEVIN_CLI_COMMAND`.

**Adapter behavior:**
- The adapter invokes `devin --print --prompt-file <file>` with
  `shell=False`.
- It passes `--respect-workspace-trust false` so non-interactive runs do not
  prompt for workspace trust.
- It uses `--sandbox --permission-mode autonomous`, the least-permissive
  posture that still allows the disposable qualification workspace to create a
  venv, install the candidate, and run smoke checks.
- In this posture Devin's `edit`/`write` file tools are force-asked and cannot
  be approved non-interactively, so the prompt requires all file changes to go
  through sandboxed shell commands; a run that still calls them ends without a
  result and the adapter fails closed.
- The prompt file is created inside the disposable workspace with mode `0600`
  and is never persisted after the run.
- Raw stdout/stderr are transient parsing input only. No prompt, transcript,
  conversation export, source, diff, local path, or secret is persisted or
  uploaded.
- The result must be exactly one closed `code_mower.adoptionResult.v1` object
  bound to `provider: devin_cli`, `executor: devin_cli`, the release tag,
  package identity, qualification context, and starting version.

**Example dispatch:**
```bash
code-mower release campaign \
  --release-tag vX.Y.Z \
  --package-spec code-mower==X.Y.Z \
  --providers devin_cli \
  --apply
```

**Note:** `devin_cli` is informational and disabled by default. It must be
explicitly requested via `--providers devin_cli`.

### Per-Release Operation

The normal release qualification sequence consists of three steps: **dispatch**, **watch**, and **upload**.

#### 1. Dispatch

Create and dispatch qualification tasks to automated local adapters and hosted providers:

```bash
code-mower release campaign dispatch --release-tag vX.Y.Z --apply --repo-slug OWNER/REPO --issue 123 --release-pr 124
```

`--release-pr` is optional and links the release pull request for this tag as a second allowed result surface, so a hosted provider that answers there instead of on the campaign issue is still discovered by `watch`.

Any provider without an automated adapter, credentials, or a bound remote result stays `unavailable`/manual. Record its verified result explicitly once qualification has occurred:

```bash
code-mower release campaign --release-tag vX.Y.Z \
  --record-result path/to/adoption-result.json \
  --record-provider codex
```

The recorded file is validated against the same closed schema as automated results. `--record-result` also remains the documented recovery path for a hosted result that neither linked surface carries -- for example one posted somewhere else entirely, or on a release PR the campaign never recorded. It preserves the provider-authored payload exactly and is never required just because the provider chose the linked release PR.

#### 2. Watch

Follow campaign progression through a bounded watch operation:

```bash
code-mower release campaign watch --release-tag vX.Y.Z
```

Configure custom polling intervals or bounded timeouts as needed, or request machine-readable JSON:

```bash
code-mower release campaign watch --release-tag vX.Y.Z --interval 5 --timeout 300
code-mower release campaign watch --release-tag vX.Y.Z --json
```

- **Bounded polling:** Polls the stored campaign at a configurable positive interval (`--interval`, default `10.0`s) and bounded duration (`--timeout`, default `600.0`s). Both must be positive numbers. `--interval` is valid only for `watch`. `--timeout` is valid only for `watch` (bounded duration) and `upload` (request timeout); supplying either option to an action where it would be silently ignored is rejected with a bounded error without mutating campaign state.
- **Distinct stopping states:** Stops distinctly with appropriate exit codes for:
  - `complete` (exit 0): All providers have reached passing qualification states.
  - `owner_action` (exit 1): Running work has finished but campaign requires owner intervention (e.g. missing credentials, unconfigured adapter, or pending manual recording).
  - `blocked` (exit 1): One or more providers recorded failing qualification results.
  - `timeout` (exit 1): The bounded timeout expired while providers were still in-flight.
  - `interrupt` (exit 130): Interrupted via signal or SIGINT/Ctrl+C.
  - `remote_unavailable` (exit 1): GitHub API or remote service encountered an outage during polling.
  - `invalid_campaign` (exit 1): Campaign is missing, malformed, ambiguous, or invalid arguments were supplied.
- **Clean output & no-change suppression:** Text mode prints the initial campaign state, real state transitions (ticks without state changes are suppressed), and a final result line with actionable retry guidance.
- **Stable JSON contract:** `--json` mode emits one stable metadata-only final summary adhering to `code_mower.releaseCampaignWatch.v1` containing campaign metadata, duration metrics, transition records, provider statuses, and retry guidance.
- **Linked surfaces:** Each poll reads the campaign issue and, when the campaign records one, the linked release pull request, under identical trusted-result checks. Watch itself takes no `--release-pr`: it reads the linked surface from the stored campaign, so record it on `create`, `resume`, or `dispatch` first.
- **Safe polling:** Watching never executes adapters, posts dispatches, retries providers, or uploads, but it may persist newly observed remote provider transitions through the existing poll path. It takes the campaign directory lock only during each individual poll read/update rather than holding it continuously, preserving Board readability and directory accessibility.

#### 3. Upload

Once providers have completed, publish the campaign's evidence to Code Mower
Cloud. Preview first; the preview and the upload use the same event set:

```bash
code-mower release campaign upload --release-tag vX.Y.Z --json
code-mower release campaign upload --release-tag vX.Y.Z --yes --json
```

- **Preview by default:** without `--yes` nothing leaves the machine. The
  preview reports the exact events, event ids, and counts the `--yes` run will
  upload, so it can be inspected first.
- **Terminal evidence only:** every provider in a terminal state (`complete`
  or `blocked`) with a stored result is revalidated against the closed
  adoption-result schema and rebound to this campaign's provider, release tag,
  package identity, qualification context, and starting version before it is
  converted to one metadata-only `adoption_run` event -- passing and failing
  terminal results alike, so `fail` (and schema-valid `incomplete`) evidence
  reaches `adoption_run` analytics instead of being skipped. The terminal
  state must also agree with the bound result outcome (`complete` carries
  only passing outcomes; `blocked` only failing/incomplete ones, exactly as
  the state machine stores them): a contradictory pair can only come from
  corrupted or hand-edited storage and is *rejected* with the bounded
  `adoption_result_state_mismatch` reason, never published. Queued, running,
  and unavailable providers are counted as skipped, never fabricated, as is a
  `blocked` provider whose adapter never produced a result. A terminal provider
  whose stored result is present but missing or no longer valid is *rejected*:
  the upload stops with a bounded error naming the provider and a safe reason
  code, rather than publishing a partial event set or repairing the result.
- **Idempotent:** each event id is derived from the result's own content, so
  repeating an upload republishes the same events instead of duplicating them.
  A failed post can simply be re-run.
- **Metadata-only:** report text, source, diffs, prompts, transcripts, issue
  bodies, raw output, auth output, local paths, and secrets are never uploaded,
  and missing model, token, and cost data stays unavailable rather than
  zero-filled. See the [Cloud Data Contract](cloud-data-contract.md).
- **Read-only:** upload never dispatches, retries, records, or advances a
  campaign, so it cannot be combined with `--apply`, `--resume`,
  `--retry-provider`, `--record-result`, or `--status`. It takes no campaign
  directory lock and writes no campaign state.

Token, endpoint, and identity resolution are the shared cloud ones:
`--token-env`, `--token-file`, `--token-dir`, `--install-id`, `--team-id`,
`--endpoint`, and `--timeout` (bounded request timeout, default 20.0s; valid only for `upload` and `watch`) behave as they do for `code-mower cloud upload`,
including `code-mower cloud setup` profiles. Uploading one result file at a time
with `code-mower cloud dogfood --event adoption_run=path/to/result.json`
still works and produces the same event ids.

## Independent operational acceptance observations

Use the [local operational evidence record](operational-evidence.md) to keep
implementation completion, actual provider exit/quiescence, exact-head eligible
review/CI/gate, published-artifact inclusion, usage settlement, metadata storage,
and fresh aggregate visibility separate. `code-mower release evidence --input
acceptance.json --json` reports the explicit local observations without polling,
retrying, uploading, or granting authority. Use repeated `--require` flags for the
current acceptance conditions; a valid diagnostic report alone is not release
approval. `code-mower doctor --operational-evidence acceptance.json` includes the
same checks in doctor output.

A logical completed session is not provider exit, an unsettled usage snapshot is
not settled cost, and accepted metadata is not a fresh hosted view. Keep unavailable
settlement explicit rather than waiting indefinitely or recording zero. Verify
source freshness and actual published-package inclusion before closing the
corresponding release checks; preserve a user-cancelled-before-delivery outcome as
such. This record remains local and introduces no cloud event fields.

# Grok Build (formerly Cursor) And BugBot Separation

Cursor rebranded to **Grok Build** under xAI. Code Mower unifies all Grok Build and legacy Cursor identifiers into the same `xai` vendor family for cross-vendor author-exclusion while keeping distinct transport/provider IDs and permanent backward compatibility for legacy `cursor*` / `grok-bot` identifiers:

- `cursor_cloud_agent` is the hosted async builder/executor identity for Grok Build (formerly Cursor) that can take work orders and execute package-install qualification campaigns.
- `cursor_bugbot` (also known as Grok Bot or BugBot) is the hosted review service and remains informational/manual; it cannot execute work orders.
- `grok_build` is the local Grok Build CLI reviewer lane.

This distinction matters:

- `cursor_cloud_agent` has `role: builder` and `capability: work_order_execution`, qualifying it for release campaigns.
- `cursor_bugbot` has `role: reviewer` and `capability: code_review`, excluding it from builder tasks.
- All three (`cursor_cloud_agent`, `cursor_bugbot`, and `grok_build`) share the `xai` vendor family so a PR built by Grok Build (whether emitting `CODE_MOWER_BUILDER:grok-build`, `grok-build/`, `grok-build[bot]`, `builder:grok-build`, or legacy `cursor*` / `grok-bot` signals) can never be self-audited by `grok_build` or `cursor_bugbot`.

## Provider Aliases and Compatibility

The provider alias map and canonical vendor-family registry route both Grok Build and permanent legacy `cursor*` spellings cleanly:

- `cursor` → `cursor_cloud_agent` (builder, `xai` vendor family; permanent legacy alias)
- `cursor_cloud_agent` → `cursor_cloud_agent` (builder, `xai` vendor family)
- `cursor_bugbot` → `cursor_bugbot` (reviewer, `xai` vendor family)
- `cursor_grok_bot` → `cursor_bugbot` (reviewer, `xai` vendor family; legacy alias)
- `grok_bot` → `cursor_bugbot` (reviewer, `xai` vendor family; legacy alias)
- `grok` / `grok_build` → `grok_build` (local CLI lane, `xai` vendor family)

Default provenance resolution recognizes `grok-build[bot]`, `grok-build/`, `builder:grok-build`, and `CODE_MOWER_BUILDER:grok-build` alongside permanent legacy `cursor[bot]`, `grok-bot[bot]`, `cursor/`, `builder:cursor`, `builder:grok-bot`, and `CODE_MOWER_BUILDER:cursor` aliases; configure `@Build` (or keep legacy `@cursor`) in `builder_identity.fix_round_mentions`.

Historical `cursor_bugbot` campaigns created before v1.0.8 remain valid but are not accepted for new release qualification work. The separation preserves existing stored evidence through an explicit compatibility path without silently reinterpreting old data.

## Recommended Current Flow

Use GitHub Issues as the source of truth:

```bash
code-mower plan from-github-issue OWNER/REPO#123 \
  --output .code-mower/work-orders/example-plan.md \
  --post

code-mower work-order draft \
  --issue-plan .code-mower/work-orders/example-plan.md \
  --repo OWNER/REPO \
  --output .code-mower/work-orders/example.md
```

Give the work order to Grok Build (formerly Cursor Cloud Agent). After it opens a PR, record source-free provenance:

```bash
code-mower builder record \
  --provider cursor_cloud_agent \
  --executor cursor_cloud_agent \
  --work-order .code-mower/work-orders/example.md \
  --pr OWNER/REPO#124 \
  --branch cursor/example \
  --model grok-4 \
  --output .code-mower/builder-runs/example.cloud-event.json
```

Automated attribution requires explicit trusted lineage evidence:
`LINEAGE_TARGET_JSON` selects the exact repository, PR, branch and head;
`LINEAGE_POLICY_JSON` binds reviewed policy to its immutable base;
`LINEAGE_AUTHORITY_JSON` identifies trusted authority accounts; and
`LINEAGE_TRANSPORT_JSON` records the actual observed execution transport.
PR authors, body links and branch prefixes cannot supply authority, policy or
transport. `builder auto-record` requires all four inputs and checks its PR JSON
against the selected target before recording attribution.

The authored
`src/code_mower/templates/workflows/builder-provenance.yml.j2` PR workflow now
uploads only an explicit **skipped** guidance summary. It installs no package
and records no builder sidecar. Use the separately staged
[`builder-lineage-producer.yml.j2`](../src/code_mower/templates/workflows/builder-lineage-producer.yml.j2)
and its required `target_json`, `policy_json`, `authority_json`, and
`transport_json` inputs for reviewed integration by a trusted caller. That
producer owns the explicit-input contract; do not derive these inputs from PR
metadata or execute PR code/configuration to obtain them. These producer assets
ship in the published 1.4.2 package but are not materialized by normal init;
activating them against a repository is still an explicit, separately reviewed
integration by a trusted caller.

Treat each PR branch as single-writer. The owning `builder:<lane>` identity is
the only lane that should push commits to that branch; other builders and audit
lanes should leave PR comments or open follow-up work instead. If the owning
builder must rewrite history, use `git push --force-with-lease` so another
lane's newer commits cannot be silently dropped.

Then attach delivery/reviewer/merge metadata to the work-order event as normal:

```bash
code-mower work-order attach-delivery \
  .code-mower/work-orders/example.cloud-event.json \
  --pr OWNER/REPO#124 \
  --from-github
```

Finally export both sidecars:

```bash
code-mower cloud export \
  --event work_order=.code-mower/work-orders/example.cloud-event.json \
  --event builder_run=.code-mower/builder-runs/example.cloud-event.json \
  --output-dir .code-mower/cloud-benchmark-bundle \
  --repo-slug OWNER/REPO
```

This gives CodeMower.com enough metadata to show:

```text
issue -> posted plan -> work order -> builder run -> PR -> reviewer checks -> merge
```

## Privacy Boundary

`builder record` stores metadata only. It does not store:

- source code;
- issue body text;
- raw diffs;
- prompts or model transcripts;
- stdout/stderr;
- auth output; or
- secrets.

Use safe identifiers and hosted run URLs only when you are comfortable sharing
them with your CodeMower.com team. Do not put credentials, raw prompts, raw
agent logs, or browser-session data into model/version/run fields.

## Promotion Policy

Builder evidence is authoring evidence. It can help answer questions like:

- Which builder opened the PR?
- Which executor actually made the branch?
- How long did the run take?
- How much did it cost?
- How many human interventions were needed?
- Which reviewer lanes caught issues afterward?
- Was the PR merged?

It is not a merge approval. Codex, Claude, Gitar, Grok Build, Cursor BugBot, or
other reviewer lanes still need their own head-bound review evidence under the
normal Code Mower audit protocol.

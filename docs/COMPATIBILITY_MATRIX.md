# Compatibility Matrix

Updated: **2026-12-29**
Release framing: **2.15.46 bounded repository search maintenance candidate, retaining the MCP SDK v2 baseline**

`2.15.46` skips nested Council-managed worktree containers during broad searches and allows explicit search of a permitted checkout. Search scans run off the MCP loop and report truncation when they reach a scan limit. Public arguments, matching modes, pagination and SDK support are retained. Package verification, live adoption and publication remain pending.

`2.15.45` lets several processes start at once on a new SQLite file. Public actions, arguments, result codes, tables, settings and SDK support are retained, and PostgreSQL is not affected. Checked on Linux only. Package verification, live adoption and publication remain pending.

`2.15.44` stops the log entry of a tool call on PostgreSQL from repeating the schema setup. Public actions, arguments, result codes, tables and SDK support are retained, and SQLite is not affected. Checked on PostgreSQL 18.6 only. Package verification, live adoption and publication remain pending.

`2.15.43` installs `pg_trgm` on PostgreSQL where every Scribe schema can use it, if the role may use `public`, so a second Scribe schema in one database starts. Public actions, arguments, result codes, tables and SDK support are retained, and SQLite is not affected. An existing extension is never moved. Checked on PostgreSQL 18.6 only. Package verification, live adoption and publication remain pending.

`2.15.42` makes a `manage_docs` apply write exactly the previewed bytes and only the previewed file. Public actions, arguments, result codes, database schema and SDK support are retained. New receipts carry version 2, so an older server refuses them, and version 1 receipts for a document write are refused with a request for a new preview. Checked on SQLite; on PostgreSQL, previews still issue no apply receipts. Package verification, live adoption and publication remain pending.

`2.15.41` restores recognition of the shipped research template's unfilled defaults through existing SCF warnings and readiness blockers. Populated content and code examples remain valid; native scope parsing, public APIs, schemas and SDK support are retained. Targeted source checks pass; independent review, package verification, live adoption and publication remain pending. This does not claim detection of arbitrary English placeholders.

`2.15.40` relinquishes intermediate descriptor ownership before close, including close-then-raise/reuse failures. Coordinated POSIX portalocker/fcntl subprocess guards verify held timeout/exclusion, acquisition after release and bypass sensitivity; all added guards are selected by storage collection. Targeted checks pass. Deadline, cadence, WAL/durability and SDK contracts remain; native Windows remains unverified. As of 2026-11-02, independent behavioral and quality reviews, the wheel and source builds with metadata checks, and a clean-room install have passed. Publication and supervised live acceptance are tracked separately and are not claimed here.

`2.15.39` restores Windows fallback capability detection, a shared monotonic lock timeout and descriptor cleanup, including failed replacement-open reuse. Mechanism order, sibling exclusion, polling cadence, sandbox and three-fsync WAL durability remain unchanged. Sixty scoped source checks pass; Windows paths are simulated, not native certification. Faster polling was rejected after CPU/retry and retained-history median regressions; no final performance/SLO guarantee is claimed. Independent review, package, live and publication gates remain pending.

`2.15.38` reduces redundant document-quality parsing while preserving complete native code scopes and quality warnings. Source checks and paired CPU measurements pass; package, review and live gates remain pending.

`2.15.37` preserves bounded validation proof across cooperative same-process WAL interleaving. The 32-journal limit and POSIX signatures remain; unproven pending status, external changes, eviction, failed durability operations and non-POSIX platforms retain authoritative validation. Journal format, locks, permissions, fsync ordering and SDK support are unchanged. This source candidate awaits independent review, package verification, live adoption and publication. Lock contention and external-process costs remain separate limits; no fleet latency or exactly-once claim follows.

## Retained 2.15.36 evidence

`2.15.36` avoids repeated PostgreSQL identity migration after successful initialization. Concurrent first use, failure/cancellation retry and close/reopen preserve lifecycle safety; scoped identity, legacy backfill, explicit repair, APIs, schema, durability and SDK support are retained. This source candidate awaits independent review, package verification, live adoption and publication. Append lock contention remains separate; earlier evidence follows.

## Maintenance candidate status

`2.15.35` prepares the WAL append hotfix with a bounded 32-journal POSIX validation cache. Repeated warm scans are eliminated; cold access, external changes, recovery and non-POSIX retain authoritative validation. WAL/ID format, durability, SDK support, APIs, schema and authorization are unchanged. Worker source checks pass 119 cases under MCP SDK 2.3.0; the coordinator reports 55 source checks passing in 8.86s. Independent hotfix reviews, package verification, live adoption and publication remain pending. Earlier component evidence, including `2.15.34`, is preserved below.

Entry insertion and metric counting are atomic on SQLite and PostgreSQL. Duplicate IDs preserve rows, counters and metric timestamps; metric-write failures roll back the entry. SQLite cancellation retains worker and connection ownership through cleanup. Independent behavioral and quality reviews passed against real SQLite and isolated PostgreSQL databases.

`2.15.34` combines reviewed heartbeat binding preservation, SQLite WAL startup/error cleanup and assertion-based identity/reconnect regressions. Component reviews passed 199/60/15 checks respectively. Combined-candidate, installed/native and publication verification remain pending. Deployed instances require their host's normal upgrade and restart procedure.

Version `2.15.31` completes the existing SQLite keeper's schema read to retain WAL through initialization, preserves primary activation errors during cleanup, and retains the original cancellation while draining the opening worker. It is based on `2.15.29` and retains public APIs, schema, helper transactions, PRAGMAs, durability settings and runtime defaults. The SQLite repair has 60 independent behavioral passes; the carried heartbeat fix has 199. Combined-candidate, installed-package/native-client, fleet and publication checks remain pending. Earlier installed `2.15.29` checks are separate evidence.

Version `2.15.30` preserves complete session-binding rows during identity and activity heartbeats by removing cached binding replay from generic state persistence. Its 199 scoped source checks cover genuine SDK auto/legacy calls, sibling isolation, explicit rebind, revocation and deletion. Installed 2.15.30 native and fleet acceptance remains pending. Public arguments, APIs, schemas and heartbeat-clock defaults are unchanged.

The `2.15.32` component repairs false-green identity/resumption tests with genuine storage and separate fault-sensitivity checks. Its independent module/neighbor checks pass 15 cases. It was developed separately on `2.15.29` and is now included with the heartbeat and SQLite components in `2.15.34`; it changes no runtime behavior or public API.

Version `2.15.29` persists the already-verified session root before classifying a project binding. First binding and cross-repository rebinding can then support immediate reads without a second bind, including clients with no configured default repository. Existing authorization, storage and schema contracts are retained.

`2.15.28` prepares SQLite project identity columns before startup catalog reads and preserves populated project keys during repository-identity backfill. It also honors the read_recent priority-sort flag, retains an idle SQLite connection during initialization without changing transaction or durability settings, preserves literal comparison operators in JSON metadata and requires setuptools 77.0.3 or newer to build its SPDX license metadata. It preserves public MCP arguments and the released storage APIs. Its bounded fixes cover verified session-binding reconstruction, first-call tool loading, document metadata that preserves the caller default, atomic PostgreSQL classifier bootstrap and canonical export digests. Release builds preserve existing artifacts and source files, reject output collisions, and retain nested tests in source distributions. At that candidate checkpoint, publication and deployment acceptance remained pending. The 2.15.29 serving-profile checks above do not certify untested explicit public-profile stdio deployments. The historical SDK baseline below remains applicable; its exact migration environment is historical evidence, not a claim that every installed SDK has been certified.

## Baseline contract

This baseline advances Scribe to `2.13.0` for the MCP SDK v2 migration while retaining the maintenance and session-isolation work already present on `main`. Scribe requires Python `>=3.11` and supports MCP Python SDK `>=2.0.0,<3.0`. The isolated migration candidate remains exactly `mcp==2.0.0`, `mcp-types==2.0.0`, and `httpx2==2.5.0`. The modern wire default is protocol revision `2026-07-28`; legacy compatibility is deliberately limited to the known `mcp==1.26.0` client, protocol revision `2025-11-25`, handshake stdio, and the retained `/sse` plus `/messages/` routes. Production does not use automatic downgrade or arbitrary legacy fallback.

The carried maintenance line rejects hollow `append_entry` payloads before any write, fixes readable `read_recent(compact=True)` rendering, adds fail-closed repo-local plugin diagnostics in `scribe_doctor`, improves managed-doc registration/drift diagnostics, adds advisory reminder guidance fields, and accepts bounded single-managed-doc Codex-style `manage_docs(apply_patch)` input with **no breaking public API, CLI, or schema/data contract changes**. The carried 2.8.x baseline bundles the completed `scribe_refinement_audit` sweep:

- **Host schema + case correctness:** host-facing `manage_docs` input-schema enrichment (live `action` enum sourced from the action manifest plus documented `metadata` sub-keys, `additionalProperties` preserved); unified bug/case status vocabulary (closure states such as `wontfix`/`duplicate` preserved consistently); exact (non-substring) case-path resolution that refuses to act on ambiguous matches.
- **Maintainability / honest envelopes:** removal of the dead cross-project search engine in `query_entries` (15 symbols; the file dropped from ~2,587 to ~1,868 lines) and dead self-healing paths in `utils/error_handler.py`. As part of this, `query_entries` now returns honest result envelopes on paths that were previously dead or silently misleading — see the named behavior change below.
- **read_file correctness + performance:** real pagination slicing and a single-pass AST structure visitor; the message-predicate is now pushed into SQL on both SQLite and Postgres (the headline performance fix) instead of being applied after the fact.
- **Reminder engine:** previously-dead reminder conditions wired live with category-keyed priority sorting, warm-rebind refresh, and configurable knobs.
- **Discoverability + onboarding:** rewritten `append_entry`/`health_check` tool descriptions; `manage_docs`/`read_file` docstrings that surface the full governance action set and `read_file` scan flags; a completed `/scribe-integration` skill and a new `/scribe-onboarding` install skill; new-project reminder hints that point to both skills.
- **Frontmatter preservation fix:** user-set managed-doc `title` is now preserved instead of being clobbered (tracked as BUG-2026-06-17-0002).
- **Packaging:** `asyncpg` is a core dependency, so a plain `pip install scribe-mcp` is Postgres-ready and matches the default Postgres runtime posture (the `[postgres]` extra is a redundant no-op alias kept only for explicit-intent convenience); plus plugin manifests; and the lean Claude/Codex plugin bundles **vendored into the wheel** (`src/scribe_mcp/plugins_bundle/**` via package-data, with `resolve_codex_plugin_root()` preferring the packaged bundle) so `pip install scribe-mcp` works with no clone.
- **2.11.1 trust boundary:** repo-local plugins remain internal diagnostics/probe-only under `.scribe/plugins`, require explicit trusted local opt-in such as `SCRIBE_TRUST_REPO_PLUGINS=1` plus process restart/reinitialization, and are not enabled by production defaults. Reminder hook/context injection remains security-blocked future work.

It adds one new governed repair-planning capability and continues to carry the prior in-line capabilities: fast same-binding `set_project` reuse, queryable tool runtime telemetry, append/read timing surfaces, physical/logical reconciliation diagnostics, managed-doc case-report path repairs, unified create contract with anchored sections payload, structured error remediation envelopes, session write-authority contract, logging-never-blocked healing, agent-ready quality-check output, bulk quality checks, and Scribe write-barrier safety:

- **Core package version:** `scribe-mcp==2.15.46` (bounded repository search maintenance candidate)
- **Python / SDK support:** Python `>=3.11`; `mcp>=2.0.0,<3.0`
- **Historical SDK migration candidate closure:** `mcp==2.0.0`, `mcp-types==2.0.0`, `httpx2==2.5.0`
- **Wire policy:** modern `2026-07-28` by default; named legacy `mcp==1.26.0` / `2025-11-25` only
- **Affected-row inventory posture:** read-only, public-safe labels/aggregates only, fail-closed, no mutation authority
- **Default runtime posture:** Postgres-backed runtime contract
- **Standalone SQLite posture:** explicit local-only opt-in (`SCRIBE_MODE=standalone` + `SCRIBE_STORAGE_BACKEND=sqlite`)
- **Remote/client posture:** internal compatibility only, excluded by `SCRIBE_RELEASE_PROFILE=public`
- **Governed-memory posture:** project `CHANGELOG.md` is curated source; `.scribe/docs/GLOBAL_CHANGELOG.md` is derived output

`v3` is out of scope for this baseline.

## Supported combinations

| Core (`scribe-mcp`) | Status | Intended use |
| --- | --- | --- |
| `2.15.46` | Source candidate | Keeps broad search out of nested Council-managed worktrees and off the MCP loop. Scan limits report partial results. |
| `2.15.45` | Source candidate | Lets several processes start at once on a new SQLite file, project registry included; reviews passed; package/live/publication pending. |
| `2.15.44` | Source candidate | Runs the PostgreSQL schema setup once per storage instance instead of with every tool-call log entry; reviews passed; package/live/publication pending. |
| `2.15.43` | Source candidate | Installs `pg_trgm` where the starting role and other Scribe schemas can use it; reviews passed; package/live/publication pending. |
| `2.15.42` | Source candidate | Applies a `manage_docs` preview with the previewed bytes and only to the previewed file; reviews passed; package/live/publication pending. |
| `2.15.41` | Source candidate | Recognizes known research-template defaults through existing SCF blockers; targeted checks pass; review/package/live/publication pending. |
| `2.15.40` | Source candidate | Relinquishes descriptor ownership before close; coordinated POSIX process exclusion and storage guards pass; reviews, builds and clean-room install passed 2026-11-02; live/publication tracked separately. |
| `2.15.39` | Source candidate | File-lock capability/deadline/cleanup and descriptor-reuse repair; polling unchanged, native Windows and review/package/live/publication unverified. |
| `2.15.38` | Source candidate | Removes redundant quality parsing; component parity and CPU checks pass; review/package/live/publication pending. |
| `2.15.37` | Source candidate | Bounded cooperative WAL interleaving proof; independent review, package/live and publication checks pending. |
| `2.15.36` | Retained maintenance | Successful PostgreSQL identity initialization reused per lifecycle; scoped identity, retry and reopen retained. |
| `2.15.35` | Publication preparation | Bounded WAL warm-scan repair; 119 worker source checks pass, coordinator reports 55 source passes. Independent hotfix reviews, package/live and publication checks pending. |
| `2.15.34` | Integrated candidate | Combines reviewed binding, startup, identity-test and atomic metrics fixes; combined, installed/native, fleet and publication checks pending. |
| `2.15.32` | Reviewed component | Assertion-based identity/reconnect tests;15 independent module/neighbor cases pass. |
| `2.15.31` | Reviewed component | Retains SQLite bootstrap WAL and preserves activation/cancellation errors. Component behavioral review passes; combined-candidate, installed/native, fleet and publication gates remain pending. |
| `2.15.30` | Reviewed component | Preserves project bindings across heartbeats; 199 independent behavioral checks pass. |
| `2.15.29` | Maintenance release | Persists the verified session root before binding classification. Genuine SDK first-bind/rebind coverage and installed PostgreSQL server-profile first-bind/mixed-call checks pass; explicit public-profile deployment verification remains separate. |
| `2.15.28` | Candidate | Prepares SQLite catalog identity before discovery and preserves existing keys and binding generations on reopen; native and fleet acceptance pending. |
| `2.15.27` | Candidate | Restores genuine binding prerequisites in regression fixtures; product authority unchanged, native and fleet acceptance pending. |
| `2.15.26` | Candidate | Honors read_recent priority_sort=False/default while retaining explicit priority sorting; native and fleet acceptance pending. |
| `2.15.25` | Candidate | Retains SQLite bootstrap connection lifetime and closes failed handles; native and fleet acceptance pending. |
| `2.15.24` | Candidate | Preserves comparison operators in JSON metadata; public stdio and fleet acceptance pending. |
| `2.15.23` | Candidate | Preserves literal fenced-code whitespace during section and frontmatter writes; public stdio and fleet acceptance pending. |
| `2.15.22` | Candidate | Requires a compatible setuptools backend for SPDX license metadata; retains prior runtime behavior and pending fleet acceptance. |
| `2.15.21` | Candidate | Adds artifact-preserving release builds and nested source-distribution tests; public stdio and fleet acceptance pending. |
| `2.15.20` | Candidate | Maintenance fixes above; public stdio and fleet acceptance pending. |
| `2.13.0` | Supported SDK baseline | MCP SDK v2 migration baseline: Python `>=3.11`, SDK `>=2.0.0,<3.0`, modern protocol `2026-07-28`, and no silent downgrade. The exact isolated candidate is `mcp==2.0.0` with `mcp-types==2.0.0` and `httpx2==2.5.0`. Named legacy compatibility remains `mcp==1.26.0` / protocol `2025-11-25` over handshake stdio and retained `/sse` plus `/messages/`. |
| `2.11.1` | Supported (previous) | Rejects hollow `append_entry` payloads before any write and carries the readable recent-log, repo-local plugin diagnostic, managed-doc drift, reminder guidance, and bounded patch-input maintenance fixes. |
| `2.10.1` | Supported (previous) | Maintenance baseline for readable recent-log output, fail-closed repo-local plugin diagnostics, managed-doc registration/drift diagnostics, reminder guidance, and bounded single-managed-doc patch input. |
| `2.9.0` | Supported (previous) | Adds MCP/CLI read-only affected-row referential inventory preflight for governed repair planning, with public-safe labels/aggregates only and fail-closed guards for target binding, selected-context, reference inventory, low-cardinality/private-output, missing backend, and mutation-shaped invocation. |
| `2.8.1` | Supported (previous) | Patch on the 2.8.0 feature baseline: existing physical managed docs are auto-registered for targeted `manage_docs` actions, path-like registration preserves existing aliases, plugin sync works in clean checkout CI, shipped plugin bundles contain only `scribe-integration` and `scribe-onboarding`, the packaged Codex projection writes every shipped skill, and `complete` is terminal for case filtering. |
| `2.8.0` | Supported (feature baseline) | Feature baseline for the 2.8.x line. Bundles the `scribe_refinement_audit` sweep: host-facing `manage_docs` input-schema enrichment, unified case-status vocabulary + exact case-path resolution, dead-code/honest-envelope maintainability cleanup, `read_file` pagination + single-pass AST + SQL-pushdown message filtering, a wired reminder engine, tool discoverability + onboarding skills, a managed-doc `title`-preservation fix, and packaged plugin projection. Backward-compatible additive + fix release; no breaking public API/CLI/schema contract. |
| `2.7.2` | Supported (previous) | Prior patch line with furnace-project quality-check O(N^2) elimination; 2.8.x is a drop-in upgrade with no breaking public API changes. |
| `2.7.1` | Supported (previous) | Earlier patch line; superseded by 2.7.2 and 2.8.0. |

## Notable behavior change in 2.8.0 (non-breaking)

One behavior change is worth naming explicitly because it changes a return value rather than only adding capability:

- **`query_entries` with a non-project `search_scope` now returns an honest `ok: false` teaching error** instead of a silent no-op. That cross-project search engine path was dead/broken, so prior "success" responses could be empty or misleading. This is a correctness fix (honest envelope), not a removal of a working contract: project-scoped `query_entries` behavior is unchanged, and emergency/degraded paths likewise return honest `ok: false` envelopes rather than fabricated rows. No public API/CLI/schema contract is broken.

## Not supported by this baseline

| Combination / practice | Status | Why |
| --- | --- | --- |
| MCP SDK `<2.0.0` as the Scribe server runtime | Unsupported | The 2.13.0 runtime dependency supports MCP SDK major 2 only. |
| Automatic fallback from a failed modern request to legacy mode | Unsupported | Legacy selection must be explicit and source-owned; auth, transport, protocol, and capability failures fail closed. |
| Legacy clients other than `mcp==1.26.0` / protocol `2025-11-25` | Not signed off | This migration preserves only the named compatibility lane. |
| Public onboarding that treats remote/client as generally available | Unsupported | Public release profile fail-closes remote/client startup. |
| Standalone SQLite presented as default runtime posture | Unsupported | Runtime settings default storage backend to Postgres. |
| Guidance that depends on repo-local/operator files as public setup | Unsupported | Those files are local convenience, not release contract. |
| Unversioned or mixed versions outside the baseline above | Not signed off | This baseline only certifies the combinations listed in this document. |

## What is shipped

### `scribe-mcp 2.7.2`

2.7.2 adds furnace-project quality-check O(N^2) elimination: per-inline-span line-number computation replaced with a precomputed line-offset index + bisect; `offset_in_scope` linear scan replaced with per-kind sorted interval index + bisect. Measured: 18,867-line PHASE_PLAN quality check 18.0s → 1.15s; furnace `set_project` ~20.3s → ~2.1s. Also in this line: `read_recent` limit/n returns exactly the requested row count; progress-log supplementation gated for DB-authoritative projects; readiness doc-quality cache key is O(1) via directory-stat sentinel; `count_entries()` uses the scribe_metrics counter as an O(1) fast path; session-binding lookups cached; research-index rglob hoisted out of per-doc loop.

### `scribe-mcp 2.7.1`

- CLI entry points include: `scribe`, `scribe-mcp`, `scribe-server`, `scribe-server-sse`
- Core runtime and tool surface in `src/scribe_mcp/**`
- Repeated same-session `set_project` calls for the same agent/project/root use a strict reuse path and expose `side_effects.binding_reused` instead of rewriting project/session/doc state; structured/compact reuse responses skip post-bind reminder refresh because no binding mutation occurred.
- Runtime telemetry persists durations, correlation IDs, measurement scope, and repo root across file and SQL tool-call sinks.
- `append_entry` returns phase timing for file WAL append, DB mirror work, state/reminder work, formatting, and total latency.
- Probe tooling supports JSON output, same-server root comparisons, and background telemetry draining so local proof does not leave asyncpg shutdown warnings.
- Diagnostics include physical/logical reconciliation for fresh DB installs with existing file-backed Scribe artifacts.
- Managed-doc hygiene includes scaffold-aware quality checks, project-local preflight archive routing, canonical research artifact naming, stale index-backup cleanup, and quality-check recovery for registered or discoverable package/research docs.
- Managed-doc project memory includes project `CHANGELOG.md`, derived global changelog reconciliation, advisory version context, research-context drift warnings, lifecycle/body-status mismatch warnings, and malformed changelog escaped-newline blocking checks.
- Managed-doc release governance also blocks missing accepted coverage for the active `pyproject.toml` version via `SCF_CHANGELOG_CURRENT_VERSION_MISSING` in `quality_check`, reminders, and `project_health`.
- Managed-doc quality output includes grouped warning families, ranked agent actions, body/file location mapping, nearest-section context, repair kind, edit-action hints, deterministic provenance, and additive handoff actions.
- Bulk quality mode checks all managed readiness docs or an explicit `doc_names` wave using the existing `quality_check` contract, with compact controls for clean docs, warnings, document caps, and action caps.
- Managed-doc topology includes canonical metadata normalization, typed deterministic edges, topology/metadata scan actions, safe/assisted metadata repair, stale cleanup recommendations, hard quality handoff checks, and sanitized downstream ingestion manifest inspection.
- Bug and security case tooling returns managed follow-up handles, `manage_docs` resolves governed bug/security reports by case id, governed path, explicit report path, or canonical category metadata before applying edits, and `link_fix` closes shared registry rows for resolved fix statuses.
- Scribe mutation surfaces fail closed while a Scribe-owned write barrier is active, and Postgres backup/restore helpers enforce owner-only custody before producing or consuming migration material.
- Exported remote transport blocks local operator-only tools unless their metadata explicitly declares remote invocation support.
- `read_recent` supplements sparse Postgres rows from the canonical progress log on the first page when the DB mirror is incomplete.
- Derived topology artifacts are local Scribe outputs under `.scribe/indexes/`; downstream consumers may ingest those sanitized records, but Scribe does not implement embeddings, semantic ranking, retrieval, or graph-RAG traversal.

## Versioning contract

- `main` is the stable release branch. A merge alone does not prove package publication; confirm the built artifact and its published package version separately.
- Any release-bound change must bump `pyproject.toml` before merge/push to `main`.

## Public boundary summary

- Public install/setup guidance must map to shipped package files and tracked docs.
- Local/operator overlays are never release truth.
- This baseline is intentionally conservative: compatibility first, breaking changes deferred.

# Release Surface

Updated: **2026-12-29**
Applies to: **2.15.46 bounded repository search maintenance candidate**

## 2.15.46 source candidate

Repository search prunes the `.council/worktrees` containers it encounters during traversal. Hidden project files and ordinary source directories named `worktrees` remain searchable. An authorized checkout is searchable through an explicit `path`.

Search scans use up to two dedicated workers. A scan reports partial results when it reaches its time, directory entry, or estimated content byte limit. Cancelling a request stops the scan at its next checkpoint after the current file operation returns. Package verification, supervised live acceptance and publication remain pending.

## 2.15.45 source candidate

Processes that started together on a SQLite file that did not exist yet failed in two ways. Several places looked for a column and then added it, so a process could find that another one had added it in between (`duplicate column name`). And SQLite refuses the switch to WAL at once, whatever the busy timeout is, while another connection writes (`database is locked`). Now exactly the expected `duplicate column name` is accepted, and only the switch to WAL is repeated on a lock error, with a growing pause, up to the timeout the connection is opened with. The project registry, which opens the same file, had both faults and ran switched off without a word; it is repaired the same way, and a registry that cannot be opened is logged once per process as a warning.

Independent behavioral and quality reviews passed at source level. The 77 tests of the three affected test files pass. Measured on a test server: of 8 processes started together on a new file, 1 to 2 came up before; now no storage start failed in 78 rounds with 3 or 8 processes, 80 of 80 registries opened (68 of 80 before), and none of 72 starts with 8 or 16 processes failed that opened both with default settings. Starting on an existing file takes as long as before. 2.15.38 and this version were run on one database, in turns and side by side, on SQLite and PostgreSQL, without a lost entry or a changed schema. Known limits: with a busy timeout of 10 ms a start can still fail while waiting for an ordinary lock; the registry's own column additions wait 500 ms by default; a file that is not in WAL mode and stays locked for good is tried for up to five times the timeout before the error appears. Windows, other file systems and the effect on a live server were not measured. The full suite was not run. Package verification, live adoption and publication remain pending.

## 2.15.44 source candidate

On PostgreSQL, the log entry of a tool call ran the complete schema setup on a new connection each time: the setup lock, all statements of `init.sql` and the replacement of a trigger on `session_projects`. A storage instance now does this only until its schema is ready. If an insert finds its table missing, the setup runs once more and the insert is repeated once; if that setup fails, the next entry or storage call tries again. A failing log entry still never fails the tool call. If a table was dropped and the setup keeps failing, other storage calls of that instance report the setup error too, until the setup succeeds.

Independent behavioral and quality reviews passed at source level. The 94 tests of the three affected test files pass on PostgreSQL 18.6; the first repair's tests fail in six cases without it. Measured on a test server for the normal path: one entry fell from 67 to 39 ms (median), 32 at once from 2.4 to 1.2 seconds until all were written, an entry no longer waits for an open reader of `session_projects`, and none was lost. Known limits: each entry still opens its own connection, which is most of the remaining time; the first entries at once on an instance that was never set up each run the setup; several servers on one database, other PostgreSQL versions and the effect on a live server were not measured. The full suite was not run. Package verification, live adoption and publication remain pending.

## 2.15.43 source candidate

A database holds one `pg_trgm` extension. Server start and the bootstrap script now install it into `public` when that schema exists and the role that will use it has `USAGE` on it, and otherwise into the Scribe schema being started. Server start checks the connected role, the bootstrap script the application role it prepares. The installation runs under one database-wide lock, so schemas that start at the same time do not collide. An existing extension is never moved. `docs/INSTALL_AND_BOOTSTRAP.md` says how to find an extension that sits in a Scribe schema, and under which condition moving it to `public` is safe.

Independent behavioral and quality reviews passed at source level. The 36 tests of the two changed test files pass on PostgreSQL 18.6; without the change to the schema choice seven of them fail. The neighboring storage tests give the same two failures as before the change, one from the PostgreSQL limit named under 2.15.42 and one that needs a tokenizer download. Known limits: where `public` cannot be used, a second Scribe schema cannot use the extension of the first one; a role that loses `USAGE` on `public` later fails its next start; other PostgreSQL versions and a move by an owner without superuser rights are untested. The full suite was not run. Package verification, live adoption and publication remain pending.

## 2.15.42 source candidate

A `manage_docs` apply writes the values its preview was made with: the time and acting agent are fixed at the preview, kept in the server-side receipt data and used again for frontmatter, template time variables, and names and paths of created documents. The check after the write is as strict as before. An apply writes only the file bound in the receipt; if the document name points to another file by then, it is refused before the first write with `APPLY_RECEIPT_TARGET_DRIFT`. After a possible write the result is `APPLY_RECEIPT_RECOVERY_REQUIRED` or carries the text that the document may have been changed and must be read before a retry. Receipts now have version 2: older servers refuse them, and version 1 receipts for a document write are refused with a request for a new preview. There is no schema change and no new public code; edits and creates without a receipt keep using the current time.

Independent behavioral, security and quality reviews passed at source level. The 74 tests of the change pass on Linux with SQLite; 37 neighboring test paths give the same three failures as before the change, one from the PostgreSQL limit below and two that need a tokenizer download. Known limits: on PostgreSQL, previews still issue no apply receipts; if a document name is removed between preview and apply, the result warns of a possible change although nothing was written; a refused edit is still recorded in the document update log, as before. The full suite was not run. Package verification, live adoption and publication remain pending.

## 2.15.41 source candidate

Research quality analysis recognizes the shipped template's literal bracket defaults and whole instruction lines through the existing SCF rules. A ready research scaffold now produces blockers; populated research, real dates, links, substantive unchecked work and excluded code examples remain valid. The repair retains native scopes, warning locations, ordering and quality overrides. Targeted source checks pass; independent review, distribution verification, live adoption and publication remain pending. Recognition is limited to known template defaults, with no new parser, cache, API or template-file reads during analysis.

## 2.15.40 source candidate

Intermediate fallback descriptor ownership is cleared before close, preventing a close-then-raise error from triggering cleanup against a reused descriptor. A real-descriptor regression preserves the original error and unrelated handle. Coordinated POSIX subprocess guards cover both portalocker and fcntl: held-lock timeout without entry, successful acquisition after release, no overlapping critical sections, and a bypass control that must fail the exclusion assertion. Storage collection includes the existing WAL module and all added guards. Targeted checks pass; deadlines, mechanism order, cadence, WAL format and durability remain unchanged. Windows remains simulated. As of 2026-11-02, independent behavioral and quality reviews, the wheel and source builds with metadata checks, and a clean-room install have passed. Publication and supervised live acceptance are tracked separately and are not claimed here; the historical rejected polling experiment supplies no final performance claim.

## 2.15.39 source candidate

The existing file-lock boundary defines Windows fallback capabilities independently, uses one monotonic acquisition deadline and releases owned resources despite unlock, target-close and replacement-open faults. A failed replacement open cannot close an unrelated descriptor that reused the released slot. Sibling locks, mechanism order, 250ms portalocker/100ms fcntl polling cadence, sandbox checks and three-fsync WAL durability remain intact. Sixty scoped WAL checks pass with simulated Windows coverage; native Windows is not certified. A historical faster-polling experiment was rejected after CPU/retry and retained-history median regressions, with workload confounders recorded; no final speedup, SLO or exactly-once claim follows. Independent review, package verification, live adoption and publication remain pending.

## 2.15.38 source candidate

Document quality analysis reuses its existing parsed frontmatter and avoids unrelated inline parsing when raw inline text cannot contain a code span. Native parsing remains active for code-bearing text; complete scopes, warnings, locations and ordering are preserved. Seven paired component measurements on representative project documents reduced median CPU by 20.93%; 154 scoped checks pass. These are component results: independent review, package verification, publication and live acceptance remain pending. No reminder deadline or fleet latency guarantee follows.

## 2.15.37 source candidate

WAL validation reuses bounded proof across successful cooperative same-process intent/commit interleaving. A validation lineage and committed-ID bound keep duplicate commits, external changes, eviction and failed writes on the authoritative fallback path when proof is insufficient. The existing 32-journal limit, journal/ID format, locks, permissions and three-fsync ordering are preserved. Independent lock contention, external-process scans and ambiguous materialized-fsync replay semantics remain limits. Independent review, distribution verification, live adoption and publication remain pending; no fleet latency or exactly-once guarantee is claimed.

## 2.15.36 source candidate

PostgreSQL project identity migration completes once per successful storage lifecycle, with serialized concurrent first use and retry after failure or cancellation. Close/reopen resets initialization. Warm scoped project reads avoid repeated migration DDL and retain their scoped lookup; legacy backfill, uniqueness and explicit identity repair remain intact. SDK support, public APIs, schemas and durability are unchanged. Independent review, distribution verification, live adoption and publication remain pending. Append lock contention is a separate performance limitation. Earlier maintenance evidence follows unchanged.

## 2.15.35 publication preparation

The WAL append hotfix bounds POSIX validation metadata to 32 journals and eliminates repeated warm history scans. Cold access, external changes, recovery and non-POSIX platforms retain authoritative validation. WAL/ID format, locking, permissions and intent/file/commit fsync ordering are preserved; SDK support, public APIs, schemas and authorization are unchanged.

Worker source checks pass 119 cases. The coordinator reports its 55-check source rerun passing in 8.86s. These are source-only results: independent hotfix reviews, distribution verification, installed/native checks, live adoption and publication remain pending. The `2.15.34` component history below is retained as earlier evidence.

## 2.15.34 candidate status

Entry insertion and metric counting are atomic on SQLite and PostgreSQL. Duplicate IDs preserve rows, counters and metric timestamps; metric-write failures roll back the entry. SQLite cancellation retains worker and connection ownership through cleanup. Independent behavioral and quality reviews passed against real SQLite and isolated PostgreSQL databases.

This candidate combines the reviewed `2.15.30` heartbeat, `2.15.31` SQLite and `2.15.32` test repairs. Heartbeats retain durable bindings; SQLite retains WAL through startup and preserves primary errors/cancellation; regression tests enforce genuine identity/reconnect assertions. Public APIs, schema, dependencies and runtime defaults remain unchanged.

Independent component reviews passed 199, 60 and 15 cases respectively. Combined-candidate, installed/native and publication verification are pending. Component checks do not certify every retained client or the separate 3.x redesign; deployed processes require the host's normal upgrade lifecycle.

### 2.15.32 test component

The three original positive journeys retain their semantic assertions and use genuine reconnect and persistence prerequisites with disposable SQLite. Two additional fault-sensitivity cases require incorrect observed project/activity results to fail; a direct script exits with the pytest result. Production runtime behavior is unchanged.

## Maintenance scope

The `2.15.29` source baseline carries verified-binding recovery after runtime reconstruction, first-call tool-definition loading, nonselecting document metadata updates, atomic PostgreSQL classifier-trigger replacement, and canonical export-policy digest generation. Public arguments and existing storage APIs are unchanged. The planned key-only binding API, migration 008, new receipt guarantees and broader document engine are outside this cut.

Version 2.15.30 stops identity and activity persistence from replaying cached session bindings. Ordinary heartbeat updates preserve the complete binding row, including its timestamp; explicit project selection remains the binding writer. The repair passes 199 scoped source checks, including real SDK auto/legacy calls, sibling isolation, explicit rebind, revocation and deletion. Installed 2.15.30 native and fleet acceptance remains pending; no public argument, API, schema or heartbeat-clock default changes.

Version 2.15.20 corrects doctor module-origin reporting and removes the obsolete onboarding-directory packaging include. The loaded package directory is distinct from the configured project root; canonical skills remain included from `skills/` and the plugin bundles.

Version 2.15.31 completes a nontransactional schema read on the existing SQLite bootstrap keeper so WAL remains attached across helper connections. Activation errors retain their original identity through cursor and connection cleanup; repeated cancellation drains the opening worker and preserves the original cancellation. Helper transactions, readiness ordering, public APIs, schemas, PRAGMAs, durability settings and inherited runtime defaults are unchanged. This candidate is based on 2.15.29.

Controlled historical measurements on the same hardware and genuine fresh empty SQLite stores reduced median setup from 1.879 seconds to 0.265 seconds (7.1x). They do not establish full-suite, 40-minute-command, warm-store or fleet performance. The later failure-only correction measured 0.341 versus 0.361 seconds with host variance; it establishes no additional speedup. The component has 60 independent behavioral passes, with 199 for the carried heartbeat fix. Combined-candidate, installed-package/native-client, fleet and publication checks remain pending.

Version 2.15.29 persists the already-verified session root before classifying a project binding. First binding and cross-repository rebinding can then support immediate reads without a second bind, including clients with no configured default repository. Existing authorization, storage and schema contracts are retained.

Version 2.15.28 runs the existing SQLite project identity preparation before initialization reports readiness, allowing startup catalog discovery before any project fetch or write. Backfill retains populated project keys when only repository identity is missing, preserving binding generations and timestamps across reopen. Existing normalization, collision handling, legacy fallback, schema, recovery and authority checks remain unchanged.

Version 2.15.27 restores regression fixtures using real persisted project bindings before their original session observations. It changes no runtime authority policy.

Version 2.15.26 forwards the existing read_recent priority_sort flag to both result-limiting paths. False and default preserve database recency or existing file source order, while True retains priority ordering; record membership, pagination, metadata and supplementation gates remain unchanged.

Version 2.15.25 keeps one idle, nontransactional SQLite connection open until the existing initialization sequence finishes. Helpers retain their own transactions and commits; WAL, synchronous mode, migration ordering and schema are unchanged. Repeated cancellation drains pending open/close ownership, and configuration failures close returned handles while preserving the primary exception. Lazy initialization retains no pool. Local cold-node timings improve in the retained samples; full-suite, warm and fleet performance remain unproved.

Version 2.15.24 stops treating valid JSON metadata strings as expression syntax. Comparisons such as `payload <=2048 bytes` and `1 > 2` retain their operators without invented backslashes or quotes. Request healing no longer labels these unchanged values as corrections. Log-delimiter handling, existing size bounds and non-JSON fallback rules remain.

Version 2.15.23 preserves literal trailing spaces and tabs inside fenced code across section replacements and frontmatter updates. Prose cleanup and final-newline behavior are retained. Persisted regression checks cover backtick and tilde fences, shorter inner fences, Unicode and actual metadata writes.

Version 2.15.22 corrects the build-backend minimum to setuptools 77.0.3 for its SPDX license metadata.

Version 2.15.21 replaces destructive build-directory cleanup with an isolated tracked-source snapshot. Existing outputs, metadata and source bytes are preserved; same-version output collisions are rejected before effects. Both distributions must pass Twine and the existing private-artifact checks before exclusive publication. The source distribution includes nested Python regression tests and tracked Markdown fixtures, retaining the existing manifest exclusions.

Historical 2.15.29 validation includes real SDK first-bind and cross-repository-rebind cases with SQLite, plus installed-package first-bind and repeated append/read checks against the configured PostgreSQL server profile in both SDK modes. The PostgreSQL checks use no configured default repository, require a resolved verified binding and retain all binding fields without recovery binds. They certify that tested path, not the current candidate; explicit public-profile stdio deployments require separate trusted-runtime-identity verification. Existing server processes need their host's normal restart or reconnect procedure to load an upgrade. Private orchestration configuration, generated agents, templates and runtime state are excluded from the public package.

## Public contract

Treat these as public release truth:

- Shipped package source and manifests:
  - `pyproject.toml`
  - `MANIFEST.in`
  - `src/scribe_mcp/**`
- Public docs and examples:
  - `README.md`
  - `docs/**`
  - `docs/examples/**`
  - `skills/**`

## Runtime truth in public docs

Public docs must keep these runtime truths aligned with current source:

- Postgres is the default storage posture.
- Standalone SQLite is explicit local-only opt-in.
- Remote/client remains internal compatibility only for this release line and is excluded by public-release posture.
- `SCRIBE_REMOTE_URL` is documented as service root; `/health` and `/sse` are distinct paths with different roles.
- Codex projection is documented through `scribe plugins project-codex`.
- Managed-doc hygiene behavior is public release truth: scaffold-aware `quality_check`, grouped `project_health` signals, project-local managed-doc preflight archives, centralized `edit_file` backups, canonical research artifact naming, and stale index-backup cleanup.
- Changelog/version memory behavior is public release truth: project `CHANGELOG.md` is curated source, `.scribe/docs/GLOBAL_CHANGELOG.md` is derived by preview/apply reconciliation, version context is advisory observed evidence, and malformed changelog escaped-newline content is a blocking quality failure.
- Missing current-version changelog coverage is a blocking warning (`SCF_CHANGELOG_CURRENT_VERSION_MISSING`) surfaced by `quality_check`, reminders, and `project_health` quality digests.
- v2.7.1 keeps the fail-closed provenance guard for changelog/global reconciliation, deterministic document topology, metadata scan/repair, quality handoff gates, agent-ready quality-check summaries/actions, bulk managed-doc checks, sanitized downstream export manifests, and governed case-registry closeout for resolved fixes.
- Fast same-binding `set_project` reuse, queryable runtime telemetry, append-entry phase timing, physical/logical reconciliation diagnostics, JSON probe output, same-server root comparison, clean success-path timing logs, and background telemetry drain behavior are public runtime truth for this release line.
- Bug/security case reports are governed repo-root documents; `open_bug`/`open_security` expose follow-up handles and `manage_docs` resolves those reports without dev-plan name guessing.
- Scribe-owned write barriers, owner-only Postgres backup/restore custody, sparse `read_recent` progress-log supplementation, and remote blocking for local operator-only tools are public runtime safety behavior.
- Downstream topology exports are generic publication artifacts. Public Scribe must not hard-code a private retrieval product as the consumer or source of truth.

## Local/operator boundary

Treat these as local/operator-only, not public contract:

- Repo overlays and agent/tooling configuration at repo root
- Local runtime state and logs under `.scribe/**`
- Build output and caches (`build/`, `dist/`, `*.egg-info/`, `__pycache__/`)
- Generated authoring/runtime overlays unless a future exported copy is intentionally tracked as public support material

If a path is workstation-specific or runtime-generated, it is not public guidance.

## Plugin and bridge boundary

Public docs should describe only shipped plugin/bridge surfaces:

- Core runtime/plugin framework in `src/scribe_mcp/bridges/**`

Do not present local manifests, local bridge config, unpromoted generated outputs, or local operator adapters as shipped public surface.

## Practical release check

Before publishing guidance, confirm all referenced files are:

1. Tracked in the repo
2. Part of shipped package/manifests or public docs/examples
3. Not runtime-generated and not workstation-specific

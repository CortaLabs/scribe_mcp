# Release File Map

Updated: **2026-12-29**
Coverage: **2.15.46 bounded repository search maintenance candidate**

The repair changes repository traversal and cancellation in `src/scribe_mcp/tools/search.py`, adds regression coverage to `tests/test_search_tool.py`, and updates the six package, CLI and release metadata files. The tests use private synthetic directories.

### Retained 2.15.41 evidence

The current delta is confined to recognition in `src/scribe_mcp/doc_management/scaffold_quality.py`, its existing `tests/test_manage_docs_scaffold_quality.py` regression module and six package/runtime/release metadata surfaces. Known unfilled research-template defaults produce existing SCF blockers without changing native scope parsing or valid populated content. Targeted source checks pass; independent review, package verification, live adoption and publication remain pending.

### Retained 2.15.40 evidence

The current repair delta stays in the existing file_lock boundary, WAL test module and six metadata surfaces. Ownership is relinquished before intermediate close, with real descriptor-reuse/error protection and coordinated POSIX portalocker/fcntl process exclusion guards. Storage collection includes the guards; prior functions and WAL-through-EOF source remain. Targeted checks pass. No new dependency, protocol, polling or durability change; no final speedup or native Windows claim. As of 2026-11-02, independent behavioral and quality reviews, the wheel and source builds with metadata checks, and a clean-room install have passed. Publication and supervised live acceptance are tracked separately and are not claimed here.

### Retained 2.15.39 evidence

The current delta is confined to the imports and existing `file_lock` region in `src/scribe_mcp/utils/files.py`, added guards and canonical fixture in `tests/test_wal_append.py`, and six package/runtime/release metadata surfaces. It repairs fallback capabilities, shared deadline and resource/descriptor-reuse cleanup; the WAL implementation and subsequent source bytes are unchanged. Sixty scoped source checks pass. The historical faster-polling experiment was rejected; final polling cadence is retained and no speedup/SLO or native Windows claim is made. Independent review, package verification, live adoption and publication remain pending.

### Retained 2.15.38 evidence

The current delta is confined to `src/scribe_mcp/doc_management/scaffold_quality.py`, `src/scribe_mcp/doc_management/quality/scopes.py`, their two regression modules and six package/runtime/release metadata surfaces. Full scope, context and warning parity and component CPU benefit are verified. Independent review, package verification, live adoption and publication remain pending; no reminder deadline or fleet latency guarantee follows.

### Retained 2.15.37 evidence

The current delta is confined to existing WAL validation metadata, its regression coverage and six release surfaces. Bounded lineage and commit evidence avoid proven cooperative interleaving rescans while retaining authoritative fallbacks and the 32-journal limit. Journal format, locks, permissions, durability and SDK support are retained. Independent review, package verification, live adoption and publication remain pending. Lock contention and external-process scan costs remain limitations.

### Retained 2.15.36 evidence

The maintenance delta is confined to PostgreSQL identity initialization and its regression coverage. Successful setup is reused per storage lifecycle; concurrent first use, retry and reopen remain safe. Public APIs, schemas, SDK support and durability are unchanged. Independent review, package verification, live adoption and publication remain pending. Historical `2.15.35` evidence below remains attributed to that release; append lock contention is a separate limitation.

## Table of contents

- [How to use this map](#how-to-use-this-map)
- [Public contract anchors](#public-contract-anchors)
- [Shipped package source](#shipped-package-source)
- [Public support material](#public-support-material)
- [Public skills](#public-skills)
- [Local/operator-only paths](#localoperator-only-paths)
- [Generated output](#generated-output)

## How to use this map

| Classification | Meaning |
| --- | --- |
| Public contract | Files that define what users should install, run, and read. |
| Shipped package source | Tracked source/manifests that feed release artifacts. |
| Public support material | Tracked docs/examples that are safe to reference publicly. |
| Local/operator-only | Workstation/runtime state; not part of release contract. |
| Generated output | Build/cache artifacts; never source of truth. |

## Public contract anchors

| Path | Classification | Notes |
| --- | --- | --- |
| `README.md` | Public contract | Primary public overview. |
| `pyproject.toml` | Public contract / shipped manifest | Defines candidate `scribe-mcp==2.15.46`, Python `>=3.11`, MCP SDK support `>=2.0.0,<3.0`, and CLI scripts. It carries the 2.11.1 hollow-`append_entry` rejection. The historical SDK migration candidate is `mcp==2.0.0` with `mcp-types==2.0.0` and `httpx2==2.5.0`; the modern wire default is `2026-07-28`. Named legacy compatibility is limited to `mcp==1.26.0`, protocol `2025-11-25`, handshake stdio, and retained `/sse` plus `/messages/`, with no automatic downgrade. |
| `MANIFEST.in` | Public contract / shipped manifest | Controls packaged data. |
| `LICENSE` | Public contract | License terms. |
| `docs/COMPATIBILITY_MATRIX.md` | Public contract | Baseline compatibility decision for this wave. |
| `docs/TOUR.md` | Public contract | Product tour and first-run artifact story. |
| `docs/DOCUMENT_TOPOLOGY.md` | Public contract | Document topology, lifecycle, scan/repair, handoff, and downstream export contract. |
| `docs/RELEASE_SURFACE.md` | Public contract | Public vs local boundary policy. |
| `docs/RELEASE_FILE_MAP.md` | Public contract | This map. |

## Shipped package source

### Core package (`scribe-mcp`)

| Path | Classification | Notes |
| --- | --- | --- |
| `src/scribe_mcp/__main__.py` | Shipped package source | CLI/server entry target. |
| `src/scribe_mcp/server.py` | Shipped package source | Core server runtime. |
| `src/scribe_mcp/server_sse.py` | Shipped package source | SSE entry path. |
| `src/scribe_mcp/tools/**` | Shipped package source | Tool implementations. |
| `src/scribe_mcp/storage/**` | Shipped package source | Storage backends. |
| `src/scribe_mcp/state/**` | Shipped package source | Session state and explicit project selection; identity/activity persistence preserves selected binding rows. |
| `src/scribe_mcp/doc_management/**` | Shipped package source | Document management runtime. |
| `src/scribe_mcp/bridges/**` | Shipped package source | Bridge/plugin runtime framework. |
| `src/scribe_mcp/config/**` | Shipped package source | Runtime settings and config helpers. |
| `src/scribe_mcp/plugins_bundle/**` | Shipped package source | Plugin bundles (Claude + Codex, including hidden `.claude-plugin`/`.codex-plugin` manifests) vendored into the wheel via package-data as of 2.8.0. `config/paths.py:resolve_codex_plugin_root()` prefers this packaged bundle so plugin projection works from a plain `pip install scribe-mcp`; `config/paths.py:onboarding_skill_path()` points at the shipped Codex `/scribe-onboarding` skill in this bundle. |

## Versioning contract

| Rule | Why it exists |
| --- | --- |
| Release-bound pushes to `main` must include a fresh package version in `pyproject.toml`. | A main merge and package publication require separate verification; a merge does not prove that PyPI received the artifact. |
| Compatibility docs must be updated in the same change as the version bump. | Prevents repo docs from lagging the published package contract. |
| Changelog/version-memory behavior must be documented with the release bump. | Project `CHANGELOG.md`, derived global reconciliation, and version-context warnings are user-visible governance behavior. |
| Missing accepted coverage for the current `pyproject.toml` version is release-blocking. | `SCF_CHANGELOG_CURRENT_VERSION_MISSING` appears via `quality_check`, reminders, and `project_health` until managed changelog coverage and reconciliation proof are complete. |

The six package/documentation surfaces prepare candidate `2.15.35`, carrying the historical `2.15.34` component evidence. The WAL hotfix bounds POSIX validation metadata to 32 journals, eliminating repeated warm scans while retaining authoritative cold/external/recovery/non-POSIX validation. Format, durability, SDK, API, schema and authorization contracts are unchanged. Worker source checks pass 119 cases; the coordinator reports 55 source checks passing in 8.86s. Independent hotfix reviews, package verification, live adoption and publication remain pending. Private CI configuration and its copied environment are local-only and excluded from publication. Consumer integrations are packaged and versioned separately.

## Public support material

| Path | Classification | Notes |
| --- | --- | --- |
| `docs/**` | Public support material | User-facing docs and guides. |
| `docs/examples/**` | Public support material | Public example configs and snippets. |
| `skills/**` | Public support material | Public skills copied from generated output when intentionally promoted. |
| `tests/**` | Public support material | Verification material (not runtime state). |
| `deploy/**` | Public support material | Deployment references. |

## Public skills

| Path | Classification | Notes |
| --- | --- | --- |
| `skills/scribe-integration/SKILL.md` | Public support material | Public copy of the generated Scribe integration skill. In 2.8.0 this skill was completed to cover the full ~28-tool surface. The template source is not published here. |
| `src/scribe_mcp/plugins_bundle/*/skills/scribe-onboarding/SKILL.md` | Shipped package source | Lean onboarding/install skill shipped inside the Claude/Codex plugin bundles. Broad usage coverage belongs in `scribe-integration` plus repo docs, not a second package-onboarding tree. |

## Local/operator-only paths

| Path | Classification | Notes |
| --- | --- | --- |
| `.scribe/**` | Local/operator-only | Local runtime state, logs, and data. |
| Repo-root operator overlays/config files | Local/operator-only | Workstation convenience; not public contract. |
| Agent/tooling workspace directories | Local/operator-only | Local authoring/runtime aids only. |
| Generated authoring/runtime overlays | Local/operator-only / generated | Not public Scribe release truth unless a future exported copy is deliberately tracked. |

## Generated output

| Path | Classification | Notes |
| --- | --- | --- |
| `build/**` | Generated output | Local build artifacts. |
| `dist/**` | Generated output | Local wheel/sdist output. |
| `*.egg-info/**` | Generated output | Package metadata artifacts. |
| `__pycache__/**` | Generated output | Python bytecode cache. |
| `.pytest_cache/**` | Generated output | Test cache. |
| `.coverage` | Generated output | Local coverage output. |

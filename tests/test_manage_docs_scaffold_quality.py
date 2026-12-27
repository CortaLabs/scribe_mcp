from pathlib import Path

import pytest
from markdown_it import MarkdownIt

from scribe_mcp.doc_management import scaffold_quality
from scribe_mcp.doc_management.quality import context as quality_context
from scribe_mcp.doc_management.quality.scopes import MarkdownItScopeProvider
from scribe_mcp.doc_management.scaffold_quality import analyze_scaffold_quality, collect_managed_doc_quality_warnings


pytestmark = pytest.mark.usefixtures("test_agent")


def _codes(warnings):
    return {w["code"] for w in warnings}


@pytest.fixture
def ready_research_scaffold(tmp_path):
    # Render the public shipped template; never use a private research report.
    from scribe_mcp.template_engine import Jinja2TemplateEngine

    return "---\nstatus: ready\n---\n" + Jinja2TemplateEngine(project_root=tmp_path, project_name="research-probe").render_template(
        "documents/RESEARCH_REPORT_TEMPLATE.md", metadata={"status": "ready"}, strict=True
    )


@pytest.mark.regression
def test_ready_public_research_scaffold_blocks_analysis_and_readiness(ready_research_scaffold, tmp_path):
    from scribe_mcp.readiness import collect_managed_doc_quality_state

    warnings = analyze_scaffold_quality(text=ready_research_scaffold, doc_name="RESEARCH_PROBE")
    assert {"SCF_PLACEHOLDER_BRACKET", "SCF_TEMPLATE_PROSE", "SCF_FRONTMATTER_MISMATCH"} <= _codes(warnings)
    doc = tmp_path / "RESEARCH_PROBE.md"
    doc.write_text(ready_research_scaffold, encoding="utf-8")
    state = collect_managed_doc_quality_state({"name": "research-probe", "root": str(tmp_path), "docs": {"RESEARCH_PROBE": str(doc)}})
    assert state["status"] == "blocked"
    assert state["readiness_blocker_count"] >= 3


@pytest.mark.regression
@pytest.mark.parametrize("token", [
    "Describe the primary research goal", "List critical conclusions or risks",
    "YYYY-MM-DD — YYYY-MM-DD", "Describe the finding",
    "Link to logs, code references, or experiments", "Link to supporting material",
    "Link to diagrams, ADRs, whitepapers, or related documents", "List supporting artifacts or datasets",
])
def test_public_research_placeholder_locations_and_readiness(token):
    body = f"# Research\n\n- **Evidence:** [{token}]\n"
    warnings = analyze_scaffold_quality(text="---\nstatus: ready\n---\n" + body, doc_name="RESEARCH_PROBE")
    placeholder = next(w for w in warnings if w["code"] == "SCF_PLACEHOLDER_BRACKET")
    assert placeholder["location"] == {"line": 3, "column": 17}
    assert placeholder["excerpt"] == body.splitlines()[2]
    assert placeholder["blocking"] is True
    assert "SCF_FRONTMATTER_MISMATCH" in _codes(warnings)


@pytest.mark.regression
@pytest.mark.parametrize("prompt", [
    "Identify the focus areas explored during research.",
    "Document assumptions, dependencies, or limitations that shaped the research.",
    "Capture supporting observations or open follow-ups.",
    "List relevant code paths, abstractions, or anti-patterns uncovered.",
    "Summarise dependencies across services, databases, or external APIs.",
    "Document technical or product risks discovered and mitigation ideas.",
    "List concrete follow-up tasks for the team.",
    "Highlight strategic improvements informed by the research.",
])
def test_public_research_instruction_without_brackets_blocks(prompt):
    body = f"# Research\n\n- [ ] {prompt}\n"
    warnings = analyze_scaffold_quality(text="---\nstatus: ready\n---\n" + body, doc_name="RESEARCH_PROBE")
    warning = next(w for w in warnings if w["code"] == "SCF_TEMPLATE_PROSE")
    assert warning["location"]["line"] == 3
    assert warning["blocking"] is True
    assert "SCF_FRONTMATTER_MISMATCH" in _codes(warnings)


@pytest.mark.regression
@pytest.mark.parametrize("wrap", [
    lambda s: f"> {s}\n", lambda s: f"`{s}`\n",
    lambda s: f"~~~md\n{s}\n~~~\n", lambda s: f"    {s}\n",
    lambda s: f"````md\n```md\n{s}\n```\n````\n",
])
def test_research_scaffold_examples_stay_excluded_but_later_residue_warns(wrap):
    sample = "[Describe the finding]\nList concrete follow-up tasks for the team."
    excluded = "".join(wrap(line) for line in sample.splitlines())
    assert not analyze_scaffold_quality(text="---\nstatus: ready\n---\n" + excluded, doc_name="RESEARCH_PROBE")
    warnings = analyze_scaffold_quality(text=excluded + "\n" + sample, doc_name="RESEARCH_PROBE")
    assert {"SCF_PLACEHOLDER_BRACKET", "SCF_TEMPLATE_PROSE"} <= _codes(warnings)


@pytest.mark.regression
def test_populated_research_dates_links_data_and_unchecked_work_remain_valid():
    text = """---
status: ready
---
# Research
**Investigation Window:** [2026-10-01 — 2026-11-02]
- **Summary:** The parser preserves source offsets across fenced examples.
- **Evidence:** [Link to supporting material](https://example.org/evidence)
- [ ] Check native platform behavior during the next release.
| field | data |
| --- | --- |
| selector | [data-theme] |
The instruction says to identify the focus areas explored during research.
"""
    assert not analyze_scaffold_quality(text=text, doc_name="RESEARCH_PROBE")


@pytest.mark.regression
def test_research_scaffold_existing_override_semantics():
    warnings = analyze_scaffold_quality(text="List concrete follow-up tasks for the team.\n", metadata={"quality": {
        "severity_overrides": {"SCF_TEMPLATE_PROSE": "info"}, "blocking_overrides": {"SCF_TEMPLATE_PROSE": False},
    }})
    assert len(warnings) == 1
    assert warnings[0]["severity"] == "info"
    assert warnings[0]["blocking"] is False
    suppressed = analyze_scaffold_quality(text="List concrete follow-up tasks for the team.\n", metadata={"quality": {
        "suppressions": {"SCF_TEMPLATE_PROSE": "intentional example"},
    }})
    assert suppressed[0]["suppression_reason"] == "suppression_ignored_for_integrity_blocker"
    assert suppressed[0]["blocking"] is True
    assert not analyze_scaffold_quality(text="List concrete follow-up tasks for the team.\n", metadata={"quality": {"enabled_codes": []}})


@pytest.mark.regression
@pytest.mark.asyncio
async def test_public_research_scaffold_normal_quality_path(ready_research_scaffold, tmp_path):
    from scribe_mcp.state import StateManager
    from scribe_mcp.tools.manage_docs import manage_docs
    from test_manage_docs_quality_check import _isolated_server, _seed_runtime_session

    doc = tmp_path / "RESEARCH_PROBE.md"
    doc.write_text(ready_research_scaffold, encoding="utf-8")
    project = {"name": "research-probe", "root": str(tmp_path), "docs": {"RESEARCH_PROBE": str(doc)}}
    state = StateManager(path=tmp_path / "state.json")
    await state.set_current_project(project["name"], project)
    await _seed_runtime_session(state, "research-scaffold-session", str(tmp_path))
    with _isolated_server(state, project_root=tmp_path, session_id="research-scaffold-session"):
        result = await manage_docs(action="quality_check", doc_name="RESEARCH_PROBE", dry_run=True)
    assert result["ok"] is True
    assert result["summary"]["has_blockers"] is True
    assert result["readiness_blockers"]
    warning = next(w for w in result["warnings"] if w["code"] == "SCF_PLACEHOLDER_BRACKET")
    assert warning["location_basis"] == "body_relative"
    assert warning["file_location"]["line"] == warning["location"]["line"] + 3
    assert doc.read_text(encoding="utf-8") == ready_research_scaffold


@pytest.mark.regression
def test_fully_populated_public_research_template_is_clean(tmp_path):
    from scribe_mcp.template_engine import Jinja2TemplateEngine

    metadata = {"status": "ready", "objective": "Verify parser offsets", "key_takeaways": ["Native scopes match."],
                "window": "2026-10-01 — 2026-11-02", "focus_areas": ["Source offsets"],
                "constraints": ["Offline execution"], "additional_notes": ["No native platform claim"],
                "code_patterns": ["Shared context"], "system_interactions": ["Readiness consumes SCF warnings"],
                "risks": ["Check native platform behavior next release"], "next_steps": ["Inspect the next release"],
                "long_term_opportunities": ["Keep one parser"], "references": "[Evidence](https://example.org/evidence)",
                "attachments": "No attachments"}
    for number in (1, 2):
        metadata[f"finding_{number}"] = {"summary": "Source offsets are body relative.", "evidence": "[Evidence](https://example.org/evidence)"}
    text = "---\nstatus: ready\n---\n" + Jinja2TemplateEngine(project_root=tmp_path, project_name="research-probe").render_template(
        "documents/RESEARCH_REPORT_TEMPLATE.md", metadata=metadata, strict=True)
    assert not analyze_scaffold_quality(text=text, doc_name="RESEARCH_PROBE")


@pytest.mark.regression
@pytest.mark.parametrize("header", ["", "---\nstatus: ready\n---\n", "---\nstatus: [broken\n---\n"])
@pytest.mark.parametrize("body", [
    "# Ready\n\n[fill this section]\nfailed write residue\n",
    "> [fill this section]\n\n`[fill this section]`\n\n~~~\nfailed write residue\n~~~\n",
    "# Complete\n\n- [ ] Pending\n\n    [fill this section]\n",
])
def test_quality_reuses_single_frontmatter_parse_with_exact_warning_parity(monkeypatch, header, body):
    text = header + body
    metadata = {"quality": {"severity_overrides": {"SCF_FAILED_WRITE_RESIDUE": "info"}}}
    original_builder = scaffold_quality.DocumentContextBuilder
    native = MarkdownItScopeProvider()
    native._md = MarkdownIt("commonmark")

    def outcome():
        try:
            return scaffold_quality.analyze_scaffold_quality(text=text, metadata=metadata, doc_name="CHECKLIST")
        except ValueError as exc:
            return type(exc), str(exc)

    with monkeypatch.context() as oracle:
        oracle.setattr(scaffold_quality, "DocumentContextBuilder", lambda: original_builder(native))
        expected = outcome()
    original = quality_context.parse_frontmatter
    calls = []

    def observed(value):
        calls.append(value)
        return original(value)

    monkeypatch.setattr(quality_context, "parse_frontmatter", observed)
    monkeypatch.setattr(scaffold_quality, "parse_frontmatter", observed)
    actual = outcome()
    assert actual == expected
    assert calls == [text]


def test_scaffold_quality_emits_authoritative_codes_and_payload_shape():
    text = """---
status: complete
---
# Findings
| finding |
| |

[fill this section]
## Appendix
TODO: add references
"""
    warnings = analyze_scaffold_quality(text=text, doc_name="ARCHITECTURE_GUIDE")
    codes = _codes(warnings)
    assert "SCF_PLACEHOLDER_BRACKET" in codes
    assert "SCF_EMPTY_FINDING" in codes
    assert "SCF_UNFILLED_APPENDIX" in codes
    assert "SCF_TODO_ONLY_SECTION" in codes
    assert "SCF_FRONTMATTER_MISMATCH" in codes
    sample = warnings[0]
    for key in ("code", "severity", "blocking", "location", "message", "suggested_repair"):
        assert key in sample


def test_scaffold_quality_suppresses_quoted_and_codefence_examples():
    text = """---
status: in_progress
---
> [example placeholder]
```md
[example in code fence]
```
"""
    warnings = analyze_scaffold_quality(text=text, doc_name="SPEC")
    assert "SCF_PLACEHOLDER_BRACKET" not in _codes(warnings)


def test_nonblocking_code_catalog_defaults_present():
    from scribe_mcp.doc_management.scaffold_quality import DEFAULT_WARNING_POLICIES
    for code in ["SCF_INDEX_STALE", "SCF_INDEX_MISSING", "SCF_DOC_UNINDEXED", "SCF_NONCANONICAL_LOCATION", "SCF_TRAILING_WHITESPACE"]:
        assert code in DEFAULT_WARNING_POLICIES
        assert DEFAULT_WARNING_POLICIES[code]["blocking"] is False


def test_trailing_whitespace_emits_quality_warning():
    text = (
        "---\n"
        "status: in_progress\n"
        "---\n"
        "Line with trailing space" + " " + "\n"
        "Clean line\n"
    )
    warnings = analyze_scaffold_quality(text=text, doc_name="SPEC")
    assert "SCF_TRAILING_WHITESPACE" in _codes(warnings)


def test_template_prose_scaffold_phrase_triggers():
    text = """---
status: in_progress
---
Please replace this with implementation-specific evidence.
"""
    warnings = analyze_scaffold_quality(text=text, doc_name="PHASE_PLAN")
    assert "SCF_TEMPLATE_PROSE" in _codes(warnings)


def test_log_template_only_triggers_for_ready_log_shell():
    text = """---
status: complete
---
# Progress Log
## Entries
"""
    warnings = analyze_scaffold_quality(text=text, doc_name="PROGRESS_LOG")
    assert "SCF_LOG_TEMPLATE_ONLY" in _codes(warnings)


def test_proof_and_out_of_scope_labels_are_not_template_prose():
    text = """---
status: in_progress
---
Proof: command output attached below.
Out of Scope: reminder scheduler and quality_check action.
"""
    warnings = analyze_scaffold_quality(text=text, doc_name="CHECKLIST")
    assert "SCF_TEMPLATE_PROSE" not in _codes(warnings)


def test_todo_readiness_behavior():
    in_progress_text = """---
status: in_progress
---
TODO: flesh this section out later.
"""
    ready_text = """---
status: complete
---
TODO: flesh this section out later.
"""
    in_progress_warnings = analyze_scaffold_quality(text=in_progress_text, doc_name="SPEC")
    ready_warnings = analyze_scaffold_quality(text=ready_text, doc_name="SPEC")
    assert "SCF_TODO_ONLY_SECTION" not in _codes(in_progress_warnings)
    assert "SCF_TODO_ONLY_SECTION" in _codes(ready_warnings)


def test_anchor_comments_and_headings_do_not_trigger_placeholder():
    text = """---
status: in_progress
---
<!-- id: p2-scaffold-analyzer -->
# [Title Placeholder]
"""
    warnings = analyze_scaffold_quality(text=text, doc_name="CHECKLIST")
    assert "SCF_PLACEHOLDER_BRACKET" not in _codes(warnings)


def test_authored_markdown_literals_do_not_trigger_placeholder_brackets():
    text = """---
status: in_progress
---
- [x] Completed quality gate
[Package 2.1 plan](./PHASE_PLAN.md)
[✅] [2026-05-05 02:23:44 UTC] [Agent: Forge] [Project: X] Completed analyzer refactor
"""
    warnings = analyze_scaffold_quality(text=text, doc_name="CHECKLIST")
    assert "SCF_PLACEHOLDER_BRACKET" not in _codes(warnings)


def test_authored_placeholders_still_trigger_blocking_warning():
    text = """---
status: in_progress
---
Please review [fill this section] before final approval.
"""
    warnings = analyze_scaffold_quality(text=text, doc_name="CHECKLIST")
    codes = _codes(warnings)
    assert "SCF_PLACEHOLDER_BRACKET" in codes
    placeholder = next(w for w in warnings if w["code"] == "SCF_PLACEHOLDER_BRACKET")
    assert placeholder["blocking"] is True


def test_mixed_markdown_link_and_placeholder_still_warns_for_placeholder():
    text = """---
status: in_progress
---
See [Spec](./SPEC.md) and then [fill this section].
"""
    warnings = analyze_scaffold_quality(text=text, doc_name="CHECKLIST")
    codes = _codes(warnings)
    assert "SCF_PLACEHOLDER_BRACKET" in codes
    placeholder_warning = next(w for w in warnings if w["code"] == "SCF_PLACEHOLDER_BRACKET")
    assert placeholder_warning["excerpt"] == "See [Spec](./SPEC.md) and then [fill this section]."


def test_ready_status_with_bracket_placeholder_emits_mismatch_and_placeholder():
    text = """---
status: complete
---
[fill this section]
"""
    warnings = analyze_scaffold_quality(text=text, doc_name="ARCHITECTURE_GUIDE")
    codes = _codes(warnings)
    assert "SCF_PLACEHOLDER_BRACKET" in codes
    assert "SCF_FRONTMATTER_MISMATCH" in codes


def test_bullet_bracket_placeholder_is_not_suppressed_as_checklist_marker():
    text = """---
status: in_progress
---
- [fill this section]
"""
    warnings = analyze_scaffold_quality(text=text, doc_name="CHECKLIST")
    assert "SCF_PLACEHOLDER_BRACKET" in _codes(warnings)


def test_noncanonical_warning_for_nested_research_path_is_actionable(tmp_path: Path):
    docs_dir = tmp_path / "docs"
    research_dir = docs_dir / "research"
    nested = research_dir / "wave_1"
    nested.mkdir(parents=True)
    (research_dir / "INDEX.md").write_text("# Index\n", encoding="utf-8")
    changed = nested / "RESEARCH_NOTE.md"
    changed.write_text("# Note\n", encoding="utf-8")

    warnings = collect_managed_doc_quality_warnings(
        text=changed.read_text(encoding="utf-8"),
        doc_name="RESEARCH_NOTE",
        path=changed,
        project={"docs_dir": str(docs_dir)},
    )
    noncanonical = [w for w in warnings if w.get("code") == "SCF_NONCANONICAL_LOCATION"]
    assert noncanonical
    assert "not in canonical flat research placement" in str(noncanonical[0].get("message"))


def test_lifecycle_mismatch_body_ready_with_frontmatter_draft_blocks():
    text = """---
status: draft
---
Status: ready
"""
    warnings = analyze_scaffold_quality(text=text, doc_name="SPEC")
    codes = _codes(warnings)
    assert "SCF_LIFECYCLE_STATUS_MISMATCH" in codes


def test_lifecycle_mismatch_body_blocked_with_frontmatter_ready_blocks():
    text = """---
status: ready
---
Status: blocked
"""
    warnings = analyze_scaffold_quality(text=text, doc_name="SPEC")
    codes = _codes(warnings)
    assert "SCF_LIFECYCLE_STATUS_MISMATCH" in codes


def test_lifecycle_mismatch_false_positive_guards_for_prose_quotes_and_fences():
    text = """---
status: draft
---
ready for discussion
> Status: ready
```md
Status: blocked
```
"""
    warnings = analyze_scaffold_quality(text=text, doc_name="SPEC")
    assert "SCF_LIFECYCLE_STATUS_MISMATCH" not in _codes(warnings)


def test_nested_fenced_placeholder_does_not_trigger_false_positive():
    text = """---
status: in_progress
---
````md
```md
[fill this section]
```
````
"""
    warnings = analyze_scaffold_quality(text=text, doc_name="CHECKLIST")
    assert "SCF_PLACEHOLDER_BRACKET" not in _codes(warnings)


def test_inline_code_placeholder_example_is_suppressed():
    text = """---
status: in_progress
---
Use `[fill this section]` as a literal syntax example in docs.
"""
    warnings = analyze_scaffold_quality(text=text, doc_name="CHECKLIST")
    assert "SCF_PLACEHOLDER_BRACKET" not in _codes(warnings)


def test_indented_code_placeholder_example_is_suppressed():
    text = """---
status: in_progress
---
    [fill this section]
"""
    warnings = analyze_scaffold_quality(text=text, doc_name="CHECKLIST")
    assert "SCF_PLACEHOLDER_BRACKET" not in _codes(warnings)


def test_table_content_with_brackets_does_not_trigger_placeholder_false_positive():
    text = """---
status: in_progress
---
| field | example |
| --- | --- |
| token | [abc-123] |
"""
    warnings = analyze_scaffold_quality(text=text, doc_name="CHECKLIST")
    assert "SCF_PLACEHOLDER_BRACKET" not in _codes(warnings)


def test_css_attribute_selector_brackets_do_not_trigger_placeholder_false_positive():
    text = """---
status: in_progress
---
Use the selector [data-theme] for theme scoping.
Viewport baseline is 1440x900.
"""
    warnings = analyze_scaffold_quality(text=text, doc_name="CHECKLIST")
    assert "SCF_PLACEHOLDER_BRACKET" not in _codes(warnings)


def test_obvious_placeholder_brackets_still_trigger_blocker_codes():
    text = """---
status: in_progress
---
Resolve [TODO], [TBD], [placeholder], and [insert implementation details] before handoff.
"""
    warnings = analyze_scaffold_quality(text=text, doc_name="CHECKLIST")
    assert "SCF_PLACEHOLDER_BRACKET" in _codes(warnings)


def test_mixed_markdown_torture_ignores_code_scopes_but_keeps_real_prose_warnings():
    text = """---
status: complete
---
````md
```md
TODO: inside nested fence should be ignored
[fill this section]
```
````

- list wrapper:
  ~~~md
  [fill this section]
  ~~~

Inline literal: `[fill this section]` and `TODO: ignored`

| item | sample |
| --- | --- |
| x | [abc-123] |

    TODO: indented code ignored
    [fill this section]

TODO: real prose warning
Status: blocked
"""
    warnings = analyze_scaffold_quality(text=text, doc_name="CHECKLIST")
    codes = _codes(warnings)
    assert "SCF_PLACEHOLDER_BRACKET" not in codes
    assert "SCF_TODO_ONLY_SECTION" in codes
    assert "SCF_LIFECYCLE_STATUS_MISMATCH" in codes

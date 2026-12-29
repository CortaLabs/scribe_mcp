"""Tests for tools/search.py Phase 2 features: context lines, multiline, binary detection."""

import asyncio
import importlib
import re
import tempfile
import textwrap
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

# Import internals directly for unit testing
from scribe_mcp.tools.search import (
    Match,
    FileResult,
    TraversalStats,
    _iterate_files,
    _is_binary_content,
    _is_binary_extension,
    _search_file,
    _search_file_multiline,
    _build_structured_result,
    _format_search_readable,
    _truncate_line,
    MAX_LINE_LENGTH,
)

search_module = importlib.import_module("scribe_mcp.tools.search")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def sample_file(tmp_path):
    """Create a sample Python file for testing."""
    content = textwrap.dedent("""\
        import os
        import sys

        def hello():
            print("hello world")

        def goodbye():
            print("goodbye world")

        class MyClass:
            def method_one(self):
                return 1

            def method_two(self):
                return 2

        if __name__ == "__main__":
            hello()
            goodbye()
    """)
    f = tmp_path / "sample.py"
    f.write_text(content)
    return f


@pytest.fixture
def binary_file(tmp_path):
    """Create a file with null bytes (binary content)."""
    f = tmp_path / "binary.dat"
    f.write_bytes(b"header\x00\x01\x02binary content\x00")
    return f


@pytest.fixture
def text_file_no_nulls(tmp_path):
    """Create a plain text file without null bytes."""
    f = tmp_path / "plain.txt"
    f.write_text("just plain text\nno nulls here\n")
    return f


# ---------------------------------------------------------------------------
# Task 2.1: Context Lines
# ---------------------------------------------------------------------------

class TestContextLines:
    def test_no_context(self, sample_file):
        """Without context, matches have empty context lists."""
        pat = re.compile(r"def hello")
        matches = _search_file(sample_file, pat, before=0, after=0)
        assert len(matches) == 1
        assert matches[0].line_number == 4
        assert matches[0].context_before == []
        assert matches[0].context_after == []

    def test_before_context(self, sample_file):
        """Before context returns N lines before the match."""
        pat = re.compile(r"def hello")
        matches = _search_file(sample_file, pat, before=2, after=0)
        assert len(matches) == 1
        m = matches[0]
        assert m.line_number == 4
        assert len(m.context_before) == 2
        # Lines 2 and 3 (import sys, empty line)
        assert "import sys" in m.context_before[0]
        assert m.context_after == []

    def test_after_context(self, sample_file):
        """After context returns N lines after the match."""
        pat = re.compile(r"def hello")
        matches = _search_file(sample_file, pat, before=0, after=2)
        assert len(matches) == 1
        m = matches[0]
        assert len(m.context_after) == 2
        assert 'print("hello world")' in m.context_after[0]

    def test_both_context(self, sample_file):
        """Both before and after context."""
        pat = re.compile(r"def goodbye")
        matches = _search_file(sample_file, pat, before=1, after=1)
        assert len(matches) == 1
        m = matches[0]
        assert len(m.context_before) == 1
        assert len(m.context_after) == 1

    def test_context_at_file_start(self, sample_file):
        """Context at start of file doesn't underflow."""
        pat = re.compile(r"import os")
        matches = _search_file(sample_file, pat, before=5, after=0)
        assert len(matches) == 1
        assert matches[0].context_before == []  # Line 1, no lines before

    def test_context_at_file_end(self, sample_file):
        """Context at end of file doesn't overflow."""
        pat = re.compile(r"if __name__")
        matches = _search_file(sample_file, pat, before=0, after=10)
        assert len(matches) == 1
        # Should get however many lines are left (2: hello() and goodbye()), not crash
        assert len(matches[0].context_after) <= 10
        assert len(matches[0].context_after) >= 1

    def test_multiple_matches_with_context(self, sample_file):
        """Multiple matches each get their own context."""
        pat = re.compile(r"def \w+")
        matches = _search_file(sample_file, pat, before=1, after=1)
        assert len(matches) >= 3  # hello, goodbye, method_one, method_two
        for m in matches:
            # Each match should have context (except possibly first/last)
            assert isinstance(m.context_before, list)
            assert isinstance(m.context_after, list)


# ---------------------------------------------------------------------------
# Task 2.2: Multiline Search
# ---------------------------------------------------------------------------

class TestMultilineSearch:
    def test_multiline_pattern(self, tmp_path):
        """Pattern spanning multiple lines."""
        content = "def foo():\n    return 42\n\ndef bar():\n    return 99\n"
        f = tmp_path / "multi.py"
        f.write_text(content)

        pat = re.compile(r"def foo\(\):\n\s+return 42", re.DOTALL | re.MULTILINE)
        matches = _search_file_multiline(f, pat)
        assert len(matches) == 1
        assert matches[0].line_number == 1
        assert "+1 lines" in matches[0].line  # indicates multi-line match

    def test_multiline_single_line_match(self, tmp_path):
        """Multiline search still works for single-line patterns."""
        content = "hello\nworld\nfoo\n"
        f = tmp_path / "simple.txt"
        f.write_text(content)

        pat = re.compile(r"world")
        matches = _search_file_multiline(f, pat)
        assert len(matches) == 1
        assert matches[0].line_number == 2
        assert matches[0].line == "world"

    def test_multiline_max_matches(self, tmp_path):
        """Multiline search respects max_matches."""
        content = "a\nb\nc\nd\ne\n"
        f = tmp_path / "letters.txt"
        f.write_text(content)

        pat = re.compile(r"\w")
        matches = _search_file_multiline(f, pat, max_matches=2)
        assert len(matches) == 2

    def test_multiline_no_match(self, tmp_path):
        """No matches returns empty list."""
        f = tmp_path / "empty_match.txt"
        f.write_text("nothing here\n")

        pat = re.compile(r"class\s+\w+.*:\n.*def", re.DOTALL | re.MULTILINE)
        matches = _search_file_multiline(f, pat)
        assert matches == []


# ---------------------------------------------------------------------------
# Task 2.3: Binary Detection
# ---------------------------------------------------------------------------

class TestBinaryDetection:
    def test_binary_content_detected(self, binary_file):
        assert _is_binary_content(binary_file) is True

    def test_text_not_detected_as_binary(self, text_file_no_nulls):
        assert _is_binary_content(text_file_no_nulls) is False

    def test_binary_extension(self):
        assert _is_binary_extension(Path("image.png")) is True
        assert _is_binary_extension(Path("code.py")) is False
        assert _is_binary_extension(Path("data.sqlite")) is True

    def test_nonexistent_file(self, tmp_path):
        """Non-existent file returns False (not binary)."""
        assert _is_binary_content(tmp_path / "nope.txt") is False


# ---------------------------------------------------------------------------
# TraversalStats
# ---------------------------------------------------------------------------

class TestTraversalStats:
    def test_skip_stats_in_structured_result(self):
        stats = TraversalStats(skipped_binary=3, skipped_size=1, skipped_denied=0)
        result = _build_structured_result(
            results=[], output_mode="content", pattern="test",
            files_searched=10, total_matches=0, line_numbers=True,
            traversal_stats=stats,
        )
        assert result["files_skipped"] == 4
        assert result["skip_details"]["binary"] == 3
        assert result["skip_details"]["too_large"] == 1
        assert "denied" not in result["skip_details"]

    def test_no_stats_when_nothing_skipped(self):
        stats = TraversalStats()
        result = _build_structured_result(
            results=[], output_mode="content", pattern="test",
            files_searched=10, total_matches=0, line_numbers=True,
            traversal_stats=stats,
        )
        assert "files_skipped" not in result


class TestIterateFiles:
    def test_hidden_directory_is_searchable(self, tmp_path):
        hidden_dir = tmp_path / ".claude" / "agents"
        hidden_dir.mkdir(parents=True)
        target = hidden_dir / "scribe-research-analyst.md"
        target.write_text("disallowedTools:\n  - Write\n")

        files = list(
            _iterate_files(
                root=tmp_path,
                glob_pattern="**/*.md",
                file_type=None,
                skip_binary=True,
                max_file_size_bytes=1024 * 1024,
                stats=TraversalStats(),
            )
        )

        assert target in files

    def test_hidden_file_is_searchable(self, tmp_path):
        hidden_file = tmp_path / ".custom-config.md"
        hidden_file.write_text("set_project(agent='x')\n")

        files = list(
            _iterate_files(
                root=tmp_path,
                glob_pattern="*.md",
                file_type=None,
                skip_binary=True,
                max_file_size_bytes=1024 * 1024,
                stats=TraversalStats(),
            )
        )

        assert hidden_file in files


@pytest.fixture
def search_repo(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(
        search_module.server_module, "get_execution_context",
        lambda: SimpleNamespace(repo_root=repo),
    )
    return repo


def _write_fixture_files(root, relative_paths):
    for relative_path in relative_paths:
        target = root / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("fixture needle\n", encoding="utf-8")


@pytest.mark.asyncio
async def test_prunes_managed_worktrees_before_enumeration(search_repo, monkeypatch):
    retained = {".hidden/setup.txt", ".council/settings.txt", "src/worktrees/ordinary.txt"}
    nested_file = ".council/worktrees/first/src/file.txt"
    _write_fixture_files(search_repo, [*retained, nested_file, ".council/worktrees/second/src/file.txt"])
    visited = []
    scandir = search_module.os.scandir

    def record_scandir(path):
        visited.append(Path(path))
        return scandir(path)

    monkeypatch.setattr(search_module.os, "scandir", record_scandir)
    result = await search_module.search(
        agent="test", pattern="absent", format="structured",
    )
    assert result["files_searched"] == len(retained)
    assert result["total_matches"] == 0
    assert "truncated" not in result
    assert search_repo / ".council" / "worktrees" not in visited

    result = await search_module.search(
        agent="test", pattern="needle", output_mode="files_with_matches", format="structured",
    )
    assert set(result["files"]) == retained
    result = await search_module.search(
        agent="test", path=".council/worktrees/first", pattern="needle",
        output_mode="files_with_matches", format="structured",
    )
    assert result["files"] == [nested_file]


@pytest.mark.asyncio
async def test_search_does_not_open_escaping_or_denied_symlinks(search_repo, monkeypatch):
    outside = search_repo.parent / "outside.txt"
    outside.write_text("fixture needle\n", encoding="utf-8")
    _write_fixture_files(search_repo, ["allowed.txt", ".env"])
    (search_repo / "outside-link.txt").symlink_to(outside)
    (search_repo / "denied-link.txt").symlink_to(".env")
    (search_repo / "inside-link.txt").symlink_to("allowed.txt")
    (search_repo / "outside-dir").symlink_to(search_repo.parent, target_is_directory=True)
    checked = []
    sniff = search_module._is_binary_content

    def record_sniff(path):
        checked.append(path)
        return sniff(path)

    monkeypatch.setattr(search_module, "_is_binary_content", record_sniff)
    result = await search_module.search(
        agent="test", pattern="needle", output_mode="files_with_matches", format="structured",
    )
    assert set(result["files"]) == {"allowed.txt", "inside-link.txt"}
    assert set(checked) == {search_repo / "allowed.txt"}
    result = await search_module.search(
        agent="test", path="outside-link.txt", pattern="needle", format="structured",
    )
    assert result["ok"] is False


@pytest.mark.asyncio
async def test_scan_entry_budget_applies_before_glob_filter(search_repo, monkeypatch):
    _write_fixture_files(search_repo, ["first.txt", "second.txt", "third.txt"])
    monkeypatch.setattr(search_module, "_SCAN_ENTRY_LIMIT", 2)
    result = await search_module.search(
        agent="test", pattern="absent", glob="*.unmatched", format="structured",
    )
    assert result["files_searched"] == 0
    assert result["total_matches"] == 0
    assert result["truncated"] is True
    assert result["truncation_reason"] == "search scan entry limit reached"


@pytest.mark.asyncio
async def test_scan_byte_budget_is_reported_in_compact_output(search_repo, monkeypatch):
    _write_fixture_files(search_repo, ["first.txt"])
    monkeypatch.setattr(search_module, "_SCAN_BYTE_LIMIT", 10)

    def unexpected_sniff(path):
        pytest.fail(f"Opened a file beyond the scan byte budget: {path}")

    monkeypatch.setattr(search_module, "_is_binary_content", unexpected_sniff)
    result = await search_module.search(agent="test", pattern="absent", format="compact")
    assert result["matches"] == 0
    assert result["truncated"] is True
    assert result["truncation_reason"] == "search scan byte limit reached"


@pytest.mark.asyncio
async def test_scan_timeout_returns_honest_partial_results(search_repo, monkeypatch):
    _write_fixture_files(search_repo, ["first.txt", "second.txt", "third.txt"])
    sample = 0.0
    monkeypatch.setattr(search_module, "monotonic", lambda: sample)
    search_file = search_module._search_file

    def advance_clock(*args, **kwargs):
        nonlocal sample
        matches = search_file(*args, **kwargs)
        sample = search_module._SCAN_TIMEOUT_SECONDS
        return matches

    monkeypatch.setattr(search_module, "_search_file", advance_clock)
    result = await search_module.search(agent="test", pattern="needle", format="structured")
    assert result["files_searched"] == 1
    assert result["total_matches"] == 1
    assert result["truncated"] is True
    assert result["truncation_reason"] == "search scan time limit reached"


@pytest.mark.asyncio
async def test_slow_search_leaves_loop_responsive_and_stops_after_cancel(search_repo, monkeypatch):
    _write_fixture_files(search_repo, ["first.txt", "second.txt", "third.txt"])
    loop = asyncio.get_running_loop()
    search_started = asyncio.Event()
    scan_finished = asyncio.Event()
    release_read = Event()
    files_opened = []
    iterate_files = search_module._iterate_files
    search_file = search_module._search_file

    def observe_scan(*args, **kwargs):
        try:
            yield from iterate_files(*args, **kwargs)
        finally:
            loop.call_soon_threadsafe(scan_finished.set)

    def slow_read(path, *args, **kwargs):
        files_opened.append(path)
        loop.call_soon_threadsafe(search_started.set)
        assert release_read.wait(timeout=2), "peer could not run while the search worker was blocked"
        return search_file(path, *args, **kwargs)

    monkeypatch.setattr(search_module, "_iterate_files", observe_scan)
    monkeypatch.setattr(search_module, "_search_file", slow_read)
    active = asyncio.create_task(search_module.search(agent="test", pattern="absent", format="structured"))
    try:
        await asyncio.wait_for(search_started.wait(), timeout=2)
        assert not active.done()
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(active, timeout=1)
    finally:
        release_read.set()
    await asyncio.wait_for(scan_finished.wait(), timeout=2)
    assert len(files_opened) == 1


# ---------------------------------------------------------------------------
# Readable formatting
# ---------------------------------------------------------------------------

class TestReadableFormatting:
    def test_header_format(self):
        data = {
            "ok": True, "output_mode": "content", "pattern": "foo",
            "files_searched": 5, "files_with_matches": 2, "total_matches": 3,
            "matches": [],
        }
        text = _format_search_readable(data, line_numbers=True)
        assert "SEARCH RESULTS" in text
        assert "pattern: foo" in text
        assert "matches: 3 in 2 files" in text

    def test_skip_info_displayed(self):
        data = {
            "ok": True, "output_mode": "content", "pattern": "x",
            "files_searched": 10, "files_with_matches": 0, "total_matches": 0,
            "files_skipped": 5, "skip_details": {"binary": 3, "too_large": 2},
            "matches": [],
        }
        text = _format_search_readable(data, line_numbers=True)
        assert "Files skipped: 5" in text
        assert "binary=3" in text
        assert "too_large=2" in text

    def test_separator_style(self):
        """Output uses box-drawing characters for separators."""
        data = {
            "ok": True, "output_mode": "content", "pattern": "x",
            "files_searched": 1, "files_with_matches": 1, "total_matches": 1,
            "matches": [{"file": "test.py", "matches": [{"line_number": 1, "line": "x = 1"}]}],
        }
        text = _format_search_readable(data, line_numbers=True)
        assert "\u2500" in text  # Box-drawing horizontal line

    def test_context_lines_in_readable(self):
        data = {
            "ok": True, "output_mode": "content", "pattern": "target",
            "files_searched": 1, "files_with_matches": 1, "total_matches": 1,
            "matches": [{
                "file": "test.py",
                "matches": [{
                    "line_number": 5,
                    "line": "target line",
                    "context_before": ["line before"],
                    "context_after": ["line after"],
                }],
            }],
        }
        text = _format_search_readable(data, line_numbers=True)
        assert "target line" in text
        assert "line before" in text
        assert "line after" in text


# ---------------------------------------------------------------------------
# Task 1.3: Line Truncation
# ---------------------------------------------------------------------------

class TestLineTruncation:
    """Test suite for _truncate_line function"""

    def test_truncate_line_short(self):
        """Short lines pass through unchanged."""
        short_line = "short line"
        assert _truncate_line(short_line) == short_line

    def test_truncate_line_long(self):
        """Long lines get truncated with indicator."""
        long_line = "x" * 1000
        result = _truncate_line(long_line)
        assert len(result) <= 550
        assert "TRUNCATED" in result
        assert "1000" in result

    def test_truncate_line_exact_boundary(self):
        """Line at exactly MAX_LINE_LENGTH passes through."""
        line = "x" * MAX_LINE_LENGTH
        assert _truncate_line(line) == line

    def test_truncate_line_one_over(self):
        """Line at MAX_LINE_LENGTH + 1 gets truncated."""
        line = "x" * (MAX_LINE_LENGTH + 1)
        result = _truncate_line(line)
        assert "TRUNCATED" in result
        assert str(MAX_LINE_LENGTH + 1) in result

    def test_truncate_line_preserves_prefix(self):
        """Truncation preserves the first MAX_LINE_LENGTH characters."""
        line = "A" * 600
        result = _truncate_line(line)
        assert result.startswith("A" * MAX_LINE_LENGTH)
        assert "... [TRUNCATED" in result

    def test_truncate_line_empty_string(self):
        """Empty string passes through unchanged."""
        assert _truncate_line("") == ""

    def test_truncate_line_single_char(self):
        """Single character passes through unchanged."""
        assert _truncate_line("x") == "x"

    def test_truncate_line_whitespace(self):
        """Lines with only whitespace pass through if short enough."""
        whitespace = " " * 100
        assert _truncate_line(whitespace) == whitespace

    def test_truncate_line_unicode(self):
        """Unicode characters handled correctly in length calculation."""
        # Unicode emoji are single characters but multiple bytes
        line = "🔥" * 600  # Well over MAX_LINE_LENGTH
        result = _truncate_line(line)
        assert "TRUNCATED" in result
        assert len(line) > MAX_LINE_LENGTH

    def test_truncate_line_format_message(self):
        """Truncation message includes original length."""
        line = "y" * 750
        result = _truncate_line(line)
        assert "[TRUNCATED - 750 chars total]" in result

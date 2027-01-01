"""Multi-file codebase search tool with grep/rg feature parity."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path
from stat import S_ISREG
from threading import Event
from time import monotonic
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union

from scribe_mcp import server as server_module
from scribe_mcp.config.settings import settings
from scribe_mcp.server import app
from scribe_mcp.tool_contracts import read_only_local_tool
from scribe_mcp.shared.execution_context import ExecutionContext
from scribe_mcp.utils.response import default_formatter
from scribe_mcp.utils.error_handler import ErrorHandler
from scribe_mcp.utils.path_denylist import is_folder_rule, matches_folder_rule

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_DEFAULT_DENYLIST = [
    ".env",
    ".git/",
    ".scribe/registry/",
    "~/.ssh",
    "/etc",
    "/proc",
    "/sys",
]

# Directories to skip during traversal
_SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".eggs",
    ".nox",
}

# Map type names to file extensions (mirrors ripgrep --type)
TYPE_TO_EXTENSIONS: Dict[str, List[str]] = {
    "py": [".py", ".pyi"],
    "python": [".py", ".pyi"],
    "js": [".js", ".jsx", ".mjs", ".cjs"],
    "javascript": [".js", ".jsx", ".mjs", ".cjs"],
    "ts": [".ts", ".tsx", ".mts", ".cts"],
    "typescript": [".ts", ".tsx", ".mts", ".cts"],
    "rust": [".rs"],
    "go": [".go"],
    "java": [".java"],
    "c": [".c", ".h"],
    "cpp": [".cpp", ".cc", ".cxx", ".hpp", ".hxx", ".h"],
    "cs": [".cs"],
    "csharp": [".cs"],
    "rb": [".rb"],
    "ruby": [".rb"],
    "php": [".php"],
    "swift": [".swift"],
    "kotlin": [".kt", ".kts"],
    "scala": [".scala"],
    "lua": [".lua"],
    "sh": [".sh", ".bash", ".zsh"],
    "shell": [".sh", ".bash", ".zsh"],
    "md": [".md", ".markdown"],
    "markdown": [".md", ".markdown"],
    "json": [".json"],
    "yaml": [".yaml", ".yml"],
    "yml": [".yaml", ".yml"],
    "toml": [".toml"],
    "xml": [".xml"],
    "html": [".html", ".htm"],
    "css": [".css"],
    "scss": [".scss", ".sass"],
    "sql": [".sql"],
    "r": [".r", ".R"],
    "txt": [".txt"],
}

# Binary file extensions to skip
_BINARY_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".svg",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".exe", ".dll", ".so", ".dylib", ".o", ".a",
    ".pyc", ".pyo", ".class", ".jar",
    ".woff", ".woff2", ".ttf", ".eot",
    ".mp3", ".mp4", ".avi", ".mov", ".wav",
    ".sqlite", ".db",
}

# Max file size to search (bytes)
_MAX_FILE_SIZE_BYTES_DEFAULT = 10 * 1024 * 1024  # 10 MB

# Bytes to read for binary content detection
_BINARY_CHECK_BYTES = 8192

# Keep repository searches independent of the MCP loop and its shared executor.
_SEARCH_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="scribe-search")
_SCAN_TIMEOUT_SECONDS = 10.0
_SCAN_ENTRY_LIMIT = 20_000
_SCAN_BYTE_LIMIT = 128 * 1024 * 1024

# Maximum characters per line in search results (prevents output explosion)
MAX_LINE_LENGTH = 500  # characters - safety limit for output size
MAX_REGEX_PATTERN_LENGTH = 256

# Single source of truth for the accepted ``output_mode`` values. Both the boundary
# validation in ``search`` and the documented host ``input_schema`` enum derive from
# this tuple, so they can never drift apart.
VALID_OUTPUT_MODES: Tuple[str, ...] = ("content", "files_with_matches", "count")
_ADVANCED_REGEX_GROUP_RE = re.compile(r"\(\?(?!:)")
_BACKREFERENCE_RE = re.compile(r"\\[1-9]")
_NESTED_QUANTIFIER_RE = re.compile(r"\((?:[^()\\]|\\.)*[+*{](?:[^()\\]|\\.)*\)(?:[+*]|\{\d)")


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class Match:
    """A single match within a file."""
    line_number: int
    line: str
    context_before: List[str] = field(default_factory=list)
    context_after: List[str] = field(default_factory=list)
    is_context: bool = False  # True if this line is context, not a match


@dataclass
class FileResult:
    """Search results for a single file."""
    file: str  # repo-relative path
    matches: List[Match] = field(default_factory=list)
    match_count: int = 0


# ---------------------------------------------------------------------------
# Binary content detection (Task 2.3)
# ---------------------------------------------------------------------------

def _is_binary_extension(path: Path) -> bool:
    return path.suffix.lower() in _BINARY_EXTENSIONS


def _is_binary_content(path: Path) -> bool:
    """Check if file has binary content by looking for null bytes in first N bytes."""
    try:
        with open(path, "rb") as f:
            chunk = f.read(_BINARY_CHECK_BYTES)
            return b"\x00" in chunk
    except OSError:
        return False


# ---------------------------------------------------------------------------
# File traversal (Task 1.2 + Task 2.3 enhancements)
# ---------------------------------------------------------------------------

@dataclass
class TraversalStats:
    """Track files skipped during traversal."""
    skipped_binary: int = 0
    skipped_size: int = 0
    skipped_denied: int = 0


@dataclass
class _SearchBudget:
    cancelled: Event = field(default_factory=Event)
    deadline: float = field(default_factory=lambda: monotonic() + _SCAN_TIMEOUT_SECONDS)
    entries: int = 0
    bytes: int = 0
    truncation_reason: Optional[str] = None

    def stopped(self) -> bool:
        if self.cancelled.is_set():
            return True
        if self.truncation_reason is None and monotonic() >= self.deadline:
            self.truncation_reason = "search scan time limit reached"
        return self.truncation_reason is not None

    def take_entry(self) -> bool:
        if self.stopped():
            return False
        if self.entries >= _SCAN_ENTRY_LIMIT:
            self.truncation_reason = "search scan entry limit reached"
            return False
        self.entries += 1
        return True

    def take_bytes(self, size: int) -> bool:
        if self.stopped():
            return False
        if self.bytes + size > _SCAN_BYTE_LIMIT:
            self.truncation_reason = "search scan byte limit reached"
            return False
        self.bytes += size
        return True


def _walk_file_candidates(root: Path, budget: _SearchBudget) -> Iterator[Path]:
    """Yield a directory's files before its children, with entry checkpoints."""
    pending = [root]
    while pending and not budget.stopped():
        directory = pending.pop()
        children = []
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if not budget.take_entry():
                        return
                    if entry.is_dir(follow_symlinks=False):
                        # Prune containers discovered during the walk. A worktree
                        # selected as the starting root still gets searched normally.
                        if entry.name not in _SKIP_DIRS and not (
                            directory.name == ".council" and entry.name == "worktrees"
                        ):
                            children.append(Path(entry.path))
                    else:
                        yield Path(entry.path)
        except OSError:
            continue
        pending.extend(reversed(children))


def _iterate_files(
    root: Path,
    glob_pattern: Optional[str],
    file_type: Optional[str],
    skip_binary: bool = True,
    max_file_size_bytes: int = _MAX_FILE_SIZE_BYTES_DEFAULT,
    stats: Optional[TraversalStats] = None,
    *,
    repo_root: Optional[Path] = None,
    budget: Optional[_SearchBudget] = None,
) -> Iterator[Path]:
    """Yield files under *root* respecting filters and skip rules.

    - Skips explicit high-noise directories (node_modules, __pycache__, etc.).
    - Skips binary extensions and binary content when *skip_binary* is True.
    - Skips files larger than *max_file_size_bytes*.
    - Applies glob and type filters.
    """
    single_file = root.is_file()
    if single_file:
        # The explicit file itself is the requested scope.
        glob_pattern = None
        file_type = None
        skip_binary = False

    type_extensions: Optional[set] = None
    if file_type:
        exts = TYPE_TO_EXTENSIONS.get(file_type.lower())
        if exts:
            type_extensions = set(exts)
        else:
            # Unknown type -- yield nothing
            return

    glob_candidates: Optional[List[str]] = None
    if glob_pattern:
        # Python fnmatch treats "**/*.ext" as requiring a slash, so files in
        # the search root won't match. Add a root-level fallback pattern.
        glob_candidates = [glob_pattern]
        if glob_pattern.startswith("**/"):
            glob_candidates.append(glob_pattern[3:])

    repo_root = repo_root if repo_root is not None else root.resolve()
    budget = budget if budget is not None else _SearchBudget()
    candidates = (root,) if single_file else _walk_file_candidates(root, budget)
    for fpath in candidates:
        # Count skipped files only after the type and glob filters.
        if type_extensions and fpath.suffix.lower() not in type_extensions:
            continue
        if glob_candidates and not any(
            fnmatch(str(fpath.relative_to(root)), candidate) or fnmatch(fpath.name, candidate)
            for candidate in glob_candidates
        ):
            continue

        target = _authorized_file(fpath, repo_root, stats)
        if target is None:
            continue
        if skip_binary and _is_binary_extension(fpath):
            if stats:
                stats.skipped_binary += 1
            continue
        try:
            metadata = target.stat()
        except OSError:
            continue
        if not S_ISREG(metadata.st_mode):
            continue
        size = metadata.st_size
        if not single_file and size > max_file_size_bytes:
            if stats:
                stats.skipped_size += 1
            continue
        if not budget.take_bytes(size + (min(size, _BINARY_CHECK_BYTES) if skip_binary else 0)):
            return
        if skip_binary and _is_binary_content(target):
            if stats:
                stats.skipped_binary += 1
            continue
        if budget.stopped():
            return
        yield fpath


# ---------------------------------------------------------------------------
# Denylist enforcement (reuse read_file pattern)
# ---------------------------------------------------------------------------

def _matches_any(path_str: str, patterns: List[str]) -> bool:
    for pat in patterns:
        if is_folder_rule(pat):
            if matches_folder_rule(path_str, pat):
                return True
        elif pat.endswith("/"):
            if f"/{pat}" in f"/{path_str}/" or path_str.startswith(pat):
                return True
        elif fnmatch(path_str, pat) or pat in path_str:
            return True
    return False


def _is_denied(path: Path, repo_root: Path) -> bool:
    """Check if path is in the denylist."""
    abs_str = str(path)
    try:
        rel_str = str(path.relative_to(repo_root))
    except ValueError:
        rel_str = None

    if _matches_any(abs_str, _DEFAULT_DENYLIST):
        return True
    if rel_str and _matches_any(rel_str, _DEFAULT_DENYLIST):
        return True
    return False


def _authorized_file(
    path: Path, repo_root: Path, stats: Optional[TraversalStats],
) -> Optional[Path]:
    """Check both the candidate and its resolved destination before opening it."""
    try:
        target = path.resolve()
    except (OSError, RuntimeError):
        return None
    if (
        not target.is_relative_to(repo_root)
        or _is_denied(path, repo_root)
        or (target != path and _is_denied(target, repo_root))
    ):
        if stats:
            stats.skipped_denied += 1
        return None
    return target


# ---------------------------------------------------------------------------
# Pattern matching (Task 1.3 + Phase 2 context lines + multiline)
# ---------------------------------------------------------------------------

def _truncate_line(line: str, max_length: int = MAX_LINE_LENGTH) -> str:
    """Truncate line with ellipsis if exceeds max_length."""
    if len(line) <= max_length:
        return line
    return f"{line[:max_length]}... [TRUNCATED - {len(line)} chars total]"


def _validate_regex_pattern(pattern: str, *, multiline: bool) -> Optional[str]:
    """Reject regex constructs that widen the public search attack surface."""
    if len(pattern) > MAX_REGEX_PATTERN_LENGTH:
        return (
            f"Regex patterns are limited to {MAX_REGEX_PATTERN_LENGTH} characters "
            "on the public search surface"
        )
    if multiline:
        return "Multiline regex search is disabled; use literal multiline search instead"
    if _ADVANCED_REGEX_GROUP_RE.search(pattern):
        return "Advanced regex groups and inline flags are disabled on the public search surface"
    if _BACKREFERENCE_RE.search(pattern):
        return "Regex backreferences are disabled on the public search surface"
    if _NESTED_QUANTIFIER_RE.search(pattern):
        return "Nested quantifiers are disabled on the public search surface"
    return None


def _search_file(
    path: Path,
    compiled_pattern: "re.Pattern[str]",
    max_matches: int = 50,
    before: int = 0,
    after: int = 0,
    budget: Optional[_SearchBudget] = None,
) -> List[Match]:
    """Search a single file for pattern matches with optional context lines.

    Handles overlapping contexts by merging nearby matches.
    """
    if budget and budget.stopped():
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except (OSError, UnicodeDecodeError):
        return []

    all_lines = text.splitlines()
    total_lines = len(all_lines)

    # Find all matching line indices first
    match_indices: List[int] = []  # 0-based indices
    for i, line in enumerate(all_lines):
        if i % 256 == 0 and budget and budget.stopped():
            break
        if compiled_pattern.search(line):
            match_indices.append(i)
            if len(match_indices) >= max_matches:
                break

    if not match_indices:
        return []

    # Build matches with context
    matches: List[Match] = []
    for idx in match_indices:
        if budget and budget.cancelled.is_set():
            break
        ctx_before: List[str] = []
        ctx_after: List[str] = []

        if before > 0:
            start = max(0, idx - before)
            ctx_before = [_truncate_line(all_lines[j].rstrip()) for j in range(start, idx)]

        if after > 0:
            end = min(total_lines, idx + after + 1)
            ctx_after = [_truncate_line(all_lines[j].rstrip()) for j in range(idx + 1, end)]

        matches.append(Match(
            line_number=idx + 1,  # 1-based
            line=_truncate_line(all_lines[idx].rstrip()),
            context_before=ctx_before,
            context_after=ctx_after,
        ))

    return matches


def _search_file_multiline(
    path: Path,
    compiled_pattern: "re.Pattern[str]",
    max_matches: int = 50,
    budget: Optional[_SearchBudget] = None,
) -> List[Match]:
    """Search a file with multiline pattern (pattern can span multiple lines).

    Reads entire file content and applies regex across line boundaries.
    Returns matches with the starting line number.
    """
    if budget and budget.stopped():
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except (OSError, UnicodeDecodeError):
        return []

    matches: List[Match] = []
    # Build line offset map for translating byte offsets to line numbers
    line_starts: List[int] = [0]
    for i, ch in enumerate(text):
        if i % 4096 == 0 and budget and budget.stopped():
            return []
        if ch == "\n":
            line_starts.append(i + 1)

    for m in compiled_pattern.finditer(text):
        if budget and budget.stopped():
            break
        # Find line number from match start position
        pos = m.start()
        # Binary search for line number
        lo, hi = 0, len(line_starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if line_starts[mid] <= pos:
                lo = mid
            else:
                hi = mid - 1
        line_number = lo + 1  # 1-based

        matched_text = m.group()
        # For display: show first line of match, indicate if multi-line
        first_line = matched_text.split("\n")[0].rstrip()
        num_lines = matched_text.count("\n") + 1
        if num_lines > 1:
            first_line += f"  [... +{num_lines - 1} lines]"

        matches.append(Match(line_number=line_number, line=_truncate_line(first_line)))
        if len(matches) >= max_matches:
            break

    return matches


# ---------------------------------------------------------------------------
# Output formatting - structured result builder
# ---------------------------------------------------------------------------

def _build_structured_result(
    results: List[FileResult],
    output_mode: str,
    pattern: str,
    files_searched: int,
    total_matches: int,
    line_numbers: bool,
    traversal_stats: Optional[TraversalStats] = None,
) -> Dict[str, Any]:
    """Build the structured result dict for all output modes."""

    data: Dict[str, Any] = {
        "ok": True,
        "output_mode": output_mode,
        "pattern": pattern,
        "files_searched": files_searched,
        "files_with_matches": len(results),
        "total_matches": total_matches,
    }

    # Add skip stats if any files were skipped
    if traversal_stats:
        skipped_total = traversal_stats.skipped_binary + traversal_stats.skipped_size + traversal_stats.skipped_denied
        if skipped_total > 0:
            data["files_skipped"] = skipped_total
            data["skip_details"] = {}
            if traversal_stats.skipped_binary > 0:
                data["skip_details"]["binary"] = traversal_stats.skipped_binary
            if traversal_stats.skipped_size > 0:
                data["skip_details"]["too_large"] = traversal_stats.skipped_size
            if traversal_stats.skipped_denied > 0:
                data["skip_details"]["denied"] = traversal_stats.skipped_denied

    if output_mode == "content":
        data["matches"] = [
            {
                "file": fr.file,
                "matches": [
                    {
                        "line_number": m.line_number,
                        "line": m.line,
                        **({"context_before": m.context_before} if m.context_before else {}),
                        **({"context_after": m.context_after} if m.context_after else {}),
                    }
                    for m in fr.matches
                ],
            }
            for fr in results
            if fr.matches
        ]
    elif output_mode == "files_with_matches":
        data["files"] = [fr.file for fr in results]
    elif output_mode == "count":
        data["counts"] = [
            {"file": fr.file, "count": fr.match_count}
            for fr in results
        ]

    return data


def _format_search_readable(data: Dict[str, Any], line_numbers: bool) -> str:
    """Format search results in readable style consistent with read_file output.

    Uses separator lines with U+2500 (box drawing) characters and consistent
    line number formatting to match the read_file visual style.
    """
    output_mode = data.get("output_mode", "content")
    parts: List[str] = []

    # Header line matching read_file style
    header = (
        f"SEARCH RESULTS | pattern: {data.get('pattern', '?')} | "
        f"matches: {data.get('total_matches', 0)} in {data.get('files_with_matches', 0)} files"
    )
    parts.append(header)
    parts.append("")

    # Skip info
    if data.get("files_skipped"):
        skip_info = f"Files skipped: {data['files_skipped']}"
        details = data.get("skip_details", {})
        reasons = []
        if details.get("binary"):
            reasons.append(f"binary={details['binary']}")
        if details.get("too_large"):
            reasons.append(f"too_large={details['too_large']}")
        if details.get("denied"):
            reasons.append(f"denied={details['denied']}")
        if reasons:
            skip_info += f" ({', '.join(reasons)})"
        parts.append(skip_info)
        parts.append("")

    if data.get("truncated"):
        parts.append(f"WARNING: Results truncated - {data.get('truncation_reason', 'limit reached')}")
        parts.append("")

    # Add pagination header if present
    if "pagination" in data:
        p = data["pagination"]
        parts.append(f"📄 Page {p['page']}/{p['total_pages']}")
        
        start_match = (p['page'] - 1) * p['page_size'] + 1
        end_match = min(p['page'] * p['page_size'], p['total_matches'])
        
        parts.append(f"   Showing matches {start_match}-{end_match} of {p['total_matches']} total")
        
        if p['has_next']:
            parts.append(f"   → Use page={p['page'] + 1} to see next {p['page_size']} matches")
        if p['has_prev']:
            parts.append(f"   ← Use page={p['page'] - 1} to see previous matches")
        
        parts.append("")

    if output_mode == "content":
        for file_block in data.get("matches", []):
            # File separator matching read_file style
            parts.append("\u2500" * 67)
            parts.append(f"Path: {file_block['file']}")
            parts.append("")
            for m in file_block.get("matches", []):
                # Context before (dimmed style - indent with pipe)
                for ctx_line in m.get("context_before", []):
                    if line_numbers:
                        # We approximate line numbers for context
                        ctx_ln = m["line_number"] - len(m.get("context_before", [])) + m.get("context_before", []).index(ctx_line)
                        parts.append(f"    {ctx_ln:>4}  {ctx_line}")
                    else:
                        parts.append(f"         {ctx_line}")

                # Match line (with line number)
                if line_numbers:
                    parts.append(f"    {m['line_number']:>4}: {m['line']}")
                else:
                    parts.append(f"  {m['line']}")

                # Context after
                for ci, ctx_line in enumerate(m.get("context_after", []), start=1):
                    if line_numbers:
                        parts.append(f"    {m['line_number'] + ci:>4}  {ctx_line}")
                    else:
                        parts.append(f"         {ctx_line}")

                # Separator between matches within same file if context is shown
                if m.get("context_before") or m.get("context_after"):
                    parts.append("")

    elif output_mode == "files_with_matches":
        for fp in data.get("files", []):
            parts.append(f"  {fp}")

    elif output_mode == "count":
        for entry in data.get("counts", []):
            parts.append(f"  {entry['file']}: {entry['count']}")

    # Footer separator
    parts.append("\u2500" * 67)
    parts.append(
        f"Files searched: {data.get('files_searched', 0)} | "
        f"Total matches: {data.get('total_matches', 0)}"
    )

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# MCP Tool (Task 1.1 + integration)
# ---------------------------------------------------------------------------

def _build_search_input_schema() -> Dict[str, Any]:
    """Hand-authored host input schema for ``search``.

    Mirrors the committed ``manage_docs`` override pattern
    (``manage_docs.py`` / ``_MANAGE_DOCS_INPUT_SCHEMA``): the host uses this
    schema verbatim and the server's ``_with_runtime_agent_schema`` then injects
    the required ``agent`` field. The one enrichment over the auto-built schema is
    that ``output_mode`` (and the ``format`` field, which is likewise a
    free-form string that is really an enum) carry an ``enum`` plus a teaching
    ``description``, so a mistyped mode is correctable at the host instead of
    surfacing an opaque downstream error.

    ``output_mode.enum`` is sourced live from :data:`VALID_OUTPUT_MODES`, the same
    single source of truth the boundary validation uses — never a hand-copied
    literal, so the documented enum follows the accepted values automatically.

    ``additionalProperties`` stays ``True`` so passthrough kwargs are not
    regressed into hard rejections.
    """
    return {
        "type": "object",
        "properties": {
            "agent": {"type": "string"},
            "pattern": {"type": "string"},
            "path": {"type": "string"},
            "glob": {"type": "string"},
            "type": {"type": "string"},
            "output_mode": {
                "type": "string",
                "enum": list(VALID_OUTPUT_MODES),
                "description": (
                    "Shape of the result payload. One of: 'content' (matching "
                    "lines), 'files_with_matches' (paths only), 'count' (per-file "
                    "match counts). Defaults to 'content'."
                ),
            },
            "format": {
                "type": "string",
                "enum": ["readable", "structured", "compact"],
                "description": (
                    "Rendering of the response. 'readable' (human text, default), "
                    "'structured' (raw dict), or 'compact' (terse)."
                ),
            },
            "page": {"type": ["integer", "string"]},
            "page_size": {"type": ["integer", "string"]},
            "context_lines": {"type": ["integer", "string"]},
            "before_context": {"type": ["integer", "string"]},
            "after_context": {"type": ["integer", "string"]},
            "case_insensitive": {"type": "boolean"},
            "regex": {"type": "boolean"},
            "multiline": {"type": "boolean"},
            "max_matches_per_file": {"type": ["integer", "string"]},
            "max_total_matches": {"type": ["integer", "string"]},
            "max_files": {"type": ["integer", "string"]},
            "line_numbers": {"type": "boolean"},
            "skip_binary": {"type": "boolean"},
            "max_file_size_mb": {"type": ["integer", "string"]},
        },
        "required": ["pattern"],
        "additionalProperties": True,
    }


_SEARCH_INPUT_SCHEMA: Dict[str, Any] = _build_search_input_schema()


@app.tool(
    **read_only_local_tool(title="Search Codebase", tags=("files", "search", "read-only")),
    input_schema=_SEARCH_INPUT_SCHEMA,
)
async def search(
    # REQUIRED
    agent: str,
    pattern: str,

    # Scope
    path: Optional[str] = None,
    glob: Optional[str] = None,
    type: Optional[str] = None,

    # Output
    output_mode: str = "content",
    format: str = "readable",

    # Pagination
    page: int = 1,
    page_size: int = 10,

    # Context lines
    context_lines: int = 0,
    before_context: Optional[int] = None,
    after_context: Optional[int] = None,

    # Search Behavior
    case_insensitive: bool = False,
    regex: bool = False,
    multiline: bool = False,

    # Limits
    max_matches_per_file: int = 50,
    max_total_matches: int = 200,
    max_files: int = 100,

    # Display
    line_numbers: bool = True,

    # Performance
    skip_binary: bool = True,
    max_file_size_mb: int = 10,
) -> Union[Dict[str, Any], str]:
    """Multi-file codebase search with grep/rg feature parity.

    Search across repository files using regex or literal patterns.
    Supports file type filtering, glob patterns, and multiple output modes.
    Broad searches skip nested `.council/worktrees` checkouts. Select a
    permitted checkout with `path`, or narrow `path` or `glob` if a scan
    limit truncates your results.

    Parameters:
        agent: Agent identifier (required for audit trail)
        pattern: Search pattern (literal by default, regex if regex=True)
        path: Directory or file to search (default: repo root)
        glob: Glob pattern to filter files (e.g. "*.py", "src/**/*.ts")
        type: File type filter (py, js, ts, rust, go, java, etc.)
        output_mode: "content" (lines), "files_with_matches" (paths), "count" (counts)
        format: Output format - "readable", "structured", "compact"
        page: Page number for pagination (default 1, min 1)
        page_size: Number of matches per page (default 10, min 1, max 100)
        context_lines: Lines of context around matches (both before and after)
        before_context: Lines before match (overrides context_lines for before)
        after_context: Lines after match (overrides context_lines for after)
        case_insensitive: Case-insensitive matching
        regex: True for regex, False for literal string matching
        multiline: Enable multiline matching (pattern can span lines)
        max_matches_per_file: Max matches per file (default 50)
        max_total_matches: Max total matches across all files (default 200)
        max_files: Max files to include in results (default 100)
        line_numbers: Show line numbers in output (default True)
        skip_binary: Skip binary files (default True)
        max_file_size_mb: Max file size in MB to search (default 10)

    Returns:
        Formatted search results respecting repo boundaries.
    """
    # --- Execution context ---
    exec_context = server_module.get_execution_context()
    if exec_context is None:
        return {"ok": False, "error": "ExecutionContext missing"}

    repo_root = Path(exec_context.repo_root)

    # --- Pagination validation ---
    MAX_PAGE_SIZE = 100
    if page < 1:
        page = 1
    if page_size < 1:
        page_size = 1
    if page_size > MAX_PAGE_SIZE:
        page_size = MAX_PAGE_SIZE

    # --- Resolve search root with symlink-aware traversal prevention ---
    repo_root = repo_root.resolve()
    if path:
        search_root = Path(path).expanduser()

        # Step 1: Check unresolved path for boundary escape attempts
        if not search_root.is_absolute():
            unresolved = repo_root / search_root
            try:
                normalized = unresolved.resolve(strict=False)
                if not str(normalized).startswith(str(repo_root)):
                    return {"ok": False, "error": "search path escapes repository boundary", "path": path}
            except (OSError, ValueError):
                pass  # Let downstream checks handle broken paths

        # Step 2: Resolve path (follows symlinks)
        if not search_root.is_absolute():
            search_root = (repo_root / search_root).resolve()
        else:
            search_root = search_root.resolve()
    else:
        search_root = repo_root

    # Step 3: Sandbox check on resolved path
    try:
        search_root.relative_to(repo_root)
    except ValueError:
        return {"ok": False, "error": "search path outside repository boundary", "path": str(search_root)}

    # Step 4: If original path is a symlink, verify target is within repo
    if path:
        raw_path = Path(path).expanduser()
        if not raw_path.is_absolute():
            raw_path = repo_root / raw_path
        try:
            is_symlink = raw_path.is_symlink()
        except PermissionError:
            return {
                "ok": False,
                "error": "permission denied",
                "path": str(raw_path),
                "error_type": "permission_denied",
            }
        if is_symlink:
            link_dest = raw_path.resolve()
            if not str(link_dest).startswith(str(repo_root)):
                return {"ok": False, "error": "symlink target escapes repository boundary", "path": path}

    if not search_root.exists():
        from scribe_mcp.utils.path_suggestions import (
            get_fuzzy_file_suggestions,
            get_directory_listing,
        )

        error_response = {
            "ok": False,
            "error": "search path does not exist",
            "path": str(search_root),
            "error_type": "not_found"
        }

        # Only enrich for readable format
        if format == "readable":
            # Fuzzy directory suggestions from parent
            if search_root.parent.exists():
                suggestions = get_fuzzy_file_suggestions(
                    search_root.name,
                    search_root.parent,
                    include_directories=True  # Prioritize directories for search paths
                )
                if suggestions:
                    # Filter to prioritize directory suggestions
                    dir_suggestions = [s for s in suggestions if s.get("is_dir")]
                    if dir_suggestions:
                        normalized_suggestions = []
                        for suggestion in dir_suggestions:
                            normalized = dict(suggestion)
                            name = str(normalized.get("name", ""))
                            if normalized.get("is_dir") and name and not name.endswith("/"):
                                normalized["name"] = f"{name}/"
                            normalized_suggestions.append(normalized)
                        error_response["similar_paths"] = normalized_suggestions
                        best = normalized_suggestions[0]
                        error_response["suggestion"] = (
                            f"Did you mean '{best['name']}'? "
                            f"({int(best['score'] * 100)}% match)"
                        )

                # Parent directory listing
                listing = get_directory_listing(search_root.parent)
                if listing and not listing.get("permission_error"):
                    if isinstance(listing.get("directories"), list):
                        listing["directories"] = [
                            d if str(d).endswith("/") else f"{d}/"
                            for d in listing["directories"]
                        ]
                    error_response["parent_directory"] = str(search_root.parent)
                    error_response["parent_listing"] = listing

        return error_response

    # --- Validate output_mode ---
    if output_mode not in VALID_OUTPUT_MODES:
        return ErrorHandler.create_validation_error(
            f"Invalid output_mode '{output_mode}'.",
            suggestion=(
                "Use one of: "
                f"{', '.join(VALID_OUTPUT_MODES)}. "
                "'content' returns matching lines, 'files_with_matches' returns "
                "paths only, 'count' returns per-file match counts."
            ),
            context={"output_mode": output_mode},
        )

    # --- Resolve context line counts ---
    ctx_before = before_context if before_context is not None else context_lines
    ctx_after = after_context if after_context is not None else context_lines

    # --- Compile pattern ---
    flags = 0
    if case_insensitive:
        flags |= re.IGNORECASE
    if multiline:
        flags |= re.DOTALL | re.MULTILINE

    try:
        if regex:
            regex_error = _validate_regex_pattern(pattern, multiline=multiline)
            if regex_error:
                return {
                    "ok": False,
                    "error": "unsafe regex rejected",
                    "reason": regex_error,
                }
            compiled = re.compile(pattern, flags)
        else:
            compiled = re.compile(re.escape(pattern), flags)
    except re.error as exc:
        return {"ok": False, "error": f"Invalid regex pattern: {exc}"}

    # --- File traversal ---
    max_size_bytes = max_file_size_mb * 1024 * 1024
    budget = _SearchBudget()

    def scan() -> Tuple[List[FileResult], int, int, TraversalStats]:
        traversal_stats = TraversalStats()
        results: List[FileResult] = []
        files_searched = 0
        total_matches = 0
        candidates = _iterate_files(
            root=search_root, glob_pattern=glob, file_type=type,
            skip_binary=skip_binary, max_file_size_bytes=max_size_bytes,
            stats=traversal_stats, repo_root=repo_root, budget=budget,
        )
        with closing(candidates):
            for fpath in candidates:
                if budget.stopped():
                    break
                remaining = max_total_matches - total_matches
                if remaining <= 0:
                    budget.truncation_reason = f"max_total_matches ({max_total_matches}) reached"
                    break
                # Recheck the target before the content read, independently of
                # the directory iteration and the optional binary sniff.
                target = _authorized_file(fpath, repo_root, traversal_stats)
                if target is None:
                    continue

                files_searched += 1
                limit = min(max_matches_per_file, remaining)
                if multiline:
                    file_matches = _search_file_multiline(
                        target, compiled, max_matches=limit, budget=budget,
                    )
                else:
                    file_matches = _search_file(
                        target, compiled, max_matches=limit,
                        before=ctx_before, after=ctx_after, budget=budget,
                    )
                if file_matches:
                    rel = str(fpath.relative_to(repo_root))
                    results.append(
                        FileResult(file=rel, matches=file_matches, match_count=len(file_matches))
                    )
                    total_matches += len(file_matches)
                    if len(results) >= max_files:
                        break
                if budget.stopped():
                    break
        return results, files_searched, total_matches, traversal_stats

    try:
        results, files_searched, total_matches, traversal_stats = await (
            asyncio.get_running_loop().run_in_executor(_SEARCH_EXECUTOR, scan)
        )
    finally:
        # Cancelling the await does not interrupt a running OS read. The
        # worker sees this at its next checkpoint before reading another file.
        budget.cancelled.set()

    # --- Pagination logic (TP-3.2) ---
    # Flatten all matches across files for pagination
    all_matches = []
    for file_result in results:
        for match in file_result.matches:
            all_matches.append({"file": file_result.file, "match": match})

    total_matches_for_pagination = len(all_matches)
    total_pages = (total_matches_for_pagination + page_size - 1) // page_size if total_matches_for_pagination > 0 else 1

    # Clamp page to valid range
    if page > total_pages:
        page = total_pages

    # Slice matches for requested page
    start_idx = (page - 1) * page_size
    end_idx = start_idx + page_size
    paginated_matches = all_matches[start_idx:end_idx]

    # Rebuild FileResult structure from paginated matches
    from collections import defaultdict
    file_groups = defaultdict(list)
    for item in paginated_matches:
        file_groups[item["file"]].append(item["match"])

    paginated_results = [
        FileResult(file=str(fpath), matches=matches, match_count=len(matches))
        for fpath, matches in file_groups.items()
    ]

    # Create pagination metadata
    pagination_info = {
        "page": page,
        "page_size": page_size,
        "total_matches": total_matches_for_pagination,
        "total_pages": total_pages,
        "has_next": page < total_pages,
        "has_prev": page > 1,
    }

    # Replace results with paginated results for output
    results = paginated_results

    # --- Build output ---
    structured = _build_structured_result(
        results=results,
        output_mode=output_mode,
        pattern=pattern,
        files_searched=files_searched,
        total_matches=total_matches,
        line_numbers=line_numbers,
        traversal_stats=traversal_stats,
    )

    # Add pagination metadata to structured result
    structured["pagination"] = pagination_info

    if budget.truncation_reason:
        structured["truncated"] = True
        structured["truncation_reason"] = budget.truncation_reason

    # --- Format output through ResponseFormatter pipeline ---
    if format == "structured":
        return structured
    elif format == "compact":
        compact: Dict[str, Any] = {
            "ok": True,
            "matches": structured.get("total_matches", 0),
            "files": structured.get("files_with_matches", 0),
        }
        if structured.get("files_skipped"):
            compact["skipped"] = structured["files_skipped"]
        if budget.truncation_reason:
            compact["truncated"] = True
            compact["truncation_reason"] = budget.truncation_reason
        if output_mode == "files_with_matches":
            compact["file_list"] = structured.get("files", [])
        elif output_mode == "count":
            compact["counts"] = structured.get("counts", [])
        return compact
    else:
        # Readable: generate readable content and route through finalize_tool_response
        # for consistent CallToolResult wrapping (TextContent for clean newlines)
        readable_text = _format_search_readable(structured, line_numbers)
        structured["readable_content"] = readable_text
        return await default_formatter.finalize_tool_response(
            data=structured,
            format="readable",
            tool_name="search",
        )

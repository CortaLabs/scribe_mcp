"""Rules that name a folder apply to that folder, wherever the repository is."""

from __future__ import annotations

from pathlib import Path

import pytest

from scribe_mcp.tools import read_file, search


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(read_file, "_load_sentinel_config", lambda root: {})
    (tmp_path / "home").mkdir()
    return tmp_path / "home"


def _refused(path: Path, root: Path) -> tuple[bool, bool]:
    return (
        read_file._enforce_path_policy(path, root, allow_outside_repo=True) == "denylist_match",
        search._is_denied(path, root),
    )


def test_folder_rules_cover_the_folder_and_what_is_below(tmp_path, home):
    for path in (
        home / ".ssh",
        home / ".ssh" / "made-up-name",
        Path("/proc/1/environ"),
        Path("/etc/x"),
        Path("/sys/x/y"),
    ):
        assert _refused(path, tmp_path / "repo") == (True, True), path


def test_folder_rules_hold_when_home_is_a_link(tmp_path, home, monkeypatch):
    link = tmp_path / "link"
    link.symlink_to(home)
    monkeypatch.setenv("HOME", str(link))
    assert _refused(home / ".ssh" / "made-up-name", tmp_path / "repo") == (True, True)


@pytest.mark.parametrize(
    "relative",
    ["src/process_manager.py", "web/routes/system.py", "src/etc/x.py", "a/proc/b.py", "sys/c.py"],
)
def test_folder_rules_leave_other_paths_alone(tmp_path, relative):
    root = tmp_path / "repo"
    assert _refused(root / relative, root) == (False, False)
    assert read_file._enforce_path_policy(root / relative, root) is None


@pytest.mark.parametrize("relative", [".env", "a/.env", ".git/config", ".scribe/registry/x"])
def test_names_still_match_as_a_part_of_any_path(tmp_path, relative):
    root = tmp_path / "repo"
    assert _refused(root / relative, root) == (True, True)


def test_a_folder_rule_of_the_repository_works_the_same(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    monkeypatch.setattr(
        read_file, "_load_sentinel_config", lambda _: {"denylist": ["~/private", str(tmp_path / "x")]}
    )
    def refused(path):
        return read_file._enforce_path_policy(path, root, allow_outside_repo=True) == "denylist_match"

    assert refused(tmp_path / "home" / "private" / "a")
    assert refused(tmp_path / "x" / "a")
    assert not refused(tmp_path / "xy" / "a")

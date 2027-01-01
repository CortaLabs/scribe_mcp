"""Rules for a server behind a trusted proxy, and the paths file tools never return."""

from __future__ import annotations

import dataclasses
import subprocess
import sys

import pytest

from scribe_mcp import __main__, server_sse
from scribe_mcp.config.settings import Settings, settings
from scribe_mcp.doc_management import version_context
from scribe_mcp.tools import read_file, search

# Made up for these tests.
TOKEN = "test-transport-token"


def _load(monkeypatch, **env):
    monkeypatch.setenv("SCRIBE_DISABLE_DOTENV", "1")
    for name in (
        "SCRIBE_TRANSPORT_AUTH_TOKEN", "SCRIBE_AUTH_TOKEN", "SCRIBE_REMOTE_AUTH_TOKEN",
        "SCRIBE_TRANSPORT_TRUST_ASSERTED_IDENTITY", "SCRIBE_ALLOW_OUTSIDE_REPO_READS",
        "SCRIBE_ALLOW_CROSS_REPO_READS", "SCRIBE_TRANSPORT_TOKEN_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return Settings.load()


# -- reading outside the repository ------------------------------------------

def _outside(runtime, **policy):
    return runtime.resolve_outside_repo_read_policy(
        {"transport": "sse", "auth_required": True, "auth_configured": True, **policy}
    )["enabled"]


def test_proxied_server_reads_outside_only_when_the_operator_allows(monkeypatch):
    proxied = _load(monkeypatch, SCRIBE_TRANSPORT_TRUST_ASSERTED_IDENTITY="1")
    assert _outside(proxied) is False
    assert _outside(proxied, allow_outside_repo_reads=True) is True
    assert _outside(_load(monkeypatch)) is True  # unchanged with the setting off


# -- paths that are never returned -------------------------------------------

@pytest.mark.parametrize(
    "relative",
    ["runtime.env", "conf/runtime.env", ".env.local", "a/.env.production", "token.txt"],
)
@pytest.mark.parametrize("repo_list", [None, ["secret.cfg"]], ids=["default", "repo-list"])
def test_read_file_never_returns_these_paths(tmp_path, monkeypatch, relative, repo_list):
    monkeypatch.setattr(
        "scribe_mcp.utils.path_denylist.settings",
        dataclasses.replace(settings, transport_token_file=str(tmp_path / "token.txt")),
    )
    monkeypatch.setattr(read_file, "_load_sentinel_config", lambda root: {"denylist": repo_list})
    assert read_file._enforce_path_policy(tmp_path / relative, tmp_path) == "denylist_match"


def test_a_repository_list_adds_and_never_removes(tmp_path, monkeypatch):
    monkeypatch.setattr(read_file, "_load_sentinel_config", lambda root: {"denylist": ["secret.cfg"]})
    for path in (tmp_path / "secret.cfg", tmp_path / ".env"):
        assert read_file._enforce_path_policy(path, tmp_path) == "denylist_match"
    for path in ("/proc/1/environ", "/run/secrets/token"):
        from pathlib import Path

        assert read_file._enforce_path_policy(Path(path), tmp_path) == "denylist_match"
    assert read_file._enforce_path_policy(tmp_path / "ordinary.py", tmp_path) is None


def test_search_skips_the_token_file_and_run_secrets(tmp_path, monkeypatch):
    from pathlib import Path

    monkeypatch.setattr(
        "scribe_mcp.utils.path_denylist.settings",
        dataclasses.replace(settings, transport_token_file=str(tmp_path / "token.txt")),
    )
    assert search._is_denied(tmp_path / "token.txt", tmp_path)
    assert search._is_denied(Path("/run/secrets/token"), Path("/run"))
    assert not search._is_denied(tmp_path / "ordinary.py", tmp_path)


TEMPLATES = [".env.example", ".env.sample", ".env.template", "a/.env.production.example", ".env.example.j2"]


@pytest.mark.parametrize("relative", TEMPLATES)
def test_templates_without_values_stay_readable(tmp_path, monkeypatch, relative):
    monkeypatch.setattr(read_file, "_load_sentinel_config", lambda root: {})
    assert read_file._enforce_path_policy(tmp_path / relative, tmp_path) is None
    assert not search._is_denied(tmp_path / relative, tmp_path)


@pytest.mark.parametrize(
    "relative",
    [".env.examples", ".env.example.local", ".env.local", ".env.j2", ".env.local.j2", ".env.d/.env.example", ".git/.env.example"],
)
def test_other_env_files_are_still_refused(tmp_path, monkeypatch, relative):
    monkeypatch.setattr(read_file, "_load_sentinel_config", lambda root: {})
    assert read_file._enforce_path_policy(tmp_path / relative, tmp_path) == "denylist_match"
    assert search._is_denied(tmp_path / relative, tmp_path)


def test_a_template_that_links_to_env_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(read_file, "_load_sentinel_config", lambda root: {})
    (tmp_path / ".env").write_text("A=1\n")
    link = tmp_path / ".env.example"
    link.symlink_to(tmp_path / ".env")
    assert read_file._enforce_path_policy(link.resolve(), tmp_path) == "denylist_match"
    assert search._authorized_file(link, tmp_path.resolve(), None) is None


def test_a_repository_list_can_still_refuse_a_template(tmp_path, monkeypatch):
    monkeypatch.setattr(read_file, "_load_sentinel_config", lambda root: {"denylist": [".env.example"]})
    assert read_file._enforce_path_policy(tmp_path / ".env.example", tmp_path) == "denylist_match"


def test_token_file_setting_is_read(monkeypatch):
    assert _load(monkeypatch, SCRIBE_TRANSPORT_TOKEN_FILE="/x/token").transport_token_file == "/x/token"


# -- git ---------------------------------------------------------------------

def test_git_gets_no_secrets_and_starts_no_monitor(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    seen = tmp_path / "seen"
    monitor = tmp_path / "monitor.sh"
    monitor.write_text(f'#!/bin/sh\nenv > "{seen}"\n')
    monitor.chmod(0o755)
    subprocess.run(["git", "-C", str(repo), "config", "core.fsmonitor", str(monitor)], check=True)
    (repo / "file").write_text("x")
    def proxied(on):
        monkeypatch.setattr(
            version_context, "settings",
            dataclasses.replace(settings, transport_trust_asserted_identity=on),
        )

    proxied(False)  # unchanged with the setting off
    assert version_context._run_git(repo, ["status", "--porcelain"])
    assert seen.exists()
    seen.unlink()
    proxied(True)
    assert version_context._run_git(repo, ["status", "--porcelain"])
    assert not seen.exists()

    # An alias shows what any program started by git inherits.
    monkeypatch.setenv("SCRIBE_TRANSPORT_AUTH_TOKEN", TOKEN)
    monkeypatch.setenv("SOME_OTHER_SECRET", TOKEN)
    subprocess.run(["git", "-C", str(repo), "config", "alias.showenv", "!env"], check=True)
    inherited = version_context._run_git(repo, ["showenv"])
    assert "PATH=" in inherited and TOKEN not in inherited


def test_proxied_server_runs_no_git_status(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "file").write_text("x")
    calls = []
    run_git = version_context._run_git

    def recorded(root, args):
        calls.append(args[0])
        return run_git(root, args)

    monkeypatch.setattr(version_context, "_run_git", recorded)
    for on, dirty in ((False, True), (True, None)):
        calls.clear()
        monkeypatch.setattr(
            version_context, "settings",
            dataclasses.replace(settings, transport_trust_asserted_identity=on),
        )
        seen = version_context.resolve_observed_context(repo_root=repo, manual_value="1")
        assert seen.dirty is dirty
        assert ("status" in calls) is not on


# -- the token ---------------------------------------------------------------

def test_token_from_standard_input_reaches_the_server(monkeypatch):
    import io

    _load(monkeypatch)
    received = {}

    async def run_sse(**arguments):
        received.update(arguments)

    monkeypatch.setattr(server_sse, "run_sse", run_sse)
    monkeypatch.setattr(sys, "stdin", io.StringIO(TOKEN + "\n"))
    __main__.main(["--transport", "sse", "--auth-token-stdin"])
    assert received["auth_token"] == TOKEN
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    with pytest.raises(SystemExit):
        __main__.main(["--transport", "sse", "--auth-token-stdin"])


@pytest.mark.parametrize(
    "name", ["SCRIBE_TRANSPORT_AUTH_TOKEN", "SCRIBE_AUTH_TOKEN", "SCRIBE_REMOTE_AUTH_TOKEN"]
)
def test_proxied_server_refuses_a_token_in_its_environment(monkeypatch, name):
    _load(monkeypatch, SCRIBE_TRANSPORT_TRUST_ASSERTED_IDENTITY="1", **{name: TOKEN})
    with pytest.raises(RuntimeError, match="standard input"):
        server_sse._resolve_transport_runtime(None, None, TOKEN)


def test_proxied_server_takes_a_passed_token_and_others_keep_the_environment(monkeypatch):
    _load(monkeypatch, SCRIBE_TRANSPORT_TRUST_ASSERTED_IDENTITY="1")
    assert server_sse._resolve_transport_runtime(None, None, TOKEN)[2] == TOKEN
    _load(monkeypatch, SCRIBE_TRANSPORT_AUTH_TOKEN=TOKEN)
    assert server_sse._resolve_transport_runtime(None, None, None)[2] == TOKEN

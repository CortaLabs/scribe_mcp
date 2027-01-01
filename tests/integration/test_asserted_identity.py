"""Trusted-proxy identity on /mcp, against a real server process on loopback."""

from __future__ import annotations

import http.client
import json
import os
import sqlite3
import re
import secrets
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from scribe_mcp.config.settings import Settings
from scribe_mcp.storage.sqlite import SQLiteStorage

pytestmark = pytest.mark.integration

SRC = Path(__file__).resolve().parents[2] / "src"
MODERN = "2026-07-28"


class Server:
    def __init__(self, root: Path, trust: bool) -> None:
        self.root, self.trust = root, trust
        self.process: subprocess.Popen | None = None
        for name in ("home", "server", "projects"):
            (root / name).mkdir(parents=True, exist_ok=True)
        self.start()

    def start(self) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.token = secrets.token_urlsafe(24)
        env = {
            "HOME": str(self.root / "home"),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONPATH": str(SRC),
            "SCRIBE_DISABLE_DOTENV": "1",
            "SCRIBE_MODE": "standalone",
            "SCRIBE_STORAGE_BACKEND": "sqlite",
            "SCRIBE_DB_PATH": str(self.root / "scribe.db"),
            "SCRIBE_ROOT": str(self.root / "server"),
            "SCRIBE_STATE_PATH": str(self.root / "state.json"),
        }
        command = [sys.executable, "-m", "scribe_mcp", "--transport", "sse", "--port", str(self.port)]
        if self.trust:
            env["SCRIBE_TRANSPORT_TRUST_ASSERTED_IDENTITY"] = "1"
            command.append("--auth-token-stdin")
        else:
            env["SCRIBE_TRANSPORT_AUTH_TOKEN"] = self.token
        with open(self.root / "server.log", "ab") as log:
            self.process = subprocess.Popen(
                command, env=env, cwd=self.root / "server",
                stdin=subprocess.PIPE, stdout=log, stderr=log,
            )
        with self.process.stdin as stdin:
            if self.trust:
                stdin.write(f"{self.token}\n".encode())
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and self.process.poll() is None:
            try:
                if self.request("GET", "/health", None, {})[0] == 200:
                    return
            except OSError:
                time.sleep(0.1)
        self.stop()
        raise RuntimeError((self.root / "server.log").read_text()[-3000:].replace(self.token, "<token>"))

    def stop(self) -> None:
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()

    def restart(self) -> None:
        self.stop()
        self.start()

    def request(self, method, path, body, headers):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        try:
            connection.request(method, path, json.dumps(body) if body else None, headers)
            response = connection.getresponse()
            raw = response.read()
            return response.status, (json.loads(raw) if raw[:1] == b"{" else {})
        finally:
            connection.close()

    def post(self, body, headers):
        return self.request(
            "POST", "/mcp", body,
            {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {self.token}",
                **headers,
            },
        )


class Session:
    """What a trusted proxy sends for one of its sessions."""

    def __init__(self, server: Server, session: str, agent: str) -> None:
        self.server = server
        self.headers = {"Scribe-Asserted-Session": session, "Scribe-Asserted-Agent": agent}

    def raw(self, tool: str, arguments: dict):
        meta = {
            "io.modelcontextprotocol/protocolVersion": MODERN,
            "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        body = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments, "_meta": meta},
        }
        return self.server.post(
            body,
            {**self.headers, "MCP-Protocol-Version": MODERN, "Mcp-Method": "tools/call", "Mcp-Name": tool},
        )

    def call(self, tool: str, **arguments) -> str:
        status, payload = self.raw(tool, arguments)
        assert status == 200, payload
        if "error" in payload:
            return "ERROR " + json.dumps(payload["error"])
        result = payload["result"]
        text = "\n".join(part.get("text", "") for part in result.get("content", []))
        return ("ERROR " if result.get("isError") else "") + text

    def bind(self, project: str, **arguments) -> None:
        root = self.server.root / "projects" / project
        root.mkdir(exist_ok=True)
        if not (root / ".git").exists():
            subprocess.run(["git", "init", "-q", str(root)], check=True)
        reply = self.call("set_project", name=project, root=str(root), **{"agent": "Alice", **arguments})
        assert not reply.startswith("ERROR") and '"ok":false' not in reply, reply


def entry(server: Server, marker: str) -> tuple[str, str] | None:
    """(project, author) of the log line holding the marker."""
    for log in (server.root / "projects").rglob("PROGRESS_LOG.md"):
        for line in log.read_text().splitlines():
            if marker in line:
                author = line.split("[Agent: ", 1)[1].split("]", 1)[0]
                return log.relative_to(server.root / "projects").parts[0], author
    return None


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    running = Server(tmp_path_factory.mktemp("trusted"), trust=True)
    yield running
    running.stop()


def test_setting_is_off_by_default(monkeypatch):
    monkeypatch.delenv("SCRIBE_TRANSPORT_TRUST_ASSERTED_IDENTITY", raising=False)
    monkeypatch.setenv("SCRIBE_DISABLE_DOTENV", "1")
    assert Settings.load().transport_trust_asserted_identity is False
    monkeypatch.setenv("SCRIBE_TRANSPORT_TRUST_ASSERTED_IDENTITY", "1")
    assert Settings.load().transport_trust_asserted_identity is True


def test_setting_off_ignores_asserted_headers_and_older_revisions(tmp_path):
    server = Server(tmp_path, trust=False)
    try:
        status, payload = Session(server, "s-1", "one").raw("list_projects", {"agent": "Alice"})
        assert (status, payload["reason_code"]) == (401, "application_handle_required")
        for revision in ("2025-06-18", "2025-11-25"):
            status, payload = server.post(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": revision}}, {}
            )
            assert (status, payload["reason_code"]) == (400, "unsupported_protocol_revision")
    finally:
        server.stop()


def test_token_is_still_required(server):
    session = Session(server, "s-auth", "auth")
    token, server.token = server.token, "wrong"
    try:
        assert session.raw("list_projects", {"agent": "a"})[0] == 401
    finally:
        server.token = token


@pytest.mark.parametrize(
    "headers",
    [
        {"Scribe-Asserted-Session": "only-session"},
        {"Scribe-Asserted-Agent": "only-agent"},
        {"Scribe-Asserted-Session": "x" * 201, "Scribe-Asserted-Agent": "a"},
        {"Scribe-Asserted-Session": "s", "Scribe-Asserted-Agent": "a]b"},
    ],
)
def test_malformed_asserted_headers_are_rejected(server, headers):
    status, payload = server.post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers)
    assert (status, payload["reason_code"]) == (400, "asserted_identity_invalid")


def test_author_is_the_asserted_agent_and_other_typed_names_are_marked(server):
    session = Session(server, "s-author", "lead")
    session.bind("author", agent="lead")
    session.call("append_entry", agent="lead", message="AUTHOR-OWN")
    assert entry(server, "AUTHOR-OWN") == ("author", "lead")

    session.bind("author", agent="helper")
    session.call("append_entry", agent="helper", message="AUTHOR-TYPED")
    assert entry(server, "AUTHOR-TYPED") == ("author", "lead (typed: helper)")

    session.call("append_entry", agent="lead", agent_id="someone", message="AUTHOR-ID")
    assert entry(server, "AUTHOR-ID") == ("author", "lead")

    session.call(
        "append_entry", agent="lead",
        items_list=[{"message": "AUTHOR-ITEM", "agent": "someone"}, {"message": "AUTHOR-PLAIN"}],
    )
    assert entry(server, "AUTHOR-ITEM") == ("author", "lead (typed: someone)")
    assert entry(server, "AUTHOR-PLAIN") == ("author", "lead")

    session.call("append_entry", agent="lead", items=json.dumps([{"message": "AUTHOR-STRING", "agent": "x"}]))
    assert entry(server, "AUTHOR-STRING") == ("author", "lead (typed: x)")


def test_other_tools_and_config_cannot_choose_the_author(server):
    session = Session(server, "s-tools", "lead")
    session.bind("tools", agent="lead", author="someone")
    session.call("append_entry", agent="lead", message="CONFIG-1", config={"agent": "boss", "agent_id": "boss"})
    assert entry(server, "CONFIG-1") == ("tools", "lead")
    session.call("append_event", agent="lead", message="EVENT-1")
    assert entry(server, "EVENT-1") == ("tools", "lead")
    documents = "".join(
        path.read_text() for path in (server.root / "projects" / "tools").rglob("ARCHITECTURE_GUIDE.md")
    )
    assert "lead (typed: someone)" in documents or "someone" not in documents


def _document(server: Server, project: str, name: str) -> dict:
    """Frontmatter of one managed document."""
    found = list((server.root / "projects" / project).rglob(f"{name}*.md"))
    assert len(found) == 1, found
    return yaml.safe_load(found[0].read_text().split("---\n")[1])


@pytest.mark.parametrize("as_text", [False, True], ids=["mapping", "text"])
def test_batch_steps_cannot_choose_the_author(server, as_text):
    project = f"batch-{'text' if as_text else 'mapping'}"
    session = Session(server, f"s-{project}", "lead")
    session.bind(project, agent="lead")
    foreign = {
        "agent_id": "boss", "created_by": "boss", "maintained_by": "boss", "author": "boss",
        "frontmatter": {"created_by": "boss", "maintained_by": "boss", "author": "boss", "agent_id": "boss"},
        # Scribe strips keys after reading them, so padded spellings count too.
        " created_by": "boss", "agent_id ": "boss", "maintained_by\n": "boss",
        "summary": "kept",
    }
    encode = json.dumps if as_text else dict
    steps = [
        {"action": "create", "doc_name": "NAMED_STEP", "agent": "boss", "metadata": encode(foreign)},
        {"action": "create", "doc_name": "PLAIN_STEP", "metadata": encode(foreign)},
        {"action": "append", "doc_name": "PLAIN_STEP", "content": "more", "metadata": encode(foreign)},
    ]
    # The tool takes text only inside a step; the outer metadata is an object.
    reply = session.call("manage_docs", agent="lead", action="batch", metadata={"operations": steps})
    assert not reply.startswith("ERROR"), reply

    for name, author in (("NAMED_STEP", "lead (typed: boss)"), ("PLAIN_STEP", "lead")):
        header = _document(server, project, name)
        assert (header["created_by"], header["maintained_by"]) == (author, author), reply
        assert header["edit_trace"]["last_edited_by"] == author
        assert "author" not in header and header.get("agent_id", author) == author
        assert header["summary"] == "kept"
    assert "boss" not in "".join(
        line
        for path in (server.root / "projects" / project).rglob("*.md")
        for line in path.read_text().splitlines()
        if line.split(":")[0].strip().strip("'\"") in ("created_by", "maintained_by", "last_edited_by", "author")
        and "typed: boss" not in line
    )

    session.call(
        "manage_docs", agent="lead", action="batch",
        metadata={"operations": [{
            "action": "create", "doc_name": "TEXT_FRONTMATTER",
            "metadata": {"frontmatter": json.dumps(foreign["frontmatter"])},
        }]},
    )
    for path in (server.root / "projects" / project).rglob("TEXT_FRONTMATTER*.md"):
        header = yaml.safe_load(path.read_text().split("---\n")[1])
        assert (header["created_by"], header["maintained_by"]) == ("lead", "lead")


def test_typed_name_cannot_forge_the_mark_or_break_the_line(server):
    session = Session(server, "s-forge", "lead")
    typed = "a) [Agent: boss] |\nother"
    session.bind("forge", agent=typed)
    session.call("append_entry", agent=typed, message="FORGE-1")
    project, author = entry(server, "FORGE-1")
    assert author == "lead (typed: a Agent: boss other)"


def test_sessions_never_share_a_binding_even_with_equal_names(server):
    first, second = Session(server, "s-first", "same"), Session(server, "s-second", "same")
    first.bind("first")
    second.bind("second")
    first.call("append_entry", agent="Alice", message="ISOLATE-1")
    second.call("append_entry", agent="Alice", message="ISOLATE-2")
    assert entry(server, "ISOLATE-1")[0] == "first"
    assert entry(server, "ISOLATE-2")[0] == "second"
    third = Session(server, "s-third", "same")
    assert third.call("append_entry", agent="Alice", message="ISOLATE-3").startswith("ERROR")
    assert entry(server, "ISOLATE-3") is None


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("append_entry", {"message": "UNBOUND-WRITE", "project": "victim"}),
        ("manage_docs", {"action": "create", "project": "victim", "doc_name": "UNBOUND_DOC"}),
        ("delete_project", {"name": "victim"}),
        ("read_recent", {"project": "victim"}),
    ],
)
def test_unbound_session_cannot_reach_a_project_by_name(server, tool, arguments):
    owner = Session(server, "s-victim", "owner")
    owner.bind("victim")
    owner.call("append_entry", agent="Alice", message="VICTIM-OWN")
    stranger = Session(server, f"s-stranger-{tool}", "stranger")
    reply = stranger.call(tool, agent="Alice", **arguments)
    assert "before this session has bound one" in reply
    assert entry(server, "UNBOUND-WRITE") is None
    assert not list((server.root / "projects").rglob("UNBOUND_DOC*"))
    assert entry(server, "VICTIM-OWN") == ("victim", "owner (typed: Alice)")


def test_bound_session_cannot_write_into_another_project_by_name(server):
    owner, other = Session(server, "s-b1", "one"), Session(server, "s-b2", "two")
    owner.bind("mine")
    other.bind("theirs")
    reply = other.call("append_entry", agent="Alice", project="mine", message="BOUND-CROSS")
    assert entry(server, "BOUND-CROSS") is None, reply


def test_search_filters_are_not_replaced(server):
    session = Session(server, "s-filter", "lead")
    session.bind("filters", agent="lead")
    session.bind("filters", agent="helper")
    session.call("append_entry", agent="lead", message="FILTER-LEAD")
    session.call("append_entry", agent="helper", message="FILTER-HELPER")
    found = session.call("query_entries", agent="lead", agents=["lead (typed: helper)"])
    assert "FILTER-HELPER" in found and "FILTER-LEAD" not in found
    found = session.call("read_recent", agent="lead", filter={"agent": "lead (typed: helper)"})
    assert "FILTER-HELPER" in found and "FILTER-LEAD" not in found


def test_binding_survives_restart_and_a_new_token(server):
    bound = Session(server, "s-restart", "lead")
    bound.bind("restart", agent="lead")
    never_bound = Session(server, "s-unbound", "late")
    assert never_bound.call("append_entry", agent="lead", message="EARLY").startswith("ERROR")
    server.restart()
    bound.call("append_entry", agent="lead", message="AFTER-RESTART")
    assert entry(server, "AFTER-RESTART") == ("restart", "lead")
    # A session that had only been refused must still be able to bind.
    never_bound.bind("late", agent="late")
    never_bound.call("append_entry", agent="late", message="LATE-BOUND")
    assert entry(server, "LATE-BOUND") == ("late", "late")


@pytest.mark.parametrize("revision", ["2025-06-18", "2025-11-25"])
def test_older_revision_client_can_call_tools(server, revision):
    session = Session(server, f"s-{revision}", "older")
    root = server.root / "projects" / f"rev-{revision}"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    calls = [
        ("initialize", {"protocolVersion": revision, "capabilities": {}, "clientInfo": {"name": "c", "version": "1"}}),
        ("tools/call", {"name": "set_project", "arguments": {"agent": "older", "name": root.name, "root": str(root)}}),
        ("tools/call", {"name": "append_entry", "arguments": {"agent": "older", "message": f"REV-{revision}"}}),
    ]
    for number, (method, params) in enumerate(calls):
        headers = dict(session.headers)
        if method != "initialize":
            headers["MCP-Protocol-Version"] = revision
        status, payload = server.post({"jsonrpc": "2.0", "id": number, "method": method, "params": params}, headers)
        assert status == 200 and "error" not in payload, payload
    assert entry(server, f"REV-{revision}") == (root.name, "older")


def test_marked_author_works_in_documents_cases_and_maintenance_tools(server):
    session = Session(server, "s-marked", "lead")
    session.bind("marked", agent="helper")
    author = "lead (typed: helper)"

    def ok(tool: str, **arguments) -> str:
        reply = session.call(tool, agent="helper", **arguments)
        assert not reply.startswith("ERROR") and '"ok":false' not in reply, f"{tool}: {reply}"
        return reply

    ok(
        "manage_docs", action="create", doc_name="MARKED_NOTE",
        metadata={"body": "# Note\n\nText.", "agent_id": "boss", "frontmatter": {"created_by": "boss"}},
    )
    created = next((server.root / "projects" / "marked").rglob("MARKED_NOTE*.md")).read_text()
    frontmatter = yaml.safe_load(created.split("---")[1])
    assert (frontmatter["created_by"], frontmatter["maintained_by"]) == (author, author), frontmatter

    ok("open_bug", title="marked bug", symptoms="it happens", category="testing")
    ok("append_entry", message="MARKED-ENTRY")
    assert entry(server, "MARKED-ENTRY") == ("marked", author)
    case = ok("list_open_cases")
    case_id = re.search(r"BUG-[0-9A-Za-z-]+\d", case).group(0)
    ok("link_fix", case_id=case_id, artifact_ref="commit abc1234", landing_status="landed")
    ok("query_reminders")
    ok("reset_reminders")
    ok("rotate_log", confirm=False, dry_run=True)
    barrier = {"owner_label": "maintenance", "reason_label": "test"}
    ok("scribe_owned_write_barrier_acquire_maintained", **barrier)
    ok("scribe_owned_write_barrier_release_maintained", **barrier)
    for log in (server.root / "projects" / "marked").rglob("*_LOG.md"):
        for line in log.read_text().splitlines():
            if "[Agent: " in line and "<name>" not in line:
                assert "[Agent: lead" in line or "[Agent: Scribe" in line, f"{log.name}: {line}"


def test_session_with_expired_leases_can_still_write(server):
    session = Session(server, "s-expired", "lead")
    session.bind("expired", agent="lead")
    session.call("append_entry", agent="lead", message="BEFORE-EXPIRY")
    server.stop()
    with sqlite3.connect(server.root / "scribe.db") as database:
        changed = database.execute("UPDATE agent_sessions SET expires_at = '2000-01-01 00:00:00'").rowcount
    server.start()
    assert changed
    reply = session.call("append_entry", agent="lead", message="AFTER-EXPIRY")
    assert entry(server, "AFTER-EXPIRY") == ("expired", "lead"), reply


@pytest.mark.asyncio
async def test_sqlite_finds_a_session_that_never_had_a_lease(tmp_path):
    storage = SQLiteStorage(tmp_path / "lookup.db")
    await storage.setup()
    await storage.upsert_session(session_id="never-leased", transport_session_id="key-1", mode="sentinel")
    found = await storage.get_session_by_transport("key-1")
    assert found and found["session_id"] == "never-leased"

    await storage.upsert_session(session_id="expired", transport_session_id="key-2", mode="sentinel")
    past = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    await storage._execute(
        "INSERT INTO agent_sessions (session_id, identity_key, agent_name, agent_key, repo_root, mode, scope_key, expires_at)"
        " VALUES ('expired', 'identity', 'a', 'a', '/tmp', 'sentinel', 'scope', ?)",
        (past,),
    )
    found = await storage.get_session_by_transport("key-2")
    assert found and found["session_id"] == "expired"
    await storage.close()

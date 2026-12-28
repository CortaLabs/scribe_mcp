"""Explicit offline release gate; ordinary test runs need no local artifacts.

Select with ``-m manual`` and supply absolute SCRIBE_TOKEN_WHEEL,
SCRIBE_TOKEN_SDIST and SCRIBE_TOKEN_WHEELHOUSE paths. All writes, including
fresh builds and installs, belong to disposable pytest fixtures. Neither the
parent environment nor an editable/source import supplies the subject.

Success prints a compact summary. Full evidence stays in the
``token_distribution`` record_property; callers can retain it with
``-o junit_family=xunit1 --junitxml=PATH``.
"""

import email
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile

import pytest


pytestmark = [pytest.mark.manual, pytest.mark.regression, pytest.mark.startup,
              pytest.mark.usefixtures("test_agent")]

# Independently fixed acquisition pins, never read from the subject's constants.
_RESOURCES = {
    "vocab.bpe": (456318, "1ce1664773c50f3e0cc8842619a93edc4624525b728b188a9e0be33b7726adc5", "gpt-2/encodings/main/vocab.bpe"),
    "encoder.json": (1042301, "196139668be63f3b5d6574427317ae82f612a97c5d1cdaf36ed2256dbf636783", "gpt-2/encodings/main/encoder.json"),
    "r50k_base.tiktoken": (835554, "306cd27f03c1a714eca7108e03d66b7dc042abe8c258b44c199a7ed9838dd930", "encodings/r50k_base.tiktoken"),
    "p50k_base.tiktoken": (836186, "94b5ca7dff4d00767bc256fdd1b27e5b17361d7b8a5f968547f9f23eb70d2069", "encodings/p50k_base.tiktoken"),
    "cl100k_base.tiktoken": (1681126, "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7", "encodings/cl100k_base.tiktoken"),
    "o200k_base.tiktoken": (3613922, "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d", "encodings/o200k_base.tiktoken"),
}
_RECIPES = ("gpt2", "r50k_base", "p50k_base", "p50k_edit", "cl100k_base", "o200k_base", "o200k_harmony")
_NOTICE_SHA256 = "b7487b500a211cf4da5359ad822dc1c065f045b0351bea9f0df95e17ec37265e"
_CORPUS = ["", "alpha beta gamma", "  \t  \n\n", "line1\r\nline2\r\n",
           "!?:;-- ()[]{}", "def f(x):\n    return x ** 2  # café\n",
           "café 漢字 العربية русский हिन्दी", "e\u0301 a\u0308", "😀👩🏽‍💻🇨🇦",
           "long text: 漢😀\r\n" * 256, "a\ud800b\udfff"]
_SPECIAL_TEXT = ["lead <|endofprompt|> middle <|reserved_200018|> tail",
                 "<|endoftext|>A<|reserved_200018|>B<|endofprompt|>"]


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _input(name, directory=False):
    value = os.environ.get(name)
    assert value, f"explicit release gate requires {name}"
    path = Path(value)
    assert path.is_absolute(), f"{name} must be absolute"
    assert path.is_dir() if directory else path.is_file(), f"missing {name}: {path}"
    return path.resolve()


def _environment(root, cache="empty"):
    root.mkdir(parents=True)
    home, temporary, cwd = (root / name for name in ("home", "tmp", "cwd"))
    for path in (home, temporary, cwd):
        path.mkdir()
    # Allowlist: no ambient DSN, credentials, Council, PYTHONPATH or editable env.
    env = {"PATH": os.defpath, "HOME": str(home), "TMPDIR": str(temporary),
           "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONNOUSERSITE": "1", "PIP_CONFIG_FILE": os.devnull,
           "PIP_NO_INDEX": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1",
           "SCRIBE_MODE": "standalone", "SCRIBE_STORAGE_BACKEND": "sqlite",
           "SCRIBE_DISABLE_DOTENV": "1", "SCRIBE_ROOT": str(cwd),
           "SCRIBE_DB_PATH": str(root / "db.sqlite"),
           "SCRIBE_STATE_PATH": str(root / "state.json"),
           "TIKTOKEN_CACHE_DIR": "", "DATA_GYM_CACHE_DIR": ""}
    if cache == "hostile":
        for variable in ("TIKTOKEN_CACHE_DIR", "DATA_GYM_CACHE_DIR"):
            path = root / variable
            path.write_bytes(b"hostile cache sentinel")
            env[variable] = str(path)
    return env, cwd


def _run(python, arguments, env, cwd, payload=None, timeout=180):
    result = subprocess.run([str(python), *arguments], env=env, cwd=cwd,
                            input=json.dumps(payload) if payload is not None else None,
                            text=True, capture_output=True, timeout=timeout)
    assert result.returncode == 0, f"child exit {result.returncode}\n{result.stdout}\n{result.stderr}"
    return result.stdout



# Approved public data identities for the 3.3.83 release envelope. These mirror
# pyproject package-data/data-files and MANIFEST.in; they are not learned from
# the archive under test. Python source remains an explicit public category.
_PUBLIC_PACKAGE_DATA = frozenset("""
config/boundary_rules_schema.json
config/downstream_seed_manifest.yaml
config/global_log_config.json
config/log_config.json
config/mcp_config.json
config/reminder_config.json
config/reminder_rules.json
config/reminders/en-US.json
config/scribe_config_template.yaml
db/init.sql
db/postgres_migrations/001_jsonb_indexes.sql
db/postgres_migrations/002_query_path_indexes.sql
db/postgres_migrations/003_legacy_document_tables.sql
db/postgres_migrations/004_tool_call_correlation_metadata.sql
db/postgres_migrations/005_apply_preview_receipts.sql
db/postgres_migrations/006_unique_transport_session_index.sql
db/postgres_migrations/007_reliability_receipts.sql
db/postgres_migrations/008_session_binding_api.sql
plugins_bundle/claude/.claude-plugin/plugin.json
plugins_bundle/claude/.mcp.json
plugins_bundle/claude/agents/scribe-architect.md
plugins_bundle/claude/agents/scribe-bug-hunter.md
plugins_bundle/claude/agents/scribe-coder.md
plugins_bundle/claude/agents/scribe-doc-writer.md
plugins_bundle/claude/agents/scribe-research-analyst.md
plugins_bundle/claude/agents/scribe-review-agent.md
plugins_bundle/claude/agents/scribe-security-agent.md
plugins_bundle/claude/bin/protect-managed-docs.sh
plugins_bundle/claude/hooks/hooks.json
plugins_bundle/claude/skills/scribe-integration/SKILL.md
plugins_bundle/claude/skills/scribe-onboarding/SKILL.md
plugins_bundle/codex/.app.json
plugins_bundle/codex/.codex-plugin/plugin.json
plugins_bundle/codex/.mcp.json
plugins_bundle/codex/agents/scribe-architect.toml
plugins_bundle/codex/agents/scribe-bug-hunter.toml
plugins_bundle/codex/agents/scribe-coder.toml
plugins_bundle/codex/agents/scribe-doc-writer.toml
plugins_bundle/codex/agents/scribe-research-analyst.toml
plugins_bundle/codex/agents/scribe-review-agent.toml
plugins_bundle/codex/agents/scribe-security-agent.toml
plugins_bundle/codex/assets/agents.json
plugins_bundle/codex/assets/agents/scribe-architect.md
plugins_bundle/codex/assets/agents/scribe-bug-hunter.md
plugins_bundle/codex/assets/agents/scribe-coder.md
plugins_bundle/codex/assets/agents/scribe-doc-writer.md
plugins_bundle/codex/assets/agents/scribe-research-analyst.md
plugins_bundle/codex/assets/agents/scribe-review-agent.md
plugins_bundle/codex/assets/agents/scribe-security-agent.md
plugins_bundle/codex/marketplace.json
plugins_bundle/codex/skills/scribe-integration/SKILL.md
plugins_bundle/codex/skills/scribe-onboarding/SKILL.md
py.typed
templates/custom/project_header.md
templates/documents/AGENT_REPORT_CARD_TEMPLATE.md
templates/documents/ARCHITECTURE_GUIDE_TEMPLATE.md
templates/documents/BUG_LOG_TEMPLATE.md
templates/documents/BUG_REPORT_TEMPLATE.md
templates/documents/CHECKLIST_TEMPLATE.md
templates/documents/DOC_LOG_TEMPLATE.md
templates/documents/GLOBAL_PROGRESS_LOG_TEMPLATE.md
templates/documents/PHASE_PLAN_TEMPLATE.md
templates/documents/PROGRESS_LOG_TEMPLATE.md
templates/documents/RESEARCH_REPORT_TEMPLATE.md
templates/documents/REVIEW_REPORT_TEMPLATE.md
templates/documents/SECURITY_LOG_TEMPLATE.md
templates/documents/SECURITY_REPORT_TEMPLATE.md
templates/documents/base_document.md
templates/documents/base_log.md
templates/fragments/api_endpoints.md
templates/fragments/directory_structure.md
templates/fragments/testing_strategy.md
""".split())

_PUBLIC_CONFIG_SHA256 = {
    "config/boundary_rules_schema.json": "2a028f84719fff75f03781162d30d58c3ce4758bb1902a004956de2fe092d9ee",
    "config/downstream_seed_manifest.yaml": "8e841e71828842ab2f4438e894304aa20b1c86005718595d0bb51f07c4006d75",
    "config/global_log_config.json": "7688cfb1b1a5313788dfe7ebf2370e4b4eae3f3df7aaee17e08243d22a3f918b",
    "config/log_config.json": "a2a28ddbceecc4ac6e6e16e449b4c3668674826b6bfe3293584a0f2b169f1955",
    "config/mcp_config.json": "ccee7a95406f6e4d93f9beecbf7789e4bc843890fdc17937cfa9fb7aedf2e2d0",
    "config/reminder_config.json": "f39fc81617cbb13e46f51017c2d4c4b4ef18f60bd945eb48fd6bbb26fd8bc514",
    "config/reminder_rules.json": "cd57188df8dd9af55a82fec534c2f235010185780ff6c6fa85eef44f324bc306",
    "config/reminders/en-US.json": "157ce382c0d3c3110cb6bff4a5370cf53f10d9644ed894f6bd560f3895187d94",
    "config/scribe_config_template.yaml": "3991ca48f3ea1fe69f9f94de45abaa276e89bd312b04ea0af7ac87e81aa81bb7",
    "plugins_bundle/claude/.claude-plugin/plugin.json": "9ba4e430636a412d9b90e062e8f6217c6f06a6a40ac106747ba59713da05e0cf",
    "plugins_bundle/claude/.mcp.json": "ccee7a95406f6e4d93f9beecbf7789e4bc843890fdc17937cfa9fb7aedf2e2d0",
    "plugins_bundle/claude/hooks/hooks.json": "dd44767309290cb0b04d3c4bb7bff7ae7affba29ead15a2242123909ae96c126",
    "plugins_bundle/codex/.app.json": "1284c18c07b6548843fdcaa9ff0cb0d2dd61d029248cfa3f93a2dddeba55d0fb",
    "plugins_bundle/codex/.codex-plugin/plugin.json": "48a37c060aa265ee2934685013554c5e2d92409d717296b5e4296f3da1b5d619",
    "plugins_bundle/codex/.mcp.json": "ccee7a95406f6e4d93f9beecbf7789e4bc843890fdc17937cfa9fb7aedf2e2d0",
    "plugins_bundle/codex/agents/scribe-architect.toml": "e4e32550e63ee13d6b789794c78878a48048dd095869f5b451326e1efec6c1cb",
    "plugins_bundle/codex/agents/scribe-bug-hunter.toml": "3dfe0a5e6392c4b0fc8a36b0b00d7dd7fcab4218051a93e0054a1b58bc2749a6",
    "plugins_bundle/codex/agents/scribe-coder.toml": "c69ae9d6301e48797fb374067730b24aeed8c81ce1b7f345ef98132cc3cccbb8",
    "plugins_bundle/codex/agents/scribe-doc-writer.toml": "9321afb80d35544295826d74fa41ed14032594ec694ac91a32341b3ee3bcd65b",
    "plugins_bundle/codex/agents/scribe-research-analyst.toml": "9c36a00045cdcf5f31f293c89fd6f36e1ea1b5438c65d6facbc5f8c94f2a57c8",
    "plugins_bundle/codex/agents/scribe-review-agent.toml": "098bcee69b0aeadae0764ca381dcdbe840433ccc67554e2b53e00c6bb4bb8023",
    "plugins_bundle/codex/agents/scribe-security-agent.toml": "c69fbe1c629c0e68fe877268b4eef7eb801f3a07b1d48eb31ce76c3c137c5753",
    "plugins_bundle/codex/assets/agents.json": "ec1ca61e3783c8b2f44f20b2ddb5c3924835d94637d852671400773ee906b279",
    "plugins_bundle/codex/marketplace.json": "37b8cf055d77b03119d4c4874aa70a193a5fd785ec0dad8d063e4aadbca23da6",
}
_PUBLIC_WHEEL_DOC_DATA = frozenset("""
BRIDGE_DEVELOPMENT.md
COMPATIBILITY_MATRIX.md
DOCUMENT_TOPOLOGY.md
GLOBAL_DEPLOYMENT_GUIDE.md
INSTALL_AND_BOOTSTRAP.md
README.md
RELEASE_FILE_MAP.md
RELEASE_SURFACE.md
REMOTE_CLIENT.md
STARTUP_PROBE_CONTRACT.md
Scribe_Usage.md
TEMPLATE_VARIABLES.md
TOUR.md
examples/mcp.json.example
examples/opencode.json.example
guides/LIVE_MCP_IMPACT_REPORT_2026-04-17.md
guides/hooks_setup.md
guides/manage_docs_agent_guide.md
guides/manage_docs_troubleshooting.md
guides/scribe_onboarding_prompt.md
mcp_server_guide.md
next_steps.md
skills/scribe-integration/SKILL.md
whitepapers/scribe_mcp_whitepaper.md
""".split())

_PUBLIC_SDIST_FILES = frozenset("""
LICENSE
MANIFEST.in
PKG-INFO
README.md
deploy/README.md
docs/BRIDGE_DEVELOPMENT.md
docs/COMPATIBILITY_MATRIX.md
docs/DOCUMENT_TOPOLOGY.md
docs/GLOBAL_DEPLOYMENT_GUIDE.md
docs/INSTALL_AND_BOOTSTRAP.md
docs/RELEASE_FILE_MAP.md
docs/RELEASE_SURFACE.md
docs/REMOTE_CLIENT.md
docs/STARTUP_PROBE_CONTRACT.md
docs/Scribe_Usage.md
docs/TEMPLATE_VARIABLES.md
docs/TOUR.md
docs/examples/mcp.json.example
docs/examples/opencode.json.example
docs/guides/LIVE_MCP_IMPACT_REPORT_2026-04-17.md
docs/guides/hooks_setup.md
docs/guides/manage_docs_agent_guide.md
docs/guides/manage_docs_troubleshooting.md
docs/guides/scribe_onboarding_prompt.md
docs/mcp_server_guide.md
docs/next_steps.md
docs/whitepapers/scribe_mcp_whitepaper.md
pyproject.toml
setup.cfg
skills/scribe-integration/SKILL.md
skills/scribe-onboarding/SKILL.md
tests/fixtures/tokenizer/cl100k_base.tiktoken
""".split())


def _assert_public_archive_member(name, digest, version, wheel):
    """Closed public data inventory, not a universal secret-content scanner."""
    context = name[:160]
    assert "\\" not in name, f"unapproved archive path: {context}"
    if wheel:
        metadata_root = f"scribe_mcp-{version}.dist-info/"
        if name.startswith(metadata_root):
            assert name.removeprefix(metadata_root) in {
                "METADATA", "WHEEL", "RECORD", "entry_points.txt",
                "top_level.txt", "licenses/LICENSE",
            }, f"unapproved wheel metadata: {context}"
            return
        doc_root = f"scribe_mcp-{version}.data/data/share/doc/scribe-mcp/"
        if name.startswith(doc_root):
            assert name.removeprefix(doc_root) in _PUBLIC_WHEEL_DOC_DATA, f"unapproved public document: {context}"
            return
        relative = name
    else:
        source_root = f"scribe_mcp-{version}/"
        assert name.startswith(source_root), f"unapproved source root: {context}"
        relative = name.removeprefix(source_root)
        egg_root = "src/scribe_mcp.egg-info/"
        if relative.startswith(egg_root):
            assert relative.removeprefix(egg_root) in {
                "PKG-INFO", "SOURCES.txt", "dependency_links.txt",
                "entry_points.txt", "requires.txt", "top_level.txt",
            }, f"unapproved source metadata: {context}"
            return
        if relative in _PUBLIC_SDIST_FILES:
            if relative == "tests/fixtures/tokenizer/cl100k_base.tiktoken":
                assert digest == _RESOURCES["cl100k_base.tiktoken"][1], "changed public tokenizer fixture"
            return
        if relative.startswith("tests/") and not any(p.startswith(".") for p in relative.split("/")):
            assert relative.endswith(".py") or (
                relative.startswith("tests/fixtures/") and relative.endswith(".md")
            ), f"unapproved test payload: {context}"
            return
        assert relative.startswith("src/"), f"unapproved source payload: {context}"
        relative = relative.removeprefix("src/")
    assert relative.startswith("scribe_mcp/"), f"unapproved package root: {context}"
    package_path = relative.removeprefix("scribe_mcp/")
    if package_path.endswith(".py") and not any(p.startswith(".") for p in package_path.split("/")):
        return
    token_data = {"utils/token_data/" + filename for filename in _RESOURCES} | {"utils/token_data/NOTICE.md"}
    assert package_path in _PUBLIC_PACKAGE_DATA | token_data, f"unapproved package data: {context}"
    if package_path in _PUBLIC_CONFIG_SHA256:
        assert digest == _PUBLIC_CONFIG_SHA256[package_path], f"changed public configuration: {context}"

def _archive(path):
    """Inspect real archives without extracting any archive-selected paths."""
    compressed = {}
    if path.suffix == ".whl":
        with zipfile.ZipFile(path) as archive:
            assert len(archive.namelist()) == len(set(archive.namelist()))
            contents = {info.filename: archive.read(info) for info in archive.infolist()}
            compressed = {info.filename: info.compress_size for info in archive.infolist()}
    else:
        with tarfile.open(path) as archive:
            members = archive.getmembers()
            assert all(not m.issym() and not m.islnk() for m in members)
            contents = {m.name: archive.extractfile(m).read() for m in members if m.isfile()}
            assert len(contents) == sum(m.isfile() for m in members)
    for name, data in contents.items():
        parts = Path(name).parts
        assert not name.startswith("/") and all(p != chr(46) * 2 for p in parts)
        assert not set(parts) & {".council", ".scribe", ".claude", ".codex", ".venv", ".git", "__pycache__"}, name
        assert not any(p == ".env" or p.startswith(".env.") for p in parts), name
        assert not name.endswith((".key", ".pem", ".sqlite", ".db", ".pyc")), name
        assert not any(secret in data for secret in (b"-----BEGIN PRIVATE KEY-----", b"-----BEGIN OPENSSH PRIVATE KEY-----")), name
    def unique(suffix):
        found = [(n, b) for n, b in contents.items() if n.endswith(suffix)]
        assert len(found) == 1, (path, suffix, [n for n, _ in found])
        return found[0]
    resources = {}
    for filename, (length, digest, _) in _RESOURCES.items():
        name, data = unique("scribe_mcp/utils/token_data/" + filename)
        assert len(data) == length and _sha(data) == digest, (path, filename)
        resources[filename] = data
    notice_name, notice = unique("scribe_mcp/utils/token_data/NOTICE.md")
    assert _sha(notice) == _NOTICE_SHA256, "full approved third-party notice changed"
    text = notice.decode()
    for filename, (length, digest, suffix) in _RESOURCES.items():
        assert filename in text and digest in text and str(length) in text and suffix in text
    for clause in ("Permission is hereby granted, free of charge", "THE SOFTWARE IS PROVIDED", "Shantanu Jain", "OpenAI"):
        assert clause in text
    recipe_name, recipe = unique("scribe_mcp/utils/tokens.py")
    metadata = [data for name, data in contents.items() if name.endswith((".dist-info/METADATA", "/PKG-INFO"))]
    assert metadata
    for raw in metadata:
        message = email.message_from_bytes(raw)
        assert message["Name"].replace("_", "-") == "scribe-mcp"
        assert "tiktoken==0.14.0" in [v.replace(" ", "") for v in message.get_all("Requires-Dist", [])]
    version = email.message_from_bytes(metadata[0])["Version"]
    for name, data in contents.items():
        _assert_public_archive_member(name, _sha(data), version, path.suffix == ".whl")
    return {"resources": resources, "notice": notice, "recipe": recipe,
            "version": email.message_from_bytes(metadata[0])["Version"],
            "evidence": {"path": str(path), "sha256": _sha(path.read_bytes()),
                         "bytes": path.stat().st_size, "resource_raw_bytes": sum(map(len, resources.values())),
                         "notice_raw_bytes": len(notice),
                         "token_data_raw_bytes": sum(map(len, resources.values())) + len(notice),
                         "token_data_compressed_bytes": sum(compressed.get(n, 0) for n in contents if "/token_data/" in n) if compressed else None,
                         "notice_sha256": _sha(notice), "recipe_sha256": _sha(recipe)}}


# Shared guard is installed BEFORE third-party or Scribe imports. It counts
# caught failures too. Audit hooks cover cache reads, network and env mutations.
_GUARD = r'''
import sys, os, json, socket, pathlib, hashlib, builtins
from pathlib import Path
request = json.load(sys.stdin)
attempts = []
cache_paths = [os.environ.get(k, "") for k in ("TIKTOKEN_CACHE_DIR", "DATA_GYM_CACHE_DIR")]
initial_environment = dict(os.environ)
phase = "imports"
def denied(*a, **kw):
    attempts.append("network/upstream")
    raise AssertionError("forbidden network/upstream attempt")
socket.socket.connect = denied
socket.socket.connect_ex = denied
socket.create_connection = denied
socket.getaddrinfo = denied
def audit(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "http.client.connect", "http.client.send"}:
        denied()
    if event in {"os.putenv", "os.unsetenv"}:
        attempts.append(event)
        raise AssertionError("global environment mutation")
    if event in {"os.mkdir", "os.rmdir", "os.remove", "os.rename", "os.chmod", "os.utime", "os.link", "os.symlink"}:
        package = request.get("package", "")
        if package and any(isinstance(p, str) and (p == package or p.startswith(package + os.sep)) for p in args):
            attempts.append("package mutation")
            raise AssertionError("installed package mutation attempt")
    if event == "open" and args and isinstance(args[0], (str, bytes)):
        path = os.fsdecode(args[0])
        mode = args[1] or ""
        flags = args[2] if len(args) > 2 else 0
        writing = any(c in mode for c in "wax+") or flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC)
        package = request.get("package", "")
        if package and (path == package or path.startswith(package + os.sep)) and writing:
            attempts.append("package write")
            raise AssertionError("installed package write attempt")
        if request["role"] == "subject" and ("data-gym-cache" in Path(path).parts or any(p and (path == p or path.startswith(p + os.sep)) for p in cache_paths)):
            attempts.append("cache")
            raise AssertionError("tokenizer cache access")
        if ".scribe_metrics" in Path(path).parts:
            attempts.append("metrics")
            raise AssertionError("metrics I/O")
        if phase == "lazy" and "token_data" in Path(path).parts:
            attempts.append("eager resource")
            raise AssertionError("lazy path read token resource")
sys.addaudithook(audit)
import urllib.request, http.client
urllib.request.urlopen = denied
http.client.HTTPConnection.connect = denied
import requests
requests.sessions.Session.request = denied
'''


_ORACLE = _GUARD + r'''
import tiktoken, tiktoken.model
assert tiktoken.__version__ == "0.14.0"
answer = {"origin": tiktoken.__file__, "encodings": {}}
for name in request["recipes"]:
    encoder = tiktoken.get_encoding(name)
    ids = [encoder.encode(text) for text in request["corpus"]]
    specials = encoder._special_tokens
    answer["encodings"][name] = {
        "ids": ids, "decoded": [encoder.decode_bytes(row).hex() for row in ids],
        "specials": specials, "special_ids": {s: encoder.encode(s, allowed_special={s}, disallowed_special=()) for s in specials},
        "literal": encoder.encode("|".join(specials), disallowed_special=()),
        "special_text": [encoder.encode(s, allowed_special="all") for s in request["special_text"]],
        "pattern": encoder._pat_str, "n_vocab": encoder.n_vocab}
answer["concrete"] = tiktoken.model.MODEL_TO_ENCODING
answer["prefixes"] = tiktoken.model.MODEL_PREFIX_TO_ENCODING
models = dict(tiktoken.model.MODEL_TO_ENCODING)
models.update({p + "FAKE-20261102": tiktoken.encoding_name_for_model(p + "FAKE-20261102") for p in tiktoken.model.MODEL_PREFIX_TO_ENCODING})
answer["models"] = models
assert attempts == [] and dict(os.environ) == initial_environment
print(json.dumps(answer))
'''


_SUBJECT = _GUARD + r'''
import importlib.metadata, importlib.util, platform, io, asyncio
from concurrent.futures import ThreadPoolExecutor
phase = "lazy"
import scribe_mcp.server as server
server.tools.ensure_all_tools_loaded()
import scribe_mcp.tools.read_file as reader
import scribe_mcp.utils.tokens as tokens
from scribe_mcp.utils.tokens import TokenEstimator
cheap = TokenEstimator()
assert cheap.estimate_tokens("alpha beta gamma", exact=False) == 4
assert "tiktoken" not in sys.modules and not cheap._encoder_initialized
assert reader._tiktoken_encoder is None
phase = "native"
import tiktoken, tiktoken.model, tiktoken.registry, tiktoken.load
import tiktoken_ext.openai_public as upstream
import tiktoken._tiktoken as native
registry_before = dict(tiktoken.registry.ENCODINGS)
assert tiktoken.__version__ == "0.14.0"
assert importlib.metadata.version("scribe-mcp") == request["version"]
assert importlib.metadata.version("mcp") == "2.3.0"
assert hashlib.sha256(Path(tokens.__file__).read_bytes()).hexdigest() == request["recipe_sha256"]
prefix = Path(sys.prefix).resolve()
origins = {"tokens": tokens.__file__, "reader": reader.__file__, "tiktoken": tiktoken.__file__, "native": native.__file__}
for name, origin in origins.items():
    assert Path(origin).resolve().is_relative_to(prefix), (name, origin, prefix)
assert native.__file__.endswith(tuple(importlib.machinery.EXTENSION_SUFFIXES))
assert not os.environ.get("PYTHONPATH")
assert not any(Path(item or os.getcwd()).name == "src" for item in sys.path)
for distribution in importlib.metadata.distributions():
    direct = distribution.read_text("direct_url.json")
    assert not direct or not json.loads(direct).get("dir_info", {}).get("editable")
for module, names in [(tiktoken, ["get_encoding", "encoding_for_model"]),
                      (tiktoken.model, ["get_encoding"]), (tiktoken.registry, ["get_encoding"]),
                      (tiktoken.load, ["read_file", "read_file_cached", "load_tiktoken_bpe", "data_gym_to_mergeable_bpe_ranks"]),
                      (upstream, request["recipes"])]:
    for name in names:
        setattr(module, name, denied)
oracle = request["oracle"]
models = {"gpt2": "gpt2", "r50k_base": "davinci", "p50k_base": "text-davinci-003",
          "p50k_edit": "text-davinci-edit-001", "cl100k_base": "gpt-4", "o200k_base": "gpt-4o", "o200k_harmony": "gpt-oss-20b"}
encoders = {}
for name, model in models.items():
    print("native recipe " + name, file=sys.stderr, flush=True)
    estimator = TokenEstimator(model)
    encoder = estimator._get_encoder()
    encoders[name] = encoder
    assert type(encoder) is tiktoken.Encoding
    assert type(encoder._core_bpe) is native.CoreBPE
    expected = oracle["encodings"][name]
    assert encoder.name == name and encoder._pat_str == expected["pattern"]
    assert encoder.n_vocab == expected["n_vocab"] and encoder._special_tokens == expected["specials"]
    for text, ids, decoded in zip(request["corpus"], expected["ids"], expected["decoded"]):
        assert encoder.encode(text) == ids and estimator.estimate_tokens(text) == len(ids)
        assert encoder.decode_bytes(ids).hex() == decoded
        if not any(0xD800 <= ord(c) <= 0xDFFF for c in text):
            assert encoder.decode(ids) == text
    for special, ids in expected["special_ids"].items():
        assert encoder.encode(special, allowed_special={special}, disallowed_special=()) == ids
        try:
            estimator.estimate_tokens(special)
        except ValueError:
            pass
        else:
            raise AssertionError("estimator allowed reserved text")
    assert encoder.encode("|".join(expected["specials"]), disallowed_special=()) == expected["literal"]
    for text, ids in zip(request["special_text"], expected["special_text"]):
        assert encoder.encode(text, allowed_special="all") == ids
    # Harmony's two spellings share an ID. Reverse spelling is deliberately
    # unspecified; compare encode IDs, never require a canonical decode string.
    assert isinstance(encoder.__getstate__(), dict)
assert tiktoken.model.MODEL_TO_ENCODING == oracle["concrete"]
assert tiktoken.model.MODEL_PREFIX_TO_ENCODING == oracle["prefixes"]
all_models = dict(oracle["models"], **{"unknown-model": "cl100k_base", "cl100k_base": "cl100k_base", "gpt-4o-FAKE": "o200k_base", "ft:gpt-4o:custom": "o200k_base", "ft:gpt-4:custom": "cl100k_base"})
for model, name in all_models.items():
    e = TokenEstimator(model)
    ids = oracle["encodings"][name]["ids"][1]
    assert e.estimate_tokens("alpha beta gamma") == len(ids)
    assert e.encoder.name == name and e.encoder.encode("alpha beta gamma") == ids
assert TokenEstimator().model == "gpt-4"
print("complete model matrix", file=sys.stderr, flush=True)
for payload in ["café", {"text": "漢😀"}, ["é", "😀"], 1234, None]:
    exact = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False) if isinstance(payload, (dict, list)) else str(payload)
    cheap_text = payload if isinstance(payload, str) else json.dumps(payload) if isinstance(payload, (dict, list)) else str(payload)
    assert cheap.estimate_tokens(payload) == len(encoders["cl100k_base"].encode(exact))
    assert cheap.estimate_tokens(payload, exact=False) == len(cheap_text) // 4
assert cheap.metrics_history == [] and cheap.budget.current_daily_usage == 0

def raises(kind, function, *args):
    try:
        function(*args)
    except kind:
        return
    raise AssertionError("missing expected " + kind.__name__)

# Failure-only injection at the I/O/parser seam. Every recovery uses the real
# installed native engine and immutable packaged bytes.
from unittest.mock import patch
from importlib import resources
resource_root = Path(tokens.__file__).parent / "token_data"
good = (resource_root / "cl100k_base.tiktoken").read_bytes()
real_files = resources.files
class Damaged:
    def __init__(self, value): self.value = value
    def joinpath(self, *parts):
        assert parts == ("utils", "token_data", "cl100k_base.tiktoken")
        return self
    def open(self, mode):
        assert mode == "rb"
        if self.value is None: raise FileNotFoundError("missing")
        return io.BytesIO(self.value)
class OneResource:
    def __init__(self, filename, value):
        self.filename, self.value = filename, value
    def joinpath(self, *parts):
        assert parts[:2] == ("utils", "token_data")
        return Damaged(self.value) if parts[2] == self.filename else real_files("scribe_mcp").joinpath(*parts)
for filename, model in [("vocab.bpe", "gpt2"), ("encoder.json", "gpt2"),
                        ("r50k_base.tiktoken", "davinci"), ("p50k_base.tiktoken", "text-davinci-003"),
                        ("o200k_base.tiktoken", "gpt-4o")]:
    raw = (resource_root / filename).read_bytes()
    e = TokenEstimator(model)
    for damaged in (None, bytes([raw[0] ^ 1]) + raw[1:], raw[:-1], raw + b"x", raw.replace(b"\n", b"\r\n")):
        # encoder.json has no LF; force a distinct same-length corruption when
        # the CRLF transformation cannot change that resource.
        if damaged == raw:
            damaged = bytes([raw[0] ^ 1]) + raw[1:]
        with patch.object(resources, "files", lambda *a: OneResource(filename, damaged)), \
             patch.object(tokens, "_parse_token_ranks", lambda *a: (_ for _ in ()).throw(AssertionError("damaged ranks parsed"))), \
             patch.object(tokens, "_parse_gpt2_ranks", lambda *a: (_ for _ in ()).throw(AssertionError("damaged GPT2 parsed"))):
            for repeat in range(2):
                raises(FileNotFoundError if damaged is None else ValueError, e.estimate_tokens, "alpha beta gamma")
                assert e.encoder is None and not e._encoder_initialized
    assert e.estimate_tokens("alpha beta gamma") == len(oracle["encodings"][e.encoder.name]["ids"][1])
damage_cases = [None, bytes([good[0] ^ 1]) + good[1:], good[:-1], good + b"x", good.replace(b"\n", b"\r\n")]
def unexpected_parser(*a): raise AssertionError("damaged bytes reached parser")
for data in damage_cases:
    e = TokenEstimator()
    reader._tiktoken_encoder = None
    with patch.object(resources, "files", lambda *a: Damaged(data)), patch.object(tokens, "_parse_token_ranks", unexpected_parser):
        for repeat in range(2):
            kind = FileNotFoundError if data is None else ValueError
            raises(kind, e.estimate_tokens, "alpha beta gamma")
            raises(kind, reader._count_tokens, "alpha beta gamma")
            assert e.encoder is None and not e._encoder_initialized and reader._tiktoken_encoder is None
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(e.estimate_tokens, ["alpha beta gamma"] * 16)) == [3] * 16
    assert type(e.encoder) is tiktoken.Encoding
    assert reader._count_tokens("alpha beta gamma") == 3
print("resource recovery", file=sys.stderr, flush=True)
for kind in (ImportError, KeyError):
    e = TokenEstimator()
    reader._tiktoken_encoder = None
    def failed_adapter(*a): raise kind("post-import adapter")
    with patch.object(tokens, "_load_packaged_encoder", failed_adapter):
        for repeat in range(2):
            raises(kind, e.estimate_tokens, "alpha beta gamma")
            raises(kind, reader._count_tokens, "alpha beta gamma")
            assert not e._encoder_initialized and reader._tiktoken_encoder is None
    assert e.estimate_tokens("alpha beta gamma") == reader._count_tokens("alpha beta gamma") == 3
e = TokenEstimator()
reader._tiktoken_encoder = None
with patch.object(tiktoken, "__version__", "0.14.1"), patch.object(tokens, "_read_token_resource", unexpected_parser):
    raises(RuntimeError, e.estimate_tokens, "alpha beta gamma")
    raises(RuntimeError, reader._count_tokens, "alpha beta gamma")
assert e.estimate_tokens("alpha beta gamma") == reader._count_tokens("alpha beta gamma") == 3
e = TokenEstimator()
reader._tiktoken_encoder = None
with patch.dict(sys.modules, {"tiktoken": None}):
    assert e.estimate_tokens("alpha beta gamma") == e.estimate_tokens("alpha beta gamma") == 4
    assert reader._count_tokens("alpha beta gamma") == reader._count_tokens("alpha beta gamma") == 4
    assert reader._tiktoken_encoder is None
assert e._encoder_initialized and e.encoder is None
assert e.estimate_tokens("alpha beta gamma") == 4
assert reader._count_tokens("alpha beta gamma") == 3
print("import boundaries", file=sys.stderr, flush=True)

# Malformed rank and GPT2 inputs cannot reach the native constructor.
bad_rows = [b"! 0\n", b"YQ== +5\n", b"YQ== 1_000\n", "YQ== ٥\n".encode(),
            b"YQ== 0 extra\n", b"YQ== 0\nYQ== 1\n", b"YQ== 0\nYg== 0\n", b"", b"YQ== 0\n"]
for data in bad_rows:
    e = TokenEstimator()
    native_calls = []
    def native_forbidden(**kw):
        native_calls.append(kw)
        raise AssertionError("invalid ranks entered native constructor")
    with patch.object(tokens, "_read_token_resource", lambda *a: data), patch.object(tiktoken, "Encoding", native_forbidden):
        raises(ValueError, e.estimate_tokens, "alpha beta gamma")
    assert native_calls == [] and not e._encoder_initialized and e.encoder is None
vocab = (resource_root / "vocab.bpe").read_bytes()
encoder_json = (resource_root / "encoder.json").read_bytes()
obj = json.loads(encoder_json)
changed = dict(obj)
changed["!"] = True
bad_gpt2 = [(b"\xff", encoder_json), (b"bad\n", encoder_json),
            (vocab.replace(b"t h", "☃ h".encode(), 1), encoder_json),
            (vocab, b'{"a":0,"a":1}'), (vocab, b"[]"),
            (vocab, json.dumps(changed).encode())]
first_merge = vocab.splitlines()[1]
bad_gpt2.extend([(vocab[:-1], encoder_json),
                 (vocab.replace(first_merge, first_merge + b" extra", 1), encoder_json),
                 (vocab + first_merge + b"\n", encoder_json), (vocab, b"{}")])
for value in (-1, obj['"']):
    changed = dict(obj)
    changed["!"] = value
    bad_gpt2.append((vocab, json.dumps(changed).encode()))
swapped = dict(obj)
swapped["!"], swapped['"'] = swapped['"'], swapped["!"]
bad_gpt2.append((vocab, json.dumps(swapped).encode()))
for v, j in bad_gpt2:
    assert v != vocab or j != encoder_json
    e = TokenEstimator("gpt2")
    native_calls = []
    def supplied(filename, *a): return v if filename == "vocab.bpe" else j
    with patch.object(tokens, "_read_token_resource", supplied), patch.object(tiktoken, "Encoding", native_forbidden):
        raises(ValueError, e.estimate_tokens, "alpha beta gamma")
    assert native_calls == [] and not e._encoder_initialized and e.encoder is None
for name in request["recipes"]:
    recipe = tokens._token_recipe(name)
    ranks = {b"a": 0, b"b": 0}
    raises(ValueError, tokens._validate_token_recipe, recipe, ranks)
    recipe = tokens._token_recipe(name)
    recipe["special_tokens"].append(recipe["special_tokens"][0])
    raises(ValueError, tokens._validate_token_recipe, recipe, {b"a": 0})
    recipe = tokens._token_recipe(name)
    raises(ValueError, tokens._validate_token_recipe, recipe, {b"a": recipe["special_tokens"][0][1]})
for damage in ("missing", "missing-endofprompt", "third", "moved", "moved-endofprompt", "unrelated", "base-alias", "rank-collision"):
    recipe = tokens._token_recipe("o200k_harmony")
    pairs = recipe["special_tokens"]
    if damage == "missing": pairs.remove(("<|reserved_200018|>", 200018))
    if damage == "missing-endofprompt": pairs.remove(("<|endofprompt|>", 200018))
    if damage == "third": pairs.append(("<|third|>", 200018))
    if damage == "moved": pairs[pairs.index(("<|reserved_200018|>", 200018))] = ("<|reserved_200018|>", 200019)
    if damage == "unrelated": pairs.append(("<|extra|>", 200017))
    if damage == "moved-endofprompt": pairs[pairs.index(("<|endofprompt|>", 200018))] = ("<|endofprompt|>", 201088)
    name = "o200k_harmony"
    if damage == "base-alias":
        name = "o200k_base"
        recipe = tokens._token_recipe(name)
        recipe["special_tokens"].append(("<|reserved_200018|>", 200018))
    ranks = dict(encoders[name]._mergeable_ranks)
    if damage == "rank-collision": ranks[b"a"] = 200018
    native_calls = []
    e = TokenEstimator("gpt-4o" if name == "o200k_base" else "gpt-oss-20b")
    with patch.object(tokens, "_token_recipe", lambda *a: recipe), patch.object(tokens, "_parse_token_ranks", lambda *a: ranks), patch.object(tiktoken, "Encoding", native_forbidden):
        for repeat in range(2):
            raises(ValueError, e.estimate_tokens, "alpha beta gamma")
            assert not e._encoder_initialized and e.encoder is None
    assert native_calls == []
print("malformed pre-native controls", file=sys.stderr, flush=True)

# Count real successful constructions under concurrent first use and recovery.
original = tokens._load_packaged_encoder
construction = []
def observed(name, module):
    construction.append(name)
    return original(name, module)
mixed = [TokenEstimator(m) for m in ("gpt-4", "gpt-4", "gpt-4o", "gpt2")]
reader._tiktoken_encoder = None
with patch.object(tokens, "_load_packaged_encoder", observed):
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda i: mixed[i % 4].estimate_tokens("alpha beta gamma"), range(16)))
        read_counts = list(pool.map(reader._count_tokens, ["alpha beta gamma"] * 16))
assert len(construction) == 5 and read_counts == [3] * 16
assert len({id(e.encoder) for e in mixed}) == 4
for index, count in enumerate(results):
    enc = mixed[index % 4].encoder
    assert count == len(oracle["encodings"][enc.name]["ids"][1])
print("concurrent native instances", file=sys.stderr, flush=True)

# Actual installed read_file, with the native singleton (never injected).
from scribe_mcp.shared.execution_context import AgentIdentity, ExecutionContext
root = Path.cwd()
context = ExecutionContext(repo_root=str(root), mode="sentinel", session_id="session-1", execution_id="exec-1",
    agent_identity=AgentIdentity(agent_kind="test", model=None, instance_id=request["agent"], sub_id=None, display_name=None),
    intent="read_file_tests", timestamp_utc="2026-01-02T00:00:00+00:00", affected_dev_projects=[], sentinel_day="2026-01-02")
token = server.router_context_manager.set_current(context)
literal = "ordinary café 漢字 😀\n<|endoftext|> <|fim_prefix|> <|fim_middle|> <|fim_suffix|> <|endofprompt|>\n"
fixtures = [(literal.encode(), "utf-8", None)]
for char in ("é", "漢", "😀"):
    for cut in range(1, len(char.encode())):
        fixtures.append((b"a" * (4096 - cut) + char.encode() + b"tail", "utf-8", None))
        fixtures.append((b"a" * (4096 - cut) + char.encode()[:cut], "latin-1", None))
for text, shown in [("word " * 13000, 0), ("漢😀" * 5000, 0), ("\n\n" + "word " * 13000 + "\ntail", 2), ("short\n" + "word " * 13000 + "\ntail", 1), ("<|endoftext|>😀" * 3000, 0)]:
    fixtures.append((text.encode(), "utf-8", shown))
async def exercise_reader():
    for index, (raw, encoding, shown) in enumerate(fixtures):
        target = root / (str(index) + ".txt")
        target.write_bytes(raw)
        before = target.stat().st_mtime_ns
        text = raw.decode(encoding)
        expected = len(encoders["cl100k_base"].encode(text, disallowed_special=()))
        result = await reader.read_file(agent=request["agent"], path=str(target), mode="full", format="structured")
        assert result["ok"] is True and result["scan"]["encoding"] == encoding
        assert result["scan"]["sha256"] == hashlib.sha256(raw).hexdigest()
        if shown is not None:
            assert result["auto_truncated"] is True and result["full_file"] is False
            assert result["lines_shown"] == shown
            content = "".join(text.splitlines(keepends=True)[:shown])
            assert result["chunk"]["content"] == content
            assert result["tokens_shown"] == len(encoders["cl100k_base"].encode(content, disallowed_special=()))
            assert result["tokens_shown"] <= result["token_limit"] == reader._FULL_MODE_TOKEN_LIMIT
            assert result["chunk"]["byte_end"] == len(content.encode(encoding))
        else:
            assert result["chunk"]["content"] == text and result["token_count"] == expected
        complete = await reader.read_file(agent=request["agent"], path=str(target), mode="full", include_full_content=True, format="structured")
        assert complete["ok"] is True and complete["full_file"] is True
        assert complete["chunk"]["content"].encode(encoding) == raw and complete["token_count"] == expected
        assert complete["scan"]["sha256"] == hashlib.sha256(raw).hexdigest()
        assert target.read_bytes() == raw and target.stat().st_mtime_ns == before
try:
    asyncio.run(exercise_reader())
finally:
    server.router_context_manager.reset(token)
assert attempts == [] and dict(os.environ) == initial_environment
assert tiktoken.registry.ENCODINGS == registry_before
print(json.dumps({"origins": origins, "version": request["version"], "tiktoken": tiktoken.__version__,
                  "sdk": importlib.metadata.version("mcp"), "python": sys.version, "executable": sys.executable,
                  "platform": platform.platform(), "machine": platform.machine(), "models": len(all_models),
                  "recipes": len(encoders), "corpus": len(request["corpus"]), "reader_fixtures": len(fixtures),
                  "network_cache_env_metrics_attempts": attempts, "construction_count": len(construction),
                  "dependencies": {d.metadata["Name"]: d.version for d in importlib.metadata.distributions()},
                  "origin_sha256": {name: hashlib.sha256(Path(path).read_bytes()).hexdigest() for name, path in origins.items()}}))
'''


_OPTIMIZED = _GUARD + r'''
import tiktoken
import scribe_mcp.utils.tokens as tokens
from unittest.mock import patch
root = Path(tokens.__file__).parent / "token_data"
calls = []
def forbidden(**kw):
    calls.append(kw)
    raise RuntimeError("invalid input reached native constructor")
def must_fail(function, *args):
    try:
        function(*args)
    except ValueError:
        return
    raise RuntimeError("optimized Python removed a validation check")
with patch.object(tiktoken, "Encoding", forbidden):
    for name in ("gpt2", "r50k_base", "p50k_base"):
        must_fail(tokens._validate_token_recipe, tokens._token_recipe(name), {b"a": 0})
    for damage in ("spelling", "missing-alias", "rank-collision"):
        recipe = tokens._token_recipe("o200k_harmony")
        if damage == "spelling": recipe["special_tokens"].append(recipe["special_tokens"][0])
        if damage == "missing-alias": recipe["special_tokens"].remove(("<|reserved_200018|>", 200018))
        must_fail(tokens._validate_token_recipe, recipe, {b"a": 200018 if damage == "rank-collision" else 0})
    obj = json.loads((root / "encoder.json").read_bytes())
    obj["!"], obj['"'] = obj['"'], obj["!"]
    must_fail(tokens._parse_gpt2_ranks, (root / "vocab.bpe").read_bytes(), json.dumps(obj).encode())
if calls or attempts or dict(os.environ) != initial_environment:
    raise RuntimeError("optimized controls had forbidden effects")
print(json.dumps({"optimized_controls": 7, "native_calls": len(calls), "attempts": attempts}))
'''


def _snapshot(root):
    return {str(p.relative_to(root)): (_sha(p.read_bytes()), p.stat().st_mtime_ns, stat.S_IMODE(p.stat().st_mode))
            for p in root.rglob("*") if p.is_file()}


def _archive_with_payload(source, target, package_relative, data):
    """Change one member in a real archive, retaining valid resources/metadata."""
    if source.suffix == ".whl":
        name = "scribe_mcp/" + package_relative
        with zipfile.ZipFile(source) as original, zipfile.ZipFile(target, "w") as changed:
            for member in original.infolist():
                if member.filename != name:
                    changed.writestr(member, original.read(member))
            changed.writestr(name, data)
    else:
        with tarfile.open(source) as original, tarfile.open(target, "w:gz", compresslevel=1) as changed:
            prefix = original.getmembers()[0].name.split("/")[0]
            name = prefix + "/src/scribe_mcp/" + package_relative
            for member in original.getmembers():
                if member.name != name:
                    changed.addfile(member, original.extractfile(member) if member.isfile() else None)
            member = tarfile.TarInfo(name)
            member.size = len(data)
            changed.addfile(member, io.BytesIO(data))


def _assert_archive_private_payload_policy(wheel, sdist, directory):
    """Both public archive forms reject representative extra private payloads."""
    private_payloads = {
        "config/credentials.json": b'{"access_token":"fixture-only-not-a-secret"}',
        "config/local.yaml": b"api_key: fixture-only-not-a-secret\n",
        "config/credentials.ini": b"[default]\naws_secret_access_key=fixture-only\n",
        ".aws/credentials": b"[default]\naws_access_key_id=fixture-only\n",
        ".netrc": b"machine example.invalid login test-agent password fixture-only\n",
        "config/service-account.json": b'{"type":"service_account","private_key":"fixture-only"}',
        # A recognized public config name must not become a credential carrier.
        "config/mcp_config.json": b'{"access_token":"fixture-only-not-a-secret"}',
        "plugins_bundle/codex/.mcp.json": b'{"access_token":"fixture-only-not-a-secret"}',
    }
    with tempfile.TemporaryDirectory(prefix="archive-policy-", dir=directory) as temporary:
        root = Path(temporary)
        for form, source in (("wheel", wheel), ("sdist", sdist)):
            _archive(source)
            suffix = ".whl" if form == "wheel" else ".tar.gz"
            for index, (name, payload) in enumerate(private_payloads.items()):
                target = root / (form + "-private-" + str(index) + suffix)
                _archive_with_payload(source, target, name, payload)
                with pytest.raises(AssertionError, match="unapproved|changed public configuration"):
                    _archive(target)
            # Public source modules may legitimately contain these words.
            for index, name in enumerate(("state.py", "utils/token_helpers.py")):
                target = root / (form + "-public-" + str(index) + suffix)
                _archive_with_payload(source, target, name, b'PUBLIC_EXAMPLE = "test-agent"\n')
                _archive(target)
    assert not Path(temporary).exists(), "archive policy fixture cleanup failed"


def test_archive_private_payload_policy(tmp_path, test_agent):
    """Cheap sensitivity gate; no build, install, native engine or live state."""
    _assert_archive_private_payload_policy(_input("SCRIBE_TOKEN_WHEEL"), _input("SCRIBE_TOKEN_SDIST"), tmp_path)


def test_built_distributions_are_exact_and_offline(tmp_path, test_agent, record_property, capsys):
    """Both real installed forms must work without host caches or source imports."""
    wheel = _input("SCRIBE_TOKEN_WHEEL")
    sdist = _input("SCRIBE_TOKEN_SDIST")
    wheelhouse = _input("SCRIBE_TOKEN_WHEELHOUSE", directory=True)
    _assert_archive_private_payload_policy(wheel, sdist, tmp_path)
    wheels = sorted(wheelhouse.glob("*.whl"))
    assert wheels and len(wheels) == len(list(wheelhouse.iterdir())), "wheelhouse must contain binary wheels only"
    immutable = {str(p): _sha(p.read_bytes()) for p in [wheel, sdist, *wheels]}
    direct, source = _archive(wheel), _archive(sdist)
    assert direct["version"] == source["version"]
    for field in ("resources", "notice", "recipe"):
        assert direct[field] == source[field], field
    evidence = {"direct": direct["evidence"], "sdist": source["evidence"],
                "wheelhouse": immutable, "parent_python": sys.executable, "forms": []}
    # TemporaryDirectory owns ALL child environments, build output and caches,
    # including failure teardown. Nothing under a live/source environment moves.
    with tempfile.TemporaryDirectory(prefix="token-distribution-", dir=tmp_path) as disposable:
        scratch = Path(disposable)
        build_env, build_cwd = _environment(scratch / "build")
        build_root = scratch / "builder"
        _run(sys.executable, ["-m", "venv", str(build_root)], build_env, build_cwd)
        python = build_root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        _run(python, ["-m", "pip", "install", "--no-index", "--find-links", str(wheelhouse), "build", "setuptools>=77.0.3", "wheel"], build_env, build_cwd)
        output = scratch / "rebuilt"
        output.mkdir()
        _run(python, ["-m", "pip", "wheel", "--no-index", "--find-links", str(wheelhouse), "--no-deps", "--no-build-isolation", "--wheel-dir", str(output), str(sdist)], build_env, build_cwd)
        rebuilt_paths = list(output.glob("*.whl"))
        assert len(rebuilt_paths) == 1
        rebuilt = _archive(rebuilt_paths[0])
        for field in ("version", "resources", "notice", "recipe"):
            assert direct[field] == rebuilt[field], field
        evidence["rebuilt"] = rebuilt["evidence"]
        # Faithful negative archive controls: remove or damage an actual shipped
        # resource. Neither an empty assertion nor mocked archive evidence counts.
        for mutation in ("missing", "corrupt"):
            damaged = scratch / (mutation + ".whl")
            with zipfile.ZipFile(wheel) as original, zipfile.ZipFile(damaged, "w") as changed:
                for member in original.infolist():
                    data = original.read(member)
                    if member.filename.endswith("/cl100k_base.tiktoken"):
                        if mutation == "missing":
                            continue
                        data = bytes([data[0] ^ 1]) + data[1:]
                    changed.writestr(member, data)
            with pytest.raises(AssertionError):
                _archive(damaged)
        for form, artifact in (("direct", wheel), ("sdist-built", rebuilt_paths[0])):
            install_env, install_cwd = _environment(scratch / (form + "-install"))
            venv = scratch / (form + "-venv")
            _run(sys.executable, ["-m", "venv", str(venv)], install_env, install_cwd)
            python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            resolver = _run(python, ["-m", "pip", "install", "--no-index", "--find-links", str(wheelhouse), str(artifact)], install_env, install_cwd)
            _run(python, ["-m", "pip", "check"], install_env, install_cwd)
            site = Path(_run(python, ["-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], install_env, install_cwd).strip())
            package = site / "scribe_mcp"
            assert package.is_dir()
            for path in site.rglob("*"):
                if path.is_file():
                    path.chmod(path.stat().st_mode & ~0o222)
            before = _snapshot(site)
            oracle_env, oracle_cwd = _environment(scratch / (form + "-oracle"))
            cache = scratch / (form + "-oracle-cache")
            cache.mkdir()
            for filename, (_, digest, suffix) in _RESOURCES.items():
                data = direct["resources"][filename]
                assert _sha(data) == digest
                url = "https://openaipublic.blob.core.windows.net/" + suffix
                (cache / hashlib.sha1(url.encode()).hexdigest()).write_bytes(data)
            oracle_env.update(TIKTOKEN_CACHE_DIR=str(cache), DATA_GYM_CACHE_DIR=str(cache))
            cache_before = _snapshot(cache)
            common = {"recipes": _RECIPES, "corpus": _CORPUS, "special_text": _SPECIAL_TEXT}
            oracle = json.loads(_run(python, ["-c", _ORACLE], oracle_env, oracle_cwd, dict(common, role="oracle")))
            assert _snapshot(cache) == cache_before
            subjects = []
            for posture in ("empty", "hostile"):
                child_env, child_cwd = _environment(scratch / (form + "-" + posture), posture)
                result = json.loads(_run(python, ["-c", _SUBJECT], child_env, child_cwd,
                    dict(common, role="subject", oracle=oracle, version=direct["version"], agent=test_agent, package=str(site), recipe_sha256=direct["evidence"]["recipe_sha256"]), timeout=300))
                if posture == "hostile":
                    for variable in ("TIKTOKEN_CACHE_DIR", "DATA_GYM_CACHE_DIR"):
                        assert Path(child_env[variable]).read_bytes() == b"hostile cache sentinel"
                assert not (Path(child_env["HOME"]) / ".scribe_metrics").exists()
                assert not any(p.name == "tiktoken" for p in Path(child_env["TMPDIR"]).rglob("*"))
                subjects.append(dict(posture=posture, **result))
            optimized_env, optimized_cwd = _environment(scratch / (form + "-optimized"), "hostile")
            optimized = json.loads(_run(python, ["-O", "-c", _OPTIMIZED], optimized_env, optimized_cwd,
                {"role": "subject", "package": str(site)}))
            assert _snapshot(site) == before
            evidence["forms"].append({"form": form, "resolver": resolver, "oracle_origin": oracle["origin"], "subjects": subjects, "optimized": optimized})
        assert {str(p): _sha(p.read_bytes()) for p in [wheel, sdist, *wheels]} == immutable
    assert not Path(disposable).exists(), "disposable environment cleanup failed"
    evidence["cleanup"] = True
    record_property("token_distribution", json.dumps(evidence))
    with capsys.disabled():
        subjects = [subject for form in evidence["forms"] for subject in form["subjects"]]
        summary = {
            "versions": {name: subjects[0][key] for name, key in
                         (("scribe", "version"), ("tiktoken", "tiktoken"), ("mcp", "sdk"))},
            "artifact_sha256": {name: evidence[name]["sha256"] for name in ("direct", "sdist", "rebuilt")},
            "forms": len(evidence["forms"]),
            "subjects": len(subjects),
            "models_per_subject": sorted({subject["models"] for subject in subjects}),
            "recipes_per_subject": sorted({subject["recipes"] for subject in subjects}),
            "reader_fixtures_per_subject": sorted({subject["reader_fixtures"] for subject in subjects}),
            "forbidden_attempts": sum(len(subject["network_cache_env_metrics_attempts"]) for subject in subjects)
                                  + sum(len(form["optimized"]["attempts"]) for form in evidence["forms"]),
            "cleanup": evidence["cleanup"],
            "full_evidence": "record_property:token_distribution (--junitxml)",
        }
        print("TOKEN_DISTRIBUTION_SUMMARY=" + json.dumps(summary, separators=(",", ":")))

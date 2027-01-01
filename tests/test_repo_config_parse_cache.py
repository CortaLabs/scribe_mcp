from __future__ import annotations

from scribe_mcp.config import repo_config


def test_config_is_parsed_once_per_content_and_edits_are_seen(tmp_path, monkeypatch):
    path = tmp_path / "scribe.yaml"
    path.write_text("repo_slug: one\nnested:\n  key: value\n")
    calls = []
    real = repo_config.yaml.safe_load
    monkeypatch.setattr(repo_config.yaml, "safe_load", lambda text: calls.append(1) or real(text))
    repo_config._parse_config_text.cache_clear()

    first = repo_config._load_structured_config(path)
    first["nested"]["key"] = "changed by the caller"
    assert repo_config._load_structured_config(path)["nested"]["key"] == "value"
    assert len(calls) == 1

    path.write_text("repo_slug: two\n")
    assert repo_config._load_structured_config(path) == {"repo_slug": "two"}
    assert len(calls) == 2

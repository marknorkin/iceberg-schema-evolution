"""Tests for the implementer/reviewer agent files: the Codex copies are generated from the Claude ones and stay in
sync. The workflow tool and its gates are tested in test_agent_workflow.py."""

import importlib.util
import json
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load(name, relative_path):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / relative_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def sync_agents():
    return _load("sync_agents", ".github/scripts/sync_agents.py")


# --- Codex files ----------------------------------------------------------------------------------------------


def test_codex_agent_files_match_the_claude_agent_files(sync_agents):
    expected = sync_agents.expected_files()
    assert {path.name for path in expected} == {"implementer.toml", "reviewer.toml"}
    for path, content in expected.items():
        assert path.read_text(encoding="utf-8") == content, (
            f"run: uv run python .github/scripts/sync_agents.py ({path})"
        )
    assert sync_agents.main(["--check"]) == 0


def test_codex_agent_files_have_the_required_fields(sync_agents):
    for path in sync_agents.expected_files():
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        assert data["name"] == path.stem
        assert data["description"]
        assert data["developer_instructions"].startswith("# Role")
        if data["name"] == "reviewer":
            assert data["model_reasoning_effort"] == "high"
        else:
            assert "model_reasoning_effort" not in data


def test_render_codex_maps_effort_and_keeps_the_body(sync_agents):
    markdown = '---\nname: a\ndescription: >-\n  two\n  lines\neffort: max\ntools: Read\n---\n\nBody "quoted"\n'
    data = tomllib.loads(sync_agents.render_codex(markdown, "x.md"))
    assert data == {
        "name": "a",
        "description": "two lines",
        "model_reasoning_effort": "xhigh",
        "developer_instructions": 'Body "quoted"\n',
    }


@pytest.mark.parametrize(
    "markdown, message",
    [
        ("no front matter", "must start"),
        ("---\nname: a\n", "no closing"),
        ("---\nname: a\n---\nbody", "needs 'name' and 'description'"),
        ("---\nname: a\ndescription: b\n---\nx ''' y", "cannot contain"),
    ],
)
def test_render_codex_rejects_bad_input(sync_agents, markdown, message):
    with pytest.raises(ValueError, match=message):
        sync_agents.render_codex(markdown, "x.md")


def test_sync_writes_missing_files_and_check_reports_them(sync_agents, tmp_path, monkeypatch, capsys):
    claude_dir = tmp_path / ".claude" / "agents"
    claude_dir.mkdir(parents=True)
    (claude_dir / "a.md").write_text("---\nname: a\ndescription: b\n---\nbody\n", encoding="utf-8")
    monkeypatch.setattr(sync_agents, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sync_agents, "CLAUDE_AGENTS", claude_dir)
    monkeypatch.setattr(sync_agents, "CODEX_AGENTS", tmp_path / ".codex" / "agents")

    assert sync_agents.main(["--check"]) == 1
    assert "Out of date: .codex/agents/a.toml" in capsys.readouterr().err
    assert sync_agents.main([]) == 0
    assert "Wrote .codex/agents/a.toml" in capsys.readouterr().out
    assert sync_agents.main(["--check"]) == 0


def test_sync_reports_and_removes_orphaned_generated_files(sync_agents, tmp_path, monkeypatch, capsys):
    claude_dir = tmp_path / ".claude" / "agents"
    claude_dir.mkdir(parents=True)
    codex_dir = tmp_path / ".codex" / "agents"
    codex_dir.mkdir(parents=True)
    (codex_dir / "old.toml").write_text(f"{sync_agents.GENERATED_MARKER}x.md\nname = 'old'\n", encoding="utf-8")
    (codex_dir / "mine.toml").write_text("name = 'mine'\n", encoding="utf-8")
    monkeypatch.setattr(sync_agents, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sync_agents, "CLAUDE_AGENTS", claude_dir)
    monkeypatch.setattr(sync_agents, "CODEX_AGENTS", codex_dir)

    assert sync_agents.main(["--check"]) == 1
    assert "Generated without a source: .codex/agents/old.toml" in capsys.readouterr().err
    assert sync_agents.main([]) == 0
    assert not (codex_dir / "old.toml").exists()
    assert (codex_dir / "mine.toml").exists(), "hand-written agent files are kept"
    assert sync_agents.main(["--check"]) == 0


def test_hook_configuration_runs_the_workflow_policy_and_fails_closed():
    claude = json.loads((REPO_ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    (entry,) = claude["hooks"]["PreToolUse"]
    (hook,) = entry["hooks"]
    assert hook["onFailure"] == "block"
    assert hook["args"][-2:] == ["${CLAUDE_PROJECT_DIR}/scripts/agent_workflow.py", "hook"][-2:]
    for tool in ("Bash", "Edit", "Write", "MultiEdit", "NotebookEdit", "mcp__"):
        assert tool in entry["matcher"]
    codex = json.loads((REPO_ROOT / ".codex" / "hooks.json").read_text(encoding="utf-8"))
    (entry,) = codex["hooks"]["PreToolUse"]
    assert 'scripts/agent_workflow.py" hook' in entry["hooks"][0]["command"]
    for tool in ("Bash", "apply_patch", "mcp__"):
        assert tool in entry["matcher"]
    pre_commit = (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    assert "scripts/agent_workflow.py pre-push" in pre_commit
    assert "default_install_hook_types: [pre-commit, pre-push]" in pre_commit

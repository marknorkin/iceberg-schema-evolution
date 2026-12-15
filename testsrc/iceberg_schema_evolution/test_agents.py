"""Tests for the implementer/reviewer agent files: the Codex copies are in sync, and the Claude Code guard hook
(.claude/hooks/agent_guard.py) blocks what it must and allows the rest."""

import importlib.util
import io
import json
import subprocess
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


@pytest.fixture(scope="module")
def guard():
    return _load("agent_guard", ".claude/hooks/agent_guard.py")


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
        assert data["model_reasoning_effort"] == "high"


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


# --- Guard hook -----------------------------------------------------------------------------------------------


def _run(guard, mode, payload, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(payload if isinstance(payload, str) else json.dumps(payload)))
    return guard.main(["agent_guard.py", mode])


@pytest.fixture
def worktree(tmp_path):
    """A main checkout with a worktree at .worktrees/gh-1-x (branch feat/gh-1-x), as the implementer makes it."""
    main = tmp_path / "repo"
    main.mkdir()
    git = ["git", "-C", str(main), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    subprocess.run([*git, "worktree", "add", "-q", "-b", "feat/gh-1-x", ".worktrees/gh-1-x"], check=True)
    (main / "code-review").mkdir()
    return main / ".worktrees" / "gh-1-x"


def _set_status(worktree, status):
    review_file = worktree.parents[1] / "code-review" / f"{worktree.name}.md"
    review_file.write_text(f"---\nbranch: feat/{worktree.name}\nstatus: {status}\n---\n", encoding="utf-8")


PUBLISH_COMMANDS = [
    "git push -u origin feat/x",
    "git -c core.x=1 push",
    "uv run ruff check . && git push",
    "/usr/bin/git push origin HEAD",
    "gh pr create --title t --body b",
    "gh api repos/o/r/pulls -f title=t -f head=feat/x -f base=main",
    "gh api -X POST repos/o/r/pulls --input body.json",
]


@pytest.mark.parametrize("command", PUBLISH_COMMANDS)
@pytest.mark.parametrize("status", [None, "ready-for-review-1", "changes-requested-2", "ready-for-final", "blocked"])
def test_push_gate_blocks_publishing_before_approval(guard, worktree, monkeypatch, capsys, command, status):
    if status:
        _set_status(worktree, status)
    payload = {"tool_input": {"command": command}, "cwd": str(worktree)}
    assert _run(guard, "push-gate", payload, monkeypatch) == 2
    assert "approved-for-push" in capsys.readouterr().err


@pytest.mark.parametrize("command", PUBLISH_COMMANDS)
@pytest.mark.parametrize("status", ["approved-for-push", "pr-open", "done"])
def test_push_gate_allows_publishing_after_approval(guard, worktree, monkeypatch, command, status):
    _set_status(worktree, status)
    payload = {"tool_input": {"command": command}, "cwd": str(worktree)}
    assert _run(guard, "push-gate", payload, monkeypatch) == 0


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        "git log --grep push",
        "uv run task test",
        "gh pr view 3",
        "gh api repos/o/r/pulls",
        "gh api repos/o/r/pulls/3/reviews -f event=COMMENT",
        "echo 'push it'",
    ],
)
def test_push_gate_ignores_other_commands(guard, monkeypatch, command, tmp_path):
    payload = {"tool_input": {"command": command}, "cwd": str(tmp_path)}
    assert _run(guard, "push-gate", payload, monkeypatch) == 0


@pytest.mark.parametrize("prefix", ["cd {repo} && ", "git -C {repo} "])
def test_push_gate_uses_the_directory_the_command_names(guard, worktree, tmp_path, monkeypatch, prefix):
    _set_status(worktree, "approved-for-push")
    command = prefix.format(repo=worktree) + ("git push" if prefix.startswith("cd") else "push")
    payload = {"tool_input": {"command": command}, "cwd": str(tmp_path)}
    assert _run(guard, "push-gate", payload, monkeypatch) == 0


def test_push_gate_blocks_outside_a_git_repository(guard, tmp_path, monkeypatch, capsys):
    payload = {"tool_input": {"command": "git push"}, "cwd": str(tmp_path)}
    assert _run(guard, "push-gate", payload, monkeypatch) == 2
    assert "not in a git repository" in capsys.readouterr().err


@pytest.mark.parametrize(
    "path, expected",
    [
        ("code-review/feat-x.md", 0),
        ("/abs/wt/code-review/feat-x.md", 0),
        ("src/iceberg_schema_evolution/main.py", 2),
        ("code-review/notes.txt", 2),
        ("code-review/../src/x.md", 2),
        ("", 2),
    ],
)
def test_review_file_only(guard, monkeypatch, tmp_path, path, expected):
    payload = {"tool_input": {"file_path": path}, "cwd": str(tmp_path)}
    assert _run(guard, "review-file-only", payload, monkeypatch) == expected


@pytest.mark.parametrize(
    "command, expected",
    [
        ("git -C /wt diff origin/main...HEAD", 0),
        ("git -C /wt status && git -C /wt log --oneline", 0),
        ("git branch --show-current", 0),
        ("git worktree list", 0),
        ("uv run task test", 0),
        ("gh pr view 3 --json files", 0),
        ("gh api repos/o/r/pulls/3/files", 0),
        ("gh api repos/o/r/pulls/3/reviews --input review.json", 0),
        ("git commit -am x", 2),
        ("git -C /wt push", 2),
        ("git checkout main", 2),
        ("git stash", 2),
        ("git branch -D feat/x", 2),
        ("git worktree remove /wt", 2),
        ("git tag v1", 2),
        ("gh pr merge 3", 2),
        ("gh pr comment 3 -b x", 2),
        ("gh api -X PATCH repos/o/r/pulls/3 -f state=closed", 2),
        ("gh api repos/o/r/issues/3/comments -f body=x", 2),
    ],
)
def test_reviewer_bash(guard, monkeypatch, command, expected):
    payload = {"tool_input": {"command": command}, "cwd": "/"}
    assert _run(guard, "reviewer-bash", payload, monkeypatch) == expected


@pytest.mark.parametrize("argv", [["agent_guard.py"], ["agent_guard.py", "nope"]])
def test_guard_rejects_unknown_modes(guard, argv, capsys):
    assert guard.main(argv) == 2
    assert "usage" in capsys.readouterr().err


@pytest.mark.parametrize("stdin", ["not json", "[1, 2]"])
def test_guard_blocks_unreadable_input(guard, monkeypatch, stdin):
    assert _run(guard, "push-gate", stdin, monkeypatch) == 2


def test_agent_hooks_point_to_existing_guard_modes(sync_agents, guard):
    for source in sorted((REPO_ROOT / ".claude" / "agents").glob("*.md")):
        meta, _ = sync_agents.split_front_matter(source.read_text(encoding="utf-8"))
        commands = [hook["command"] for entries in meta["hooks"].values() for e in entries for hook in e["hooks"]]
        assert commands, source
        for command in commands:
            assert command.split()[-1] in guard.MODES, command


def test_push_gate_reads_the_review_file_of_this_worktree_only(guard, worktree, monkeypatch):
    other = worktree.parent / "gh-2-y"
    subprocess.run(["git", "-C", str(worktree), "worktree", "add", "-q", "-b", "feat/gh-2-y", str(other)], check=True)
    _set_status(other, "approved-for-push")
    payload = {"tool_input": {"command": "git push"}, "cwd": str(worktree)}
    assert _run(guard, "push-gate", payload, monkeypatch) == 2

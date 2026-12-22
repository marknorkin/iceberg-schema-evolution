"""AGENTS.md is the one instruction file: Claude Code imports it, Codex reads it, and both load the same skills."""

from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SKILL = Path("writing-simplified-english", "SKILL.md")

# Codex's default project_doc_max_bytes: it cuts AGENTS.md off past this many bytes.
CODEX_PROJECT_DOC_MAX_BYTES = 32 * 1024


def test_agents_md_fits_codex_budget():
    size = len((REPO / "AGENTS.md").read_bytes())
    assert size <= CODEX_PROJECT_DOC_MAX_BYTES, (
        f"AGENTS.md is {size} bytes; Codex reads only the first {CODEX_PROJECT_DOC_MAX_BYTES}. "
        "Move topic-specific detail into a skill or a doc."
    )


def test_claude_md_imports_agents_md():
    lines = [line.strip() for line in (REPO / "CLAUDE.md").read_text().splitlines()]
    first = next(line for line in lines if line and not line.startswith("#"))
    assert first == "@AGENTS.md", "CLAUDE.md must import AGENTS.md before any other content"


def test_claude_code_and_codex_load_the_same_skill():
    codex = REPO / ".agents" / "skills" / SKILL
    claude = REPO / ".claude" / "skills" / SKILL
    assert codex.is_file()
    assert claude.samefile(codex), ".claude/skills must resolve to .agents/skills"

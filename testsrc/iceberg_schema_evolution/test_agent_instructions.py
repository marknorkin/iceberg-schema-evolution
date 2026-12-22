"""AGENTS.md is the one instruction file: Claude Code imports it, Codex reads it, and both load the same skills."""

import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SKILLS = sorted((REPO / ".agents" / "skills").glob("*/SKILL.md"))

# Codex's default project_doc_max_bytes: it cuts AGENTS.md off past this many bytes.
CODEX_PROJECT_DOC_MAX_BYTES = 32 * 1024
# agentskills.io limits, which Claude Code and Codex both apply.
MAX_NAME_LEN = 64
MAX_DESCRIPTION_LEN = 1024
# agentskills.io fields; Claude-Code-only fields (argument-hint, ...) break the stricter validators.
PORTABLE_FIELDS = {"name", "description", "license", "compatibility", "metadata"}


def test_agents_md_fits_codex_budget():
    size = len((REPO / "AGENTS.md").read_bytes())
    assert size <= CODEX_PROJECT_DOC_MAX_BYTES, (
        f"AGENTS.md is {size} bytes; Codex reads only the first {CODEX_PROJECT_DOC_MAX_BYTES}. "
        "Move topic-specific detail into a skill or a doc."
    )


def test_claude_md_imports_agents_md():
    assert (REPO / "CLAUDE.md").read_text().splitlines()[0] == "@AGENTS.md"


def test_claude_skills_is_the_shared_directory():
    link = REPO / ".claude" / "skills"
    assert link.is_symlink(), ".claude/skills must be a symlink, so Claude Code and Codex load the same skills"
    assert link.resolve() == (REPO / ".agents" / "skills").resolve()


def test_skills_exist():
    assert SKILLS, "no skill found in .agents/skills: is this test still needed?"


@pytest.mark.parametrize("skill", SKILLS, ids=lambda p: p.parent.name)
def test_skill_frontmatter(skill: Path):
    match = re.match(r"---\n(.*?)\n---\n", skill.read_text(), re.DOTALL)
    assert match, f"{skill} has no YAML frontmatter"
    frontmatter = yaml.safe_load(match.group(1))
    assert {"name", "description"} <= set(frontmatter) <= PORTABLE_FIELDS, (
        f"fields outside the agentskills.io spec are not portable: {set(frontmatter) - PORTABLE_FIELDS}"
    )
    name, description = frontmatter["name"], frontmatter["description"]
    assert name == skill.parent.name
    assert len(name) <= MAX_NAME_LEN
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name)
    assert 0 < len(description) <= MAX_DESCRIPTION_LEN

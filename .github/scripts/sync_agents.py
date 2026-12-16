"""Generate the Codex agent files (.codex/agents/*.toml) from the Claude Code agent files (.claude/agents/*.md).

The Markdown files are the single source of truth: the body is the prompt for both tools. Claude Code reads the
YAML front matter; Codex gets `name`, `description`, `developer_instructions` and the reasoning effort. Fields that
Codex has no per-agent equivalent for (tools, hooks, color) stay Claude-only: the prompt states the same rules.

    python .github/scripts/sync_agents.py          # write the .toml files
    python .github/scripts/sync_agents.py --check  # exit 1 if a .toml file is missing or out of date
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CLAUDE_AGENTS = REPO_ROOT / ".claude" / "agents"
CODEX_AGENTS = REPO_ROOT / ".codex" / "agents"

# Claude Code `effort` -> Codex `model_reasoning_effort`. Codex has no "max".
EFFORT_TO_CODEX = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "xhigh"}


def split_front_matter(text: str) -> tuple[dict, str]:
    if not text.startswith("---\n"):
        raise ValueError("an agent file must start with YAML front matter")
    header, separator, body = text[4:].partition("\n---\n")
    if not separator:
        raise ValueError("the YAML front matter has no closing '---'")
    meta = yaml.safe_load(header)
    if not isinstance(meta, dict) or not meta.get("name") or not meta.get("description"):
        raise ValueError("the front matter needs 'name' and 'description'")
    return meta, body.strip() + "\n"


def render_codex(markdown: str, source: str) -> str:
    meta, body = split_front_matter(markdown)
    if "'''" in body:
        raise ValueError("the prompt body cannot contain ''' (it is a TOML multi-line literal string)")
    lines = [
        f"{GENERATED_MARKER}{source} by .github/scripts/sync_agents.py. Do not edit: change the .md file and re-run.",
        f"name = {json.dumps(meta['name'])}",
        f"description = {json.dumps(' '.join(str(meta['description']).split()), ensure_ascii=False)}",
    ]
    if meta.get("effort") in EFFORT_TO_CODEX:
        lines.append(f'model_reasoning_effort = "{EFFORT_TO_CODEX[meta["effort"]]}"')
    lines.append(f"developer_instructions = '''\n{body}'''")
    return "\n".join(lines) + "\n"


def expected_files() -> dict[Path, str]:
    files = {}
    for source in sorted(CLAUDE_AGENTS.glob("*.md")):
        relative = source.relative_to(REPO_ROOT).as_posix()
        files[CODEX_AGENTS / f"{source.stem}.toml"] = render_codex(source.read_text(encoding="utf-8"), relative)
    return files


GENERATED_MARKER = "# Generated from "
# The full first line that this script writes. Only a file with it is ours; other generators' files are kept.
GENERATED_SIGNATURE = re.compile(
    r"^# Generated from (\.claude/agents/[A-Za-z0-9_.-]+\.md) by \.github/scripts/sync_agents\.py\. "
    r"Do not edit: change the \.md file and re-run\.\n"
)


def orphaned_files(expected: dict[Path, str]) -> list[Path]:
    """Files this script generated whose source .md is gone (renamed or deleted).

    Hand-written files and files from other generators are kept: only this script's exact first line counts.
    """
    if not CODEX_AGENTS.is_dir():
        return []
    orphans = []
    for path in sorted(CODEX_AGENTS.glob("*.toml")):
        if path in expected:
            continue
        match = GENERATED_SIGNATURE.match(path.read_text(encoding="utf-8"))
        if match and Path(match.group(1)).stem == path.stem and not (REPO_ROOT / match.group(1)).exists():
            orphans.append(path)
    return orphans


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail if a generated file is missing or out of date")
    args = parser.parse_args(argv)
    expected = expected_files()
    stale = []
    for target, content in expected.items():
        current = target.read_text(encoding="utf-8") if target.exists() else None
        if current == content:
            continue
        stale.append(target.relative_to(REPO_ROOT).as_posix())
        if not args.check:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
    orphans = orphaned_files(expected)
    if args.check and (stale or orphans):
        if stale:
            print(f"Out of date: {', '.join(stale)}.", file=sys.stderr)
        if orphans:
            names = ", ".join(path.relative_to(REPO_ROOT).as_posix() for path in orphans)
            print(f"Generated without a source: {names}.", file=sys.stderr)
        print("Run: uv run python .github/scripts/sync_agents.py", file=sys.stderr)
        return 1
    for path in stale:
        print(f"Wrote {path}")
    for path in orphans:
        path.unlink()
        print(f"Removed {path.relative_to(REPO_ROOT).as_posix()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

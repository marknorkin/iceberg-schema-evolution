@AGENTS.md

## Claude Code

- The project instructions are in `AGENTS.md`, which Codex and other agents read too. Put shared facts there, not here.
- Skills live in `.agents/skills/`. `.claude/skills` is a symlink to that directory, so Claude Code and Codex load the same files.

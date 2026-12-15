# Implementer and reviewer agents

This repository has two AI agents for development work. They work in Claude Code and in OpenAI Codex.

| Agent | Job | Claude Code file | Codex file |
|---|---|---|---|
| `implementer` | Agrees the requirements with you, implements the change in its own git worktree, fixes the review findings, pushes, opens the PR. | `.claude/agents/implementer.md` | `.codex/agents/implementer.toml` |
| `reviewer` | Reviews the change in a fresh context. Writes findings to the review file. Posts the remaining comments on the PR. | `.claude/agents/reviewer.md` | `.codex/agents/reviewer.toml` |

The `.md` files are the source. The `.toml` files are generated. After you change an `.md` file, run:

```bash
uv run python .github/scripts/sync_agents.py
```

`uv run task test` fails if the `.toml` files are out of date (`testsrc/iceberg_schema_evolution/test_agents.py`).

## Workflow

```text
you ──request──▶ implementer (main session)
                  1. asks questions, writes requirements, waits for your OK
                  2. git worktree add ../<repo>.worktrees/<branch>
                  3. code + tests, all checks green, commit (no push)
                  4. round 1 ─▶ reviewer (new subagent) ─▶ findings in review file
                     fixes, checks green
                  5. round 2 ─▶ reviewer (new subagent) ─▶ verifies + new findings
                     fixes, checks green
                  6. final   ─▶ reviewer (new subagent) ─▶ approved-for-push | blocked
                  7. push, open PR
                  8. publish ─▶ reviewer (new subagent) ─▶ posts open minor findings on the PR
```

### How the agents "wake up"

One agent session cannot start or wake another separate session. So the implementer is the main session, and it
starts the reviewer as a subagent for each round. Each subagent starts with a fresh context. The implementer sends
only the round, the worktree path and the review file path. It does not send its reasoning. So each review is
independent.

The implementer must be the main session because it must ask you questions. A Claude Code subagent cannot ask the
user questions.

### The review file

Path: `<worktree>/code-review/<branch with / replaced by ->.md`. Template: `docs/agents/review-template.md`. Git
ignores `code-review/`, so the file stays local.

The `status` field in the front matter is the handoff signal. The template lists each value and who sets it.
Severities: **critical** and **major** block the push. **minor** needs a fix or an answer. **recommendation** is
optional.

### Guards

In Claude Code, front matter hooks call `.claude/hooks/agent_guard.py`:

- `implementer`: blocks `git push` and pull-request creation until the review file has `status:
  approved-for-push`.
- `reviewer`: may write only `code-review/*.md`. Blocks git and `gh` commands that change the repository or the PR,
  except posting a PR review.

Claude Code runs these hooks only after you trust the workspace folder. Codex has no per-agent hooks or tool limits
(sandbox and approval settings come from the parent session). In Codex, the prompts hold the same rules.

## Start the implementer

Claude Code:

```bash
claude --agent implementer "Add <feature>. Issue: <link>"
```

Codex (custom agents are subagents, so the main session takes the role from the prompt file):

```bash
codex "Act as the implementer agent: read .claude/agents/implementer.md and follow it. Task: add <feature>."
```

You can also run the reviewer by hand in a second session, for example to review your own branch:

```bash
claude --agent reviewer "Review round 1. Worktree: $PWD. Review file: $PWD/code-review/<branch>.md. Base: origin/main"
```

## Sources

The design follows these published practices (read 2026-12-15).

| Source | What we took |
|---|---|
| Anthropic, [Claude Code subagents](https://code.claude.com/docs/en/sub-agents) | File format and front matter (`tools`, `hooks`, `effort`), fresh context per subagent, subagents cannot ask the user, hooks in front matter. |
| Anthropic, [Claude Code best practices](https://code.claude.com/docs/en/best-practices) | Interview the user before you build; a reviewer that did not write the code; a read-limited reviewer; "skip style" so the reviewer does not create noise; one worktree per parallel task. |
| Anthropic, [Building effective agents](https://www.anthropic.com/engineering/building-effective-agents) | Evaluator-optimizer loop with clear stop criteria. |
| OpenAI, [Codex subagents](https://developers.openai.com/codex/subagents) | `.codex/agents/*.toml` with `name`, `description`, `developer_instructions`, `model_reasoning_effort`; one narrow job per agent; no per-agent sandbox. |
| OpenAI, [Codex AGENTS.md](https://developers.openai.com/codex/guides/agents-md) | Codex reads `AGENTS.md`, not `CLAUDE.md`. |
| GitHub, [How to write a great agents.md](https://github.blog/ai-and-ml/github-copilot/how-to-write-a-great-agents-md-lessons-from-over-2,500-repositories) | One clear role; exact commands early; "always / ask first / never" limits; project facts. |
| Google, [Engineering practices: what to look for in a code review](https://google.github.io/eng-practices/review/reviewer/looking-for.html) | Review dimensions: design, functionality, complexity, tests, naming, docs, every line, context. |
| Amazon, [Kiro specs](https://kiro.dev/docs/specs/) | Requirements and acceptance criteria before code. |
| [Conventional Comments](https://conventionalcomments.org/) | A label on each comment, so blocking and optional comments are clear. |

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
                  1. reads the ticket, asks questions, writes requirements, waits for your OK
                  2. git worktree add .worktrees/<ticket>-<short-desc>
                  3. code + tests, all checks green, commit (no push)
                  4. round 1 ─▶ reviewer (new subagent) ─▶ findings in review file
                     fixes, checks green
                  5. round 2 ─▶ reviewer (new subagent) ─▶ verifies + new findings
                     fixes, checks green
                  6. final   ─▶ reviewer (new subagent) ─▶ approved-for-push | blocked
                  7. push, open PR
                  8. publish ─▶ reviewer (new subagent) ─▶ posts open minor findings and recommendations on the PR
```

### How the agents "wake up"

One agent session cannot start or wake another separate session. So the implementer is the main session, and it
starts the reviewer as a subagent for each round. Each subagent starts with a fresh context. The implementer sends
only the round, the worktree path and the review file path. It does not send its reasoning. So each review is
independent.

The implementer must be the main session because it must ask you questions. A Claude Code subagent cannot ask the
user questions.

See [Other ways to connect the agents](#other-ways-to-connect-the-agents) for file watching and direct messages.

### Requirements

The requirements come from a ticket (GitHub Issue, Jira, or another tracker) or from your request to the
implementer. The implementer writes them into section 1 of the review file and you confirm them. The reviewer reads
the ticket itself and checks section 1 against it. If the reviewer cannot read the ticket, it stops with `status:
blocked`. It never writes requirements itself. So give both agents access to the tracker (for example `gh` for
GitHub Issues, or a Jira connector).

### The review file

Path: `code-review/<work name>.md` in the main checkout. The work name is `<ticket id>-<short-desc>`, or
`<short-desc>` without a ticket. The worktree is `.worktrees/<work name>`. Template:
`docs/agents/review-template.md`. Git ignores `code-review/` and `.worktrees/`. The review file stays after the
worktree is removed, as local history.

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

Codex (custom agents are subagents, so the main session takes the role from `AGENTS.md`):

```bash
codex "Act as the implementer. Ticket: <link>"
```

You can also run the reviewer by hand in a second session, for example to review your own branch:

```bash
claude --agent reviewer "Review round 1. Worktree: $PWD/.worktrees/<work name>. Review file: $PWD/code-review/<work name>.md. Requirements: <ticket URL>. Base: origin/main"
```

## Other ways to connect the agents

The default is "one fresh reviewer subagent per round". It is the only way that works the same in Claude Code and
in Codex. It needs no polling, and each review starts without bias. These are the other ways, checked on
2026-12-15:

| Way | Tools | How it works | Why it is not the default |
|---|---|---|---|
| Watch the review file | Claude Code | Two live sessions. Each runs the [Monitor tool](https://code.claude.com/docs/en/tools-reference#monitor-tool) on the review file and reacts when `status` changes. | A watch ends after at most 30 minutes and must be started again. The reviewer session keeps its context between rounds, so it is less independent. Codex has no equivalent. |
| Direct messages | Claude Code | [Cross-session messaging](https://code.claude.com/docs/en/cross-session-messaging) (`SendMessage`, on by default) lets one session tell the other "round 1 is ready". | Same limits on independence. Codex has no equivalent. |
| Agent team | Claude Code | [Agent teams](https://code.claude.com/docs/en/agent-teams) (experimental) give teammates a shared task list and a mailbox. A teammate can use the `reviewer` definition. | Experimental. The docs say that for sequential work, subagents are more effective. |
| External orchestrator | Both | A script or the Agents SDK runs each step headless (`claude -p --agent reviewer`, `codex exec`) and reads `status` to choose the next step. OpenAI shows this with [Codex as an MCP server and the Agents SDK](https://developers.openai.com/codex/guides/agents-sdk). | Good for CI. But the implementer must ask you questions, so it must stay interactive. |

The review file is the record in every option, so you can change the mechanism later without changing the agents.

## Sources

The design follows these published practices (read 2026-12-15).

| Source | What we took |
|---|---|
| Anthropic, [Claude Code subagents](https://code.claude.com/docs/en/sub-agents) | File format and front matter (`tools`, `hooks`, `effort`), fresh context per subagent, subagents cannot ask the user, hooks in front matter. |
| Anthropic, [Claude Code best practices](https://code.claude.com/docs/en/best-practices) | Interview the user before you build; a reviewer that did not write the code; a read-limited reviewer; "skip style" so the reviewer does not create noise; one worktree per parallel task. |
| Anthropic, [Building effective agents](https://www.anthropic.com/engineering/building-effective-agents) | Evaluator-optimizer loop with clear stop criteria. |
| OpenAI, [Codex subagents](https://developers.openai.com/codex/subagents) | `.codex/agents/*.toml` with `name`, `description`, `developer_instructions`, `model_reasoning_effort`; one narrow job per agent; no per-agent sandbox. |
| OpenAI, [Codex AGENTS.md](https://developers.openai.com/codex/guides/agents-md) | Codex reads `AGENTS.md`, not `CLAUDE.md`. So `AGENTS.md` holds the project guide, and `CLAUDE.md` imports it with `@AGENTS.md`. |
| GitHub, [How to write a great agents.md](https://github.blog/ai-and-ml/github-copilot/how-to-write-a-great-agents-md-lessons-from-over-2,500-repositories) | One clear role; exact commands early; "always / ask first / never" limits; project facts. |
| Google, [Engineering practices: what to look for in a code review](https://google.github.io/eng-practices/review/reviewer/looking-for.html) | Review dimensions: design, functionality, complexity, tests, naming, docs, every line, context. |
| Amazon, [Kiro specs](https://kiro.dev/docs/specs/) | Requirements and acceptance criteria before code. |
| [Conventional Comments](https://conventionalcomments.org/) | A label on each comment, so blocking and optional comments are clear. |

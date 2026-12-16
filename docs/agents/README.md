# Implementer and reviewer agents

This repository has two AI agents for development work. They work in Claude Code and in OpenAI Codex.

| Agent | Job | Claude Code file | Codex file |
|---|---|---|---|
| `implementer` | Agrees the requirements with you, implements the change in its own git worktree, answers the review findings, pushes, opens the PR. | `.claude/agents/implementer.md` | `.codex/agents/implementer.toml` |
| `reviewer` | Reviews one round in a fresh context. Re-runs the checks. Records findings and a verdict. | `.claude/agents/reviewer.md` | `.codex/agents/reviewer.toml` |

The `.md` files are the source. The `.toml` files are generated. After you change an `.md` file, run
`uv run python .github/scripts/sync_agents.py`. `uv run task test` fails if a `.toml` file is out of date or has no
source (`testsrc/iceberg_schema_evolution/test_agents.py`).

`scripts/agent_workflow.py` holds the state of each run and makes every gate decision. Both agents, the Claude Code
and Codex hooks, and the git pre-push hook use it, so that they decide the same way
(`testsrc/iceberg_schema_evolution/test_agent_workflow.py`).

## Workflow

```text
you ──request──▶ implementer (main session)
   1. reads the ticket, asks questions, writes requirements      wf start, then you confirm: wf confirm-requirements
   2. .worktrees/<work name> on <type>/<work name>                wf worktree
   3. code + tests, commit, all required checks pass             wf checks --role implementer
   4. round 1 ──▶ new reviewer: checks, findings, verdict         wf request-review / begin-review / verdict
      answers every finding, commit, checks                       wf respond, wf checks
   5. round 2 ──▶ new reviewer: verifies answers, new findings
      answers every finding, commit, checks
   6. final   ──▶ new reviewer: verifies, read-only               approved | rejected
   7. push (pre-push gate), open the PR                           wf can-publish, wf record-pr
   8. post the open minor findings and recommendations            wf publish (one COMMENT review)
```

Phase rules (each is enforced by `wf`, not only by the prompts):

| Phase | Completion rule |
|---|---|
| Requirements | A readable source, section 1 with FR, NFR and AC (each with a source and a verification method), and the user's confirmation in their words. The work name is reserved atomically: a second `start` with the same name fails and keeps the old record. |
| Implementation | A clean worktree on the run's branch, and every required check passing for that commit (`implementer` role). |
| Rounds 1 and 2 | A new reviewer accepts the exact handoff (run id, round, head commit), runs every required check itself, and gives a verdict. Rounds 2 and final first verify every answer. A blocked or abandoned round never counts. |
| Final | Read-only. `approved` only with no open critical or major finding and all reviewer checks passing on that commit. |
| Publish | The pushed commit must be the approved commit, on the run's branch, with passing checks of both roles. Any new commit needs a new final review. The PR must point to that commit. `publish` posts one `COMMENT` review, anchors comments to diff lines, puts the rest in the body, and is safe to retry (it finds its earlier review by a marker). With no open finding it posts nothing. |

### Required checks

`uv run ruff check .`, `uv run ruff format --check .`, `uv run task test` and `uv run task e2e`. Each result is
recorded with the commit, the exit code and the log path (`code-review/logs/<work name>/`). A failure or a missing
result blocks the handoff and the approval. The implementer reuses a pass only for the same commit, lockfile,
`pyproject.toml` and Python; the reviewer always runs its own. Only you can exempt a check for one run
(`wf exempt-check` records your words), for example e2e for a docs-only change.

### How the agents "wake up"

One agent session cannot start or wake another separate session. So the implementer is the main session, and it
starts a new reviewer subagent for each round. The finished subagent call is the signal to continue: the
implementer then reads the state with `wf status` and checks that the round has a verdict. It sends the reviewer
only the handoff message, not its reasoning, so each review is independent.

The implementer must be the main session because it must ask you questions. A Claude Code subagent cannot ask the
user questions.

### Requirements

The requirements come from a ticket (GitHub Issue, Jira, or another tracker) or from your request. The implementer
writes them into section 1 of the record, with user amendments separate from the ticket, and you confirm them. The
reviewer reads the ticket itself and checks section 1 against it. If it cannot read the ticket, it reports the round
as `blocked`. It never writes requirements itself. So give both agents read access to the tracker (`gh`, or a Jira
connector).

### The run record

`code-review/<work name>.md` (requirements and notes, plus a generated state section) and
`code-review/<work name>.state.json` (machine state; only `wf` writes it, under a lock) in the main checkout. The
work name is `<ticket id>-<short-desc>`, or `<short-desc>` without a ticket. Git ignores `code-review/` and
`.worktrees/`, so the record stays after the worktree is removed, as local history. Template:
`docs/agents/review-template.md`.

Severities: **critical** and **major** block the push. **minor** needs a fix or an answer in rounds 1 and 2.
**recommendation** is optional. Open minor findings and recommendations after the final round go to the PR.

### Guards

| Guard | Where | What it checks |
|---|---|---|
| Claude Code hook | `.claude/settings.json` (`PreToolUse`, `onFailure: block`) | Bash, edits and connector calls. Uses `agent_type` to apply the role rules below. |
| Codex hook | `.codex/hooks.json` (`PreToolUse`) | The same function. Codex gives no agent role, so only the publish gate and the record protection apply. |
| git pre-push | `.pre-commit-config.yaml` (`uv run pre-commit install` installs it) | The pushed commit of a run's branch must be the approved commit. Branches of no run pass. |

- **Publish gate** (all clients): `git push`, `gh pr create` (also with `-R`/`--repo`) and `gh api` POST to
  `/pulls` from a run's worktree pass only when `wf can-publish` passes for HEAD. An agent role outside a run, or a
  connector that creates a PR or pushes files, is refused.
- **Implementer:** changes files only in its worktree and in `code-review/<work name>.md`; cannot run the
  reviewer's `wf` commands.
- **Reviewer:** edits no files; no git or `gh` writes (reads such as `gh api -X GET` and `gh issue view` pass);
  no shell writes (redirects to `/tmp` pass); connectors only to read; cannot run the implementer's `wf` commands.
- **Records:** `*.state.json` changes only through `wf`. A worktree under `.worktrees/` without a record, a corrupt
  record, unreadable hook input or a crash of the hook blocks the call (fail closed).

Claude Code runs project hooks after you trust the folder; `onFailure` needs Claude Code 2.1.295 or later. Codex runs
`.codex/hooks.json` only in a trusted project and after you approve the hook with `/hooks`.

### Limits

These guards stop mistakes. They are not a sandbox: an agent with a shell can bypass a command parser on purpose,
and in Codex a custom agent inherits the parent's sandbox and approval settings. For a hard boundary:

- Give push and PR rights only to the publish step: for example, let the agent sessions run without GitHub write
  credentials, and push from a session or CI job that runs `wf can-publish` first.
- Run the reviewer's checks without publishing credentials (a container, or a shell without `GH_TOKEN`).
- Protect `main` with a ruleset (this repository already requires a PR and the `ci-ok` check).

### Models and effort

- The implementer inherits the session's model and effort. Choose them when you start it: for routine changes a
  mid-size model at medium effort is a good start; for changes to apply logic, credentials or the workflow gate, a
  strong model at high effort. The generated Codex `implementer.toml` is used only when Codex spawns it as a
  subagent; as the main session, Codex uses your session settings.
- The reviewer uses high effort (`effort: high`; Codex `model_reasoning_effort = "high"`), because an independent
  review is the gate. Publishing needs no model: `wf publish` posts the reviewer's text as written.
- These are starting points. Compare cost, time, false positives and missed defects before you change them.

## Start the implementer

Claude Code:

```bash
claude --agent implementer "Implement <ticket URL>"
```

Codex (custom agents are subagents, so the main session takes the role from `AGENTS.md`):

```bash
codex "Act as the implementer. Ticket: <ticket URL>"
```

Run `uv run pre-commit install` once per clone, so that the pre-push gate is active.

## Other ways to connect the agents

The default is "one fresh reviewer subagent per round". It is the only way that works the same in Claude Code and
in Codex. It needs no polling, and each review starts without bias. These are the other ways, checked on
2026-12-15:

| Way | Tools | How it works | Why it is not the default |
|---|---|---|---|
| Watch the review file | Claude Code | Two live sessions. Each runs the [Monitor tool](https://code.claude.com/docs/en/tools-reference#monitor-tool) on the run record and reacts when its state changes. | A watch ends after at most 30 minutes and must be started again. The reviewer session keeps its context between rounds, so it is less independent. Codex has no equivalent. |
| Direct messages | Claude Code | [Cross-session messaging](https://code.claude.com/docs/en/cross-session-messaging) (`SendMessage`, on by default) lets one session tell the other "round 1 is ready". | Same limits on independence. Codex has no equivalent. |
| Agent team | Claude Code | [Agent teams](https://code.claude.com/docs/en/agent-teams) (experimental) give teammates a shared task list and a mailbox. A teammate can use the `reviewer` definition. | Experimental. The docs say that for sequential work, subagents are more effective. |
| External orchestrator | Both | A script or the Agents SDK runs each step headless (`claude -p --agent reviewer`, `codex exec`) and reads `status` to choose the next step. OpenAI shows this with [Codex as an MCP server and the Agents SDK](https://developers.openai.com/codex/guides/agents-sdk). | Good for CI. But the implementer must ask you questions, so it must stay interactive. |

The run record and `wf` are the same in every option, so you can change the mechanism later without changing the gates.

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

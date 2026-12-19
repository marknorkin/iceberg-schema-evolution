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
   2. .worktrees/<work name> on <type>/<work name>, git hook      wf worktree (runs wf install-hooks)
   3. code + tests, commit, all required checks pass             wf checks --role implementer
   4. round 1 ──▶ new reviewer: claims the attempt, checks,       wf request-review / begin-review / verdict
      findings, verdict
      answers every finding, commit, checks                       wf respond, wf checks
   5. round 2 ──▶ new reviewer: verifies answers, new findings
      answers every finding, commit, checks
   6. final   ──▶ new reviewer: verifies, read-only               approved | rejected
   7. push (pre-push gate), open the PR                           wf push, wf open-pr
   8. post the minor findings and recommendations left open       wf publish (one COMMENT review)
```

Phase rules (each is enforced by `wf`, not only by the prompts):

| Phase | Completion rule |
|---|---|
| Requirements | A readable source, section 1 with at least one FR and one NFR (each with `(source: ...; verified by: ...)`), ACs in `Given ..., when ..., then ...` form that cover every FR, one AC marked `unhappy path`, no template placeholder, and the user's confirmation in their words. `wf` stores a digest of section 1: a later change blocks every gate until you confirm again, and the review rounds start again from round 1. The work name is reserved atomically with both files: a second `start` fails and keeps the old record; a Markdown record without a state file is refused unless you pass `--import-record`. |
| Implementation | A clean worktree on the run's branch, and every required check passing for that commit (`implementer` role). |
| Rounds 1 and 2 | Each request creates an attempt with a new id. A new reviewer claims it once (`begin-review` with the attempt id, round and head commit), runs every required check itself for that attempt, and gives a verdict. Every reviewer command needs the attempt id, so a reviewer of an abandoned attempt cannot write. Findings and decisions are staged and applied only with a completed verdict; a blocked or abandoned attempt keeps them as evidence, applies nothing and never counts. Rounds 2 and final first decide every answer. |
| Final | Read-only. `approved` only with no open critical or major finding and all checks of that attempt passing on that commit. The approval freezes the minor findings and recommendations that stay open. After approval, `respond` is refused. |
| Publish | `wf push` pushes only the approved commit, only to the run's own branch on the run's repository. `wf open-pr` checks that origin has that commit, then opens the PR against `main` (or adopts the open PR of the branch) and records it. `record-pr` and `publish` re-run every gate (a failing check rerun blocks them) and check the PR's repository, base branch, head branch and head commit. `publish` posts the frozen findings as one `COMMENT` review, anchors comments to diff lines, puts the rest in the body, and is safe to retry (it finds its earlier review by a marker). With no open finding it posts nothing. A done run only reports its result. |

### Required checks

`uv run ruff check .`, `uv run ruff format --check .`, `uv run task test` and `uv run task e2e`. Each result is
recorded with the commit, the exit code and its own log file (`code-review/logs/<work name>/`, one file per run).
A failure or a missing result blocks the handoff and the approval. `wf` records the start of each check before it
runs, so an interrupted run leaves "not finished", and a check that dirties the tree is recorded as failed: an
earlier pass never stays in force. A review round completes only with a finished result of every check of that
attempt; a real failure must be recorded as a major finding. The implementer reuses a pass only for the same
commit, lockfile, `pyproject.toml` and Python; reviewer results belong to one attempt and never count for another.
The check list is fixed in the record: a record with another list is refused. Only you can exempt a check for one run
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
connector). The Claude Code reviewer has no tool allowlist: it inherits the session's connectors, file edits are
disallowed in its front matter, and the hook refuses connector writes for it.

### The run record

`code-review/<work name>.md` (requirements and notes, plus a generated state section) and
`code-review/<work name>.state.json` (machine state; only `wf` writes it, under a lock) in the main checkout. `wf`
validates the whole record, nested values included, and refuses a record that the gates could misread. A record of
an older schema stays readable with `wf status --json`, but it authorizes nothing. `wf status` prints a short
summary: the phase, the current attempt, the verdicts, the unresolved findings and the next action. The generated
section of the Markdown record shows the attempts, the check logs, the approval and the publication result (PR URL,
review id, posted findings). The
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
| git pre-push | `.git/hooks/pre-push`, installed by `wf install-hooks` (and by `wf worktree`) | Every ref update of the push, in two steps. **1. Unreviewed work.** A run's work is every commit reachable from its branches, its worktree `HEAD` and the revisions its record names (review attempts, findings, check results), so an amend or a rebase does not release an old revision. Trusted history is `origin/main` and the run branches' remote-tracking refs. A run's approved commit and its ancestors count as reviewed only while that approval still passes `can_publish` (current requirements, latest checks, blocker decisions); changed requirements, a failed check rerun or an open blocker take that away. An update is refused if the history it would publish (the pushed commit, minus trusted history, minus what the remote ref already has) holds work of another run that is neither trusted nor reviewed. So an exact tip, a child commit, a merge, a literal SHA or another branch name cannot carry that work out, and a run that merged an approved run does not block that run. After a run is squash-merged and its branch is deleted and pruned, a branch built on the old run commits is refused (those commits are no longer trusted); the message names the finished run. It gives the exact `git rebase --onto origin/main <approved commit> <branch>` command only when that replays just the dependent commits: no merge commit after the base (a rebase drops edits made while resolving a merge), one carried run, the approved commit is an ancestor of the pushed commit, and nothing after it is work of that run. With a merge commit (or when that cannot be checked) it gives no rebase template at all: replay your own commits by hand and reapply each merge commit's edits. Otherwise (the run was rewritten after the branch started, mixed history, several runs) it gives no exact command: find the commit where your own work starts, check `git diff` against its parent, and rebase from that parent, because a wrong upstream replays run commits that review removed. Every hint asks you to keep the old tip as `<branch>-before-replay` and check `git diff origin/main <branch>` before you push. For an update that carries no run work, the number of Git calls does not grow with the number of records or index entries; a deletion-only push reads nothing. **2. Destination.** An update belongs to a run if its local branch (`HEAD` resolved in the pushing worktree) or its remote branch is the run's branch, or if its commit is exactly one that the run's final review approved and that is not yet on `origin/main`. A branch is a run's branch if the branch index (`code-review/.branches/`), a git worktree under `.worktrees/`, or a record name (`<type>/<work name>`) says so, so a missing or old record cannot unmanage it. Such an update needs exactly one valid record; the remote branch must be the run's branch, the local source the run's branch or its approved SHA, the remote the run's repository, and the commit the approved one. One refused ref stops the whole push. Other branches and deletions pass. A hook that was there before is kept as `pre-push.local` and runs after the check with the same input. The check itself is `.git/agent-workflow-pre-push` (private to the repository). `wf` writes the hook only into the repository's own hooks folder. If `core.hooksPath` points elsewhere (a shared folder, or a relative path such as `.githooks`, which Git resolves in each worktree), `wf` changes nothing there. If that hook already passes the probe, `wf install-hooks` reports it as verified and exits 0; otherwise it prints a block for the top of that hook and exits 1. The block runs the check only in repositories that have it, stops the push on a refusal, gives the rest of the hook the same input, and removes its temporary file on every exit. `wf` never trusts the hook text: it runs the hook that a push from the given worktree runs, with a probe line that the check always refuses, and counts the hook as installed only if the hook then fails. `wf worktree` probes the new worktree and warns if a push from there is not guarded; `wf push` probes the run worktree and refuses. |

- **Publish gate** (all clients): raw `git push`, `gh pr create` and `gh api` POST to `/pulls`, and connector calls
  that push or create a PR, are refused for an agent role, inside a run's worktree, and anywhere when they name a
  run's branch. Use `wf push` and `wf open-pr`. A normal session can still push other branches.
- **Implementer:** `wf start` or `wf resume` binds the session (by its session id) to one run. The session then
  changes files only in that run's worktree and in that run's `code-review/<work name>.md`; a path that resolves
  elsewhere (also through a symlink) is refused. Every `wf` command that changes a run (`--work-name`, or the
  worktree it runs in, also after a quoted `cd`) must name the bound run; a command whose run cannot be determined
  is refused. It cannot run the reviewer's `wf` commands or `checks --role
  reviewer`.
- **Reviewer:** edits no files; no git or `gh` writes (reads such as `gh api -X GET` and `gh issue view` pass);
  no shell writes (redirects to `/tmp` pass); connector operations only if their name starts with a read verb
  (`get`, `list`, `search`, `read`, `fetch`, `view`, `query`, ...), all others are refused; cannot run the
  implementer's `wf` commands or `checks --role implementer`. Give the reviewer read-only tracker credentials where
  you can: the name rule is a second line of defense.
- **Records:** `*.state.json` changes only through `wf`. A worktree under `.worktrees/` without a record, a corrupt
  record, unreadable hook input or a crash of the hook blocks the call (fail closed).

Claude Code runs project hooks after you trust the folder; `onFailure` needs Claude Code 2.1.295 or later. Codex runs
`.codex/hooks.json` only in a trusted project and after you approve the hook with `/hooks`.

### Limits

These guards stop mistakes. They are not a sandbox: an agent with a shell can bypass a command parser on purpose,
and in Codex a custom agent inherits the parent's sandbox and approval settings. Shell commands of the implementer
are not limited to its worktree (only edit tools are), and Codex sends no agent role, so the role and session rules
apply only in Claude Code. A client runs a hook only if the hook is installed and trusted. For a hard boundary:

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

`wf worktree` installs the git pre-push hook. To install or verify it by hand, run `python3
scripts/agent_workflow.py install-hooks` in the checkout that will push (with a relative `core.hooksPath`, each
worktree has its own hook). Re-run it after you move the clone.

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
| Anthropic, [Claude Code subagents](https://code.claude.com/docs/en/sub-agents) | File format and front matter (`tools` and `disallowedTools`, `hooks`, `effort`), fresh context per subagent, subagents cannot ask the user, hooks in front matter. |
| Anthropic, [Claude Code best practices](https://code.claude.com/docs/en/best-practices) | Interview the user before you build; a reviewer that did not write the code; a read-limited reviewer; "skip style" so the reviewer does not create noise; one worktree per parallel task. |
| Anthropic, [Building effective agents](https://www.anthropic.com/engineering/building-effective-agents) | Evaluator-optimizer loop with clear stop criteria. |
| OpenAI, [Codex subagents](https://developers.openai.com/codex/subagents) | `.codex/agents/*.toml` with `name`, `description`, `developer_instructions`, `model_reasoning_effort`; one narrow job per agent; no per-agent sandbox. |
| OpenAI, [Codex AGENTS.md](https://developers.openai.com/codex/guides/agents-md) | Codex reads `AGENTS.md`, not `CLAUDE.md`. So `AGENTS.md` holds the project guide, and `CLAUDE.md` imports it with `@AGENTS.md`. |
| GitHub, [How to write a great agents.md](https://github.blog/ai-and-ml/github-copilot/how-to-write-a-great-agents-md-lessons-from-over-2,500-repositories) | One clear role; exact commands early; "always / ask first / never" limits; project facts. |
| Google, [Engineering practices: what to look for in a code review](https://google.github.io/eng-practices/review/reviewer/looking-for.html) | Review dimensions: design, functionality, complexity, tests, naming, docs, every line, context. |
| Amazon, [Kiro specs](https://kiro.dev/docs/specs/) | Requirements and acceptance criteria before code. |
| [Conventional Comments](https://conventionalcomments.org/) | A label on each comment, so blocking and optional comments are clear. |

---
branch: <branch>
worktree: <absolute path of the worktree>
requirements: <ticket URL, or "review file">
base: origin/main @ <short sha>
status: requirements-agreed
round: 0
---

# Code review: <work name>

The implementer and the reviewer agents share this file. The workflow and the rules are in
`docs/agents/README.md`. Keep this file in `code-review/<work name>.md` in the main checkout (not in the
worktree). Git ignores it: never commit it. It stays as local history.

Status values, in order (the owner sets it):

| Status | Set by | Meaning |
|---|---|---|
| `requirements-agreed` | implementer | The user confirmed section 1. Coding can start. |
| `ready-for-review-1` | implementer | Round 1 review can start. All checks are green. |
| `changes-requested-1` | reviewer | Round 1 findings are in section 3. |
| `ready-for-review-2` | implementer | All round 1 findings have a response. All checks are green. |
| `changes-requested-2` | reviewer | Round 2 findings are in section 3. |
| `ready-for-final` | implementer | All round 2 findings have a response. All checks are green. |
| `approved-for-push` | reviewer | No open critical or major finding. The implementer can push and open the PR. |
| `blocked` | reviewer | The reviewer cannot read the requirements, or critical or major findings stay open after the final round. The user must decide. |
| `pr-open` | implementer | The PR is open. The PR URL is in section 2. |
| `done` | reviewer | The open minor findings and recommendations are on the PR. |

## 1. Requirements (implementer, confirmed by the user)

Source: <ticket URL (GitHub Issue, Jira, ...), or "user request, <date>">

Each item has an id. Each item names its source: the ticket, the user's message, a file in the repo, or a cited
doc. Do not write an item without a source. The reviewer checks this section against the ticket.

### Functional requirements

- FR-1: <requirement> (source: <source>)

### Non-functional requirements

- NFR-1: <security, performance, compatibility, operability, ...> (source: <source>)

### Acceptance criteria

- AC-1 (FR-1): Given <context>, when <action>, then <result>.
- AC-2 (FR-1, unhappy path): Given <context>, when <invalid input or failure>, then <error and exit code>.

### Out of scope

- <item>

### Assumptions confirmed by the user

- A-1: <assumption> (confirmed: <date>)

## 2. Implementation log (implementer)

### Round 0: first implementation

- Changes: <files and why, with requirement ids>
- Tests added: <test names, with AC ids>
- Checks (command: result):
  - `uv run ruff check .`: pass
  - `uv run ruff format --check .`: pass
  - `uv run task test`: <N> passed, coverage <x>%
  - `uv run task e2e`: <pass, or "not run: reason">

### Round 1: responses

- <finding id>: fixed in <file:line>, or not fixed because <reason with source>

### Round 2: responses

- <finding id>: ...

### Push

- PR: <url>

## 3. Findings (reviewer)

Severity: **critical** and **major** block the push. **minor** needs a fix or an answer. **recommendation** is
optional. Finding status: `open`, `fixed`, `answered` (the reviewer accepts the answer), `wont-fix` (the reviewer
accepts that it is out of scope), `reopened`.

| ID | Round | Severity | Category | Location | Status |
|---|---|---|---|---|---|
| R1-01 | 1 | major | unhappy path | `src/...py:42` | open |

### R1-01: <one-line title>

- **Problem:** <what is wrong, and the impact>
- **Evidence:** <command output, a failing input, a spec or doc link>
- **Suggested fix:** <smallest change that solves it>
- **Implementer:** <response>
- **Reviewer, round 2:** <verified fixed / still open: why>

## 4. Verdicts (reviewer)

### Round 1

- Checks re-run by the reviewer: <commands and results>
- Requirements coverage: <AC ids with a test / without a test>
- Verdict: changes requested (<n> critical, <n> major, <n> minor, <n> recommendations)

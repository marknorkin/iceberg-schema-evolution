# Run record: <work name>

`scripts/agent_workflow.py start` copies this file to `code-review/<work name>.md` in the main checkout. Git
ignores it; it stays as local history. The implementer writes sections 1 and 2. Section 3 is generated from
`code-review/<work name>.state.json`: do not edit it. The workflow is in `docs/agents/README.md`.

## 1. Requirements (implementer; the user confirms)

Source: <requirements source>

Ticket version when read: <updated_at or revision, or "n/a">

Write each item with an id, its source and how it is verified. Sources: the ticket, a user amendment (A-n), a file
in the repo, or a cited doc. Write no item without a source. A conflict between the ticket and the user goes to
the user, not into this list.

### Functional requirements

- FR-1: <requirement> (source: <source>; verified by: <test name>)

### Non-functional requirements

- NFR-1: <security, compatibility, performance, operability, docs> (source: <source>; verified by: <test,
  measurement or inspection>)

### Acceptance criteria

- AC-1 (FR-1): Given <context>, when <action>, then <result>.
- AC-2 (FR-1, unhappy path): Given <context>, when <invalid input or failure>, then <error and exit code>.

### User amendments (clarifications that the ticket does not contain)

- A-1: <question> → <user's answer> (<date>)

### Out of scope

- <item>

## 2. Implementation notes (implementer)

Design decisions, with sources. The check results, the review rounds and the findings are in section 3.

- <decision> (source: <source>)

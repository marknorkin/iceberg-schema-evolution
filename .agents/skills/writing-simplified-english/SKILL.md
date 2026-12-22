---
name: writing-simplified-english
description: Writes and edits prose that people read in Simplified Technical English, based on ASD-STE100. The result has short active sentences, one idea per sentence, one term per meaning, and numbered steps for procedures. Use when writing or editing documentation, README or docs/ pages, specifications, plans, GitHub issues, pull request titles and descriptions, commit messages, review findings, code comments or error messages, or when the user asks for plain or clear English. Do not use for code, configuration, shell commands, quoted logs, or prompts for other agents.
---

# Writing simplified technical English

The readers are engineers who read fast. Many read English as a second language. They act on the text during deploys and incidents, so an unclear sentence can cause a wrong action. Write like an aircraft maintenance manual: short, literal, one idea at a time.

This skill uses about 80% of ASD-STE100. Use its sentence rules. Do not use its approved-word list: technical names are approved words.

## Scope

Apply the rules to:

- Docs: `README.md`, `SECURITY.md`, `docs/`, specifications, plans and reviews.
- GitHub text: issue titles and bodies, PR titles and descriptions, review comments, release notes.
- Commit messages.
- The prose part of code comments, docstrings, CLI help text and error messages.
- Answers in chat.

Do not apply the rules to:

- Code (Python, SQL, Jinja, Rego), YAML, JSON, TOML and shell commands.
- Identifiers, and log or error text that you quote.
- Text that the user tells you to keep verbatim.
- Prompts and briefs for other agents.

In `AGENTS.md`, `CLAUDE.md` and `SKILL.md` files, apply the rules to the text you add. Rewrite the existing text only if the user asks.

## Priority

1. Accuracy. Every fact, number, version, name and condition stays true.
2. Completeness. Keep every fact. If a fact makes a sentence too long, split the sentence. Do not drop the fact.
3. Style. Use the rules below. Style never outranks accuracy or completeness.

Style can make text shorter only by removing filler words. It never removes facts.

## Sentence rules

- Write one idea per sentence. A procedure sentence has 20 words or fewer. A descriptive sentence has 25 words or fewer.
- Use the active voice and the present tense. Name who or what does the action: "PyIceberg commits the transaction", not "the transaction is committed".
- Write a procedure as numbered steps, with one action per step. Start each step with a verb: "Run", "Set", "Do not". Put a condition before its action: "If the plan is stale, run `dry-run` again."
- Put a warning or caution before the step it applies to, not after it.
- Use one term for one meaning. If the text says "target catalog", do not also call it "remote catalog" or "destination".
- Use simple, common words: "use", not "utilize"; "start", not "initiate"; "make sure", not "ensure that"; "about", not "approximately".
- Keep the articles (a, an, the). Do not write in note style.
- Do not use -ing forms as nouns. Break up long noun stacks: "the cached runtime jar sha256 verification step" becomes "the step that checks the sha256 of each cached runtime jar".
- A paragraph has 6 sentences or fewer. Use a list or a table for parallel items.
- Spell out an acronym the first time a document uses it. Readers of this repo know these acronyms: CI, CLI, JVM, JDBC, S3, SQL, DDL, PR, URL.

Keep technical names exactly as written: file paths, flags, commands, classes, functions, versions, issue numbers, product names and error strings. Put code names in backticks. Do not replace a precise technical term with a vaguer common word.

## Rules for each kind of text

**Commit messages and PR titles.** The subject line uses Conventional Commits: `type: summary`, with an optional `(scope)` and an optional `!` for a breaking change. semantic-release reads the prefix to choose the release (see "Release & deployment" in `AGENTS.md`). When you edit an existing subject, keep its whole prefix unchanged, including whether it has a `!`. For example, keep `fix(cli):` and simplify only the summary. PRs are squash-merged, so the PR title becomes the commit subject, and the subject becomes a line in the GitHub Release notes. Write the summary in lowercase, in the imperative mood, with no period at the end. In the body, say why first, then what changed.

**PR descriptions.** Start with a short summary of what changed and why. Then add the parts that apply: notable decisions, the checks you ran and their results, and the risks. Squash merges also put the PR description into the commit body.

**GitHub issues.** State what happens and what you expected. Give numbered steps to reproduce the problem. Include the output of `iceberg-schema-evolution --version`. Write a bare `@name` only for a real login that you mean to notify.

**Specifications and plans.** State the goal, the non-goals, the current behavior and the proposed change. Write decisions as decisions ("The tool refuses ..."), not as possibilities. List the open questions separately.

**Review findings.** Give the location as `path:line`. Then say what is wrong, give one concrete case that fails, and say how to fix it.

**Error messages and CLI help.** Name the object, say what failed, and say what to do next.

## Examples

Before:
> In the event that a column has been removed from the table definition, it should be noted that the apply operation will be failed by the tool unless the `--allow-drops` flag has been provided.

After:
> If you remove a column from a table definition without `--allow-drops`, `apply` fails with exit code 1.

Before:
> Make sure you regenerate the plan file before applying, since a saved plan gets rejected when it no longer matches the recomputed one.

After:
> 1. Generate the plan with `--mode dry-run --plan-out plan.json`.
> 2. Review the plan.
> 3. Apply the reviewed plan with `--mode apply --plan plan.json`.
>
> If the recomputed plan differs from the saved plan, `apply` stops before it makes any change. Generate and review a new plan.

Before:
> fix: Fixed an issue where partition fields weren't being renamed properly when only their name was changed.

After:
> fix: rename a partition field whose name alone changed

## Check before you send

- Did a fact, number or condition from the source disappear? If yes, put it back.
- Is a sentence longer than its limit? Split it.
- Does a step contain two actions? Split it.
- Does one thing have two names? Choose one name.

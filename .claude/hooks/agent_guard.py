#!/usr/bin/env python3
"""PreToolUse guard for the implementer and reviewer agents (.claude/agents/).

Claude Code passes the tool call as JSON on stdin. Exit code 2 blocks the call and shows stderr to the agent.
Standard library only: the hook runs before the project environment exists in a new worktree.

Modes:
  push-gate         Bash: block `git push` and pull-request creation until the review file of the current
                    worktree (`code-review/<worktree name>.md` in the main checkout) has `status: approved-for-push`
                    (or a later status).
  review-file-only  Edit/Write: allow only Markdown files in a `code-review/` directory.
  reviewer-bash     Bash: block git and gh commands that change the repository or the pull request state.

This is a guard against mistakes, not a sandbox: the agent prompts hold the full rules.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

PUSH_ALLOWED_STATUSES = frozenset({"approved-for-push", "pr-open", "done"})

# Git subcommands that change the repository, its refs or the remote. `branch`, `tag` and `worktree` count only
# with the listed arguments, so that `git branch --show-current` stays allowed.
GIT_WRITE_SUBCOMMANDS = frozenset(
    {
        "push",
        "commit",
        "reset",
        "checkout",
        "switch",
        "rebase",
        "merge",
        "stash",
        "clean",
        "restore",
        "apply",
        "am",
        "cherry-pick",
        "revert",
        "rm",
        "mv",
        "pull",
        "fetch",
        "init",
        "gc",
        "update-ref",
    }
)
GIT_WRITE_ARGS = {
    "branch": {"-d", "-D", "-m", "-M", "--delete", "--move"},
    "tag": None,
    "worktree": {"add", "remove", "move", "prune"},
}
GH_WRITE = {
    "pr": {"create", "merge", "close", "edit", "ready", "reopen", "comment", "review"},
    "repo": None,
    "release": None,
}
_GIT_GLOBAL_OPTIONS_WITH_VALUE = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
_SEGMENT_SPLIT = re.compile(r"&&|\|\||[;|&\n()]")
_CD_PREFIX = re.compile(r"^\s*cd\s+(\S+)\s*&&")
_STATUS = re.compile(r"^status:\s*(\S+)\s*$", re.MULTILINE)


def _tokens(segment: str) -> list[str]:
    try:
        return shlex.split(segment)
    except ValueError:
        return segment.split()


def _invocations(command: str, program: str) -> list[tuple[list[str], list[str]]]:
    """Each call of `program` in a shell command, as (global options, subcommand and its arguments)."""
    calls = []
    for segment in _SEGMENT_SPLIT.split(command):
        tokens = _tokens(segment)
        for index, token in enumerate(tokens):
            if Path(token).name != program:
                continue
            options, rest = [], tokens[index + 1 :]
            while rest and rest[0].startswith("-"):
                option = rest.pop(0)
                options.append(option)
                if option in _GIT_GLOBAL_OPTIONS_WITH_VALUE and rest:
                    options.append(rest.pop(0))
            calls.append((options, rest))
            break
    return calls


def _is_write(rest: list[str], rules: dict, always: frozenset = frozenset()) -> bool:
    if not rest:
        return False
    if rest[0] in always:
        return True
    if rest[0] not in rules:
        return False
    args = rules[rest[0]]
    return args is None or any(arg in args for arg in rest[1:])


_GH_API_OPTIONS_WITH_VALUE = frozenset(
    {
        "-X",
        "--method",
        "-f",
        "-F",
        "--field",
        "--raw-field",
        "--input",
        "-H",
        "--header",
        "-q",
        "--jq",
        "-t",
        "--template",
        "--hostname",
        "--cache",
        "-p",
        "--preview",
    }
)


def _gh_api_endpoint(rest: list[str]) -> str:
    args = iter(rest[1:])
    for arg in args:
        if arg in _GH_API_OPTIONS_WITH_VALUE:
            next(args, None)
        elif not arg.startswith("-"):
            return arg
    return ""


def _gh_api_creates_pr(rest: list[str]) -> bool:
    if not rest or rest[0] != "api":
        return False
    endpoint = _gh_api_endpoint(rest)
    if not re.search(r"/pulls/?$", endpoint):
        return False
    writes = {"-f", "-F", "--field", "--raw-field", "--input"}
    return any(arg in writes or arg.startswith(("--field=", "--raw-field=")) for arg in rest) or "POST" in rest


def _gh_api_writes_pr_state(rest: list[str]) -> bool:
    """gh api calls the reviewer may not make: anything but GET, except posting a pull-request review."""
    if not rest or rest[0] != "api":
        return False
    endpoint = _gh_api_endpoint(rest)
    method_given = any(arg in {"-X", "--method"} for arg in rest) or any(a.startswith("--method=") for a in rest)
    writes = (
        _gh_api_creates_pr(rest)
        or method_given
        or any(arg in {"-f", "-F", "--field", "--raw-field", "--input"} for arg in rest)
    )
    return writes and not re.search(r"/pulls/\d+/reviews/?$", endpoint)


def _block(message: str) -> int:
    print(message, file=sys.stderr)
    return 2


def _git(cwd: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False)
    except OSError:
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _command_dir(command: str, cwd: Path) -> Path:
    """The directory a command runs in: a leading `cd X &&`, else `git -C X`, else the hook's cwd."""
    match = _CD_PREFIX.match(command)
    if match:
        return (cwd / Path(match.group(1)).expanduser()).resolve()
    for options, _ in _invocations(command, "git"):
        if "-C" in options and options.index("-C") + 1 < len(options):
            return (cwd / Path(options[options.index("-C") + 1]).expanduser()).resolve()
    return cwd


def review_file_for(directory: Path) -> Path | None:
    """`code-review/<worktree name>.md` in the main checkout (the parent of the shared .git directory)."""
    top = _git(directory, "rev-parse", "--show-toplevel")
    common = _git(directory, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not top or not common:
        return None
    return Path(common).parent / "code-review" / f"{Path(top).name}.md"


def review_status(review_file: Path) -> str | None:
    try:
        text = review_file.read_text(encoding="utf-8")
    except OSError:
        return None
    match = _STATUS.search(text)
    return match.group(1) if match else None


def is_publish_command(command: str) -> bool:
    if any(rest[:1] == ["push"] for _, rest in _invocations(command, "git")):
        return True
    return any(rest[:2] == ["pr", "create"] or _gh_api_creates_pr(rest) for _, rest in _invocations(command, "gh"))


def push_gate(payload: dict) -> int:
    command = payload.get("tool_input", {}).get("command", "")
    if not is_publish_command(command):
        return 0
    directory = _command_dir(command, Path(payload.get("cwd") or ".").resolve())
    review_file = review_file_for(directory)
    if review_file is None:
        return _block(f"Blocked: {directory} is not in a git repository. Push from the worktree of the change.")
    status = review_status(review_file)
    if status not in PUSH_ALLOWED_STATUSES:
        return _block(
            f"Blocked: {review_file} has status {status or '<missing file or status>'}. Push and pull-request "
            "creation need status approved-for-push, which only the reviewer sets after the final round."
        )
    return 0


def review_file_only(payload: dict) -> int:
    tool_input = payload.get("tool_input", {})
    raw = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
    path = Path(payload.get("cwd") or ".", raw).resolve() if raw else None
    if path is not None and path.parent.name == "code-review" and path.suffix == ".md":
        return 0
    return _block(f"Blocked: the reviewer writes only to code-review/*.md, not to {raw or '<no path>'}.")


def reviewer_bash(payload: dict) -> int:
    command = payload.get("tool_input", {}).get("command", "")
    git_writes = any(_is_write(rest, GIT_WRITE_ARGS, GIT_WRITE_SUBCOMMANDS) for _, rest in _invocations(command, "git"))
    gh_writes = any(
        _is_write(rest, GH_WRITE) or _gh_api_writes_pr_state(rest) for _, rest in _invocations(command, "gh")
    )
    if git_writes or gh_writes:
        return _block("Blocked: the reviewer does not change the repository or the pull request state.")
    return 0


MODES = {"push-gate": push_gate, "review-file-only": review_file_only, "reviewer-bash": reviewer_bash}


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in MODES:
        return _block(f"usage: agent_guard.py {{{'|'.join(MODES)}}}")
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _block("Blocked: cannot read the hook input.")
    if not isinstance(payload, dict):
        return _block("Blocked: cannot read the hook input.")
    return MODES[argv[1]](payload)


if __name__ == "__main__":
    sys.exit(main(sys.argv))

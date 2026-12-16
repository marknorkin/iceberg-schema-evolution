"""Tests for scripts/agent_workflow.py: the run state machine, the publish gate and the tool-call policy.

Real git repositories (a bare origin, a main checkout and a run worktree) and a fake GitHub API. The check commands
are replaced by a fake runner, so no test runs ruff or pytest recursively.
"""

import importlib.util
import io
import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
REPO = "owner/repo"


@pytest.fixture(scope="module")
def wf():
    spec = importlib.util.spec_from_file_location("agent_workflow", REPO_ROOT / "scripts" / "agent_workflow.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(cwd, *args):
    subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
    )


def _commit(path, name, text="x\n"):
    (path / name).write_text(text, encoding="utf-8")
    _git(path, "add", name)
    _git(path, "commit", "-q", "-m", f"change {name}")
    return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()


@pytest.fixture
def main(tmp_path, wf, monkeypatch):
    """A main checkout with an origin, the record template and the gitignore entries of the real repository."""
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    checkout = tmp_path / "repo"
    _git(tmp_path, "clone", "-q", str(origin), str(checkout))
    _git(checkout, "checkout", "-q", "-b", "main")
    (checkout / "docs" / "agents").mkdir(parents=True)
    shutil.copy(REPO_ROOT / "docs" / "agents" / "review-template.md", checkout / "docs" / "agents")
    (checkout / ".gitignore").write_text(".worktrees/\ncode-review/\n", encoding="utf-8")
    _git(checkout, "add", ".")
    _git(checkout, "commit", "-q", "-m", "init")
    _git(checkout, "push", "-q", "origin", "main")
    monkeypatch.setattr(wf, "github_repo", lambda url: REPO)
    return checkout.resolve()


class Checks:
    """Fake check runner: every check passes unless its name is in `failing`."""

    def __init__(self):
        self.failing = set()
        self.calls = []

    def __call__(self, command, cwd, log):
        name = next(n for n, c in REQUIRED if c == command)
        self.calls.append(name)
        log.write_text(f"{command}\n", encoding="utf-8")
        return 1 if name in self.failing else 0


REQUIRED = (("lint", "lint ."), ("test", "test ."))


@pytest.fixture
def checks(wf, monkeypatch):
    monkeypatch.setattr(wf, "REQUIRED_CHECKS", REQUIRED)
    return Checks()


def _confirmable(run):
    text = run.md_path.read_text(encoding="utf-8")
    text = text.replace("- FR-1: <requirement>", "- FR-1: print a summary").replace(
        "- AC-1 (FR-1): Given <context>", "- AC-1 (FR-1): Given a plan"
    )
    run.md_path.write_text(text, encoding="utf-8")


@pytest.fixture
def run(wf, main, checks):
    """A run with confirmed requirements, a worktree and one committed change."""
    wf.cmd_start(main, "gh-1-summary", "https://github.com/owner/repo/issues/1", "2026-12-01T10:00:00Z")
    run = wf.Run(main, "gh-1-summary")
    _confirmable(run)
    wf.cmd_confirm_requirements(run, "Mark: yes, go (2026-12-16 10:00)")
    wf.cmd_worktree(run, "feat")
    _commit(run_worktree(run), "feature.py")
    return run


def run_worktree(run):
    return run.main / ".worktrees" / run.work_name


def _review(wf, run, checks, round_name, findings=(), verify=(), result="complete"):
    """One reviewer pass: accept the handoff, run checks, verify and add findings, give the verdict."""
    state, message = wf.cmd_request_review(run, round_name)
    attempt = state["rounds"][-1]
    assert f"Head: {attempt['sha']}" in message and f"Run: {state['run_id']}" in message
    wf.cmd_begin_review(run, state["run_id"], round_name, attempt["sha"])
    wf.cmd_checks(run, "reviewer", force=False, runner=checks)
    for finding_id, verification in verify:
        wf.cmd_verify_finding(run, state["run_id"], finding_id, verification, "checked the test")
    for severity in findings:
        wf.cmd_add_finding(run, state["run_id"], severity, "tests", "feature.py:1", f"{severity} problem", "detail")
    return wf.cmd_verdict(run, state["run_id"], result, "summary")


def _fix(wf, run, checks, finding_id, action="fixed", commit=True):
    if commit:
        _commit(run_worktree(run), f"fix-{finding_id}.py")
    wf.cmd_respond(run, finding_id, action, "feature.py:2, test_feature")
    wf.cmd_checks(run, "implementer", force=False, runner=checks)


def _approved_run(wf, run, checks, final_findings=()):
    """Round 1 (a major), round 2 (a minor, deferred), final approved; returns the approved state."""
    wf.cmd_checks(run, "implementer", force=False, runner=checks)
    assert _review(wf, run, checks, "1", findings=["major"])["rounds"][-1]["verdict"] == "changes-requested"
    _fix(wf, run, checks, "R1-01")
    state = _review(wf, run, checks, "2", findings=["minor"], verify=[("R1-01", "verified")])
    assert state["rounds"][-1]["verdict"] == "changes-requested"
    _fix(wf, run, checks, "R2-01", action="deferred", commit=False)
    state = _review(wf, run, checks, "final", findings=final_findings, verify=[("R2-01", "reopened")])
    return state


class FakeGitHub:
    def __init__(self, branch, sha, files=None):
        self.pr = {
            "state": "open",
            "html_url": "https://github.com/owner/repo/pull/7",
            "base": {"repo": {"full_name": REPO}},
            "head": {"repo": {"full_name": REPO}, "ref": branch, "sha": sha},
        }
        self.files = files if files is not None else [{"filename": "feature.py", "patch": "@@ -0,0 +1,2 @@\n+x\n+y"}]
        self.reviews = []
        self.posts = []
        self.lose_next_response = False

    def __call__(self, path, method="GET", payload=None):
        if method == "POST":
            self.posts.append(payload)
            review = {"id": 100 + len(self.reviews), "body": payload["body"]}
            self.reviews.append(review)
            if self.lose_next_response:
                self.lose_next_response = False
                raise ConnectionError("response lost")
            return review
        if path.endswith("/pulls/7"):
            return self.pr
        if "/reviews?" in path:
            return list(self.reviews) if path.endswith("page=1") else []
        if "/files?" in path:
            return self.files if path.endswith("page=1") else []
        raise AssertionError(path)


def _hook(wf, payload, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(payload if isinstance(payload, str) else json.dumps(payload)))
    code = wf.main(["hook"])
    return code, capsys.readouterr().err


# --- full workflow -------------------------------------------------------------------------------------------------


def test_complete_run_from_start_to_published_comments(wf, run, checks):
    state = _approved_run(wf, run, checks)
    assert state["rounds"][-1]["verdict"] == "approved" and state["phase"] == "approved"
    head = state["rounds"][-1]["sha"]
    assert wf.can_publish(state, head, "feat/gh-1-summary") == []

    github = FakeGitHub("feat/gh-1-summary", head)
    wf.cmd_record_pr(run, "https://github.com/owner/repo/pull/7", github)
    state = wf.cmd_publish(run, github)
    assert state["phase"] == "done" and state["publication"]["posted"] == ["R2-01"]
    (post,) = github.posts
    assert post["event"] == "COMMENT" and post["commit_id"] == head
    assert post["comments"] == [
        {"path": "feature.py", "line": 1, "side": "RIGHT", "body": "**minor (R2-01):** minor problem\n\ndetail"}
    ]
    assert f"run={state['run_id']} sha={head}" in post["body"]
    record = run.md_path.read_text(encoding="utf-8")
    assert "phase **done**" in record and "R1-01 · major · verified" in record and "R2-01 · minor · reopened" in record


def test_publish_with_no_open_findings_posts_nothing(wf, run, checks):
    wf.cmd_checks(run, "implementer", force=False, runner=checks)
    for round_name in ("1", "2", "final"):
        state = _review(wf, run, checks, round_name)
    assert [a["verdict"] for a in state["rounds"]] == ["no-changes", "no-changes", "approved"]
    github = FakeGitHub("feat/gh-1-summary", state["rounds"][-1]["sha"])
    wf.cmd_record_pr(run, "https://github.com/owner/repo/pull/7", github)
    assert wf.cmd_publish(run, github)["publication"]["result"] == "nothing to post"
    assert github.posts == []


def test_publish_after_a_lost_response_reconciles_instead_of_posting_twice(wf, run, checks):
    state = _approved_run(wf, run, checks)
    github = FakeGitHub("feat/gh-1-summary", state["rounds"][-1]["sha"], files=[])
    wf.cmd_record_pr(run, "https://github.com/owner/repo/pull/7", github)
    github.lose_next_response = True
    with pytest.raises(ConnectionError):
        wf.cmd_publish(run, github)
    assert run.load()["phase"] == "published", "a failed publish changes nothing"
    state = wf.cmd_publish(run, github)
    assert len(github.posts) == 1 and state["publication"]["review_id"] == 100
    assert "Findings outside the diff" in github.posts[0]["body"], "an anchor outside the diff goes to the body"
    assert wf.cmd_publish(run, github)["phase"] == "done" and len(github.posts) == 1


def test_publish_refuses_a_pull_request_that_is_not_the_approved_commit(wf, run, checks):
    state = _approved_run(wf, run, checks)
    github = FakeGitHub("feat/gh-1-summary", "0" * 40)
    with pytest.raises(wf.WorkflowError, match="head commit is 0000"):
        wf.cmd_record_pr(run, "https://github.com/owner/repo/pull/7", github)
    github.pr["head"]["sha"] = state["rounds"][-1]["sha"]
    with pytest.raises(wf.WorkflowError, match="not a pull request of owner/repo"):
        wf.cmd_record_pr(run, "https://github.com/other/repo/pull/7", github)


# --- C1: the approval covers one commit ----------------------------------------------------------------------------


def test_a_commit_after_the_final_approval_needs_a_new_final_review(wf, run, checks):
    state = _approved_run(wf, run, checks)
    approved = state["rounds"][-1]["sha"]
    new_head = _commit(run_worktree(run), "late.py")
    reasons = wf.can_publish(run.load(), new_head, "feat/gh-1-summary")
    assert any("covers" in r for r in reasons)
    assert any("implementer check lint has no result" in r for r in reasons)
    wf.cmd_checks(run, "implementer", force=False, runner=checks)
    state = _review(wf, run, checks, "final", verify=[])
    assert state["rounds"][-1]["sha"] == new_head != approved
    assert wf.can_publish(state, new_head, "feat/gh-1-summary") == []


def test_publish_is_refused_for_another_branch_or_without_both_rounds(wf, run, checks):
    state = _approved_run(wf, run, checks)
    head = state["rounds"][-1]["sha"]
    assert "branch main is not the run's branch" in "; ".join(wf.can_publish(state, head, "main"))
    state["rounds"] = [a for a in state["rounds"] if a["round"] != "2"]
    assert "review round 2 has no completed verdict" in wf.can_publish(state, head, "feat/gh-1-summary")


def test_open_critical_or_major_at_final_rejects(wf, run, checks):
    state = _approved_run(wf, run, checks, final_findings=["critical"])
    assert state["rounds"][-1]["verdict"] == "rejected" and state["phase"] == "in-review"
    assert any("RF-01" in r for r in wf.can_publish(state, state["rounds"][-1]["sha"], "feat/gh-1-summary"))


def test_wont_fix_is_only_for_non_blocking_findings(wf, run, checks):
    wf.cmd_checks(run, "implementer", force=False, runner=checks)
    _review(wf, run, checks, "1", findings=["major"])
    _fix(wf, run, checks, "R1-01", action="disputed")
    state, _ = wf.cmd_request_review(run, "2")
    wf.cmd_begin_review(run, state["run_id"], "2", state["rounds"][-1]["sha"])
    with pytest.raises(wf.WorkflowError, match="cannot be wont-fix"):
        wf.cmd_verify_finding(run, state["run_id"], "R1-01", "wont-fix", "no")


# --- M4: only completed rounds count -------------------------------------------------------------------------------


def test_a_blocked_or_abandoned_round_does_not_count(wf, run, checks):
    wf.cmd_checks(run, "implementer", force=False, runner=checks)
    state, _ = wf.cmd_request_review(run, "1")
    wf.cmd_begin_review(run, state["run_id"], "1", state["rounds"][-1]["sha"])
    assert wf.cmd_verdict(run, state["run_id"], "blocked", "no access to requirements")["rounds"][-1]["verdict"] == (
        "blocked"
    )
    with pytest.raises(wf.WorkflowError, match="the next review is round 1, not 2"):
        wf.cmd_request_review(run, "2")
    wf.cmd_request_review(run, "1")
    with pytest.raises(wf.WorkflowError, match="round 1 is pending"):
        wf.cmd_request_review(run, "1")
    wf.cmd_abandon_round(run, "reviewer crashed")
    assert wf.next_round(run.load()) == "1"


def test_the_reviewer_must_accept_the_exact_handoff(wf, run, checks):
    wf.cmd_checks(run, "implementer", force=False, runner=checks)
    state, _ = wf.cmd_request_review(run, "1")
    head = state["rounds"][-1]["sha"]
    with pytest.raises(wf.WorkflowError, match="wrong handoff"):
        wf.cmd_begin_review(run, "another-run", "1", head)
    with pytest.raises(wf.WorkflowError, match="no pending round 2"):
        wf.cmd_begin_review(run, state["run_id"], "2", head)
    with pytest.raises(wf.WorkflowError, match="begin-review"):
        wf.cmd_add_finding(run, state["run_id"], "minor", "c", "l", "t", "d")
    _commit(run_worktree(run), "moved.py")
    with pytest.raises(wf.WorkflowError, match="HEAD moved"):
        wf.cmd_begin_review(run, state["run_id"], "1", head)


# --- M5: checks gate every handoff and approval --------------------------------------------------------------------


def test_failing_or_missing_checks_block_handoff_and_approval(wf, run, checks):
    with pytest.raises(wf.WorkflowError, match="implementer check lint has no result"):
        wf.cmd_request_review(run, "1")
    checks.failing = {"test"}
    _, passed = wf.cmd_checks(run, "implementer", force=False, runner=checks)
    assert not passed
    with pytest.raises(wf.WorkflowError, match="implementer check test failed"):
        wf.cmd_request_review(run, "1")
    checks.failing = set()
    wf.cmd_checks(run, "implementer", force=False, runner=checks)
    state, _ = wf.cmd_request_review(run, "1")
    wf.cmd_begin_review(run, state["run_id"], "1", state["rounds"][-1]["sha"])
    checks.failing = {"lint"}
    wf.cmd_checks(run, "reviewer", force=False, runner=checks)
    with pytest.raises(wf.WorkflowError, match="record a failure as a major finding"):
        wf.cmd_verdict(run, state["run_id"], "complete", "looks fine")
    wf.cmd_add_finding(run, state["run_id"], "major", "checks", "lint.log", "lint fails", "see log")
    assert wf.cmd_verdict(run, state["run_id"], "complete", "lint fails")["rounds"][-1]["verdict"] == (
        "changes-requested"
    )


def test_implementer_reuses_a_cached_pass_but_the_reviewer_always_runs(wf, run, checks):
    wf.cmd_checks(run, "implementer", force=False, runner=checks)
    wf.cmd_checks(run, "implementer", force=False, runner=checks)
    assert checks.calls == ["lint", "test"]
    wf.cmd_checks(run, "implementer", force=True, runner=checks)
    assert len(checks.calls) == 4
    with pytest.raises(wf.WorkflowError, match="only during a started review"):
        wf.cmd_checks(run, "reviewer", force=False, runner=checks)


def test_checks_need_a_committed_tree_and_exemptions_need_the_users_words(wf, run, checks):
    (run_worktree(run) / "dirty.py").write_text("x", encoding="utf-8")
    with pytest.raises(wf.WorkflowError, match="uncommitted changes"):
        wf.cmd_checks(run, "implementer", force=False, runner=checks)
    (run_worktree(run) / "dirty.py").unlink()
    with pytest.raises(wf.WorkflowError, match="user-approval"):
        wf.cmd_exempt_check(run, "test", "no docker", " ")
    wf.cmd_exempt_check(run, "test", "no docker", "Mark: skip e2e for this docs change")
    wf.cmd_checks(run, "implementer", force=False, runner=checks)
    assert checks.calls == ["lint"]


# --- M7, m1: names, records and requirements -----------------------------------------------------------------------


def test_a_work_name_is_reserved_once_and_history_is_kept(wf, run):
    before = run.state_path.read_text(encoding="utf-8")
    with pytest.raises(wf.WorkflowError, match="exists"):
        wf.cmd_start(run.main, "gh-1-summary", "user request", None)
    assert run.state_path.read_text(encoding="utf-8") == before
    with pytest.raises(wf.WorkflowError, match="invalid work name"):
        wf.Run(run.main, "Bad Name")
    with pytest.raises(wf.WorkflowError, match="main checkout"):
        wf.cmd_start(run_worktree(run), "other", "user request", None)


def test_requirements_need_content_and_the_users_confirmation(wf, main, checks):
    wf.cmd_start(main, "docs-only", "user request", None)
    run = wf.Run(main, "docs-only")
    assert run.load()["phase"] == "draft"
    assert "## 3. Workflow state (generated)" in run.md_path.read_text(encoding="utf-8")
    with pytest.raises(wf.WorkflowError, match="at least one FR and one AC"):
        wf.cmd_confirm_requirements(run, "yes")
    _confirmable(run)
    with pytest.raises(wf.WorkflowError, match="quote the user's confirmation"):
        wf.cmd_confirm_requirements(run, " ")
    with pytest.raises(wf.WorkflowError, match="needs requirements-agreed"):
        wf.cmd_worktree(run, "docs")
    wf.cmd_confirm_requirements(run, "Mark: ok")
    with pytest.raises(wf.WorkflowError, match="branch type"):
        wf.cmd_worktree(run, "feature")


@pytest.mark.parametrize(
    "content, message",
    [
        (b"\xff\xfe", "unreadable run record"),
        (b"{}", "missing keys"),
        (b"[]", "not a JSON object"),
    ],
)
def test_a_corrupt_record_is_refused(wf, run, content, message):
    run.state_path.write_bytes(content)
    with pytest.raises(wf.WorkflowError, match=message):
        run.load()


def test_a_record_with_a_wrong_type_or_schema_is_refused(wf, run):
    state = run.load()
    for key, value, message in [("revision", True, "wrong type"), ("schema", 2, "schema 2"), ("phase", "x", "unknown")]:
        broken = dict(state, **{key: value})
        with pytest.raises(wf.WorkflowError, match=message):
            wf.validate_state(broken)


# --- hooks: M1, M2, M3, m2 -----------------------------------------------------------------------------------------


def _bash(command, cwd, agent=""):
    payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}
    if agent:
        payload["agent_type"] = agent
    return payload


@pytest.mark.parametrize(
    "command",
    [
        "git push -u origin feat/gh-1-summary",
        "git -c x=1 push",
        "gh -R owner/repo pr create --title t",
        "gh --repo=owner/repo pr create",
        "gh api repos/owner/repo/pulls -f title=t",
        "gh api -X POST repos/owner/repo/pulls --input b.json",
        "uv run ruff check . && git push",
    ],
)
def test_publishing_from_a_run_is_blocked_until_approval(wf, run, checks, monkeypatch, capsys, command):
    for agent in ("implementer", ""):
        code, err = _hook(wf, _bash(command, run_worktree(run), agent), monkeypatch, capsys)
        assert code == 2 and "publishing is blocked" in err


def test_publishing_is_allowed_after_approval_and_blocked_again_after_a_new_commit(
    wf, run, checks, monkeypatch, capsys
):
    _approved_run(wf, run, checks)
    payload = _bash("gh -R owner/repo pr create --fill", run_worktree(run), "implementer")
    assert _hook(wf, payload, monkeypatch, capsys)[0] == 0
    _commit(run_worktree(run), "late.py")
    assert _hook(wf, payload, monkeypatch, capsys)[0] == 2


def test_outside_a_run_only_the_agents_are_restricted(wf, main, monkeypatch, capsys):
    assert _hook(wf, _bash("git push", main), monkeypatch, capsys)[0] == 0, "a normal session is not managed"
    code, err = _hook(wf, _bash("git push", main, "implementer"), monkeypatch, capsys)
    assert code == 2 and "only from the worktree of a run" in err


def test_a_worktree_without_a_record_fails_closed(wf, run, monkeypatch, capsys):
    run.state_path.unlink()
    code, err = _hook(wf, _bash("git push", run_worktree(run)), monkeypatch, capsys)
    assert code == 2 and "has no run record" in err


def test_a_corrupt_record_blocks_instead_of_crashing(wf, run, monkeypatch, capsys):
    run.state_path.write_bytes(b"\xff\xfe")
    code, err = _hook(wf, _bash("git push", run_worktree(run)), monkeypatch, capsys)
    assert code == 2 and "unreadable run record" in err


@pytest.mark.parametrize("stdin", ["not json", "[1]", '{"tool_name": "Bash", "tool_input": "x"}'])
def test_unreadable_hook_input_blocks(wf, monkeypatch, capsys, stdin):
    assert _hook(wf, stdin, monkeypatch, capsys)[0] == 2


@pytest.mark.parametrize(
    "command, expected",
    [
        ("git diff origin/main...HEAD", 0),
        ("git status && git log --oneline", 0),
        ("git branch --show-current", 0),
        ("git config --get user.name", 0),
        ("gh issue view 1", 0),
        ("gh api -X GET repos/owner/repo/issues/1", 0),
        ("gh api repos/owner/repo/pulls/7/files", 0),
        ("uv run task test 2>&1 | tail -5", 0),
        ("uv run pytest -q > /tmp/out.txt", 0),
        ("python3 scripts/agent_workflow.py add-finding --run-id x", 0),
        ("python3 scripts/agent_workflow.py checks --role reviewer", 0),
        ("git commit -am x", 2),
        ("git -C /wt push", 2),
        ("git checkout main", 2),
        ("git config user.name x", 2),
        ("gh pr comment 7 -b x", 2),
        ("gh api repos/owner/repo/pulls/7/reviews -f event=COMMENT", 2),
        ("gh api -X PATCH repos/owner/repo/pulls/7 -f state=closed", 2),
        ("echo hi > README.md", 2),
        ("sed -i s/a/b/ README.md", 2),
        ("cp a b", 2),
        ("cat code-review/x.state.json", 2),
        ("python3 scripts/agent_workflow.py publish", 2),
        ("python3 scripts/agent_workflow.py respond --id R1-01", 2),
    ],
)
def test_reviewer_shell_policy(wf, main, monkeypatch, capsys, command, expected):
    assert _hook(wf, _bash(command, main, "reviewer"), monkeypatch, capsys)[0] == expected


@pytest.mark.parametrize("subcommand", ["verdict", "add-finding", "verify-finding", "begin-review"])
def test_the_implementer_cannot_record_review_results(wf, main, monkeypatch, capsys, subcommand):
    command = f"python3 scripts/agent_workflow.py {subcommand} --run-id x"
    assert _hook(wf, _bash(command, main, "implementer"), monkeypatch, capsys)[0] == 2


def test_edit_policy(wf, run, monkeypatch, capsys):
    worktree = run_worktree(run)

    def edit(path, agent, tool="Edit"):
        payload = {"tool_name": tool, "tool_input": {"file_path": str(path)}, "cwd": str(worktree), "agent_type": agent}
        return _hook(wf, payload, monkeypatch, capsys)[0]

    assert edit(worktree / "feature.py", "implementer") == 0
    assert edit(run.md_path, "implementer") == 0
    assert edit(run.main / "README.md", "implementer") == 2, "the main checkout is not the place to change code"
    assert edit(run.state_path, "implementer") == 2
    assert edit(run.state_path, "") == 2
    assert edit(run.md_path, "reviewer") == 2
    assert edit(run.main / "code-review" / "other-task.md", "reviewer") == 2
    assert edit(run.main / "README.md", "") == 0, "a normal session is not restricted"
    patch = {"command": f"*** Begin Patch\n*** Update File: {run.state_path}\n*** End Patch"}
    payload = {"tool_name": "apply_patch", "tool_input": patch, "cwd": str(worktree)}
    assert _hook(wf, payload, monkeypatch, capsys)[0] == 2, "Codex apply_patch is checked too"


@pytest.mark.parametrize(
    "tool, agent, expected",
    [
        ("mcp__github__create_pull_request", "implementer", 2),
        ("mcp__github__push_files", "reviewer", 2),
        ("mcp__github__create_pull_request", "", 0),
        ("mcp__atlassian__get_issue", "reviewer", 0),
        ("mcp__atlassian__add_comment", "reviewer", 2),
        ("mcp__github__get_pull_request", "reviewer", 0),
    ],
)
def test_connector_policy(wf, main, monkeypatch, capsys, tool, agent, expected):
    payload = {"tool_name": tool, "tool_input": {}, "cwd": str(main), "agent_type": agent}
    assert _hook(wf, payload, monkeypatch, capsys)[0] == expected


def test_connector_publishing_from_a_run_is_blocked_without_a_role(wf, run, monkeypatch, capsys):
    payload = {"tool_name": "mcp__github__create_pull_request", "tool_input": {}, "cwd": str(run_worktree(run))}
    assert _hook(wf, payload, monkeypatch, capsys)[0] == 2


# --- git pre-push --------------------------------------------------------------------------------------------------


def test_pre_push_checks_the_pushed_commit(wf, run, checks, capsys):
    worktree = run_worktree(run)
    head = subprocess.run(["git", "-C", str(worktree), "rev-parse", "HEAD"], capture_output=True, text=True).stdout
    stdin = f"refs/heads/feat/gh-1-summary {head.strip()} refs/heads/feat/gh-1-summary {'0' * 40}\n"
    assert wf.cmd_pre_push(worktree, {}, stdin) == 1
    assert "pre-push blocked" in capsys.readouterr().err
    state = _approved_run(wf, run, checks)
    approved = state["rounds"][-1]["sha"]
    env = {
        "PRE_COMMIT_TO_REF": approved,
        "PRE_COMMIT_LOCAL_BRANCH": "refs/heads/feat/gh-1-summary",
        "PRE_COMMIT_REMOTE_BRANCH": "refs/heads/feat/gh-1-summary",
    }
    assert wf.cmd_pre_push(worktree, env, "") == 0
    assert wf.cmd_pre_push(worktree, dict(env, PRE_COMMIT_TO_REF="1" * 40), "") == 1
    other = f"refs/heads/main {'1' * 40} refs/heads/main {'0' * 40}\n"
    assert wf.cmd_pre_push(run.main, {}, other) == 0, "branches of no run are not managed"
    assert wf.cmd_pre_push(worktree, {}, f"(delete) {'0' * 40} refs/heads/feat/gh-1-summary {'1' * 40}\n") == 0


def test_pre_push_fails_closed_on_a_corrupt_record(wf, run, capsys):
    run.state_path.write_text("{", encoding="utf-8")
    assert wf.cmd_pre_push(run.main, {}, f"refs/heads/x {'1' * 40} refs/heads/x {'0' * 40}\n") == 1


# --- CLI -----------------------------------------------------------------------------------------------------------


def test_cli_reports_refusals_and_status(wf, run, monkeypatch, capsys):
    monkeypatch.chdir(run_worktree(run))
    assert wf.main(["can-publish"]) == 1
    assert "refused:" in capsys.readouterr().err
    assert wf.main(["status"]) == 0
    assert json.loads(capsys.readouterr().out)["work_name"] == "gh-1-summary"
    assert wf.main(["request-review", "--round", "1"]) == 1
    assert "no result" in capsys.readouterr().err

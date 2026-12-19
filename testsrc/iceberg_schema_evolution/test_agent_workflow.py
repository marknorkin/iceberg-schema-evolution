"""Tests for scripts/agent_workflow.py: the run state machine, the publish gate and the tool-call policy.

Real git repositories (a bare origin, a main checkout and run worktrees) and a fake GitHub API. The check commands
are replaced by a fake runner, so no test runs ruff or pytest recursively. The git pre-push hook and the tool-call
hook are also tested through their real entry points: an installed hook under a real `git push`, and the script
started as a subprocess.
"""

import copy
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "agent_workflow.py"
REPO = "owner/repo"
BRANCH = "feat/gh-1-summary"
ZERO = "0" * 40

REQUIREMENTS = """## 1. Requirements (implementer; the user confirms)

Source: https://github.com/owner/repo/issues/1

Ticket version when read: 2026-12-01T10:00:00Z

### Functional requirements

- FR-1: print a summary of the plan (source: ticket; verified by: test_summary)

### Non-functional requirements

- NFR-1: no secret appears in the summary (source: AGENTS.md; verified by:
  test_summary_hides_secrets)

### Acceptance criteria

- AC-1 (FR-1): Given a plan, when dry-run ends, then the summary lists each change.
- AC-2 (FR-1, unhappy path): Given no plan, when dry-run ends, then it prints "no changes" and exits 0.

### Out of scope

- colors

"""


@pytest.fixture(autouse=True)
def isolated_git(tmp_path_factory, monkeypatch):
    """No test reads or changes the developer's git configuration or shared hooks (also in subprocesses)."""
    config = tmp_path_factory.mktemp("gitconfig") / "config"
    config.write_text("[init]\n\tdefaultBranch = main\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture(scope="module")
def wf():
    spec = importlib.util.spec_from_file_location("agent_workflow", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(cwd, *args, check=True):
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=check,
        capture_output=True,
        text=True,
    )


def _head(path):
    return _git(path, "rev-parse", "HEAD").stdout.strip()


def _commit(path, name, text="x\n"):
    (path / name).write_text(text, encoding="utf-8")
    _git(path, "add", name)
    _git(path, "commit", "-q", "-m", f"change {name}")
    return _head(path)


def _checkout(tmp_path):
    """A bare origin and a main checkout with the record template and the gitignore entries of the real repo."""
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
    return checkout.resolve()


@pytest.fixture
def plain_main(tmp_path):
    """A main checkout whose run records name the local origin, as the real hook subprocess sees it."""
    return _checkout(tmp_path)


@pytest.fixture
def main(plain_main, wf, monkeypatch):
    """A main checkout whose origin counts as the GitHub repository owner/repo (in-process tests only)."""
    monkeypatch.setattr(wf, "github_repo", lambda url: REPO)
    return plain_main


class Checks:
    """Fake check runner: every required check passes unless its name is in `failing`."""

    def __init__(self, wf):
        self.wf = wf
        self.failing = set()
        self.calls = []
        self.during = None

    def __call__(self, command, cwd, log):
        name = next(n for n, c in self.wf.REQUIRED_CHECKS if c == command)
        self.calls.append(name)
        log.write_text(f"{command}\n", encoding="utf-8")
        if self.during:
            self.during()
        return 1 if name in self.failing else 0


@pytest.fixture
def checks(wf):
    return Checks(wf)


def _set_requirements(run, section=REQUIREMENTS):
    text = run.md_path.read_text(encoding="utf-8")
    head, rest = text.split("## 1. Requirements", 1)
    run.md_path.write_text(head + section + "## 2." + rest.split("## 2.", 1)[1], encoding="utf-8")


def _make_run(wf, main, name="gh-1-summary", branch_type="feat"):
    """A run with confirmed requirements, a worktree and one committed change."""
    wf.cmd_start(main, name, "https://github.com/owner/repo/issues/1", "2026-12-01T10:00:00Z")
    run = wf.Run(main, name)
    _set_requirements(run)
    wf.cmd_confirm_requirements(run, "Mark: yes, go (2026-12-16 10:00)")
    wf.cmd_worktree(run, branch_type)
    _commit(_tree(run), f"{name}.py")
    return run


@pytest.fixture
def run(wf, main):
    return _make_run(wf, main)


def _tree(run):
    return run.main / ".worktrees" / run.work_name


def _review(wf, run, checks, round_name, findings=(), verify=(), result="complete", run_checks=True):
    """One reviewer pass: claim the handoff, run checks, decide responses and add findings, give the verdict."""
    state, message = wf.cmd_request_review(run, round_name)
    attempt = state["attempts"][-1]
    assert f"Head: {attempt['sha']}" in message and f"Attempt: {attempt['id']}" in message
    wf.cmd_begin_review(run, attempt["id"], round_name, attempt["sha"])
    if run_checks:
        wf.cmd_checks(run, "reviewer", attempt["id"], runner=checks)
    for finding_id, decision in verify:
        wf.cmd_verify_finding(run, attempt["id"], finding_id, decision, "checked the test")
    for severity in findings:
        wf.cmd_add_finding(run, attempt["id"], severity, "tests", "feature.py:1", f"{severity} problem", "detail")
    return wf.cmd_verdict(run, attempt["id"], result, "summary")


def _fix(wf, run, checks, finding_id, action="fixed", commit=True):
    if commit:
        _commit(_tree(run), f"fix-{finding_id}.py")
    wf.cmd_respond(run, finding_id, action, "feature.py:2, test_feature")
    wf.cmd_checks(run, "implementer", runner=checks)


def _approved_run(wf, run, checks, final_findings=()):
    """Round 1 (a major, fixed), round 2 (a minor, deferred), final (reopens the minor); returns the state."""
    wf.cmd_checks(run, "implementer", runner=checks)
    assert _review(wf, run, checks, "1", findings=["major"])["attempts"][-1]["verdict"] == "changes-requested"
    _fix(wf, run, checks, "R1-01")
    state = _review(wf, run, checks, "2", findings=["minor"], verify=[("R1-01", "verified")])
    assert state["attempts"][-1]["verdict"] == "changes-requested"
    _fix(wf, run, checks, "R2-01", action="deferred", commit=False)
    return _review(wf, run, checks, "final", findings=final_findings, verify=[("R2-01", "reopened")])


class FakeGitHub:
    def __init__(self, sha, branch=BRANCH, files=None, pulls=()):
        self.pr = {
            "number": 7,
            "state": "open",
            "html_url": "https://github.com/owner/repo/pull/7",
            "base": {"repo": {"full_name": REPO}, "ref": "main"},
            "head": {"repo": {"full_name": REPO}, "ref": branch, "sha": sha},
        }
        self.branch_sha = sha
        self.open_pulls = list(pulls)
        self.files = files if files is not None else [{"filename": "feature.py", "patch": "@@ -0,0 +1,2 @@\n+x\n+y"}]
        self.reviews = []
        self.posts = []
        self.calls = []
        self.lose_next_response = False

    def __call__(self, path, method="GET", payload=None):
        self.calls.append((method, path))
        if method == "POST" and path.endswith("/pulls"):
            self.posts.append(payload)
            return {"number": 7}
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
        if "/branches/" in path:
            return {"commit": {"sha": self.branch_sha}}
        if "/pulls?head=" in path:
            return self.open_pulls
        if "/reviews?" in path:
            return list(self.reviews) if path.endswith("page=1") else []
        if "/files?" in path:
            return self.files if path.endswith("page=1") else []
        raise AssertionError(path)


def _hook(wf, payload, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(payload if isinstance(payload, str) else json.dumps(payload)))
    code = wf.main(["hook"])
    return code, capsys.readouterr().err


# --- full workflow and publication (R2-06, R2-11) ------------------------------------------------------------------


def test_complete_run_publishes_the_findings_frozen_at_approval(wf, run, checks):
    state = _approved_run(wf, run, checks)
    assert state["attempts"][-1]["verdict"] == "approved" and state["phase"] == "approved"
    head = state["approval"]["sha"]
    assert [f["id"] for f in state["approval"]["outstanding"]] == ["R2-01"]
    assert wf.can_publish(run, state, head) == []

    github = FakeGitHub(head)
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
    assert "- Pull request: https://github.com/owner/repo/pull/7" in record
    assert "- Result: posted review 100" in record and "- Review id: 100" in record and "- Posted: R2-01" in record
    assert "-reviewer-" in record and ".log`" in record, "the record names each check's log"


def test_open_pr_checks_origin_then_opens_or_adopts_the_pull_request(wf, run, checks):
    state = _approved_run(wf, run, checks)
    github = FakeGitHub(state["approval"]["sha"])
    github.branch_sha = "1" * 40
    with pytest.raises(wf.WorkflowError, match="run `push` first"):
        wf.cmd_open_pr(run, "feat: summary", "body", github)
    assert not any(method == "POST" for method, _ in github.calls), "nothing is created before validation"
    github.branch_sha = state["approval"]["sha"]
    state = wf.cmd_open_pr(run, "feat: summary", "body", github)
    assert github.posts == [{"title": "feat: summary", "head": BRANCH, "base": "main", "body": "body"}]
    assert state["phase"] == "published" and state["publication"]["base"] == "main"

    other = _make_run(wf, run.main, "gh-2-other")
    other_state = _approved_run(wf, other, checks)
    adopted = FakeGitHub(other_state["approval"]["sha"], branch="feat/gh-2-other", pulls=[{"number": 7}])
    wf.cmd_open_pr(other, "feat: other", "", adopted)
    assert adopted.posts == [], "an open pull request for the branch is adopted"


def test_publish_with_no_open_findings_posts_nothing_and_says_so(wf, run, checks):
    wf.cmd_checks(run, "implementer", runner=checks)
    for round_name in ("1", "2", "final"):
        state = _review(wf, run, checks, round_name)
    assert [a["verdict"] for a in state["attempts"]] == ["no-changes", "no-changes", "approved"]
    github = FakeGitHub(state["approval"]["sha"])
    wf.cmd_record_pr(run, "https://github.com/owner/repo/pull/7", github)
    assert wf.cmd_publish(run, github)["publication"]["result"] == "nothing to post"
    assert github.posts == []
    record = run.md_path.read_text(encoding="utf-8")
    assert "- Result: nothing to post" in record and "- Review id: none" in record and "- Posted: none" in record


def test_publish_after_a_lost_response_reconciles_and_a_done_run_calls_nothing(wf, run, checks):
    state = _approved_run(wf, run, checks)
    github = FakeGitHub(state["approval"]["sha"], files=[])
    wf.cmd_record_pr(run, "https://github.com/owner/repo/pull/7", github)
    github.lose_next_response = True
    with pytest.raises(ConnectionError):
        wf.cmd_publish(run, github)
    assert run.load()["phase"] == "published", "a failed publish changes nothing"
    state = wf.cmd_publish(run, github)
    assert len(github.posts) == 1 and state["publication"]["review_id"] == 100
    assert state["publication"]["result"] == "found review 100"
    assert "Findings outside the diff" in github.posts[0]["body"], "an anchor outside the diff goes to the body"
    calls = len(github.calls)
    assert wf.cmd_publish(run, github)["phase"] == "done" and len(github.calls) == calls
    assert any("phase is done" in r for r in wf.can_publish(run, run.load(), state["approval"]["sha"]))
    assert "- Result: found review 100" in run.md_path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "change, message",
    [
        (lambda pr: pr["head"].update(sha=ZERO), "head commit is 0000"),
        (lambda pr: pr["base"].update(ref="release"), "base branch is release"),
        (lambda pr: pr["head"].update(ref="feat/other"), "head branch is feat/other"),
        (lambda pr: pr.update(state="closed"), "state is closed"),
    ],
)
def test_record_and_publish_refuse_a_pull_request_that_does_not_match(wf, run, checks, change, message):
    state = _approved_run(wf, run, checks)
    github = FakeGitHub(state["approval"]["sha"])
    change(github.pr)
    with pytest.raises(wf.WorkflowError, match=message):
        wf.cmd_record_pr(run, "https://github.com/owner/repo/pull/7", github)
    with pytest.raises(wf.WorkflowError, match="not a pull request of owner/repo"):
        wf.cmd_record_pr(run, "https://github.com/other/repo/pull/7", github)
    good = FakeGitHub(state["approval"]["sha"])
    wf.cmd_record_pr(run, "https://github.com/owner/repo/pull/7", good)
    change(good.pr)
    with pytest.raises(wf.WorkflowError, match=message):
        wf.cmd_publish(run, good)
    assert good.posts == [] and run.load()["phase"] == "published"


def test_responses_are_refused_after_approval_and_cannot_hide_a_finding(wf, run, checks):
    state = _approved_run(wf, run, checks)
    with pytest.raises(wf.WorkflowError, match="phase is approved"):
        wf.cmd_respond(run, "R2-01", "deferred", "later")
    github = FakeGitHub(state["approval"]["sha"])
    wf.cmd_record_pr(run, "https://github.com/owner/repo/pull/7", github)
    with pytest.raises(wf.WorkflowError, match="phase is published"):
        wf.cmd_respond(run, "R2-01", "deferred", "later")
    assert wf.cmd_publish(run, github)["publication"]["posted"] == ["R2-01"]


def test_a_failing_rerun_after_approval_blocks_record_and_publish(wf, run, checks):
    state = _approved_run(wf, run, checks)
    checks.failing = {"test"}
    wf.cmd_checks(run, "implementer", force=True, runner=checks)
    github = FakeGitHub(state["approval"]["sha"])
    with pytest.raises(wf.WorkflowError, match="implementer check test failed"):
        wf.cmd_record_pr(run, "https://github.com/owner/repo/pull/7", github)
    checks.failing = set()
    wf.cmd_checks(run, "implementer", force=True, runner=checks)
    wf.cmd_record_pr(run, "https://github.com/owner/repo/pull/7", github)
    checks.failing = {"e2e"}
    wf.cmd_checks(run, "implementer", force=True, runner=checks)
    with pytest.raises(wf.WorkflowError, match="implementer check e2e failed"):
        wf.cmd_publish(run, github)
    assert github.posts == [] and run.load()["phase"] == "published"


def test_a_commit_after_the_final_approval_needs_a_new_final_review(wf, run, checks):
    state = _approved_run(wf, run, checks)
    approved = state["approval"]["sha"]
    new_head = _commit(_tree(run), "late.py")
    reasons = wf.can_publish(run, run.load(), new_head)
    assert any("covers" in r for r in reasons) and any(
        "implementer check ruff-check has no result" in r for r in reasons
    )
    wf.cmd_checks(run, "implementer", runner=checks)
    state = _review(wf, run, checks, "final", verify=[("R2-01", "reopened")])
    assert state["approval"]["sha"] == new_head != approved
    assert wf.can_publish(run, state, new_head) == []


def test_open_critical_or_major_at_final_rejects(wf, run, checks):
    state = _approved_run(wf, run, checks, final_findings=["critical"])
    assert state["attempts"][-1]["verdict"] == "rejected" and state["phase"] == "in-review"
    assert state["approval"] is None
    assert any("RF-01" in r for r in wf.can_publish(run, state, state["attempts"][-1]["sha"]))


def test_wont_fix_is_only_for_non_blocking_findings(wf, run, checks):
    wf.cmd_checks(run, "implementer", runner=checks)
    _review(wf, run, checks, "1", findings=["major"])
    _fix(wf, run, checks, "R1-01", action="disputed")
    state, _ = wf.cmd_request_review(run, "2")
    attempt = state["attempts"][-1]
    wf.cmd_begin_review(run, attempt["id"], "2", attempt["sha"])
    with pytest.raises(wf.WorkflowError, match="cannot be wont-fix"):
        wf.cmd_verify_finding(run, attempt["id"], "R1-01", "wont-fix", "no")


# --- attempts (R2-03) ----------------------------------------------------------------------------------------------


def _start_attempt(wf, run, round_name="1"):
    state, _ = wf.cmd_request_review(run, round_name)
    attempt = state["attempts"][-1]
    wf.cmd_begin_review(run, attempt["id"], round_name, attempt["sha"])
    return attempt


def test_a_blocked_or_abandoned_attempt_does_not_count(wf, run, checks):
    wf.cmd_checks(run, "implementer", runner=checks)
    attempt = _start_attempt(wf, run)
    assert wf.cmd_verdict(run, attempt["id"], "blocked", "no access")["attempts"][-1]["verdict"] == "blocked"
    with pytest.raises(wf.WorkflowError, match="the next review is round 1, not 2"):
        wf.cmd_request_review(run, "2")
    wf.cmd_request_review(run, "1")
    with pytest.raises(wf.WorkflowError, match="round 1 is pending"):
        wf.cmd_request_review(run, "1")
    wf.cmd_abandon_round(run, "reviewer crashed")
    assert wf.next_round(run.load()) == "1"


def test_each_attempt_has_its_own_id_and_is_claimed_once(wf, run, checks):
    wf.cmd_checks(run, "implementer", runner=checks)
    state, first = wf.cmd_request_review(run, "1")
    old = state["attempts"][-1]
    wf.cmd_abandon_round(run, "lost the handoff")
    state, second = wf.cmd_request_review(run, "1")
    new = state["attempts"][-1]
    assert old["id"] != new["id"] and first != second, "a retry at the same commit gets a new handoff"
    with pytest.raises(wf.WorkflowError, match="not the pending review"):
        wf.cmd_begin_review(run, old["id"], "1", new["sha"])
    with pytest.raises(wf.WorkflowError, match="is round 1 at"):
        wf.cmd_begin_review(run, new["id"], "2", new["sha"])
    with pytest.raises(wf.WorkflowError, match="begin-review"):
        wf.cmd_add_finding(run, new["id"], "minor", "c", "l", "t", "d")
    wf.cmd_begin_review(run, new["id"], "1", new["sha"])
    with pytest.raises(wf.WorkflowError, match="already claimed"):
        wf.cmd_begin_review(run, new["id"], "1", new["sha"])


def test_the_reviewer_stops_when_head_moved_after_the_handoff(wf, run, checks):
    wf.cmd_checks(run, "implementer", runner=checks)
    state, _ = wf.cmd_request_review(run, "1")
    attempt = state["attempts"][-1]
    _commit(_tree(run), "moved.py")
    with pytest.raises(wf.WorkflowError, match="HEAD moved"):
        wf.cmd_begin_review(run, attempt["id"], "1", attempt["sha"])


def test_a_delayed_reviewer_cannot_write_after_its_attempt_ended(wf, run, checks):
    wf.cmd_checks(run, "implementer", runner=checks)
    old = _start_attempt(wf, run)
    wf.cmd_abandon_round(run, "reviewer timed out")
    new = _start_attempt(wf, run)
    for late in (
        lambda: wf.cmd_add_finding(run, old["id"], "major", "c", "l", "t", "d"),
        lambda: wf.cmd_verdict(run, old["id"], "complete", "late"),
        lambda: wf.cmd_verdict(run, old["id"], "blocked", "late"),
        lambda: wf.cmd_checks(run, "reviewer", old["id"], runner=checks),
    ):
        with pytest.raises(wf.WorkflowError, match="no longer valid"):
            late()
    wf.cmd_checks(run, "reviewer", new["id"], runner=checks)
    assert wf.cmd_verdict(run, new["id"], "complete", "ok")["attempts"][-1]["verdict"] == "no-changes"


def test_abandoning_after_partial_verification_applies_nothing(wf, run, checks):
    wf.cmd_checks(run, "implementer", runner=checks)
    _review(wf, run, checks, "1", findings=["major"])
    _fix(wf, run, checks, "R1-01")
    attempt = _start_attempt(wf, run, "2")
    wf.cmd_verify_finding(run, attempt["id"], "R1-01", "verified", "test passes")
    wf.cmd_add_finding(run, attempt["id"], "minor", "c", "feature.py:1", "t", "d")
    state = wf.cmd_abandon_round(run, "reviewer ended early")
    assert wf._finding(state, "R1-01")["status"] == "responded", "the staged decision is not applied"
    assert [f["id"] for f in state["findings"]] == ["R1-01"], "the staged finding is not applied"
    assert len(state["attempts"][-1]["staged_verifications"]) == 1, "the evidence is kept"
    retry = _start_attempt(wf, run, "2")
    wf.cmd_checks(run, "reviewer", retry["id"], runner=checks)
    with pytest.raises(wf.WorkflowError, match="decide every responded finding.*: R1-01"):
        wf.cmd_verdict(run, retry["id"], "complete", "ok")
    wf.cmd_verify_finding(run, retry["id"], "R1-01", "verified", "test passes")
    with pytest.raises(wf.WorkflowError, match="already decided"):
        wf.cmd_verify_finding(run, retry["id"], "R1-01", "reopened", "again")
    state = wf.cmd_verdict(run, retry["id"], "complete", "ok")
    assert wf._finding(state, "R1-01")["status"] == "verified" and state["attempts"][-1]["verdict"] == "no-changes"
    assert "abandoned" in run.md_path.read_text(encoding="utf-8")


# --- checks (R2-04) ------------------------------------------------------------------------------------------------


def test_reviewer_checks_of_one_attempt_never_count_for_another(wf, run, checks):
    wf.cmd_checks(run, "implementer", runner=checks)
    _review(wf, run, checks, "1")
    attempt = _start_attempt(wf, run, "2")
    with pytest.raises(wf.WorkflowError, match=f"of attempt {attempt['id'][:8]} has no result"):
        wf.cmd_verdict(run, attempt["id"], "complete", "same HEAD, no new checks")
    wf.cmd_checks(run, "reviewer", attempt["id"], runner=checks)
    wf.cmd_verdict(run, attempt["id"], "complete", "ok")
    state = _review(wf, run, checks, "final", run_checks=False, result="blocked")
    assert state["approval"] is None


def test_every_check_run_keeps_its_own_log(wf, run, checks):
    wf.cmd_checks(run, "implementer", runner=checks)
    wf.cmd_checks(run, "implementer", force=True, runner=checks)
    attempt = _start_attempt(wf, run)
    wf.cmd_checks(run, "reviewer", attempt["id"], runner=checks)
    wf.cmd_checks(run, "reviewer", attempt["id"], runner=checks)
    logs = [r["log"] for r in run.load()["checks"]]
    assert len(logs) == len(set(logs)) == 16 and all(Path(log).exists() for log in logs)
    assert all(attempt["id"][:8] in log for log in logs[8:])


def test_a_result_is_not_saved_if_the_attempt_ended_while_the_checks_ran(wf, run, checks):
    wf.cmd_checks(run, "implementer", runner=checks)
    attempt = _start_attempt(wf, run)
    checks.during = lambda: wf.cmd_abandon_round(run, "replaced") if pending(wf, run) else None
    with pytest.raises(wf.WorkflowError, match="no longer valid"):
        wf.cmd_checks(run, "reviewer", attempt["id"], runner=checks)
    results = [r for r in run.load()["checks"] if r["role"] == "reviewer"]
    assert results and all(r["exit_code"] == wf.NOT_FINISHED for r in results), "only the start was recorded"


def pending(wf, run):
    return wf.pending_attempt(run.load()) is not None


def test_failing_or_missing_checks_block_handoff_and_approval(wf, run, checks):
    with pytest.raises(wf.WorkflowError, match="implementer check ruff-check has no result"):
        wf.cmd_request_review(run, "1")
    checks.failing = {"test"}
    _, passed = wf.cmd_checks(run, "implementer", runner=checks)
    assert not passed
    with pytest.raises(wf.WorkflowError, match="implementer check test failed"):
        wf.cmd_request_review(run, "1")
    checks.failing = set()
    wf.cmd_checks(run, "implementer", runner=checks)
    attempt = _start_attempt(wf, run)
    checks.failing = {"ruff-check"}
    wf.cmd_checks(run, "reviewer", attempt["id"], runner=checks)
    with pytest.raises(wf.WorkflowError, match="record a failure as a major finding"):
        wf.cmd_verdict(run, attempt["id"], "complete", "looks fine")
    wf.cmd_add_finding(run, attempt["id"], "major", "checks", "lint.log", "lint fails", "see log")
    state = wf.cmd_verdict(run, attempt["id"], "complete", "lint fails")
    assert state["attempts"][-1]["verdict"] == "changes-requested"


def test_implementer_reuses_a_cached_pass_and_roles_keep_their_own_checks(wf, run, checks):
    wf.cmd_checks(run, "implementer", runner=checks)
    wf.cmd_checks(run, "implementer", runner=checks)
    assert len(checks.calls) == 4
    wf.cmd_checks(run, "implementer", force=True, runner=checks)
    assert len(checks.calls) == 8
    with pytest.raises(wf.WorkflowError, match="need --attempt"):
        wf.cmd_checks(run, "reviewer", runner=checks)
    with pytest.raises(wf.WorkflowError, match="belong to no review attempt"):
        wf.cmd_checks(run, "implementer", "abc", runner=checks)


def test_checks_need_a_committed_tree_and_exemptions_need_the_users_words(wf, run, checks):
    (_tree(run) / "dirty.py").write_text("x", encoding="utf-8")
    with pytest.raises(wf.WorkflowError, match="uncommitted changes"):
        wf.cmd_checks(run, "implementer", runner=checks)
    (_tree(run) / "dirty.py").unlink()
    with pytest.raises(wf.WorkflowError, match="user-approval"):
        wf.cmd_exempt_check(run, "e2e", "no docker", " ")
    wf.cmd_exempt_check(run, "e2e", "no docker", "Mark: skip e2e for this docs change")
    wf.cmd_checks(run, "implementer", runner=checks)
    assert "e2e" not in checks.calls and len(checks.calls) == 3


# --- record validation (R2-05) -------------------------------------------------------------------------------------


def _attempt_of(state, round_name):
    return next(a for a in state["attempts"] if a["round"] == round_name)


@pytest.mark.parametrize(
    "corrupt, message",
    [
        (lambda s: _attempt_of(s, "1").update(verdict="looks-good"), "not legal for round 1"),
        (lambda s: _attempt_of(s, "final").update(verdict="no-changes"), "not legal for round final"),
        (lambda s: s["findings"][0].update(status="opne"), "status 'opne' is unknown"),
        (lambda s: s["findings"][0].update(severity="huge"), "severity 'huge' is unknown"),
        (lambda s: s.update(required_checks=[]), "check manifest"),
        (lambda s: s["required_checks"][0].update(command="true"), "check manifest"),
        (lambda s: s["checks"].append(dict(s["checks"][0], name="lint")), "not a required check"),
        (lambda s: s["checks"].append(dict(s["checks"][0], role="robot")), "role 'robot' is unknown"),
        (lambda s: s["findings"].append(copy.deepcopy(s["findings"][0])), "duplicate finding id R1-01"),
        (lambda s: s["attempts"].remove(_attempt_of(s, "1")), "out of order|names no known attempt"),
        (lambda s: s["attempts"].append(copy.deepcopy(_attempt_of(s, "1"))), "duplicate attempt id"),
        (lambda s: s["attempts"].insert(0, dict(_attempt_of(s, "1"), id="x", verdict=None)), "not the latest"),
        (lambda s: s["findings"][0]["history"].clear(), "verified without a reviewer decision"),
        (lambda s: s["exemptions"].update(lint={"reason": "r", "user_approval": "u", "at": "t"}), "unknown check"),
        (lambda s: s["exemptions"].update(e2e={"reason": "r", "user_approval": " ", "at": "t"}), "is empty"),
        (lambda s: s.update(approval=None), "needs an approval"),
        (lambda s: s["approval"].update(sha=ZERO), "differs from its attempt"),
        (lambda s: s["approval"]["outstanding"][0].update(severity="major"), "approval has a blocker"),
        (lambda s: s["attempts"][0].update(extra=1), "unknown keys"),
        (lambda s: s["requirements"].update(confirmation=None), "not confirmed"),
        (lambda s: s.update(revision=True), "wrong type"),
        (lambda s: s.update(phase="x"), "phase 'x' is unknown"),
        (lambda s: s.update(phase="done"), "needs a recorded pull request"),
        (lambda s: s["findings"][0].update(status="responded"), "needs every blocker closed"),
        (lambda s: s["findings"][0]["history"].pop(), "without a reviewer decision"),
        (lambda s: s["approval"].update(outstanding=[]), "frozen findings differ"),
        (lambda s: s["approval"]["outstanding"][0].update(title="softer"), "frozen findings differ"),
        (lambda s: s["approval"].update(requirements_digest="f" * 64), "other requirements"),
        (lambda s: s["requirements"].update(confirmation={}), "missing keys"),
        (lambda s: s["requirements"]["confirmation"].update(evidence=" "), "no evidence"),
        (lambda s: s["checks"][0].update(command="true"), "differs from the manifest"),
        (lambda s: s.update(phase="in-review"), "cannot hold an approval"),
    ],
)
def test_nested_corruption_is_refused(wf, run, checks, corrupt, message):
    state = _approved_run(wf, run, checks)
    broken = copy.deepcopy(state)
    corrupt(broken)
    with pytest.raises(wf.WorkflowError, match=message):
        wf.validate_state(broken)


@pytest.mark.parametrize(
    "content, message",
    [(b"\xff\xfe", "unreadable run record"), (b"{}", "schema None"), (b"[]", "not an object")],
)
def test_an_unreadable_record_is_refused(wf, run, content, message):
    run.state_path.write_bytes(content)
    with pytest.raises(wf.WorkflowError, match=message):
        run.load()


def test_an_older_schema_stays_readable_but_authorizes_nothing(wf, run, monkeypatch, capsys):
    state = run.load()
    state["schema"] = 1
    run.state_path.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(wf.WorkflowError, match="authorizes nothing"):
        run.load()
    monkeypatch.chdir(_tree(run))
    assert wf.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["schema"] == 1
    assert wf.main(["status"]) == 1


# --- requirements (R2-07) ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "section, message",
    [
        (None, "template placeholders remain"),
        (REQUIREMENTS.replace("- NFR-1", "- Note-1"), "no NFR item"),
        (REQUIREMENTS.replace("(source: ticket; verified by: test_summary)", ""), "FR-1 needs"),
        (REQUIREMENTS.replace("FR-1, unhappy path", "FR-1"), "no AC is marked 'unhappy path'"),
        (REQUIREMENTS.replace("Given no plan, when", "If no plan,"), "AC-2 must read"),
        (REQUIREMENTS.replace("(FR-1):", "(FR-9):"), "AC-1 names FR-9"),
        (REQUIREMENTS.replace("### Non", "- FR-2: also log it (source: A-1; verified by: t)\n\n### Non"), "FR-2"),
    ],
)
def test_confirmation_needs_complete_traceable_requirements(wf, main, section, message):
    wf.cmd_start(main, "docs-only", "user request", None)
    run = wf.Run(main, "docs-only")
    assert run.load()["phase"] == "draft"
    if section is not None:
        _set_requirements(run, section)
    with pytest.raises(wf.WorkflowError, match=message):
        wf.cmd_confirm_requirements(run, "yes")


def test_confirmation_needs_the_users_words_and_happens_once_per_text(wf, main):
    wf.cmd_start(main, "docs-only", "user request", None)
    run = wf.Run(main, "docs-only")
    _set_requirements(run)
    with pytest.raises(wf.WorkflowError, match="quote the user's confirmation"):
        wf.cmd_confirm_requirements(run, " ")
    with pytest.raises(wf.WorkflowError, match="needs requirements-agreed"):
        wf.cmd_worktree(run, "docs")
    state = wf.cmd_confirm_requirements(run, "Mark: ok")
    assert state["requirements"]["version"] == 1 and len(state["requirements"]["digest"]) == 64
    with pytest.raises(wf.WorkflowError, match="already confirmed"):
        wf.cmd_confirm_requirements(run, "Mark: ok")
    with pytest.raises(wf.WorkflowError, match="branch type"):
        wf.cmd_worktree(run, "feature")


def test_changed_requirements_need_reconfirmation_and_new_rounds(wf, run, checks):
    state = _approved_run(wf, run, checks)
    head = state["approval"]["sha"]
    text = run.md_path.read_text(encoding="utf-8")
    run.md_path.write_text(text.replace("- <decision> (source: <source>)", "- reuse the printer (source: a.py)"))
    assert wf.can_publish(run, run.load(), head) == [], "section 2 notes are outside the digest"
    _set_requirements(run, REQUIREMENTS.replace("print a summary of the plan", "print a table"))
    assert any("section 1 changed" in r for r in wf.can_publish(run, run.load(), head))
    with pytest.raises(wf.WorkflowError, match="section 1 changed"):
        wf.cmd_request_review(run, "final")
    state = wf.cmd_confirm_requirements(run, "Mark: the table is right", ticket_version="2026-12-16T09:00:00Z")
    assert state["requirements"]["version"] == 2 and state["approval"] is None and state["phase"] == "implementing"
    assert wf.next_round(state) == "1", "earlier rounds were for other requirements"
    assert any("round 1 has no completed verdict" in r for r in wf.can_publish(run, state, head))
    assert "confirmed version 2" in run.md_path.read_text(encoding="utf-8")


def test_a_work_name_is_reserved_once_with_both_files(wf, run, main):
    before = run.state_path.read_text(encoding="utf-8")
    with pytest.raises(wf.WorkflowError, match="resume --work-name gh-1-summary"):
        wf.cmd_start(run.main, "gh-1-summary", "user request", None)
    assert run.state_path.read_text(encoding="utf-8") == before
    with pytest.raises(wf.WorkflowError, match="invalid work name"):
        wf.Run(run.main, "Bad Name")
    with pytest.raises(wf.WorkflowError, match="main checkout"):
        wf.cmd_start(_tree(run), "other", "user request", None)

    old = main / "code-review" / "old-task.md"
    old.write_text("# Run record: old-task\n\n## 1. Requirements\n\n- FR-1: old\n\n## 2. Notes\n", encoding="utf-8")
    with pytest.raises(wf.WorkflowError, match="--import-record"):
        wf.cmd_start(main, "old-task", "user request", None)
    assert not (main / "code-review" / "old-task.state.json").exists(), "a refused start leaves no state"
    state = wf.cmd_start(main, "old-task", "user request", None, import_record=True)
    assert state["requirements"]["confirmation"] is None and state["events"][0]["imported"] is True
    assert "- FR-1: old" in old.read_text(encoding="utf-8")


# --- tool-call policy: publishing (R2-02) --------------------------------------------------------------------------


def _bash(command, cwd, agent="", session="session-a"):
    payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd), "session_id": session}
    if agent:
        payload["agent_type"] = agent
    return payload


@pytest.mark.parametrize(
    "command",
    [
        "git push -u origin feat/gh-1-summary",
        "git -c x=1 push",
        "gh -R owner/repo pr create --title t",
        "gh --repo=other/repo pr create --head x",
        "gh api repos/owner/repo/pulls -f title=t",
        "gh api -X POST repos/owner/repo/pulls --input b.json",
        "uv run ruff check . && git push",
    ],
)
def test_raw_publishing_is_refused_for_agents_and_inside_runs(wf, run, checks, monkeypatch, capsys, command):
    _approved_run(wf, run, checks)
    for agent in ("implementer", "reviewer", ""):
        code, err = _hook(wf, _bash(command, _tree(run), agent), monkeypatch, capsys)
        assert code == 2 and "scripts/agent_workflow.py" in err, (agent, err)


@pytest.mark.parametrize(
    "command, expected",
    [
        ("git push origin main", 0),
        ("git push origin HEAD:refs/heads/feat/gh-1-summary", 2),
        ("git push origin other:feat/gh-1-summary", 2),
        ("gh pr create --head feat/gh-1-summary --base main", 2),
        ("gh pr create --head owner:feat/gh-1-summary", 2),
        ("gh pr create --head unrelated", 0),
    ],
)
def test_a_normal_session_in_the_main_checkout_cannot_name_a_managed_branch(
    wf, run, monkeypatch, capsys, command, expected
):
    assert _hook(wf, _bash(command, run.main), monkeypatch, capsys)[0] == expected


def test_a_worktree_without_a_record_fails_closed(wf, run, monkeypatch, capsys):
    run.state_path.unlink()
    code, err = _hook(wf, _bash("git push", _tree(run)), monkeypatch, capsys)
    assert code == 2 and "has no run record" in err


def test_a_corrupt_record_blocks_instead_of_crashing(wf, run, monkeypatch, capsys):
    run.state_path.write_bytes(b"\xff\xfe")
    code, err = _hook(wf, _bash("git push", _tree(run)), monkeypatch, capsys)
    assert code == 2 and "unreadable run record" in err


@pytest.mark.parametrize("stdin", ["not json", "[1]", '{"tool_name": "Bash", "tool_input": "x"}'])
def test_unreadable_hook_input_blocks(wf, monkeypatch, capsys, stdin):
    assert _hook(wf, stdin, monkeypatch, capsys)[0] == 2


@pytest.mark.parametrize(
    "tool, agent, expected",
    [
        ("mcp__github__create_pull_request", "implementer", 2),
        ("mcp__github__push_files", "reviewer", 2),
        ("mcp__github__create_pull_request", "", 0),
        ("mcp__atlassian__getJiraIssue", "reviewer", 0),
        ("mcp__atlassian__get_issue", "reviewer", 0),
        ("mcp__atlassian__searchJiraIssuesUsingJql", "reviewer", 0),
        ("mcp__atlassian__add_comment", "reviewer", 2),
        ("mcp__atlassian__addCommentToJiraIssue", "reviewer", 2),
        ("mcp__atlassian__transitionJiraIssue", "reviewer", 2),
        ("mcp__github__get_pull_request", "reviewer", 0),
        ("mcp__github__list_issue_comments", "reviewer", 0),
        ("mcp__github__get_pull_request_comments", "reviewer", 0),
        ("mcp__github__resolve_review_thread", "reviewer", 2),
        ("mcp__github__dismiss_pull_request_review", "reviewer", 2),
        ("mcp__github__mark_pull_request_ready_for_review", "reviewer", 2),
        ("mcp__github__getter_that_writes", "reviewer", 2),
        ("mcp__github__resolve_review_thread", "implementer", 0),
    ],
)
def test_connector_policy(wf, main, monkeypatch, capsys, tool, agent, expected):
    payload = {"tool_name": tool, "tool_input": {}, "cwd": str(main), "agent_type": agent}
    assert _hook(wf, payload, monkeypatch, capsys)[0] == expected


def test_connector_publishing_is_refused_in_a_run_or_for_a_managed_branch(wf, run, monkeypatch, capsys):
    payload = {"tool_name": "mcp__github__create_pull_request", "tool_input": {}, "cwd": str(_tree(run))}
    assert _hook(wf, payload, monkeypatch, capsys)[0] == 2
    payload = {"tool_name": "mcp__github__create_pull_request", "tool_input": {"head": BRANCH}, "cwd": str(run.main)}
    assert _hook(wf, payload, monkeypatch, capsys)[0] == 2


# --- tool-call policy: roles (R2-04) -------------------------------------------------------------------------------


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
        ("python3 scripts/agent_workflow.py add-finding --attempt x", 0),
        ("python3 scripts/agent_workflow.py checks --role reviewer --attempt x", 0),
        ("python3 scripts/agent_workflow.py checks --role implementer", 2),
        ("python3 scripts/agent_workflow.py checks --role=implementer", 2),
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
        ("python3 scripts/agent_workflow.py push", 2),
        ("python3 scripts/agent_workflow.py respond --id R1-01", 2),
    ],
)
def test_reviewer_shell_policy(wf, main, monkeypatch, capsys, command, expected):
    assert _hook(wf, _bash(command, main, "reviewer"), monkeypatch, capsys)[0] == expected


@pytest.mark.parametrize(
    "arguments", ["verdict", "add-finding", "verify-finding", "begin-review", "checks --role reviewer --attempt x"]
)
def test_the_implementer_cannot_record_review_results(wf, main, monkeypatch, capsys, arguments):
    command = f"python3 scripts/agent_workflow.py {arguments} --attempt x"
    assert _hook(wf, _bash(command, main, "implementer"), monkeypatch, capsys)[0] == 2


# --- tool-call policy: sessions and edits (R2-08) ------------------------------------------------------------------


def test_each_implementer_session_edits_only_its_own_run(wf, run, main, monkeypatch, capsys):
    other = _make_run(wf, main, "gh-2-other")

    def edit(path, session, agent="implementer", cwd=None):
        payload = {
            "tool_name": "Edit",
            "tool_input": {"file_path": str(path)},
            "cwd": str(cwd or main),
            "agent_type": agent,
            "session_id": session,
        }
        return _hook(wf, payload, monkeypatch, capsys)

    code, err = edit(_tree(run) / "a.py", "session-a")
    assert code == 2 and "works on no run" in err
    resume = "python3 scripts/agent_workflow.py resume --work-name gh-1-summary"
    assert _hook(wf, _bash(resume, main, "implementer", "session-a"), monkeypatch, capsys)[0] == 0
    resume_other = "python3 scripts/agent_workflow.py resume --work-name gh-2-other"
    assert _hook(wf, _bash(resume_other, main, "implementer", "session-b"), monkeypatch, capsys)[0] == 0

    assert edit(_tree(run) / "a.py", "session-a")[0] == 0
    assert edit(run.md_path, "session-a")[0] == 0
    assert edit(Path("/tmp/scratch.txt"), "session-a")[0] == 0, "scratch files outside the repository are fine"
    code, err = edit(_tree(other) / "a.py", "session-a")
    assert code == 2 and "works on run gh-1-summary" in err
    assert edit(other.md_path, "session-a")[0] == 2
    assert edit(main / "README.md", "session-a")[0] == 2
    assert edit(_tree(other) / "a.py", "session-b")[0] == 0
    assert edit(_tree(run) / "a.py", "session-b", cwd=_tree(run))[0] == 2, "the launch directory does not matter"

    (_tree(run) / "link").symlink_to(_tree(other))
    assert edit(_tree(run) / "link" / "a.py", "session-a")[0] == 2, "a path that resolves outside is refused"

    for path, agent in [(run.state_path, "implementer"), (run.state_path, ""), (run.md_path, "reviewer")]:
        assert edit(path, "session-a", agent)[0] == 2
    assert edit(main / "README.md", "session-x", agent="")[0] == 0, "a normal session is not restricted"
    patch = {"command": f"*** Begin Patch\n*** Update File: {run.state_path}\n*** End Patch"}
    payload = {"tool_name": "apply_patch", "tool_input": patch, "cwd": str(_tree(run))}
    assert _hook(wf, payload, monkeypatch, capsys)[0] == 2, "Codex apply_patch is checked too"


def test_start_and_resume_bind_the_session(wf, main, monkeypatch, capsys):
    start = "python3 scripts/agent_workflow.py start --work-name new-task --requirements 'user request'"
    assert _hook(wf, _bash(start, main, "implementer", "s1"), monkeypatch, capsys)[0] == 0
    assert wf.bound_run(main, "s1") == "new-task"
    code, err = _hook(
        wf, _bash("python3 scripts/agent_workflow.py resume --work-name gone", main, "implementer"), monkeypatch, capsys
    )
    assert code == 2 and "no run gone" in err
    code, err = _hook(wf, _bash(start, main, "implementer", ""), monkeypatch, capsys)
    assert code == 2 and "no session id" in err
    assert _hook(wf, _bash("python3 scripts/agent_workflow.py start", main, "implementer"), monkeypatch, capsys)[0] == 2


# --- git pre-push through the installed hook (R2-01, R2-02) ---------------------------------------------------------


def _approve(wf, run, checks):
    _approved_run(wf, run, checks)
    return run.load()["approval"]["sha"]


def _push(cwd, *refspecs, remote="origin"):
    return _git(cwd, "push", remote, *refspecs, check=False)


@pytest.fixture
def two_runs(wf, plain_main, checks):
    """Two runs in a main checkout whose records name the real local origin. Only the first is approved."""
    approved = _make_run(wf, plain_main, "gh-1-summary")
    _approve(wf, approved, checks)
    pending_run = _make_run(wf, plain_main, "gh-2-other", "fix")
    return approved, pending_run


def test_the_installed_hook_checks_every_ref_in_one_push(wf, two_runs):
    approved, unapproved = two_runs
    main = approved.main
    assert wf.hook_installed(main)
    _git(main, "branch", "unrelated", "main")
    a, b = "feat/gh-1-summary", "fix/gh-2-other"
    cases = [
        ((b,), 1),
        ((b, "unrelated"), 1),
        (("unrelated", b), 1),
        ((a, b), 1),
        ((b, a), 1),
        (("unrelated",), 0),
        ((a,), 0),
        ((a, "unrelated"), 0),
    ]
    for refspecs, expected in cases:
        result = _push(main, *refspecs)
        assert (result.returncode != 0) == bool(expected), (refspecs, result.stderr)
        if expected:
            assert "pre-push blocked" in result.stderr and "gh-2-other" in result.stderr
    remote = _git(main, "ls-remote", "origin").stdout
    assert "refs/heads/fix/gh-2-other" not in remote and "refs/heads/feat/gh-1-summary" in remote
    assert _push(main, f":{a}").returncode == 0, "a deletion publishes no commit"


def test_the_installed_hook_checks_the_destination(wf, two_runs, tmp_path):
    approved, _ = two_runs
    main = approved.main
    result = _push(main, "feat/gh-1-summary:refs/heads/release")
    assert result.returncode != 0 and "publishes only to its own branch" in result.stderr
    _git(main, "branch", "other-name", "feat/gh-1-summary")
    result = _push(main, "other-name:feat/gh-1-summary")
    assert result.returncode != 0 and "push feat/gh-1-summary (or its approved commit)" in result.stderr
    fork = tmp_path / "fork.git"
    _git(tmp_path, "init", "-q", "--bare", str(fork))
    _git(main, "remote", "add", "fork", str(fork))
    result = _push(main, "feat/gh-1-summary", remote="fork")
    assert result.returncode != 0 and "belongs to" in result.stderr


def test_install_hooks_keeps_and_chains_an_existing_hook(wf, plain_main):
    hooks = plain_main / ".git" / "hooks"
    previous = hooks / "pre-push"
    previous.write_text('#!/bin/sh\ncat > "$(dirname "$0")/seen"\nexit ${PREVIOUS_EXIT:-0}\n', encoding="utf-8")
    previous.chmod(0o755)
    wf.install_hooks(plain_main)
    wf.install_hooks(plain_main)  # idempotent
    assert (hooks / "pre-push.local").read_text(encoding="utf-8").startswith("#!/bin/sh\ncat")
    _git(plain_main, "branch", "b1", "main")
    _git(plain_main, "branch", "b2", "main")
    assert _push(plain_main, "b1", "b2").returncode == 0
    seen = (hooks / "seen").read_text(encoding="utf-8").splitlines()
    assert [line.split()[0] for line in seen] == ["refs/heads/b1", "refs/heads/b2"], "the old hook gets every line"
    _git(plain_main, "branch", "b3", "main")
    env = dict(os.environ, PREVIOUS_EXIT="3")
    result = subprocess.run(["git", "-C", str(plain_main), "push", "origin", "b3"], capture_output=True, env=env)
    assert result.returncode != 0, "a refusal of the old hook stops the push"
    previous.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    hooks.joinpath("pre-push").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    with pytest.raises(wf.WorkflowError, match="both exist"):
        wf.install_hooks(plain_main)


def test_pre_push_fails_closed(wf, run, capsys):
    assert wf.cmd_pre_push(run.main, "/x", "only three fields\n") == 1
    assert "policy failed" in capsys.readouterr().err
    run.state_path.write_text("{", encoding="utf-8")
    tip = _head(_tree(run))
    assert wf.cmd_pre_push(run.main, "/x", f"refs/heads/{BRANCH} {tip} refs/heads/{BRANCH} {ZERO}\n") == 1
    assert "has no valid record" in capsys.readouterr().err
    base = wf.git(run.main, "rev-parse", "HEAD")
    assert wf.cmd_pre_push(run.main, "/x", f"refs/heads/x {base} refs/heads/x {ZERO}\n") == 0, "other branches"
    assert wf.cmd_pre_push(run.main, "/x", f"refs/heads/x {'1' * 40} refs/heads/x {ZERO}\n") == 1, "unknown commit"
    assert "bad object" in capsys.readouterr().err


def test_wf_push_publishes_only_the_approved_commit(wf, plain_main, checks, monkeypatch, capsys):
    run = _make_run(wf, plain_main)
    with pytest.raises(wf.WorkflowError, match="push is blocked"):
        wf.cmd_push(run)
    sha = _approve(wf, run, checks)
    (plain_main / ".git" / "hooks" / "pre-push").unlink()
    with pytest.raises(wf.WorkflowError, match="not installed"):
        wf.cmd_push(run)
    monkeypatch.chdir(plain_main)
    assert wf.main(["install-hooks"]) == 0
    monkeypatch.chdir(_tree(run))
    assert wf.main(["push"]) == 0 and f"pushed {sha[:12]}" in capsys.readouterr().out
    assert sha in _git(plain_main, "ls-remote", "origin", BRANCH).stdout


# --- entry points and status ---------------------------------------------------------------------------------------


def test_the_hook_entry_point_blocks_through_a_real_subprocess(run):
    def call(payload):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "hook"], input=json.dumps(payload), capture_output=True, text=True
        )

    blocked = call(_bash("git push", _tree(run), "implementer"))
    assert blocked.returncode == 2 and "Blocked by scripts/agent_workflow.py" in blocked.stderr
    assert call(_bash("git status", _tree(run), "reviewer")).returncode == 0


def test_status_is_short_and_names_the_next_action(wf, run, checks, monkeypatch, capsys):
    monkeypatch.chdir(_tree(run))
    assert wf.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "phase implementing" in out and "Next: commit, run `checks --role implementer`" in out
    wf.cmd_checks(run, "implementer", runner=checks)
    attempt = _start_attempt(wf, run)
    wf.main(["status"])
    out = capsys.readouterr().out
    assert f"Attempt: {attempt['id']} round 1" in out and "claimed" in out and "wait for the verdict" in out
    wf.cmd_checks(run, "reviewer", attempt["id"], runner=checks)
    wf.cmd_add_finding(run, attempt["id"], "major", "c", "l", "t", "d")
    wf.cmd_verdict(run, attempt["id"], "complete", "s")
    wf.main(["status"])
    out = capsys.readouterr().out
    assert "Unresolved: R1-01 (major, open)" in out and "respond" in out and "1 changes-requested" in out
    assert wf.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["work_name"] == "gh-1-summary"


def test_cli_reports_refusals(wf, run, monkeypatch, capsys):
    monkeypatch.chdir(_tree(run))
    assert wf.main(["can-publish"]) == 1
    assert "refused:" in capsys.readouterr().err
    assert wf.main(["request-review", "--round", "1"]) == 1
    assert "no result" in capsys.readouterr().err
    assert wf.main(["checks", "--role", "reviewer"]) == 1
    assert "need --attempt" in capsys.readouterr().err


# --- round 3 regressions -------------------------------------------------------------------------------------------


def _remote_has(main, branch):
    return bool(_git(main, "ls-remote", "origin", f"refs/heads/{branch}").stdout.strip())


def test_a_missing_record_does_not_unmanage_a_run_branch(wf, plain_main):
    run = _make_run(wf, plain_main)
    _git(plain_main, "branch", "unrelated", "main")
    hidden = run.state_path.with_name("hidden.json")
    run.state_path.rename(hidden)
    for cwd in (plain_main, _tree(run)):
        result = _push(cwd, BRANCH)
        assert result.returncode != 0 and "has no valid record" in result.stderr, result.stderr
        assert _push(cwd, "unrelated", BRANCH).returncode != 0, "a mixed push is refused too"
    (plain_main / "code-review" / ".branches").rename(plain_main / "code-review" / "moved")
    run.md_path.rename(run.md_path.with_name("moved.md"))
    result = _push(plain_main, BRANCH)
    assert result.returncode != 0, "the registered worktree still marks the branch"
    assert not _remote_has(plain_main, BRANCH)


def _shared_hooks(wf, main, tmp_path, rest):
    shared = tmp_path / "shared-hooks"
    shared.mkdir(exist_ok=True)
    hook = shared / "pre-push"
    hook.write_text("#!/bin/sh\n" + wf.SHARED_HOOK_SNIPPET + rest, encoding="utf-8")
    hook.chmod(0o750)
    _git(main, "config", "core.hooksPath", str(shared))
    return hook


def test_a_shared_hooks_folder_is_left_unchanged_and_the_suggested_block_works(
    wf, plain_main, tmp_path, monkeypatch, capsys
):
    hook = _shared_hooks(wf, plain_main, tmp_path, "cat > /dev/null\nexit 0\n")
    hook.write_text("#!/bin/sh\ncat > /dev/null\nexit 0\n", encoding="utf-8")
    monkeypatch.chdir(plain_main)
    before = (hook.read_bytes(), hook.stat().st_mode)
    assert wf.main(["install-hooks"]) == 1, "without the block"
    error = capsys.readouterr().err
    assert "left unchanged" in error and wf.SHARED_HOOK_SNIPPET.splitlines()[1] in error
    assert (hook.read_bytes(), hook.stat().st_mode) == before and [p.name for p in hook.parent.iterdir()] == [
        "pre-push"
    ]
    hook.write_text("#!/bin/sh\n" + wf.SHARED_HOOK_SNIPPET + "cat > /dev/null\nexit 0\n", encoding="utf-8")
    before = (hook.read_bytes(), hook.stat().st_mode)
    for _ in range(2):  # a second run verifies again
        assert wf.main(["install-hooks"]) == 0, "with the block"
        assert f"verified {hook} (left unchanged)" in capsys.readouterr().out
    assert (hook.read_bytes(), hook.stat().st_mode) == before
    assert wf.install_hooks(plain_main) == (hook, False)
    assert wf.hook_installed(plain_main), "the probe passes through the suggested block"
    run = _make_run(wf, plain_main)
    _git(plain_main, "branch", "unrelated", "main")
    for refspecs in ((BRANCH,), ("unrelated", BRANCH), (BRANCH, "unrelated")):
        result = _push(plain_main, *refspecs)
        assert result.returncode != 0 and "pre-push blocked" in result.stderr, refspecs
    assert not _remote_has(plain_main, BRANCH) and not _remote_has(plain_main, "unrelated")
    assert _push(plain_main, "unrelated").returncode == 0, "the rest of the hook gets the lines and passes"

    hook.write_text("#!/bin/sh\n" + wf.SHARED_HOOK_SNIPPET + "cat > /dev/null\nexit 3\n", encoding="utf-8")
    _git(plain_main, "branch", "other", "main")
    assert _push(plain_main, "other").returncode != 0, "a refusal of the rest of the hook still stops the push"

    neighbour = tmp_path / "neighbour"
    _git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), str(neighbour))
    _git(neighbour, "config", "core.hooksPath", str(hook.parent))
    hook.write_text("#!/bin/sh\n" + wf.SHARED_HOOK_SNIPPET + "cat > /dev/null\nexit 0\n", encoding="utf-8")
    _git(neighbour, "checkout", "-q", "-b", "n1")
    assert _push(neighbour, "n1").returncode == 0, "a repository without the check is not affected"
    assert run.load()["phase"] == "implementing"


def test_a_hook_that_ignores_a_refusal_is_not_installed(wf, plain_main, tmp_path):
    line = f'python3 {SCRIPT} pre-push "$1" "$2"\nexit 0\n'
    _shared_hooks(wf, plain_main, tmp_path, "")
    (tmp_path / "shared-hooks" / "pre-push").write_text("#!/bin/sh\n" + line, encoding="utf-8")
    assert not wf.hook_installed(plain_main), "a text match alone is not enough"
    with pytest.raises(wf.WorkflowError, match="does not refuse a push"):
        wf.install_hooks(plain_main)
    run = _make_run(wf, plain_main)
    with pytest.raises(wf.WorkflowError, match="not installed|push is blocked"):
        wf.cmd_push(run)


def test_a_relative_hooks_path_is_probed_in_the_run_worktree(wf, plain_main, checks, monkeypatch, capsys):
    _git(plain_main, "config", "core.hooksPath", ".githooks")
    with (plain_main / ".git" / "info" / "exclude").open("a", encoding="utf-8") as exclude:
        exclude.write(".githooks/\n")  # a tracked folder in real use; untracked here so the tree stays clean
    hooks = plain_main / ".githooks"
    hooks.mkdir()
    hook = hooks / "pre-push"
    hook.write_text("#!/bin/sh\n" + wf.SHARED_HOOK_SNIPPET + "exit 0\n", encoding="utf-8")
    hook.chmod(0o750)
    wf.cmd_start(plain_main, "gh-1-summary", "https://github.com/owner/repo/issues/1", "2026-12-01T10:00:00Z")
    run = wf.Run(plain_main, "gh-1-summary")
    _set_requirements(run)
    wf.cmd_confirm_requirements(run, "Mark: yes, go (2026-12-16 10:00)")
    monkeypatch.chdir(plain_main)
    assert wf.main(["worktree", "--work-name", run.work_name, "--type", "feat"]) == 0
    out = capsys.readouterr().out
    tree = _tree(run)
    assert f"WARNING: a push from {tree} is not guarded" in out, out
    assert wf.hook_installed(plain_main) and not wf.hook_installed(tree)
    _commit(tree, "gh-1-summary.py")
    assert _push(plain_main, BRANCH).returncode != 0, "main runs its own hook"
    monkeypatch.chdir(tree)
    assert wf.main(["install-hooks"]) == 1 and "left unchanged" in capsys.readouterr().err
    _approve(wf, run, checks)
    with pytest.raises(wf.WorkflowError, match=f"a push from {tree} runs is not installed"):
        wf.cmd_push(run)
    assert not _remote_has(plain_main, BRANCH)

    (tree / ".githooks").mkdir()
    shutil.copy(hook, tree / ".githooks" / "pre-push")
    assert wf.hook_installed(tree)
    assert wf.main(["install-hooks"]) == 0 and "verified" in capsys.readouterr().out
    assert _push(tree, f"HEAD~1:refs/heads/{BRANCH}").returncode != 0, "the worktree's hook refuses too"
    assert not _remote_has(plain_main, BRANCH)
    sha = wf.cmd_push(run)
    assert sha in _git(plain_main, "ls-remote", "origin", BRANCH).stdout


def test_an_existing_branch_is_never_claimed_by_a_run(wf, plain_main, checks):
    _git(plain_main, "branch", "feat/gh-1-summary", "main")
    other = _scratch(plain_main, plain_main.parent, "feat/gh-1-summary-tmp", "main")
    _git(other, "checkout", "-q", "feat/gh-1-summary")
    _commit(other, "theirs.py")
    wf.cmd_start(plain_main, "gh-1-summary", "https://github.com/owner/repo/issues/1", "2026-12-01T10:00:00Z")
    run = wf.Run(plain_main, "gh-1-summary")
    _set_requirements(run)
    wf.cmd_confirm_requirements(run, "Mark: yes, go (2026-12-16 10:00)")
    with pytest.raises(wf.WorkflowError, match="exists already"):
        wf.cmd_worktree(run, "feat")
    assert "feat/gh-1-summary" not in wf.managed_branches(plain_main)
    assert run.load()["branch"] is None and run.load()["phase"] == "requirements-agreed"
    assert _push(other, "feat/gh-1-summary").returncode == 0, "the existing branch stays independent"
    wf.cmd_worktree(run, "fix")
    assert set(wf.managed_branches(plain_main)) == {"fix/gh-1-summary"}
    _commit(_tree(run), "gh-1-summary.py")
    assert _push(plain_main, "fix/gh-1-summary").returncode != 0, "the new branch is protected"
    _commit(other, "theirs-2.py")
    assert _push(other, "feat/gh-1-summary").returncode == 0, "the old branch is still independent"


def test_a_failed_worktree_creation_leaves_no_reservation(wf, plain_main, monkeypatch):
    wf.cmd_start(plain_main, "gh-1-summary", "https://github.com/owner/repo/issues/1", "2026-12-01T10:00:00Z")
    run = wf.Run(plain_main, "gh-1-summary")
    _set_requirements(run)
    wf.cmd_confirm_requirements(run, "Mark: yes, go (2026-12-16 10:00)")
    real = wf.git

    def failing(cwd, *args):
        if args[:2] == ("worktree", "add"):
            if failing.create:
                real(cwd, "branch", args[3], "main")  # Git created the branch, then failed
            raise wf.WorkflowError("worktree add failed")
        return real(cwd, *args)

    failing.create = False
    monkeypatch.setattr(wf, "git", failing)
    with pytest.raises(wf.WorkflowError, match="worktree add failed"):
        wf.cmd_worktree(run, "feat")
    assert wf.managed_branches(plain_main) == {}
    failing.create = True
    with pytest.raises(wf.WorkflowError, match="worktree add failed"):
        wf.cmd_worktree(run, "feat")
    assert wf.managed_branches(plain_main) == {"feat/gh-1-summary": {"gh-1-summary"}}, "a created branch stays guarded"


def test_the_shared_block_leaves_no_temporary_file(wf, plain_main, tmp_path, monkeypatch):
    temp = tmp_path / "tmpdir"
    temp.mkdir()
    monkeypatch.setenv("TMPDIR", str(temp))
    hook = _shared_hooks(wf, plain_main, tmp_path, 'cat > /dev/null\ntrap "echo rest-trap >&2" EXIT\nexit 0\n')
    wf.install_hooks(plain_main)
    assert list(temp.iterdir()) == [], "after a probe"
    run = _make_run(wf, plain_main)
    _git(plain_main, "branch", "unrelated", "main")
    result = _push(plain_main, BRANCH)
    assert result.returncode != 0 and list(temp.iterdir()) == [], "after a refused push"
    result = _push(plain_main, "unrelated")
    assert result.returncode == 0 and "rest-trap" in result.stderr, "the rest of the hook keeps its trap"
    assert list(temp.iterdir()) == [], "after an accepted push"
    hook.write_text("#!/bin/sh\n" + wf.SHARED_HOOK_SNIPPET + "cat > /dev/null\nexit 4\n", encoding="utf-8")
    _git(plain_main, "branch", "other", "main")
    assert _push(plain_main, "other").returncode != 0 and list(temp.iterdir()) == []
    assert run.load()["phase"] == "implementing"


def test_head_or_a_literal_sha_cannot_publish_an_unreviewed_tip(wf, plain_main, checks):
    run = _make_run(wf, plain_main)
    sha = _head(_tree(run))
    _git(plain_main, "branch", "unrelated", "main")
    result = _push(_tree(run), "HEAD:refs/heads/review-copy")
    assert result.returncode != 0 and "publishes only to its own branch" in result.stderr
    result = _push(plain_main, f"{sha}:refs/heads/copy-2")
    assert result.returncode != 0 and "commits from run gh-1-summary that are outside trusted history" in result.stderr
    assert _push(plain_main, "unrelated", f"{sha}:refs/heads/copy-3").returncode != 0
    assert _push(_tree(run), f"HEAD:refs/heads/{BRANCH}").returncode != 0, "not approved yet"
    for ref in ("review-copy", "copy-2", "copy-3", "unrelated", BRANCH):
        assert not _remote_has(plain_main, ref), ref
    approved = _approve(wf, run, checks)
    assert _push(_tree(run), "HEAD:refs/heads/review-copy").returncode != 0, "approval covers only its own branch"
    assert _push(plain_main, f"{approved}:refs/heads/{BRANCH}").returncode == 0
    assert _push(plain_main, "unrelated").returncode == 0


def _scratch(main, tmp_path, branch, start):
    """An ordinary worktree outside .worktrees/ on a new branch, as a person or another tool would make it."""
    path = tmp_path / f"scratch-{branch.replace('/', '-')}"
    _git(main, "worktree", "add", "-q", "-b", branch, str(path), start)
    return path


def _remote_refs(main):
    return _git(main, "ls-remote", "origin").stdout


def test_no_history_shape_carries_unreviewed_run_commits_out(wf, two_runs, tmp_path):
    approved, unapproved = two_runs
    main = approved.main
    b = "fix/gh-2-other"
    independent = _scratch(main, tmp_path, "independent", "main")
    _commit(independent, "independent.py")
    exact = _scratch(main, tmp_path, "exact", b)
    child = _scratch(main, tmp_path, "child", b)
    _commit(child, "child.py")
    merged = _scratch(main, tmp_path, "merged", "main")
    _commit(merged, "merged.py")
    _git(merged, "merge", "-q", "--no-ff", "-m", "merge the run", b)
    base_merge = _scratch(main, tmp_path, "on-approved", "feat/gh-1-summary")
    _git(base_merge, "merge", "-q", "--no-ff", "-m", "merge the run", b)
    unreviewed = _head(_tree(unapproved))
    before = _remote_refs(main)
    for name, path in (("exact", exact), ("child", child), ("merged", merged), ("on-approved", base_merge)):
        assert _git(main, "merge-base", "--is-ancestor", unreviewed, name, check=False).returncode == 0
        for refspecs in ((name,), (name, "independent"), ("independent", name), (f"HEAD:refs/heads/{name}",)):
            result = _push(path, *refspecs)
            assert result.returncode != 0, (name, refspecs)
            assert "commits from run gh-2-other that are outside trusted history" in result.stderr, result.stderr
        literal = _head(path)
        assert _push(main, f"{literal}:refs/heads/elsewhere").returncode != 0, name
    assert _remote_refs(main) == before, "a refused push changes no remote ref"
    assert _push(independent, "independent").returncode == 0, "history without run commits passes"
    assert _push(independent, "independent").returncode == 0, "an unchanged remote ref passes too"
    assert _remote_has(main, "independent") and not _remote_has(main, "child")


def test_an_approved_run_publishes_while_a_run_that_merged_it_is_unapproved(wf, two_runs, tmp_path):
    approved, unapproved = two_runs
    main = approved.main
    a, b = "feat/gh-1-summary", "fix/gh-2-other"
    _git(_tree(unapproved), "merge", "-q", "--no-ff", "-m", "use the summary", a)
    sha = approved.load()["approval"]["sha"]
    assert wf.can_publish(approved, approved.load(), sha) == []
    assert (
        wf.push_problems(main, str(main.parent / "origin.git"), [(f"refs/heads/{a}", sha, f"refs/heads/{a}", ZERO)])
        == []
    )
    for refspecs in ((b,), (a, b), (b, a), (f"{sha}:refs/heads/elsewhere",)):
        assert _push(main, *refspecs).returncode != 0, refspecs
    assert wf.cmd_push(approved) == sha
    assert sha in _git(main, "ls-remote", "origin", a).stdout and not _remote_has(main, b)
    assert not _remote_has(main, "elsewhere")
    followup = _scratch(main, tmp_path, "followup", b)
    result = _push(followup, "followup")
    assert result.returncode != 0 and "run gh-2-other" in result.stderr, "B's merge commit is still unreviewed"


def test_an_amend_or_rebase_does_not_release_a_reviewed_revision(wf, plain_main, checks, tmp_path):
    run = _make_run(wf, plain_main)
    wf.cmd_checks(run, "implementer", runner=checks)
    _review(wf, run, checks, "1", findings=["major"])
    reviewed = _head(_tree(run))
    independent = _scratch(plain_main, tmp_path, "independent", "main")
    _commit(independent, "independent.py")
    dependent = _scratch(plain_main, tmp_path, "dependent", reviewed)
    _commit(dependent, "unrelated.py")
    before = _remote_refs(plain_main)

    def refused():
        for refspecs in (("dependent",), ("dependent", "independent"), ("independent", "dependent")):
            result = _push(dependent, *refspecs)
            assert result.returncode != 0 and "run gh-1-summary" in result.stderr, (refspecs, result.stderr)
        assert _remote_refs(plain_main) == before, "no remote ref changes"

    refused()
    tree = _tree(run)
    (tree / "gh-1-summary.py").write_text("changed\n", encoding="utf-8")
    _git(tree, "commit", "-q", "-a", "--amend", "-m", "amended")
    assert _git(tree, "merge-base", "--is-ancestor", reviewed, "HEAD", check=False).returncode != 0
    refused()
    _git(tree, "reset", "-q", "--hard", run.load()["base_sha"])  # a rebase that drops the reviewed commit
    _commit(tree, "rewritten.py")
    refused()
    assert [f["status"] for f in run.load()["findings"]] == ["open"]
    assert _push(independent, "independent").returncode == 0


def test_only_a_current_approval_releases_dependent_history(wf, plain_main, checks, tmp_path):
    run = _make_run(wf, plain_main)
    old = _approve(wf, run, checks)
    child = _scratch(plain_main, tmp_path, "child", old)
    _commit(child, "child.py")
    main = plain_main

    def child_push():
        return _push(child, "child")

    # A failed implementer rerun on the approved commit takes the release away; a passing rerun restores it.
    checks.failing = {"test"}
    wf.cmd_checks(run, "implementer", runner=checks, force=True)
    assert wf.can_publish(run, run.load(), old) and _push(main, BRANCH).returncode != 0
    before = _remote_refs(main)
    result = child_push()
    assert result.returncode != 0 and "run gh-1-summary" in result.stderr and _remote_refs(main) == before
    checks.failing = set()
    wf.cmd_checks(run, "implementer", runner=checks, force=True)
    assert wf.can_publish(run, run.load(), old) == []

    # Changed and confirmed requirements remove the approval; a fresh valid approval restores the release.
    _set_requirements(run, REQUIREMENTS.replace("print a summary of the plan", "print a table"))
    wf.cmd_confirm_requirements(run, "Mark: the table is right", ticket_version="2026-12-16T09:00:00Z")
    assert run.load()["approval"] is None
    result = child_push()
    assert result.returncode != 0 and "run gh-1-summary" in result.stderr and _remote_refs(main) == before
    new = _commit(_tree(run), "table.py")
    wf.cmd_checks(run, "implementer", runner=checks)
    _review(wf, run, checks, "1")
    _review(wf, run, checks, "2")
    _review(wf, run, checks, "final", verify=[("R2-01", "reopened")])
    assert run.load()["approval"]["sha"] == new
    assert new != old and _git(main, "merge-base", "--is-ancestor", old, new, check=False).returncode == 0
    assert child_push().returncode == 0, "the old commit is an ancestor of the current approval"
    assert not _remote_has(main, BRANCH)


def test_an_approved_commit_on_main_is_trusted_history(wf, plain_main, checks):
    run = _make_run(wf, plain_main)
    sha = _approve(wf, run, checks)
    _git(plain_main, "branch", "release-weekly", sha)
    _git(plain_main, "tag", "weekly", sha)
    assert _push(plain_main, "release-weekly").returncode != 0, "an approved commit goes only to its own branch"
    assert _push(plain_main, "refs/tags/weekly").returncode != 0
    assert wf.cmd_push(run) == sha
    _git(plain_main, "push", "-q", "--no-verify", "origin", f"{sha}:refs/heads/main")  # the PR is merged
    _git(plain_main, "fetch", "-q", "origin")
    assert _push(plain_main, "release-weekly").returncode == 0
    assert _push(plain_main, "refs/tags/weekly").returncode == 0
    assert _push(plain_main, f"{sha}:refs/heads/elsewhere").returncode == 0
    result = _push(plain_main, f"{sha}:refs/heads/fix/gh-1-summary")
    assert result.returncode == 0, "fix/gh-1-summary is no run branch"
    assert wf.push_problems(
        plain_main, str(plain_main.parent / "origin.git"), [(f"refs/heads/{BRANCH}", sha, "refs/heads/x", ZERO)]
    ), "a run branch still goes only to its own branch"


def _count_subprocesses(wf, monkeypatch):
    calls = []
    real = subprocess.run

    def counting(args, *rest, **kwargs):
        calls.append(args[3] if args[:3] == ["git", "-C", args[2]] else args[0])
        return real(args, *rest, **kwargs)

    monkeypatch.setattr(wf.subprocess, "run", counting)
    return calls


def test_the_pre_push_check_does_not_grow_with_absent_entries_or_records(wf, plain_main, checks, monkeypatch):
    main = plain_main
    isolation = (os.environ["GIT_CONFIG_GLOBAL"], os.environ["GIT_CONFIG_NOSYSTEM"])
    original_run = wf.subprocess.run  # saved before any patch: `subprocess` and `wf.subprocess` are one module
    names = [f"gh-{number}-run" for number in range(1, 4)]
    _approve(wf, _make_run(wf, main, names[0]), checks)
    update = [("refs/heads/x", _head(main), "refs/heads/x", ZERO)]

    def count(calls, updates=update):
        calls.clear()
        assert wf.push_problems(main, "", updates) == []
        return len(calls)

    with monkeypatch.context() as probe:  # counts only here; the fixture's git isolation stays in force
        one = count(_count_subprocesses(wf, probe))
        assert wf.subprocess.run is not original_run, "the counter is active inside the scope"
    assert wf.subprocess.run is original_run
    for name in names[1:]:
        _approve(wf, _make_run(wf, main, name), checks)
    assert (os.environ["GIT_CONFIG_GLOBAL"], os.environ["GIT_CONFIG_NOSYSTEM"]) == isolation
    branches = main / "code-review" / ".branches"
    with monkeypatch.context() as probe:
        calls = _count_subprocesses(wf, probe)
        assert count(calls) == one, "completed records with distinct approved commits add no git processes"
        for number in range(50):
            branch = f"feat/gone-{number}"
            (branches / branch.replace("/", "--")).write_text(
                json.dumps({"branch": branch, "work_name": f"gone-{number}"}) + "\n", encoding="utf-8"
            )
        assert count(calls) == one, "absent branches add no git processes"
        assert count(calls, [("refs/heads/x", ZERO, "refs/heads/x", ZERO)]) == 0, "a deletion-only push reads nothing"
    assert wf.subprocess.run is original_run
    assert (os.environ["GIT_CONFIG_GLOBAL"], os.environ["GIT_CONFIG_NOSYSTEM"]) == isolation


def test_no_test_undoes_the_fixture_git_isolation():
    source = Path(__file__).read_text(encoding="utf-8")
    assert "monkeypatch." + "undo()" not in source, "use `with monkeypatch.context()`: undo also drops isolated_git"


def test_a_squash_merged_run_gives_a_recovery_step_to_a_dependent_branch(wf, main, checks, tmp_path):
    run = _make_run(wf, main)
    sha = _approve(wf, run, checks)
    _git(main, "push", "-q", "--no-verify", "origin", f"{sha}:refs/heads/{BRANCH}")  # what `wf push` does
    _git(main, "fetch", "-q", "origin")
    github = FakeGitHub(sha)
    wf.cmd_record_pr(run, "https://github.com/owner/repo/pull/7", github)
    wf.cmd_publish(run, github)
    assert wf.cmd_publish(run, github)["phase"] == "done"
    dependent = _scratch(main, tmp_path, "dependent", sha)
    dependent_sha = _commit(dependent, "dependent.py")
    update = [("refs/heads/dependent", dependent_sha, "refs/heads/dependent", ZERO)]
    assert wf.push_problems(main, "", update) == [], "the published run branch is trusted history"

    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), str(other))
    _git(other, "merge", "-q", "--squash", f"origin/{BRANCH}")
    _git(other, "commit", "-q", "-m", "feat: summary (#7)")
    _git(other, "push", "-q", "origin", "main", f":refs/heads/{BRANCH}")
    _git(main, "fetch", "-q", "--prune", "origin")
    assert not _git(main, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{BRANCH}", check=False).stdout

    result = _push(dependent, "dependent")
    assert result.returncode != 0 and not _remote_has(main, "dependent")
    assert "outside trusted history" in result.stderr and "no final review approved" not in result.stderr
    assert "run gh-1-summary is done" in result.stderr and "squash-merged" in result.stderr
    step = f"git rebase --onto origin/main {sha[:12]} <your branch>"
    assert step in result.stderr, result.stderr
    _git(dependent, "rebase", "-q", "--onto", "origin/main", sha[:12], "dependent")
    assert _push(dependent, "dependent").returncode == 0, "the replayed dependent change passes"
    _git(main, "fetch", "-q", "origin")
    assert _git(main, "diff", "--name-only", "origin/main", "origin/dependent").stdout.split() == ["dependent.py"]
    assert run.load()["approval"]["sha"] == sha, "the approval checks are unchanged"


def _complete_and_squash(wf, run, sha, main, tmp_path):
    """Push (as `wf push` does), record and publish the run, then squash-merge it, delete its branch and prune."""
    _git(main, "push", "-q", "--no-verify", "origin", f"{sha}:refs/heads/{BRANCH}")
    _git(main, "fetch", "-q", "origin")
    github = FakeGitHub(sha)
    wf.cmd_record_pr(run, "https://github.com/owner/repo/pull/7", github)
    wf.cmd_publish(run, github)
    assert wf.cmd_publish(run, github)["phase"] == "done"
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), str(other))
    _git(other, "merge", "-q", "--squash", f"origin/{BRANCH}")
    _git(other, "commit", "-q", "-m", "feat: summary (#7)")
    _git(other, "push", "-q", "origin", "main", f":refs/heads/{BRANCH}")
    _git(main, "fetch", "-q", "--prune", "origin")


def _remote_files(main, branch):
    return sorted(_git(main, "ls-tree", "-r", "--name-only", f"origin/{branch}").stdout.split())


def test_no_rebase_command_is_offered_when_the_parent_was_rewritten(wf, main, checks, tmp_path):
    run = _make_run(wf, main)
    wf.cmd_checks(run, "implementer", runner=checks)
    _review(wf, run, checks, "1", findings=["major"])  # review asks to remove gh-1-summary.py
    rejected = _head(_tree(run))
    dependent = _scratch(main, tmp_path, "dependent", rejected)
    _commit(dependent, "another.txt")
    tree = _tree(run)
    _git(tree, "rm", "-q", "gh-1-summary.py")
    (tree / "replaced.py").write_text("y\n", encoding="utf-8")
    _git(tree, "add", "replaced.py")
    _git(tree, "commit", "-q", "--amend", "-m", "replace the rejected file")
    _fix(wf, run, checks, "R1-01", commit=False)
    _review(wf, run, checks, "2", verify=[("R1-01", "verified")])
    sha = _review(wf, run, checks, "final")["approval"]["sha"]
    _complete_and_squash(wf, run, sha, main, tmp_path)
    assert "gh-1-summary.py" not in _remote_files(main, "main")

    result = _push(dependent, "dependent")
    assert result.returncode != 0 and not _remote_has(main, "dependent")
    assert "no command is suggested" in result.stderr and f"--onto origin/main {sha[:12]}" not in result.stderr
    assert _git(main, "rev-list", "--count", f"{sha}..dependent").stdout.strip() == "2", "the approval boundary"
    _git(dependent, "rebase", "-q", "--onto", "origin/main", rejected, "dependent")  # the real fork point
    assert _push(dependent, "dependent").returncode == 0
    _git(main, "fetch", "-q", "origin")
    assert "gh-1-summary.py" not in _remote_files(main, "dependent"), "the removed file does not come back"
    assert _git(main, "diff", "--name-only", "origin/main", "origin/dependent").stdout.split() == ["another.txt"]


def test_no_rebase_command_is_offered_for_a_branch_with_a_merge_commit(wf, main, checks, tmp_path):
    run = _make_run(wf, main)
    sha = _approve(wf, run, checks)
    dependent = _scratch(main, tmp_path, "dependent", "main")
    first = _commit(dependent, "another.txt", "line 1\n")
    _git(dependent, "merge", "-q", "--no-ff", "--no-commit", sha)
    (dependent / "another.txt").write_text("line 1\nuse parent integration\n", encoding="utf-8")
    _git(dependent, "add", "another.txt")
    _git(dependent, "commit", "-q", "-m", "merge the summary run")
    merge = _head(dependent)
    _complete_and_squash(wf, run, sha, main, tmp_path)

    result = _push(dependent, "dependent")
    assert result.returncode != 0 and not _remote_has(main, "dependent")
    assert "merge commit" in result.stderr and "git rebase --onto" not in result.stderr, result.stderr
    assert "-before-replay" in result.stderr

    _git(main, "branch", "unsafe", merge)  # the command the hook used to print loses the merge edit
    _git(main, "rebase", "-q", "--onto", "origin/main", sha, "unsafe")
    assert _git(main, "show", "unsafe:another.txt").stdout == "line 1\n"

    _git(dependent, "branch", "dependent-before-replay", "dependent")  # the replay the message describes
    _git(dependent, "reset", "-q", "--hard", "origin/main")
    _git(dependent, "cherry-pick", first)
    patch = _git(dependent, "diff", f"{merge}^1", merge, "--", "another.txt").stdout
    subprocess.run(["git", "-C", str(dependent), "apply"], input=patch, text=True, check=True)
    _git(dependent, "commit", "-q", "-a", "-m", "reapply the merge edit")
    assert _push(dependent, "dependent").returncode == 0
    _git(main, "fetch", "-q", "origin")
    assert _git(main, "show", "origin/dependent:another.txt").stdout == "line 1\nuse parent integration\n"
    assert _git(main, "diff", "--name-only", "origin/main", "origin/dependent").stdout.split() == ["another.txt"]


def test_an_old_record_blocks_only_its_own_branch(wf, two_runs, checks):
    approved, _ = two_runs
    main = approved.main
    old = main / "code-review" / "old-task.state.json"
    old.write_text(json.dumps({"schema": 1, "branch": "feat/old-task"}), encoding="utf-8")
    _git(main, "branch", "unrelated", "main")
    _git(main, "branch", "feat/old-task", "main")
    assert _push(main, "unrelated").returncode == 0
    assert _push(main, BRANCH).returncode == 0
    result = _push(main, "feat/old-task")
    assert result.returncode != 0 and "authorizes nothing" in result.stderr


def test_a_round_never_completes_without_check_results(wf, run, checks):
    wf.cmd_checks(run, "implementer", runner=checks)
    for round_name in ("1",):
        attempt = _start_attempt(wf, run, round_name)
        wf.cmd_add_finding(run, attempt["id"], "major", "design", "a.py:1", "unrelated major", "d")
        with pytest.raises(wf.WorkflowError, match="needs a finished result of this attempt"):
            wf.cmd_verdict(run, attempt["id"], "complete", "no checks run")
        checks.failing = {"test"}
        wf.cmd_checks(run, "reviewer", attempt["id"], runner=checks)
        wf.cmd_add_finding(run, attempt["id"], "major", "checks", "test.log", "test fails", "see log")
        assert wf.cmd_verdict(run, attempt["id"], "complete", "s")["attempts"][-1]["verdict"] == "changes-requested"


def test_a_failed_or_interrupted_rerun_cannot_keep_an_earlier_pass(wf, run, checks):
    sha = _approve(wf, run, checks)
    tree = _tree(run)

    def dirty_failure(command, cwd, log):
        log.write_text("fail\n", encoding="utf-8")
        (cwd / "output.tmp").write_text("x", encoding="utf-8")
        return 1

    with pytest.raises(wf.WorkflowError, match="recorded as failed"):
        wf.cmd_checks(run, "implementer", force=True, runner=dirty_failure)
    (tree / "output.tmp").unlink()
    assert any("failed" in r for r in wf.can_publish(run, run.load(), sha))
    with pytest.raises(wf.WorkflowError, match="push is blocked"):
        wf.cmd_push(run)

    def interrupted(command, cwd, log):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        wf.cmd_checks(run, "implementer", force=True, runner=interrupted)
    assert any("did not finish" in r for r in wf.can_publish(run, run.load(), sha))
    wf.cmd_checks(run, "implementer", force=True, runner=checks)
    assert wf.can_publish(run, run.load(), sha) == []


def test_changed_requirements_stop_the_worktree(wf, main):
    wf.cmd_start(main, "gh-3-drift", "user request", None)
    run = wf.Run(main, "gh-3-drift")
    _set_requirements(run)
    wf.cmd_confirm_requirements(run, "Mark: ok")
    _set_requirements(run, REQUIREMENTS.replace("print a summary of the plan", "print a table"))
    with pytest.raises(wf.WorkflowError, match="section 1 changed"):
        wf.cmd_worktree(run, "feat")
    assert not (main / ".worktrees" / "gh-3-drift").exists()
    assert _git(main, "branch", "--list", "feat/gh-3-drift").stdout == ""
    assert not (main / ".git" / "hooks" / "pre-push").exists() and run.load()["phase"] == "requirements-agreed"


@pytest.mark.parametrize(
    "arguments",
    [
        "abandon-round --reason x --work-name gh-2-other",
        "exempt-check --name e2e --reason r --user-approval u --work-name gh-2-other",
        "respond --id R1-01 --action fixed --note n --work-name gh-2-other",
        "publish --work-name gh-2-other",
        "checks --role implementer --work-name gh-2-other",
    ],
)
def test_a_session_cannot_change_a_sibling_run_through_wf(wf, run, main, monkeypatch, capsys, arguments):
    other = _make_run(wf, main, "gh-2-other")
    resume = "python3 scripts/agent_workflow.py resume --work-name gh-1-summary"
    assert _hook(wf, _bash(resume, main, "implementer", "session-a"), monkeypatch, capsys)[0] == 0
    before = other.load()["revision"]
    command = f"python3 scripts/agent_workflow.py {arguments}"
    code, err = _hook(wf, _bash(command, _tree(run), "implementer", "session-a"), monkeypatch, capsys)
    assert code == 2 and "works on run gh-1-summary, not gh-2-other" in err
    bare = command.replace(" --work-name gh-2-other", "")
    assert (
        _hook(wf, _bash(f"cd {_tree(other)} && {bare}", main, "implementer", "session-a"), monkeypatch, capsys)[0] == 2
    )
    assert _hook(wf, _bash(bare, _tree(run), "implementer", "session-a"), monkeypatch, capsys)[0] == 0
    assert other.load()["revision"] == before
    assert _hook(wf, _bash(bare, _tree(run), "implementer", "session-z"), monkeypatch, capsys)[0] == 2


def test_status_tells_the_implementer_to_stop_after_blocked_or_rejected(wf, run, checks, monkeypatch, capsys):
    wf.cmd_checks(run, "implementer", runner=checks)
    attempt = _start_attempt(wf, run)
    wf.cmd_verdict(run, attempt["id"], "blocked", "no access to requirements: GH-1")
    summary = wf.status_summary(run, run.load())
    assert "blocked (no access to requirements: GH-1)" in summary
    assert "Next: stop: the reviewer reported round 1 blocked (no access to requirements: GH-1)" in summary
    _approved_run_from_round_one(wf, run, checks)
    summary = wf.status_summary(run, run.load())
    assert "Next: stop: the final review rejected" in summary and "RF-01" in summary


def _approved_run_from_round_one(wf, run, checks):
    _review(wf, run, checks, "1")
    _review(wf, run, checks, "2")
    return _review(wf, run, checks, "final", findings=["critical"])


# --- round 4 regressions -------------------------------------------------------------------------------------------


def test_quoted_or_unknown_directories_cannot_reach_a_sibling_run(wf, run, main, monkeypatch, capsys):
    other = _make_run(wf, main, "gh-2-other")
    resume = "python3 scripts/agent_workflow.py resume --work-name gh-1-summary"
    assert _hook(wf, _bash(resume, main, "implementer", "session-a"), monkeypatch, capsys)[0] == 0
    before = other.load()["revision"]
    abandon = "python3 scripts/agent_workflow.py abandon-round --reason x"
    for prefix in (f'cd "{_tree(other)}" && ', f"cd '{_tree(other)}' && ", 'cd "/no such dir" && ', "cd $X && ", ""):
        code, err = _hook(wf, _bash(prefix + abandon, main, "implementer", "session-a"), monkeypatch, capsys)
        assert code == 2, (prefix, err)
    assert (
        _hook(wf, _bash(f'cd "{_tree(run)}" && {abandon}', main, "implementer", "session-a"), monkeypatch, capsys)[0]
        == 0
    )
    assert other.load()["revision"] == before


def test_a_repeat_final_review_decides_each_carried_finding(wf, run, checks):
    state = _approved_run(wf, run, checks, final_findings=["minor"])
    assert [f["id"] for f in state["approval"]["outstanding"]] == ["R2-01", "RF-01"]
    _commit(_tree(run), "docstring.py")
    assert "HEAD moved after the approval" in wf.next_action(run, run.load())
    wf.cmd_checks(run, "implementer", runner=checks)
    with pytest.raises(wf.WorkflowError, match="every carried finding.*R2-01, RF-01"):
        _review(wf, run, checks, "final")
    wf.cmd_abandon_round(run, "retry with decisions")
    state = _review(wf, run, checks, "final", verify=[("R2-01", "verified"), ("RF-01", "reopened")])
    assert state["attempts"][-1]["verdict"] == "approved"
    assert [f["id"] for f in state["approval"]["outstanding"]] == ["RF-01"], "the fixed finding is not frozen again"
    _commit(_tree(run), "rf01.py")
    wf.cmd_checks(run, "implementer", runner=checks)
    state = _review(wf, run, checks, "final", verify=[("RF-01", "verified")])
    assert state["approval"]["outstanding"] == []
    github = FakeGitHub(state["approval"]["sha"])
    wf.cmd_record_pr(run, "https://github.com/owner/repo/pull/7", github)
    assert wf.cmd_publish(run, github)["publication"]["result"] == "nothing to post" and github.posts == []


def test_branch_ownership_is_exact_and_ordinary_assessments_are_not_runs(wf, two_runs):
    approved, _ = two_runs
    main = approved.main
    (main / "code-review" / "pr-10.md").write_text("# my own review notes\n", encoding="utf-8")
    for branch in ("docs/gh-1-summary", "docs/pr-10", "docs/independent"):
        _git(main, "branch", branch, "main")
        assert _push(main, branch).returncode == 0, branch


def test_a_broken_index_entry_blocks_only_its_branch(wf, two_runs):
    approved, _ = two_runs
    main = approved.main
    (main / "code-review" / ".branches" / "feat--broken").write_text("{}", encoding="utf-8")
    _git(main, "branch", "unrelated", "main")
    _git(main, "branch", "feat/broken", "main")
    assert _push(main, "unrelated").returncode == 0
    result = _push(main, "feat/broken")
    assert result.returncode != 0 and "broken branch index entry" in result.stderr

"""The workflows pin uv to the same version as the Docker image, and Dependabot bumps neither: keep them equal."""

import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS = sorted((REPO / ".github" / "workflows").glob("*.y*ml"))
WORKFLOWS_AND_ACTIONS = [*WORKFLOWS, *sorted((REPO / ".github" / "actions").glob("*/action.y*ml"))]


def _dockerfile_uv_version() -> str:
    match = re.search(r"^ARG UV_IMAGE=ghcr\.io/astral-sh/uv:(\S+)$", (REPO / "Dockerfile").read_text(), re.MULTILINE)
    assert match, "ARG UV_IMAGE=ghcr.io/astral-sh/uv:<version> not found in the Dockerfile"
    return match.group(1)


def _setup_uv_steps() -> list[tuple[str, str]]:
    """(workflow, the step's `with:` block) for every setup-uv step."""
    steps = []
    for workflow in WORKFLOWS:
        lines = workflow.read_text().splitlines()
        for i, line in enumerate(lines):
            if "uses: astral-sh/setup-uv@" not in line:
                continue
            indent = len(line) - len(line.lstrip())
            block = []
            for following in lines[i + 1 :]:
                if following.strip() and len(following) - len(following.lstrip()) < indent:
                    break
                if following.lstrip().startswith("- "):
                    break
                block.append(following)
            steps.append((workflow.name, "\n".join(block)))
    return steps


def test_workflows_use_setup_uv():
    assert _setup_uv_steps(), "no setup-uv step found: is this test still needed?"


def test_setup_uv_version_matches_dockerfile():
    expected = _dockerfile_uv_version()
    for workflow, block in _setup_uv_steps():
        match = re.search(r'^\s+version:\s*"([^"]+)"', block, re.MULTILINE)
        assert match, f"{workflow}: setup-uv step without a pinned version:"
        assert match.group(1) == expected, f"{workflow}: setup-uv uses uv {match.group(1)}, the Dockerfile {expected}"


def test_release_workflow_disables_the_uv_cache():
    for workflow, block in _setup_uv_steps():
        if workflow == "release.yaml":
            assert re.search(r"^\s+enable-cache:\s*false\b", block, re.MULTILINE), workflow


def _action_inputs(action: str, paths: list[Path]) -> list[tuple[str, dict]]:
    matches = []
    for path in paths:
        document = yaml.safe_load(path.read_text())
        groups = {"runs": document["runs"]} if "runs" in document else document["jobs"]
        for group_id, group in groups.items():
            for number, step in enumerate(group.get("steps", []), start=1):
                if step.get("uses", "").startswith(f"{action}@"):
                    location = f"{path.relative_to(REPO)}: {group_id} step {number} ({action})"
                    matches.append((location, step.get("with") or {}))
    return matches


def test_workflows_and_actions_pin_qemu_and_disable_its_image_cache():
    steps = _action_inputs("docker/setup-qemu-action", WORKFLOWS_AND_ACTIONS)
    assert steps, "no docker/setup-qemu-action step found in workflows or local actions"
    for location, inputs in steps:
        assert re.fullmatch(r"docker\.io/tonistiigi/binfmt@sha256:[0-9a-f]{64}", inputs.get("image", "")), location
        assert inputs.get("cache-image") is False, location


def test_release_workflow_disables_the_buildx_binary_cache():
    steps = _action_inputs("docker/setup-buildx-action", [REPO / ".github" / "workflows" / "release.yaml"])
    assert steps, "no docker/setup-buildx-action step found in release.yaml"
    for location, inputs in steps:
        assert inputs.get("cache-binary") is False, location


def _uses_lines() -> list[tuple[str, str]]:
    return [
        (path.name, line.strip())
        for path in WORKFLOWS_AND_ACTIONS
        for line in path.read_text().splitlines()
        if re.match(r"^\s*(- )?uses:", line)
    ]


def test_every_action_is_pinned_to_a_full_sha():
    """The repo's Actions policy requires full-SHA pins; the `# vX.Y.Z` comment is what Dependabot updates."""
    assert _uses_lines()
    for workflow, line in _uses_lines():
        if re.match(r"^(- )?uses: \$/", line):  # this repository (self-repository syntax)
            continue
        assert re.match(r"^(- )?uses: [\w.-]+/[\w./-]+@[0-9a-f]{40} # v\d+(\.\d+)*$", line), f"{workflow}: {line}"


def test_release_assets_are_never_replaced():
    """Draft, upload, publish: with Immutable Releases a published release takes no assets, and none is replaced."""
    release = (REPO / ".github" / "workflows" / "release.yaml").read_text()
    assert "--clobber" not in release
    assert "--no-vcs-release" in release, "semantic-release must not create (and publish) the GitHub Release"
    assert re.search(r"flags=\(--draft ", release), "gh release create must make a draft"
    assert 'gh release edit "$TAG" --draft=false' in release


def test_trivyignore_entries_have_a_reason_and_an_expiry():
    """Each triaged finding sits under a `# reason` (one reason may cover a block of IDs, no blank line in between)
    and expires: Trivy reports it again after `exp:`, so it gets triaged again."""
    lines = (REPO / ".github" / "trivyignore").read_text().splitlines()
    entries = 0
    reason = False
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            reason = False
        elif line.startswith("#"):
            reason = True
        else:
            entries += 1
            assert re.fullmatch(r"(CVE-\d{4}-\d+|GHSA(-[a-z0-9]{4}){3}) exp:\d{4}-\d{2}-\d{2}", line), f"line {number}"
            assert reason, f"trivyignore line {number}: {line} has no `# reason` above it"
    assert entries


def test_trivy_is_installed_only_by_the_pinned_action():
    """No third-party Trivy action (2026 tag hijack); the in-repo action pins the binary by sha256 per arch."""
    action = (REPO / ".github" / "actions" / "setup-trivy" / "action.yaml").read_text()
    assert re.search(r'TRIVY_VERSION: "\d+\.\d+\.\d+"', action)
    assert len(re.findall(r"SHA256_LINUX_\w+: [0-9a-f]{64}$", action, re.MULTILINE)) == 2
    assert "sha256sum --check" in action
    for workflow, line in _uses_lines():
        assert "aquasecurity/" not in line, f"{workflow}: {line}"


def test_example_workflow_is_hardened_and_applies_the_reviewed_plan():
    """The reference consumer workflow follows the repo's own rules, and hands the dry-run's plan to the gated apply."""
    example = REPO / "examples" / "github-actions" / "deploy-schemas.yaml"
    jobs = yaml.safe_load(example.read_text())["jobs"]
    for name, job in jobs.items():
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", step["uses"]), (name, step["uses"])
                if step["uses"].startswith("actions/checkout@"):
                    assert step["with"]["persist-credentials"] is False, name
            if "run" in step:
                assert "${{" not in step["run"], (name, step.get("name"))
    assert re.search(r"actions/checkout@\w+ # v", example.read_text()), "pins carry their version as a comment"

    dry_run = "\n".join(s.get("run", "") for s in jobs["dry-run"]["steps"])
    apply = "\n".join(s.get("run", "") for s in jobs["apply"]["steps"])
    assert "PLAN_OUT=/plan/plan.json" in dry_run and "PLAN=/plan/plan.json" in apply
    uploads = [s for s in jobs["dry-run"]["steps"] if s.get("uses", "").startswith("actions/upload-artifact@")]
    downloads = [s for s in jobs["apply"]["steps"] if s.get("uses", "").startswith("actions/download-artifact@")]
    assert uploads[0]["with"]["name"] == downloads[0]["with"]["name"]
    # The flags are part of the plan: both jobs pass the same ones.
    for flag in ("ALLOW_DROPS", "ALLOW_FORMAT_UPGRADE"):
        assert f"-e {flag}" in dry_run and f"-e {flag}" in apply

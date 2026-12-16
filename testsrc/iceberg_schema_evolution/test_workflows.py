"""The workflows pin uv to the same version as the Docker image, and Dependabot bumps neither: keep them equal."""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS = sorted((REPO / ".github" / "workflows").glob("*.y*ml"))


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

"""The workflows pin uv to the same version as the Docker image, and Dependabot bumps neither: keep them equal."""

import re
import tomllib
from pathlib import Path

import pytest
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


def test_workflows_and_actions_use_the_same_pinned_buildkit_and_disable_the_buildx_binary_cache():
    action = "docker/setup-buildx-action"
    workflows = REPO / ".github" / "workflows"
    release = _action_inputs(action, [workflows / "release.yaml"])
    assert len(release) == 1, "only build-image needs a builder in release.yaml"
    assert _action_inputs(action, [workflows / "ci.yaml"]), "CI must build with the release builder"
    pin = release[0][1].get("driver-opts", "")
    assert re.fullmatch(r"image=moby/buildkit@sha256:[0-9a-f]{64}", pin), pin
    for location, inputs in _action_inputs(action, WORKFLOWS_AND_ACTIONS):
        assert inputs.get("cache-binary") is False, location
        assert inputs.get("driver") == "docker-container", location
        assert inputs.get("driver-opts") == pin, location


def test_signing_job_does_not_set_up_buildkit_or_qemu():
    jobs = yaml.safe_load((REPO / ".github/workflows/release.yaml").read_text())["jobs"]
    for step in jobs["publish-image"]["steps"]:
        assert not step.get("uses", "").startswith(("docker/setup-buildx-action@", "docker/setup-qemu-action@"))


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


def test_release_matrix_and_approval_gates():
    from iceberg_schema_evolution.compat import image_matrix

    release = yaml.safe_load((REPO / ".github/workflows/release.yaml").read_text())
    assert set(release[True]) == {"push", "workflow_dispatch"}  # PyYAML parses "on" as True
    assert release["concurrency"] == {"group": "release", "cancel-in-progress": False}
    jobs = release["jobs"]
    build, publish = jobs["build-image"], jobs["publish-image"]
    assert build["needs"] == "release"
    assert publish["needs"] == ["release", "build-image"]
    assert jobs["publish-pypi"]["environment"] == "pypi"
    assert jobs["release"]["needs"] == "test"
    assert build["permissions"] == {"contents": "read", "packages": "write"}
    assert publish["permissions"] == {**build["permissions"], "id-token": "write", "attestations": "write"}
    assert {name for name, job in jobs.items() if job.get("permissions", {}).get("packages") == "write"} == {
        "build-image",
        "publish-image",
    }
    for job in (build, publish):
        assert job["environment"] == "release"
        assert job["if"] == "needs.release.outputs.released == 'true'"
        assert job["strategy"]["fail-fast"] is False
        steps = job["steps"]
        assert steps[0]["with"] == {"persist-credentials": False, "ref": "refs/tags/${{ needs.release.outputs.tag }}"}
        assert all("${{" not in step.get("run", "") for step in steps)
        (preflight,) = [i for i, step in enumerate(steps) if step.get("id") == "preflight"]
        assert steps[preflight]["run"].endswith("release_image.py preflight")
        (login,) = [i for i, step in enumerate(steps) if step.get("uses", "").startswith("docker/login-action@")]
        assert login == preflight + 1
        if job is build:
            assert steps[preflight - 1]["uses"].startswith("docker/setup-buildx-action@")
        else:
            assert preflight == 1  # Check the installed plugin immediately after checkout.

    matrix = build["strategy"]["matrix"]
    assert matrix["image"] == "${{ fromJSON(needs.release.outputs.images).include }}"
    assert matrix["arch"] == ["amd64", "arm64"]
    assert publish["strategy"]["matrix"] == "${{ fromJSON(needs.release.outputs.images) }}"
    rows = image_matrix()["include"][:3]  # Exercise both matrix sizes even as support grows.
    for lines, expected in [(rows, (6, 3)), ([*rows, {**rows[0], "spark": "9.9"}], (8, 4))]:
        records = {(row["spark"], arch) for row in lines for arch in matrix["arch"]}
        assert (len(records), len(lines)) == expected


def test_only_platform_jobs_build_and_only_the_index_is_signed():
    jobs = yaml.safe_load((REPO / ".github/workflows/release.yaml").read_text())["jobs"]
    job = jobs["build-image"]
    build = job["steps"]
    publish = jobs["publish-image"]["steps"]
    assert job["runs-on"] == (
        "${{ matrix.arch == 'arm64' && (vars.RUNNER_ARM64 || vars.RUNNER || 'ubuntu-24.04-arm') "
        "|| vars.RUNNER || 'ubuntu-latest' }}"
    )
    by_id = {step["id"]: step for step in build if "id" in step}
    assert by_id["host"]["env"]["SINGLE_RUNNER"] == "${{ vars.RUNNER != '' && vars.RUNNER_ARM64 == '' }}"
    (qemu,) = [step for step in build if "setup-qemu-action@" in step.get("uses", "")]
    assert qemu["if"] == "steps.host.outputs.emulate == 'true'"
    (meta,) = [step for step in publish if step.get("id") == "meta"]
    assert by_id["meta"]["uses"] == meta["uses"] == "$/.github/actions/release-image-metadata"
    assert by_id["meta"]["with"]["line"] == "${{ toJSON(matrix.image) }}"
    assert meta["with"] == {**by_id["meta"]["with"], "line": "${{ toJSON(matrix) }}"}
    action = REPO / ".github/actions/release-image-metadata/action.yml"
    (metadata,) = yaml.safe_load(action.read_text())["runs"]["steps"]
    assert metadata["uses"].startswith("docker/metadata-action@")
    assert metadata["with"]["flavor"] == "latest=false"
    inputs = by_id["build"]["with"]
    assert not {"push", "tags", "cache-from", "cache-to"} & inputs.keys()
    assert inputs["outputs"] == (
        "type=image,name=${{ steps.preflight.outputs.image }},push-by-digest=true,name-canonical=true,push=true"
    )
    assert inputs["platforms"] == "linux/${{ matrix.arch }}"
    assert inputs["sbom"] is inputs["provenance"] is True
    assert inputs["labels"] == "${{ steps.meta.outputs.labels }}"
    assert inputs["build-args"].splitlines() == [
        "SPARK_LINE=${{ matrix.image.spark }}",
        "PYTHON_IMAGE=${{ matrix.image.python_image }}",
    ]
    assert inputs["build-contexts"].splitlines() == ["dist=./dist", "jars=./jars/spark${{ matrix.image.spark }}"]
    assert build[-2]["run"].endswith("release_image.py record")
    assert build[-2]["env"]["DIGEST"] == "${{ steps.build.outputs.digest }}"
    name = "digest-spark${{ matrix.image.spark }}-${{ matrix.arch }}"
    assert build[-1]["with"] == {
        "name": name,
        "path": "${{ runner.temp }}/" + name + ".json",
        "overwrite": True,
        "if-no-files-found": "error",
    }
    assert [step["with"] for step in publish if "download-artifact@" in step.get("uses", "")] == [
        {"name": "digest-spark${{ matrix.spark }}-" + arch, "path": "${{ runner.temp }}/records/" + arch}
        for arch in ("amd64", "arm64")
    ]
    assert publish[-2]["id"] == "index" and publish[-2]["run"].endswith("release_image.py publish")
    assert publish[-2]["env"]["GH_REPO"] == "${{ github.repository }}"
    assert publish[-1]["uses"].startswith("actions/attest-build-provenance@")
    assert publish[-1]["with"] == {
        "subject-name": "${{ steps.preflight.outputs.image }}",
        "subject-digest": "${{ steps.index.outputs.digest }}",
        "push-to-registry": True,
        "create-storage-record": False,
    }


def _container_contract_commands(script: str) -> list[str]:
    """The commands of a script that could start the REST catalog servers."""
    commands = [c for c in script.replace("\\\n", " ").splitlines() if not c.lstrip().startswith("#")]
    safe = re.compile(r"""\bnot contract\b|\s-m\s*(e2e|"e2e"|'e2e')(\s|$)""")
    return [c for c in commands if "task contract" in c or (re.search(r"\bpytest\b", c) and not safe.search(c))]


@pytest.mark.parametrize(
    ("script", "found"),
    [
        ("pytest", True),
        ("uv run pytest -q --no-cov", True),
        ('pytest -m "not e2e"', True),
        ('pytest -q -m "not e2e"', True),
        ('pytest -q \\\n  -m "not e2e"', True),
        ('pytest -m "e2e or contract"', True),
        ("python -m pytest -m contract", True),
        ("uv run task contract", True),
        ("pytest -m e2e -n0", False),
        ('pytest -q \\\n  -m "not e2e and not contract"', False),
        ("uv run task test", False),
    ],
)
def test_a_command_that_starts_the_container_contract_scripts_is_found(script, found):
    assert bool(_container_contract_commands(script)) == found


def test_no_workflow_runs_the_container_contract_scripts():
    """Without a marker that excludes them, pytest starts every REST catalog server."""
    scripts = []
    for path in WORKFLOWS_AND_ACTIONS:
        document = yaml.safe_load(path.read_text())
        groups = [document["runs"]] if "runs" in document else document["jobs"].values()
        scripts += [(path.name, step["run"]) for group in groups for step in group.get("steps", []) if "run" in step]
    tasks = tomllib.loads((REPO / "pyproject.toml").read_text())["tool"]["taskipy"]["tasks"]
    scripts += [(f"task {name}", command) for name, command in tasks.items() if name != "contract"]

    assert any("pytest" in script for _, script in scripts)
    assert {name: found for name, script in scripts if (found := _container_contract_commands(script))} == {}

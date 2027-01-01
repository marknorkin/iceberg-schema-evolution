"""The workflows pin uv to the same version as the Docker image, and Dependabot bumps neither: keep them equal."""

import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS = sorted((REPO / ".github" / "workflows").glob("*.y*ml"))
WORKFLOWS_AND_ACTIONS = [*WORKFLOWS, *sorted((REPO / ".github" / "actions").glob("*/action.y*ml"))]


def _dockerfile_uv_version() -> str:
    match = re.search(
        r"^ARG UV_IMAGE=ghcr\.io/astral-sh/uv:([\d.]+)@sha256:[0-9a-f]{64}$",
        (REPO / "Dockerfile").read_text(),
        re.MULTILINE,
    )
    assert match, "ARG UV_IMAGE=ghcr.io/astral-sh/uv:<version>@sha256:<digest> not found in the Dockerfile"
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


def test_dockerfile_syntax_image_is_pinned():
    first_line = (REPO / "Dockerfile").read_text().splitlines()[0]
    assert re.fullmatch(r"# syntax=docker/dockerfile:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}", first_line)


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
    assert jobs["apply"]["needs"] == "dry-run", "a failed dry-run job must stop the workflow before the approval gate"
    for upload in uploads:
        # A file that is missing fails the job. A re-run replaces the artifact, which is found by its name.
        assert upload["with"]["if-no-files-found"] == "error" and upload["with"]["overwrite"] is True
    assert uploads[1]["with"]["archive"] is False
    assert Path(uploads[1]["with"]["path"]).name == uploads[1]["with"]["name"]
    for job in jobs.values():
        assert "continue-on-error" not in job and not any(
            k in s for s in job["steps"] for k in ("continue-on-error", "if")
        )
    # The flags are part of the plan: both jobs pass the same ones.
    for flag in ("ALLOW_DROPS", "ALLOW_FORMAT_UPGRADE"):
        assert f"-e {flag}" in dry_run and f"-e {flag}" in apply


FAKE_DOCKER = """#!/usr/bin/env bash
echo "$*" >> "$RUNNER_TEMP/docker-calls"
if [[ "$*" == *MODE=dry-run* ]]; then cp "$RUNNER_TEMP"/made/* "$RUNNER_TEMP/plan/"; fi
"""
END_OF_SUMMARY = "<!-- end of summary -->"


class Runner:
    """Runs the steps of the example workflow as GitHub does, with a `docker` that copies prepared files."""

    def __init__(self, root: Path):
        self.temp = root
        (root / "made").mkdir()
        (root / "bin").mkdir()
        docker = root / "bin" / "docker"
        docker.write_text(FAKE_DOCKER)
        docker.chmod(0o755)
        self.plan, self.artifacts = root / "plan", root / "artifacts"
        self.summary = root / "summary"
        self.jobs = yaml.safe_load((REPO / "examples" / "github-actions" / "deploy-schemas.yaml").read_text())["jobs"]

    def make(self, digest: str, report: str | None) -> None:
        document = {"digest": digest, "plans": []}
        (self.temp / "made" / "plan.json").write_text(json.dumps(document, indent=2, sort_keys=True))
        if report is not None:
            (self.temp / "made" / "schema-report.md").write_text(report)

    def job(self, name: str, reviewed_digest: str = "") -> dict[str, dict[str, str]] | None:
        """The outputs of the steps, or None if a step fails."""
        shutil.rmtree(self.plan, ignore_errors=True)
        self.summary.write_text("")
        outputs: dict[str, dict[str, str]] = {}
        for i, step in enumerate(self.jobs[name]["steps"]):
            result = self._action(step) if "uses" in step else self._run(step, i, outputs, reviewed_digest)
            if result is None:
                return None
            outputs[step.get("id", str(i))] = result
        return outputs

    def _action(self, step: dict) -> dict[str, str] | None:
        if step["uses"].startswith("actions/upload-artifact@"):
            path = Path(step["with"]["path"].replace("${{ runner.temp }}", str(self.temp)))
            if not path.exists():
                return None
            self.artifacts.mkdir(exist_ok=True)
            shutil.copy(path, self.artifacts / path.name)
            return {"artifact-url": f"https://github.example/artifacts/{path.name}"}
        if step["uses"].startswith("actions/download-artifact@"):
            self.plan.mkdir()
            shutil.copy(self.artifacts / "plan.json", self.plan)
        return {}

    def _run(self, step: dict, number: int, outputs: dict, reviewed_digest: str) -> dict[str, str] | None:
        output = self.temp / f"output-{number}"
        output.write_text("")
        values = {
            "${{ steps.report.outputs.artifact-url }}": outputs.get("report", {}).get("artifact-url", ""),
            "${{ needs.dry-run.outputs.plan-digest }}": reviewed_digest,
        }
        env = {k: values.get(v, "value") for k, v in step.get("env", {}).items()}
        paths = {"RUNNER_TEMP": self.temp, "GITHUB_OUTPUT": output, "GITHUB_STEP_SUMMARY": self.summary}
        env |= {k: str(v) for k, v in paths.items()}
        env |= {"GITHUB_WORKSPACE": "/w", "SCHEMAS_PATH": "s", "GITHUB_SHA": "4f2c9e1", "IMAGE": "tool"}
        env["PATH"] = f"{self.temp / 'bin'}{os.pathsep}{os.environ['PATH']}"
        if subprocess.run(["bash", "-e", "-c", step["run"]], env=env, capture_output=True).returncode:
            return None
        return dict(line.split("=", 1) for line in output.read_text().splitlines())

    def applied(self) -> bool:
        calls = self.temp / "docker-calls"
        return calls.exists() and "MODE=apply" in calls.read_text()


REVIEWED, OTHER = (f"sha256:{digit * 64}" for digit in "ab")


def test_example_workflow_links_the_full_report_and_applies_the_reviewed_digest(tmp_path):
    runner = Runner(tmp_path)
    report = f"# Schema change report\n\n- one\n\n{END_OF_SUMMARY}\n\n" + "- a changed column\n" * 80_000
    assert len(report) > 1024 * 1024
    runner.make(REVIEWED, report)

    for _ in range(2):  # a second run with the same inputs gives the same result
        outputs = runner.job("dry-run")
        assert outputs["digest"] == {"digest": REVIEWED}
        summary = runner.summary.read_text()
        assert summary.startswith("# Schema change report\n\n- one\n") and "a changed column" not in summary
        assert "(https://github.example/artifacts/schema-report.md)" in summary and len(summary) < 1000
        assert (runner.artifacts / "schema-report.md").read_text() == report
        assert runner.jobs["dry-run"]["outputs"] == {"plan-digest": "${{ steps.digest.outputs.digest }}"}
        assert runner.job("apply", REVIEWED) is not None
    assert runner.applied()


def test_example_workflow_stops_before_the_gate_without_a_report(tmp_path):
    runner = Runner(tmp_path)
    runner.make(REVIEWED, report=None)
    assert runner.job("dry-run") is None


def test_example_workflow_stops_before_the_gate_without_a_digest(tmp_path):
    runner = Runner(tmp_path)
    runner.make("none", "report")
    assert runner.job("dry-run") is None


@pytest.mark.parametrize("reviewed", [REVIEWED, ""])
def test_example_workflow_does_not_apply_another_plan_artifact(tmp_path, reviewed):
    runner = Runner(tmp_path)
    runner.make(REVIEWED, "report")
    assert runner.job("dry-run") is not None
    plan = runner.artifacts / "plan.json"
    plan.write_text(plan.read_text().replace(REVIEWED, OTHER))

    assert runner.job("apply", reviewed) is None
    assert not runner.applied()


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


def test_the_canary_runs_the_shared_test_task():
    """The task holds the only marker expression. It keeps the REST catalog servers out of CI."""
    tasks = tomllib.loads((REPO / "pyproject.toml").read_text())["tool"]["taskipy"]["tasks"]
    assert tasks["test"] == "pytest -m 'not e2e and not contract'"
    canary = yaml.safe_load((REPO / ".github" / "workflows" / "upstream-canary.yaml").read_text())
    steps = {step.get("name"): step.get("run") for step in canary["jobs"]["newest-deps"]["steps"]}
    assert steps["Unit and integration tests"] == "uv run --no-sync task test --no-cov"


def test_dependabot_can_open_prs_for_every_directory():
    """Under .github/, Dependabot accepts changes from few ecosystems: the job fails when it finds an update."""
    uv_directories = set()
    config = yaml.safe_load((REPO / ".github" / "dependabot.yml").read_text())
    for update in config["updates"]:
        directories = update.get("directories") or [update["directory"]]
        for directory in directories:
            assert (REPO / directory.strip("/").removesuffix("/*")).is_dir(), directory
            if update["package-ecosystem"] != "github-actions":
                assert not directory.startswith("/.github"), directory
            if update["package-ecosystem"] == "uv":
                uv_directories.add(directory)
    # Both projects with a uv.lock. Without its entry, a lockfile gets no scheduled updates.
    assert uv_directories >= {"/", "/release-tools"}


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"MODE": "dry-run", "PLAN_OUT": "/plan/p.json", "REPORT_OUT": "/plan/r.md"}, ["--plan-out", "--report-out"]),
        ({"MODE": "apply", "PLAN": "/plan/p.json"}, ["--plan"]),
    ],
)
def test_the_entrypoint_passes_the_output_files_to_the_cli(tmp_path, env, expected):
    cli = tmp_path / "iceberg-schema-evolution"
    cli.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$@"\n')
    cli.chmod(0o755)
    env |= dict.fromkeys(("SCHEMAS_DIR", "TARGET_CATALOG_NAME", "JDBC_URI", "WAREHOUSE", "S3_ENDPOINT"), "x")
    env["PATH"] = f"{tmp_path}{os.pathsep}{os.environ['PATH']}"

    result = subprocess.run(
        ["bash", REPO / "docker-entrypoint.sh"], env=env, capture_output=True, text=True, check=True
    )

    arguments = result.stdout.splitlines()
    assert [a for a in arguments if a in ("--plan", "--plan-out", "--report-out")] == expected
    if "REPORT_OUT" in env:
        assert arguments[arguments.index("--report-out") + 1] == "/plan/r.md"

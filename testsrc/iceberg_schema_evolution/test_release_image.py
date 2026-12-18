"""Release image boundary checks with local record files and a simulated registry."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

IMAGE = "ghcr.io/owner/image"
INDEX = "sha256:" + "c" * 64
PREVIOUS = "sha256:" + "9" * 64
VERSIONED = IMAGE + ":1.2.3-spark4.1"
MINOR = IMAGE + ":1.2-spark4.1"
FLOATING = IMAGE + ":spark4.1"


@pytest.fixture
def release(tmp_path):
    path = Path(__file__).resolve().parents[2] / ".github/scripts/release_image.py"
    spec = importlib.util.spec_from_file_location("release_image", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.env = dict(
        IMAGE=IMAGE,
        REGISTRY="GHCR.io",
        IMAGE_NAME="Owner/Image",
        GITHUB_SHA="d" * 40,
        GITHUB_RUN_ID="42",
        SPARK="4.1",
        PYTHON="3.14",
        TAG="v1.2.3",
        DEFAULT_LINE="false",
        RUNNER_ARCH="X64",
        RUNNER_TEMP=tmp_path,
        GITHUB_STEP_SUMMARY=tmp_path / "summary",
        GITHUB_OUTPUT=tmp_path / "output",
        TAGS="\n".join([VERSIONED, MINOR, FLOATING]),
    )
    for arch, letter in zip(module.ARCHES, "ab", strict=True):
        module.env.update(ARCH=arch, DIGEST="sha256:" + letter * 64)
        module.record()
        folder = tmp_path / "records" / arch
        folder.mkdir(parents=True)
        (tmp_path / module.filename(arch)).rename(folder / module.filename(arch))
    return module


@pytest.mark.parametrize("runner, arm_runner", [("", ""), ("custom", ""), ("", "arm"), ("custom", "arm")])
@pytest.mark.parametrize("host, native", [("X64", "amd64"), ("ARM64", "arm64")])
def test_host(release, runner, arm_runner, host, native):
    fallback = bool(runner and not arm_runner)
    for arch in release.ARCHES:
        release.env.update(ARCH=arch, RUNNER_ARCH=host, SINGLE_RUNNER=str(fallback).lower())
        if native == arch or fallback:
            release.host()
            assert release.env["GITHUB_OUTPUT"].read_text().endswith(f"emulate={str(native != arch).lower()}\n")
        else:
            with pytest.raises(ValueError, match="mismatch"):
                release.host()
    release.env["RUNNER_ARCH"] = "ARM"
    with pytest.raises(ValueError, match="Unsupported"):
        release.host()


@pytest.mark.parametrize(
    "plugin, flag, error",
    [
        ("0.21.3+ds1", True, "Unrecognised"),
        ("v0.39.1-rc.1", True, "Unrecognised"),
        ("v0.38.1", True, "too old"),
        ("v0.38.2", False, "Missing --metadata-file"),
        ("v0.38.2", True, None),
        ("v0.100.0+dist", True, None),
    ],
)
def test_preflight(release, mocker, plugin, flag, error):
    mocker.patch(
        "subprocess.check_output", side_effect=[f"buildx {plugin} ref", "--metadata-file string" if flag else ""]
    )
    if error:
        with pytest.raises(ValueError, match=error):
            release.preflight()
        assert not release.env["GITHUB_OUTPUT"].exists()
    else:
        release.preflight()
        assert release.env["GITHUB_OUTPUT"].read_text() == f"image={IMAGE}\n"
    assert f"X64: buildx {plugin}" in release.env["GITHUB_STEP_SUMMARY"].read_text()


@pytest.mark.parametrize(
    "version, line, plain",
    [
        ("0.3.3", "0.3.3-spark4.1 0.3-spark4.1 spark4.1", "0.3.3 0.3 latest"),
        ("1.2.3", "1.2.3-spark4.1 1.2-spark4.1 spark4.1", "1.2.3 1.2 1 latest"),
        ("1.2.3-beta.1", "1.2.3-beta.1-spark4.1", "1.2.3-beta.1"),
        ("1.2.3-alpha.1", "1.2.3-alpha.1-spark4.1", "1.2.3-alpha.1"),
    ],
)
@pytest.mark.parametrize("default", [False, True])
def test_alias_contract(release, version, line, plain, default):
    refs = [f"{IMAGE}:{tag}" for tag in line.split() + (plain.split() if default else [])]
    release.env.update(TAG="v" + version, DEFAULT_LINE=str(default).lower(), TAGS="\n".join(refs))
    assert release.tags() == (refs, {ref for ref in refs if version in ref})
    release.env["TAGS"] += f"\n{IMAGE}:latest"
    with pytest.raises(ValueError, match="Unexpected tags"):
        release.tags()


@pytest.mark.parametrize("field", ["run_id", "commit", "tag", "repository", "spark", "arch", "digest"])
def test_foreign_or_invalid_record(release, tmp_path, field):
    path = tmp_path / "records/amd64" / release.filename("amd64")
    path.write_text(json.dumps({**json.loads(path.read_text()), field: "wrong"}))
    with pytest.raises(ValueError, match="mismatched|Invalid digest"):
        release.publish()


def test_record_retry_and_bad_artifacts(release, tmp_path):
    folder = tmp_path / "records/arm64"
    path = folder / release.filename("arm64")
    sibling = release.read_record("amd64")
    assert release.env["DIGEST"] in release.env["GITHUB_STEP_SUMMARY"].read_text()
    release.env.update(GITHUB_RUN_ATTEMPT="2", DIGEST=INDEX)
    release.record()
    (tmp_path / path.name).replace(path)
    assert release.read_record("arm64") == IMAGE + "@" + INDEX
    assert release.read_record("amd64") == sibling
    (folder / "extra").write_text("{}")
    with pytest.raises(ValueError, match="Expected only"):
        release.publish()
    (folder / "extra").unlink()
    for bad in ['{"arch":1,"arch":2}', "bad json"]:
        path.write_text(bad)
        with pytest.raises(ValueError):
            release.publish()
    path.unlink()
    with pytest.raises(ValueError, match="Expected only"):
        release.publish()


@pytest.mark.parametrize("value", [INDEX, None, "sha256:" + "A" * 64, "sha256:abc", INDEX + "\n", 42])
def test_buildx_metadata(release, mocker, value):
    def build(args, check):
        assert check
        metadata = Path(args[args.index("--metadata-file") + 1])
        assert not metadata.exists()
        data = {"containerimage.descriptor": {"mediaType": release.INDEX, "digest": value}}
        metadata.write_text(json.dumps(data))

    mocker.patch("subprocess.run", side_effect=build)
    if value == INDEX:
        assert release.create(["source"], [VERSIONED]) == value
    else:
        with pytest.raises(ValueError, match="Invalid digest"):
            release.create(["source"], [VERSIONED])


def test_only_exact_not_found_permits_tag_creation(release, mocker):
    result = subprocess.CompletedProcess([], 1, stderr=b"ERROR: access denied")
    mocker.patch("subprocess.run", return_value=result)
    with pytest.raises(ValueError, match="access denied"):
        release.inspect(VERSIONED, optional=True)
    result.stderr = f"ERROR: {VERSIONED}: not found\n".encode()
    assert release.inspect(VERSIONED, optional=True) is None


@pytest.fixture
def registry(release, mocker):
    blobs = {}
    descriptors = []
    for arch, letter in zip(release.ARCHES, "ef", strict=True):
        child = "sha256:" + letter * 64
        image = {"mediaType": release.MANIFEST, "digest": child, "platform": {"architecture": arch, "os": "linux"}}
        attestation = {
            "mediaType": release.MANIFEST,
            "digest": "sha256:" + letter * 63 + "0",
            "platform": {"architecture": "unknown", "os": "unknown"},
            "annotations": {"vnd.docker.reference.type": "attestation-manifest", "vnd.docker.reference.digest": child},
        }
        descriptors.extend([image, attestation])
        blobs[release.read_record(arch)] = {"mediaType": release.INDEX, "manifests": [image, attestation]}
        blobs[IMAGE + "@" + attestation["digest"]] = {
            "layers": [
                {
                    "digest": INDEX,
                    "mediaType": "application/vnd.in-toto+json",
                    "annotations": {"in-toto.io/predicate-type": p},
                }
                for p in ["https://spdx.dev/Document", "https://slsa.dev/provenance/v1"]
            ]
        }

    def configs(ref):
        arch = next(arch for arch in release.ARCHES if ref == release.read_record(arch))
        return {
            "architecture": arch,
            "os": "linux",
            "config": {
                "Labels": {
                    "iceberg-schema-evolution.spark-line": "4.1",
                    "iceberg-schema-evolution.python": "3.14",
                    "org.opencontainers.image.revision": release.env["GITHUB_SHA"],
                }
            },
        }

    def inspect(ref, optional=False):
        if optional and ref not in blobs:
            return None
        if "@" in ref:
            return ref.split("@")[1], blobs[ref]
        return blobs[ref]

    def create(sources, refs):
        for ref in refs:
            blobs[ref] = INDEX, {"mediaType": release.INDEX, "manifests": descriptors[::-1]}
        return INDEX

    mocker.patch.object(release, "configs", side_effect=configs)
    mocker.patch.object(release, "inspect", side_effect=inspect)
    mocker.patch.object(release, "create", side_effect=create)
    mocker.patch("subprocess.check_output", return_value="v1.2.3\nv0.3.2\n")
    return blobs


def seed_floating_tags(release, registry, aliases, version):
    """Existing aliases share one index. Buildx returns its configs keyed by platform."""
    manifests = [
        {
            "mediaType": release.MANIFEST,
            "digest": "sha256:" + digit * 64,
            "platform": {"os": "linux", "architecture": arch},
        }
        for arch, digit in zip(release.ARCHES, "12", strict=True)
    ]
    for alias in aliases:
        registry[alias] = PREVIOUS, {"mediaType": release.INDEX, "manifests": manifests}

    original = release.configs.side_effect

    def configs(ref):
        if ref != f"{IMAGE}@{PREVIOUS}":
            return original(ref)
        return {
            f"linux/{arch}": {"architecture": arch, "config": {"Labels": {"org.opencontainers.image.version": version}}}
            for arch in release.ARCHES
        }

    release.configs.side_effect = configs


@pytest.mark.parametrize("existing", [[FLOATING], [MINOR, FLOATING]])
def test_stable_update_checks_shared_index_once_and_verifies_every_alias(release, registry, mocker, existing):
    seed_floating_tags(release, registry, existing, "1.2.2-spark4.1")
    check_releases = mocker.spy(release, "check_releases")
    check_older = mocker.spy(release, "check_older")
    aliases = [VERSIONED, MINOR, FLOATING]

    release.publish()

    check_older.assert_called_once_with(existing[0], PREVIOUS)
    check_releases.assert_called_once_with()
    release.create.assert_called_once_with([release.read_record(arch) for arch in release.ARCHES], aliases)
    for alias in aliases:
        assert registry[alias][0] == INDEX
        release.inspect.assert_any_call(alias)
    assert release.env["GITHUB_OUTPUT"].read_text() == f"digest={INDEX}\n"


def test_partial_write_and_signing_retry(release, registry):
    release.publish()
    assert release.create.call_args.args == (
        [release.read_record(a) for a in release.ARCHES],
        [VERSIONED, MINOR, FLOATING],
    )
    del registry[VERSIONED], registry[MINOR]
    release.publish()
    assert release.create.call_args.args == ([IMAGE + "@" + INDEX], [VERSIONED, MINOR])
    release.publish()  # signing failed after tagging
    assert release.create.call_count == 2
    assert release.env["GITHUB_OUTPUT"].read_text().splitlines() == [f"digest={INDEX}"] * 3


@pytest.mark.parametrize("failure", ["versioned", "newer", "stale", "architecture", "sbom", "provenance", "binding"])
def test_invalid_inputs_never_write_tags(release, registry, failure):
    descriptors = registry[release.read_record("arm64")]["manifests"]
    if failure == "versioned":
        registry[VERSIONED] = PREVIOUS, {"mediaType": release.INDEX, "manifests": descriptors}
    elif failure == "newer":
        subprocess.check_output.return_value = "v1.2.3\nv1.10.0\n"
    elif failure == "stale":
        seed_floating_tags(release, registry, [FLOATING], "1.3.0-spark4.1")
    elif failure == "architecture":
        descriptors[0]["platform"]["architecture"] = "amd64"
    elif failure == "binding":
        descriptors[1]["annotations"]["vnd.docker.reference.digest"] = INDEX
    else:
        registry[IMAGE + "@" + descriptors[1]["digest"]]["layers"].pop(int(failure == "provenance"))
    with pytest.raises(ValueError):
        release.publish()
    release.create.assert_not_called()
    assert not release.env["GITHUB_OUTPUT"].exists()


def test_failed_create_reports_partial_write_without_signing(release, registry):
    create = release.create.side_effect

    def partial(sources, refs):
        create(sources, refs[:1])
        raise subprocess.CalledProcessError(1, "imagetools create")

    release.create.side_effect = partial
    with pytest.raises(subprocess.CalledProcessError):
        release.publish()
    assert not release.env["GITHUB_OUTPUT"].exists()
    summary = release.env["GITHUB_STEP_SUMMARY"].read_text()
    assert f"{VERSIONED} resolves to {INDEX}" in summary
    assert f"{FLOATING} resolves to no tag" in summary
    release.create.side_effect = create
    release.publish()
    assert release.create.call_args.args == ([IMAGE + "@" + INDEX], [MINOR, FLOATING])


def test_wrong_metadata_digest_cannot_reach_signer(release, registry):
    create = release.create.side_effect

    def wrong_digest(sources, refs):
        create(sources, refs)
        return "sha256:" + "f" * 64

    release.create.side_effect = wrong_digest
    with pytest.raises(ValueError, match="Unexpected index"):
        release.publish()
    assert not release.env["GITHUB_OUTPUT"].exists()


def test_duplicate_platform_digest_is_rejected(release, tmp_path):
    path = tmp_path / "records/amd64" / release.filename("amd64")
    path.write_text(json.dumps({**json.loads(path.read_text()), "digest": release.env["DIGEST"]}))
    with pytest.raises(ValueError, match="Duplicate platform digest"):
        release.publish()


def test_missing_metadata_cannot_reach_signer(release, mocker):
    mocker.patch("subprocess.run")
    with pytest.raises(FileNotFoundError):
        release.create(["source"], [VERSIONED])


def test_foreign_labels_rejected_before_tagging(release, registry):
    original = release.configs.side_effect

    def wrong_revision(ref):
        config = original(ref)
        config["config"]["Labels"]["org.opencontainers.image.revision"] = "a" * 40
        return config

    release.configs.side_effect = wrong_revision
    with pytest.raises(ValueError, match="release labels"):
        release.publish()
    release.create.assert_not_called()

"""Guard the two protected image publication stages in release.yaml. Standard library only."""

import hashlib
import json
import re
import subprocess
import sys
import tempfile
from os import environ as env
from pathlib import Path

ARCHES = ("amd64", "arm64")
INDEX = "application/vnd.oci.image.index.v1+json"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"
TOOLS = ("docker", "buildx", "imagetools")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def append(variable, line):
    with Path(env[variable]).open("a") as stream:
        print(line, file=stream)


def summary(message):
    append("GITHUB_STEP_SUMMARY", message + "\n")
    print(message)


def host():
    arch = {"X64": "amd64", "ARM64": "arm64"}.get(env["RUNNER_ARCH"])
    target = env["ARCH"]
    summary(f"Host {env['RUNNER_ARCH']}, target linux/{target}")
    require(arch and target in ARCHES, "Unsupported host or target architecture")
    require(arch == target or env["SINGLE_RUNNER"] == "true", "Unexpected host/target mismatch")
    append("GITHUB_OUTPUT", f"emulate={str(arch != target).lower()}")


def numbers(version):
    return tuple(map(int, version.split(".")))


def preflight():
    version = subprocess.check_output(["docker", "buildx", "version"], text=True).strip()
    summary(f"Buildx on {env['RUNNER_ARCH']}: {version}")
    fields = version.split()
    plugin = fields[1] if len(fields) > 1 else "missing"
    match = re.fullmatch(r"v(\d+\.\d+\.\d+)(?:\+[a-zA-Z0-9.-]+)?", plugin)
    require(match, f"Unrecognised Buildx version {plugin}. Expected stable vMAJOR.MINOR.PATCH")
    require(numbers(match[1]) >= (0, 38, 2), f"Buildx {plugin} is too old. Minimum is v0.38.2")
    help_text = subprocess.check_output([*TOOLS, "create", "--help"], text=True)
    require("--metadata-file" in help_text.split(), "Missing --metadata-file")
    summary("imagetools create supports --metadata-file")
    image = f"{env['REGISTRY']}/{env['IMAGE_NAME']}".lower()
    require(re.fullmatch(r"[a-z0-9][a-z0-9.-]*(?::\d+)?(?:/[a-z0-9][a-z0-9._-]*)+", image), "Invalid repository")
    append("GITHUB_OUTPUT", f"image={image}")


def digest(value):
    require(isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value), f"Invalid digest {value!r}")
    return value


def identity(arch):
    return dict(
        run_id=env["GITHUB_RUN_ID"],
        commit=env["GITHUB_SHA"],
        tag=env["TAG"],
        repository=env["IMAGE"],
        spark=env["SPARK"],
        arch=arch,
    )


def filename(arch):
    return f"digest-spark{env['SPARK']}-{arch}.json"


def record():
    arch = env["ARCH"]
    value = digest(env["DIGEST"])
    summary(f"Spark {env['SPARK']} linux/{arch} pushed {env['IMAGE']}@{value}\n\nProposed tags\n\n{env['TAGS']}")
    tags()
    path = Path(env["RUNNER_TEMP"]) / filename(arch)
    path.write_text(json.dumps({**identity(arch), "digest": value}))


def unique_fields(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "Duplicate JSON field")
    return result


def read_record(arch):
    directory = Path(env["RUNNER_TEMP"]) / "records" / arch
    path = directory / filename(arch)
    require(list(directory.iterdir()) == [path] and path.is_file() and not path.is_symlink(), f"Expected only {path}")
    data = json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
    require(isinstance(data, dict), f"Invalid record {path}")
    value = digest(data.pop("digest", None))
    require(data == identity(arch), f"Foreign or mismatched record {path}")
    return f"{env['IMAGE']}@{value}"


def inspect(ref, *, optional=False):
    """Only an explicit missing tag permits a new write. Never interpret auth or network errors as absence."""
    result = subprocess.run([*TOOLS, "inspect", "--raw", ref], capture_output=True)
    if result.returncode:
        error = result.stderr.decode().strip()
        if optional and error == f"ERROR: {ref}: not found":
            return None
        raise ValueError(f"Cannot inspect {ref}: {error}")
    actual = "sha256:" + hashlib.sha256(result.stdout).hexdigest()
    if "@" in ref:
        require(ref.endswith("@" + actual), f"Digest mismatch for {ref}")
    return actual, json.loads(result.stdout)


def configs(ref):
    return json.loads(subprocess.check_output([*TOOLS, "inspect", "--format", "{{json .Image}}", ref]))


def platform(ref, arch):
    """Bind the one runnable image and both BuildKit predicates to the approved release inputs."""
    _, index = inspect(ref)
    require(index["mediaType"] == INDEX, f"Expected platform index at {ref}")
    manifests = index["manifests"]
    require(len(manifests) == 2, f"Expected one runnable image and its attestation at {ref}")
    for item in manifests:
        digest(item["digest"])
        require(item["mediaType"] == MANIFEST, f"Invalid descriptor at {ref}")
    image, attestation = sorted(manifests, key=lambda item: item["platform"]["os"])
    require(
        image["platform"]["os"] == "linux" and image["platform"]["architecture"] == arch,
        f"Expected linux/{arch} at {ref}",
    )
    config = configs(ref)
    labels = config["config"]["Labels"]
    require(
        config["os"] == "linux"
        and config["architecture"] == arch
        and labels["iceberg-schema-evolution.spark-line"] == env["SPARK"]
        and labels["iceberg-schema-evolution.python"] == env["PYTHON"]
        and labels["org.opencontainers.image.revision"] == env["GITHUB_SHA"],
        f"Wrong platform or release labels at {ref}",
    )
    annotations = attestation["annotations"]
    require(
        attestation["platform"] == {"os": "unknown", "architecture": "unknown"}
        and annotations["vnd.docker.reference.type"] == "attestation-manifest"
        and annotations["vnd.docker.reference.digest"] == image["digest"],
        f"Wrong attestation at {ref}",
    )
    _, manifest = inspect(f"{env['IMAGE']}@{attestation['digest']}")
    require(manifest.get("subject", image)["digest"] == image["digest"], f"Wrong subject at {ref}")
    predicates = set()
    for layer in manifest["layers"]:
        if layer["mediaType"] == "application/vnd.in-toto+json":
            digest(layer["digest"])
            predicates.add(layer["annotations"]["in-toto.io/predicate-type"])
    require(
        "https://spdx.dev/Document" in predicates
        and predicates.intersection({"https://slsa.dev/provenance/v0.2", "https://slsa.dev/provenance/v1"}),
        f"Missing SBOM or provenance at {ref}",
    )
    return manifests


def tags():
    """Independently check metadata-action's output and distinguish immutable tags from floating ones."""
    version = env["TAG"].removeprefix("v")
    require(re.fullmatch(r"\d+\.\d+\.\d+(?:-(?:alpha|beta)\.\d+)?", version), "Invalid release version")
    spark = "spark" + env["SPARK"]
    default = env["DEFAULT_LINE"] == "true"
    fixed = {f"{version}-{spark}"}
    floating = set()
    if default:
        fixed.add(version)
    if "-" not in version:
        major, minor, _ = version.split(".")
        floating.update([f"{major}.{minor}-{spark}", spark])
        if default:
            floating.update([f"{major}.{minor}", "latest"])
            if major != "0":
                floating.add(major)
    refs = env["TAGS"].splitlines()
    require(
        set(refs) == {f"{env['IMAGE']}:{tag}" for tag in fixed | floating} and len(refs) == len(fixed | floating),
        f"Unexpected tags for {version}: {refs}",
    )
    return refs, {f"{env['IMAGE']}:{tag}" for tag in fixed}


def check_releases():
    releases = subprocess.check_output(
        [
            "gh",
            "api",
            "--paginate",
            "repos/{owner}/{repo}/releases",
            "--jq",
            ".[] | select(.draft == false and .prerelease == false) | .tag_name",
        ],
        text=True,
    ).splitlines()
    require(env["TAG"] in releases, f"Missing published release {env['TAG']}")
    for tag in releases:
        require(re.fullmatch(r"v\d+\.\d+\.\d+", tag), f"Unknown stable release {tag}")
        require(numbers(tag[1:]) <= numbers(env["TAG"][1:]), f"Newer release {tag} exists")


def check_older(ref, current):
    # Resolve by digest so a second lookup cannot silently inspect another image.
    images = configs(f"{env['IMAGE']}@{current}")
    require({image["architecture"] for image in images.values()} == set(ARCHES), f"Missing platform evidence for {ref}")
    for image in images.values():
        version = image["config"]["Labels"]["org.opencontainers.image.version"]
        match = re.fullmatch(r"(\d+\.\d+\.\d+)(?:-spark\d+\.\d+)?", version)
        require(match and numbers(match[1]) < numbers(env["TAG"][1:]), f"Refusing to replace {ref} at {version}")


def matches(index, descriptors):
    return index["mediaType"] == INDEX and sorted(index["manifests"], key=lambda d: d["digest"]) == descriptors


def create(sources, refs):
    with tempfile.TemporaryDirectory() as directory:
        metadata = Path(directory) / "index.json"
        args = [arg for ref in refs for arg in ("--tag", ref)]
        subprocess.run([*TOOLS, "create", "--metadata-file", str(metadata), *args, *sources], check=True)
        descriptor = json.loads(metadata.read_bytes(), object_pairs_hook=unique_fields)["containerimage.descriptor"]
        require(descriptor["mediaType"] == INDEX, "Expected index metadata")
        return digest(descriptor["digest"])


def publish():
    refs, fixed = tags()
    sources = {arch: read_record(arch) for arch in ARCHES}
    require(len(set(sources.values())) == len(ARCHES), "Duplicate platform digest")
    summary("Inputs and intended tags\n\n" + "\n\n".join([*sources.values(), *refs]))
    descriptors = sorted([d for arch, ref in sources.items() for d in platform(ref, arch)], key=lambda d: d["digest"])
    existing = None
    pending = []
    older = set()
    for ref in refs:
        found = inspect(ref, optional=True)
        if found:
            current, index = found
            if matches(index, descriptors):
                require(existing in (None, current), f"Conflicting matching indexes at {ref}")
                existing = current
                summary(f"Reusing {ref} at {current}")
                continue
            require(ref not in fixed, f"Conflicting versioned tag {ref} at {current}")
            if current not in older:
                check_older(ref, current)
                older.add(current)
        pending.append(ref)

    if set(pending) - fixed:
        check_releases()
    if pending:
        inputs = [f"{env['IMAGE']}@{existing}"] if existing else list(sources.values())
        summary("Writing " + ", ".join(pending))
        try:
            result = create(inputs, pending)
        except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError):
            # Tag writes are not atomic. Report observed state even when Buildx left no metadata.
            for ref in pending:
                try:
                    found = inspect(ref, optional=True)
                    summary(f"After failed write {ref} resolves to {found[0] if found else 'no tag'}")
                except (OSError, ValueError) as error:
                    summary(f"Could not confirm {ref} after failed write ({error})")
            raise
        require(existing in (None, result), "Copy changed the existing index digest")
        existing = result

    summary(f"Index {env['IMAGE']}@{existing}")
    for ref in refs:
        actual, index = inspect(ref)
        require(actual == existing and matches(index, descriptors), f"Unexpected index for {ref} at {actual}")
    append("GITHUB_OUTPUT", f"digest={existing}")


if __name__ == "__main__":
    try:
        {"host": host, "preflight": preflight, "record": record, "publish": publish}[sys.argv[1]]()
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        sys.exit(f"::error::Image publication stopped: {error}")

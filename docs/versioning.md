# Versions and support matrix

This page answers two questions:

* **Users:** which version of `iceberg-schema-evolution` fits my data platform (Python, Spark, Iceberg)?
* **Maintainers:** how is the matrix defined, tested, and changed?

## Choosing a version

### Your stack doesn't have to match exactly

The tool doesn't run on your cluster. It starts its own local Spark only to validate your DDL, and it reads and writes
your catalog through PyIceberg. "Matching your platform" therefore comes down to three separate questions:

| Question | What decides it | What to do |
|---|---|---|
| Does it validate DDL the way my Spark does? | The **Spark line** (minor version: 3.5, 4.0, 4.1) of the tool's local Spark | Pick the line your platform runs: image tag `-sparkA.B`, or pip extra `[sparkAB]` |
| Can my engines read what it writes? | The **table format version**, not library versions | v1/v2 are written today. Cap it with `--max-format-version` (below) |
| Can I install it into my existing Python environment? | Python version, dependency ranges | Use `pip install ... -c your-constraints.txt`. pip picks the newest compatible release |

Patch versions don't matter (pyspark 3.5.2 and 3.5.7 are the same line). Your Iceberg jar version doesn't matter either:
the tool ships its own runtime jar for local validation.

### Docker (recommended for CI/CD)

```bash
docker pull ghcr.io/OWNER/REPO:X.Y.Z-spark3.5   # validate with Spark 3.5
docker pull ghcr.io/OWNER/REPO:X.Y.Z            # the default (newest) Spark line
```

| Tag | Moves? | Use it for |
|---|---|---|
| `X.Y.Z-sparkA.B` | never | production pipelines (or `@sha256:` digest) |
| `X.Y-sparkA.B` | patch releases of that line | getting fixes automatically |
| `sparkA.B` | every stable release of that line | trying things out |
| `X.Y.Z`, `X.Y`, `X` (from 1.0) | as above, for the default (newest) line | when you don't care which Spark validates |
| `latest` | every stable release | never pin it |
| `X.Y.Z-beta.N[-sparkA.B]` | never | prereleases (see [Testing a new version](#testing-a-new-version-before-it-is-released)) |

Python, PyIceberg, Java and the Debian release (trixie) aren't in the tag: inside the image they are internal. Renovate treats the `-sparkA.B`
suffix as a compatibility axis (like `python:3.12-slim`), so it only proposes updates within your line.

### pip

The tool is a CLI. If you don't need it inside an existing environment, install it in its own:

```bash
uv tool install "iceberg-schema-evolution[spark35]==X.Y.Z"    # or: pipx install ...
```

To install into an environment that already has pyspark (an Airflow worker, a job image), let pip choose:

```bash
pip install iceberg-schema-evolution -c platform-constraints.txt   # newest release compatible with your pins
```

* Without an extra, the tool accepts any supported pyspark (`>=3.5.7,<4.2` today) and keeps the one you have. The
  matching Iceberg runtime jar is chosen at run time from the installed pyspark.
* With an extra (`[spark35]`, `[spark40]`, `[spark41]`), pyspark is pinned to that line.
* An unsupported pyspark (3.4, or a newer line Iceberg ships no runtime for yet) fails before Spark starts, with
  the list of supported lines.

### Check what you have

```console
$ iceberg-schema-evolution --version
iceberg-schema-evolution 0.1.0
  python     3.11.9
  pyspark    3.5.7  (Spark line 3.5: supported)
  iceberg    org.apache.iceberg:iceberg-spark-runtime-3.5_2.12:1.12.0  (local DDL validation)
  pyiceberg  0.12.0  (writes to the target; table format up to v2)
  java       17+ required
  Spark lines of this release: 3.5, 4.0, 4.1 (default 4.1)
```

A Python outside the line's tested range (for example Spark 3.5 on Python 3.12) is reported as an untested
combination. The same line is logged at the start of every run, so it's in your pipeline logs and bug reports.

Every GitHub Release also carries `compatibility.json` (machine-readable) and a compatibility table in its notes.

### Table format compatibility

| Format version | Readable by | Written by this tool |
|---|---|---|
| v1 | every Iceberg reader | yes, if declared |
| v2 | Iceberg 0.12+ readers (all maintained engines). Default for new tables since Iceberg 1.4 | yes, the default |
| v3 | Iceberg 1.8+ readers, engine support varies | no: PyIceberg can't write v3 metadata yet (0.10–0.12) |

* An existing table never changes version unless its schema file declares a higher `'format-version'` **and** you pass
  `--allow-format-upgrade`.
* `--max-format-version N` (Docker: `MAX_FORMAT_VERSION=N`) states what your oldest reader supports. Planning
  then fails if a table would be created or upgraded above N. A new table whose file declares no version is
  created as v2, so with `--max-format-version 1` declare `'format-version'='1'` explicitly.

### Compatibility by release

| Tool | Spark lines (default) | Iceberg runtime | PyIceberg | Python | Image Python per line |
|---|---|---|---|---|---|
| 0.1.x | 3.5, 4.0, **4.1** | 1.12.0 | >=0.10.0,<0.13 | >=3.11 (tested 3.11–3.14) | 3.5: 3.11, 4.0: 3.13, 4.1: 3.14 |

Using a Spark line that's no longer listed? Use the newest release whose row has it. Its `-sparkA.B` image and
pip extra keep working.

## How the matrix is defined

### Policy

1. **One version number.** The tool's SemVer is the only version, the same on PyPI and GHCR. The stack is a
   supported *range*, published as metadata (`--version`, `compatibility.json`, release notes), never in the version.
2. **Spark lines follow Iceberg.** A release supports every Spark line that Apache Iceberg marks *Maintained*
   ([multi-engine support](https://iceberg.apache.org/multi-engine-support/)) and ships a runtime jar for. A pyspark
   line without an Iceberg runtime can't be supported (4.2 and 4.3 today), so the pyspark cap stops at the newest
   line that has one. The newest line is the default.
3. **Python:** every non-EOL Python that the line's pyspark supports, from our floor (3.11) up. CI tests both ends.
4. **PyIceberg and sqlglot:** one range for all lines. It's widened when a new release passes CI, and the floor is
   raised only when a new API is needed or the old end breaks.
5. **Java 17** for every line (Spark 4 requires it; the image ships Temurin 17).

### Single source of truth

`SPARK_LINES` in [`catalogs/local/config.py`](../src/iceberg_schema_evolution/catalogs/local/config.py) lists each
line's Iceberg runtime version, Scala, jar sha256, pyspark range and tested Python versions. Everything else is
derived from it or checked against it:

| Derived | How |
|---|---|
| pyproject extras `spark35`, ... and `[tool.uv] conflicts` | kept in sync by `test_config.py` |
| CI test rows (lowest Python + lowest allowed deps, highest Python + `uv.lock`), e2e and image builds | `python -m iceberg_schema_evolution.compat matrix` / `images` |
| Release images, jar bundles, `compatibility.json`, release notes | `compat images` / `manifest` / `notes` in `release.yaml` |
| Runtime jar selection, `--version` | `select_spark_line()` from the installed pyspark |

`uv.lock` holds one exact, hashed resolution per line (the extras conflict). CI and the Docker image install from it.

### Which change triggers which release

Releases come from conventional commits on `main` (python-semantic-release). A release is only a tag: CI never
commits to `main`. The version is read from the git tag at build time (hatch-vcs): a checkout of `v0.1.0`, `pip install
git+…@v0.1.0` and the PyPI wheel all report 0.1.0; commits after a tag build `0.1.1.devN+g<sha>`. A build without
`.git` (`docker build .`) reports 0.0.0 unless given `--build-arg VERSION=X.Y.Z`. The changelog is the GitHub
Release notes, generated from the commits.

| Change | Commit | Bump |
|---|---|---|
| Upstream patch: pyspark 3.5.7→3.5.8, pyiceberg x.y.1, Iceberg runtime patch; the images' base (`PYTHON_IMAGE` in `compat.py`, e.g. a new Debian release) | `fix(deps):` | patch |
| New Spark line or Python; widened PyIceberg/sqlglot range; new Iceberg minor | `feat(deps):` | minor |
| Dropped Spark line or Python, raised Java minimum, new default line, changes to CLI, env, YAML, exit codes or plan output | `feat(deps)!:` / `BREAKING CHANGE:` | minor on 0.x, major from 1.0 |
| Dev/test dependencies, workflows | `chore(deps):` / `ci:` | none |

Bots that bump runtime dependencies (Renovate, Dependabot) must use `fix(deps)`, or the bump never ships.

[`.github/dependabot.yml`](../.github/dependabot.yml) does this. Every Monday it opens one grouped PR per ecosystem,
skipping releases younger than 7 days (security updates skip that wait):

| Ecosystem | Updates | Commit |
|---|---|---|
| uv, runtime dependencies, direct and transitive | `uv.lock` only (`lockfile-only`: ranges in `pyproject.toml` stay as they are) | `fix(deps):` |
| uv, dev/test groups | `uv.lock` only | `chore(deps):` |
| uv, release tools (`release-tools/uv.lock`: semantic-release, packaging, pip-audit) | that lock only | `chore(deps):` |
| GitHub Actions (workflows, `.github/actions/*`) | SHA pin and its `# vX.Y.Z` comment | `ci:` |
| Docker | literal `FROM` images only; the Dockerfile's ARG base images are not seen | `fix(deps):` |

The release tools are a separate project with their own lock, so their dependency caps never hold back what ships.
The dev/test split relies on Dependabot classifying uv dependency groups as development. If it doesn't, those bumps
also come as `fix(deps):` and cut a patch release: harmless, since nothing that should ship is left out.

Bumped by hand, not by Dependabot: the Spark jar pins, the pyspark/PyIceberg/sqlglot ranges (above), the uv
version (`UV_IMAGE` in the Dockerfile and setup-uv's `version:` in the workflows, kept equal by
`test_workflows.py`), the Dockerfile's `# syntax` image, the images' base (`PYTHON_IMAGE` in `compat.py` and the
Dockerfile default, kept equal by `test_compat.py`) and Trivy (version and sha256 in
`.github/actions/setup-trivy`).

`UV_IMAGE` and the `# syntax` image are pinned by digest. Change the version and the digest together.
`docker buildx imagetools inspect <image>:<version>` prints the digest of the multi-platform index. The `docker` job in
CI fails if a digest is not the version in its tag. `PYTHON_IMAGE` and `JAVA_IMAGE` are not pinned on purpose: every
release pulls their latest security fixes, and nothing would bump a pin.

### Adding or changing a version

The CI matrix only tests; it never publishes. Every release ships one wheel and one image per line.

* **New Spark line** (once Iceberg ships `iceberg-spark-runtime-A.B_2.13`):
  1. Add a `SparkLine` to `SPARK_LINES`, with the sha256 from `shasum -a 256` of the jar on Maven Central.
  2. Add the `sparkAB` extra and its conflict entry in `pyproject.toml`, and raise the base pyspark cap.
  3. Run `uv lock`. CI picks the line up from `SPARK_LINES`; commit as `feat(deps):`. A new default line is `feat(deps)!:`.
* **New Iceberg runtime:** bump `iceberg` and `runtime_sha256` of the lines in `SPARK_LINES` (`fix`/`feat`). A line
  that Iceberg dropped can stay on the last Iceberg release that ships its runtime, until we drop the line.
* **New Python:** append it to `pythons` of the lines whose pyspark supports it, and add the classifier.
* **New PyIceberg / sqlglot:** widen the cap in `pyproject.toml`, then `uv lock --upgrade-package <name>`. The locked
  rows test the newest version and the lowest rows test the floor. The lowest rows lower only direct dependencies,
  plus SQLAlchemy, pinned to pyiceberg's floor (`SQLALCHEMY_FLOOR` in `ci.yaml`): it is transitive, but how it reads
  the local catalog's URI has changed between its minors. Raise it when pyiceberg raises its floor.
* **Dropping a line or Python:** remove it from `SPARK_LINES` and `pyproject.toml`, add the last supporting release
  to the table above, and commit as `feat(deps)!:`.

### Testing a new version before it is released

Push the change to a `beta/<topic>` branch (or `alpha/<topic>`). The release workflow publishes a prerelease:
`X.Y.Z-beta.N` on GitHub, `X.Y.ZbN` on PyPI (pip ignores it unless pinned or `--pre`), and images
`X.Y.Z-beta.N[-sparkA.B]`. No floating tag moves. The person who asked for the version can try it on their platform
before it reaches `main`.

A push that changes nothing outside `.github/` and `release-tools/` (only workflows or release tools, or an empty
commit) doesn't start the release workflow (`paths-ignore`). Start it by hand: `gh workflow run release.yaml --ref beta/<topic>`. Like every release, a
prerelease waits for approval in the `pypi` and `release` environments.

### How a release is published

[`release.yaml`](../.github/workflows/release.yaml) runs the tests, then:

1. semantic-release pushes the tag `vX.Y.Z` (nothing else). There is a release when the branch's next version
   (`semantic-release version --print-tag`) has no tag yet; tags of other branches, such as a `beta/*` prerelease, don't
   count.
2. The wheel, sdist and jar bundles are built from the tag, `SHA256SUMS` is written, a signed build provenance
   attestation is created for all of them, and the files are handed to the publish jobs (workflow artifacts).
3. The GitHub Release is created as a draft with semantic-release's notes plus the compatibility table, the assets are
   uploaded, and only then is it published, as the release job's last step. Assets are never replaced, and with
   Immutable Releases on, nothing about a published release can change.
4. The independent `pypi` approval gates PEP 740 attestations and `uv publish`. The first `release` review
   authorizes `build-image` to push **untagged** platform indexes. Check the release commit, package path and
   runner selection before approving. Each Spark line gets a Linux AMD64 and ARM64 job using the same wheel
   and that line's verified jars. Rejecting this round prevents image pushes.
5. Only after **every** platform succeeds, review the `release` deployments for `publish-image`. Match both
   digests, repository and proposed tags in each line's summaries to the intended release. Approval allows
   one job per line to create aliases and sign the final index. Rejection leaves the platform digests in place
   without new tags or signed image attestations. Keep both approval gates on retries.

The [image publisher](../.github/scripts/release_image.py) checks the release identity, platforms, labels,
SBOM and provenance before writing tags. It verifies the complete descriptor set and digest behind every
alias before signing. BuildKit's per-platform records are unsigned. Verify the signed **index** and release
assets as described in [security.md](security.md#verifying-a-release).

### Image runners and registry

Set runner labels as repository variables before queuing a job. A missing label cannot be fixed inside a step.
Check hosted ARM64 availability, policy and billing before enabling releases in a fork or enterprise installation.

| Variables set | AMD64 and index jobs | ARM64 build | Emulation |
|---|---|---|---|
| Neither | `ubuntu-latest` | `ubuntu-24.04-arm` | Disabled |
| Both | `RUNNER` | `RUNNER_ARM64` | Disabled |
| Only `RUNNER_ARM64` | `ubuntu-latest` | `RUNNER_ARM64` | Disabled |
| Only `RUNNER` | `RUNNER` | `RUNNER` | Pinned QEMU only for a mismatched target |

Use trusted Linux X64 or ARM64 runners with Python 3, Docker and stable Buildx v0.38.2 or newer with
`imagetools create --metadata-file`. Both jobs check the installed client before registry login.
Index jobs also need `gh`. They use `docker buildx imagetools` directly without starting BuildKit or setting up QEMU.
Unexpected architectures stop the build.

Dependabot does not update the binfmt or BuildKit image inputs. Before changing a digest, review the upstream
release and inspect the index by digest for both Linux architectures. Update the BuildKit pin in
[CI](../.github/workflows/ci.yaml) and [release](../.github/workflows/release.yaml) together, then recheck
the SBOM and provenance layout. Leave QEMU image and Buildx binary caching off. Use a fresh builder per platform job.
Keep layer cache imports and exports disabled so the hash checks and Debian upgrade run on each build.

The default destination is `ghcr.io/<owner>/<repo>` in lowercase with `GITHUB_TOKEN`. To redirect it, use
`IMAGE_REGISTRY`, `IMAGE_NAME` and the `IMAGE_REGISTRY_USERNAME` and `IMAGE_REGISTRY_PASSWORD` secrets.
Restrict package writers to trusted publishers. Workflow concurrency serializes releases here, but registry
tag writes are separate operations and another writer can race them.

### Recovering a release

- **Tag created, GitHub Release missing or draft.** Rerun the failed jobs on the same commit with
  `gh run rerun <run-id> --failed`. The release job recreates a leftover draft and finishes the upload.
  A later commit never resumes an older tag.
- **Published GitHub Release, failed platform.** Rerun failed jobs in the original run. The failed row replaces
  its own `digest-sparkA.B-<arch>` artifact, preserving successful siblings. No index job starts until all pass.
  A full rerun can report no release needed. Never recreate a published release or replace its assets.
- **Partial tags or signing failure.** Inspect the summaries and rerun only failed jobs in that run. A matching
  index is reused by digest, remaining aliases are completed and signing is retried. A conflicting versioned
  tag, missing evidence, newer stable release before a floating update or newer floating alias requires
  investigation. Stop and compare original artifacts, registry references and release history. Never force a
  versioned tag, move aliases backwards or rebuild a published version in place.
- **Rejected or abandoned after a push.** Treat untagged platform indexes as unpublished even though
  public packages may be pulled by digest. Retain them for retries.

### Untagged versions in GHCR

Expect six untagged platform indexes per release with the current matrix (three Spark lines × two
architectures). Retries and abandoned runs can leave more. The final index for each Spark line references
the image and attestation manifests from both platform indexes directly. GHCR can also list those child
manifests as untagged. **Never bulk-delete untagged versions.** Removing a child can break a published image.

The workflow never deletes registry objects. Retain untagged versions by default. For manual cleanup,
consider only an exact platform index digest from the `build-image` job summary and its matching
`digest-sparkA.B-<arch>` artifact. Confirm that no published index or pending retry needs it and obtain
approval for that exact reference. If the evidence is missing or inconsistent, keep the version.

### Rehearsing and measuring image publishing

Test stable upgrades locally with a loopback registry and two successive patch versions. Check that the
floating aliases advance together, the older versioned tags retain their digest and a retry reuses the new
index. Record both digests in the PR. The beta rehearsal below leaves floating aliases untouched.

Before merging changes to the split publisher, rehearse in a separately authorized disposable fork.
Keep all rehearsal edits out of upstream. Never dispatch production for benchmarking.

1. Compare `git ls-remote --tags --refs <url> 'v*'` for upstream and the fork, including object IDs. Resolve
   missing or conflicting baseline tags. Enable immutable releases and Actions in the fork. Check reviewers
   and the branch policy on `release`, runner labels and package and attestation permissions.
2. Use the fork token and a unique `ghcr.io/<fork-owner>/<test-package>` destination. Check the expanded
   name and remote. Disable `publish-pypi` with `if: ${{ false }}` in the fork alone and verify the skip.
   Use no upstream or PyPI credentials. On `beta/docker-rehearsal`, a release-eligible `fix:` change to a
   harmless test outside `.github/` should publish an immutable beta release before image approval.
3. Use separate betas to deny each round. For recovery, fail one row immediately after artifact upload
   on attempt one only. Rerun failed jobs, verify replacement of only that record and unchanged release
   assets. Exercise partial tagging and failed signing. Verify no prerelease moves a floating tag.
4. Save the first hosted ARM64 Buildx summary even on failure. Check native QEMU skips, the single-runner
   fallback pin and disabled helper caches. Inspect each alias with `docker buildx imagetools inspect --raw "$REF"`
   and verify it with `gh attestation verify "oci://$REF" --repo "$REPO" --signer-workflow "$REPO/.github/workflows/release.yaml"`
   using the fork repository. Confirm the stable scanner can select both platforms on the next routine release.
5. Report run links and sample counts. Compare at least three comparable hosted runs with the 358 s baseline
   median (three releases). Measure from the first image runner log through final cleanup, including queue
   gaps, transfers and signing. Subtract only documented intervening approval waits for active time.
   Report wall time, approvals, queues, summed runner minutes and CI Docker times separately. The proposed
   median goal of 180 s is a measurement target only. Investigate regressions before rollout.

For rollback, restore the combined publisher from [#24](https://github.com/marknorkin/iceberg-schema-evolution/pull/24)
for future releases. Keep its QEMU and Buildx settings and carry over the BuildKit digest pin.

### Upstream canary

[`upstream-canary.yaml`](../.github/workflows/upstream-canary.yaml) runs weekly and keeps a single issue
labelled `upstream-canary` up to date. It reports newer Iceberg runtimes per line, a newer release of the jars
every line shares (sqlite-jdbc, which no other report or bot tracks), new Spark lines that Iceberg ships a runtime
for, and PyIceberg/sqlglot releases beyond our caps. It also runs the suite on the newest PyIceberg and sqlglot,
ignoring the caps; green means the cap can be widened. And it runs `pip-audit` over `uv.lock`, so an advisory
published against an unchanged lock still opens the issue.

### Dependency audit

[`dependency-audit.yaml`](../.github/workflows/dependency-audit.yaml) runs `pip-audit` over `uv.lock` for each Spark
line, in two scopes: runtime (`--no-dev`, what the wheel and images ship) and all groups (plus the dev and test tools),
and over `release-tools/uv.lock` (the release and audit tools), which fails like the all-groups scope.

| Where | When it audits | What fails it |
|---|---|---|
| `ci.yaml` on a PR (part of `ci-ok`) | only if the PR changes a `uv.lock` (root or `release-tools`) or `dependency-audit.yaml` | any advisory |
| `ci.yaml` in a release | always | a runtime advisory; dev/test ones are only reported |
| `upstream-canary.yaml`, weekly | always | any advisory (opens the canary issue) |

An advisory that doesn't apply goes into `PIP_AUDIT_ARGS` in the workflow as `--ignore-vuln <ID>`, with the reason.

## Alternatives considered

| Option | Pros | Cons |
|---|---|---|
| **Tool SemVer; every Iceberg-maintained Spark line per release, chosen at run time; one image per line (chosen)** | Users match the one axis that matters (Spark line), and the matrix follows what Iceberg already defines. One wheel, one lock. pip and Renovate handle selection automatically | Bounded CI matrix (6 test rows, 3 e2e, 3 images) and a jar table to maintain. The same tool version can validate slightly differently per line, contained by running the full suite on each line and by "diff only what is declared" |
| One pinned stack per release (the setup before the first release) | Simplest, fully deterministic | Users on another Spark can neither validate with their parser nor co-install with their pyspark. Python 3.12+ was blocked until the whole tool moved to Spark 4 |
| Stack in the version or tag (`0.1.0-py3.11-spark4.1-pyiceberg0.12.0`) | Self-describing | PyPI can't express it (one wheel per version; local `+...` versions are rejected). In SemVer, `-...` marks a prerelease, so it sorts *below* `0.1.0`. Images multiply N×M×K. Python and PyIceberg inside the image don't matter to users. `latest` becomes ambiguous |
| Maintenance branch per Spark line (`0.4.x` = 3.5, `main` = 4.x) | No run-time jar selection | Every fix needs backporting; users on older lines get features late or never |
| Bring your own Spark only (pyspark not a dependency) | Never conflicts with a platform's pyspark | Install fails without pyspark; worse for Docker and pipx users; untested combinations |

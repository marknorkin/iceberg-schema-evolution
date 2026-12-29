# syntax=docker/dockerfile:1.29.0@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
###############################################################################
# Schema Evolution CLI for Apache Iceberg: runner image
#
# The image is self-contained: Python, the CLI wheel, its locked dependencies,
# a Temurin 17 JRE and the pinned Spark jars. At runtime it needs no access to
# PyPI, Maven or apt: only to your catalog DB and object store.
#
# Two inputs can come from outside the build through BuildKit named contexts.
# Each one has a fallback that builds it from this checkout:
#
#   dist  the CLI wheel (*.whl)    fallback: `uv build --wheel` from source
#   jars  the Spark jars (*.jar)   fallback: fetched and sha256-verified by
#                                  `python -m iceberg_schema_evolution.jars`
#
# One image per supported Spark line (docs/versioning.md): SPARK_LINE picks the
# pyspark extra from uv.lock and the matching Iceberg runtime jar. Release CI
# passes PYTHON_IMAGE too: the newest Python tested for that line.
#
# ── Build ──────────────────────────────────────────────────────────────────
#
#   # From source (contributors, forks): needs PyPI + Maven Central or mirrors, and deb.debian.org
#   docker build -t schema-evolution:local .                          # default Spark line
#   docker build --build-arg SPARK_LINE=3.5 \
#     --build-arg PYTHON_IMAGE=python:3.11-slim-trixie -t schema-evolution:spark3.5 .
#
#   # Release CI: reuse the exact wheel published to PyPI and the jars fetched once
#   docker buildx build \
#     --build-context dist=./dist \
#     --build-context jars=./jars/spark3.5 \
#     --build-arg SPARK_LINE=3.5 \
#     -t ghcr.io/<owner>/<image>:X.Y.Z-spark3.5 .
#
#   # A published version, or jars your security team has vetted
#   pip download iceberg-schema-evolution==X.Y.Z --no-deps -d ./dist
#   docker buildx build --build-context dist=./dist --build-context jars=./approved-jars .
#
#   # Corporate mirrors: passed as BuildKit secrets, so they never land in a
#   # layer, the image history or an ARG. Credentials may be embedded in the URL.
#   echo "https://user:token@nexus.example.com/repository/pypi/simple" > pypi_index_url
#   echo "https://user:token@nexus.example.com/repository/maven"       > maven_repo_url
#   docker build \
#     --secret id=pypi_index_url,src=pypi_index_url \
#     --secret id=maven_repo_url,src=maven_repo_url \
#     --build-arg PYTHON_IMAGE=registry.example.com/python:3.11-slim-trixie \
#     --build-arg JAVA_IMAGE=registry.example.com/eclipse-temurin:17-jre \
#     --build-arg UV_IMAGE=registry.example.com/astral-sh/uv:0.13.10 \
#     -t schema-evolution:local .
#
# ── Run ────────────────────────────────────────────────────────────────────
#
#   docker run --rm -t \
#     -v "$(pwd)/schemas:/schemas:ro" \
#     -e TARGET_CATALOG_NAME=my_catalog \
#     -e JDBC_URI=postgresql+psycopg2://host.docker.internal:5432/iceberg \
#     -e WAREHOUSE=s3a://bucket/warehouse \
#     -e S3_ENDPOINT=http://host.docker.internal:9000 \
#     -e S3_ACCESS_KEY -e S3_SECRET_KEY \
#     -e DB_USER -e DB_PASSWORD \
#     schema-evolution:local                       # MODE=dry-run by default
#
#   docker run --rm ... -e MODE=apply -e ALLOW_DROPS=true schema-evolution:local
#   docker run --rm schema-evolution:local --help  # flags go straight to the CLI
#   docker run --rm -it schema-evolution:local bash
#
# Secrets: `-e NAME` copies them from your shell; *_FILE variants (DB_PASSWORD_FILE, ...) read Docker/K8S
# secret files. See docker-entrypoint.sh for every supported environment variable.
###############################################################################

# Base images are ARGs so that enterprises can point them at a registry mirror.
# PYTHON_IMAGE: python:<ver>-slim-trixie (Debian 13, current stable), on the newest Python tested for the Spark line
# (`compat images`, python_image): 3.5 -> 3.11, 4.0 -> 3.13, 4.1 -> 3.14.
ARG PYTHON_IMAGE=python:3.14-slim-trixie
ARG JAVA_IMAGE=eclipse-temurin:17-jre
# The build tools (UV_IMAGE and the `# syntax` image on line 1) are pinned by digest: bump the version and the digest
# together. PYTHON_IMAGE and JAVA_IMAGE float on purpose, so that every release ships their latest security fixes.
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f
# Spark line of the image: one of SPARK_LINES in catalogs/local/config.py. Default: the newest.
ARG SPARK_LINE=4.1

FROM ${UV_IMAGE} AS uv

# ---------------------------------------------------------------------------
# Fallback for `dist`: build the wheel from this checkout
# ---------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS wheel-build
# The version comes from git tags (hatch-vcs), and the build context has no .git: pass e.g.
# --build-arg VERSION=0.1.0. Without it the wheel is 0.0.0. Releases use the `dist` context and ignore this.
ARG VERSION=
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /src
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN --mount=type=secret,id=pypi_index_url,required=false \
    if [ -s /run/secrets/pypi_index_url ]; then export UV_DEFAULT_INDEX="$(cat /run/secrets/pypi_index_url)"; fi && \
    if [ -n "${VERSION}" ]; then export SETUPTOOLS_SCM_PRETEND_VERSION="${VERSION}"; fi && \
    uv build --wheel --out-dir /out

# Overridable with: --build-context dist=<dir containing the .whl>
FROM scratch AS dist
COPY --from=wheel-build /out/*.whl /

# ---------------------------------------------------------------------------
# Builder: a venv with the locked dependencies plus the CLI wheel
# ---------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS builder
ARG SPARK_LINE
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_NO_CACHE=1
# --without-pip: uv installs into it, so the venv needs no pip (nor, on 3.11, the setuptools venv would add).
RUN python -m venv --without-pip /opt/venv

# Dependencies come from uv.lock (exact versions + hashes), not from re-resolving
# the version ranges in the wheel metadata, so the image is reproducible. The extra (spark35, spark40, ...) selects
# the Spark line's resolution in the lock.
RUN --mount=type=bind,source=pyproject.toml,target=/src/pyproject.toml \
    --mount=type=bind,source=uv.lock,target=/src/uv.lock \
    --mount=type=secret,id=pypi_index_url,required=false \
    if [ -s /run/secrets/pypi_index_url ]; then export UV_DEFAULT_INDEX="$(cat /run/secrets/pypi_index_url)"; fi && \
    cd /src && \
    uv export --frozen --no-dev --no-emit-project --extra "spark$(echo "${SPARK_LINE}" | tr -d .)" \
        --format requirements-txt -o /tmp/requirements.txt && \
    uv pip install --python /opt/venv/bin/python --require-hashes -r /tmp/requirements.txt && \
    rm /tmp/requirements.txt

RUN --mount=type=bind,from=dist,target=/dist \
    set -e; \
    count=$(ls /dist/*.whl 2>/dev/null | wc -l); \
    if [ "$count" -ne 1 ]; then echo "expected exactly one wheel in the dist context, found $count" >&2; exit 1; fi; \
    uv pip install --python /opt/venv/bin/python --no-deps /dist/*.whl

# ---------------------------------------------------------------------------
# Fallback for `jars`: fetch the pinned Spark jars, sha256-verified
# ---------------------------------------------------------------------------
FROM builder AS jars-fetch
ARG SPARK_LINE
RUN --mount=type=secret,id=maven_repo_url,required=false \
    if [ -s /run/secrets/maven_repo_url ]; then export MAVEN_REPO_URL="$(cat /run/secrets/maven_repo_url)"; fi && \
    /opt/venv/bin/python -m iceberg_schema_evolution.jars fetch --dest /jars --spark-line "${SPARK_LINE}"

# Overridable with: --build-context jars=<dir containing the .jar files>
FROM scratch AS jars
COPY --from=jars-fetch /jars/ /

FROM ${JAVA_IMAGE} AS java

# ---------------------------------------------------------------------------
# Runtime
# ---------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime
ARG SPARK_LINE

# Debian security fixes published after the base image was built. `apt-get upgrade` only upgrades installed packages
# (it installs none), from the base image's own apt sources, anonymously. So a release ships every Debian fix there is,
# without waiting for the upstream python:*-slim-trixie rebuild. Needs deb.debian.org at build time; behind a firewall,
# point PYTHON_IMAGE at an internal copy of the base whose apt sources name your mirror. CI and release builds use no
# layer cache, so this always runs; for a local rebuild that picks up new fixes, pass --no-cache (or --pull).
RUN apt-get update && \
    DEBIAN_FRONTEND=noninteractive apt-get -y upgrade && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

LABEL org.opencontainers.image.title="iceberg-schema-evolution" \
      org.opencontainers.image.description="Declarative schema evolution CLI for Apache Iceberg" \
      org.opencontainers.image.licenses="Apache-2.0" \
      iceberg-schema-evolution.spark-line="${SPARK_LINE}"

# Temurin JRE: same distribution as .sdkmanrc and CI, same path on amd64 and arm64.
ENV JAVA_HOME=/opt/java/openjdk
COPY --from=java /opt/java/openjdk /opt/java/openjdk

COPY --from=builder /opt/venv /opt/venv

# The jars are checked against the manifest at startup (missing jar = clear error).
# --chmod: a supplied jars context may hold owner-only files; any UID must be able to read them.
ENV SCHEMA_EVOLUTION_JARS_DIR=/opt/schema-evolution/jars
COPY --chmod=0755 --from=jars / /opt/schema-evolution/jars/

# TERM: Rich renders colours in `docker logs` / K8S log viewers. For plain text: TERM=dumb or NO_COLOR=1.
# SPARK_LOCAL_IP: the Spark session is local-only. This avoids a hostname lookup that fails in
#   sandboxes where the container's hostname doesn't resolve.
ENV PATH="/opt/venv/bin:/opt/java/openjdk/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TERM=xterm-256color \
    SPARK_LOCAL_IP=127.0.0.1

# ---- Runtime configuration (all overridable; see docker-entrypoint.sh) ----
ENV MODE="dry-run" \
    DDL_FORMAT="yaml" \
    ALLOW_DROPS="false" \
    LOG_LEVEL="INFO" \
    SCHEMAS_DIR="/schemas" \
    S3_REGION="us-east-1"

# Non-root (UID 1000). /etc/passwd is group-0 writable so that the entrypoint can add an entry for another UID
# (README.md, "Container user"). Nothing is written to $HOME.
# No package installer at runtime: the base image's pip (and on python:3.11 its setuptools and wheel) is removed, so
# its vendored copies of urllib3, msgpack, setuptools and the like don't ship (or show up in scans). Nothing at
# runtime installs packages; to extend the image, install with uv into /opt/venv (`uv pip install --python
# /opt/venv/bin/python ...`) in a derived build.
# A PYTHON_IMAGE without pip skips the uninstall.
RUN if /usr/local/bin/python -m pip --version >/dev/null 2>&1; then \
        /usr/local/bin/python -m pip uninstall --yes --no-input --disable-pip-version-check setuptools wheel pip; \
    fi && \
    groupadd --gid 1000 app && \
    useradd --uid 1000 --gid app --shell /bin/bash --create-home app && \
    mkdir -p /schemas && chown app:app /schemas && \
    chgrp 0 /etc/passwd && chmod g+w /etc/passwd

COPY --chmod=0755 docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

USER 1000:1000
WORKDIR /home/app
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]

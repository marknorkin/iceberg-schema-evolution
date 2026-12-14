"""
Download the Spark jars this tool needs, verified against the sha256 pins in the manifest.

Used to pre-bake jars into the Docker image and to prepare a jars directory for air-gapped
installs. Point SCHEMA_EVOLUTION_JARS_DIR at the result and Spark won't resolve anything over
the network.

    python -m iceberg_schema_evolution.jars fetch --dest ./jars [--spark-line 3.5] [--repo URL]
    python -m iceberg_schema_evolution.jars list [--spark-line 3.5]

Each supported Spark line has its own Iceberg runtime jar. `fetch` defaults to the line of the installed
pyspark; `list` defaults to every line.

The repository defaults to $MAVEN_REPO_URL, then Maven Central. Any mirror that serves the
standard Maven layout works (Nexus, Artifactory, CodeArtifact, ...). Credentials may be
embedded in the URL (https://user:token@host/path); they are never printed.
"""

import argparse
import base64
import hashlib
import http.client
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from pathlib import Path

from iceberg_schema_evolution.catalogs.local.config import (
    CONFIG,
    SPARK_LINES,
    MavenJar,
    UnsupportedSparkError,
    find_spark_line,
    select_spark_line,
)

MAVEN_CENTRAL_URL = "https://repo1.maven.org/maven2"
MAVEN_REPO_URL_ENV = "MAVEN_REPO_URL"
_CHUNK = 1024 * 1024
# Transient failures (429, 5xx, dropped connections) are retried with exponential backoff: 2s, 4s.
_ATTEMPTS = 3
_BACKOFF_SECONDS = 2.0
_sleep = time.sleep  # patched in tests


class JarError(RuntimeError):
    pass


def resolve_repo_url(repo_url: str | None = None) -> str:
    return (repo_url or os.environ.get(MAVEN_REPO_URL_ENV) or MAVEN_CENTRAL_URL).rstrip("/")


def redact_url(url: str) -> str:
    """Strip user:password@ from a URL so it can be logged."""
    parts = urllib.parse.urlsplit(url)
    if parts.username is None and parts.password is None:
        return url
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    return urllib.parse.urlunsplit((parts.scheme, f"***@{host}", parts.path, parts.query, parts.fragment))


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _build_request(url: str) -> urllib.request.Request:
    """Request for url with any user:password@ moved into a Basic auth header."""
    parts = urllib.parse.urlsplit(url)
    if parts.username is None:
        return urllib.request.Request(url)
    host = (parts.hostname or "") + (f":{parts.port}" if parts.port else "")
    clean_url = urllib.parse.urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))
    user = urllib.parse.unquote(parts.username)
    password = urllib.parse.unquote(parts.password or "")
    request = urllib.request.Request(clean_url)
    # Sent preemptively: many mirrors answer 404 rather than 401 to anonymous requests.
    # "Unredirected" so the credentials are not forwarded if the mirror redirects elsewhere (e.g. a CDN).
    request.add_unredirected_header(
        "Authorization", "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
    )
    return request


def _open_url(url: str):
    return urllib.request.urlopen(_build_request(url), timeout=120)  # noqa: S310 - scheme checked in fetch_jars


def _is_transient(error: BaseException) -> bool:
    """Errors worth retrying. 404/401/403 and other 4xx won't change on retry, so they fail at once."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code == 429 or error.code >= 500
    # URLError: DNS/connect failures; HTTPException: e.g. IncompleteRead on a truncated body.
    return isinstance(error, (urllib.error.URLError, http.client.HTTPException, TimeoutError, ConnectionError))


def _download(url: str, target: Path, label: str) -> None:
    """Stream url into target, retrying transient errors on http(s). Each attempt rewrites target from scratch."""
    attempts = _ATTEMPTS if urllib.parse.urlsplit(url).scheme in ("http", "https") else 1
    for attempt in range(1, attempts + 1):
        try:
            with target.open("wb") as out, _open_url(url) as response:
                for chunk in iter(lambda: response.read(_CHUNK), b""):
                    out.write(chunk)
            return
        except Exception as e:
            if attempt == attempts or not _is_transient(e):
                raise JarError(f"Failed to download {label} from {redact_url(url)}: {e}") from e
            delay = _BACKOFF_SECONDS * 2 ** (attempt - 1)
            print(f"  attempt {attempt}/{attempts} failed ({e}); retrying in {delay:g}s", file=sys.stderr)
            _sleep(delay)


def verify_jar(path: Path, jar: MavenJar) -> None:
    actual = _sha256_of(path)
    if actual != jar.sha256:
        raise JarError(f"sha256 mismatch for {jar.file_name}: expected {jar.sha256}, got {actual}")


def all_jars() -> list[MavenJar]:
    """The jars of every supported Spark line, without duplicates (sqlite-jdbc is shared)."""
    return list(dict.fromkeys(jar for line in SPARK_LINES for jar in line.jars))


def jars_for_line(spark_line: str | None) -> tuple[MavenJar, ...]:
    """Jars of the given Spark line ("3.5"), or of the installed pyspark's line when None."""
    if spark_line is None:
        try:
            return select_spark_line().jars
        except UnsupportedSparkError as e:
            raise JarError(f"{e} Pass --spark-line to choose a line explicitly.") from e
    line = find_spark_line(spark_line)
    if line is None:
        raise JarError(
            f"Unsupported Spark line {spark_line}; supported: {', '.join(line.spark for line in SPARK_LINES)}"
        )
    return line.jars


def fetch_jars(dest: Path, repo_url: str | None = None, jars: Iterable[MavenJar] | None = None) -> list[Path]:
    """
    Download each jar into dest and verify its sha256. Jars already present with the right
    checksum are skipped, so the call is idempotent. jars defaults to the installed pyspark's line.
    """
    if jars is None:
        jars = jars_for_line(None)
    base = resolve_repo_url(repo_url)
    if urllib.parse.urlsplit(base).scheme not in ("http", "https", "file"):
        raise JarError(f"Unsupported repository URL scheme: {redact_url(base)}")

    dest.mkdir(parents=True, exist_ok=True)
    fetched = []
    for jar in jars:
        target = dest / jar.file_name
        if target.exists():
            try:
                verify_jar(target, jar)
                print(f"✓ {jar.file_name} (already present)")
                fetched.append(target)
                continue
            except JarError:
                target.unlink()

        url = f"{base}/{jar.repo_path()}"
        print(f"↓ {jar.coordinate} from {redact_url(base)}")
        fd, tmp_name = tempfile.mkstemp(dir=dest, prefix=f".{jar.file_name}.")
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            _download(url, tmp_path, jar.coordinate)
            verify_jar(tmp_path, jar)
            # mkstemp creates 0600 files; jars must be readable by whichever user runs Spark.
            tmp_path.chmod(0o644)
            tmp_path.replace(target)
        except BaseException:
            # BaseException too: Ctrl-C or SystemExit mid-download must not leave a partial file behind.
            tmp_path.unlink(missing_ok=True)
            raise
        print(f"✓ {jar.file_name} (sha256 verified)")
        fetched.append(target)
    return fetched


def resolve_local_jars(jars_dir: Path, jars: Iterable[MavenJar]) -> list[Path]:
    """
    Return the given jars (one Spark line's) from jars_dir. The dir may hold jars of other lines too.
    Raises if any is missing, so Spark never falls back silently.
    """
    paths = [jars_dir / jar.file_name for jar in jars]
    missing = [p.name for p in paths if not p.is_file()]
    if missing:
        raise JarError(
            f"{CONFIG.spark.JARS_DIR_ENV}={jars_dir} is missing: {', '.join(missing)}. "
            "Run `python -m iceberg_schema_evolution.jars fetch --dest <dir>` with the pyspark you run "
            "(or --spark-line X.Y) to populate it."
        )
    return paths


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m iceberg_schema_evolution.jars",
        description="Download the pinned Spark jars for offline / air-gapped use.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    fetch = sub.add_parser("fetch", help="Download and sha256-verify the jars into a directory")
    fetch.add_argument("--dest", required=True, type=Path, help="Target directory")
    fetch.add_argument(
        "--repo",
        default=None,
        help=f"Maven repository base URL (default: ${MAVEN_REPO_URL_ENV}, then {MAVEN_CENTRAL_URL})",
    )
    lines = ", ".join(line.spark for line in SPARK_LINES)
    fetch.add_argument("--spark-line", default=None, help=f"Spark line ({lines}). Default: the installed pyspark's")
    list_cmd = sub.add_parser("list", help="Print the pinned jars as '<sha256>  <file name>' (SHA256SUMS format)")
    list_cmd.add_argument("--spark-line", default=None, help=f"Spark line ({lines}). Default: every line")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        if args.command == "list":
            for jar in all_jars() if args.spark_line is None else jars_for_line(args.spark_line):
                print(f"{jar.sha256}  {jar.file_name}")
            return 0
        fetch_jars(args.dest, args.repo, jars_for_line(args.spark_line))
    except JarError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

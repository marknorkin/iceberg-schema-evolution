"""
Download the Spark jars this tool needs, verified against the sha256 pins in the manifest.

Used three ways:
- by the CLI on a pip install (cached_jars): downloaded on first use into a private per-user cache
  ($XDG_CACHE_HOME or ~/.cache, then iceberg-schema-evolution/jars/<line>) and re-checked on every run;
- to pre-bake jars into the Docker image, and to prepare a jars directory for air-gapped installs. Point
  SCHEMA_EVOLUTION_JARS_DIR at the result and the CLI downloads nothing.

    python -m iceberg_schema_evolution.jars fetch --dest ./jars [--spark-line 3.5] [--repo URL]
    python -m iceberg_schema_evolution.jars list [--spark-line 3.5]
    python -m iceberg_schema_evolution.jars packages [--spark-line 3.5]

Each supported Spark line has its own Iceberg runtime jar. `fetch` and `packages` default to the line of the
installed pyspark; `list` defaults to every line. `packages` prints the line's Maven coordinates for the
unverified Ivy opt-in (--spark-conf spark.jars.packages=...).

The repository defaults to $MAVEN_REPO_URL, then Maven Central. Any mirror that serves the
standard Maven layout works (Nexus, Artifactory, CodeArtifact, ...). Credentials may be
embedded in the URL (https://user:token@host/path); they are never printed.

Proxies come from http_proxy/https_proxy/no_proxy (urllib reads them), a custom CA from SSL_CERT_FILE.
Transient failures (rate limiting, 5xx, dropped connections) are retried for a few minutes (see _ATTEMPTS).
Keep this module (and config.py, which it imports) standard-library only.
"""

import argparse
import base64
import email.utils
import hashlib
import http.client
import logging
import os
import random
import secrets
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows: no advisory locks; concurrent fetches still never expose a partial jar (see fetch_jars)
    fcntl = None

from iceberg_schema_evolution.catalogs.local.config import (
    CONFIG,
    SPARK_LINES,
    MavenJar,
    SparkLine,
    UnsupportedSparkError,
    find_spark_line,
    select_spark_line,
)

MAVEN_CENTRAL_URL = "https://repo1.maven.org/maven2"
MAVEN_REPO_URL_ENV = "MAVEN_REPO_URL"
CACHE_DIR_NAME = "iceberg-schema-evolution"
_CHUNK = 1024 * 1024
# Retry policy for transient failures (429, 5xx, dropped connections). Many CI jobs fetch from Maven Central at
# once and it answers 429 for a while, so: up to 6 attempts, with exponential backoff and "equal" jitter between
# them. Retry n waits a random time in [ceiling/2, ceiling], ceiling = 4s * 2^(n-1) capped at 60s (4, 8, 16, 32,
# 60): 1 to 2 minutes of waiting in all, and the jitter keeps parallel jobs from retrying in lockstep. A 429 or 503
# with a valid Retry-After header (seconds or HTTP-date) waits what the server asks when that is longer, capped at
# 60s too, so at most 5 minutes of waiting in all. The backoff stays the floor: "Retry-After: 0" or a past date must
# not turn the retries into a burst.
# A 404 is retried up to twice (_NOT_FOUND_ATTEMPTS), each retry with a random query parameter (_cache_busted):
# Maven Central's CDN has answered 404 for a jar that exists and that other jobs of the same run downloaded (release
# runs 49404555150 and 50147618521), and a plain retry 4 s later got the same cached 404. A URL the CDN hasn't seen
# goes to the origin, which serves the jar, or a real 404. Maven Central and mirrors (Nexus, Artifactory) ignore the
# parameter. A 404 that is real (a missing artifact, a wrong mirror URL, or a mirror that answers 404 to a refused
# login) costs two short waits (6 to 12 s) before the same error.
_ATTEMPTS = 6
_BACKOFF_BASE_SECONDS = 4.0
_MAX_DELAY_SECONDS = 60.0
_RETRY_AFTER_CODES = (429, 503)
_NOT_FOUND_ATTEMPTS = 3
_CACHE_BUSTER_PARAM = "cache-bust"
# Attempts when the server can't be reached at all (DNS, connection refused, unreachable) on the CLI's first run:
# that is usually a host without network access, and the user should hear so in seconds, not after the whole budget
# above, which is tuned for CI jobs that Maven Central rate-limits. `jars fetch` keeps the full budget.
INTERACTIVE_UNREACHABLE_ATTEMPTS = 2
# Not following a symlink when opening a jar; O_NONBLOCK so that opening a FIFO in its place fails the regular-file
# check instead of blocking. Both 0 where the platform lacks them.
_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
_sleep = time.sleep  # patched in tests
_uniform = random.uniform  # patched in tests
_token = lambda: secrets.token_hex(8)  # noqa: E731 - patched in tests


logger = logging.getLogger(__name__)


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
    """sha256 of a regular file. A symlink (not followed), a directory or a FIFO in its place raises JarError."""
    try:
        fd = os.open(path, _OPEN_FLAGS)
    except OSError as e:  # ELOOP for a symlink
        raise JarError(f"{path} could not be opened as a regular file: {e}") from e
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise JarError(f"{path} is not a regular file")
        digest = hashlib.sha256()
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


def _is_transient(error: BaseException, not_found: int = 1) -> bool:
    """
    Errors worth retrying: 429, 5xx, network errors, and a 404 while fewer than _NOT_FOUND_ATTEMPTS have been seen
    (not_found counts the 404s so far, this one included; a CDN edge can answer 404 for a jar that exists; policy above
    _ATTEMPTS). 401/403 and other 4xx won't change on retry, so they fail at once.
    """
    if isinstance(error, urllib.error.HTTPError):
        if error.code == 404:
            return not_found < _NOT_FOUND_ATTEMPTS
        return error.code == 429 or error.code >= 500
    # URLError: DNS/connect failures; HTTPException: e.g. IncompleteRead on a truncated body.
    return isinstance(error, (urllib.error.URLError, http.client.HTTPException, TimeoutError, ConnectionError))


def _now() -> datetime:  # patched in tests
    return datetime.now(UTC)


def _parse_retry_after(value: str | None) -> float | None:
    """Seconds to wait from a Retry-After value (delta-seconds or HTTP-date), or None if missing or invalid."""
    if value is None:
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except Exception:  # any unparsable date (e.g. OverflowError on a huge zone) means "no hint"
        return None
    if when.tzinfo is None:  # "-0000" zone: RFC 5322 says UTC
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - _now()).total_seconds())


def _retry_delay(error: BaseException, attempt: int) -> tuple[float, str]:
    """
    Seconds to wait after failed attempt number `attempt` (1-based), and where that number came from: the jittered
    backoff, or a server's Retry-After when it asks for longer.
    """
    ceiling = min(_BACKOFF_BASE_SECONDS * 2 ** (attempt - 1), _MAX_DELAY_SECONDS)
    backoff = _uniform(ceiling / 2, ceiling)
    if isinstance(error, urllib.error.HTTPError) and error.code in _RETRY_AFTER_CODES and error.headers is not None:
        retry_after = _parse_retry_after(error.headers.get("Retry-After"))
        if retry_after is not None and retry_after > backoff:
            return min(retry_after, _MAX_DELAY_SECONDS), "Retry-After"
    return backoff, "backoff"


def _unreachable(error: BaseException) -> bool:
    """The request never got an HTTP answer: urlopen wraps DNS and connect failures in a URLError (not HTTPError)."""
    return isinstance(error, urllib.error.URLError) and not isinstance(error, urllib.error.HTTPError)


def _cache_busted(url: str) -> str:
    """url with a random query parameter, so that a CDN can't answer from a cached response (e.g. a stale 404)."""
    parts = urllib.parse.urlsplit(url)
    param = f"{_CACHE_BUSTER_PARAM}={_token()}"
    query = f"{parts.query}&{param}" if parts.query else param
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def _download(url: str, target: Path, label: str, unreachable_attempts: int | None = None) -> None:
    """
    Stream url into target, retrying transient errors on http(s) (policy above _ATTEMPTS). unreachable_attempts, when
    given, caps the attempts while every failure so far is a server that can't be reached (_unreachable).
    Each attempt rewrites target from scratch.
    """
    attempts = _ATTEMPTS if urllib.parse.urlsplit(url).scheme in ("http", "https") else 1
    only_unreachable = True
    not_found = 0
    request_url = url
    for attempt in range(1, attempts + 1):
        try:
            with target.open("wb") as out, _open_url(request_url) as response:
                for chunk in iter(lambda: response.read(_CHUNK), b""):
                    out.write(chunk)
            return
        except Exception as e:
            only_unreachable = only_unreachable and _unreachable(e)
            gave_up = unreachable_attempts is not None and only_unreachable and attempt >= unreachable_attempts
            is_404 = isinstance(e, urllib.error.HTTPError) and e.code == 404
            not_found += is_404
            if attempt == attempts or gave_up or not _is_transient(e, not_found):
                raise JarError(f"Failed to download {label} from {redact_url(url)}: {e}") from e
            delay, source = _retry_delay(e, attempt)
            if is_404:  # the next request (and any after it) bypasses the CDN's cached response
                request_url = _cache_busted(url)
                source += ", next request bypasses caches"
            limit = min(attempts, unreachable_attempts) if unreachable_attempts and only_unreachable else attempts
            if not_found == attempt:  # only 404s so far: the run gives up after _NOT_FOUND_ATTEMPTS of them
                limit = min(limit, _NOT_FOUND_ATTEMPTS)
            print(f"  attempt {attempt}/{limit} failed ({e}); retrying in {delay:.1f}s ({source})", file=sys.stderr)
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


def fetch_jars(
    dest: Path,
    repo_url: str | None = None,
    jars: Iterable[MavenJar] | None = None,
    report: Callable[[str], None] = print,
    unreachable_attempts: int | None = None,
) -> list[Path]:
    """
    Download each jar into dest and verify its sha256. Jars already present with the right
    checksum are skipped, so the call is idempotent. jars defaults to the installed pyspark's line.
    Anything else under a jar's name (wrong content, a symlink) is replaced by the verified download. Each jar is
    downloaded to a temp file and renamed into place once verified, so a jar file is never partial or unverified,
    even with concurrent fetches into the same dest. report receives the progress lines. unreachable_attempts caps the
    attempts against a server that can't be reached at all (default: the full retry budget).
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
        if target.is_symlink() or target.exists():
            try:
                verify_jar(target, jar)
                report(f"✓ {jar.file_name} (already present)")
                fetched.append(target)
                continue
            except JarError:
                try:
                    target.unlink()
                except OSError as e:  # e.g. a directory of that name
                    raise JarError(f"Cannot replace {target}: {e}") from e

        url = f"{base}/{jar.repo_path()}"
        report(f"↓ {jar.coordinate} from {redact_url(base)}")
        fd, tmp_name = tempfile.mkstemp(dir=dest, prefix=f".{jar.file_name}.")
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            _download(url, tmp_path, jar.coordinate, unreachable_attempts)
            verify_jar(tmp_path, jar)
            # mkstemp creates 0600 files; jars must be readable by whichever user runs Spark.
            tmp_path.chmod(0o644)
            tmp_path.replace(target)
        except BaseException:
            # BaseException too: Ctrl-C or SystemExit mid-download must not leave a partial file behind.
            tmp_path.unlink(missing_ok=True)
            raise
        report(f"✓ {jar.file_name} (sha256 verified)")
        fetched.append(target)
    return fetched


def cache_root() -> Path:
    """
    Where cached_jars keeps the jars: $XDG_CACHE_HOME/iceberg-schema-evolution/jars, or ~/.cache/... when the variable
    is unset or not an absolute path (the XDG spec says to ignore a relative one).
    """
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg and os.path.isabs(xdg) else Path.home() / ".cache"
    return base / CACHE_DIR_NAME / "jars"


def _private_dir(path: Path) -> None:
    """
    Create path (mode 0700) or accept an existing one only if it is a real directory (not a symlink) owned by this
    user; tighten it to 0700 when it is group- or world-accessible.
    """
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        raise JarError(f"{path} must be a directory, not a symlink or a file: remove it and run again")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise JarError(f"{path} belongs to another user (uid {st.st_uid}): remove it or set XDG_CACHE_HOME")
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(path, 0o700)


def _private_cache_dir(spark_line: str) -> Path:
    """The line's cache dir, every level from iceberg-schema-evolution/ down private to this user (_private_dir)."""
    root = cache_root()
    base = root.parent.parent  # $XDG_CACHE_HOME or ~/.cache: the user's own, left as it is if it exists
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = base
    for part in (*root.relative_to(base).parts, spark_line):
        path = path / part
        _private_dir(path)
    return path


@contextmanager
def _locked(directory: Path) -> Generator[None, None, None]:
    """Exclusive advisory lock on directory/.lock (flock, released on close; a no-op without fcntl)."""
    fd = os.open(directory / ".lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _verified(path: Path, jar: MavenJar) -> bool:
    try:
        verify_jar(path, jar)
    except JarError:
        return False
    return True


def cached_jars(line: SparkLine, repo_url: str | None = None) -> list[Path]:
    """
    The line's jars from the per-user cache (cache_root()/<line>), each one's sha256 checked on every call. A missing
    or wrong jar is downloaded (from repo_url, $MAVEN_REPO_URL or Maven Central) and verified, under a lock so that
    concurrent runs download it once. Raises JarError when that fails (e.g. offline before the first download, after
    one retry: INTERACTIVE_UNREACHABLE_ATTEMPTS).
    """
    dest = _private_cache_dir(line.spark)
    paths = [dest / jar.file_name for jar in line.jars]
    # Without the lock: a jar file only ever appears by an atomic rename of a verified download.
    if all(_verified(path, jar) for path, jar in zip(paths, line.jars, strict=True)):
        logger.debug(f"Spark jars for Spark {line.spark}: sha256 verified in {dest}")
        return paths
    with _locked(dest):
        try:
            return fetch_jars(
                dest, repo_url, line.jars, report=logger.info, unreachable_attempts=INTERACTIVE_UNREACHABLE_ATTEMPTS
            )
        except JarError as e:
            raise JarError(
                f"{e}\nThe Spark jars for Spark {line.spark} could not be put into the cache {dest}. A pip install "
                f"downloads them on its first run, from ${MAVEN_REPO_URL_ENV} (a mirror) or Maven Central, and runs "
                "offline after that. Without network access, fetch them on a connected host "
                f"(`python -m iceberg_schema_evolution.jars fetch --dest DIR --spark-line {line.spark}`), copy DIR "
                f"over and set {CONFIG.spark.JARS_DIR_ENV}=DIR."
            ) from e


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
    packages = sub.add_parser(
        "packages",
        help="Print the line's Maven coordinates, for the unverified Ivy opt-in --spark-conf spark.jars.packages=...",
    )
    packages.add_argument("--spark-line", default=None, help=f"Spark line ({lines}). Default: the installed pyspark's")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        if args.command == "list":
            for jar in all_jars() if args.spark_line is None else jars_for_line(args.spark_line):
                print(f"{jar.sha256}  {jar.file_name}")
            return 0
        if args.command == "packages":
            print(",".join(jar.coordinate for jar in jars_for_line(args.spark_line)))
            return 0
        fetch_jars(args.dest, args.repo, jars_for_line(args.spark_line))
    except JarError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

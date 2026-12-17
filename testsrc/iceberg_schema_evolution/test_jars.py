import base64
import email.message
import email.utils
import hashlib
import http.client
import io
import logging
import os
import stat
import threading
import time
import urllib.error
from datetime import UTC, datetime, timedelta

import pytest

from iceberg_schema_evolution import jars
from iceberg_schema_evolution.catalogs.local.config import SPARK_LINES, SQLITE_JDBC_JAR, MavenJar, SparkLine

CONTENT = b"fake jar bytes"


def _jar(content: bytes = CONTENT) -> MavenJar:
    return MavenJar(
        group="org.example.tools", artifact="thing", version="1.2.3", sha256=hashlib.sha256(content).hexdigest()
    )


def _publish(repo, jar: MavenJar, content: bytes = CONTENT) -> None:
    path = repo / jar.repo_path()
    path.parent.mkdir(parents=True)
    path.write_bytes(content)


@pytest.mark.parametrize("line", SPARK_LINES, ids=lambda line: line.spark)
def test_each_line_pins_its_runtime_and_the_shared_sqlite_jar(line):
    assert line.packages == ",".join(j.coordinate for j in line.jars)
    assert line.jars == (line.runtime_jar, SQLITE_JDBC_JAR)
    assert line.runtime_jar.artifact == f"iceberg-spark-runtime-{line.spark}_{line.scala}"
    assert all(len(j.sha256) == 64 for j in line.jars)


def test_all_jars_lists_each_jar_once():
    # Runtime of the first line, the shared sqlite jar, then the other runtimes.
    others = [line.runtime_jar for line in SPARK_LINES[1:]]
    assert jars.all_jars() == [SPARK_LINES[0].runtime_jar, SQLITE_JDBC_JAR, *others]


def test_jars_for_line(monkeypatch):
    assert jars.jars_for_line("3.5") == SPARK_LINES[0].jars
    with pytest.raises(jars.JarError, match="Unsupported Spark line 3.4"):
        jars.jars_for_line("3.4")
    monkeypatch.setattr("iceberg_schema_evolution.catalogs.local.config.installed_pyspark_version", lambda: "4.0.1")
    assert jars.jars_for_line(None) == next(line for line in SPARK_LINES if line.spark == "4.0").jars
    monkeypatch.setattr("iceberg_schema_evolution.catalogs.local.config.installed_pyspark_version", lambda: "3.3.0")
    with pytest.raises(jars.JarError, match="--spark-line"):
        jars.jars_for_line(None)


def test_repo_path_uses_standard_maven_layout():
    assert _jar().repo_path() == "org/example/tools/thing/1.2.3/thing-1.2.3.jar"


def test_resolve_repo_url_precedence(monkeypatch):
    monkeypatch.delenv(jars.MAVEN_REPO_URL_ENV, raising=False)
    assert jars.resolve_repo_url() == jars.MAVEN_CENTRAL_URL
    monkeypatch.setenv(jars.MAVEN_REPO_URL_ENV, "https://mirror.example.com/maven/")
    assert jars.resolve_repo_url() == "https://mirror.example.com/maven"
    assert jars.resolve_repo_url("https://explicit.example.com") == "https://explicit.example.com"


def test_redact_url_hides_credentials():
    assert jars.redact_url("https://user:tok@host.example.com:8443/m2") == "https://***@host.example.com:8443/m2"
    assert jars.redact_url("https://host.example.com/m2") == "https://host.example.com/m2"


def test_build_request_moves_credentials_into_unredirected_header():
    request = jars._build_request("https://us%40er:p%3Ass@host.example.com/m2/a.jar")
    assert request.full_url == "https://host.example.com/m2/a.jar"
    expected = "Basic " + base64.b64encode(b"us@er:p:ss").decode()
    assert request.unredirected_hdrs["Authorization"] == expected


def test_fetch_downloads_and_verifies(tmp_path):
    repo, dest, jar = tmp_path / "repo", tmp_path / "out", _jar()
    _publish(repo, jar)

    paths = jars.fetch_jars(dest, repo.as_uri(), [jar])

    assert paths == [dest / jar.file_name]
    assert paths[0].read_bytes() == CONTENT
    assert paths[0].stat().st_mode & 0o777 == 0o644  # readable by any UID that runs Spark
    assert [p.name for p in dest.iterdir()] == [jar.file_name]  # no temp files left behind


def test_fetch_is_idempotent_and_replaces_corrupt_files(tmp_path):
    repo, dest, jar = tmp_path / "repo", tmp_path / "out", _jar()
    _publish(repo, jar)
    dest.mkdir()
    (dest / jar.file_name).write_bytes(b"corrupt")

    jars.fetch_jars(dest, repo.as_uri(), [jar])
    jars.fetch_jars(dest, repo.as_uri(), [jar])

    assert (dest / jar.file_name).read_bytes() == CONTENT


def test_fetch_rejects_checksum_mismatch(tmp_path):
    repo, dest, jar = tmp_path / "repo", tmp_path / "out", _jar()
    _publish(repo, jar, content=b"tampered")

    with pytest.raises(jars.JarError, match="sha256 mismatch"):
        jars.fetch_jars(dest, repo.as_uri(), [jar])
    assert list(dest.iterdir()) == []


def test_fetch_reports_missing_artifact(tmp_path):
    with pytest.raises(jars.JarError, match="Failed to download"):
        jars.fetch_jars(tmp_path / "out", (tmp_path / "empty").as_uri(), [_jar()])


def test_fetch_rejects_unsupported_scheme(tmp_path):
    with pytest.raises(jars.JarError, match="Unsupported"):
        jars.fetch_jars(tmp_path, "ftp://example.com/m2", [_jar()])


HTTPS_REPO = "https://repo.example.com/m2"
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def _http_error(code: int, retry_after: str | None = None, msg: str = "boom") -> urllib.error.HTTPError:
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError(HTTPS_REPO, code, msg, headers, None)


class _TruncatedResponse(io.BytesIO):
    """Serves a partial body, then fails the way http.client does when the connection drops mid-stream."""

    def read(self, size=-1):
        data = super().read(size)
        if not data:
            raise http.client.IncompleteRead(b"")
        return data


@pytest.fixture
def fake_http(monkeypatch):
    """
    Patch the network: each call to _open_url consumes the next scripted outcome (exception or bytes body).
    Sleeps are recorded, not slept; the jitter picks the top of its range (state["jitter"] can change that);
    the clock is frozen at NOW.
    """
    state = {
        "outcomes": [],
        "calls": 0,
        "urls": [],
        "sleeps": [],
        "jitter_ranges": [],
        "jitter": lambda low, high: high,
    }
    tokens = iter(f"t{n}" for n in range(1, 100))

    def open_url(url):
        state["calls"] += 1
        state["urls"].append(url)
        outcome = state["outcomes"].pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome if isinstance(outcome, io.BytesIO) else io.BytesIO(outcome)

    def uniform(low, high):
        state["jitter_ranges"].append((low, high))
        return state["jitter"](low, high)

    monkeypatch.setattr(jars, "_open_url", open_url)
    monkeypatch.setattr(jars, "_sleep", state["sleeps"].append)
    monkeypatch.setattr(jars, "_uniform", uniform)
    monkeypatch.setattr(jars, "_now", lambda: NOW)
    monkeypatch.setattr(jars, "_token", lambda: next(tokens))
    return state


def _transient_errors() -> list[BaseException]:
    return [
        _http_error(503),
        _http_error(429),
        urllib.error.URLError("connection refused"),
        _http_error(500),
        TimeoutError("read timed out"),
    ]


def test_fetch_retries_transient_errors_with_capped_exponential_backoff(tmp_path, fake_http):
    fake_http["outcomes"] = [*_transient_errors(), CONTENT]

    jars.fetch_jars(tmp_path, HTTPS_REPO, [_jar()])

    assert jars._ATTEMPTS == 6
    assert fake_http["calls"] == 6
    # Ceilings 4 * 2^(n-1), the last one capped at 60s; each delay is drawn from [ceiling/2, ceiling].
    assert fake_http["jitter_ranges"] == [(2.0, 4.0), (4.0, 8.0), (8.0, 16.0), (16.0, 32.0), (30.0, 60.0)]
    assert fake_http["sleeps"] == [4.0, 8.0, 16.0, 32.0, 60.0]
    assert (tmp_path / _jar().file_name).read_bytes() == CONTENT


def test_fetch_backoff_lower_bound(tmp_path, fake_http):
    fake_http["outcomes"] = [*_transient_errors(), CONTENT]
    fake_http["jitter"] = lambda low, high: low

    jars.fetch_jars(tmp_path, HTTPS_REPO, [_jar()])

    assert fake_http["sleeps"] == [2.0, 4.0, 8.0, 16.0, 30.0]


def test_backoff_is_jittered_within_its_range_and_capped():
    error = urllib.error.URLError("connection reset")
    for attempt, (low, high) in enumerate([(2, 4), (4, 8), (8, 16), (16, 32), (30, 60), (30, 60), (30, 60)], 1):
        delays = {jars._retry_delay(error, attempt)[0] for _ in range(50)}
        assert all(low <= d <= high for d in delays)
        assert len(delays) > 1  # actually random, so parallel jobs spread out


def _in(seconds: float) -> str:
    return email.utils.format_datetime(NOW + timedelta(seconds=seconds), usegmt=True)


@pytest.mark.parametrize(
    ("retry_after", "expected"),
    [
        pytest.param("7", 7.0, id="seconds"),
        pytest.param(" 12 ", 12.0, id="seconds-with-spaces"),
        pytest.param("0", 4.0, id="zero-keeps-the-backoff"),
        pytest.param("3600", 60.0, id="seconds-capped"),
        pytest.param(_in(25), 25.0, id="http-date"),
        pytest.param(_in(900), 60.0, id="http-date-capped"),
        pytest.param(_in(-30), 4.0, id="http-date-in-the-past-keeps-the-backoff"),
        pytest.param("2", 4.0, id="shorter-than-the-backoff-keeps-the-backoff"),
        pytest.param("Fri, 02 Jan 2026 03:04:35 -0000", 30.0, id="http-date-no-zone"),
        pytest.param("soon", 4.0, id="garbage-falls-back-to-backoff"),
        pytest.param("-5", 4.0, id="negative-falls-back-to-backoff"),
        pytest.param("1.5", 4.0, id="fraction-falls-back-to-backoff"),
        pytest.param("", 4.0, id="empty-falls-back-to-backoff"),
        # parsedate_to_datetime raises OverflowError for this zone on Python 3.11-3.12, ValueError on 3.13+
        pytest.param("Fri, 02 Jan 2026 03:04:35 +99999999999999999999", 4.0, id="overflowing-zone-falls-back"),
    ],
)
@pytest.mark.parametrize("code", [429, 503])
def test_fetch_honors_retry_after(tmp_path, fake_http, code, retry_after, expected):
    fake_http["outcomes"] = [_http_error(code, retry_after), CONTENT]

    jars.fetch_jars(tmp_path, HTTPS_REPO, [_jar()])

    assert fake_http["calls"] == 2
    assert fake_http["sleeps"] == [expected]


def test_fetch_ignores_retry_after_on_other_errors(tmp_path, fake_http):
    fake_http["outcomes"] = [_http_error(500, "45"), _http_error(429), CONTENT]  # second: 429 without Retry-After

    jars.fetch_jars(tmp_path, HTTPS_REPO, [_jar()])

    assert fake_http["sleeps"] == [4.0, 8.0]


def test_fetch_logs_each_retry(tmp_path, fake_http, capsys):
    fake_http["outcomes"] = [_http_error(429, "7", msg="Too Many Requests"), _http_error(502), CONTENT]
    fake_http["jitter"] = lambda low, high: 6.27

    jars.fetch_jars(tmp_path, HTTPS_REPO, [_jar()])

    err = capsys.readouterr().err.splitlines()
    assert err == [
        "  attempt 1/6 failed (HTTP Error 429: Too Many Requests); retrying in 7.0s (Retry-After)",
        "  attempt 2/6 failed (HTTP Error 502: boom); retrying in 6.3s (backoff)",
    ]


def test_fetch_retry_rewrites_truncated_download_from_scratch(tmp_path, fake_http):
    fake_http["outcomes"] = [_TruncatedResponse(CONTENT[:4]), CONTENT]

    jars.fetch_jars(tmp_path, HTTPS_REPO, [_jar()])

    assert (tmp_path / _jar().file_name).read_bytes() == CONTENT


@pytest.mark.parametrize("code", [400, 401, 403, 410])
def test_fetch_does_not_retry_client_errors(tmp_path, fake_http, code):
    fake_http["outcomes"] = [_http_error(code, retry_after="5")]

    with pytest.raises(jars.JarError, match=f"HTTP Error {code}"):
        jars.fetch_jars(tmp_path, HTTPS_REPO, [_jar()])
    assert fake_http["calls"] == 1
    assert fake_http["sleeps"] == []
    assert list(tmp_path.iterdir()) == []


JAR_URL = f"{HTTPS_REPO}/org/example/tools/thing/1.2.3/thing-1.2.3.jar"


def test_fetch_retries_a_404_past_the_cdn_cache(tmp_path, fake_http):
    """
    Maven Central's CDN has answered 404 for a jar that exists, and a plain retry got the same cached 404 (release
    runs 49404555150, 50147618521). The retry asks for a URL the CDN hasn't cached.
    """
    fake_http["outcomes"] = [_http_error(404, msg="Not Found"), CONTENT]

    jars.fetch_jars(tmp_path, HTTPS_REPO, [_jar()])

    assert fake_http["urls"] == [JAR_URL, f"{JAR_URL}?cache-bust=t1"]
    assert fake_http["sleeps"] == [4.0]
    assert (tmp_path / _jar().file_name).read_bytes() == CONTENT


def test_each_404_retry_uses_a_fresh_cache_buster(tmp_path, fake_http, capsys):
    """A fixed buster could be cached too (another job may have asked for it during the bad window)."""
    fake_http["outcomes"] = [_http_error(404, msg="Not Found")] * 2 + [CONTENT]

    jars.fetch_jars(tmp_path, HTTPS_REPO, [_jar()])

    assert fake_http["urls"] == [JAR_URL, f"{JAR_URL}?cache-bust=t1", f"{JAR_URL}?cache-bust=t2"]
    assert capsys.readouterr().err.splitlines() == [
        "  attempt 1/3 failed (HTTP Error 404: Not Found); retrying in 4.0s (backoff, next request bypasses caches)",
        "  attempt 2/3 failed (HTTP Error 404: Not Found); retrying in 8.0s (backoff, next request bypasses caches)",
    ]


def test_fetch_gives_up_after_the_third_404(tmp_path, fake_http):
    """A real 404 (missing artifact, wrong mirror URL, a mirror's refused login) costs two short waits, no more."""
    fake_http["outcomes"] = [_http_error(404, msg="Not Found")] * 3

    with pytest.raises(jars.JarError, match="HTTP Error 404") as raised:
        jars.fetch_jars(tmp_path, HTTPS_REPO, [_jar()])
    assert fake_http["calls"] == jars._NOT_FOUND_ATTEMPTS == 3
    assert fake_http["sleeps"] == [4.0, 8.0]
    assert "cache-bust" not in str(raised.value)  # the error names the jar's URL, not the last busted one
    assert list(tmp_path.iterdir()) == []


def test_404s_are_counted_apart_from_other_errors(tmp_path, fake_http, capsys):
    """Errors before a CDN 404 don't use up the 404 retries. Busting starts after a 404; a 429 then keeps that URL."""
    fake_http["outcomes"] = [_http_error(503), _http_error(404), _http_error(429), CONTENT]

    jars.fetch_jars(tmp_path, HTTPS_REPO, [_jar()])

    # Not only 404s: the full budget applies, and the counter says so.
    assert [line.split(" failed")[0] for line in capsys.readouterr().err.splitlines()] == [
        "  attempt 1/6",
        "  attempt 2/6",
        "  attempt 3/6",
    ]

    assert fake_http["urls"] == [JAR_URL, JAR_URL, f"{JAR_URL}?cache-bust=t1", f"{JAR_URL}?cache-bust=t1"]


def test_cache_buster_keeps_an_existing_query_and_the_credentials():
    url = jars._cache_busted("https://u:p@mirror.example.com/m2/a.jar?token=x")
    parts = jars.urllib.parse.urlsplit(url)
    assert (parts.username, parts.password, parts.path) == ("u", "p", "/m2/a.jar")
    assert parts.query.startswith("token=x&cache-bust=") and len(parts.query) == len("token=x&cache-bust=") + 16


def test_fetch_gives_up_after_max_attempts_and_cleans_up(tmp_path, fake_http):
    fake_http["outcomes"] = [_http_error(503)] * jars._ATTEMPTS

    with pytest.raises(jars.JarError, match="HTTP Error 503"):
        jars.fetch_jars(tmp_path, HTTPS_REPO, [_jar()])
    assert fake_http["calls"] == jars._ATTEMPTS
    assert len(fake_http["sleeps"]) == jars._ATTEMPTS - 1  # no sleep after the last attempt
    assert list(tmp_path.iterdir()) == []


def test_fetch_cleans_up_temp_file_on_interrupt(tmp_path, fake_http):
    fake_http["outcomes"] = [KeyboardInterrupt()]

    with pytest.raises(KeyboardInterrupt):
        jars.fetch_jars(tmp_path, HTTPS_REPO, [_jar()])
    assert list(tmp_path.iterdir()) == []


def test_resolve_local_jars(tmp_path):
    jar = _jar()
    with pytest.raises(jars.JarError, match=jar.file_name):
        jars.resolve_local_jars(tmp_path, [jar])
    (tmp_path / jar.file_name).write_bytes(CONTENT)
    assert jars.resolve_local_jars(tmp_path, [jar]) == [tmp_path / jar.file_name]


def test_main_list_prints_sha256sums(capsys):
    assert jars.main(["list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == [f"{j.sha256}  {j.file_name}" for j in jars.all_jars()]

    assert jars.main(["list", "--spark-line", "3.5"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == [f"{j.sha256}  {j.file_name}" for j in SPARK_LINES[0].jars]

    assert jars.main(["list", "--spark-line", "9.9"]) == 1
    assert "Unsupported Spark line 9.9" in capsys.readouterr().err


def test_main_fetch_returns_error_code_on_failure(tmp_path, capsys):
    rc = jars.main(["fetch", "--dest", str(tmp_path / "out"), "--repo", (tmp_path / "empty").as_uri()])
    assert rc == 1
    assert "ERROR" in capsys.readouterr().err


def test_main_fetch_success(tmp_path, monkeypatch):
    repo, jar = tmp_path / "repo", _jar()
    _publish(repo, jar)
    real_fetch = jars.fetch_jars
    requested = []

    def fake_fetch(dest, repo_url, line_jars):
        requested.append(line_jars)
        return real_fetch(dest, repo_url, [jar])

    monkeypatch.setattr(jars, "fetch_jars", fake_fetch)

    assert jars.main(["fetch", "--dest", str(tmp_path / "out"), "--repo", repo.as_uri(), "--spark-line", "4.1"]) == 0
    assert requested == [SPARK_LINES[-1].jars]
    assert (tmp_path / "out" / jar.file_name).read_bytes() == CONTENT


def test_main_packages_prints_the_line_coordinates(capsys, monkeypatch):
    assert jars.main(["packages", "--spark-line", "3.5"]) == 0
    assert capsys.readouterr().out == SPARK_LINES[0].packages + "\n"
    monkeypatch.setattr("iceberg_schema_evolution.catalogs.local.config.installed_pyspark_version", lambda: "4.0.2")
    assert jars.main(["packages"]) == 0
    assert capsys.readouterr().out == SPARK_LINES[1].packages + "\n"


def test_fetch_replaces_a_symlink_instead_of_following_it(tmp_path):
    repo, dest, jar = tmp_path / "repo", tmp_path / "out", _jar()
    _publish(repo, jar)
    elsewhere = tmp_path / "elsewhere.jar"
    elsewhere.write_bytes(CONTENT)  # the right content: still not accepted through a link
    dest.mkdir()
    (dest / jar.file_name).symlink_to(elsewhere)

    jars.fetch_jars(dest, repo.as_uri(), [jar])

    assert not (dest / jar.file_name).is_symlink()
    assert (dest / jar.file_name).read_bytes() == CONTENT
    assert elsewhere.read_bytes() == CONTENT


def test_verify_rejects_a_fifo_without_blocking(tmp_path):
    fifo = tmp_path / "x.jar"
    os.mkfifo(fifo)
    with pytest.raises(jars.JarError, match="not a regular file"):
        jars.verify_jar(fifo, _jar())


# --- The per-user cache (cached_jars): the CLI's default source of jars on a pip install ---


def _line(*jar_list: MavenJar, spark: str = "9.9") -> SparkLine:
    """A SparkLine whose jars are jar_list (SparkLine.jars is a property, so the fake is a stand-in object)."""

    class _FakeLine:
        pass

    line = _FakeLine()
    line.spark = spark
    line.jars = tuple(jar_list)
    return line


@pytest.fixture
def cache(tmp_path, monkeypatch, fake_http):
    """XDG_CACHE_HOME in tmp_path, the network patched (fake_http) and one fake line with two jars."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv(jars.MAVEN_REPO_URL_ENV, raising=False)
    a = MavenJar("org.example", "a", "1", hashlib.sha256(b"jar a").hexdigest())
    b = MavenJar("org.example", "b", "1", hashlib.sha256(b"jar b").hexdigest())
    return {
        "line": _line(a, b),
        "dir": tmp_path / "xdg" / "iceberg-schema-evolution" / "jars" / "9.9",
        "a": a,
        "b": b,
        "http": fake_http,
    }


def test_cache_root_follows_xdg_cache_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert jars.cache_root() == tmp_path / "xdg" / "iceberg-schema-evolution" / "jars"
    monkeypatch.setenv("XDG_CACHE_HOME", "relative/cache")  # ignored, as the XDG spec says
    assert jars.cache_root() == tmp_path / "home" / ".cache" / "iceberg-schema-evolution" / "jars"
    monkeypatch.delenv("XDG_CACHE_HOME")
    assert jars.cache_root() == tmp_path / "home" / ".cache" / "iceberg-schema-evolution" / "jars"


def test_cache_miss_downloads_verified_jars_into_private_dirs(cache, caplog):
    cache["http"]["outcomes"] = [b"jar a", b"jar b"]

    with caplog.at_level(logging.INFO, logger="iceberg_schema_evolution.jars"):
        paths = jars.cached_jars(cache["line"])

    assert paths == [cache["dir"] / "a-1.jar", cache["dir"] / "b-1.jar"]
    assert [p.read_bytes() for p in paths] == [b"jar a", b"jar b"]
    assert cache["http"]["calls"] == 2
    for level in (cache["dir"], cache["dir"].parent, cache["dir"].parent.parent):
        assert stat.S_IMODE(level.stat().st_mode) == 0o700, level
    assert any("org.example:a:1" in m and m.startswith("↓") for m in caplog.messages)


def test_cache_hit_rechecks_the_hash_without_the_network(cache):
    cache["http"]["outcomes"] = [b"jar a", b"jar b"]
    first = jars.cached_jars(cache["line"])
    cache["http"]["outcomes"] = [urllib.error.URLError("offline")] * 100

    assert jars.cached_jars(cache["line"]) == first
    assert cache["http"]["calls"] == 2  # no request after the first fetch: works offline


def test_cache_hit_reads_every_jar_on_every_run(cache, monkeypatch):
    cache["http"]["outcomes"] = [b"jar a", b"jar b"]
    jars.cached_jars(cache["line"])
    hashed = []
    real = jars._sha256_of
    monkeypatch.setattr(jars, "_sha256_of", lambda path: hashed.append(path.name) or real(path))

    jars.cached_jars(cache["line"])

    assert hashed == ["a-1.jar", "b-1.jar"]


def test_a_corrupted_cached_jar_is_downloaded_again(cache):
    cache["http"]["outcomes"] = [b"jar a", b"jar b"]
    jars.cached_jars(cache["line"])
    (cache["dir"] / "b-1.jar").write_bytes(b"tampered")
    cache["http"]["outcomes"] = [b"jar b"]

    paths = jars.cached_jars(cache["line"])

    assert paths[1].read_bytes() == b"jar b"
    assert cache["http"]["calls"] == 3  # only b again


def test_a_tampered_download_never_lands_in_the_cache(cache):
    cache["http"]["outcomes"] = [b"jar a", b"evil b"]

    with pytest.raises(jars.JarError, match="sha256 mismatch for b-1.jar"):
        jars.cached_jars(cache["line"])
    assert sorted(p.name for p in cache["dir"].iterdir()) == [".lock", "a-1.jar"]


def test_a_symlinked_cached_jar_is_replaced(cache, tmp_path):
    cache["http"]["outcomes"] = [b"jar a", b"jar b"]
    jars.cached_jars(cache["line"])
    target = tmp_path / "planted.jar"
    target.write_bytes(b"jar a")  # right hash, but a link out of the private dir
    (cache["dir"] / "a-1.jar").unlink()
    (cache["dir"] / "a-1.jar").symlink_to(target)
    cache["http"]["outcomes"] = [b"jar a"]

    jars.cached_jars(cache["line"])

    assert not (cache["dir"] / "a-1.jar").is_symlink()
    assert cache["http"]["calls"] == 3


@pytest.mark.parametrize("level", [0, 1, 2], ids=["line-dir", "jars-dir", "app-dir"])
def test_a_symlinked_cache_dir_is_refused(cache, tmp_path, level):
    link = cache["dir"].parents[level - 1] if level else cache["dir"]
    link.parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "shared").mkdir(mode=0o777)
    link.symlink_to(tmp_path / "shared")

    with pytest.raises(jars.JarError, match="must be a directory, not a symlink"):
        jars.cached_jars(cache["line"])
    assert cache["http"]["calls"] == 0
    assert list((tmp_path / "shared").iterdir()) == []


def test_a_cache_dir_of_another_user_is_refused(cache, monkeypatch):
    real_uid = os.getuid()
    monkeypatch.setattr(jars.os, "getuid", lambda: real_uid + 1)

    with pytest.raises(jars.JarError, match="belongs to another user"):
        jars.cached_jars(cache["line"])
    assert cache["http"]["calls"] == 0


def test_a_loose_cache_dir_is_tightened_to_0700(cache):
    cache["dir"].mkdir(parents=True)
    os.chmod(cache["dir"], 0o777)
    cache["http"]["outcomes"] = [b"jar a", b"jar b"]

    jars.cached_jars(cache["line"])

    assert stat.S_IMODE(cache["dir"].stat().st_mode) == 0o700


def test_offline_before_the_first_fetch_says_how_to_run_offline(cache, capsys):
    cache["http"]["outcomes"] = [urllib.error.URLError("[Errno 8] nodename nor servname provided")] * jars._ATTEMPTS

    with pytest.raises(jars.JarError) as raised:
        jars.cached_jars(cache["line"])

    # One retry, not the whole CI-tuned budget: the user hears about it in seconds.
    assert cache["http"]["calls"] == jars.INTERACTIVE_UNREACHABLE_ATTEMPTS == 2
    assert cache["http"]["sleeps"] == [4.0]
    assert capsys.readouterr().err.splitlines() == [
        "  attempt 1/2 failed (<urlopen error [Errno 8] nodename nor servname provided>); retrying in 4.0s (backoff)"
    ]

    message = str(raised.value)
    assert "nodename nor servname provided" in message
    assert f"into the cache {cache['dir']}" in message
    assert "MAVEN_REPO_URL" in message
    assert "jars fetch --dest DIR --spark-line 9.9" in message
    assert "SCHEMA_EVOLUTION_JARS_DIR=DIR" in message
    assert sorted(p.name for p in cache["dir"].iterdir()) == [".lock"]  # no partial jar left


def test_cached_jars_uses_maven_repo_url(cache, monkeypatch):
    seen = []
    monkeypatch.setenv(jars.MAVEN_REPO_URL_ENV, "https://user:tok@nexus.example.com/maven/")
    monkeypatch.setattr(jars, "_open_url", lambda url: seen.append(url) or io.BytesIO(b"jar " + url[-7:-6].encode()))

    jars.cached_jars(cache["line"])

    assert seen == [
        "https://user:tok@nexus.example.com/maven/org/example/a/1/a-1.jar",
        "https://user:tok@nexus.example.com/maven/org/example/b/1/b-1.jar",
    ]


def test_concurrent_runs_download_each_jar_once(cache, monkeypatch):
    """Runs that start together on a cold cache: the lock makes one download, the others wait and reuse it."""
    downloads = []
    lock = threading.Lock()

    def slow_open(url):
        with lock:
            downloads.append(url)
        time.sleep(0.2)  # long enough for every thread to reach the lock while the first one downloads
        return io.BytesIO(b"jar " + url[-7:-6].encode())

    monkeypatch.setattr(jars, "_open_url", slow_open)
    results, errors = [], []

    def run():
        try:
            results.append(jars.cached_jars(cache["line"]))
        except BaseException as e:  # reported below, not lost in the thread
            errors.append(e)

    threads = [threading.Thread(target=run) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert len(downloads) == 2
    assert all(r == results[0] for r in results) and len(results) == 8
    assert [p.read_bytes() for p in results[0]] == [b"jar a", b"jar b"]
    assert sorted(p.name for p in cache["dir"].iterdir()) == [".lock", "a-1.jar", "b-1.jar"]


def test_the_cache_keeps_the_full_budget_once_the_server_answered(cache):
    """Rate limiting first, then a dropped connection: the server is there, so it is retried like in CI."""
    refused = urllib.error.URLError("connection refused")
    cache["http"]["outcomes"] = [_http_error(429), refused, refused, b"jar a", b"jar b"]

    jars.cached_jars(cache["line"])

    assert cache["http"]["calls"] == 5


def test_jars_fetch_keeps_the_full_budget_when_unreachable(tmp_path, fake_http):
    fake_http["outcomes"] = [urllib.error.URLError("connection refused")] * jars._ATTEMPTS

    with pytest.raises(jars.JarError, match="connection refused"):
        jars.fetch_jars(tmp_path, HTTPS_REPO, [_jar()])
    assert fake_http["calls"] == jars._ATTEMPTS

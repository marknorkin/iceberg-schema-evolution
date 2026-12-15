import base64
import email.message
import email.utils
import hashlib
import http.client
import io
import urllib.error
from datetime import UTC, datetime, timedelta

import pytest

from iceberg_schema_evolution import jars
from iceberg_schema_evolution.catalogs.local.config import SPARK_LINES, SQLITE_JDBC_JAR, MavenJar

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
    state = {"outcomes": [], "calls": 0, "sleeps": [], "jitter_ranges": [], "jitter": lambda low, high: high}

    def open_url(url):
        state["calls"] += 1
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


@pytest.mark.parametrize("code", [400, 401, 403, 404, 410])
def test_fetch_does_not_retry_client_errors(tmp_path, fake_http, code):
    fake_http["outcomes"] = [_http_error(code, retry_after="5")]

    with pytest.raises(jars.JarError, match=f"HTTP Error {code}"):
        jars.fetch_jars(tmp_path, HTTPS_REPO, [_jar()])
    assert fake_http["calls"] == 1
    assert fake_http["sleeps"] == []
    assert list(tmp_path.iterdir()) == []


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

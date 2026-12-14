import base64
import hashlib
import http.client
import io
import urllib.error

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


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(HTTPS_REPO, code, "boom", None, None)


class _TruncatedResponse(io.BytesIO):
    """Serves a partial body, then fails the way http.client does when the connection drops mid-stream."""

    def read(self, size=-1):
        data = super().read(size)
        if not data:
            raise http.client.IncompleteRead(b"")
        return data


@pytest.fixture
def fake_http(monkeypatch):
    """Patch the network: each call to _open_url consumes the next scripted outcome (exception or bytes body)."""
    state = {"outcomes": [], "calls": 0, "sleeps": []}

    def open_url(url):
        state["calls"] += 1
        outcome = state["outcomes"].pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome if isinstance(outcome, io.BytesIO) else io.BytesIO(outcome)

    monkeypatch.setattr(jars, "_open_url", open_url)
    monkeypatch.setattr(jars, "_sleep", state["sleeps"].append)
    return state


def test_fetch_retries_transient_errors_with_backoff(tmp_path, fake_http):
    fake_http["outcomes"] = [_http_error(503), _http_error(429), CONTENT]

    jars.fetch_jars(tmp_path, HTTPS_REPO, [_jar()])

    assert fake_http["calls"] == 3
    assert fake_http["sleeps"] == [2.0, 4.0]
    assert (tmp_path / _jar().file_name).read_bytes() == CONTENT


def test_fetch_retry_rewrites_truncated_download_from_scratch(tmp_path, fake_http):
    fake_http["outcomes"] = [_TruncatedResponse(CONTENT[:4]), CONTENT]

    jars.fetch_jars(tmp_path, HTTPS_REPO, [_jar()])

    assert (tmp_path / _jar().file_name).read_bytes() == CONTENT


def test_fetch_does_not_retry_client_errors(tmp_path, fake_http):
    fake_http["outcomes"] = [_http_error(404)]

    with pytest.raises(jars.JarError, match="HTTP Error 404"):
        jars.fetch_jars(tmp_path, HTTPS_REPO, [_jar()])
    assert fake_http["calls"] == 1
    assert fake_http["sleeps"] == []


def test_fetch_gives_up_after_max_attempts_and_cleans_up(tmp_path, fake_http):
    fake_http["outcomes"] = [_http_error(503)] * jars._ATTEMPTS

    with pytest.raises(jars.JarError, match="HTTP Error 503"):
        jars.fetch_jars(tmp_path, HTTPS_REPO, [_jar()])
    assert fake_http["calls"] == jars._ATTEMPTS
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

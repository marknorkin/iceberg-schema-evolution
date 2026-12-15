"""Tests for .github/scripts/upstream_report.py (the weekly upstream canary), with the network stubbed out."""

import importlib.util
from pathlib import Path

import pytest

from iceberg_schema_evolution.catalogs.local.config import DEFAULT_SPARK_LINE, SPARK_LINES, SQLITE_JDBC_JAR

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def upstream_report(monkeypatch):
    spec = importlib.util.spec_from_file_location("upstream_report", REPO_ROOT / ".github/scripts/upstream_report.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.chdir(REPO_ROOT)  # report() reads pyproject.toml from the working directory
    return module


@pytest.fixture
def upstream(upstream_report, monkeypatch):
    """Upstream as it is pinned today: nothing newer anywhere. Tests change the entries they need."""
    maven = {(line.runtime_jar.group, line.runtime_jar.artifact): [line.iceberg] for line in SPARK_LINES}
    maven[(SQLITE_JDBC_JAR.group, SQLITE_JDBC_JAR.artifact)] = [SQLITE_JDBC_JAR.version]
    pypi = {"pyspark": [f"{DEFAULT_SPARK_LINE.spark}.0"], "pyiceberg": ["0.10.0"], "sqlglot": ["28.5.0"]}
    monkeypatch.setattr(upstream_report, "maven_versions", lambda group, artifact: maven.get((group, artifact), []))
    monkeypatch.setattr(upstream_report, "pypi_versions", lambda package: pypi[package])
    return maven


def test_maven_versions_reads_the_groups_metadata(upstream_report, monkeypatch):
    urls = []
    metadata = b"<versions><version>3.9.0.0</version><version>3.10.0.0</version><version>3.11.0.0-rc1</version>"

    def get(url):
        urls.append(url)
        return metadata

    monkeypatch.setattr(upstream_report, "_get", get)

    assert upstream_report.maven_versions("org.xerial", "sqlite-jdbc") == ["3.9.0.0", "3.10.0.0"]
    assert urls == ["https://repo1.maven.org/maven2/org/xerial/sqlite-jdbc/maven-metadata.xml"]


def test_shared_jars_are_the_pinned_jars_other_than_the_runtimes(upstream_report):
    assert upstream_report.shared_jars() == [SQLITE_JDBC_JAR]


def test_report_is_quiet_when_every_pin_is_current(upstream_report, upstream):
    lines, actionable = upstream_report.report()

    assert actionable is False
    assert f"| org.xerial:sqlite-jdbc | {SQLITE_JDBC_JAR.version} | {SQLITE_JDBC_JAR.version} |" in lines
    assert not any("⬆" in line for line in lines)


def test_report_flags_a_stale_sqlite_jdbc_pin(upstream_report, upstream):
    upstream[(SQLITE_JDBC_JAR.group, SQLITE_JDBC_JAR.artifact)] = [SQLITE_JDBC_JAR.version, "99.0.0.0"]

    lines, actionable = upstream_report.report()

    assert actionable is True
    assert f"| org.xerial:sqlite-jdbc | {SQLITE_JDBC_JAR.version} | 99.0.0.0 ⬆ |" in lines

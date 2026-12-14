import sys
import tomllib
import types
from importlib import metadata
from pathlib import Path

import pytest

from iceberg_schema_evolution.catalogs.local import config
from iceberg_schema_evolution.catalogs.local.config import (
    DEFAULT_SPARK_LINE,
    SPARK_LINES,
    UnsupportedSparkError,
    find_spark_line,
    installed_pyspark_version,
    select_spark_line,
)

PYPROJECT = tomllib.loads((Path(__file__).parents[4] / "pyproject.toml").read_text())


def _key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in version.split("."))


def test_lines_are_ordered_oldest_first_and_the_newest_is_the_default():
    assert [_key(line.spark) for line in SPARK_LINES] == sorted(_key(line.spark) for line in SPARK_LINES)
    assert DEFAULT_SPARK_LINE is SPARK_LINES[-1]
    for line in SPARK_LINES:
        assert list(line.pythons) == sorted(line.pythons, key=_key), line.spark
        assert line.scala in ("2.12", "2.13")


def test_pyproject_extras_match_the_spark_lines():
    """The extras, and the uv conflict between them, must stay in sync with SPARK_LINES."""
    extras = PYPROJECT["project"]["optional-dependencies"]
    assert {line.extra: [f"pyspark{line.pyspark}"] for line in SPARK_LINES} == {
        name: deps for name, deps in extras.items() if name.startswith("spark")
    }
    assert PYPROJECT["tool"]["uv"]["conflicts"] == [[{"extra": line.extra} for line in SPARK_LINES]]


def test_pyproject_base_pyspark_range_spans_every_line():
    """A plain install must accept any supported line and nothing newer than the newest one."""
    (base,) = [d for d in PYPROJECT["project"]["dependencies"] if d.startswith("pyspark")]
    floor = SPARK_LINES[0].pyspark.split(",")[0]
    cap = DEFAULT_SPARK_LINE.pyspark.split(",")[1]
    assert base == f"pyspark{floor},{cap}"


def test_pyproject_python_classifiers_cover_the_tested_pythons():
    tested = {python for line in SPARK_LINES for python in line.pythons}
    classifiers = {c.rsplit(" ", 1)[1] for c in PYPROJECT["project"]["classifiers"] if c.count(".") == 1}
    assert tested <= classifiers
    assert min(tested, key=_key) == PYPROJECT["project"]["requires-python"].removeprefix(">=")


@pytest.mark.parametrize(
    ("version", "spark"),
    [("3.5.7", "3.5"), ("3.5", "3.5"), ("4.0.0", "4.0"), ("4.1.4", "4.1"), ("4.1.0.dev1", "4.1")],
)
def test_find_spark_line(version, spark):
    assert find_spark_line(version).spark == spark


@pytest.mark.parametrize("version", ["3.4.4", "4.2.0", "4.10.0", "2"])
def test_find_spark_line_unsupported(version):
    assert find_spark_line(version) is None


def test_select_spark_line_explains_unsupported_versions():
    with pytest.raises(UnsupportedSparkError, match=r"pyspark 4\.3\.0 is not supported.*3\.5 \(pyspark>=3\.5\.7"):
        select_spark_line("4.3.0")


def test_select_spark_line_defaults_to_the_installed_pyspark(monkeypatch):
    monkeypatch.setattr(config, "installed_pyspark_version", lambda: "4.0.5")
    assert select_spark_line().spark == "4.0"
    monkeypatch.setattr(config, "installed_pyspark_version", lambda: None)
    with pytest.raises(UnsupportedSparkError, match="pyspark is not installed"):
        select_spark_line()


def test_installed_pyspark_version_uses_dist_metadata():
    assert installed_pyspark_version() == metadata.version("pyspark")


def test_installed_pyspark_version_falls_back_to_the_module(monkeypatch):
    def no_dist(name):
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(config.metadata, "version", no_dist)
    monkeypatch.setitem(sys.modules, "pyspark", types.SimpleNamespace(__version__="3.5.1"))
    assert installed_pyspark_version() == "3.5.1"

    monkeypatch.setitem(sys.modules, "pyspark", None)  # import pyspark -> ImportError
    assert installed_pyspark_version() is None

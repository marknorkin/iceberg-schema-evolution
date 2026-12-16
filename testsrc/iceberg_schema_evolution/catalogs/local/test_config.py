import os
import shutil
import stat
import sys
import tempfile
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
    local_run_dir,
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


def test_local_run_dir_is_private_unique_and_removed():
    with local_run_dir() as first, local_run_dir() as second:
        assert first.root != second.root
        for run_dir in (first, second):
            assert run_dir.root.parent == Path(tempfile.gettempdir())
            assert run_dir.root.name.startswith(config.RUN_DIR_PREFIX)
            mode = run_dir.root.stat()
            assert stat.S_IMODE(mode.st_mode) == 0o700
            assert mode.st_uid == os.getuid()
            assert run_dir.warehouse.is_dir()
            for path in (run_dir.sqlite_db, run_dir.spark_local_dir, run_dir.ivy_dir):
                assert path.parent == run_dir.root
        (first.warehouse / "db" / "table").mkdir(parents=True)
        first.sqlite_db.write_bytes(b"state")

    assert not first.root.exists()
    assert not second.root.exists()


def test_local_run_dir_is_removed_when_the_run_fails():
    with pytest.raises(RuntimeError, match="boom"), local_run_dir() as run_dir:
        run_dir.sqlite_db.write_bytes(b"state")
        raise RuntimeError("boom")

    assert not run_dir.root.exists()


def test_local_run_dir_cleanup_failure_is_a_warning_not_an_error(monkeypatch, caplog):
    def fail(path):
        raise PermissionError(f"denied: {path}")

    monkeypatch.setattr(config.shutil, "rmtree", fail)
    with local_run_dir() as run_dir:
        pass
    monkeypatch.undo()

    assert "Could not remove the local run directory" in caplog.text
    shutil.rmtree(run_dir.root)


def test_local_run_dir_uris_point_at_the_run_db():
    with local_run_dir() as run_dir:
        assert run_dir.pyiceberg_uri == f"sqlite:///{run_dir.sqlite_db}?timeout=30"
        assert run_dir.spark_uri.startswith(f"jdbc:sqlite:{run_dir.sqlite_db}?")

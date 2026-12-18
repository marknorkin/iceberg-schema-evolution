import json
import platform
import re
import subprocess
import sys
from pathlib import Path

import pytest

from iceberg_schema_evolution import compat
from iceberg_schema_evolution.catalogs.local.config import DEFAULT_SPARK_LINE, SPARK_LINES
from iceberg_schema_evolution.models import MAX_TARGET_FORMAT_VERSION

LINE_35 = SPARK_LINES[0]


def _stack(monkeypatch, pyspark: str | None, python: str = "3.11.9") -> compat.InstalledStack:
    monkeypatch.setattr(compat, "installed_pyspark_version", lambda: pyspark)
    monkeypatch.setattr(platform, "python_version", lambda: python)
    return compat.installed_stack()


def test_installed_stack_of_this_environment():
    stack = compat.installed_stack()
    assert stack.line is not None
    assert stack.pyiceberg
    assert stack.summary.startswith(f"iceberg-schema-evolution {stack.tool} (python ")
    assert stack.line.runtime_jar.file_name.removesuffix(".jar").rsplit("-", 1)[0] in stack.summary


def test_supported_stack_has_no_warnings(monkeypatch):
    stack = _stack(monkeypatch, "3.5.7", "3.11.2")
    assert stack.line is LINE_35
    assert stack.warnings == []
    text = compat.describe_installed(stack)
    assert "3.5.7  (Spark line 3.5: supported)" in text
    assert LINE_35.runtime_jar.coordinate in text
    assert f"table format up to v{MAX_TARGET_FORMAT_VERSION}" in text
    assert "WARNING" not in text


def test_untested_python_is_a_warning(monkeypatch):
    stack = _stack(monkeypatch, "3.5.7", "3.12.1")
    assert stack.warnings == ["Spark 3.5 is tested on Python 3.11, not 3.12.1: untested combination."]
    assert "WARNING: Spark 3.5 is tested" in compat.describe_installed(stack)


@pytest.mark.parametrize(
    ("pyspark", "warning"),
    [("3.4.1", "pyspark 3.4.1 is not supported"), (None, "pyspark is not installed")],
)
def test_unsupported_or_missing_pyspark(monkeypatch, pyspark, warning):
    stack = _stack(monkeypatch, pyspark)
    assert stack.line is None
    assert warning in stack.warnings[0]
    assert "(unsupported)" in compat.describe_installed(stack)
    assert stack.summary.endswith(", none)")


def test_python_tested_range():
    line = DEFAULT_SPARK_LINE
    assert compat.python_tested(line, f"{line.pythons[0]}.0")
    assert compat.python_tested(line, f"{line.pythons[-1]}.7")
    assert not compat.python_tested(line, "3.10.4")
    assert compat.python_range(LINE_35) == "3.11"


def test_ci_matrix_tests_both_ends_of_every_line():
    rows = compat.ci_matrix()["include"]
    assert len(rows) == 2 * len(SPARK_LINES)
    for line in SPARK_LINES:
        mine = [r for r in rows if r["spark"] == line.spark]
        assert {(r["python"], r["resolution"]) for r in mine} == {
            (line.pythons[0], "lowest"),
            (line.pythons[-1], "locked"),
        }
        assert {r["extra"] for r in mine} == {line.extra}
    assert [(r["spark"], r["resolution"]) for r in rows if r["report"]] == [(DEFAULT_SPARK_LINE.spark, "locked")]


def test_image_matrix_has_one_default_image_per_line():
    rows = compat.image_matrix()["include"]
    assert [r["spark"] for r in rows] == [line.spark for line in SPARK_LINES]
    assert [r["spark"] for r in rows if r["default"]] == [DEFAULT_SPARK_LINE.spark]
    assert all(r["python"] == line.pythons[-1] for r, line in zip(rows, SPARK_LINES, strict=True))
    assert rows[0]["suffix"] == "-spark3.5"
    assert all(r["python_image"] == f"python:{r['python']}-slim-trixie" for r in rows)


def test_dockerfile_default_base_is_the_default_lines_image():
    """`docker build .` must build what release.yaml builds for the default line, on the same base."""
    dockerfile = (Path(__file__).resolve().parents[2] / "Dockerfile").read_text()
    default = next(r for r in compat.image_matrix()["include"] if r["default"])
    assert re.search(rf"^ARG PYTHON_IMAGE={re.escape(default['python_image'])}$", dockerfile, re.MULTILINE)
    assert re.search(rf"^ARG SPARK_LINE={re.escape(default['spark'])}$", dockerfile, re.MULTILINE)


def test_manifest_describes_the_release():
    manifest = compat.manifest()
    assert manifest["default_spark_line"] == DEFAULT_SPARK_LINE.spark
    assert manifest["max_table_format_version"] == MAX_TARGET_FORMAT_VERSION
    assert manifest["requires_python"].startswith(">=")
    assert any(r.startswith("pyiceberg") for r in manifest["requires"])
    assert not any("extra ==" in r for r in manifest["requires"])
    first = manifest["spark_lines"][0]
    assert first["pip_extra"] == f"iceberg-schema-evolution[{LINE_35.extra}]"
    assert first["iceberg_spark_runtime"] == LINE_35.runtime_jar.coordinate
    assert first["image_tag_suffix"] == "-spark3.5"


@pytest.mark.parametrize("what", ["matrix", "images", "manifest", "notes"])
def test_main_prints(capsys, what):
    assert compat.main([what]) == 0
    out = capsys.readouterr().out
    assert out.startswith("## Compatibility") if what == "notes" else json.loads(out)


def test_release_notes_list_every_line_and_mark_the_default():
    notes = compat.release_notes()
    version = compat.manifest()["tool"]
    assert notes.startswith("## Compatibility")
    assert f'`pip install "iceberg-schema-evolution[spark35]=={version}"`' in notes
    assert f"`{version}-spark3.5`" in notes
    assert f"| {DEFAULT_SPARK_LINE.spark} (default) |" in notes
    assert f"`{version}{'-spark' + DEFAULT_SPARK_LINE.spark}`, `{version}` |" in notes
    assert f"up to v{MAX_TARGET_FORMAT_VERSION}" in notes


def test_matrix_needs_no_third_party_packages():
    """CI computes the matrix before installing dependencies."""
    src = Path(compat.__file__).parents[1]
    code = (
        "import sys; sys.modules['pyiceberg'] = None; "
        "from iceberg_schema_evolution import compat; compat.main(['matrix'])"
    )
    out = subprocess.run(
        [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(src)!r}); {code}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert json.loads(out)["include"]


def test_main_installed(capsys):
    assert compat.main(["installed"]) == 0
    assert capsys.readouterr().out.startswith("iceberg-schema-evolution ")

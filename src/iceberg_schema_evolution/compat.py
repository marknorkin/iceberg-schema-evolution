"""
What this install runs on, and what this release supports. The support matrix itself is SPARK_LINES in
catalogs/local/config.py; everything here is derived from it. Policy: docs/versioning.md.

    iceberg-schema-evolution --version                 # the installed stack (also logged at the start of a run)
    python -m iceberg_schema_evolution.compat matrix    # CI test matrix (JSON, for a GitHub Actions matrix)
    python -m iceberg_schema_evolution.compat images    # Docker image variants (JSON, for a GitHub Actions matrix)
    python -m iceberg_schema_evolution.compat manifest  # compatibility.json, attached to every GitHub Release
    python -m iceberg_schema_evolution.compat notes     # the same as a Markdown table, for the release notes

`matrix` and `images` need only the standard library (CI runs them before installing anything):
    PYTHONPATH=src python -m iceberg_schema_evolution.compat matrix
"""

import argparse
import json
import platform
import sys
from dataclasses import dataclass, field
from importlib import metadata

from iceberg_schema_evolution.catalogs.local.config import (
    DEFAULT_SPARK_LINE,
    SPARK_LINES,
    SparkLine,
    find_spark_line,
    installed_pyspark_version,
)

DIST_NAME = "iceberg-schema-evolution"
IMAGE_SUFFIX = "-spark{spark}"
# Base image of every Docker image: the official Python image on the current Debian stable release. The Dockerfile's
# default PYTHON_IMAGE is the default line's (test_compat.py checks it).
PYTHON_IMAGE = "python:{python}-slim-trixie"
# Minimum Java for every line (Spark 4 requires 17); the Docker image ships Temurin 17.
JAVA_VERSION = "17"


def _version(dist: str) -> str | None:
    try:
        return metadata.version(dist)
    except metadata.PackageNotFoundError:
        return None


def tool_version() -> str:
    """This tool's installed version ("unknown" when it is not installed as a package)."""
    return _version(DIST_NAME) or "unknown"


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in version.split(".")[:2])


def python_range(line: SparkLine) -> str:
    """The Python versions CI tests the line on: "3.11" or "3.11-3.14"."""
    return line.pythons[0] if len(line.pythons) == 1 else f"{line.pythons[0]}-{line.pythons[-1]}"


def python_tested(line: SparkLine, python: str) -> bool:
    """Whether python (e.g. "3.12.1") lies in the range of Python versions CI tests the line on."""
    key = _version_key(python)
    return _version_key(line.pythons[0]) <= key <= _version_key(line.pythons[-1])


@dataclass
class InstalledStack:
    tool: str
    python: str
    pyspark: str | None
    line: SparkLine | None
    pyiceberg: str | None
    warnings: list[str] = field(default_factory=list)

    @property
    def summary(self) -> str:
        """One line for logs and bug reports."""
        runtime = self.line.runtime_jar.coordinate.split(":", 1)[1] if self.line else "none"
        return (
            f"{DIST_NAME} {self.tool} (python {self.python}, pyspark {self.pyspark or 'missing'}, "
            f"pyiceberg {self.pyiceberg or 'missing'}, {runtime})"
        )


def installed_stack() -> InstalledStack:
    python = platform.python_version()
    pyspark = installed_pyspark_version()
    line = find_spark_line(pyspark) if pyspark else None
    stack = InstalledStack(
        tool=tool_version(),
        python=python,
        pyspark=pyspark,
        line=line,
        pyiceberg=_version("pyiceberg"),
    )
    supported = ", ".join(line.spark for line in SPARK_LINES)
    if pyspark is None:
        stack.warnings.append("pyspark is not installed: runs will fail.")
    elif line is None:
        stack.warnings.append(f"pyspark {pyspark} is not supported (Spark lines: {supported}): runs will fail.")
    elif not python_tested(line, python):
        stack.warnings.append(
            f"Spark {line.spark} is tested on Python {python_range(line)}, not {python}: untested combination."
        )
    return stack


def _max_format_version() -> int:
    # Imported here: models imports pyiceberg, and `matrix`/`images` must run without the dependencies.
    from iceberg_schema_evolution.models import MAX_TARGET_FORMAT_VERSION

    return MAX_TARGET_FORMAT_VERSION


def describe_installed(stack: InstalledStack | None = None) -> str:
    stack = stack or installed_stack()
    if stack.line:
        spark = f"{stack.pyspark}  (Spark line {stack.line.spark}: supported)"
        runtime = f"{stack.line.runtime_jar.coordinate}  (local DDL validation)"
    else:
        spark = f"{stack.pyspark or 'not installed'}  (unsupported)"
        runtime = "none"
    lines = [
        f"{DIST_NAME} {stack.tool}",
        f"  python     {stack.python}",
        f"  pyspark    {spark}",
        f"  iceberg    {runtime}",
        f"  pyiceberg  {stack.pyiceberg or 'not installed'}  (writes to the target; table format up to "
        f"v{_max_format_version()})",
        f"  java       {JAVA_VERSION}+ required",
        f"  Spark lines of this release: {', '.join(line.spark for line in SPARK_LINES)} "
        f"(default {DEFAULT_SPARK_LINE.spark})",
    ]
    lines += [f"  WARNING: {w}" for w in stack.warnings]
    return "\n".join(lines)


def ci_matrix() -> dict:
    """
    One CI row per (line, end of its Python range): the lowest Python with the lowest allowed versions of the
    direct dependencies (proves the floors in pyproject.toml), the highest Python with the locked versions.
    Exactly one row (default line, locked) publishes the test and coverage reports.
    """
    rows = []
    for line in SPARK_LINES:
        for python, resolution in ((line.pythons[0], "lowest"), (line.pythons[-1], "locked")):
            report = line is DEFAULT_SPARK_LINE and resolution == "locked"
            rows.append(
                {"spark": line.spark, "extra": line.extra, "python": python, "resolution": resolution, "report": report}
            )
    return {"include": rows}


def image_matrix() -> dict:
    """One Docker image per line, on the highest Python tested for it. The default line also gets the plain tags."""
    return {
        "include": [
            {
                "spark": line.spark,
                "extra": line.extra,
                "python": line.pythons[-1],
                "python_image": PYTHON_IMAGE.format(python=line.pythons[-1]),
                "default": line is DEFAULT_SPARK_LINE,
                "suffix": IMAGE_SUFFIX.format(spark=line.spark),
            }
            for line in SPARK_LINES
        ]
    }


def manifest() -> dict:
    """compatibility.json: what this release supports, for people and tools choosing a version."""
    dist = metadata.metadata(DIST_NAME)
    requires = [r for r in (metadata.requires(DIST_NAME) or []) if "extra ==" not in r]
    return {
        "tool": dist["Version"],
        "requires_python": dist["Requires-Python"],
        "requires": requires,
        "java": JAVA_VERSION,
        "max_table_format_version": _max_format_version(),
        "default_spark_line": DEFAULT_SPARK_LINE.spark,
        "spark_lines": [
            {
                "spark": line.spark,
                "pyspark": line.pyspark,
                "pip_extra": f"{DIST_NAME}[{line.extra}]",
                "scala": line.scala,
                "iceberg_spark_runtime": line.runtime_jar.coordinate,
                "pythons_tested": python_range(line),
                "image_tag_suffix": IMAGE_SUFFIX.format(spark=line.spark),
            }
            for line in SPARK_LINES
        ],
    }


def release_notes(compat: dict | None = None) -> str:
    """Markdown appended to the GitHub Release: which Spark line to pick and how to install it."""
    compat = compat or manifest()
    version = compat["tool"]
    rows = [
        "| Spark line | pip | Docker image tag | Iceberg runtime | Python tested |",
        "|---|---|---|---|---|",
    ]
    for line in compat["spark_lines"]:
        default = line["spark"] == compat["default_spark_line"]
        tags = f"`{version}{line['image_tag_suffix']}`" + (f", `{version}`" if default else "")
        rows.append(
            f'| {line["spark"]}{" (default)" if default else ""} | `pip install "{line["pip_extra"]}=={version}"` '
            f"| {tags} | `{line['iceberg_spark_runtime'].split(':', 1)[1]}` | {line['pythons_tested']} |"
        )
    others = ", ".join(f"`{r}`" for r in compat["requires"] if r.startswith(("pyiceberg", "sqlglot")))
    return "\n".join(
        [
            "## Compatibility",
            "",
            *rows,
            "",
            f"Python {compat['requires_python']}, Java {compat['java']}+, {others}. Tables are written with format "
            f"version up to v{compat['max_table_format_version']}. Machine-readable: `compatibility.json`. "
            "How to choose: docs/versioning.md.",
        ]
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m iceberg_schema_evolution.compat", description=__doc__.strip())
    parser.add_argument("what", choices=["installed", "matrix", "images", "manifest", "notes"])
    args = parser.parse_args(argv)
    if args.what == "installed":
        print(describe_installed())
        return 0
    if args.what == "notes":
        print(release_notes())
        return 0
    output = {"matrix": ci_matrix, "images": image_matrix, "manifest": manifest}[args.what]()
    print(json.dumps(output, indent=2 if args.what == "manifest" else None))
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""
What upstream released that this repo does not support yet. Standard library only; run from the repo root:

    PYTHONPATH=src python .github/scripts/upstream_report.py [--github-output FILE]

Prints a Markdown report. With --github-output it also writes `actionable=true|false` for the workflow.
Used by .github/workflows/upstream-canary.yaml; the policy it applies is in docs/versioning.md.
"""

import argparse
import json
import re
import sys
import tomllib
import urllib.request
from pathlib import Path

from iceberg_schema_evolution.catalogs.local.config import DEFAULT_SPARK_LINE, SPARK_LINES

MAVEN = "https://repo1.maven.org/maven2/org/apache/iceberg"
PYPI = "https://pypi.org/pypi/{}/json"
STABLE = re.compile(r"^\d+(\.\d+)*$")


def _get(url: str) -> bytes | None:
    try:
        with urllib.request.urlopen(url, timeout=30) as response:  # noqa: S310 - fixed https URLs
            return response.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def _key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in version.split("."))


def pypi_versions(package: str) -> list[str]:
    data = json.loads(_get(PYPI.format(package)))
    return sorted((v for v, files in data["releases"].items() if files and STABLE.match(v)), key=_key)


def maven_versions(artifact: str) -> list[str]:
    body = _get(f"{MAVEN}/{artifact}/maven-metadata.xml")
    if body is None:
        return []
    return sorted((v for v in re.findall(r"<version>([^<]+)</version>", body.decode()) if STABLE.match(v)), key=_key)


def cap(pyproject: dict, package: str) -> str:
    """The exclusive upper bound of a base dependency, e.g. '0.13' for pyiceberg."""
    (spec,) = [d for d in pyproject["project"]["dependencies"] if re.match(rf"{package}\b", d)]
    return re.search(r"<\s*([\d.]+)", spec).group(1)


def report() -> tuple[list[str], bool]:
    pyproject = tomllib.loads(Path("pyproject.toml").read_text())
    lines, actionable = ["# Upstream report", ""], False

    lines += ["## Iceberg runtime per Spark line", "", "| Spark | pinned | newest |", "|---|---|---|"]
    for line in SPARK_LINES:
        newest = (maven_versions(line.runtime_jar.artifact) or ["(none)"])[-1]
        stale = newest != "(none)" and _key(newest) > _key(line.iceberg)
        actionable |= stale
        lines.append(f"| {line.spark} | {line.iceberg} | {newest}{' ⬆' if stale else ''} |")

    lines += ["", "## New Spark lines", ""]
    newest_minor = _key(DEFAULT_SPARK_LINE.spark)
    minors = sorted({".".join(v.split(".")[:2]) for v in pypi_versions("pyspark")}, key=_key)
    newer = [m for m in minors if _key(m) > newest_minor]
    if not newer:
        lines.append(f"pyspark has no minor newer than {DEFAULT_SPARK_LINE.spark}.")
    for minor in newer:
        runtime = maven_versions(f"iceberg-spark-runtime-{minor}_2.13")
        if runtime:
            actionable = True
            lines.append(f"- Spark {minor}: Iceberg {runtime[-1]} ships a runtime. **Add the line**.")
        else:
            lines.append(f"- Spark {minor}: on PyPI, no Iceberg runtime yet; cannot be supported.")

    lines += ["", "## Python dependencies beyond their cap", "", "| package | cap | newest |", "|---|---|---|"]
    for package in ("pyiceberg", "sqlglot"):
        newest = pypi_versions(package)[-1]
        limit = cap(pyproject, package)
        beyond = _key(newest) >= _key(limit)
        actionable |= beyond
        lines.append(f"| {package} | <{limit} | {newest}{' ⬆ (canary tests it)' if beyond else ''} |")
    return lines, actionable


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--github-output", type=Path)
    args = parser.parse_args(argv)
    lines, actionable = report()
    print("\n".join(lines))
    if args.github_output:
        with args.github_output.open("a") as out:
            out.write(f"actionable={'true' if actionable else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""
Markdown coverage summary for the PR comment and the job summary, from the .coverage file `task test` wrote.

    uv run --no-sync python .github/scripts/coverage_summary.py > coverage.md

The threshold is the one that gates the build: [tool.coverage.report] fail_under in pyproject.toml.
The first line is a marker the workflow uses to update its own comment instead of adding a new one.
"""

import subprocess
import sys
import tomllib
from pathlib import Path

MARKER = "<!-- coverage-summary -->"


def coverage(*args: str) -> str:
    # --fail-under=0: report only; `task test` already enforced the threshold.
    cmd = [sys.executable, "-m", "coverage", "report", "--fail-under=0", *args]
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()


def main() -> int:
    threshold = float(tomllib.loads(Path("pyproject.toml").read_text())["tool"]["coverage"]["report"]["fail_under"])
    total = float(coverage("--format=total", "--precision=2"))
    table = coverage("--format=markdown", "--skip-empty", "--skip-covered")
    status = "✅" if total >= threshold else "❌"
    print(
        "\n".join(
            [
                MARKER,
                f"### Coverage {status} {total:.2f}% (required: {threshold:.2f}%)",
                "",
                "Lines and branches of `task test` (unit + integration). The threshold is `fail_under` in "
                "`pyproject.toml`; below it the tests job fails.",
                "",
                "<details><summary>Files not fully covered</summary>",
                "",
                table,
                "",
                "</details>",
            ]
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

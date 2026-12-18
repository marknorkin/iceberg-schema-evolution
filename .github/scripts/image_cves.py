"""Summarize the Debian findings of image-scan.yaml's Trivy reports, for the `image-cves` issue.

The images run `apt-get upgrade`, so a fixable Debian finding in a *published* image means Debian shipped the fix after
that image was built: a patch release rebuilds the images and picks it up. Debian findings never fail a build
(.github/trivy-gate.rego); this report is how they reach the maintainers.

    python .github/scripts/image_cves.py --expected N --body body.md [--previous last.md] report.json...

Prints one of `found` (Debian findings: open the issue, or comment on it), `unchanged` (the same findings as
--previous, the issue's last post: no new comment, so a daily run doesn't repeat itself), `clean` (every expected
report present and no finding: close the issue) or `incomplete` (no finding, but a scan is missing: leave the issue
alone).
Standard library only.
"""

import argparse
import json
from pathlib import Path


def debian_findings(report: dict) -> list[tuple[str, str, str, str, str]]:
    """(vulnerability, severity, package, installed, fixed) for every Debian finding with a fixed version."""
    rows = []
    for result in report.get("Results") or []:
        for vuln in result.get("Vulnerabilities") or []:
            if not vuln.get("PkgIdentifier", {}).get("PURL", "").startswith("pkg:deb/"):
                continue
            if not vuln.get("FixedVersion"):
                continue
            rows.append(
                (
                    vuln["VulnerabilityID"],
                    vuln.get("Severity", ""),
                    vuln.get("PkgName", ""),
                    vuln.get("InstalledVersion", ""),
                    vuln["FixedVersion"],
                )
            )
    return sorted(set(rows))


def summarize(reports: list[Path], expected: int, run_url: str = "") -> tuple[str, str]:
    """(status, markdown body). The image name and platform come from each report's ArtifactName and Metadata."""
    sections = []
    for path in sorted(reports):
        report = json.loads(path.read_text())
        rows = debian_findings(report)
        if not rows:
            continue
        platform = report.get("Metadata", {}).get("ImageConfig", {}).get("architecture", "")
        lines = [f"### `{report.get('ArtifactName', path.stem)}` ({platform or path.stem})", ""]
        lines += ["| Vulnerability | Severity | Package | Installed | Fixed |", "|---|---|---|---|---|"]
        lines += [f"| {vid} | {sev} | {pkg} | {installed} | {fixed} |" for vid, sev, pkg, installed, fixed in rows]
        sections.append("\n".join(lines))

    if sections:
        status = "found"
        intro = (
            "Debian has fixed CRITICAL/HIGH vulnerabilities in packages of the published images after they were built. "
            "Cut a patch release (any `fix:` merge, or `fix(deps): rebuild images for Debian security updates`): the "
            "release build runs `apt-get upgrade` and ships the fixes. This issue is closed by the first daily scan "
            'that finds none (docs/security.md, "Image vulnerability scanning").'
        )
        body = "\n\n".join([intro, *sections])
    elif len(reports) < expected:
        status, body = "incomplete", f"Only {len(reports)} of {expected} scans produced a report."
    else:
        status, body = "clean", "The published images have no fixable CRITICAL/HIGH Debian findings any more."
    if run_url:
        body += f"\n\nRun: {run_url}"
    return status, body


def _findings_text(body: str) -> str:
    """The body without its `Run: <url>` line, which differs on every run."""
    return "\n".join(line for line in body.strip().splitlines() if not line.startswith("Run: ")).strip()


def is_unchanged(body: str, previous: str) -> bool:
    return _findings_text(body) == _findings_text(previous)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--expected", type=int, required=True, help="number of scans (images x platforms)")
    parser.add_argument("--body", type=Path, required=True, help="where to write the issue body (markdown)")
    parser.add_argument("--run-url", default="")
    parser.add_argument("--previous", type=Path, help="the issue's last post (comment or body), if it is open")
    parser.add_argument("reports", nargs="*", type=Path)
    args = parser.parse_args()
    status, body = summarize(args.reports, args.expected, args.run_url)
    args.body.write_text(body + "\n")
    if status == "found" and args.previous and args.previous.exists() and is_unchanged(body, args.previous.read_text()):
        status = "unchanged"
    print(status)


if __name__ == "__main__":
    main()

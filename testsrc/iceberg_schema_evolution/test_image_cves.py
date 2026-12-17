"""Tests for .github/scripts/image_cves.py (image-scan.yaml's `image-cves` issue)."""

import importlib.util
import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def image_cves():
    spec = importlib.util.spec_from_file_location("image_cves", REPO_ROOT / ".github/scripts/image_cves.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _vuln(vid: str, purl: str, fixed: str = "2.0") -> dict:
    return {
        "VulnerabilityID": vid,
        "Severity": "HIGH",
        "PkgName": purl.split("/")[-1].split("@")[0],
        "InstalledVersion": "1.0",
        "FixedVersion": fixed,
        "PkgIdentifier": {"PURL": purl},
    }


def _report(tmp_path: Path, name: str, *vulns: dict) -> Path:
    path = tmp_path / name / "trivy.json"
    path.parent.mkdir()
    report = {
        "ArtifactName": f"ghcr.io/o/r:{name}",
        "Metadata": {"ImageConfig": {"architecture": "arm64"}},
        "Results": [{"Target": "t", "Vulnerabilities": list(vulns)}, {"Target": "empty"}],
    }
    path.write_text(json.dumps(report))
    return path


def test_debian_findings_are_reported_and_jars_and_python_are_not(image_cves, tmp_path):
    reports = [
        _report(
            tmp_path,
            "spark4.1",
            _vuln("CVE-1", "pkg:deb/debian/libc6@2.41?arch=arm64"),
            _vuln("CVE-1", "pkg:deb/debian/libc6@2.41?arch=arm64"),  # one row per finding, however often listed
            _vuln("CVE-2", "pkg:maven/io.netty/netty-handler@4.2.7"),
            _vuln("CVE-3", "pkg:pypi/urllib3@2.7.0"),
            _vuln("CVE-4", "pkg:deb/debian/zlib1g@1.3", fixed=""),  # no fix yet: nothing to release
        ),
        _report(tmp_path, "spark3.5"),
    ]
    status, body = image_cves.summarize(reports, expected=2, run_url="https://run")
    assert status == "found"
    assert "`ghcr.io/o/r:spark4.1` (arm64)" in body
    assert body.count("| CVE-1 | HIGH | libc6 | 1.0 | 2.0 |") == 1
    assert "CVE-2" not in body and "CVE-3" not in body and "CVE-4" not in body
    assert "spark3.5" not in body
    assert body.endswith("Run: https://run")


def test_clean_only_when_every_scan_reported(image_cves, tmp_path):
    reports = [_report(tmp_path, "spark4.1", _vuln("CVE-2", "pkg:maven/a/b@1"))]
    assert image_cves.summarize(reports, expected=1)[0] == "clean"
    assert image_cves.summarize(reports, expected=2)[0] == "incomplete"
    assert image_cves.summarize([], expected=6)[0] == "incomplete"


def test_main_prints_the_status_and_writes_the_body(image_cves, tmp_path, monkeypatch, capsys):
    report = _report(tmp_path, "spark4.0", _vuln("CVE-1", "pkg:deb/debian/openssl@3.5"))
    body = tmp_path / "body.md"
    monkeypatch.setattr("sys.argv", ["image_cves.py", "--expected", "1", "--body", str(body), str(report)])
    image_cves.main()
    assert capsys.readouterr().out.strip() == "found"
    assert "| CVE-1 | HIGH | openssl |" in body.read_text()


def test_same_findings_as_the_last_post_are_unchanged(image_cves, tmp_path, monkeypatch, capsys):
    report = _report(tmp_path, "spark4.0", _vuln("CVE-1", "pkg:deb/debian/openssl@3.5"))
    previous = tmp_path / "previous.md"
    _, body = image_cves.summarize([report], expected=1, run_url="https://run/1")
    previous.write_text(body.replace("https://run/1", "https://run/0") + "\n")  # yesterday's run
    argv = ["image_cves.py", "--expected", "1", "--body", str(tmp_path / "body.md"), "--run-url", "https://run/1"]
    monkeypatch.setattr("sys.argv", [*argv, "--previous", str(previous), str(report)])
    image_cves.main()
    assert capsys.readouterr().out.strip() == "unchanged"

    previous.write_text("an older table\n\nRun: https://run/0\n")
    image_cves.main()
    assert capsys.readouterr().out.strip() == "found"

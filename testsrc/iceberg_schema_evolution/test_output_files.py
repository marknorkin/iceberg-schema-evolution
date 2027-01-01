import os

import pytest

from iceberg_schema_evolution.output_files import OutputFileError, check_output_paths, write_files


def test_files_are_written_and_replaced(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_text("old")

    write_files({str(a): "new", str(b): "é\n"})

    assert (a.read_text(encoding="utf-8"), b.read_text(encoding="utf-8")) == ("new", "é\n")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a", "b"]


def test_a_failed_write_keeps_every_earlier_file(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_text("old a")
    b.write_text("old b")

    with pytest.raises(UnicodeEncodeError):  # the second file cannot be encoded
        write_files({str(a): "new", str(b): "\ud800"})

    assert (a.read_text(), b.read_text()) == ("old a", "old b")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a", "b"]


def test_a_failed_rename_leaves_complete_files_and_no_temporary_file(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_text("old a")
    b.write_text("old b")
    replace = os.replace

    def fail_for_b(source, target):
        if target == b:
            raise OSError("no rename")
        replace(source, target)

    monkeypatch.setattr(os, "replace", fail_for_b)
    with pytest.raises(OSError, match="no rename"):
        write_files({str(a): "new", str(b): "new"})

    assert (a.read_text(), b.read_text()) == ("new", "old b")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a", "b"]


@pytest.mark.parametrize("second", ["out.md", "OUT.md", "./out.md", "sub/../out.md", "link.md"])
def test_two_options_cannot_name_one_file(tmp_path, monkeypatch, second):
    (tmp_path / "sub").mkdir()
    (tmp_path / "link.md").symlink_to("out.md")
    monkeypatch.chdir(tmp_path)

    with pytest.raises(OutputFileError, match="--report-out and --plan-out name the same file"):
        check_output_paths({"--report-out": "out.md", "--plan-out": second})


def test_an_unusable_path_is_refused(tmp_path):
    with pytest.raises(OutputFileError, match="--plan-out, .*: its directory does not exist"):
        check_output_paths({"--plan-out": str(tmp_path / "missing" / "plan.json")})
    with pytest.raises(OutputFileError, match="--report-out, .*: it is a directory"):
        check_output_paths({"--report-out": str(tmp_path)})
    check_output_paths({"--report-out": None, "--plan-out": str(tmp_path / "plan.json")})

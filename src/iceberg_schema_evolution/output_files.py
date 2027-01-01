"""The files that a dry-run writes for the reviewer and for apply."""

import os
from pathlib import Path


class OutputFileError(Exception):
    """An output path cannot be used. It is raised before the run starts to plan."""


def check_output_paths(paths: dict[str, str | None]) -> None:
    """paths: the option name and its value. Each path needs a directory, and two options cannot name one file."""
    seen: dict[str, str] = {}
    for option, path in paths.items():
        if not path:
            continue
        resolved = Path(path).resolve()
        if not resolved.parent.is_dir():
            raise OutputFileError(f"Cannot write the file of {option}, {path}: its directory does not exist.")
        if resolved.is_dir():
            raise OutputFileError(f"Cannot write the file of {option}, {path}: it is a directory.")
        # Letter case is ignored, as on the default file systems of macOS and Windows.
        other = seen.setdefault(str(resolved).casefold(), option)
        if other != option:
            raise OutputFileError(f"{other} and {option} name the same file, {path}. Use two different files.")


def write_files(contents: dict[str, str]) -> None:
    """
    Writes all temporary files first, then renames each one over its target. So a reader never sees half a file, and a
    failed write (such as a full disk) keeps every earlier file. A failed rename can leave only some files replaced:
    the run then fails, and its files must not be used.
    """
    staged = [
        ((target := Path(path)).with_name(f".{target.name}.{os.getpid()}.tmp"), target, text)
        for path, text in contents.items()
    ]
    try:
        for tmp, _, text in staged:
            tmp.write_text(text, encoding="utf-8")
        for tmp, target, _ in staged:
            os.replace(tmp, target)
    finally:
        for tmp, _, _ in staged:
            tmp.unlink(missing_ok=True)

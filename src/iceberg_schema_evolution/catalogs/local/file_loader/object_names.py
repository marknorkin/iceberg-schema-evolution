"""
Refuses the declared names that a JDBC catalog, such as the local one, cannot tell from the name of another object,
and an empty name of a database or a table.

The catalog stores a namespace as one string with dots, and PyIceberg trims that string.
"""

from collections.abc import Generator, Sequence
from contextlib import contextmanager
from pathlib import Path

from iceberg_schema_evolution.catalogs.local.config import LOCAL_ICEBERG_CATALOG_NAME
from iceberg_schema_evolution.models import IcebergSupportedObjectType, has_outer_whitespace, qualified_name


class AmbiguousNameError(ValueError):
    """A schema file declares a name that can also mean another object, or an empty name."""


def read_schema_file(file: Path) -> str:
    try:
        return file.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:  # the exception holds the bytes of the file
        raise ValueError(f"{file}: not valid UTF-8 (byte {e.start}).") from None


@contextmanager
def errors_name_the_file(file: Path) -> Generator[None, None, None]:
    try:
        yield
    except ValueError as e:
        if str(file) in str(e):
            raise
        raise type(e)(f"{file}: {e}") from None


def check_declared_name(file: Path, object_type: IcebergSupportedObjectType, parts: Sequence[str]) -> None:
    """parts is the whole declared name. Spark reads its first part as a namespace if no catalog has that name."""
    is_table = object_type is IcebergSupportedObjectType.TABLE
    namespace = parts[:-1] if is_table else parts
    prefix, db = tuple(namespace[:-1]), namespace[-1:]
    problem = None
    if prefix not in ((), (LOCAL_ICEBERG_CATALOG_NAME,)):
        problem = (
            f"the prefix {qualified_name(prefix)} is not supported. Remove a catalog name: the command line "
            "selects the target catalog. Nested namespaces are not supported"
        )
    elif any("." in p for p in parts[len(prefix) :]):
        problem = "a dot in the name of a database or a table is not supported"
    elif "" in db:
        problem = "a database name cannot be empty"
    elif "" in parts:
        problem = "a table name cannot be empty"
    elif any(has_outer_whitespace(p) for p in db):
        problem = "a database name cannot start or end with whitespace"
    if problem:
        kind = "Table" if is_table else "Database"
        raise AmbiguousNameError(f"{kind} {qualified_name(parts)} (in {file}): {problem}.")

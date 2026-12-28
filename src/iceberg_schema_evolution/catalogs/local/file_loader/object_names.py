"""
Refuses the declared names that a JDBC catalog, such as the local one, cannot tell from the name of another object.

The catalog stores a namespace as one string with dots, and PyIceberg trims that string.
"""

from pathlib import Path

from iceberg_schema_evolution.catalogs.local.config import LOCAL_ICEBERG_CATALOG_NAME
from iceberg_schema_evolution.models import has_outer_whitespace, qualified_name


class AmbiguousNameError(ValueError):
    """A schema file declares a name that can also mean another object."""


def check_declared_name(file: Path, catalog: str | None, db: str | None, table: str | None) -> None:
    """catalog is the part before the database name. Spark reads it as a namespace if no catalog has that name."""
    parts = [p for p in (catalog, db, table) if p is not None]
    problem = None
    if catalog is not None and catalog != LOCAL_ICEBERG_CATALOG_NAME:
        problem = (
            f"the prefix {qualified_name((catalog,))} is not supported. Remove a catalog name: the command line "
            "selects the target catalog. Nested namespaces are not supported"
        )
    elif any("." in p for p in (db, table) if p is not None):
        problem = "a dot in the name of a database or a table is not supported"
    elif db is not None and has_outer_whitespace(db):
        problem = "a database name cannot start or end with whitespace"
    if problem:
        kind = "Database" if table is None else "Table"
        raise AmbiguousNameError(f"{kind} {qualified_name(parts)} (in {file}): {problem}.")

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import validate

from iceberg_schema_evolution.models import (
    CATALOG_MANAGED_NAMESPACE_PROPERTIES,
    CATALOG_MANAGED_TABLE_PROPERTIES,
    RESERVED_NAMESPACE_PREFIX,
    is_reserved_namespace,
    reject_refused_table_properties,
)

SCHEMA_DIR = Path(__file__).parent


def _load_json_file(filename: str) -> dict[str, Any]:
    """Helper to load a single JSON file."""
    file_path = (SCHEMA_DIR / f"{filename}.json").resolve()
    with file_path.open("r") as f:
        return json.load(f)


@lru_cache(maxsize=1)
def get_schemas() -> dict[str, Any]:
    """
    Lazy-loads schema definitions.
    The @lru_cache decorator caches the return value, so this logic runs only once per process execution.
    """
    return {"DATABASE": _load_json_file("db_yaml_schema_def"), "TABLE": _load_json_file("table_yaml_schema")}


def validate_yaml_schema(parsed_yaml_content: dict) -> None:
    kind = parsed_yaml_content.get("kind").upper()

    # Call the cached function
    schemas = get_schemas()

    if kind not in schemas:
        raise ValueError(f"Unknown or missing 'kind': {kind}. Allowed: {list(schemas.keys())}")

    validate(instance=parsed_yaml_content, schema=schemas[kind])

    _reject_reserved_namespace(parsed_yaml_content)
    if kind == "TABLE":
        _reject_catalog_managed_table_properties(parsed_yaml_content)
        reject_refused_table_properties(
            f"{parsed_yaml_content['database_name']}.{parsed_yaml_content['table_name']}",
            parsed_yaml_content.get("properties") or {},
        )
    else:
        _reject_catalog_managed_namespace_properties(parsed_yaml_content)


def _reject_reserved_namespace(parsed_yaml: dict) -> None:
    db, table = parsed_yaml["database_name"], parsed_yaml.get("table_name")
    if is_reserved_namespace(db):
        raise ValueError(
            f"{f'Table {db}.{table}' if table else f'Database {db}'}: database names that start with "
            f"'{RESERVED_NAMESPACE_PREFIX}' are reserved for this tool, in any letter case; use another name."
        )


def _reject_catalog_managed_table_properties(table_yaml: dict) -> None:
    """A table's location and owner are decided by the target catalog; the tool never sends them to the target."""
    reserved = sorted(k for k in (table_yaml.get("properties") or {}) if k.lower() in CATALOG_MANAGED_TABLE_PROPERTIES)
    if reserved:
        raise ValueError(
            f"Table {table_yaml['database_name']}.{table_yaml['table_name']}: properties {reserved} are reserved and "
            f"managed by the catalog; remove them. To place tables in a specific location, set 'location' on the "
            f"Database definition."
        )


def _reject_catalog_managed_namespace_properties(db_yaml: dict) -> None:
    """Spark sets the namespace owner itself and the catalog owns the 'exists' marker; neither can be declared."""
    props = db_yaml.get("properties") or {}
    reserved = sorted(k for k in props if k.lower() in CATALOG_MANAGED_NAMESPACE_PROPERTIES)
    if reserved:
        raise ValueError(
            f"Database {db_yaml['database_name']}: properties {reserved} are reserved and managed by the catalog; "
            f"remove them."
        )

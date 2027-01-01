import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft7Validator, ValidationError
from jsonschema.exceptions import best_match

from iceberg_schema_evolution.catalogs.local.file_loader.yaml_schema_files.yaml_parse import InvalidYamlError
from iceberg_schema_evolution.models import (
    CATALOG_MANAGED_NAMESPACE_PROPERTIES,
    CATALOG_MANAGED_TABLE_PROPERTIES,
    RESERVED_NAMESPACE_PREFIX,
    IcebergSupportedObjectType,
    is_reserved_namespace,
    qualified_name,
    reject_hidden_properties,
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
    kind = str(parsed_yaml_content.get("kind")).upper()

    # Call the cached function
    schemas = get_schemas()

    if kind not in schemas:
        raise ValueError(f"Unknown or missing 'kind'. Allowed: {list(schemas.keys())}")

    _reject_hidden_properties(parsed_yaml_content, kind)
    if error := best_match(Draft7Validator(schemas[kind]).iter_errors(parsed_yaml_content)):
        raise InvalidYamlError(_describe(error))

    _reject_reserved_namespace(parsed_yaml_content)
    if kind == "TABLE":
        _reject_catalog_managed_table_properties(parsed_yaml_content)
    else:
        _reject_catalog_managed_namespace_properties(parsed_yaml_content)


def _describe(error: ValidationError) -> str:
    """
    The place and the rule. The message of jsonschema quotes the invalid value. Only for a missing or an unknown field
    it names just the fields.
    """
    if error.validator in ("required", "additionalProperties"):
        return f"Invalid definition: {error.json_path}: {error.message}."
    if error.validator == "const":
        problem = f"must be {error.validator_value!r}"
    elif error.validator == "enum":
        problem = f"must be one of {error.validator_value}"
    elif error.validator == "type":
        problem = f"must be of type {error.validator_value!r}"
    elif error.validator == "pattern":
        problem = f"does not match {error.validator_value!r}"
    elif error.validator == "not":
        problem = "must not hold a line break"
    else:
        problem = f"breaks the rule {error.validator}: {error.validator_value}"
    return f"Invalid definition: {error.json_path}: {problem}. The value is not shown."


def _reject_hidden_properties(content: dict, kind: str) -> None:
    """Runs first, so that the error for a sensitive key does not depend on the rest of the file."""
    properties = content.get("properties")
    if isinstance(properties, dict):
        object_type = IcebergSupportedObjectType.TABLE if kind == "TABLE" else IcebergSupportedObjectType.NAMESPACE
        names = [content.get("database_name"), content.get("table_name")]
        name = qualified_name(str(n) for n in names if n is not None)
        reject_hidden_properties(object_type, name, (str(k) for k in properties))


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

from collections.abc import Generator
from pathlib import Path

from iceberg_schema_evolution.catalogs.local.file_loader.file_loader_models import (
    DDLsFileFormat,
    FileInfo,
    LoadedDatabase,
    LoadedDDLs,
    LoadedTable,
)
from iceberg_schema_evolution.catalogs.local.file_loader.object_names import (
    check_declared_name,
    errors_name_the_file,
    read_schema_file,
)
from iceberg_schema_evolution.catalogs.local.file_loader.yaml_schema_files.yaml_parse import (
    extract_iceberg_object_identifier,
    parse_yaml,
)
from iceberg_schema_evolution.catalogs.local.file_loader.yaml_schema_files.yaml_schema_definitions.schema_validator import (  # noqa: E501
    validate_yaml_schema,
)
from iceberg_schema_evolution.models import IcebergIdentifier, IcebergSupportedObjectType


def load_schemas_from_directory(schemas_dir: str) -> LoadedDDLs:
    result: LoadedDDLs = LoadedDDLs(databases={})

    # Store tables here to process in the second pass
    pending_tables: list[tuple[IcebergIdentifier, Path, dict]] = []

    # PASS 1: Load Databases & Collect Tables
    for yaml_file in _find_files(schemas_dir, DDLsFileFormat.YAML):
        raw_yaml_file_content: str = read_schema_file(yaml_file)
        with errors_name_the_file(yaml_file):
            parsed_yaml_content: dict = parse_yaml(raw_yaml_file_content)

            _check_declared_name(yaml_file, parsed_yaml_content)
            validate_yaml_schema(parsed_yaml_content)

            identifier: IcebergIdentifier = extract_iceberg_object_identifier(parsed_yaml_content)

        match identifier.type:
            case IcebergSupportedObjectType.NAMESPACE:
                # Load Databases IMMEDIATELY
                if identifier.db not in result.databases:
                    result.databases[identifier.db] = LoadedDatabase(
                        identifier=identifier,
                        file_info=FileInfo(file_path=yaml_file, file_content=parsed_yaml_content),
                        tables=[],
                    )
            case IcebergSupportedObjectType.TABLE:
                # DEFER Tables. Do not process them yet.
                pending_tables.append((identifier, yaml_file, parsed_yaml_content))

    # PASS 2: Process Tables
    for identifier, yaml_file, parsed_yaml_content in pending_tables:
        db_name = identifier.db

        if db_name not in result.databases:
            raise ValueError(
                f"Table {identifier.fully_qualified_name} (in {yaml_file.name}) references "
                f"unknown database '{db_name}'. Ensure the database YAML exists."
            )

        loaded_table = LoadedTable(
            identifier=identifier,
            file_info=FileInfo(file_path=yaml_file, file_content=parsed_yaml_content),
            declared_properties={k: str(v) for k, v in (parsed_yaml_content.get("properties") or {}).items()},
        )
        result.databases[db_name].tables.append(loaded_table)

    return result


def _check_declared_name(yaml_file: Path, content: object) -> None:
    """Runs before the JSON Schema check, whose error does not name the file. That check reports every other problem."""
    if isinstance(content, dict):
        is_table = "table_name" in content
        names = (
            [content.get("database_name"), content.get("table_name")] if is_table else [content.get("database_name")]
        )
        if all(isinstance(name, str) for name in names):
            object_type = IcebergSupportedObjectType.TABLE if is_table else IcebergSupportedObjectType.NAMESPACE
            check_declared_name(yaml_file, object_type, names)


def _find_files(schemas_dir: str, ddl_format: DDLsFileFormat) -> Generator[Path, None, None]:
    root_path = Path(schemas_dir)
    valid_extensions = ddl_format.file_extensions  # e.g., {'.yaml', '.yml'}

    # 1. Walk the tree once
    for path in root_path.rglob("*"):
        # 2. Filter by checking if the suffix is in your allowed set
        if path.is_file() and path.suffix.lower() in valid_extensions:
            yield path

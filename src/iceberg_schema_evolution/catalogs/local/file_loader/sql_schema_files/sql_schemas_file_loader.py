from pathlib import Path

from iceberg_schema_evolution.catalogs.local.file_loader.file_loader_models import (
    FileInfo,
    LoadedDatabase,
    LoadedDDLs,
    LoadedTable,
)
from iceberg_schema_evolution.catalogs.local.file_loader.object_names import check_declared_name
from iceberg_schema_evolution.catalogs.local.file_loader.sql_schema_files.sql_parse import (
    extract_declared_properties,
    extract_iceberg_object_identifier,
    extract_name_parts,
)
from iceberg_schema_evolution.models import IcebergSupportedObjectType


def load_schemas_from_directory(schemas_dir: str) -> LoadedDDLs:
    result = LoadedDDLs(databases={})

    # temporarily store table info here to process in the second pass
    pending_tables = []

    # PASS 1: Load Databases & Collect Tables
    for sql_file in Path(schemas_dir).rglob("*.sql"):
        ddl_sql = sql_file.read_text()
        identifier = extract_iceberg_object_identifier(ddl_sql)
        check_declared_name(sql_file, identifier.type, extract_name_parts(ddl_sql))

        match identifier.type:
            case IcebergSupportedObjectType.NAMESPACE:
                # add Databases IMMEDIATELY so they exist for reference later
                if identifier.db not in result.databases:
                    result.databases[identifier.db] = LoadedDatabase(
                        identifier=identifier, file_info=FileInfo(file_path=sql_file, file_content=ddl_sql), tables=[]
                    )
            case IcebergSupportedObjectType.TABLE:
                # DEFER Tables. Do not process them yet.
                pending_tables.append((identifier, sql_file, ddl_sql))

    # PASS 2: Process Tables
    for identifier, sql_file, ddl_sql in pending_tables:
        db_name = identifier.db

        if db_name not in result.databases:
            raise ValueError(
                f"Table {identifier.fully_qualified_name} (in {sql_file.name}) references "
                f"unknown database '{db_name}'. Ensure a CREATE DATABASE file exists."
            )

        loaded_table = LoadedTable(
            identifier=identifier,
            file_info=FileInfo(file_path=sql_file, file_content=ddl_sql),
            declared_properties=extract_declared_properties(ddl_sql),
        )
        result.databases[db_name].tables.append(loaded_table)

    return result

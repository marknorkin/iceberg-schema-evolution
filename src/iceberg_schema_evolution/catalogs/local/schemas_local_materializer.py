import logging

from pyspark.sql import SparkSession

from iceberg_schema_evolution.catalogs.local.file_loader.file_loader_models import (
    DDLsFileFormat,
    LoadedDDLs,
)
from iceberg_schema_evolution.catalogs.local.file_loader.yaml_schema_files import yaml_to_sql_convertor
from iceberg_schema_evolution.catalogs.local.local_catalog import apply_declared_ddl_locally
from iceberg_schema_evolution.models import IcebergSupportedObjectType

logger = logging.getLogger(__name__)


def materialize_local_state(spark: SparkSession, loaded_ddls: LoadedDDLs, ddls_file_format: DDLsFileFormat):
    """
    Applies all loaded DDLs to the local Spark/JDBC catalog to create the 'Desired State'.
    """
    logger.info("🚀 Materializing local state in Spark...")

    # 1. Create Databases first
    for db_name, loaded_db in loaded_ddls.databases.items():
        if ddls_file_format is DDLsFileFormat.SQL:
            db_ddl = loaded_db.file_info.file_content
        else:
            db_ddl = yaml_to_sql_convertor.convert(
                loaded_db.file_info.file_content, IcebergSupportedObjectType.NAMESPACE
            )

        apply_declared_ddl_locally(spark, db_ddl, (loaded_db.identifier, loaded_db.file_info.file_path))

        # 2. Create Tables within this Database
        for loaded_table in loaded_db.tables:
            if ddls_file_format is DDLsFileFormat.SQL:
                table_ddl = loaded_table.file_info.file_content
            else:
                table_ddl = yaml_to_sql_convertor.convert(
                    loaded_table.file_info.file_content, IcebergSupportedObjectType.TABLE
                )

            apply_declared_ddl_locally(spark, table_ddl, (loaded_table.identifier, loaded_table.file_info.file_path))

    logger.info("✓ Local state materialized successfully.")

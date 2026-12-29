from pathlib import Path

import pytest

from iceberg_schema_evolution.catalogs.local.file_loader.file_loader_models import (
    DDLsFileFormat,
    FileInfo,
    LoadedDatabase,
    LoadedDDLs,
    LoadedTable,
)
from iceberg_schema_evolution.catalogs.local.file_loader.sql_schema_files.sql_parse import DisallowedDDLError
from iceberg_schema_evolution.catalogs.local.file_loader.yaml_schema_files.yaml_schemas_file_loader import (  # noqa: E501
    load_schemas_from_directory,
)
from iceberg_schema_evolution.catalogs.local.schemas_local_materializer import materialize_local_state
from iceberg_schema_evolution.models import IcebergIdentifier, IcebergSupportedObjectType


@pytest.mark.parametrize("wrong", ["database", "table"])
def test_a_name_that_spark_reads_differently_stops_the_run(spark_session, source_ice_catalog, unique_db_name, wrong):
    """The loader's name is wrong here on purpose, so the test does not depend on the sqlglot version."""
    db = "other" if wrong == "database" else unique_db_name
    table = LoadedTable(
        identifier=IcebergIdentifier(None, unique_db_name, "other", IcebergSupportedObjectType.TABLE),
        file_info=FileInfo(Path("table.sql"), f"CREATE TABLE {unique_db_name}.t (id INT) USING iceberg"),
    )
    database = LoadedDatabase(
        identifier=IcebergIdentifier(None, db, None, IcebergSupportedObjectType.NAMESPACE),
        file_info=FileInfo(Path("database.sql"), f"CREATE DATABASE {unique_db_name}"),
        tables=[table],
    )

    with pytest.raises(DisallowedDDLError, match=rf"\(in {wrong}\.sql\): Spark reads the name as {unique_db_name}"):
        materialize_local_state(spark_session, LoadedDDLs({db: database}), DDLsFileFormat.SQL)

    assert not source_ice_catalog.table_exists((unique_db_name, "t"))


def test_materialize_local_state_sql_happy_path(spark_session, unique_db_name, source_test_catalog_name):
    """
    Scenario: Successfully materialize resources defined in raw SQL files.
    Integration Test: Real Spark + Real Objects + Real SQL.
    """
    # given
    db_name = unique_db_name
    table_name = "tbl_sql"
    full_db_name = f"{source_test_catalog_name}.{db_name}"
    full_table_name = f"{full_db_name}.{table_name}"

    db_sql = f"CREATE DATABASE {full_db_name}"
    table_sql = f"CREATE TABLE {full_table_name} (id bigint, data string) USING iceberg"
    db_ident = IcebergIdentifier(
        catalog=source_test_catalog_name, db=db_name, table="", type=IcebergSupportedObjectType.NAMESPACE
    )
    table_ident = IcebergIdentifier(
        catalog=source_test_catalog_name, db=db_name, table=table_name, type=IcebergSupportedObjectType.TABLE
    )
    loaded_table = LoadedTable(
        identifier=table_ident, file_info=FileInfo(file_path=Path("dummy/path/tbl.sql"), file_content=table_sql)
    )

    loaded_db = LoadedDatabase(
        identifier=db_ident,
        file_info=FileInfo(file_path=Path("dummy/path/db.sql"), file_content=db_sql),
        tables=[loaded_table],
    )
    loaded_ddls = LoadedDDLs(databases={db_name: loaded_db})

    # when
    materialize_local_state(spark_session, loaded_ddls, DDLsFileFormat.SQL)

    # then
    assert spark_session.catalog.databaseExists(full_db_name)
    assert spark_session.catalog.tableExists(full_table_name)

    cols = spark_session.table(full_table_name).columns
    assert "id" in cols
    assert "data" in cols


def test_materialize_local_state_yaml_happy_path(spark_session, unique_db_name, source_test_catalog_name, tmp_path):
    """
    Scenario: Successfully materialize resources defined in YAML dictionaries.
    Integration Test: Real Spark + Real Objects + Real 'convert' logic.
    """
    # given
    db_name = unique_db_name
    table_name = "tbl_yaml"
    full_db_name = f"{source_test_catalog_name}.{db_name}"
    full_table_name = f"{full_db_name}.{table_name}"

    input_dir = tmp_path / "inputs"
    input_dir.mkdir()

    db_yaml = f"""
    kind: Database
    database_name: {db_name}
    comment: Test Database from YAML
    properties:
      custom_db_tag: foo
    """

    table_yaml = f"""
    kind: Table
    database_name: {db_name}
    table_name: {table_name}
    format: iceberg
    columns:
      - name: pk
        type: int
      - name: info
        type: string
    properties:
      custom_table_tag: bar
    """

    db_file = input_dir / "01_db.yaml"
    db_file.write_text(db_yaml)

    table_file = input_dir / "02_table.yaml"
    table_file.write_text(table_yaml)

    # when
    loaded_ddls: LoadedDDLs = load_schemas_from_directory(str(input_dir))

    # when
    materialize_local_state(spark_session, loaded_ddls, DDLsFileFormat.YAML)

    # then
    assert spark_session.catalog.databaseExists(full_db_name)
    assert spark_session.catalog.tableExists(full_table_name)

    schema = spark_session.table(full_table_name).schema
    assert schema["pk"].dataType.simpleString() == "int"
    assert schema["info"].dataType.simpleString() == "string"

    db_props = spark_session.sql(f"DESCRIBE DATABASE EXTENDED {full_db_name}").collect()
    prop_found = any("custom_db_tag" in str(row) and "foo" in str(row) for row in db_props)
    assert prop_found, "Database property 'custom_db_tag' was not set correctly"

    table_props = spark_session.sql(f"DESCRIBE TABLE EXTENDED {full_table_name}").collect()
    prop_found = any("custom_table_tag" in str(row) and "bar" in str(row) for row in table_props)
    assert prop_found, "Database property 'custom_table_tag' was not set correctly"


def test_materialize_local_state_comments_with_apostrophes(
    spark_session, unique_db_name, source_test_catalog_name, tmp_path
):
    """
    Scenario: free-text values containing quotes and backslashes reach Spark intact, in both formats.
    """
    # given
    full_db_name = f"{source_test_catalog_name}.{unique_db_name}"
    input_dir = tmp_path / "inputs"
    input_dir.mkdir()
    (input_dir / "01_db.yaml").write_text(
        f'kind: Database\ndatabase_name: {unique_db_name}\ncomment: "The team\'s database"\n'
    )
    (input_dir / "02_table.yaml").write_text(
        f"""
kind: Table
database_name: {unique_db_name}
table_name: customers
format: iceberg
comment: "customer's table"
columns:
  - name: id
    type: bigint
    comment: 'customer''s id, C:\\ids'
"""
    )
    sql_table = f"CREATE TABLE {full_db_name}.orders (id BIGINT COMMENT 'order\\'s id') USING iceberg"
    db_ident = IcebergIdentifier(source_test_catalog_name, unique_db_name, None, IcebergSupportedObjectType.NAMESPACE)
    table_ident = IcebergIdentifier(
        source_test_catalog_name, unique_db_name, "orders", IcebergSupportedObjectType.TABLE
    )

    # when
    loaded_ddls = load_schemas_from_directory(str(input_dir))
    materialize_local_state(spark_session, loaded_ddls, DDLsFileFormat.YAML)
    materialize_local_state(
        spark_session,
        LoadedDDLs(
            databases={
                unique_db_name: LoadedDatabase(
                    identifier=db_ident,
                    file_info=FileInfo(
                        file_path=Path("db.sql"), file_content=f"CREATE DATABASE IF NOT EXISTS {full_db_name}"
                    ),
                    tables=[
                        LoadedTable(
                            identifier=table_ident, file_info=FileInfo(file_path=Path("t.sql"), file_content=sql_table)
                        )
                    ],
                )
            }
        ),
        DDLsFileFormat.SQL,
    )

    # then
    customers = spark_session.table(f"{full_db_name}.customers").schema
    assert customers["id"].metadata.get("comment") == "customer's id, C:\\ids"
    orders = spark_session.table(f"{full_db_name}.orders").schema
    assert orders["id"].metadata.get("comment") == "order's id"
    table_comment = [
        r for r in spark_session.sql(f"DESCRIBE TABLE EXTENDED {full_db_name}.customers").collect() if r[0] == "Comment"
    ]
    assert table_comment and table_comment[0][1] == "customer's table"
    db_rows = spark_session.sql(f"DESCRIBE DATABASE EXTENDED {full_db_name}").collect()
    assert any(r[0] == "Comment" and r[1] == "The team's database" for r in db_rows)

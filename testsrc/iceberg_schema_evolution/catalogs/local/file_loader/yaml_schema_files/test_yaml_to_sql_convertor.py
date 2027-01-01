import pytest
import yaml

from iceberg_schema_evolution.catalogs.local.file_loader.sql_schema_files.sql_parse import DisallowedDDLError
from iceberg_schema_evolution.catalogs.local.file_loader.yaml_schema_files.yaml_to_sql_convertor import (
    convert,
    sql_identifier,
    sql_string,
)
from iceberg_schema_evolution.models import IcebergSupportedObjectType


def _normalize_sql(sql: str) -> str:
    """
    Helper to normalize SQL strings for comparison.
    Removes newlines and collapses multiple spaces into a single space.
    """
    return " ".join(sql.split())


def test_convert_namespace_minimal():
    # given: A minimal database definition in YAML
    yaml_str = """
    database_name: marketing_prod
    """
    yaml_content = yaml.safe_load(yaml_str)

    # when: Converted to SQL
    result = convert(yaml_content, IcebergSupportedObjectType.NAMESPACE)

    # then: It generates a simple CREATE DATABASE statement
    expected = "CREATE DATABASE `marketing_prod` ;"
    assert _normalize_sql(result) == _normalize_sql(expected)


def test_convert_namespace_full_options():
    # given: A comprehensive database definition
    yaml_str = """
    database_name: marketing_prod
    comment: "Primary marketing data"
    location: "s3://my-datalake/marketing.db"
    properties:
      team: data_team
      cost_center: "1234"
    """
    yaml_content = yaml.safe_load(yaml_str)

    # when
    result = convert(yaml_content, IcebergSupportedObjectType.NAMESPACE)

    # then: All clauses (COMMENT, LOCATION, DBPROPERTIES) are present
    expected = """
               CREATE
               DATABASE `marketing_prod`
        COMMENT 'Primary marketing data'
        LOCATION 's3://my-datalake/marketing.db'
        WITH DBPROPERTIES (
            'team' = 'data_team',
            'cost_center' = '1234'
        ) ; \
               """
    assert _normalize_sql(result) == _normalize_sql(expected)


def test_convert_table_minimal():
    # given: Minimal table definition
    yaml_str = """
    database_name: marketing
    table_name: clicks
    format: iceberg
    columns:
      - name: id
        type: int
    """
    yaml_content = yaml.safe_load(yaml_str)

    # when
    result = convert(yaml_content, IcebergSupportedObjectType.TABLE)

    # then
    expected = "CREATE TABLE `marketing`.`clicks` ( `id` int ) USING iceberg ;"
    assert _normalize_sql(result) == _normalize_sql(expected)


def test_convert_table_complex_columns():
    # given: Columns with nullability checks and comments
    yaml_str = """
    database_name: marketing
    table_name: users
    format: iceberg
    columns:
      - name: user_id
        type: bigint
        nullable: false
        comment: "PK"
      - name: email
        type: string
        # nullable defaults to true/undefined in Jinja if omitted
      - name: age
        type: int
        comment: "User age"
    """
    yaml_content = yaml.safe_load(yaml_str)

    # when
    result = convert(yaml_content, IcebergSupportedObjectType.TABLE)

    # then: Verify NOT NULL and COMMENT placement
    expected_cols = "( `user_id` bigint NOT NULL COMMENT 'PK', `email` string, `age` int COMMENT 'User age' )"
    assert _normalize_sql(expected_cols) in _normalize_sql(result)


def test_convert_table_partitioning():
    # given: Table with partition transforms
    yaml_str = """
    database_name: marketing
    table_name: events
    format: iceberg
    columns:
      - name: ts
        type: timestamp
      - name: id
        type: int
    partitioning:
      - days(ts)
      - bucket(16, id)
    """
    yaml_content = yaml.safe_load(yaml_str)

    # when
    result = convert(yaml_content, IcebergSupportedObjectType.TABLE)

    # then
    assert "PARTITIONED BY ( days(ts), bucket(16, id) )" in _normalize_sql(result)


def test_convert_table_sort_order_is_rejected():
    # given: Spark's CREATE TABLE has no WRITE ORDERED BY clause, so a sort order cannot be rendered
    yaml_content = yaml.safe_load(
        """
    database_name: marketing
    table_name: events
    format: iceberg
    columns: [{name: ts, type: timestamp}]
    sort_order: [ts DESC]
    """
    )

    # then
    with pytest.raises(DisallowedDDLError, match=r"Table marketing\.events: 'sort_order' is not supported"):
        convert(yaml_content, IcebergSupportedObjectType.TABLE)


def test_convert_table_properties_and_comment():
    # given: Table properties and table-level comment
    yaml_str = """
    database_name: marketing
    table_name: events
    format: iceberg
    comment: "All raw events"
    columns:
      - name: id
        type: int
    properties:
      write.format.default: parquet
      history.expire.max-snapshot-age-ms: "86400000"
    """
    yaml_content = yaml.safe_load(yaml_str)

    # when
    result = convert(yaml_content, IcebergSupportedObjectType.TABLE)

    # then
    normalized = _normalize_sql(result)
    assert "COMMENT 'All raw events'" in normalized
    assert (
        "TBLPROPERTIES ( 'write.format.default' = 'parquet', 'history.expire.max-snapshot-age-ms' = '86400000' )"
        in normalized
    )


def test_convert_unsupported_type():
    # given: An invalid object type passed to the function
    # Note: dict input is irrelevant here as it fails before reading it
    yaml_content = {}

    # when/then
    with pytest.raises(ValueError) as excinfo:
        # Passing a string or invalid Enum value to trigger the default case
        convert(yaml_content, "UNKNOWN_TYPE")

    assert "Unsupported object type" in str(excinfo.value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [("plain", "'plain'"), ("customer's id", r"'customer\'s id'"), ("a\\b", r"'a\\b'"), (r"\'", r"'\\\''"), (5, "'5'")],
)
def test_sql_string_escapes_quotes_and_backslashes(value, expected):
    assert sql_string(value) == expected


@pytest.mark.parametrize(("value", "expected"), [("events", "`events`"), ("a`b", "`a``b`")])
def test_sql_identifier_backtick_quotes(value, expected):
    assert sql_identifier(value) == expected


def test_convert_table_comment_with_apostrophe_and_backslash():
    # given: free text that used to break out of the string literal
    yaml_content = {
        "database_name": "marketing",
        "table_name": "customers",
        "comment": "customer's table",
        "columns": [{"name": "id", "type": "bigint", "comment": "customer's id, C:\\ids\\"}],
        "properties": {"note": "it's here"},
    }

    # when
    result = convert(yaml_content, IcebergSupportedObjectType.TABLE)

    # then: each value stays inside its own literal
    normalized = _normalize_sql(result)
    assert r"`id` bigint COMMENT 'customer\'s id, C:\\ids\\'" in normalized
    assert r"COMMENT 'customer\'s table'" in normalized
    assert r"'note' = 'it\'s here'" in normalized


def test_convert_namespace_comment_with_apostrophe():
    result = convert(
        {"database_name": "marketing", "comment": "Marketing's data", "location": "s3://b/it's"},
        IcebergSupportedObjectType.NAMESPACE,
    )
    assert r"COMMENT 'Marketing\'s data' LOCATION 's3://b/it\'s'" in _normalize_sql(result)


def _table(**overrides) -> dict:
    return {
        "database_name": "marketing",
        "table_name": "events",
        "columns": [{"name": "id", "type": "int"}],
    } | overrides


@pytest.mark.parametrize(
    ("yaml_content", "match"),
    [
        # a column type is one data type, nothing more
        (_table(columns=[{"name": "id", "type": "int) USING iceberg AS SELECT 1 --"}]), "column type"),
        (_table(columns=[{"name": "id", "type": "int, other int"}]), "column type"),
        (_table(columns=[{"name": "id", "type": "int) USING jdbc OPTIONS (url 'x') --"}]), "column type"),
        # a partition entry is one column or transform
        (_table(partitioning=["id) AS SELECT 1 --"]), "partition field"),
        (_table(partitioning=["java_method('java.lang.System', 'getenv', 'X')"]), "partition field"),
        (_table(partitioning=["id) TBLPROPERTIES ('k' = 'v'"]), "partition field"),
        # a comment continued by a trailing backslash would swallow the start of the next rendered line in Spark
        (_table(columns=[{"name": "id", "type": "int -- \\", "comment": "x"}]), "column type"),
        (_table(partitioning=["days(ts) -- \\"], comment="x"), "partition field"),
        # variable references, which Spark would expand before parsing if substitution were on
        (_table(comment="${env:HOME}"), "variable reference"),
        (_table(columns=[{"name": "id", "type": "int", "comment": "${system:user.home}"}]), "variable reference"),
        (_table(properties={"k": "${env:HOME}"}), "variable reference"),
    ],
)
def test_convert_table_rejects_injected_sql(yaml_content, match):
    with pytest.raises(DisallowedDDLError, match=match):
        convert(yaml_content, IcebergSupportedObjectType.TABLE)


@pytest.mark.parametrize(
    "yaml_content",
    [
        # quoted values cannot leave their literal or identifier, so these declare odd but inert names and comments
        _table(table_name="events` AS SELECT 1 --"),
        _table(comment="x' AS SELECT 1 --"),
        _table(columns=[{"name": "id` int) AS SELECT 1 --", "type": "int"}]),
        _table(properties={"k": "v') AS SELECT 1 --"}),
    ],
)
def test_convert_table_quotes_values_that_look_like_sql(yaml_content):
    result = convert(yaml_content, IcebergSupportedObjectType.TABLE)
    assert "AS SELECT 1 --" in result  # still there, but only inside a literal or identifier


def test_convert_namespace_quotes_values_that_look_like_sql():
    result = convert(
        {"database_name": "marketing", "comment": "x' LOCATION 'y", "properties": {"k') AS SELECT 1 --": "v"}},
        IcebergSupportedObjectType.NAMESPACE,
    )
    assert "LOCATION" not in _normalize_sql(result).replace(r"x\' LOCATION \'y", "")


def test_convert_namespace_rejects_variable_references():
    with pytest.raises(DisallowedDDLError, match="variable reference"):
        convert({"database_name": "marketing", "comment": "${env:HOME}"}, IcebergSupportedObjectType.NAMESPACE)


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("type", "int 'sentinel'", "Table db.t, column id: column type"),
        ("type", "int, x int comment 'sentinel'", "Table db.t, column id: column type"),
        ("partitioning", "bucket('sentinel', id)", "Table db.t, partitioning entry 2: partition field"),
        ("partitioning", "id, 'sentinel'", "Table db.t, partitioning entry 2: partition field"),
    ],
)
def test_an_invalid_fragment_is_located_and_not_quoted(field, value, match):
    content = {"kind": "Table", "database_name": "db", "table_name": "t", "format": "iceberg"}
    content["columns"] = [{"name": "id", "type": value if field == "type" else "int"}]
    if field == "partitioning":
        content["partitioning"] = ["id", value]

    with pytest.raises(ValueError, match=match) as error:
        convert(content, IcebergSupportedObjectType.TABLE)
    assert "sentinel" not in str(error.value)
    assert error.value.__suppress_context__ or error.value.__context__ is None

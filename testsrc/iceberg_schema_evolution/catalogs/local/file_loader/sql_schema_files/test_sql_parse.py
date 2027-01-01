import re

import pytest

from iceberg_schema_evolution.catalogs.local.file_loader.sql_schema_files.sql_parse import (
    DisallowedDDLError,
    _split_namespace_properties,
    check_column_type,
    check_partition_field,
    extract_declared_properties,
    extract_iceberg_object_identifier,
)
from iceberg_schema_evolution.catalogs.local.local_catalog import check_declared_ddl_with_spark
from iceberg_schema_evolution.models import IcebergIdentifier, IcebergSupportedObjectType


def test_extract_iceberg_object_identifier_db_if_not_exists():
    # given
    sql = """
          CREATE
          DATABASE IF NOT EXISTS marketing_prod_db
    COMMENT 'Primary container for all marketing clickstream and campaign data.'; \
          """
    # when
    result: IcebergIdentifier = extract_iceberg_object_identifier(sql)
    # then
    assert result == IcebergIdentifier(None, "marketing_prod_db", None, IcebergSupportedObjectType.NAMESPACE)


def test_extract_iceberg_object_identifier_db_with_comment():
    # given
    sql = """
          CREATE
          DATABASE marketing_prod_db COMMENT 'Primary container for all marketing clickstream and campaign data.'; \
          """
    # when
    result: IcebergIdentifier = extract_iceberg_object_identifier(sql)
    # then
    assert result == IcebergIdentifier(None, "marketing_prod_db", None, IcebergSupportedObjectType.NAMESPACE)


def test_extract_iceberg_object_identifier_db():
    # given
    sql = """
          CREATE
          DATABASE marketing_prod_db; \
          """
    # when
    result: IcebergIdentifier = extract_iceberg_object_identifier(sql)
    # then
    assert result == IcebergIdentifier(None, "marketing_prod_db", None, IcebergSupportedObjectType.NAMESPACE)


def test_extract_iceberg_object_identifier_db_with_catalog():
    # given
    sql = """
          CREATE
          DATABASE my_catalog.marketing_prod_db; \
          """
    # when
    result: IcebergIdentifier = extract_iceberg_object_identifier(sql)
    # then
    assert result == IcebergIdentifier("my_catalog", "marketing_prod_db", None, IcebergSupportedObjectType.NAMESPACE)


def test_extract_iceberg_object_identifier_db_location():
    # given
    sql = """
          CREATE
          DATABASE IF NOT EXISTS marketing_prod_db
    LOCATION 's3://my-datalake-bucket/warehouse/marketing_prod.db'; \
          """
    # when
    result: IcebergIdentifier = extract_iceberg_object_identifier(sql)
    # then
    assert result == IcebergIdentifier(None, "marketing_prod_db", None, IcebergSupportedObjectType.NAMESPACE)


def test_extract_iceberg_object_identifier_db_with_dbproperties():
    # given
    sql = """
          CREATE
          DATABASE marketing_prod_db
    WITH DBPROPERTIES (
        'environment' = 'production',
        'cost_center' = 'mkt_101',
        'creation_date' = '2023-10-27'
    ); \
          """
    # when
    result: IcebergIdentifier = extract_iceberg_object_identifier(sql)
    # then
    assert result == IcebergIdentifier(None, "marketing_prod_db", None, IcebergSupportedObjectType.NAMESPACE)


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE DATABASE cat.sales WITH PROPERTIES ('k'='v')",
        "create schema if not exists cat.sales comment 'c' location 's3://b/sales.db' with dbproperties ('k'='v');",
        # the clause may come before COMMENT/LOCATION, and contain comments, quotes and parentheses
        """CREATE DATABASE cat.sales
           WITH DBPROPERTIES ( -- note (with a paren
             'k' = 'v (1)', 'it''s' = ')', team.name = 'x'
           )
           LOCATION 's3://b/sales.db'""",
    ],
)
def test_extract_iceberg_object_identifier_db_property_clause_variants(sql):
    assert extract_iceberg_object_identifier(sql) == IcebergIdentifier(
        "cat", "sales", None, IcebergSupportedObjectType.NAMESPACE
    )


def test_split_namespace_properties_returns_declared_properties():
    # given
    sql = (
        "CREATE DATABASE sales COMMENT 'c' WITH DBPROPERTIES ('k'='v (1)', team.name = 'x', 'n' = 1) LOCATION 's3://b'"
    )

    # when
    remaining, props = _split_namespace_properties(sql)

    # then
    assert props == {"k": "v (1)", "team.name": "x", "n": "1"}
    assert "DBPROPERTIES" not in remaining
    assert "LOCATION 's3://b'" in remaining


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE sales.orders (id INT) USING iceberg TBLPROPERTIES ('k'='v')",
        "CREATE DATABASE sales COMMENT 'with dbproperties (x)'",
    ],
)
def test_split_namespace_properties_leaves_other_statements_unchanged(sql):
    assert _split_namespace_properties(sql) == (sql, {})


@pytest.mark.parametrize("prop", ["owner", "OWNER", "exists"])
def test_extract_iceberg_object_identifier_db_reserved_dbproperties_are_rejected(prop):
    # given
    sql = f"CREATE DATABASE cat.sales WITH DBPROPERTIES ('{prop}'='x', 'custom'='y')"

    # then
    with pytest.raises(ValueError, match=rf"Database cat\.sales: DBPROPERTIES \['{prop}'\] are reserved"):
        extract_iceberg_object_identifier(sql)


@pytest.mark.parametrize(
    ("sql", "match"),
    [
        ("CREATE DATABASE sales WITH DBPROPERTIES ('k'='v'", "Unbalanced parentheses in the WITH DBPROPERTIES"),
        ("CREATE DATABASE sales WITH PROPERTIES ('k' 'v')", r"Invalid WITH PROPERTIES clause"),
    ],
)
def test_extract_iceberg_object_identifier_db_malformed_property_clause(sql, match):
    with pytest.raises(ValueError, match=match):
        extract_iceberg_object_identifier(sql)


def test_extract_iceberg_object_identifier_table_simple():
    # given
    sql = "CREATE TABLE user_clickstream;"

    # when
    result = extract_iceberg_object_identifier(sql)

    # then
    assert result == IcebergIdentifier(
        None,
        None,  # type: ignore
        "user_clickstream",
        IcebergSupportedObjectType.TABLE,
    )


def test_extract_iceberg_object_identifier_table_with_schema():
    # given
    sql = """
          CREATE TABLE marketing_prod_db.campaign_analytics
          (
              campaign_id INT,
              revenue     DECIMAL(10, 2)
          ); \
          """

    # when
    result = extract_iceberg_object_identifier(sql)

    # then
    assert result == IcebergIdentifier(
        None, "marketing_prod_db", "campaign_analytics", IcebergSupportedObjectType.TABLE
    )


def test_extract_iceberg_object_identifier_table_with_catalog():
    # given
    sql = "CREATE TABLE my_iceberg_catalog.marketing_prod_db.customer_profiles;"

    # when
    result = extract_iceberg_object_identifier(sql)

    # then
    assert result == IcebergIdentifier(
        "my_iceberg_catalog", "marketing_prod_db", "customer_profiles", IcebergSupportedObjectType.TABLE
    )


def test_extract_iceberg_object_identifier_table_if_not_exists():
    # given
    sql = "CREATE TABLE IF NOT EXISTS marketing_prod_db.daily_metrics (id INT, value STRING);"

    # when
    result = extract_iceberg_object_identifier(sql)

    # then
    assert result == IcebergIdentifier(None, "marketing_prod_db", "daily_metrics", IcebergSupportedObjectType.TABLE)


def test_extract_iceberg_object_identifier_table_complex_partitioned():
    # given: A complex definition with partitioning, comments, and properties
    sql = """
          CREATE TABLE glue_catalog.marketing.ad_impressions
          (
              impression_id STRING,
              ad_id         INT,
              impression_ts TIMESTAMP
          ) USING iceberg
    PARTITIONED BY (days(impression_ts))
    COMMENT 'Daily partitioned ad impressions'
    TBLPROPERTIES ('write.format.default'='parquet'); \
          """

    # when
    result = extract_iceberg_object_identifier(sql)

    # then
    assert result == IcebergIdentifier("glue_catalog", "marketing", "ad_impressions", IcebergSupportedObjectType.TABLE)


def test_extract_iceberg_object_identifier_table_location_is_rejected():
    # given: a table-level LOCATION, which the tool cannot honour on the target
    sql = """
    CREATE EXTERNAL TABLE marketing_prod_db.legacy_data (
        id INT
    )
    LOCATION 's3://bucket/path/to/data';
    """

    # then
    with pytest.raises(ValueError, match=r"marketing_prod_db\.legacy_data: LOCATION is not supported on CREATE TABLE"):
        extract_iceberg_object_identifier(sql)


@pytest.mark.parametrize("prop", ["location", "owner", "OWNER"])
def test_extract_iceberg_object_identifier_table_reserved_tblproperties_are_rejected(prop):
    # given
    sql = f"CREATE TABLE sales.orders (id INT) USING iceberg TBLPROPERTIES ('{prop}'='x', 'custom'='y')"

    # then
    with pytest.raises(ValueError, match=rf"sales\.orders: TBLPROPERTIES \['{prop}'\] are reserved"):
        extract_iceberg_object_identifier(sql)


def test_extract_iceberg_object_identifier_unsupported_type():
    # given: A valid CREATE statement that IS parsed as exp.Create,
    # but has a kind (VIEW) that the current impl doesn't handle.
    sql = "CREATE VIEW marketing_prod_db.my_view AS SELECT * FROM source"

    # then: Expect ValueError from the "case _:" block
    with pytest.raises(ValueError) as excinfo:
        extract_iceberg_object_identifier(sql)

    # This assertion will now pass because it hits the match/case block
    assert "Unsupported object type" in str(excinfo.value)


def test_extract_iceberg_object_identifier_invalid_sql():
    # given: Malformed SQL (CREATE without a target)
    sql = "CREATE;"

    # then: sqlglot falls back to an opaque Command, which is rejected
    with pytest.raises(DisallowedDDLError, match="Unsupported CREATE syntax"):
        extract_iceberg_object_identifier(sql)


def test_extract_iceberg_object_identifier_not_a_create_statement():
    with pytest.raises(ValueError, match="Not a CREATE statement"):
        extract_iceberg_object_identifier("DROP TABLE sales.orders")


def test_extract_declared_properties_returns_tblproperties_only():
    # given
    sql = (
        "CREATE TABLE sales.orders (id INT) USING iceberg PARTITIONED BY (id) COMMENT 'c' "
        "TBLPROPERTIES ('format-version'='1', 'write.parquet.compression-codec'='snappy')"
    )

    # then: USING / COMMENT / PARTITIONED BY are not key/value properties
    assert extract_declared_properties(sql) == {"format-version": "1", "write.parquet.compression-codec": "snappy"}


def test_extract_declared_properties_none():
    assert extract_declared_properties("CREATE TABLE sales.orders (id INT) USING iceberg") == {}


def test_extract_declared_properties_unquoted_keys_and_boolean_values():
    # given: Spark accepts unquoted dotted keys and boolean/numeric literals as values
    sql = (
        "CREATE TABLE sales.orders (id INT) USING iceberg TBLPROPERTIES (write.format.default = 'orc', a = true, b = 2)"
    )

    # then: they are read as the strings Spark stores
    assert extract_declared_properties(sql) == {"write.format.default": "orc", "a": "true", "b": "2"}


def test_extract_declared_properties_concatenated_string_literals():
    # given: Spark reads adjacent string literals as one string
    sql = "CREATE TABLE sales.orders (id INT) USING iceberg TBLPROPERTIES ('a' 'b' = 'c' 'd')"

    # then
    assert extract_iceberg_object_identifier(sql).table == "orders"
    assert extract_declared_properties(sql) == {"ab": "cd"}


# --- Allow-list: schema files may only declare Iceberg databases and tables -------------------------------------------
#
# The lists are module constants so that the same statements can also be fed to Spark's own parser (see the
# differential tests below): sqlglot is the pre-filter, but Spark executes the text.

ACCEPTED_TABLE_DDL = [
    # every column shape: nested types, NOT NULL, comments with escaped quotes, quoted identifiers
    """CREATE TABLE IF NOT EXISTS cat.`sales`.`orders` (
           id BIGINT NOT NULL COMMENT 'it\\'s the key',
           amount DECIMAL(10, 2),
           device STRUCT<os: STRING NOT NULL COMMENT 'name', version: STRING>,
           code VARCHAR(10),
           flag CHAR(1),
           tags ARRAY<STRING>,
           counts MAP<STRING, ARRAY<BIGINT>>,
           `order date` DATE,
           ts TIMESTAMP
       ) USING iceberg
       PARTITIONED BY (days(ts), bucket(16, id), truncate(4, tags), `order date`)
       COMMENT 'All orders'
       TBLPROPERTIES ('format-version' = '2', write.format.default = 'parquet', a = true, b = 2, c = 1.5);""",
    # every partition transform Spark accepts
    """CREATE TABLE sales.events (ts TIMESTAMP, id INT, s STRING) PARTITIONED BY
       (years(ts), months(ts), days(ts), hours(ts), date_hour(ts), year(ts), month(ts), day(ts), hour(ts),
        identity(id), bucket(4, id), truncate(2, s), id)""",
    # transform names in any case: Spark keeps them as written, and Iceberg reads them case-insensitively
    "CREATE TABLE sales.events (ts TIMESTAMP, id INT, s STRING) "
    "PARTITIONED BY (BUCKET(16, id), Days(ts), Truncate(4, s), HOURS(ts))",
    "CREATE TABLE sales.orders (id INT)",
    "-- a leading comment\nCREATE TABLE sales.orders (id INT) /* a trailing one */;",
    # a backslash in a comment that is not at the end of the line, and one inside a string literal
    "CREATE TABLE sales.orders (id INT) -- C:\\path\\ here\nCOMMENT 'ends with a backslash \\\\'",
]

ACCEPTED_NAMESPACE_DDL = [
    "CREATE DATABASE IF NOT EXISTS cat.sales COMMENT 'c' LOCATION 's3://b/sales.db' WITH DBPROPERTIES ('k'='v')",
    "CREATE SCHEMA sales",
]

REJECTED_DDL = [
    # a query, which Spark would run while creating the table
    ("CREATE TABLE sales.t AS SELECT reflect('java.lang.System', 'getenv', 'X') AS x", "a query"),
    ("CREATE TABLE sales.t USING iceberg AS SELECT 1 AS x", "a query"),
    ("CREATE TABLE sales.t (id INT) USING iceberg TBLPROPERTIES ('k' = 'v') AS SELECT 1", "a query"),
    # other providers, and their options
    # (older sqlglot versions cannot parse this OPTIONS syntax at all, which is rejected too)
    ("CREATE TABLE sales.t USING jdbc OPTIONS (url 'jdbc:postgresql://h/db', dbtable 't')", "provider|parse"),
    ("CREATE TABLE sales.t (id INT) USING parquet", "provider"),
    ("CREATE TABLE sales.t (id INT) STORED AS PARQUET", "provider"),
    ("CREATE TABLE sales.t (id INT) USING iceberg OPTIONS ('k' = 'v')", "OPTIONS|Unsupported CREATE syntax"),
    # shapes that read other objects or are not a persistent Iceberg table
    ("CREATE TABLE sales.t LIKE sales.other", "LIKE"),
    ("CREATE TEMPORARY TABLE sales.t (id INT)", "TEMPORARY"),
    ("CREATE OR REPLACE TABLE sales.t (id INT) USING iceberg", "CREATE OR REPLACE"),
    ("CREATE EXTERNAL TABLE sales.t (id INT)", "EXTERNAL"),
    ("CREATE TABLE sales.t (id INT) USING iceberg CLUSTERED BY (id) INTO 4 BUCKETS", "CLUSTERED BY"),
    ("CREATE TABLE sales.t (id INT) ROW FORMAT DELIMITED", "ROW FORMAT"),
    # expressions in column definitions
    ("CREATE TABLE sales.t (id INT DEFAULT 1)", "column constraint"),
    ("CREATE TABLE sales.t (id INT GENERATED ALWAYS AS (reflect('a', 'b')))", "column constraint"),
    ("CREATE TABLE sales.t (id BIGINT GENERATED ALWAYS AS IDENTITY) USING iceberg", "column constraint"),
    # constraints, collations and clustering: Spark 4.x parses these into a CreateTable (Iceberg refuses them later)
    ("CREATE TABLE sales.t (id INT, CONSTRAINT c CHECK (id > 0)) USING iceberg", "column definition"),
    ("CREATE TABLE sales.t (id INT, CONSTRAINT pk PRIMARY KEY (id)) USING iceberg", "column definition"),
    ("CREATE TABLE sales.t (id INT PRIMARY KEY) USING iceberg", "column constraint"),
    ("CREATE TABLE sales.t (s STRING COLLATE UTF8_LCASE) USING iceberg", "column constraint"),
    ("CREATE TABLE sales.t (s STRUCT<x: STRING COLLATE UTF8_LCASE>) USING iceberg", "column constraint"),
    # collations in element positions (Spark 4.0.0 leaves these out of the type's JSON form; sqlglot 28.5
    # cannot parse them, which rejects them too)
    ("CREATE TABLE sales.t (s ARRAY<STRING COLLATE UNICODE_CI>) USING iceberg", "data type|parse"),
    ("CREATE TABLE sales.t (m MAP<STRING, STRING COLLATE UNICODE_CI>) USING iceberg", "data type|parse"),
    ("CREATE TABLE sales.t (s STRING) USING iceberg DEFAULT COLLATION UTF8_LCASE", "Unsupported CREATE syntax"),
    ("CREATE TABLE sales.t (id INT) USING iceberg CLUSTER BY (id)", "clause"),
    # function calls outside partition transforms, or transforms over something other than a column
    ("CREATE TABLE sales.t (id INT) PARTITIONED BY (java_method('a', 'b'))", "partition field"),
    ("CREATE TABLE sales.t (id INT) PARTITIONED BY (bucket(4, reflect('a', 'b', id)))", "partition field"),
    ("CREATE TABLE sales.t (id INT) PARTITIONED BY (days('2024-01-01'))", "partition field"),
    ("CREATE TABLE sales.t (id INT) PARTITIONED BY (id INT)", "partition field"),
    ("CREATE TABLE sales.t (id INT) USING iceberg TBLPROPERTIES ('k' = reflect('a', 'b'))", "clause"),
    ("CREATE TABLE sales.t (id INT) USING iceberg TBLPROPERTIES ('k' = -1)", "clause"),  # Spark has no signed values
    ("CREATE TABLE sales.t (id INT) COMMENT concat('a', reflect('b', 'c'))", "clause"),
    ("CREATE DATABASE sales LOCATION concat('s3://', reflect('b', 'c'))", "clause"),
    ("CREATE DATABASE sales WITH DBPROPERTIES ('k' = reflect('a', 'b'))", "Invalid WITH DBPROPERTIES"),
    # more than one statement, or something sqlglot can only read as an opaque command
    ("CREATE TABLE sales.t (id INT); DROP TABLE sales.other", "exactly one statement"),
    ("CREATE TABLE sales.t (ts TIMESTAMP) USING iceberg WRITE ORDERED BY (ts)", "Unsupported CREATE syntax"),
    # other object types
    ("CREATE FUNCTION f AS 'com.example.Udf'", "Unsupported object type"),
    ("CREATE VIEW sales.v AS SELECT 1", "Unsupported object type"),
    ("CREATE TEMPORARY VIEW v AS SELECT 1", "Unsupported object type"),
    # Spark continues a `--` comment past a trailing backslash; sqlglot does not, so the two would read different
    # statements: here sqlglot sees a COMMENT literal where Spark sees a query, or a second statement.
    ("CREATE TABLE sales.t (id INT) USING iceberg -- note \\\nCOMMENT '\nAS SELECT 1 AS id --'", "continues"),
    ("CREATE TABLE sales.t (id INT) -- note \\\r\nCOMMENT '\nAS SELECT 1 AS id --'", "continues"),
    ("CREATE DATABASE sales -- note \\\nCOMMENT '\n; CREATE TABLE sales.t AS SELECT 1 AS id --'", "continues"),
    # variable references, which Spark expands before parsing when substitution is on
    ("CREATE TABLE sales.t (id INT) COMMENT '${env:HOME}'", "variable reference"),
    ("CREATE TABLE sales.t (id INT COMMENT '${system:user.home}')", "variable reference"),
    ("CREATE TABLE sales.t (id INT) TBLPROPERTIES ('k' = '${env:HOME}')", "variable reference"),
    ("CREATE DATABASE sales WITH DBPROPERTIES ('k' = '${env:HOME}')", "variable reference"),
]

# Rejected by sqlglot because they are not plain Iceberg declarations, while Spark parses them into a CreateTable or
# CreateNamespace that runs nothing: a bucketing clause, Hive-style partition columns, a comment Spark does not
# continue, and variable references (the local session turns substitution off, see test_local_catalog).
SQLGLOT_ONLY_REJECTIONS = {
    "CREATE TABLE sales.t (id INT) USING iceberg CLUSTERED BY (id) INTO 4 BUCKETS",
    "CREATE TABLE sales.t (id INT) PARTITIONED BY (id INT)",
    # Spark ends a comment at \r, so a backslash before CRLF does not continue it; rejected anyway, to be safe
    "CREATE TABLE sales.t (id INT) -- note \\\r\nCOMMENT '\nAS SELECT 1 AS id --'",
    "CREATE TABLE sales.t (id INT) COMMENT '${env:HOME}'",
    "CREATE TABLE sales.t (id INT COMMENT '${system:user.home}')",
    "CREATE TABLE sales.t (id INT) TBLPROPERTIES ('k' = '${env:HOME}')",
    "CREATE DATABASE sales WITH DBPROPERTIES ('k' = '${env:HOME}')",
}


@pytest.mark.parametrize("sql", ACCEPTED_TABLE_DDL)
def test_allow_list_accepts_declarative_table_ddl(sql):
    assert extract_iceberg_object_identifier(sql).table in {"orders", "events"}


@pytest.mark.parametrize("sql", ACCEPTED_NAMESPACE_DDL)
def test_allow_list_accepts_declarative_namespace_ddl(sql):
    assert extract_iceberg_object_identifier(sql).db == "sales"


@pytest.mark.parametrize(("sql", "match"), REJECTED_DDL)
def test_allow_list_rejects_non_declarative_ddl(sql, match):
    with pytest.raises(DisallowedDDLError, match=match):
        extract_iceberg_object_identifier(sql)


# --- Differential: what sqlglot accepts, Spark must read as a declaration ---------------------------------------------


@pytest.mark.parametrize("sql", ACCEPTED_TABLE_DDL + ACCEPTED_NAMESPACE_DDL)
def test_spark_reads_accepted_ddl_as_a_declaration(spark_session, sql):
    # parsePlan only parses: nothing is created. Raises unless Spark sees a CreateTable/CreateNamespace with no query,
    # no options, no other provider and no column defaults or generated columns.
    check_declared_ddl_with_spark(spark_session, sql)


@pytest.mark.parametrize(("sql", "match"), [case for case in REJECTED_DDL if case[0] not in SQLGLOT_ONLY_REJECTIONS])
def test_spark_check_rejects_non_declarative_ddl_on_its_own(spark_session, sql, match):
    with pytest.raises(DisallowedDDLError):
        check_declared_ddl_with_spark(spark_session, sql)


@pytest.mark.parametrize("sql", sorted(SQLGLOT_ONLY_REJECTIONS))
def test_spark_reads_sqlglot_only_rejections_as_inert_declarations(spark_session, sql):
    # Keeps SQLGLOT_ONLY_REJECTIONS honest: if Spark ever reads one of these differently, move it out of the set.
    check_declared_ddl_with_spark(spark_session, sql)


@pytest.mark.parametrize(
    "type_sql", ["int", "DECIMAL(10, 2)", "struct<a: int COMMENT 'x', b: array<string>>", "map<string, bigint>"]
)
def test_check_column_type_accepts_a_single_type(type_sql):
    check_column_type(type_sql, "Table db.t, column c")


@pytest.mark.parametrize(
    "type_sql",
    [
        "int, other int",  # a second column
        "int COMMENT 'x'",  # a constraint
        "int NOT NULL",
        "int) USING iceberg AS SELECT 1 --",  # closing the column list
        "int) USING iceberg OPTIONS ('k' = 'v') --",
        "int DEFAULT 1",
        "",
        # comments and line breaks can change how the rest of the rendered statement is read
        "int -- note \\",
        "int /* note */",
        "int\n",
        "struct<a: int>\r",
        "string COMMENT '${env:HOME}'",
    ],
)
def test_check_column_type_rejects_anything_but_a_single_type(type_sql):
    with pytest.raises(DisallowedDDLError, match=r"Table db\.t, column c: column type"):
        check_column_type(type_sql, "Table db.t, column c")


@pytest.mark.parametrize("field_sql", ["id", "days(ts)", "bucket(16, id)", "truncate(4, s)"])
def test_check_partition_field_accepts_a_column_or_transform(field_sql):
    check_partition_field(field_sql, "Table db.t")


@pytest.mark.parametrize(
    "field_sql",
    [
        "days(ts), id",
        "id) COMMENT 'x' TBLPROPERTIES ('k' = 'v'",
        "id) AS SELECT 1 --",
        "reflect('java.lang.System', 'getenv', 'X')",
        "",
        "days(ts) -- note \\",
        "days(ts) /* note */",
        "days(ts)\n",
    ],
)
def test_check_partition_field_rejects_anything_else(field_sql):
    with pytest.raises(DisallowedDDLError, match=r"Table db\.t: partition field"):
        check_partition_field(field_sql, "Table db.t")


@pytest.mark.parametrize(
    "db", ["_schema_evolution", "_schema_evolution_lock", "_Schema_Evolution_X", "_SCHEMA_EVOLUTION"]
)
@pytest.mark.parametrize(
    ("ddl", "name"),
    [
        ("CREATE DATABASE {db}", "Database {db}"),
        ("CREATE SCHEMA IF NOT EXISTS `{db}`", "Database {db}"),
        ("CREATE DATABASE cat.{db}", "Database cat.{db}"),
        ("CREATE DATABASE {db}.child", "Database {db}.child"),
        ("CREATE DATABASE {db}.a.b", "Database {db}.a.b"),
        ("CREATE TABLE {db}.t (id INT) USING iceberg", "Table {db}.t"),
        ("CREATE TABLE {db}.db.t (id INT) USING iceberg", "Table {db}.db.t"),
        ("CREATE TABLE {db}.a.b.t (id INT) USING iceberg", "Table {db}.a.b.t"),
        ("CREATE TABLE cat.`{db}`.t (id INT) USING iceberg", "Table cat.{db}.t"),
    ],
)
def test_extract_iceberg_object_identifier_reserved_database_is_rejected(ddl, name, db):
    with pytest.raises(ValueError, match=rf"^{re.escape(name.format(db=db))}: database names .* are reserved"):
        extract_iceberg_object_identifier(ddl.format(db=db))


@pytest.mark.parametrize("db", ["schema_evolution", "my_schema_evolution", "_schema_evolutio", "__schema_evolution"])
def test_extract_iceberg_object_identifier_similar_database_name_is_accepted(db):
    assert extract_iceberg_object_identifier(f"CREATE DATABASE {db}").db == db
    assert extract_iceberg_object_identifier(f"CREATE TABLE {db}.t (id INT) USING iceberg").db == db


@pytest.mark.parametrize("name", ["_schema_evolution", "sales._schema_evolution", "cat.sales._schema_evolution"])
def test_extract_iceberg_object_identifier_a_table_name_is_not_reserved(name):
    ddl = f"CREATE TABLE {name} (id INT) USING iceberg"
    assert extract_iceberg_object_identifier(ddl).table == "_schema_evolution"


def assert_quotes_nothing(error: Exception, sql: str) -> None:
    """The statement can hold a secret. A chained exception of sqlglot would quote it in the traceback."""
    assert sql not in str(error) and "not closed" not in str(error)
    assert error.__cause__ is None and (error.__context__ is None or error.__suppress_context__)


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE DATABASE sales COMMENT 'not closed",
        "CREATE TABLE sales.orders (id INT) COMMENT 'not closed",
        'CREATE TABLE sales.orders (id INT) COMMENT "not closed',
        "CREATE TABLE sales.`orders (id INT)",
    ],
)
def test_unclosed_quote_is_reported_with_its_position(sql):
    with pytest.raises(DisallowedDDLError, match=r"Could not parse DDL: syntax error at line 1, column \d+\.") as error:
        extract_iceberg_object_identifier(sql)
    assert_quotes_nothing(error.value, sql)


@pytest.mark.parametrize(
    "start, clause", [("CREATE DATABASE sales", "DBPROPERTIES"), ("CREATE SCHEMA sales", "PROPERTIES")]
)
def test_malformed_namespace_property_is_reported_with_its_line(start, clause):
    sql = f"{start} WITH {clause} ('k'=map (int))"  # sqlglot 28.5 fails with an IndexError on it
    with pytest.raises(DisallowedDDLError, match=rf"Invalid WITH {clause} clause \(line 1\)") as error:
        extract_iceberg_object_identifier(sql)
    assert_quotes_nothing(error.value, sql)


@pytest.mark.parametrize(
    "kind, sql",
    [
        ("INDEX", "CREATE INDEX idx ON sales.orders (id)"),
        ("FUNCTION", "CREATE TEMPORARY FUNCTION f(x INT) RETURNS INT RETURN x"),
    ],
)
def test_unsupported_object_type_is_reported_without_the_statement(kind, sql):
    with pytest.raises(DisallowedDDLError, match=f"Unsupported object type: {kind}") as error:
        extract_iceberg_object_identifier(sql)
    assert_quotes_nothing(error.value, sql)

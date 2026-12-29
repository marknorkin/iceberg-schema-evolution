"""
Random schema definitions, for the inputs that nobody thought of.

The loaders check how sqlglot reads a statement, but Spark executes it. So these tests check that a definition is either
refused with a ValueError or read by Spark's own parser exactly as declared.

The seed is fixed, so that a run gives the same result every time. To look for new cases, raise `max_examples` or set
`derandomize=False` locally.
"""

from hypothesis import example, given, settings
from hypothesis import strategies as st

from iceberg_schema_evolution.catalogs.local.file_loader.sql_schema_files.sql_parse import (
    check_column_type,
    check_partition_field,
    extract_iceberg_object_identifier,
)
from iceberg_schema_evolution.catalogs.local.file_loader.yaml_schema_files.yaml_to_sql_convertor import convert
from iceberg_schema_evolution.catalogs.local.local_catalog import _declared_fields, check_declared_ddl_with_spark
from iceberg_schema_evolution.models import IcebergSupportedObjectType

# No deadline: the first example pays for the start of Spark. No database: nothing is written to the checkout.
_FAST = settings(max_examples=500, deadline=None, database=None, derandomize=True)
_WITH_SPARK = settings(_FAST, max_examples=100)


def _sql_text(pieces: list[str], max_size: int) -> st.SearchStrategy[str]:
    return st.lists(st.sampled_from(pieces), max_size=max_size).map(" ".join)


_CLAUSES = [
    "USING iceberg", "USING csv", "TBLPROPERTIES ('k'='v')", "TBLPROPERTIES (a.b='\\'')", "WITH DBPROPERTIES ('k'='v')",
    "COMMENT 'c'", 'COMMENT "x\\""', "LOCATION 's3://b'", "PARTITIONED BY (id)", "PARTITIONED BY (days(ts))",
    "OPTIONS (a 'b')", "AS SELECT 1", "LIKE b.t", "-- x\n", "/* ' */", "*/", "(", ")", ",", ";", "'", '"', "`", "\\",
]  # fmt: skip
_FRAGMENTS = [
    "int", "string", "decimal", "array", "map", "struct", "<", ">", "(", ")", ",", ":", "10", "2", "a", "`q`", "days",
    "bucket", "not null", "comment", "'x'", "as", "select", "using", "--", "/*", "'", '"', "`", ";",
]  # fmt: skip

# Characters that can end or escape a quoted value, mixed with any other character.
_VALUES = st.text(st.sampled_from("'\"`\\-/*;()\n\r\t ${}=,n0u%_") | st.characters(codec="utf-8"), max_size=20)
_NAMES = st.text("abc`'\".- \\1;", min_size=1, max_size=8)


@_FAST
@given(st.sampled_from(["", "CREATE DATABASE a ", "CREATE TABLE a.t (id INT) "]), _sql_text(_CLAUSES, max_size=6))
@example("", "'")
@example("", "CREATE INDEX idx ON sales.orders (id)")
@example("CREATE DATABASE a ", "WITH DBPROPERTIES ('k'=map (int))")
def test_random_sql_is_accepted_or_refused_with_a_value_error(start, clauses):
    try:
        extract_iceberg_object_identifier(start + clauses)
    except ValueError:
        pass


@_FAST
@given(_sql_text(_FRAGMENTS, max_size=9))
@example("map ( int")
def test_random_yaml_fragment_is_accepted_or_refused_with_a_value_error(fragment):
    for check in (check_column_type, check_partition_field):
        try:
            check(fragment, "context")
        except ValueError:
            pass


def test_spark_reads_random_yaml_values_as_declared(spark_session):
    compared = []

    @_WITH_SPARK
    @given(_NAMES, _NAMES, _NAMES, _VALUES, st.dictionaries(_VALUES, _VALUES, max_size=3))
    def check(database, table, column, comment, properties):
        definition = {
            "database_name": database,
            "table_name": table,
            "columns": [{"name": column, "type": "int"}],
            "comment": comment,
            "properties": properties,
        }
        try:
            sql = convert(definition, IcebergSupportedObjectType.TABLE)
        except ValueError:
            return

        assert check_declared_ddl_with_spark(spark_session, sql) == (database, table)
        plan = spark_session._jsparkSession.sessionState().sqlParser().parsePlan(sql)
        columns = plan.columns() if "columns" in _declared_fields(plan) else plan.tableSchema()
        assert [columns.apply(i).name() for i in range(columns.size())] == [column]
        assert _scala_map(plan.tableSpec().properties()) == properties
        read_comment = plan.tableSpec().comment()
        assert (read_comment.get() if read_comment.nonEmpty() else "") == comment
        compared.append(sql)

    check()
    assert len(compared) > 50  # the test proves nothing if most definitions are refused


def test_spark_reads_the_same_table_name_from_random_sql(spark_session):
    compared = []

    @_WITH_SPARK
    @given(
        st.sampled_from(["a.t", "`a`.`t`", "`a.b`.t", "c.a.t", "/* x.y */ a.t", "a. -- '\n t"]),
        st.lists(
            st.sampled_from([c for c in _CLAUSES if c not in ("(", ")", ",", "'", '"', "`", "\\", "*/")]),
            max_size=3,
            unique=True,
        ).map(" ".join),
    )
    def check(name, clauses):
        sql = f"CREATE TABLE {name} (id INT, ts TIMESTAMP) {clauses}"
        try:
            identifier = extract_iceberg_object_identifier(sql)
            spark_name = check_declared_ddl_with_spark(spark_session, sql)
        except ValueError:
            return

        assert spark_name == tuple(part for part in (identifier.catalog, identifier.db, identifier.table) if part)
        compared.append(sql)

    check()
    assert len(compared) > 20


def _scala_map(values) -> dict[str, str]:
    entries = values.iterator()
    result = {}
    while entries.hasNext():
        entry = entries.next()
        result[entry._1()] = entry._2()
    return result

"""
The tool never changes another object because of a name: a dot in a table name, whitespace at an end of a namespace
name, or a nested namespace. The tests run main() against real SQLite catalogs and compare the rows of the catalog.
"""

import sqlite3
from contextlib import closing
from itertools import product
from pathlib import Path
from unittest.mock import patch

import pytest
from pyiceberg.exceptions import NoSuchTableError
from rich.text import Text

from iceberg_schema_evolution.catalogs.local.file_loader.sql_schema_files.sql_parse import (
    extract_iceberg_object_identifier,
)
from iceberg_schema_evolution.display import as_markup_text
from iceberg_schema_evolution.models import IcebergIdentifier, IcebergSupportedObjectType, qualified_name
from testsrc.iceberg_schema_evolution.plan.test_namespace_drop import KEPT, SCHEMA, SCHEMA_WITH_NAME, Tool

DOTTED = ("na", "me.orders")  # the table "me.orders" in the namespace na
NESTED = ("na", "me", "orders")  # the table orders in the nested namespace na.me
SHOWN = 'na."me.orders"'
PROPERTIES = {"owner_team": "data-ops"}


class NamesTool(Tool):
    def execute(self, sql: str, parameters: tuple = ()) -> list[tuple]:
        with closing(sqlite3.connect(self.other.engine.url.database)) as conn, conn:
            return conn.execute(sql, parameters).fetchall()

    def declare(self, namespace: str) -> None:
        (self.schemas / f"{namespace}.sql").write_text(
            f"CREATE DATABASE {namespace} WITH DBPROPERTIES ('owner_team' = 'data-ops')"
        )
        self.local.create_namespace((namespace,), PROPERTIES)

    def create_na(self, *tables: tuple[str, ...]) -> None:
        self.other.create_namespace(("na",), PROPERTIES)
        for table in tables:
            self.add(table)

    def add(self, table: tuple[str, ...]) -> None:
        if table == NESTED:
            self.add_nested_namespace()
        self.other.create_table(table, SCHEMA)

    def add_nested_namespace(self) -> None:
        self.other.create_namespace(("na", "me"), {"level": "nested"})

    def add_raw_namespace(self, name: str) -> None:
        """PyIceberg would trim the name. Another client can store it as it is."""
        self.execute("INSERT INTO iceberg_namespace_properties VALUES ('prod', ?, 'raw', 'yes')", (name,))

    def uuid(self, table: tuple[str, ...]) -> str:
        return str(self.other.load_table(table).metadata.table_uuid)

    def exists(self, table: tuple[str, ...]) -> bool:
        try:
            self.other.load_table(table)
        except NoSuchTableError:
            return False
        return True

    def properties(self, namespace: str) -> list[tuple]:
        """The stored rows. A PyIceberg lookup would trim the name."""
        return self.execute(
            "SELECT property_key, property_value FROM iceberg_namespace_properties WHERE namespace = ? ORDER BY 1",
            (namespace,),
        )

    def names(self) -> tuple[list[tuple], list[tuple]]:
        """The tables and the namespace properties, without the metadata location that an update changes."""
        return (
            self.execute("SELECT table_namespace, table_name FROM iceberg_tables ORDER BY 1, 2"),
            self.execute("SELECT * FROM iceberg_namespace_properties ORDER BY 2, 3"),
        )

    def assert_refused(self, *messages: str, target=None, flags=("--allow-drops",)) -> None:
        """Every way to save or apply a plan is refused, and nothing is written or saved."""
        before = self.rows()
        self.plan.unlink(missing_ok=True)
        for mode, extra in (("dry-run", ["--plan-out", str(self.plan)]), ("apply", [])):
            self._assert_one_refused(self.run(mode, *flags, *extra, target=target), before, messages)
        assert not self.plan.exists()

    def assert_saved_plan_refused(self, *messages: str, target=None) -> None:
        self._assert_one_refused(self.apply_saved("--allow-drops", target=target), self.rows(), messages)

    def _assert_one_refused(self, result: tuple[int, str], before: list[str], messages: tuple[str, ...]) -> None:
        code, text = result
        assert code == 1, text
        for message in messages:
            assert message in text.split("CRITICAL FAILURE")[1]
        assert "Applying" not in text
        assert self.rows() == before
        assert not self.updated()


@pytest.fixture
def tool(tmp_path, monkeypatch):
    tool = NamesTool(tmp_path, monkeypatch)
    yield tool
    for catalog in tool.catalogs:
        catalog.engine.dispose()


# --- Names in the schema files ---------------------------------------------------------------------------------------

SQL_FILES = [
    pytest.param("CREATE DATABASE `na.me`", 'Database "na.me"', id="namespace_with_a_dot"),
    pytest.param("CREATE DATABASE na.me", "Database na.me", id="nested_namespace"),
    pytest.param("CREATE DATABASE x.y.na", "Database x.y.na", id="nested_twice"),
    pytest.param("CREATE DATABASE x.local_iceberg.na", "Database x.local_iceberg.na", id="prefix_in_the_middle"),
    pytest.param("CREATE DATABASE local_iceberg.na.me", "Database local_iceberg.na.me", id="nested_after_the_prefix"),
    pytest.param("CREATE TABLE na.`me.orders` (id INT) USING iceberg", f"Table {SHOWN}", id="table_with_a_dot"),
    pytest.param("CREATE TABLE na.me.orders (id INT) USING iceberg", "Table na.me.orders", id="table_in_nested"),
    pytest.param(
        "CREATE TABLE local_iceberg.na.me.orders (id INT) USING iceberg",
        "Table local_iceberg.na.me.orders",
        id="table_with_four_parts",
    ),
    pytest.param("CREATE DATABASE `na `", 'Database "na "', id="whitespace_at_the_end"),
    pytest.param("CREATE DATABASE ` na`", 'Database " na"', id="whitespace_at_the_start"),
    pytest.param("CREATE TABLE `na `.t (id INT) USING iceberg", 'Table "na ".t', id="table_in_such_a_namespace"),
    pytest.param("CREATE DATABASE ``;", 'Database ""', id="empty"),
    pytest.param("CREATE DATABASE local_iceberg.``;", 'Database local_iceberg.""', id="empty_after_the_prefix"),
    pytest.param("CREATE TABLE ``.t (id INT) USING iceberg", 'Table "".t', id="table_in_an_empty_namespace"),
    pytest.param(
        "CREATE TABLE local_iceberg.``.t (id INT) USING iceberg",
        'Table local_iceberg."".t',
        id="table_in_an_empty_namespace_after_the_prefix",
    ),
    pytest.param("CREATE TABLE na.`` (id INT) USING iceberg", 'Table na.""', id="empty_table"),
    pytest.param(
        "CREATE TABLE local_iceberg.na.`` (id INT) USING iceberg",
        'Table local_iceberg.na.""',
        id="empty_table_after_the_prefix",
    ),
]
_TABLE = "kind: Table\nformat: iceberg\ncolumns: [{name: id, type: int}]\n"
YAML_FILES = [
    pytest.param("kind: Database\ndatabase_name: na.me\n", 'Database "na.me"', id="namespace_with_a_dot"),
    pytest.param(f"{_TABLE}database_name: na\ntable_name: me.orders\n", f"Table {SHOWN}", id="table_with_a_dot"),
    pytest.param('kind: Database\ndatabase_name: "na "\n', 'Database "na "', id="whitespace_at_the_end"),
    pytest.param('kind: Database\ndatabase_name: " na"\n', 'Database " na"', id="whitespace_at_the_start"),
    pytest.param('kind: Database\ndatabase_name: ""\n', 'Database ""', id="empty"),
    pytest.param(f'{_TABLE}database_name: ""\ntable_name: t\n', 'Table "".t', id="table_in_an_empty_namespace"),
    pytest.param(f'{_TABLE}database_name: na\ntable_name: ""\n', 'Table na.""', id="empty_table"),
]


def _assert_file_refused(tool: NamesTool, ddl_format: str, content: str, shown: str) -> None:
    file = tool.schemas / f"wrong_name.{ddl_format}"
    file.write_text(content)
    before = tool.rows()

    code, text = tool.run("apply", "--ddl-format", ddl_format)

    assert code == 1
    assert f"Error: {shown} (in {file}): " in text.replace("\n", "")
    assert "Materializing Local State" not in text  # Spark starts in that step
    assert tool.rows() == before


@pytest.mark.parametrize(("content", "shown"), SQL_FILES)
def test_a_sql_file_with_an_ambiguous_name_is_refused_before_spark_starts(tool, content, shown):
    _assert_file_refused(tool, "sql", content, shown)


@pytest.mark.parametrize(("content", "shown"), YAML_FILES)
def test_a_yaml_file_with_an_ambiguous_name_is_refused_before_spark_starts(tool, content, shown):
    _assert_file_refused(tool, "yaml", content, shown)


@pytest.mark.parametrize(("name", "empty"), [("na.``", "table"), ("``.t", "database"), ("``.``", "database")])
def test_the_error_says_which_name_is_empty(name, empty):
    with pytest.raises(ValueError, match=f": a {empty} name cannot be empty"):
        extract_iceberg_object_identifier(f"CREATE TABLE {name} (id INT) USING iceberg", Path("t.sql"))


def test_the_name_of_the_local_catalog_is_accepted_as_a_prefix(tool):
    (tool.schemas / "db.sql").write_text(f"CREATE DATABASE local_iceberg.{KEPT} WITH DBPROPERTIES ('team' = 'data')")

    code, text = tool.run("apply")

    assert code == 0, text
    assert tool.updated()


# --- A dot in the name of a table on the target ----------------------------------------------------------------------


@pytest.mark.parametrize("saved", [False, True], ids=["direct", "saved"])
def test_only_the_table_with_the_dot_is_dropped(tool, saved):
    tool.declare("na")
    tool.create_na(DOTTED, NESTED)
    uuid = tool.uuid(NESTED)
    if saved:
        tool.save_plan("--allow-drops")

    code, text = tool.apply_saved("--allow-drops") if saved else tool.run("apply", "--allow-drops")

    assert code == 0, text
    assert f"Applying DROP on {SHOWN}... DONE" in text
    assert not tool.exists(DOTTED)
    assert tool.uuid(NESTED) == uuid
    assert tool.properties("na") == [("exists", "true"), *PROPERTIES.items()]


def test_the_table_with_the_dot_is_skipped_without_allow_drops(tool):
    tool.declare("na")
    tool.create_na(DOTTED, NESTED)
    uuids, names = [tool.uuid(t) for t in (DOTTED, NESTED)], tool.names()

    code, text = tool.run("apply")

    assert code == 0, text
    assert f"Applying DROP on {SHOWN}... SKIPPED (Safety)" in text
    assert [tool.uuid(t) for t in (DOTTED, NESTED)] == uuids
    assert tool.names() == names


@pytest.mark.parametrize(("changed", "stale"), [(DOTTED, True), (NESTED, False)], ids=["planned", "nested"])
def test_only_a_change_to_the_planned_table_makes_the_saved_plan_stale(tool, changed, stale):
    tool.declare("na")
    tool.create_na(DOTTED, NESTED)
    tool.save_plan("--allow-drops")
    with tool.other.load_table(changed).update_schema() as update:
        update.union_by_name(SCHEMA_WITH_NAME)

    if stale:
        tool.assert_saved_plan_refused("Saved plan is stale", f"differences in: {SHOWN}")
        assert tool.exists(DOTTED)
    else:
        code, text = tool.apply_saved("--allow-drops")
        assert code == 0, text
        assert not tool.exists(DOTTED)
    assert tool.exists(NESTED)


@pytest.mark.parametrize("saved", [False, True], ids=["direct", "saved"])
def test_a_namespace_that_holds_only_the_table_with_the_dot_is_dropped(tool, saved):
    tool.create_na(DOTTED)
    if saved:
        drop = next(p for p in tool.save_plan("--allow-drops")["plans"] if p["action"] == "DROP")
        assert drop["tables"] == [{"name": SHOWN, "identifier": list(DOTTED), "uuid": tool.uuid(DOTTED)}]

    code, text = tool.apply_saved("--allow-drops") if saved else tool.run("apply", "--allow-drops")

    assert code == 0, text
    assert "\n  na  DROP NAMESPACE" in text and '\n    "me.orders"  DROP TABLE' in text
    assert tool.other.list_namespaces() == [(KEPT,)]
    assert tool.names() == ([(KEPT, "customers")], [("prod", KEPT, "team", "data")])


@pytest.mark.parametrize("new_name", ['"orders "', "orders2", "orders"])
def test_a_renamed_table_makes_the_saved_plan_of_a_namespace_drop_stale(tool, new_name):
    """A rename keeps the UUID, so the plan must also hold the exact name."""
    tool.create_na(("na", "orders "))
    tool.save_plan("--allow-drops")
    tool.other.rename_table(("na", "orders "), ("na", new_name))

    tool.assert_saved_plan_refused("Saved plan is stale", "differences in: na")


# --- Names that sqlglot and Spark can read differently ---------------------------------------------------------------


def test_a_declared_table_with_backslashes_in_its_name_is_never_dropped(
    tool, spark_session, source_ice_catalog, unique_db_name
):
    """sqlglot 28.5 reads two backslashes in a quoted name as one, and Spark keeps both. Newer versions agree."""
    tool.spark, tool.local = spark_session, source_ice_catalog
    for file in tool.schemas.iterdir():
        file.unlink()
    tables = [(unique_db_name, name) for name in ("a\\z", "a\\\\z")]
    (tool.schemas / "db.sql").write_text(f"CREATE DATABASE {unique_db_name}")
    tool.other.create_namespace((unique_db_name,))
    for i, table in enumerate(tables):
        (tool.schemas / f"t{i}.sql").write_text(f"CREATE TABLE {unique_db_name}.`{table[1]}` (id BIGINT) USING iceberg")
        tool.other.create_table(table, SCHEMA)
    uuids = [tool.uuid(t) for t in tables]
    names_differ = extract_iceberg_object_identifier("CREATE DATABASE `a\\\\z`").db != "a\\\\z"

    code, text = tool.run("apply", "--allow-drops")

    assert code == (1 if names_differ else 0), text
    if names_differ:
        assert f"(in {tool.schemas / 't1.sql'}): Spark reads the name as {unique_db_name}.a\\\\z" in text
    assert [tool.uuid(t) for t in tables] == uuids


# --- A nested namespace ----------------------------------------------------------------------------------------------


def test_a_nested_namespace_blocks_the_drop_of_its_parent(tool):
    tool.create_na(DOTTED, NESTED)

    code, text = tool.run("dry-run", "--allow-drops")
    assert code == 0
    assert "✗ na.me: is a nested namespace (apply fails)" in text

    tool.assert_refused("na.me: is a nested namespace")


def test_a_nested_namespace_blocks_a_plan_that_was_saved_before(tool):
    tool.create_na(DOTTED)
    tool.save_plan("--allow-drops")
    tool.add(NESTED)

    tool.assert_saved_plan_refused("na.me: is a nested namespace")


def test_a_nested_namespace_without_tables_blocks_the_drop_of_its_parent(tool):
    tool.create_na()
    tool.add_nested_namespace()

    tool.assert_refused("na.me: is a nested namespace")


def test_a_nested_namespace_is_a_warning_without_allow_drops(tool):
    tool.create_na(DOTTED, NESTED)
    names = tool.names()

    code, text = tool.run("apply")

    assert code == 0, text
    assert "⚠️  na.me: is a nested namespace" in text
    assert "Applying DROP on na... SKIPPED (Safety)" in text
    assert tool.updated()
    assert tool.names() == names


@pytest.mark.parametrize("saved", [False, True], ids=["direct", "saved"])
def test_a_nested_namespace_that_appears_before_the_first_write_stops_the_run(tool, saved):
    tool.create_na(DOTTED)
    if saved:
        tool.save_plan("--allow-drops")
    rows = []

    def interfere():
        tool.add_nested_namespace()
        rows.append(tool.rows())

    run = tool.apply_saved if saved else lambda *flags, **kw: tool.run("apply", *flags, **kw)
    code, text = run("--allow-drops", after_planning=interfere)

    assert code == 1
    assert "na.me: is a nested namespace" in text.split("CRITICAL FAILURE")[1]
    assert "Applying" not in text
    assert tool.rows() == rows[0]
    assert tool.exists(DOTTED)
    assert tool.properties("na") == list(PROPERTIES.items())


def test_a_failed_listing_of_the_nested_namespaces_blocks_the_drop(tool):
    tool.create_na(DOTTED)
    target = tool.open("target")
    real = target.list_namespaces

    def list_namespaces(namespace=()):
        if namespace == ("na",):
            raise RuntimeError("listing failed")
        return real(namespace)

    with patch.object(target, "list_namespaces", list_namespaces):
        tool.assert_refused("na: its nested namespaces cannot be listed (RuntimeError: listing failed)", target=target)


@pytest.mark.parametrize("name", ["a\\b", "a\\", "\\"])
def test_a_backslash_in_a_namespace_name_blocks_the_drop(tool, name):
    """On Postgres, PyIceberg does not list the nested namespaces of such a namespace. SQLite does list them."""
    tool.create_old_namespace("t1", namespace=name)
    error = f"{qualified_name((name,))}: its nested namespaces cannot be listed reliably (backslash)"

    tool.assert_refused(error)

    names = tool.names()
    code, text = tool.run("apply")
    assert code == 0, text
    assert f"⚠️  {error}" in text
    assert tool.updated()
    assert tool.names() == names


# --- Whitespace in the name of a namespace ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["na ", " na"])
def test_whitespace_at_an_end_of_a_namespace_name_blocks_the_run(tool, name):
    tool.declare("na")
    tool.create_na()
    tool.save_plan("--allow-drops")
    tool.add_raw_namespace(name)

    tool.assert_saved_plan_refused(f'"{name}": the name starts or ends with whitespace')
    tool.assert_refused(f'"{name}": the name starts or ends with whitespace')

    code, text = tool.run("dry-run", "--allow-drops")
    assert code == 0
    assert f'✗ "{name}": the name starts or ends with whitespace' in text


@pytest.mark.parametrize("name", ["na ", " na"])
def test_a_namespace_with_whitespace_at_an_end_is_never_looked_up(tool, name):
    tool.declare("na")
    tool.create_na()
    tool.add_raw_namespace(name)
    names = tool.names()
    target = tool.open("target")
    methods = ("load_namespace_properties", "list_tables", "list_namespaces", "load_table", "namespace_exists")
    methods = [m for m in methods if hasattr(target, m)]
    spies = {m: patch.object(target, m, wraps=getattr(target, m)) for m in methods}
    mocks = {m: spy.start() for m, spy in spies.items()}

    code, text = tool.run("apply", target=target)
    for spy in spies.values():
        spy.stop()

    assert code == 0, text
    assert f'⚠️  "{name}": the name starts or ends with whitespace' in text
    assert f'Applying DROP on "{name}"... SKIPPED (Safety)' in text
    looked_up = [arg for m in mocks.values() for call in m.call_args_list for arg in call.args]
    assert ("na",) in looked_up
    assert not any(name in (arg, *arg) for arg in looked_up)
    assert tool.updated()
    assert tool.names() == names


def test_a_namespace_with_an_empty_first_part_is_skipped_or_blocks_the_run(tool):
    tool.add_raw_namespace(".x")
    error = '"": the first part of the name is empty'

    tool.assert_refused(error)

    names = tool.names()
    code, text = tool.run("apply")
    assert code == 0, text
    assert f"⚠️  {error}" in text
    assert tool.updated()
    assert tool.names() == names


def test_a_namespace_with_a_space_inside_its_name_is_dropped_and_nothing_else(tool):
    names = tool.names()
    tool.create_old_namespace("t1", namespace="n a")

    code, text = tool.run("apply", "--allow-drops")

    assert code == 0, text
    assert "Applying DROP on n a..." in text
    assert tool.names() == names


# --- A listing with names that do not fit ----------------------------------------------------------------------------


@pytest.mark.parametrize("declared", [True, False], ids=["declared", "not_declared"])
@pytest.mark.parametrize("listed", [("na", "me", "orders"), ("other", "orders"), ("orders",)])
def test_a_listing_with_another_shape_stops_the_run(tool, declared, listed):
    if declared:
        tool.declare("na")
    tool.create_na()
    tool.save_plan("--allow-drops")
    target = tool.open("target")
    real = target.list_tables

    with patch.object(target, "list_tables", lambda ns: [listed] if ns == ("na",) else real(ns)):
        tool.assert_saved_plan_refused(f"Namespace na: the catalog lists {'.'.join(listed)}", target=target)
        tool.assert_refused("Namespace na: the catalog lists", target=target)
        tool.assert_refused("Namespace na: the catalog lists", target=target, flags=())


# --- How a name is written -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("parts", "shown"),
    [
        (("na", "orders"), "na.orders"),
        (("n a", "my-orders"), "n a.my-orders"),
        (('n"a', "orders"), '"n""a".orders'),
        (("na", "orders "), 'na."orders "'),
        (("na", "a\\b"), "na.a\\b"),
        (("na", "a\\[b"), 'na."a\\\\[b"'),
        (("na", "a\\"), 'na."a\\\\"'),
        (("na", '"orders "'), 'na."""orders """'),
        (DOTTED, SHOWN),
        (NESTED, "na.me.orders"),
        (("na ",), '"na "'),
        (("a", ""), 'a.""'),
        (("na", 'a".b'), 'na."a"".b"'),
        (("na", "orders\t"), 'na."orders\t"'),
    ],
)
def test_a_part_is_quoted_only_if_the_name_is_ambiguous_without_the_quotes(parts, shown):
    assert qualified_name(parts) == shown


def test_two_different_names_never_look_the_same_on_the_console():
    """The text after Rich, which also reads backslashes and brackets."""
    characters = ("a", ".", '"', " ", "\\", "\t", "\\x09", "[", "]", "/")
    parts = ["".join(p) for n in range(4) for p in product(characters, repeat=n)]
    names = [(part,) for part in parts] + [("na", part) for part in parts]
    lines = [Text.from_markup(f"[red]- table {as_markup_text(qualified_name(name))}[/red]").plain for name in names]

    assert len(set(lines)) == len(names)


def test_names_that_end_with_backslashes_are_shown_differently(tool):
    tool.create_na(*(("na", "a" + "\\" * n) for n in (1, 2, 3)))

    _, text = tool.run("dry-run", "--allow-drops")

    shown = [line for line in text.splitlines() if "  DROP TABLE" in line]
    assert [line.split("  DROP")[0] for line in shown] == ['    "a' + "\\" * 2 * n + '"' for n in (1, 2, 3)]


def test_a_tab_and_its_escape_sequence_are_shown_differently(tool):
    tool.create_na(("na", "a\tb"), ("na", r"a\x09b"))

    _, text = tool.run("dry-run")

    assert '\n    "a\\x09b"  DROP TABLE' in text
    assert "\n    a\\x09b  DROP TABLE" in text


def test_the_identifier_for_pyiceberg_keeps_the_parts():
    table = IcebergIdentifier("local_iceberg", "na", "me.orders", IcebergSupportedObjectType.TABLE)
    assert (table.path, table.fully_qualified_name) == (DOTTED, f"local_iceberg.{SHOWN}")

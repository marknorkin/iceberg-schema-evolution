"""
Apply drops only the tables that the plan lists for a namespace. The tests run main() against real SQLite catalogs.
Spark is not needed: a second catalog holds the desired state.
"""

import io
import json
import re
import sqlite3
from contextlib import closing, nullcontext
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch

import pytest
from pyiceberg.catalog.sql import SqlCatalog
from pyiceberg.exceptions import NoSuchNamespaceError
from pyiceberg.schema import Schema
from pyiceberg.types import LongType, NestedField, StringType
from rich.console import Console

from iceberg_schema_evolution import main as main_module
from iceberg_schema_evolution.plan import plan_file

OLD = "legacy"  # a namespace that the schema files do not declare
OLD_2 = "legacy_2"  # another one: apply drops it after OLD
KEPT = "sales"  # a declared namespace, whose table 'customers' gets a new column in each run

ID = NestedField(1, "id", LongType(), required=False)
SCHEMA = Schema(ID)
SCHEMA_WITH_NAME = Schema(ID, NestedField(2, "name", StringType(), required=False))

PYICEBERG_LISTS_VIEWS = version("pyiceberg").startswith(("0.10.", "0.11."))
lists_views = pytest.mark.skipif(not PYICEBERG_LISTS_VIEWS, reason="PyIceberg 0.12 does not list views")


class Tool:
    """Runs the CLI against one target catalog. `other` is the catalog client of another job."""

    def __init__(self, tmp_path: Path, monkeypatch):
        self.dir = tmp_path
        self.monkeypatch = monkeypatch
        self.catalogs: list[SqlCatalog] = []
        self.setup_logging = lambda _level: None
        self.plan = tmp_path / "plan.json"
        self.schemas = tmp_path / "schemas"
        self.schemas.mkdir()
        (self.schemas / "db.sql").write_text(f"CREATE DATABASE {KEPT} WITH DBPROPERTIES ('team' = 'data')")
        (self.schemas / "customers.sql").write_text(
            f"CREATE TABLE {KEPT}.customers (id BIGINT, name STRING) USING iceberg"
        )
        self.spark = None  # if set, the run materializes the schema files with it, and `local` must read its catalog
        self.local = self.open("local")
        self.other = self.open("target")
        for catalog, schema in ((self.local, SCHEMA_WITH_NAME), (self.other, SCHEMA)):
            catalog.create_namespace(KEPT, properties={"team": "data"})
            catalog.create_table(f"{KEPT}.customers", schema=schema)

    def open(self, database: str) -> SqlCatalog:
        catalog = SqlCatalog(
            "prod", uri=f"sqlite:///{self.dir / database}.db", warehouse=f"file://{self.dir}/{database}"
        )
        self.catalogs.append(catalog)
        return catalog

    def create_old_namespace(self, *tables: str, namespace: str = OLD) -> None:
        self.other.create_namespace(namespace, properties={"owner_team": "data-ops"})
        for table in tables:
            self.add_table(table, namespace)

    def add_table(self, name: str, namespace: str = OLD, **properties: str) -> None:
        self.other.create_table(f"{namespace}.{name}", schema=SCHEMA, properties=properties)

    def metadata_file(self, name: str, namespace: str = OLD) -> Path:
        location = self.other.load_table(f"{namespace}.{name}").metadata_location
        return Path(location.removeprefix("file://"))

    def add_table_without_metadata_file(self, name: str, namespace: str = OLD) -> None:
        self.add_table(name, namespace)
        self.metadata_file(name, namespace).unlink()

    def add_table_without_uuid(self, name: str) -> None:
        """A v1 table of an old writer: its metadata file has no table-uuid."""
        self.add_table(name, **{"format-version": "1"})
        path = self.metadata_file(name)
        metadata = json.loads(path.read_text())
        assert metadata["format-version"] == 1
        del metadata["table-uuid"]
        path.write_text(json.dumps(metadata))

    def add_view(self, name: str) -> None:
        """A view, stored as the Iceberg Java JDBC catalog stores it."""
        path = self.dir / f"{name}.view.json"
        view = {"view-uuid": "fa6506c3-7681-40c8-86dc-e36561f83385", "format-version": 1, "versions": [], "schemas": []}
        path.write_text(json.dumps(view))
        with closing(sqlite3.connect(self.other.engine.url.database)) as conn, conn:
            if "iceberg_type" not in [row[1] for row in conn.execute("PRAGMA table_info(iceberg_tables)")]:
                conn.execute("ALTER TABLE iceberg_tables ADD COLUMN iceberg_type VARCHAR(5)")
            conn.execute(
                "INSERT INTO iceberg_tables"
                " (catalog_name, table_namespace, table_name, metadata_location, iceberg_type)"
                " VALUES ('prod', ?, ?, ?, 'VIEW')",
                (OLD, name, f"file://{path}"),
            )

    def rows(self) -> list[str]:
        """Every row of the target catalog. Equal results mean that nothing was written in between."""
        with closing(sqlite3.connect(self.other.engine.url.database)) as conn:
            return list(conn.iterdump())

    def updated(self) -> bool:
        """Whether the unrelated table update is applied."""
        return len(self.other.load_table(f"{KEPT}.customers").schema().fields) == 2

    def run(self, mode: str, *flags: str, target: SqlCatalog | None = None, after_planning=None) -> tuple[int, str]:
        """Returns the exit code and the output. after_planning runs between the plan and the first write."""
        out = Console(record=True, width=300, file=io.StringIO())
        report_changes = main_module._report_changes

        def report_then_interfere(*args):
            report_changes(*args)
            if after_planning:
                after_planning()

        args = ["--schemas-dir", str(self.schemas), "--target-catalog-name", "prod", "--mode", mode]
        args += ["--ddl-format", "sql", *flags, "jdbc", "--uri", "sqlite:///target.db"]
        args += ["--warehouse", "file:///wh", "--s3-endpoint", "http://localhost:9000"]
        with self.monkeypatch.context() as m, pytest.raises(SystemExit) as exit_info:
            m.setattr(main_module, "setup_logging", self.setup_logging)
            m.setattr(main_module, "shared_console", out)
            m.setattr(main_module, "create_spark_session", lambda *_: nullcontext(self.spark))
            if self.spark is None:
                m.setattr(main_module, "materialize_local_state", lambda *_: None)
            m.setattr(main_module, "load_local_catalog", lambda *_: self.local)
            m.setattr(main_module, "_init_target_catalog", lambda _args: target or self.open("target"))
            m.setattr(main_module, "_report_changes", report_then_interfere)
            main_module.main(args)
        return exit_info.value.code, out.export_text()

    def save_plan(self, *flags: str) -> dict:
        code, text = self.run("dry-run", "--plan-out", str(self.plan), *flags)
        assert code == 0, text
        return json.loads(self.plan.read_text())

    def apply_saved(self, *flags: str, **kwargs) -> tuple[int, str]:
        return self.run("apply", "--plan", str(self.plan), *flags, **kwargs)


@pytest.fixture
def tool(tmp_path, monkeypatch):
    tool = Tool(tmp_path, monkeypatch)
    yield tool
    for catalog in tool.catalogs:
        catalog.engine.dispose()


def _tree(text: str) -> list[str]:
    """The lines of the drops, without the details."""
    return ["  ".join(line.split("  ")[:-1]) for line in text.splitlines() if re.search("  DROP [A-Z]+  ", line)]


def _drop_entry(document: dict) -> dict:
    return next(p for p in document["plans"] if p["action"] == "DROP")


# --- What the plan shows and holds -----------------------------------------------------------------------------------


def test_dry_run_lists_the_tables_and_the_saved_plan_holds_their_uuids(tool):
    tool.create_old_namespace("t2", "t1")

    code, text = tool.run("dry-run")
    assert code == 0
    assert _tree(text) == [f"  {OLD}  DROP NAMESPACE", "    t1  DROP TABLE", "    t2  DROP TABLE"]

    assert "tables" not in _drop_entry(tool.save_plan())
    assert _drop_entry(tool.save_plan("--allow-drops"))["tables"] == [
        {
            "name": f"{OLD}.{t}",
            "identifier": [OLD, t],
            "uuid": str(tool.other.load_table(f"{OLD}.{t}").metadata.table_uuid),
        }
        for t in ("t1", "t2")
    ]


def test_the_order_of_the_listing_does_not_change_the_saved_plan(tool):
    tool.create_old_namespace("t1", "t2", "t3")
    saved = []
    for reverse in (False, True):
        target = tool.open("target")
        listed = sorted(target.list_tables(OLD), reverse=reverse)
        real = target.list_tables
        with patch.object(
            target, "list_tables", lambda ns, listed=listed, real=real: listed if ns == (OLD,) else real(ns)
        ):
            code, _ = tool.run("dry-run", "--allow-drops", "--plan-out", str(tool.plan), target=target)
        assert code == 0
        saved.append(tool.plan.read_bytes())

    assert saved[0] == saved[1]
    assert len(_drop_entry(json.loads(saved[0]))["tables"]) == 3


def test_a_namespace_without_tables_says_so_and_is_dropped(tool):
    tool.create_old_namespace()

    _, text = tool.run("dry-run", "--allow-drops")
    assert f"\n  {OLD}  DROP NAMESPACE  no tables and no views are visible\n" in text

    assert _drop_entry(tool.save_plan("--allow-drops"))["tables"] == []
    code, _ = tool.apply_saved("--allow-drops")
    assert code == 0
    assert (OLD,) not in tool.other.list_namespaces()


def test_a_plan_in_the_previous_format_is_refused_before_spark_starts(tool):
    document = tool.save_plan()
    body = {k: v for k, v in document.items() if k != "digest"} | {"format_version": 4}
    tool.plan.write_text(plan_file.render({**body, "digest": plan_file._digest(body)}))

    # `run` replaces create_spark_session, so step 2 in the output shows whether the run got that far.
    code, text = tool.apply_saved()

    assert code == 1
    assert "format version 4; this tool reads only version 5" in text
    assert "Materializing Local State" not in text


# --- Changes after the review ----------------------------------------------------------------------------------------


def _recreate(tool: Tool) -> None:
    tool.other.drop_table(f"{OLD}.t1")
    tool.add_table("t1")


CHANGES = {
    "added": lambda tool: tool.add_table("late"),
    "removed": lambda tool: tool.other.drop_table(f"{OLD}.t1"),
    "recreated": _recreate,
}


@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES.keys())
def test_a_changed_table_makes_the_saved_plan_stale(tool, change):
    tool.create_old_namespace("t1", "t2")
    tool.save_plan("--allow-drops")
    change(tool)
    before = tool.rows()

    code, text = tool.apply_saved("--allow-drops")

    assert code == 1
    assert f"Saved plan is stale: the target catalog changed since the plan was made (differences in: {OLD})" in text
    assert tool.rows() == before


@pytest.mark.parametrize("saved", [False, True], ids=["direct", "saved"])
@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES.keys())
def test_a_table_that_changes_between_the_plan_and_the_first_write_stops_the_run(tool, change, saved):
    tool.create_old_namespace("t1", "t2")
    if saved:
        tool.save_plan("--allow-drops")
    rows = []

    def interfere():
        change(tool)
        rows.append(tool.rows())

    run = tool.apply_saved if saved else lambda *flags, **kw: tool.run("apply", *flags, **kw)
    code, text = run("--allow-drops", after_planning=interfere)

    assert code == 1
    assert f"The tables of namespace {OLD} are not the planned ones" in text
    assert "Applying" not in text
    assert tool.rows() == rows[0]


@pytest.mark.parametrize("changed", [OLD, OLD_2])
def test_a_change_in_one_namespace_stops_the_drop_of_every_namespace(tool, changed):
    for namespace in (OLD, OLD_2):
        tool.create_old_namespace("t1", namespace=namespace)
    rows = []

    def interfere():
        tool.add_table("late", changed)
        rows.append(tool.rows())

    code, text = tool.run("apply", "--allow-drops", after_planning=interfere)

    assert code == 1
    assert f"The tables of namespace {changed} are not the planned ones" in text
    assert tool.rows() == rows[0]


def test_a_namespace_that_disappears_before_the_first_write_stops_the_run(tool):
    tool.create_old_namespace()

    code, text = tool.run("apply", "--allow-drops", after_planning=lambda: tool.other.drop_namespace(OLD))

    assert code == 1
    assert "NoSuchNamespaceError" in text
    assert not tool.updated()


def test_a_table_that_appears_during_the_drop_stays(tool):
    tool.create_old_namespace("orders")
    target = tool.open("target")
    real_drop = target.drop_table

    def drop_then_add(identifier):
        real_drop(identifier)
        tool.add_table("late")

    with patch.object(target, "drop_table", drop_then_add):
        code, text = tool.run("apply", "--allow-drops", target=target)

    assert code == 1
    assert tool.other.list_tables(OLD) == [(OLD, "late")]
    assert tool.other.load_namespace_properties(OLD)["owner_team"] == "data-ops"
    assert f"Failed: DROP {OLD} (tables dropped before that: {OLD}.orders)" in text


def test_without_allow_drops_a_new_table_does_not_make_the_saved_plan_stale(tool):
    tool.create_old_namespace("t1")
    tool.save_plan()
    tool.add_table("late")

    code, text = tool.apply_saved()

    assert code == 0, text
    assert tool.updated()
    assert len(tool.other.list_tables(OLD)) == 2


# --- Objects that the tool cannot identify ---------------------------------------------------------------------------


BLOCKERS = [
    pytest.param(Tool.add_view, "cannot be read as a table", id="view", marks=lists_views),
    pytest.param(Tool.add_table_without_metadata_file, "cannot be read as a table (FileNotFoundError", id="no_file"),
    pytest.param(Tool.add_table_without_uuid, "has no stored table UUID", id="no_uuid"),
]


@pytest.mark.parametrize("tables", [(), ("t1",)], ids=["alone", "next_to_a_table"])
@pytest.mark.parametrize(("add_blocker", "problem"), BLOCKERS)
def test_an_object_without_an_identity_blocks_the_drop(tool, add_blocker, problem, tables):
    tool.create_old_namespace(*tables)
    add_blocker(tool, "blocker")
    before = tool.rows()

    code, text = tool.run("dry-run", "--allow-drops")
    assert code == 0
    assert f"✗ {OLD}.blocker: {problem}" in text

    for mode, flags in (("dry-run", ["--plan-out", str(tool.plan)]), ("apply", [])):
        code, text = tool.run(mode, "--allow-drops", *flags)
        assert code == 1
        assert f"{OLD}.blocker: {problem}" in text.split("CRITICAL FAILURE")[1]
    assert not tool.plan.exists()
    assert tool.rows() == before
    assert not tool.updated()


@pytest.mark.parametrize("tables", [(), ("t1",)], ids=["alone", "next_to_a_table"])
@pytest.mark.parametrize(("add_blocker", "problem"), BLOCKERS)
def test_an_object_without_an_identity_blocks_a_plan_that_was_saved_before(tool, add_blocker, problem, tables):
    tool.create_old_namespace("blocker", *tables)
    if add_blocker is Tool.add_view:  # the view is new; the other blockers replace a table
        tool.other.drop_table(f"{OLD}.blocker")
    tool.save_plan("--allow-drops")
    if add_blocker is not Tool.add_view:
        tool.other.drop_table(f"{OLD}.blocker")
    add_blocker(tool, "blocker")
    before = tool.rows()

    code, text = tool.apply_saved("--allow-drops")

    assert code == 1
    assert f"{OLD}.blocker: {problem}" in text.split("CRITICAL FAILURE")[1]
    assert tool.rows() == before


@pytest.mark.parametrize(("add_blocker", "problem"), BLOCKERS)
def test_an_object_without_an_identity_is_a_warning_without_allow_drops(tool, add_blocker, problem):
    tool.create_old_namespace("t1")
    add_blocker(tool, "blocker")

    code, text = tool.run("apply")

    assert code == 0, text
    assert f"⚠️  {OLD}.blocker: {problem}" in text
    assert "SKIPPED (Safety)" in text
    assert tool.updated()
    assert len(tool.other.list_tables(OLD)) == 2


@pytest.mark.parametrize("blocked", [OLD, OLD_2])
def test_one_blocked_namespace_blocks_the_drop_of_every_namespace(tool, blocked):
    for namespace in (OLD, OLD_2):
        tool.create_old_namespace("t1", namespace=namespace)
    tool.add_table_without_metadata_file("blocker", blocked)
    before = tool.rows()

    for mode, flags in (("dry-run", ["--plan-out", str(tool.plan)]), ("apply", [])):
        code, text = tool.run(mode, "--allow-drops", *flags)
        assert code == 1
        # The refusal itself, not the second read before the first write.
        assert "Cannot drop a namespace safely" in text
        assert f"{blocked}.blocker: cannot be read" in text.split("CRITICAL FAILURE")[1]
    assert not tool.plan.exists()
    assert tool.rows() == before


def test_an_invalid_metadata_file_is_reported_without_its_content(tool):
    tool.create_old_namespace("t1")
    tool.metadata_file("t1").write_text('{"properties": {"password": "from-the-file"}}')

    code, text = tool.run("apply", "--allow-drops")

    assert code == 1
    assert text.count(f"{OLD}.t1: cannot be read as a table (") == 2  # in the plan and in the error
    assert "from-the-file" not in text
    assert "\\x0a" not in text


def test_a_failed_listing_is_a_warning_without_allow_drops(tool):
    tool.create_old_namespace("t1")
    target = tool.open("target")
    real = target.list_tables

    def list_tables(namespace):
        if namespace == (OLD,):
            raise NoSuchNamespaceError("listing failed")
        return real(namespace)

    with patch.object(target, "list_tables", list_tables):
        code, text = tool.run("apply", target=target)

    assert code == 0, text
    assert f"⚠️  {OLD}: its tables cannot be listed (NoSuchNamespaceError: listing failed)" in text
    assert "no tables" not in text
    assert tool.updated()


@pytest.mark.skipif(PYICEBERG_LISTS_VIEWS, reason="This PyIceberg lists the view, so the tool refuses the drop")
def test_known_limit_a_view_that_pyiceberg_hides_stays_but_the_namespace_loses_its_properties(tool):
    tool.create_old_namespace("t1")
    tool.add_view("v")

    code, text = tool.run("apply", "--allow-drops")

    assert code == 0
    assert f"{OLD}.v" not in text
    assert any("'VIEW'" in row for row in tool.rows())
    assert tool.other.load_namespace_properties(OLD) == {}


# --- The drop --------------------------------------------------------------------------------------------------------


def test_an_unchanged_plan_drops_the_listed_tables_and_the_namespace(tool):
    tool.create_old_namespace("t1", "t2")
    listed = [table["name"] for table in _drop_entry(tool.save_plan("--allow-drops"))["tables"]]
    target = tool.open("target")

    with (
        patch.object(target, "drop_table", wraps=target.drop_table) as drop_table,
        patch.object(target, "drop_namespace", wraps=target.drop_namespace) as drop_namespace,
    ):
        code, text = tool.apply_saved("--allow-drops", target=target)

    assert code == 0, text
    assert [".".join(call.args[0]) for call in drop_table.call_args_list] == listed == [f"{OLD}.t1", f"{OLD}.t2"]
    drop_namespace.assert_called_once_with((OLD,))
    assert tool.other.list_namespaces() == [(KEPT,)]
    assert tool.updated()


def test_a_namespace_that_disappears_with_its_last_table_is_dropped(tool):
    tool.create_old_namespace("t1")
    tool.other.update_namespace_properties(OLD, removals={"owner_team"})
    assert tool.other.load_namespace_properties(OLD) == {}

    code, text = tool.run("apply", "--allow-drops")
    assert code == 0, text
    assert "Completed Successfully" in text
    assert tool.other.list_namespaces() == [(KEPT,)]

    _, text = tool.run("dry-run", "--allow-drops")
    assert "already in sync" in text


def test_a_namespace_without_tables_that_disappears_during_the_run_is_a_failure(tool):
    tool.create_old_namespace()
    target = tool.open("target")

    with patch.object(target, "drop_namespace", side_effect=NoSuchNamespaceError("gone")):
        code, text = tool.run("apply", "--allow-drops", target=target)

    assert code == 1
    assert f"Failed: DROP {OLD} (tables dropped before that: -)" in text


def test_a_table_dropped_from_another_namespace_does_not_hide_that_failure(tool):
    """The first namespace disappears with its table. Another job deletes the second one, which has no tables."""
    tool.create_old_namespace("t1")
    tool.other.update_namespace_properties(OLD, removals={"owner_team"})
    tool.create_old_namespace(namespace=OLD_2)
    target = tool.open("target")
    real_drop = target.drop_namespace

    def drop_namespace(namespace):
        if namespace == (OLD_2,):
            tool.other.drop_namespace(OLD_2)
        real_drop(namespace)

    with patch.object(target, "drop_namespace", drop_namespace):
        code, text = tool.run("apply", "--allow-drops", target=target)

    assert code == 1
    assert f"DROP {OLD}" in text.split("Applied (")[1].split("\n")[0]
    assert f"Failed: DROP {OLD_2} (tables dropped before that: -)" in text

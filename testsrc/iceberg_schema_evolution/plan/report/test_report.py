"""The report model and its two renderers. No catalog is needed: the plans are built by hand."""

import copy
import io
import re

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st
from markdown_it import MarkdownIt
from pyiceberg.partitioning import PartitionField, PartitionSpec
from pyiceberg.schema import Schema
from pyiceberg.table.sorting import SortField, SortOrder
from pyiceberg.transforms import DayTransform, IdentityTransform
from pyiceberg.types import IntegerType, LongType, NestedField, StringType, StructType, TimestampType
from rich.console import Console

from iceberg_schema_evolution.display import visible
from iceberg_schema_evolution.models import (
    IcebergIdentifier,
    IcebergMetadata,
    IcebergSupportedObjectType,
    SnapshotSummary,
)
from iceberg_schema_evolution.plan.diff.db_diff import calculate_database_diff
from iceberg_schema_evolution.plan.diff.table_diff import calculate_table_diff
from iceberg_schema_evolution.plan.models import EvolutionPlan, NamespaceTable, PlanAction
from iceberg_schema_evolution.plan.report.build import build_report
from iceberg_schema_evolution.plan.report.details import quoted, shown_name
from iceberg_schema_evolution.plan.report.markdown import END_OF_SUMMARY, markdown_text, render_markdown
from iceberg_schema_evolution.plan.report.terminal import print_report

NAMESPACE, TABLE = IcebergSupportedObjectType.NAMESPACE, IcebergSupportedObjectType.TABLE
TARGET = {"catalog_type": "jdbc", "catalog_name": "prod", "uri": "postgresql://db:5432/ice", "warehouse": "s3://wh"}
ID = NestedField(1, "id", IntegerType(), required=True)


def report_of(*plans, allow_drops=False, allow_format_upgrade=False, commit=None):
    options = {"allow_drops": allow_drops, "allow_format_upgrade": allow_format_upgrade}
    return build_report(list(plans), TARGET, commit, "sha256:4711", options)


def table_metadata(*fields, properties=None, snapshot=None, spec=None, order=None, version=2):
    return IcebergMetadata(
        resource_type=TABLE,
        schema=Schema(*(fields or (ID,))),
        partition_spec=spec or PartitionSpec(),
        sort_order=order or SortOrder(),
        properties=properties or {},
        format_version=version,
        snapshot=snapshot or SnapshotSummary(),
    )


def namespace_metadata(**properties):
    return IcebergMetadata(resource_type=NAMESPACE, schema=None, properties=properties)


def update(current, desired, db="sales", table="orders"):
    diff = calculate_table_diff(current, desired)
    identifier = IcebergIdentifier(None, db, table, TABLE)
    return EvolutionPlan(identifier, PlanAction.UPDATE, table_diff=diff, current_metadata=current)


def create(metadata, db="sales", table="orders"):
    is_table = metadata.resource_type is TABLE
    identifier = IcebergIdentifier(None, db, table if is_table else None, metadata.resource_type)
    return EvolutionPlan(identifier, PlanAction.CREATE, desired_metadata=metadata)


def drop_table(name, metadata=None, db="sales"):
    identifier = IcebergIdentifier(None, db, name, TABLE)
    return EvolutionPlan(identifier, PlanAction.DROP, current_metadata=metadata or table_metadata())


def drop_namespace(name, *tables, errors=(), **properties):
    children = [NamespaceTable((name, t), f"uuid-{t}", table_metadata()) for t in tables]
    return EvolutionPlan(
        IcebergIdentifier(None, name, None, NAMESPACE),
        PlanAction.DROP,
        current_metadata=namespace_metadata(**properties),
        namespace_tables=children,
        errors=list(errors),
    )


def terminal(report, width=200):
    console = Console(width=width, file=io.StringIO(), record=True, emoji=False)
    print_report(console, report)
    return console.export_text()


def markdown_lines(report):
    """The text of each list item, heading, paragraph and table cell, as a Markdown viewer shows it."""
    tokens = MarkdownIt("commonmark", {"html": True}).enable("table").parse(render_markdown(report))
    lines = []
    for token in tokens:
        if token.type != "inline":
            continue
        assert all(child.type in ("text", "text_special", "strong_open", "strong_close") for child in token.children)
        lines.append("".join(child.content for child in token.children))
    return lines


def rows(report, group=0):
    return [(r.depth, r.name, r.action, r.detail) for r in report.groups[group].rows]


# --- The drop group --------------------------------------------------------------------------------------------------

DROP_COLUMN = update(table_metadata(ID, NestedField(2, "legacy", StringType())), table_metadata(ID))


def test_the_headline_counts_every_drop_and_what_happens_to_it():
    plans = [drop_namespace("archive", "a"), drop_table("old"), DROP_COLUMN]

    assert report_of(*plans).headline == "DESTRUCTIVE CHANGES: 4 (0 permitted, 3 skipped, 1 violation)"
    assert report_of(*plans, allow_drops=True).headline == (
        "DESTRUCTIVE CHANGES: 4 (4 permitted, 0 skipped, 0 violations)"
    )


def test_without_the_flag_the_drops_are_marked_as_not_applied():
    snapshot = SnapshotSummary(rows=1204332, date="2026-03-02")
    report = report_of(drop_namespace("archive"), drop_table("old", table_metadata(snapshot=snapshot)), DROP_COLUMN)

    assert report.groups[0].title.startswith("NOT APPLIED: ") and "--allow-drops is not set" in report.groups[0].title
    assert rows(report) == [
        (0, "archive", "DROP NAMESPACE", "no tables and no views are visible; skipped"),
        (0, "sales", "", "namespace"),
        (1, "old", "DROP TABLE", "rows: 1,204,332, last snapshot: 2026-03-02; skipped"),
        (1, "orders", "", "table"),
        (2, "legacy", "DROP COLUMN", "string; violation: apply fails"),
    ]
    assert "The data files stay in storage." in report.groups[0].notes


def test_with_the_flag_the_drops_are_permitted():
    report = report_of(drop_namespace("archive", "b", "a"), DROP_COLUMN, allow_drops=True)

    assert report.groups[0].title == "DROPS NAMESPACES, TABLES AND COLUMNS"
    assert rows(report) == [
        (0, "archive", "DROP NAMESPACE", "no views are visible"),
        (1, "a", "DROP TABLE", "rows: unknown, last snapshot: unknown"),
        (1, "b", "DROP TABLE", "rows: unknown, last snapshot: unknown"),
        (0, "sales", "", "namespace"),
        (1, "orders", "", "table"),
        (2, "legacy", "DROP COLUMN", "string"),
    ]
    assert "cannot see every view" in report.groups[0].notes[1]


def test_a_namespace_that_cannot_be_dropped_is_blocked_only_with_the_flag():
    plan = drop_namespace("archive", "a", errors=["archive.v: cannot be read"])

    blocked = report_of(plan, allow_drops=True)
    assert blocked.headline == "DESTRUCTIVE CHANGES: 2 (0 permitted, 0 skipped, 0 violations, 2 blocked)"
    assert rows(blocked)[:2] == [
        (0, "archive", "DROP NAMESPACE", "blocked: apply fails"),
        (1, "✗ archive.v: cannot be read (apply fails)", "", ""),
    ]

    skipped = report_of(plan)
    assert skipped.headline == "DESTRUCTIVE CHANGES: 2 (0 permitted, 2 skipped, 0 violations)"
    assert rows(skipped)[1] == (1, "⚠️  archive.v: cannot be read", "", "")


def test_a_nested_column_has_its_type_and_an_unambiguous_name():
    def nested(*names):
        return StructType(*(NestedField(10 + i, n, LongType()) for i, n in enumerate(names)))

    current = table_metadata(NestedField(1, "a", nested("b", "c")), NestedField(2, "x.y", StringType()))
    report = report_of(update(current, table_metadata(NestedField(1, "a", nested("b")))))

    assert {name: detail.split(";")[0] for _, name, action, detail in rows(report) if action} == {
        '"x.y"': "string",
        "a.c": "long",
    }


# --- The other groups ------------------------------------------------------------------------------------------------


def test_changes_that_can_break_readers_or_writers():
    ts = NestedField(3, "ts", TimestampType())
    current = table_metadata(
        ID,
        NestedField(2, "amount", IntegerType(), required=True),
        ts,
        spec=PartitionSpec(
            PartitionField(3, 1000, DayTransform(), "d"), PartitionField(1, 1001, IdentityTransform(), "id")
        ),
    )
    desired = table_metadata(
        ID,
        NestedField(2, "amount", LongType(), required=False),
        ts,
        spec=PartitionSpec(PartitionField(3, 1000, DayTransform(), "day")),
        version=3,
    )

    report = report_of(update(current, desired))

    assert report.headline == "DESTRUCTIVE CHANGES: 0"
    assert [g.title for g in report.groups] == ["CAN BREAK READERS OR WRITERS"]
    assert rows(report)[2:] == [
        (2, "format version", "UPGRADE FORMAT", "v2 -> v3; irreversible; apply fails without --allow-format-upgrade"),
        (2, "amount", "CHANGE TYPE", "int -> long"),
        (2, "amount", "CHANGE NULLABILITY", "Required -> Optional"),
        (2, "d", "RENAME PARTITION FIELD", "-> day"),
        (2, "id", "REMOVE PARTITION FIELD", ""),
    ]
    allowed = report_of(update(current, desired), allow_format_upgrade=True)
    assert rows(allowed)[2] == (2, "format version", "UPGRADE FORMAT", "v2 -> v3; irreversible")


def test_removed_settings_of_a_table_and_a_namespace():
    db_diff = calculate_database_diff(namespace_metadata(team="a", old="b"), namespace_metadata(team="a"))
    namespace = EvolutionPlan(
        IcebergIdentifier(None, "sales", None, NAMESPACE),
        PlanAction.UPDATE,
        database_diff=db_diff,
        current_metadata=namespace_metadata(team="a", old="b"),
    )
    table = update(table_metadata(properties={"write.x": "1", "keep": "1"}), table_metadata(properties={"keep": "2"}))

    report = report_of(namespace, table)

    assert [g.title for g in report.groups] == ["REMOVES SETTINGS"]
    assert rows(report) == [
        (0, "sales", "", "namespace"),
        (1, '"old"', "REMOVE PROPERTY", ""),
        (1, "orders", "", "table"),
        (2, '"write.x"', "REMOVE PROPERTY", ""),
    ]
    assert report.other_changes == "properties set: 1"


def test_other_changes_are_counted():
    current = table_metadata(ID, NestedField(2, "note", StringType(), doc="a"))
    desired = table_metadata(
        ID,
        NestedField(2, "note", StringType(), doc="b"),
        NestedField(3, "ts", TimestampType()),
        properties={"a": "1"},
        spec=PartitionSpec(PartitionField(3, 1000, DayTransform(), "d")),
        order=SortOrder(SortField(1, IdentityTransform())),
    )
    report = report_of(
        create(namespace_metadata()), create(table_metadata()), create(table_metadata()), update(current, desired)
    )
    assert report.groups == ()
    assert report.other_changes == (
        "namespaces created: 1, tables created: 2, properties set: 1, columns added: 1, column comments changed: 1, "
        "partition fields added: 1, sort order differences (not applied): 1"
    )


# --- The whole report ------------------------------------------------------------------------------------------------


def test_the_builder_changes_no_plan_and_calls_nothing():
    class NoCalls:
        def __getattr__(self, name):
            raise AssertionError(f"the report builder used the target table: {name}")

    plans = [drop_namespace("archive", "a"), DROP_COLUMN, create(table_metadata(properties={"db.password": "x"}))]
    before = copy.deepcopy(plans)
    for plan in plans:
        plan.target_table = NoCalls()

    report_of(*plans, allow_drops=True)

    for plan in plans:
        plan.target_table = None
    assert plans == before


def test_the_header():
    header = dict(report_of(DROP_COLUMN, commit="4f2c9e1").header)
    assert header == {
        "Catalog": "prod (jdbc)",
        "Target": "postgresql://db:5432/ice",
        "Warehouse": "s3://wh",
        "Schemas commit": "4f2c9e1",
        "Plan digest": "sha256:4711",
    }
    assert dict(report_of().header)["Schemas commit"] == "not provided"


def test_an_empty_report():
    report = report_of()
    assert "No changes detected." in terminal(report)
    lines = markdown_lines(report)
    assert lines[1] == "DESTRUCTIVE CHANGES: 0" and lines[-1] == "No changes detected."


def test_the_destructive_changes_come_first_on_the_terminal():
    text = terminal(report_of(create(table_metadata(), table="new"), DROP_COLUMN))
    order = ["DESTRUCTIVE CHANGES: 1", "Plan digest: sha256:4711", "DROP COLUMN", "Other changes:", "TABLE CREATE: "]
    assert [text.index(part) for part in order] == sorted(text.index(part) for part in order)


def test_the_terminal_has_no_destructive_header_without_such_a_change():
    text = terminal(report_of(create(table_metadata())))
    assert "DESTRUCTIVE" not in text and "TABLE CREATE: sales.orders" in text


FULL = table_metadata(
    NestedField(1, "id", LongType(), required=True, doc="the  key\\n"),
    NestedField(2, "device", StructType(NestedField(4, "os", StringType(), doc='a "quoted" | word')), required=False),
    NestedField(3, "ts", TimestampType()),
    properties={"write.x": "C:\\temp", "note": "a `code` <b>"},
    spec=PartitionSpec(PartitionField(3, 1000, DayTransform(), "ts_day")),
    order=SortOrder(SortField(1, IdentityTransform())),
)


def test_a_create_is_shown_in_full_in_both_outputs():
    report = report_of(create(FULL))
    facts = [
        "sales.orders",
        *("id", "long", "Required", r'"the \u0020key\\n"'),
        *("device.os", "string", "Optional", r'"a \"quoted\" | word"'),
        *("ts_day", "day", "identity", "ASC", "NULLS FIRST", "Format version: 2"),
        *('"write.x"', r'"C:\\temp"', '"note"', '"a `code` <b>"'),
    ]
    text, lines = terminal(report), "\n".join(markdown_lines(report))
    for fact in facts:
        assert fact in text, fact
        assert fact in lines, fact


def _property(value):
    return table_metadata(properties={"note": value})


def _comment(doc):
    return table_metadata(NestedField(1, "id", IntegerType(), required=True, doc=doc))


@pytest.mark.parametrize(
    ("one", "other"),
    [
        (_property("1"), _property("2")),
        (_property("a b"), _property("a  b")),
        (_property("a"), _property("a ")),
        (_property("a\tb"), _property("a\\tb")),
        (_property("a\\b"), _property("a\\\\b")),
        (_comment("x"), _comment("y")),
        (_comment("x y"), _comment("x  y")),
    ],
)
def test_two_different_updates_never_look_the_same(one, other):
    reports = [report_of(update(table_metadata(), desired)) for desired in (one, other)]
    assert terminal(reports[0]) != terminal(reports[1])
    assert markdown_lines(reports[0]) != markdown_lines(reports[1])


def test_a_sort_order_difference_is_shown_as_not_applied():
    order = SortOrder(SortField(1, IdentityTransform()))
    report = report_of(update(table_metadata(), table_metadata(order=order)))
    for text in (terminal(report), "\n".join(markdown_lines(report))):
        assert "Sort Order Difference Detected (apply leaves the target order unchanged)" in text
        assert "Current sort order: none" in text and "Desired sort order" in text


# --- Hidden properties -----------------------------------------------------------------------------------------------

HIDDEN = {"demo.password": "sentinel-a", "s3.proxy-uri": "http://u:sentinel-b@proxy", "team": "data"}


@pytest.mark.parametrize(
    ("plan", "expected"),
    [
        (
            create(table_metadata(properties=HIDDEN)),
            "apply sets 2 sensitive properties that this report does not show. A change to their names or values does "
            "not make this plan stale, if the number stays 2.",
        ),
        (create(namespace_metadata(**HIDDEN)), "apply sets 2 sensitive properties that this report does not show."),
        (
            update(table_metadata(properties=HIDDEN), table_metadata(properties={"team": "x"})),
            "2 sensitive properties preserved (not shown)",
        ),
        (
            drop_table("old", table_metadata(properties=HIDDEN)),
            "2 sensitive properties omitted from this report; skipped",
        ),
        (drop_namespace("old", **HIDDEN), "2 sensitive properties omitted from this report; skipped"),
    ],
    ids=["create table", "create namespace", "update", "drop table", "drop namespace"],
)
def test_hidden_properties_are_only_counted(plan, expected):
    report = report_of(plan)
    for text in (terminal(report, width=400), "\n".join(markdown_lines(report))):
        assert expected in text
        for part in ("sentinel", "demo.password", "s3.proxy-uri"):
            assert part not in text
    assert "sentinel" not in repr(report) and "demo.password" not in repr(report)


# --- Untrusted text --------------------------------------------------------------------------------------------------

NASTY = [
    "[x](javascript:alert(1))",
    "<script>alert(1)</script>",
    "</li><img src=x onerror=1>",
    END_OF_SUMMARY,
    "a|b",
    "`code`",
    "**bold** _it_ ~~s~~",
    "# heading",
    "- item",
    "1. one",
    "a\nb\r\n# c",
    "\x1b[31mred\x07",
    "&lt;",
    "\\",
    "\\\\|",
    "[bold red]rich[/bold red]",
    "\u202eright",
    "https://example.com",
]


@pytest.mark.parametrize("text", NASTY)
def test_names_and_values_are_literal_text_in_both_outputs(text):
    plan = drop_table(text, db=text)
    desired = table_metadata(NestedField(1, text, IntegerType(), required=True, doc=text), properties={text: text})
    report = report_of(plan, create(desired, table=text))

    lines = markdown_lines(report)
    name, value = visible(shown_name((text,))), visible(quoted(text))
    assert f"{name} DROP TABLE rows: unknown, last snapshot: unknown; skipped" in lines
    # A cell for the column, and one each for the comment, the key and the value. The name can equal the quoted value.
    assert lines.count(name) + (lines.count(value) if name != value else 0) == 4
    assert render_markdown(report).splitlines().count(END_OF_SUMMARY) == 1

    shown = terminal(report, width=1000)
    assert f"\n    {name}  DROP TABLE" in shown and shown.count(value) >= 3
    assert not re.search(r"[\x00-\x09\x0b-\x1f\x7f]", shown + render_markdown(report))


@settings(deadline=None, database=None, derandomize=True)
@given(st.text(max_size=30))
@example("  a  ")
@example("&amp;&#124;")
@example("\\\\*")
@example("a@b.c")
def test_a_markdown_viewer_shows_exactly_the_text(text):
    source = f"| h |\n| --- |\n| x{markdown_text(text)}x |\n"
    tokens = MarkdownIt("commonmark").enable("table").parse(source)
    cells = [t for t in tokens if t.type == "inline"]
    assert len(cells) == 2
    assert "".join(c.content for c in cells[1].children) == f"x{visible(text)}x"
    assert all(c.type in ("text", "text_special") for c in cells[1].children)


def test_a_long_report_is_never_shortened_and_its_summary_stays_short():
    fields = [NestedField(i, f"column_{i}", StringType(), doc="d" * 100) for i in range(1, 8001)]
    text = render_markdown(report_of(create(table_metadata(*fields)), DROP_COLUMN))

    assert len(text.encode()) > 1024 * 1024
    assert text.count(markdown_text("d" * 100)) == 8000
    summary = text.partition(END_OF_SUMMARY)[0]
    assert len(summary) < 2000 and "DESTRUCTIVE CHANGES\\: 1" in summary and "legacy" not in summary

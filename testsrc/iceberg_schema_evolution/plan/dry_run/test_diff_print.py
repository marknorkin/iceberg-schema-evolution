import json

import pytest
from pyiceberg.partitioning import UNPARTITIONED_PARTITION_SPEC, PartitionField, PartitionSpec
from pyiceberg.schema import Schema
from pyiceberg.table.sorting import UNSORTED_SORT_ORDER, NullOrder, SortDirection, SortField, SortOrder
from pyiceberg.transforms import BucketTransform, DayTransform, IdentityTransform, VoidTransform
from pyiceberg.types import IntegerType, ListType, LongType, MapType, NestedField, StringType, StructType, TimestampType
from rich.console import Console

from iceberg_schema_evolution.models import IcebergIdentifier, IcebergMetadata, IcebergSupportedObjectType
from iceberg_schema_evolution.plan.diff.db_diff import DatabaseDiff
from iceberg_schema_evolution.plan.diff.table_diff import SchemaDiff, TableDiff, calculate_table_diff
from iceberg_schema_evolution.plan.dry_run.diff_print import print_create, print_visual_diff


@pytest.fixture
def console():
    """Returns a console that captures output instead of printing to stdout."""
    # width=120 ensures tables don't wrap unexpectedly during assertions
    return Console(record=True, width=120)


def test_print_visual_diff_database_properties(console):
    """Verifies output for database property additions and removals."""
    diff = DatabaseDiff(
        has_changes=True, properties_to_set={"owner": "data-team", "ttl": "30d"}, properties_to_remove=["legacy_tag"]
    )

    print_visual_diff(console, _database("test_db"), diff)
    output = console.export_text()

    assert "DATABASE UPDATE: test_db" in output
    assert "Property Changes" in output
    # Check Set
    assert "owner" in output
    assert "SET" in output
    assert 'SET "data-team"' in output
    # Check Remove
    assert "legacy_tag" in output
    assert "REMOVED" in output


def test_print_visual_diff_database_no_properties(console):
    """Verifies output format when a DB diff exists but has no property changes."""
    diff = DatabaseDiff(has_changes=True)  # Defaults to empty sets

    print_visual_diff(console, _database("empty_db_diff"), diff)
    output = console.export_text()

    assert "DATABASE UPDATE: empty_db_diff" in output
    assert "Property Changes" not in output


def test_print_visual_diff_table_schema_add_drop(console):
    """Verifies visualization of adding and dropping columns."""
    schema_diff = SchemaDiff(
        columns_to_add=[NestedField(1, "new_col", IntegerType(), required=False)],
        columns_to_drop=["old_col"],
        columns_to_alter=[],
    )
    diff = TableDiff(has_changes=True, schema_diff=schema_diff)

    print_visual_diff(console, _table("schema_table"), diff)
    output = console.export_text()

    assert "TABLE UPDATE: db.schema_table" in output
    assert "Schema Evolution" in output
    # Add
    assert "new_col" in output
    assert "ADD" in output
    assert "int" in output
    # Drop
    assert "old_col" in output
    assert "DROP" in output


def test_print_visual_diff_table_schema_alter(console):
    """Verifies details for column alterations (Type, Nullability, Doc)."""
    schema_diff = SchemaDiff(
        columns_to_add=[],
        columns_to_drop=[],
        columns_to_alter=[
            {"column": "id", "desired": "long", "required": True},
            {"column": "desc", "doc": "new description"},
        ],
    )
    diff = TableDiff(has_changes=True, schema_diff=schema_diff)

    print_visual_diff(console, _table("alter_table"), diff)
    output = console.export_text()

    # Alter 1
    assert "id" in output
    assert "ALTER" in output
    assert "Type -> long" in output
    assert "Nullability -> Required" in output

    # Alter 2
    assert "desc" in output
    assert 'Comment -> "new description"' in output


def test_print_visual_diff_table_properties(console):
    """Verifies table property updates."""
    diff = TableDiff(
        has_changes=True,
        schema_diff=SchemaDiff([], [], []),
        properties_to_set={"format-version": "2"},
        properties_to_remove=["obsolete-prop"],
    )

    print_visual_diff(console, _table("prop_table"), diff)
    output = console.export_text()

    assert "Table Properties" in output
    assert "format-version" in output
    assert "2" in output
    assert "obsolete-prop" in output
    assert "REMOVED" in output


def test_print_visual_diff_table_partitioning(console):
    """Shows the old and the new partition spec, each with the column names of its own schema."""
    current = _table_metadata(
        NestedField(1, "id", LongType()),
        NestedField(2, "ts", TimestampType()),
        spec=PartitionSpec(
            PartitionField(2, 1000, DayTransform(), "ts_day"), PartitionField(1, 1001, VoidTransform(), "old_id")
        ),
    )
    desired = _table_metadata(
        NestedField(1, "ts", TimestampType()),
        NestedField(2, "id", LongType()),
        spec=PartitionSpec(PartitionField(2, 1000, BucketTransform(16), "id_bucket")),
    )
    diff = calculate_table_diff(current, desired)

    print_visual_diff(console, _table("part_table"), diff)
    output = console.export_text()

    assert "Partition Spec Update Detected" in output
    old, new = output.split("New partitioning")
    assert "Current partitioning" in old
    assert _rows(old)[1:] == [["ts_day", "ts", "day"]]  # the first row is the panel; the void field is not shown
    assert _rows(new) == [["id_bucket", "id", "bucket[16]"]]


def test_print_visual_diff_table_sort_order(console):
    """Shows the current and the desired sort order, and says that apply does not change it."""
    column = NestedField(1, "id", LongType())
    order = SortOrder(SortField(1, IdentityTransform(), SortDirection.DESC, NullOrder.NULLS_LAST))
    is_sorted, is_unsorted = _table_metadata(column, order=order), _table_metadata(column)
    row = ["id", "identity", "DESC", "NULLS LAST"]

    print_visual_diff(console, _table("sort_table"), calculate_table_diff(is_unsorted, is_sorted))
    output = console.export_text()

    assert "Sort Order Difference Detected" in output
    assert "apply leaves the target order unchanged" in output
    assert "Current sort order: none" in output
    assert row in _rows(output.split("Desired sort order")[1])

    # An empty local order does not mean that the operator wants to clear the target order: no command is suggested
    print_visual_diff(console, _table("sort_table"), calculate_table_diff(is_sorted, is_unsorted))
    output = console.export_text()

    assert "apply leaves the target order unchanged" in output
    assert row in _rows(output.split("Current sort order")[1])
    assert "Desired sort order: none" in output
    assert "WRITE ORDERED BY" not in output


def test_print_visual_diff_unknown_type(console):
    """Verifies handling of unknown diff objects."""

    class UnknownDiff:
        pass

    print_visual_diff(console, _table("weird_resource"), UnknownDiff())
    output = console.export_text()

    assert "Unknown diff type for db.weird_resource" in output


def test_print_table_diff_format_version_upgrade_and_downgrade(console):
    # given
    upgrade = TableDiff(has_changes=True, current_format_version=1, desired_format_version=2)
    downgrade = TableDiff(has_changes=True, current_format_version=2, desired_format_version=1)

    # when
    print_visual_diff(console, _table("up"), upgrade)
    print_visual_diff(console, _table("down"), downgrade)

    # then
    output = console.export_text()
    assert "Format Version Upgrade v1 -> v2" in output
    assert "--allow-format-upgrade" in output
    assert "Format Version v2 -> v1: no downgrades" in output


MARKUP = "[red]x[/red]"


def test_print_visual_diff_table_shows_markup_in_data_literally(console):
    schema_diff = SchemaDiff(
        columns_to_add=[NestedField(1, f"new_{MARKUP}", IntegerType(), required=False)],
        columns_to_drop=[f"old_{MARKUP}"],
        columns_to_alter=[{"column": f"alt_{MARKUP}", "desired": f"type {MARKUP}"}],
    )
    diff = TableDiff(
        has_changes=True,
        schema_diff=schema_diff,
        properties_to_set={"p": MARKUP, f"k_{MARKUP}": "v"},
        properties_to_remove=[f"gone_{MARKUP}"],
    )

    print_visual_diff(console, _table(MARKUP), diff)
    output = console.export_text()

    for literal in (
        f"TABLE UPDATE: db.{MARKUP}",
        f"new_{MARKUP}",
        f"old_{MARKUP}",
        f"alt_{MARKUP}",
        f"type {MARKUP}",
        f"k_{MARKUP}",
        f"gone_{MARKUP}",
    ):
        assert literal in output
    assert MARKUP in output.split("Table Properties")[1]  # the property value


def test_print_visual_diff_database_shows_markup_in_data_literally(console):
    diff = DatabaseDiff(
        has_changes=True, properties_to_set={f"k_{MARKUP}": MARKUP}, properties_to_remove=[f"gone_{MARKUP}"]
    )

    print_visual_diff(console, _database(f"db_{MARKUP}"), diff)
    output = console.export_text()

    assert f"DATABASE UPDATE: db_{MARKUP}" in output
    assert f"k_{MARKUP}" in output
    assert f'SET "{MARKUP}"' in output
    assert f"gone_{MARKUP}" in output


def test_print_visual_diff_value_cannot_forge_a_row(console):
    """A value cannot close the cell's style and print its own colored text."""
    forged = "x[/green] [red]REMOVED[/red]"
    diff = TableDiff(has_changes=True, schema_diff=SchemaDiff(), properties_to_set={"p": forged})

    print_visual_diff(console, _table("t"), diff)

    assert forged in console.export_text()


CONTROL = "\x1b[1A\x1b[2K"  # cursor up, erase line


def test_print_visual_diff_shows_control_sequences_in_data_instead_of_sending_them(console):
    schema_diff = SchemaDiff(columns_to_add=[NestedField(1, f"c{CONTROL}", IntegerType(), required=False)])
    diff = TableDiff(
        has_changes=True,
        schema_diff=schema_diff,
        properties_to_set={"note": f"harmless{CONTROL}"},
        properties_to_remove=[f"gone{CONTROL}"],
    )

    print_visual_diff(console, _table(f"t{CONTROL}"), diff)
    output = console.export_text()

    assert "\x1b" not in output
    for literal in ('db."t\\x1b[1A\\x1b[2K"', "c\\x1b[1A", "harmless\\u001b[1A", "gone\\u001b[1A"):
        assert literal in output


def test_shared_console_leaves_emoji_codes_in_data_as_text():
    from iceberg_schema_evolution.logging import console as shared_console

    with shared_console.capture() as captured:
        print_visual_diff(
            shared_console,
            _table("t"),
            TableDiff(has_changes=True, schema_diff=SchemaDiff(), properties_to_set={"p": ":white_check_mark:"}),
        )

    assert ":white_check_mark:" in captured.get()
    assert "✅" not in captured.get()


def test_print_visual_diff_nested_changes_without_field_ids(console):
    """Nested adds show their dotted path, types show no field ids, unsupported changes are flagged."""
    struct = StructType(NestedField(7, "os", StringType()), NestedField(8, "version", StringType()))
    schema_diff = SchemaDiff(
        columns_to_add=[NestedField(3, "device2", struct)],
        nested_columns_to_add=[(("device", "browser"), NestedField(9, "browser", StringType()))],
        unsupported_changes=["tags: cannot change type list<string> -> string"],
    )
    diff = TableDiff(has_changes=True, schema_diff=schema_diff)

    print_visual_diff(console, _table("nested_table"), diff)
    output = console.export_text()

    assert "struct<os: string, version: string>" in output
    assert "7:" not in output
    assert "device.browser" in output
    assert "✗ tags: cannot change type list<string> -> string (not supported in place: apply fails)" in output


def _table_metadata(*fields, spec=UNPARTITIONED_PARTITION_SPEC, order=UNSORTED_SORT_ORDER, properties=None):
    return IcebergMetadata(
        resource_type=IcebergSupportedObjectType.TABLE,
        schema=Schema(*fields),
        partition_spec=spec,
        sort_order=order,
        properties=properties or {},
        format_version=2,
    )


def _database_metadata(properties):
    return IcebergMetadata(resource_type=IcebergSupportedObjectType.NAMESPACE, schema=None, properties=properties)


def _table(name):
    return IcebergIdentifier(catalog=None, db="db", table=name, type=IcebergSupportedObjectType.TABLE)


def _database(name):
    return IcebergIdentifier(catalog=None, db=name, table=None, type=IcebergSupportedObjectType.NAMESPACE)


def _rows(output):
    """The cells of each data row in the Rich tables."""
    return [[cell.strip() for cell in line.strip("│").split("│")] for line in output.splitlines() if line[:1] == "│"]


def test_print_create_database(console):
    print_create(console, _database("sales"), _database_metadata({"owner-team": "data", "comment": "Sales data"}))
    output = console.export_text()

    assert "DATABASE CREATE: sales" in output
    assert ['"owner-team"', '"data"'] in _rows(output)
    assert ['"comment"', '"Sales data"'] in _rows(output)
    assert "Columns" not in output
    assert "Unknown diff type" not in output


def test_print_create_database_without_properties(console):
    print_create(console, _database("sales"), _database_metadata({}))

    assert "Properties: none" in console.export_text()


def test_print_create_table_shows_the_whole_definition(console):
    device = StructType(NestedField(5, "os", StringType(), required=True, doc="OS name"))
    meta = _table_metadata(
        NestedField(1, "id", LongType(), required=True, doc="Primary key"),
        NestedField(2, "ts", TimestampType(), required=False),
        NestedField(3, "device", device, required=False),
        spec=PartitionSpec(
            PartitionField(2, 1000, DayTransform(), "ts_day"), PartitionField(1, 1001, BucketTransform(16), "id_bucket")
        ),
        order=SortOrder(
            SortField(5, IdentityTransform(), SortDirection.DESC, NullOrder.NULLS_LAST),
            SortField(1, IdentityTransform(), SortDirection.ASC, NullOrder.NULLS_FIRST),
        ),
        properties={"write.format.default": "parquet"},
    )

    print_create(console, _table("events"), meta)
    output = console.export_text()

    assert "TABLE CREATE: db.events" in output
    assert "Format version: 2" in output
    rows = _rows(output)
    for row in (
        ["id", "long", "Required", '"Primary key"'],
        ["ts", "timestamp", "Optional", ""],
        ["device", "struct<os: string>", "Optional", ""],
        ["device.os", "string", "Required", '"OS name"'],
        ["ts_day", "ts", "day"],
        ["id_bucket", "id", "bucket[16]"],
        ["device.os", "identity", "DESC", "NULLS LAST"],
        ["id", "identity", "ASC", "NULLS FIRST"],
        ['"write.format.default"', '"parquet"'],
    ):
        assert row in rows


def test_print_create_table_shows_the_nullability_inside_lists_and_maps(console):
    items = ListType(3, StructType(NestedField(4, "sku", StringType(), required=True)), element_required=True)
    counts = MapType(6, StringType(), 7, LongType(), value_required=False)

    print_create(
        console, _table("t"), _table_metadata(NestedField(1, "items", items), NestedField(2, "counts", counts))
    )

    rows = _rows(console.export_text())
    assert ["items.element", "struct<sku: string>", "Required", ""] in rows
    assert ["items.element.sku", "string", "Required", ""] in rows
    assert ["counts.key", "string", "Required", ""] in rows
    assert ["counts.value", "long", "Optional", ""] in rows


def test_print_create_table_says_which_parts_are_empty(console):
    print_create(console, _table("t"), _table_metadata(NestedField(1, "id", LongType())))
    output = console.export_text()

    for part in ("Partitioning: none", "Sort order: none", "Properties: none"):
        assert part in output


def test_print_create_tells_a_column_with_a_dot_from_a_nested_field(console):
    print_create(console, _table("t"), _table_metadata(NestedField(1, "a.b", LongType())))

    assert ['"a.b"', "long", "Optional", ""] in _rows(console.export_text())


def test_print_create_shows_a_long_value_in_full_on_a_narrow_terminal():
    narrow = Console(record=True, width=40)
    value = "".join(f"{i:03d}" for i in range(50))

    print_create(narrow, _database("db"), _database_metadata({"p": value}))

    assert "".join(row[-1] for row in _rows(narrow.export_text()) if row[0] in ('"p"', "")) == f'"{value}"'


@pytest.mark.parametrize("data", [MARKUP, CONTROL])
def test_print_create_shows_data_literally(data):
    console = Console(record=True, width=250)
    struct = StructType(NestedField(2, f"nested{data}", StringType()))
    meta = _table_metadata(
        NestedField(1, f"col{data}", struct, doc=f"doc{data}"),
        spec=PartitionSpec(PartitionField(2, 1000, IdentityTransform(), f"part{data}")),
        order=SortOrder(SortField(2, IdentityTransform())),
        properties={f"key{data}": f"value{data}"},
    )

    print_create(console, _table(f"table{data}"), meta)
    print_create(console, _database(f"db{data}"), _database_metadata({f"dbkey{data}": f"dbvalue{data}"}))
    output = console.export_text()

    assert "\x1b" not in output
    for name in ("table", "col", "nested", "part", "db"):
        assert name + data.replace("\x1b", "\\x1b") in output
    for text in ("doc", "key", "value", "dbkey", "dbvalue"):  # free text is shown as a JSON string
        assert f'"{text}{data}"'.replace("\x1b", "\\u001b") in output


def _create_output(meta, name="x"):
    console = Console(record=True, width=80)
    is_table = meta.resource_type == IcebergSupportedObjectType.TABLE
    print_create(console, _table(name) if is_table else _database(name), meta)
    return console.export_text()


def test_print_create_tells_a_wrapped_property_from_two_properties():
    a, b, x, y = "a" * 36, "b" * 36, "x" * 37, "y" * 37

    one = _create_output(_database_metadata({a + b: x + y}))
    two = _create_output(_database_metadata({a: x, b: y}))

    assert one.count("├") == 0
    assert two.count("├") == 1


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("data", "data "),
        ("data", " data"),
        ("a\tb", "a\\x09b"),
        ("a\tb", "a\\tb"),
        ("a\u202eb", "a\\u202eb"),
        ("a b", "a\u00a0b"),
        ("a  b", "a \\u0020b"),
        ("a" * 60 + " " + "b" * 60, "a" * 60 + "  " + "b" * 60),  # the spaces are where the line wraps
    ],
)
def test_print_create_shows_different_texts_differently(first, second):
    def outputs(text):
        column = NestedField(1, "id", LongType(), doc=text)
        return (
            _create_output(_database_metadata({"team": text})),
            _create_output(_database_metadata({text: "team"})),
            _create_output(_table_metadata(column)),
        )

    for shown_first, shown_second in zip(outputs(first), outputs(second), strict=True):
        assert shown_first != shown_second


def test_print_create_tells_an_empty_comment_from_no_comment():
    def output(doc):
        return _create_output(_table_metadata(NestedField(1, "id", LongType(), doc=doc)))

    assert output("") != output(None)


LONG = "normalized_for_monthly_reports_of_all_regions_and_countries"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (f"customer_name {LONG}", f"customer_name  {LONG}"),
        (f"customer_name {LONG}", f"customer_name{LONG}"),
        ("a" * 70 + " b", "a" * 70 + "  b"),
        ("a b", "a\\u0020b"),
        ("a b", '"a\\u0020b"'),
        ("part", "part "),
        ('a "b', 'a ""b'),
    ],
)
def test_print_create_shows_different_names_differently(first, second):
    def outputs(name):
        column = NestedField(1, "id", LongType())
        named = NestedField(1, name, LongType())
        struct = NestedField(1, "s", StructType(NestedField(2, name, LongType())))
        spec = PartitionSpec(PartitionField(1, 1000, IdentityTransform(), name))
        source = PartitionSpec(PartitionField(1, 1000, IdentityTransform(), "p"))
        order = SortOrder(SortField(1, IdentityTransform()))
        return (
            _create_output(_table_metadata(named)),
            _create_output(_table_metadata(struct)),
            _create_output(_table_metadata(column, spec=spec)),
            _create_output(_table_metadata(named, spec=source)).split("Partitioning")[1],
            _create_output(_table_metadata(named, order=order)).split("Sort order")[1],
            _create_output(_table_metadata(column), name),
            _create_output(_database_metadata({}), name),
        )

    for shown_first, shown_second in zip(outputs(first), outputs(second), strict=True):
        assert shown_first != shown_second


@pytest.mark.parametrize(
    "text", ["a\u00a0b", "a\u202eb\x7f", "a  b\tc", 'say "hi" \\x09', "größe\nñ 日本", "\U000e0001"]
)
def test_print_create_shows_free_text_as_valid_json(console, text):
    print_create(console, _database("db"), _database_metadata({"p": text}))

    _, shown = _rows(console.export_text())[-1]
    assert json.loads(shown) == text


def test_print_create_keeps_printable_characters_next_to_a_line_break(console):
    print_create(console, _database("db"), _database_metadata({"p": "größe\n日本"}))

    assert '"größe\\n日本"' in console.export_text()


def _update_output(diff, name="x", width=80):
    console = Console(record=True, width=width)
    print_visual_diff(console, _table(name) if isinstance(diff, TableDiff) else _database(name), diff)
    return console.export_text()


def _property_diffs(to_set, to_remove=()):
    return [
        DatabaseDiff(has_changes=True, properties_to_set=to_set, properties_to_remove=list(to_remove)),
        TableDiff(has_changes=True, properties_to_set=to_set, properties_to_remove=list(to_remove)),
    ]


ID = NestedField(1, "id", LongType())


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("data", "data "),
        ("data", " data"),
        ("a\tb", "a\\x09b"),
        ("a\tb", "a\\tb"),
        ("a\u202eb", "a\\u202eb"),
        ("a b", "a\u00a0b"),
        ("a  b", "a \\u0020b"),
        ("a" * 60 + " " + "b" * 60, "a" * 60 + "  " + "b" * 60),  # the spaces are where the line wraps
        ("a" * 200 + "b", "a" * 200 + "c"),
        ("", None),
    ],
)
def test_print_update_shows_different_texts_differently(first, second):
    def outputs(text):
        commented = NestedField(1, "id", LongType(), doc=text)
        nested = NestedField(1, "s", StructType(NestedField(2, "f", LongType(), doc=text)))
        diffs = [
            calculate_table_diff(
                _table_metadata(NestedField(1, "id", LongType(), doc="old")), _table_metadata(commented)
            ),
            calculate_table_diff(_table_metadata(), _table_metadata(commented)),
            calculate_table_diff(_table_metadata(), _table_metadata(nested)),
        ]
        if first and second:  # a property has no None
            diffs += _property_diffs({"team": text}) + _property_diffs({text: "team"}) + _property_diffs({}, [text])
        return [_update_output(diff) for diff in diffs]

    for shown_first, shown_second in zip(outputs(first), outputs(second), strict=True):
        assert shown_first != shown_second


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (f"customer_name {LONG}", f"customer_name  {LONG}"),
        ("a b", "a\\u0020b"),
        ("part", "part "),
        (LONG * 3 + "a", LONG * 3 + "b"),
    ],
)
def test_print_update_shows_different_names_differently(first, second):
    def outputs(name):
        named = NestedField(1, name, LongType())
        required = NestedField(1, name, LongType(), required=True)
        spec = PartitionSpec(PartitionField(1, 1000, IdentityTransform(), "p"))
        spec_name = PartitionSpec(PartitionField(1, 1000, IdentityTransform(), name))
        order = SortOrder(SortField(1, IdentityTransform()))
        diffs = [
            calculate_table_diff(_table_metadata(), _table_metadata(named)),
            calculate_table_diff(_table_metadata(named), _table_metadata()),
            calculate_table_diff(_table_metadata(required), _table_metadata(named)),
            calculate_table_diff(_table_metadata(named), _table_metadata(named, spec=spec)),
            calculate_table_diff(_table_metadata(named, spec=spec), _table_metadata(named)),
            calculate_table_diff(_table_metadata(ID), _table_metadata(ID, spec=spec_name)),
            calculate_table_diff(_table_metadata(named), _table_metadata(named, order=order)),
            calculate_table_diff(_table_metadata(named, order=order), _table_metadata(named)),
        ]
        titles = [_update_output(diff, name) for diff in _property_diffs({"p": "v"})]
        return [_update_output(diff) for diff in diffs] + titles

    for shown_first, shown_second in zip(outputs(first), outputs(second), strict=True):
        assert shown_first != shown_second


def test_print_update_tells_a_wrapped_property_from_two_properties():
    a, b, x, y = "a" * 36, "b" * 36, "x" * 37, "y" * 37

    for one, two in zip(_property_diffs({a + b: x + y}), _property_diffs({a: x, b: y}), strict=True):
        assert _update_output(one).count("├") == 0
        assert _update_output(two).count("├") == 1


def test_print_update_shows_a_long_value_in_full_on_a_narrow_terminal():
    value = "".join(f"{i:03d}" for i in range(50))

    for diff in _property_diffs({"p": value}):
        rows = _rows(_update_output(diff, width=40))[1:]
        # _rows strips the space after SET, where the line wraps
        assert "".join(row[-1] for row in rows).removeprefix("SET").strip() == f'"{value}"'


def test_print_update_tells_a_removed_property_from_a_value():
    for removed, value in zip(_property_diffs({}, ["p"]), _property_diffs({"p": "REMOVED"}), strict=True):
        assert _update_output(removed) != _update_output(value)


def test_print_update_shows_the_nullability_and_comment_of_each_added_field(console):
    struct = StructType(NestedField(3, "os", StringType(), required=True, doc="OS name"))
    diff = TableDiff(
        has_changes=True,
        schema_diff=SchemaDiff(
            columns_to_add=[NestedField(2, "device", struct)],
            nested_columns_to_add=[(("event", "kind"), NestedField(5, "kind", StringType(), doc=""))],
        ),
    )

    print_visual_diff(console, _table("t"), diff)

    rows = _rows(console.export_text())
    assert ["device", "ADD", "struct<os: string>, Optional"] in rows
    assert ["device.os", "ADD", 'string, Required, Comment "OS name"'] in rows
    assert ["event.kind", "ADD", 'string, Optional, Comment ""'] in rows


def test_print_update_says_that_apply_stores_an_empty_string_for_a_removed_comment(console):
    def output(doc):
        current = _table_metadata(NestedField(1, "id", LongType(), doc="old"))
        diff = calculate_table_diff(current, _table_metadata(NestedField(1, "id", LongType(), doc=doc)))
        print_visual_diff(console, _table("t"), diff)
        return console.export_text()

    assert "Comment -> none (apply stores an empty string)" in output(None)
    assert 'Comment -> ""' in (empty := output(""))
    assert "apply stores" not in empty


def test_print_update_tells_a_column_with_a_dot_from_a_nested_field():
    """Checks an added, a dropped and an altered column."""

    def outputs(column, without, required):
        full = _table_metadata(column)
        return [
            _update_output(calculate_table_diff(_table_metadata(*without), full)),
            _update_output(calculate_table_diff(full, _table_metadata(*without))),
            _update_output(calculate_table_diff(_table_metadata(required), full)),
        ]

    def struct(*fields):
        return NestedField(1, "a", StructType(NestedField(3, "id", LongType()), *fields))

    nested = outputs(
        struct(NestedField(2, "b", LongType())), [struct()], struct(NestedField(2, "b", LongType(), required=True))
    )
    dotted = outputs(NestedField(1, "a.b", LongType()), [], NestedField(1, "a.b", LongType(), required=True))

    for shown_nested, shown_dotted in zip(nested, dotted, strict=True):
        assert "│ a.b " in shown_nested
        assert '│ "a.b" ' in shown_dotted


@pytest.mark.parametrize("data", [MARKUP, CONTROL])
def test_print_update_shows_specs_and_comments_literally(data):
    column = NestedField(1, f"col{data}", LongType(), doc="old")
    current = _table_metadata(
        column,
        spec=PartitionSpec(PartitionField(1, 1000, IdentityTransform(), f"part{data}")),
        order=SortOrder(SortField(1, IdentityTransform())),
    )
    desired = _table_metadata(NestedField(1, f"col{data}", LongType(), doc=f"doc{data}"))

    output = _update_output(calculate_table_diff(current, desired), width=250)

    assert "\x1b" not in output
    assert output.count(f"col{data}".replace("\x1b", "\\x1b")) == 3  # altered column, partition source, sort source
    assert f"part{data}".replace("\x1b", "\\x1b") in output
    assert f'Comment -> "doc{data}"'.replace("\x1b", "\\u001b") in output

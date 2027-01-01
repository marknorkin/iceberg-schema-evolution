"""The report and the plan file of whole runs, against real SQLite catalogs."""

import json
from pathlib import Path

import pyarrow as pa
import pytest
from pyiceberg.schema import Schema
from pyiceberg.table.sorting import SortField, SortOrder
from pyiceberg.transforms import IdentityTransform
from pyiceberg.types import NestedField, StringType

from iceberg_schema_evolution.plan import plan_file
from iceberg_schema_evolution.plan.report.markdown import markdown_text
from testsrc.iceberg_schema_evolution.plan.test_namespace_drop import ID, KEPT, OLD, SCHEMA_WITH_NAME, Tool

PROXY = "s3.proxy-uri"
PROXY_VALUE = "http://user:sentinel-proxy@proxy:3128"
HIDDEN = {PROXY: PROXY_VALUE, "demo.password": "sentinel-password"}
CUSTOMERS = f"{KEPT}.customers"


class ReportTool(Tool):
    def __init__(self, tmp_path, monkeypatch):
        super().__init__(tmp_path, monkeypatch)
        self.report = tmp_path / "report.md"

    def dry_run(self, *flags: str) -> tuple[str, str]:
        """The terminal output and the Markdown report. The plan file is written too."""
        code, text = self.run("dry-run", "--plan-out", str(self.plan), "--report-out", str(self.report), *flags)
        assert code == 0, text
        return text, self.report.read_text(encoding="utf-8")

    def declare_new_table(self, properties: dict[str, str]) -> None:
        """The local catalog holds the properties, as it does if an operator sets a default for new tables."""
        self.local.drop_table(CUSTOMERS)
        self.local.create_table(CUSTOMERS, SCHEMA_WITH_NAME, properties={"team": "data", **properties})
        if self.other.table_exists(CUSTOMERS):
            self.other.drop_table(CUSTOMERS)

    def set_target_properties(self, table: str, properties: dict[str, str]) -> None:
        self.other.load_table(table).transaction().set_properties(properties).commit_transaction()


@pytest.fixture
def tool(tmp_path, monkeypatch):
    tool = ReportTool(tmp_path, monkeypatch)
    yield tool
    for catalog in tool.catalogs:
        catalog.engine.dispose()


def assert_hidden(*outputs: str) -> None:
    for output in outputs:
        for part in ("sentinel", "demo.password", PROXY, markdown_text(PROXY), markdown_text("demo.password")):
            assert part not in output


# --- Hidden properties -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", list(HIDDEN))
def test_a_create_sets_a_hidden_property_and_shows_only_the_number(tool, capfd, name):
    tool.declare_new_table({name: HIDDEN[name]})

    text, report = tool.dry_run()
    entry = next(p for p in json.loads(tool.plan.read_text())["plans"] if p["action"] == "CREATE")
    code, applied = tool.apply_saved()

    assert_hidden(text, report, tool.plan.read_text(), applied, *capfd.readouterr())
    note = "apply sets 1 sensitive property that this report does not show."
    assert note in " ".join(text.split()) and markdown_text(note) in report
    assert entry["sensitive_properties"] == 1 and entry["desired"]["properties"]["team"] == "data"
    assert code == 0
    assert tool.other.load_table(CUSTOMERS).properties[name] == HIDDEN[name]


@pytest.mark.parametrize("after", [{PROXY: "http://user:sentinel-2@other"}, {"other.token": "sentinel-3"}])
def test_another_value_or_name_of_a_hidden_property_keeps_the_plan_valid(tool, after):
    tool.declare_new_table({PROXY: PROXY_VALUE})
    tool.dry_run()
    tool.declare_new_table(after)

    code, text = tool.apply_saved()

    assert code == 0, text
    assert after.items() <= tool.other.load_table(CUSTOMERS).properties.items()


@pytest.mark.parametrize(("before", "after"), [({}, {PROXY: PROXY_VALUE}), ({PROXY: PROXY_VALUE}, {})])
def test_a_hidden_property_added_or_removed_after_the_review_makes_a_create_stale(tool, before, after):
    tool.declare_new_table(before)
    tool.dry_run()
    tool.declare_new_table(after)
    rows = tool.rows()

    code, text = tool.apply_saved()

    assert code == 1 and "Saved plan is stale" in text
    assert_hidden(text)
    assert tool.rows() == rows


def test_an_update_keeps_the_hidden_properties_of_the_target(tool, capfd):
    tool.set_target_properties(CUSTOMERS, {**HIDDEN, "ordinary": "visible-value"})
    tool.other.update_namespace_properties(KEPT, updates={**HIDDEN, "old": "1"})

    text, report = tool.dry_run()
    # A change to a hidden property of the target is not a reason to refuse the reviewed plan.
    tool.set_target_properties(CUSTOMERS, {PROXY: "http://user:sentinel-new@proxy"})
    code, applied = tool.apply_saved()

    assert_hidden(text, report, tool.plan.read_text(), applied, *capfd.readouterr())
    assert text.count("2 sensitive properties preserved (not shown)") == 2
    assert report.count(markdown_text("2 sensitive properties preserved (not shown)")) == 2
    assert '"ordinary"' in text and "visible-value" in tool.plan.read_text()
    assert code == 0, applied
    assert tool.updated()
    properties = tool.other.load_table(CUSTOMERS).properties
    assert properties[PROXY].endswith("sentinel-new@proxy") and "ordinary" not in properties
    assert HIDDEN.items() <= tool.other.load_namespace_properties(KEPT).items()


def test_drops_count_the_hidden_properties(tool, capfd):
    tool.other.create_namespace(OLD, properties=HIDDEN)
    tool.add_table("t1", **HIDDEN)
    tool.other.create_table(f"{KEPT}.orphan", ID_SCHEMA, properties=HIDDEN)

    text, report = tool.dry_run("--allow-drops")
    code, applied = tool.apply_saved("--allow-drops")

    assert_hidden(text, report, tool.plan.read_text(), applied, *capfd.readouterr())
    assert text.count("2 sensitive properties omitted from this report") == 3
    assert code == 0, applied
    assert (OLD,) not in tool.other.list_namespaces()


ID_SCHEMA = Schema(ID)


def _set_missing_class(tool, name, namespace):
    path = tool.metadata_file(name, namespace)
    metadata = json.loads(path.read_text())
    metadata["properties"]["py-io-impl"] = "sentinel_module.SentinelClass"
    path.write_text(json.dumps(metadata))


@pytest.mark.parametrize("mode", ["dry-run", "apply"])
def test_a_class_that_cannot_be_loaded_is_not_named(tool, capfd, mode):
    _set_missing_class(tool, "customers", KEPT)

    code, text = tool.run(mode)

    assert code == 1
    assert f"Table {CUSTOMERS}: PyIceberg cannot load it (" in " ".join(text.split())
    for output in (text, *capfd.readouterr()):
        assert "sentinel" not in output.lower()


def test_a_class_that_cannot_be_loaded_is_not_named_for_a_drop(tool, capfd):
    tool.create_old_namespace("t1")
    _set_missing_class(tool, "t1", OLD)

    text, report = tool.dry_run()

    assert f"⚠️  {OLD}.t1: cannot be read as a table (UnreadableTableError: Table {OLD}.t1:" in text
    for output in (text, report, *capfd.readouterr()):
        assert "sentinel" not in output.lower()


# --- What a change after the review does -----------------------------------------------------------------------------


def _append(tool, table):
    tool.other.load_table(table).append(pa.table({"id": pa.array([1, 2], pa.int64())}))


def test_an_append_after_the_review_changes_the_report_but_not_the_plan(tool):
    tool.create_old_namespace("t1")
    _append(tool, f"{OLD}.t1")
    text, report = tool.dry_run("--allow-drops")
    plan = tool.plan.read_bytes()
    assert "t1  DROP TABLE  rows: 2, last snapshot: 20" in text and "rows\\: 2, last snapshot" in report
    assert b"total-records" not in plan and b"snapshot" not in plan

    _append(tool, f"{OLD}.t1")
    _append(tool, CUSTOMERS)
    text, _ = tool.dry_run("--allow-drops")
    assert "rows: 4, last snapshot" in text and tool.plan.read_bytes() == plan

    code, text = tool.apply_saved("--allow-drops")
    assert code == 0, text


def test_an_append_between_the_plan_and_the_first_write_does_not_stop_the_drop(tool):
    tool.create_old_namespace("t1")

    code, text = tool.run("apply", "--allow-drops", after_planning=lambda: _append(tool, f"{OLD}.t1"))

    assert code == 0, text
    assert (OLD,) not in tool.other.list_namespaces()


def test_the_report_and_the_plan_file_have_the_same_digest(tool):
    text, report = tool.dry_run()
    digest = json.loads(tool.plan.read_text())["digest"]
    assert f"Plan digest: {markdown_text(digest)}" in report
    assert digest in text


def test_a_second_run_with_unchanged_inputs_writes_the_same_files(tool, monkeypatch):
    monkeypatch.setenv("SCHEMAS_GIT_SHA", "4f2c9e1")
    first = tool.dry_run(), tool.plan.read_bytes()
    second = tool.dry_run(), tool.plan.read_bytes()
    assert first == second and "Schemas commit: 4f2c9e1" in first[0][1]


def test_another_valid_plan_and_a_changed_plan_are_refused(tool):
    tool.dry_run()
    document = json.loads(tool.plan.read_text())
    rows = tool.rows()

    body = {k: v for k, v in document.items() if k != "digest"} | {"plans": []}
    tool.plan.write_text(plan_file.render({**body, "digest": plan_file._digest(body)}))
    code, text = tool.apply_saved()
    assert code == 1 and "Saved plan is stale" in text

    tool.plan.write_text(plan_file.render({**document, "plans": []}))  # the digest still names the reviewed plan
    code, text = tool.apply_saved()
    assert code == 1 and "digest" in text
    assert tool.rows() == rows


def test_a_skipped_sort_order_is_shown_again_after_the_apply(tool):
    tool.local.drop_table(CUSTOMERS)
    order = SortOrder(SortField(1, IdentityTransform()))
    tool.local.create_table(CUSTOMERS, SCHEMA_WITH_NAME, sort_order=order)

    for _ in range(2):
        text, report = tool.dry_run()
        assert "Sort Order Difference Detected (apply leaves the target order unchanged)" in text
        assert markdown_text("(apply leaves the target order unchanged)") in report
        code, text = tool.run("apply")
        assert code == 0, text
    assert tool.updated()


# --- Rules that this report does not change --------------------------------------------------------------------------


def test_a_direct_apply_with_drops_still_works_without_a_review(tool):
    tool.create_old_namespace("t1")

    code, text = tool.run("apply", "--allow-drops")

    assert code == 0, text
    assert "DESTRUCTIVE CHANGES: 2 (2 permitted, 0 skipped, 0 violations)" in text
    assert (OLD,) not in tool.other.list_namespaces()


def test_without_the_flag_drops_are_skipped_and_a_removed_column_fails(tool):
    tool.create_old_namespace("t1")
    code, text = tool.run("apply")
    assert code == 0, text
    assert "DESTRUCTIVE CHANGES: 2 (0 permitted, 2 skipped, 0 violations)" in text
    assert tool.other.table_exists(f"{OLD}.t1")

    with tool.other.load_table(CUSTOMERS).update_schema() as change:
        change.add_column("legacy", StringType())
    code, text = tool.run("dry-run")
    assert code == 0 and "legacy  DROP COLUMN  string; violation: apply fails" in text
    code, text = tool.run("apply")
    assert code == 1
    assert "legacy" in tool.other.load_table(CUSTOMERS).schema().column_names


# --- Output files ----------------------------------------------------------------------------------------------------


def test_a_failed_run_keeps_the_earlier_files(tool):
    tool.create_old_namespace("t1")
    tool.dry_run("--allow-drops")
    files = tool.plan.read_bytes(), tool.report.read_bytes()
    tool.add_table_without_metadata_file("broken")

    code, text = tool.run("dry-run", "--allow-drops", "--plan-out", str(tool.plan), "--report-out", str(tool.report))

    assert code == 1
    assert "2 blocked" in text and "Report written" not in text and "Plan written" not in text
    assert files == (tool.plan.read_bytes(), tool.report.read_bytes())


def test_one_file_for_the_plan_and_the_report_is_refused_before_spark(tool):
    code, text = tool.run("dry-run", "--plan-out", str(tool.plan), "--report-out", str(tool.plan))
    assert code == 1 and "--report-out and --plan-out name the same file" in " ".join(text.split())
    assert "Materializing Local State" not in text and not Path(tool.plan).exists()


def test_the_report_can_be_written_without_a_plan(tool):
    code, _ = tool.run("dry-run", "--report-out", str(tool.report))
    assert code == 0 and tool.report.read_text().startswith("# Schema change report\n")


def test_a_column_name_with_markup_is_literal_in_both_outputs(tool):
    name = "<b>|`x`"
    tool.local.drop_table(CUSTOMERS)
    tool.local.create_table(CUSTOMERS, Schema(ID, NestedField(2, name, StringType())))
    text, report = tool.dry_run()
    assert name in text and markdown_text(name) in report and name not in report

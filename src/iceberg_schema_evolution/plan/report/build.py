"""
Builds the report from the plans. It only reads them: no catalog call, and no change to a plan. It decides nothing about
what apply does either; it describes the rules in main._execute_plans and table_apply.
"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from iceberg_schema_evolution.models import IcebergMetadata, IcebergSupportedObjectType, hidden_property_count
from iceberg_schema_evolution.plan.diff.partition_changes import calculate_partition_changes
from iceberg_schema_evolution.plan.diff.table_diff import TableDiff, describe_type
from iceberg_schema_evolution.plan.models import EvolutionPlan, PlanAction
from iceberg_schema_evolution.plan.report.details import (
    CurrentColumns,
    nullability,
    object_details,
    quoted,
    sensitive_properties,
    shown_name,
)
from iceberg_schema_evolution.plan.report.model import Group, Report, Row

_DATA_FILES_STAY = "The data files stay in storage."
_HIDDEN_VIEWS = (
    "The tool cannot see every view in a JDBC catalog. If a namespace holds a hidden view, the namespace stays listed "
    "and loses its properties."
)


class DropState(Enum):
    """What the current rules do with a drop. PERMITTED does not say that a person approved it."""

    PERMITTED = "permitted"
    SKIPPED = "skipped"
    VIOLATION = "violation"  # a column that would need --allow-drops: apply fails
    BLOCKED = "blocked"  # --allow-drops is set, but the tool cannot drop the namespace safely: apply fails


@dataclass(frozen=True)
class _Change:
    """A change of a namespace (table is None) or a table. item: the column, the partition field or the property."""

    db: str
    table: str | None
    action: str
    detail: str = ""
    item: str = ""
    state: DropState | None = None  # drops only
    problems: tuple[str, ...] = ()


@dataclass
class _Node:
    own: _Change | None = None
    items: list[_Change] = field(default_factory=list)
    tables: dict[str, "_Node"] = field(default_factory=dict)


def build_report(
    plans: list[EvolutionPlan], target: dict[str, Any], schemas_commit: str | None, digest: str, options: dict[str, Any]
) -> Report:
    """target, digest and options: as in the plan file, so that the reviewer can match the report with the plan."""
    allow_drops = options["allow_drops"]
    drops = [change for plan in plans for change in _drops(plan, allow_drops)]
    updates = [p for p in plans if p.action == PlanAction.UPDATE]
    breaking = [c for p in updates if p.table_diff for c in _breaking_changes(p, options["allow_format_upgrade"])]
    removals = [c for p in updates for c in _removed_properties(p)]

    return Report(
        headline=_headline(drops),
        header=(
            ("Catalog", f"{shown_name((target['catalog_name'] or '',))} ({target['catalog_type']})"),
            ("Target", target["uri"] or "not provided"),
            ("Warehouse", target["warehouse"] or "not provided"),
            ("Schemas commit", schemas_commit or "not provided"),
            ("Plan digest", digest),
        ),
        groups=tuple(
            Group(title, tuple(_rows(changes)), notes)
            for title, changes, notes in (
                (_drops_title(allow_drops), drops, _drop_notes(drops)),
                ("CAN BREAK READERS OR WRITERS", breaking, ()),
                ("REMOVES SETTINGS", removals, ()),
            )
            if changes
        ),
        other_changes=_other_changes(plans),
        details=tuple(block for plan in plans for block in object_details(plan)),
    )


def _headline(drops: list[_Change]) -> str:
    counts = Counter(change.state for change in drops)
    if not drops:
        return "DESTRUCTIVE CHANGES: 0"
    violations = counts[DropState.VIOLATION]
    parts = [
        f"{counts[DropState.PERMITTED]} permitted",
        f"{counts[DropState.SKIPPED]} skipped",
        f"{violations} violation{'' if violations == 1 else 's'}",
    ]
    if blocked := counts[DropState.BLOCKED]:
        parts.append(f"{blocked} blocked")
    return f"DESTRUCTIVE CHANGES: {len(drops)} ({', '.join(parts)})"


def _drops_title(allow_drops: bool) -> str:
    if allow_drops:
        return "DROPS NAMESPACES, TABLES AND COLUMNS"
    return "NOT APPLIED: DROPS OF NAMESPACES, TABLES AND COLUMNS (--allow-drops is not set)"


def _drop_notes(drops: list[_Change]) -> tuple[str, ...]:
    drops_a_namespace = any(c.table is None for c in drops)
    return (_DATA_FILES_STAY, _HIDDEN_VIEWS) if drops_a_namespace else (_DATA_FILES_STAY,)


def _drops(plan: EvolutionPlan, allow_drops: bool) -> Iterable[_Change]:
    db, table = plan.identifier.db, plan.identifier.table
    if plan.action == PlanAction.UPDATE and plan.table_diff:
        columns = CurrentColumns(plan.table_diff.current_schema)
        state = DropState.PERMITTED if allow_drops else DropState.VIOLATION
        for dotted in plan.table_diff.schema_diff.columns_to_drop:
            current = columns.field(dotted)
            type_text = describe_type(current.field_type) if current else ""
            yield _drop(db, table, "DROP COLUMN", type_text, state, item=columns.shown_name(dotted))
    elif plan.action == PlanAction.DROP:
        if not allow_drops:
            state = DropState.SKIPPED
        else:
            state = DropState.BLOCKED if plan.errors else DropState.PERMITTED
        if plan.identifier.type == IcebergSupportedObjectType.TABLE:
            yield _drop(db, table, "DROP TABLE", _table_facts(plan.current_metadata), state)
            return
        facts = _hidden(plan.current_metadata)
        if not plan.errors:
            facts = [_visible_children(plan), *facts]
        yield _drop(db, None, "DROP NAMESPACE", "; ".join(facts), state, problems=tuple(plan.errors))
        for child in plan.namespace_tables:
            yield _drop(db, child.identifier[-1], "DROP TABLE", _table_facts(child.metadata), state)


def _drop(db, table, action, detail, state: DropState, item="", problems=()) -> _Change:
    outcome = {
        DropState.PERMITTED: "",
        DropState.SKIPPED: "skipped",
        DropState.VIOLATION: "violation: apply fails",
        DropState.BLOCKED: "blocked: apply fails",
    }[state]
    detail = "; ".join(part for part in (detail, outcome) if part)
    return _Change(db, table, action, detail, item, state, problems)


def _visible_children(plan: EvolutionPlan) -> str:
    return "no views are visible" if plan.namespace_tables else "no tables and no views are visible"


def _table_facts(metadata: IcebergMetadata | None) -> str:
    rows = metadata.snapshot.rows if metadata else None
    date = metadata.snapshot.date if metadata else None
    facts = [f"rows: {'unknown' if rows is None else f'{rows:,}'}, last snapshot: {date or 'unknown'}"]
    return "; ".join(facts + _hidden(metadata))


def _hidden(metadata: IcebergMetadata | None) -> list[str]:
    hidden = hidden_property_count(metadata.properties) if metadata else 0
    return [f"{sensitive_properties(hidden)} omitted from this report"] if hidden else []


def _breaking_changes(plan: EvolutionPlan, allow_format_upgrade: bool) -> Iterable[_Change]:
    db, table, diff = plan.identifier.db, plan.identifier.table, plan.table_diff
    if diff.format_version_changed and not diff.is_format_downgrade:
        detail = f"v{diff.current_format_version} -> v{diff.desired_format_version}; irreversible"
        if not allow_format_upgrade:
            detail += "; apply fails without --allow-format-upgrade"
        yield _Change(db, table, "UPGRADE FORMAT", detail, item="format version")

    columns = CurrentColumns(diff.current_schema)
    for alter in diff.schema_diff.columns_to_alter:
        current, name = columns.field(alter["column"]), columns.shown_name(alter["column"])
        if "desired" in alter:
            old = describe_type(current.field_type) if current else "unknown"
            yield _Change(db, table, "CHANGE TYPE", f"{old} -> {describe_type(alter['desired'])}", item=name)
        if "required" in alter:
            detail = f"{nullability(not alter['required'])} -> {nullability(alter['required'])}"
            yield _Change(db, table, "CHANGE NULLABILITY", detail, item=name)

    if changes := _partition_changes(diff):
        for old, new in changes.renames.items():
            yield _Change(db, table, "RENAME PARTITION FIELD", f"-> {shown_name((new,))}", item=shown_name((old,)))
        for name in changes.to_remove:
            yield _Change(db, table, "REMOVE PARTITION FIELD", item=shown_name((name,)))


def _partition_changes(diff: TableDiff):
    if not diff.partition_spec_changed:
        return None
    return calculate_partition_changes(
        diff.current_schema, diff.current_partition_spec, diff.desired_schema, diff.desired_partition_spec
    )


def _removed_properties(plan: EvolutionPlan) -> Iterable[_Change]:
    diff = plan.table_diff or plan.database_diff
    for key in diff.properties_to_remove if diff else ():
        yield _Change(plan.identifier.db, plan.identifier.table, "REMOVE PROPERTY", item=quoted(key))


def _rows(changes: list[_Change]) -> Iterable[Row]:
    namespaces: dict[str, _Node] = {}
    for change in changes:
        node = namespaces.setdefault(change.db, _Node())
        if change.table is not None:
            node = node.tables.setdefault(change.table, _Node())
        if change.item:
            node.items.append(change)
        else:
            node.own = change
    for db, namespace in sorted(namespaces.items()):
        yield from _node_rows(0, db, namespace, "namespace")
        for table, node in sorted(namespace.tables.items()):
            yield from _node_rows(1, table, node, "table")


def _node_rows(depth: int, name: str, node: _Node, kind: str) -> Iterable[Row]:
    own = node.own
    yield Row(depth, shown_name((name,)), own.action if own else "", own.detail if own else kind)
    for problem in own.problems if own else ():
        blocked = own.state is DropState.BLOCKED
        yield Row(depth + 1, f"✗ {problem} (apply fails)" if blocked else f"⚠️  {problem}")
    for item in node.items:
        yield Row(depth + 1, item.item, item.action, item.detail)


def _other_changes(plans: list[EvolutionPlan]) -> str:
    counts: Counter[str] = Counter()
    for plan in plans:
        is_table = plan.identifier.type == IcebergSupportedObjectType.TABLE
        if plan.action == PlanAction.CREATE:
            counts["tables created" if is_table else "namespaces created"] += 1
        if plan.action != PlanAction.UPDATE:
            continue
        diff = plan.table_diff or plan.database_diff
        counts["properties set"] += len(diff.properties_to_set)
        if plan.table_diff:
            schema = diff.schema_diff
            counts["columns added"] += len(schema.columns_to_add) + len(schema.nested_columns_to_add)
            counts["column comments changed"] += sum("doc" in alter for alter in schema.columns_to_alter)
            counts["partition fields added"] += len(changes.to_add) if (changes := _partition_changes(diff)) else 0
            counts["sort order differences (not applied)"] += diff.sort_order_changed
    return ", ".join(f"{what}: {count}" for what, count in counts.items() if count) or "none"

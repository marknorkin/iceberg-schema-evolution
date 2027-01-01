import logging
from typing import Any

from pyiceberg.table import Table, Transaction
from pyiceberg.transforms import Transform

from iceberg_schema_evolution.plan.diff.partition_changes import calculate_partition_changes
from iceberg_schema_evolution.plan.diff.table_diff import TableDiff

logger = logging.getLogger(__name__)


def apply_diff_to_table(table: Table, diff: TableDiff, allow_drops: bool, allow_format_upgrade: bool = False) -> None:
    """
    Applies the calculated diff to the PyIceberg table inside a single ACID transaction:
    one new metadata file, committed with a compare-and-swap of the catalog pointer, so either every change
    (format upgrade included) becomes visible or none does.
    """
    if not diff.has_changes:
        logger.info(f"No changes detected for table {table.name()} to apply.")
        return

    _check_schema_changes_supported(table, diff)
    _check_format_version_change_allowed(table, diff, allow_format_upgrade)

    logger.info(f"Starting transaction for table {table.name()}...")

    with table.transaction() as txn:
        # 0. Format upgrade FIRST: the changes below are then validated and written under the new version's rules
        if diff.format_version_changed:
            current, desired = diff.current_format_version, diff.desired_format_version
            logger.info(f"  - Upgrading format version v{current} -> v{desired}...")
            txn.upgrade_table_version(diff.desired_format_version)

        # 1. Apply Schema Changes
        if diff.schema_diff.has_changes():
            logger.info("  - Applying schema changes...")
            columns_to_drop = diff.schema_diff.columns_to_drop

            if columns_to_drop and not allow_drops:
                # The user didn't explicitly say "allow_drops", but the plan requires destruction.
                raise RuntimeError(
                    f"SAFETY CHECK FAILED: The plan requires dropping columns {columns_to_drop} "
                    f"from table '{table.name()}'. This causes permanent data loss.\n"
                    f"To execute this, run with --allow-drops"
                )
            _apply_schema_changes(diff, txn)

        # 2. Apply Property Changes
        if diff.properties_to_set:
            logger.info(f"  - Setting {len(diff.properties_to_set)} properties...")
            txn.set_properties(diff.properties_to_set)

        if diff.properties_to_remove:
            logger.info(f"  - Removing {len(diff.properties_to_remove)} properties...")
            txn.remove_properties(*diff.properties_to_remove)

        # 3. Apply Partition Spec Changes
        if diff.partition_spec_changed:
            logger.info("  - Updating partition spec...")
            _apply_partition_changes(diff, txn)

        # 4. Apply Sort Order Changes
        if diff.sort_order_changed:
            logger.warning(
                f"! SKIPPING Sort Order update for {table.name()}: apply leaves the target order unchanged. "
                "PyIceberg Transaction API does not yet support 'replace_sort_order'."
            )

    logger.info(f"Transaction committed successfully for {table.name()}.")


def _check_schema_changes_supported(table: Table, diff: TableDiff) -> None:
    # Planning already fails on these (plan._check_schema_changes_supported); kept for diffs built elsewhere.
    unsupported = diff.schema_diff.unsupported_changes
    if unsupported:
        details = "\n".join(f"  - {change}" for change in unsupported)
        raise RuntimeError(
            f"Table '{table.name()}' has schema changes Iceberg cannot make in place:\n{details}\n"
            "Keep the target's type for these columns, or add a new column with the new type instead."
        )


def _check_format_version_change_allowed(table: Table, diff: TableDiff, allow_format_upgrade: bool) -> None:
    if not diff.format_version_changed:
        return
    current, desired = diff.current_format_version, diff.desired_format_version
    if diff.is_format_downgrade:
        raise RuntimeError(
            f"Table '{table.name()}' is format v{current}; the schema files declare v{desired}. Iceberg tables "
            f"cannot be downgraded: declare 'format-version'='{current}' (or remove it) to match the target."
        )
    if not allow_format_upgrade:
        raise RuntimeError(
            f"SAFETY CHECK FAILED: The plan upgrades table '{table.name()}' from format v{current} to v{desired}. "
            f"The upgrade cannot be undone, and engines that only read v{current} can no longer read the table.\n"
            f"To execute this, run with --allow-format-upgrade"
        )


def _apply_schema_changes(diff: TableDiff, txn: Transaction) -> None:
    with txn.update_schema() as schema_txn:
        # A. Add Missing Columns
        for col in diff.schema_diff.columns_to_add:
            schema_txn.add_column(path=col.name, field_type=col.field_type, doc=col.doc, required=col.required)
        for path, col in diff.schema_diff.nested_columns_to_add:
            schema_txn.add_column(path=path, field_type=col.field_type, doc=col.doc, required=col.required)

        # B. Remove Extra Columns
        for col_name in diff.schema_diff.columns_to_drop:
            schema_txn.delete_column(col_name)

        # C. Update Existing Columns
        for mismatch in diff.schema_diff.columns_to_alter:
            col_name = mismatch["column"]
            if "desired" in mismatch:
                schema_txn.update_column(col_name, field_type=mismatch["desired"])
            if "doc" in mismatch:
                # PyIceberg reads doc=None as "not given" and keeps the old comment. An empty one removes it.
                schema_txn.update_column(col_name, doc=mismatch["doc"] or "")
            if "required" in mismatch:
                schema_txn.update_column(col_name, required=mismatch["required"])


def _apply_partition_changes(diff: TableDiff, txn: Transaction) -> None:
    """
    Applies calculate_partition_changes. The spec and schema are read from the transaction, so a column added earlier
    in it can be partitioned by.

    Removing everything and re-adding it fails on format v1, where a removed field stays in the spec as a 'void'
    transform under its old name, and on any version when an added field reuses a removed or renamed field's name.
    Such a plan is applied as two spec updates in the same transaction (one commit): removals and renames, then the
    additions. PyIceberg then renames a v1 void field out of the way ('<name>_<field id>') when its name is added again.
    """
    if not diff.desired_partition_spec or not diff.desired_schema:
        logger.info("  ! Warning: Partition changed but missing desired spec/schema info. Skipping.")
        return

    metadata = txn.table_metadata
    changes = calculate_partition_changes(
        metadata.schema(), metadata.spec(), diff.desired_schema, diff.desired_partition_spec
    )
    to_remove, renames, to_add = changes.to_remove, changes.renames, changes.to_add

    logger.info(
        f"  - Partition fields: keeping {changes.kept}, renaming {renames}, removing {to_remove}, "
        f"adding {[name for _, _, name in to_add]}"
    )
    if {name for _, _, name in to_add} & (set(to_remove) | set(renames)):
        _update_spec(txn, to_remove, renames, [])
        to_remove, renames = [], {}
    _update_spec(txn, to_remove, renames, to_add)


def _update_spec(
    txn: Transaction,
    to_remove: list[str],
    renames: dict[str, str],
    to_add: list[tuple[str, Transform[Any, Any], str]],
) -> None:
    with txn.update_spec() as spec_txn:
        for old_name, new_name in renames.items():
            spec_txn.rename_field(old_name, new_name)
        for name in to_remove:
            spec_txn.remove_field(name)
        for column_name, transform, name in to_add:
            spec_txn.add_field(source_column_name=column_name, transform=transform, partition_field_name=name)

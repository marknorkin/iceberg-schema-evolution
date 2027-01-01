from dataclasses import replace

from pyiceberg.catalog import Catalog
from pyiceberg.exceptions import NoSuchTableError

from iceberg_schema_evolution.catalogs.common_catalog_functions import (
    extract_full_metadata,
    list_table_identifiers,
    load_table,
    table_metadata,
)
from iceberg_schema_evolution.catalogs.local.file_loader.file_loader_models import (
    LoadedDatabase,
    LoadedDDLs,
    LoadedTable,
)
from iceberg_schema_evolution.models import (
    ENGINE_DEFAULT_TABLE_PROPERTIES,
    FORMAT_VERSION_PROPERTY,
    MAX_TARGET_FORMAT_VERSION,
    NAMESPACE_EXISTS_PROPERTY,
    IcebergIdentifier,
    IcebergMetadata,
    IcebergSupportedObjectType,
    has_outer_whitespace,
    is_reserved_namespace,
    qualified_name,
)
from iceberg_schema_evolution.plan.diff.db_diff import DatabaseDiff, calculate_database_diff
from iceberg_schema_evolution.plan.diff.table_diff import TableDiff, calculate_table_diff
from iceberg_schema_evolution.plan.models import EvolutionPlan, PlanAction
from iceberg_schema_evolution.plan.namespace_drop import read_namespace_tables


def build_evolution_plans(
    loaded_ddls: LoadedDDLs,
    local_catalog: Catalog,
    target_catalog: Catalog,
    max_format_version: int | None = None,
    allow_drops: bool = False,
) -> list[EvolutionPlan]:
    """
    Orchestrates the comparison process.
    Strategy: "Make Target look like Local".
    max_format_version: the highest table format version the target's readers support (--max-format-version).
    allow_drops: whether apply executes the planned drops (--allow-drops). The drops are planned in both cases.
    """
    plans: list[EvolutionPlan] = []

    # 1. Snapshot Remote State (Databases)
    # We fetch this once to handle both "Create DB" and "Drop DB" logic efficiently
    existing_remote_dbs = _get_existing_remote_namespaces(target_catalog)
    local_db_names = set(loaded_ddls.databases.keys())

    # --- PHASE A: SYNC LOCAL -> REMOTE (Create, Update, No-Op) ---
    for db_name, loaded_db in loaded_ddls.databases.items():
        # A1. Table Plans (Create/Update/No_Op/Drop)
        table_plans = _sync_tables_in_database(
            loaded_db,
            local_catalog,
            target_catalog,
            db_exists_in_target=(db_name in existing_remote_dbs),
            max_format_version=max_format_version,
        )

        # A2. Database Plan: it depends on the table drops, but it is executed before them
        drops_tables = allow_drops and any(p.action == PlanAction.DROP for p in table_plans)
        plans.append(_create_database_plan(loaded_db, local_catalog, target_catalog, existing_remote_dbs, drops_tables))
        plans.extend(table_plans)

    # --- PHASE B: SYNC REMOTE -> LOCAL (Drop Stale Databases) ---
    for remote_db in sorted(existing_remote_dbs):
        # Ignore system databases and the ones reserved for the tool, before their metadata is loaded
        if remote_db == "information_schema" or is_reserved_namespace(remote_db):
            continue

        if remote_db not in local_db_names:
            # The DB exists in Target but not in Local YAML -> add to plan for Dropping
            ident = IcebergIdentifier(catalog=None, db=remote_db, table=None, type=IcebergSupportedObjectType.NAMESPACE)
            if not remote_db or has_outer_whitespace(remote_db):
                # No lookup by this name, not even for its metadata: PyIceberg would fail, or read another namespace.
                problem = (
                    "the name starts or ends with whitespace, and PyIceberg would act on another namespace"
                    if remote_db
                    else "the first part of the name is empty, and PyIceberg cannot look it up"
                )
                error = f"{qualified_name((remote_db,))}: {problem}"
                plans.append(EvolutionPlan(identifier=ident, action=PlanAction.DROP, errors=[error]))
                continue

            current_meta = extract_full_metadata(target_catalog, ident)
            tables, errors = read_namespace_tables(target_catalog, remote_db)

            plans.append(
                EvolutionPlan(
                    identifier=ident,
                    action=PlanAction.DROP,
                    current_metadata=current_meta,
                    desired_metadata=None,  # No desired state for a drop
                    namespace_tables=tables,
                    errors=errors,
                )
            )

    return plans


def _sync_tables_in_database(
    loaded_db: LoadedDatabase,
    local: Catalog,
    target: Catalog,
    db_exists_in_target: bool,
    max_format_version: int | None = None,
) -> list[EvolutionPlan]:
    """
    Handles Create, Update, and Drop for tables within a specific database.
    """
    plans = []

    # 1. Iterate Local Tables (Create / Update)
    local_table_names = set()
    for loaded_table in loaded_db.tables:
        t_name = loaded_table.identifier.table
        local_table_names.add(t_name)

        # This will create Plans for Create/Update/No_Op
        plans.append(_create_table_plan(loaded_table, local, target, max_format_version))

    # 2. Identify Target Tables
    if db_exists_in_target:
        remote_table_names = {name for _, name in list_table_identifiers(target, loaded_db.identifier.db)}
    else:
        remote_table_names = set()

    # 3. Iterate Remote Tables (Drop)
    # If a table is in Remote but NOT in Local - consider it for dropping
    for remote_t in remote_table_names:
        if remote_t not in local_table_names:
            ident = IcebergIdentifier(
                catalog=None, db=loaded_db.identifier.db, table=remote_t, type=IcebergSupportedObjectType.TABLE
            )

            # Fetch metadata one last time so the plan records what is being deleted
            # If this fetch fails, we also want to crash (Fail Fast).
            current_meta = extract_full_metadata(target, ident)

            plans.append(
                EvolutionPlan(
                    identifier=ident, action=PlanAction.DROP, current_metadata=current_meta, desired_metadata=None
                )
            )

    return plans


def _get_existing_remote_namespaces(target_catalog: Catalog) -> set[str]:
    remote_ns_tuples = target_catalog.list_namespaces()
    return {ns[0] for ns in remote_ns_tuples if ns}


def _create_database_plan(
    loaded_db: LoadedDatabase,
    local_catalog: Catalog,
    target_catalog: Catalog,
    existing_remote_dbs: set[str],
    drops_tables: bool,
) -> EvolutionPlan:
    db_ident = loaded_db.identifier
    desired_meta = extract_full_metadata(local_catalog, db_ident)

    if loaded_db.identifier.db not in existing_remote_dbs:
        return EvolutionPlan(identifier=db_ident, action=PlanAction.CREATE, desired_metadata=desired_meta)

    current_meta = extract_full_metadata(target_catalog, db_ident)
    diff = calculate_database_diff(current_meta, desired_meta)
    if diff.properties_to_remove or drops_tables:
        _keep_namespace_listed(target_catalog, db_ident.db, diff)

    return EvolutionPlan(
        identifier=db_ident,
        action=PlanAction.UPDATE if diff.has_changes else PlanAction.NO_OP,
        current_metadata=current_meta,
        desired_metadata=desired_meta,
        database_diff=diff,
    )


def _keep_namespace_listed(target_catalog: Catalog, db_name: str, diff: DatabaseDiff) -> None:
    """
    Adds the `exists` property to the diff, unless the target already stores it.
    A JDBC catalog lists a namespace only while it has a property or a table. The property is added even if others
    remain, because a concurrent run can remove those.
    """
    # Not the extracted metadata: that leaves out the catalog-managed properties, and `exists` is one of them.
    if NAMESPACE_EXISTS_PROPERTY not in target_catalog.load_namespace_properties((db_name,)):
        diff.properties_to_set[NAMESPACE_EXISTS_PROPERTY] = "true"
        diff.has_changes = True


def _create_table_plan(
    loaded_table: LoadedTable, local_catalog: Catalog, target_catalog: Catalog, max_format_version: int | None = None
) -> EvolutionPlan:
    table_ident = loaded_table.identifier
    desired_meta = extract_full_metadata(local_catalog, table_ident)
    _check_target_can_write_format_version(table_ident, desired_meta.format_version)

    try:
        target_table = load_table(target_catalog, table_ident.path)
        current_meta = table_metadata(target_table)
        declared = _as_declared(desired_meta, loaded_table.declared_properties)
        # An existing table only changes version when its file declares one.
        _check_readers_support_format_version(table_ident, declared.format_version, max_format_version)
        diff = calculate_table_diff(current_meta, declared)
        _check_schema_changes_supported(table_ident, diff)

        return EvolutionPlan(
            identifier=table_ident,
            action=PlanAction.UPDATE if diff.has_changes else PlanAction.NO_OP,
            current_metadata=current_meta,
            desired_metadata=desired_meta,
            table_diff=diff,
            target_table=target_table,
        )

    except NoSuchTableError:
        # A new table is created with whatever version the local run produced (declared or the engine default).
        _check_readers_support_format_version(table_ident, desired_meta.format_version, max_format_version)
        return EvolutionPlan(identifier=table_ident, action=PlanAction.CREATE, desired_metadata=desired_meta)


def _check_schema_changes_supported(table_ident: IcebergIdentifier, diff: TableDiff) -> None:
    """Fails the plan (dry-run and apply alike, before any table is touched) on a change Iceberg cannot make."""
    unsupported = diff.schema_diff.unsupported_changes
    if unsupported:
        raise ValueError(
            f"Table {table_ident.fully_qualified_name}: schema changes Iceberg cannot make in place: "
            f"{'; '.join(unsupported)}. Keep the target's type for these columns, or add a new column with the new "
            "type instead."
        )


def _check_target_can_write_format_version(table_ident: IcebergIdentifier, format_version: int | None) -> None:
    if format_version is not None and format_version > MAX_TARGET_FORMAT_VERSION:
        raise ValueError(
            f"Table {table_ident.fully_qualified_name}: format version {format_version} cannot be written to the "
            f"target (PyIceberg supports up to v{MAX_TARGET_FORMAT_VERSION})."
        )


def _check_readers_support_format_version(
    table_ident: IcebergIdentifier, format_version: int | None, max_format_version: int | None
) -> None:
    if max_format_version is not None and format_version is not None and format_version > max_format_version:
        raise ValueError(
            f"Table {table_ident.fully_qualified_name}: format version {format_version} is above "
            f"--max-format-version {max_format_version}. Declare 'format-version'='{max_format_version}' "
            "in its schema file, or raise the limit once every engine reading the target supports it."
        )


def _as_declared(desired: IcebergMetadata, declared_properties: dict[str, str]) -> IcebergMetadata:
    """
    The view of the desired state that is diffed against an existing table: what the developer declared.
    Engine defaults the local Spark run added, and the format version, count only when the schema file sets them,
    so adopting a table created elsewhere does not change how it is written or which readers can open it.
    """
    declared_version = declared_properties.get(FORMAT_VERSION_PROPERTY)
    return replace(
        desired,
        properties={
            k: v
            for k, v in desired.properties.items()
            if k not in ENGINE_DEFAULT_TABLE_PROPERTIES or k in declared_properties
        },
        format_version=int(declared_version) if declared_version is not None else None,
    )

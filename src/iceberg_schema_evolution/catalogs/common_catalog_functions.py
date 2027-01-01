from datetime import UTC, datetime

from pyiceberg.catalog import Catalog
from pyiceberg.table import Table

from iceberg_schema_evolution.models import (
    CATALOG_MANAGED_NAMESPACE_PROPERTIES,
    CATALOG_MANAGED_TABLE_PROPERTIES,
    IcebergIdentifier,
    IcebergMetadata,
    IcebergSupportedObjectType,
    SnapshotSummary,
    qualified_name,
)
from iceberg_schema_evolution.sensitive import remember_hidden_values


class UnexpectedListingError(Exception):
    """The catalog lists a table outside the requested namespace. It is raised before the first change."""


class UnreadableTableError(ValueError):
    """PyIceberg cannot build the table from its metadata."""


def load_table(catalog: Catalog, path: tuple[str, ...]) -> Table:
    """
    Use it for every load of a table. PyIceberg fails here with the text of a hidden property, such as a class that it
    cannot import, before the tool has read the properties. Such an error keeps only its type. Other errors, such as a
    missing table or a storage error, stay as they are.
    """
    try:
        table = catalog.load_table(path)
    except (ValueError, TypeError, ImportError, AttributeError) as e:
        raise UnreadableTableError(
            f"Table {qualified_name(path)}: PyIceberg cannot load it ({type(e).__name__}). The metadata of the table "
            "can be invalid, or a property of the table or the catalog (such as py-io-impl) can name a Python class "
            "that cannot be loaded."
        ) from None
    remember_hidden_values(table.properties)
    return table


def list_table_identifiers(catalog: Catalog, namespace: str) -> list[tuple[str, str]]:
    """Lists the tables of a namespace. Each name must have two parts, and the first one must be the namespace."""
    identifiers = catalog.list_tables((namespace,))
    for identifier in identifiers:
        if len(identifier) != 2 or identifier[0] != namespace:
            raise UnexpectedListingError(
                f"Namespace {qualified_name((namespace,))}: the catalog lists {qualified_name(identifier)}, which is "
                "not the name of a table in this namespace. Nothing was applied."
            )
    return identifiers


def extract_full_metadata(catalog: Catalog, identifier: IcebergIdentifier) -> IcebergMetadata:
    match identifier.type:
        case IcebergSupportedObjectType.NAMESPACE:
            properties = catalog.load_namespace_properties(identifier.path)
            remember_hidden_values(properties)
            return IcebergMetadata(
                resource_type=IcebergSupportedObjectType.NAMESPACE,
                schema=None,
                properties={k: v for k, v in properties.items() if k not in CATALOG_MANAGED_NAMESPACE_PROPERTIES},
            )
        case IcebergSupportedObjectType.TABLE:
            return table_metadata(load_table(catalog, identifier.path))

        case _:
            raise ValueError(f"Unknown type: {identifier.type}")


def table_metadata(table: Table) -> IcebergMetadata:
    # Only user-managed properties: catalog-managed ones (e.g. the run-specific local staging
    # location) must neither be diffed nor copied to the target on create.
    props = {k: v for k, v in table.properties.items() if k not in CATALOG_MANAGED_TABLE_PROPERTIES}

    return IcebergMetadata(
        resource_type=IcebergSupportedObjectType.TABLE,
        schema=table.schema(),
        partition_spec=table.spec(),
        sort_order=table.sort_order(),  # Captures 'WRITE ORDERED BY'
        properties=props,  # Captures 'TBLPROPERTIES'
        format_version=table.metadata.format_version,
        snapshot=_snapshot_summary(table),
    )


def _snapshot_summary(table: Table) -> SnapshotSummary:
    snapshot = table.current_snapshot()
    if snapshot is None:
        return SnapshotSummary()
    try:
        rows = int(snapshot.summary["total-records"]) if snapshot.summary else None
    except (KeyError, TypeError, ValueError):
        rows = None
    try:
        date = datetime.fromtimestamp(snapshot.timestamp_ms / 1000, UTC).date().isoformat()
    except (OverflowError, OSError, ValueError):
        date = None
    return SnapshotSummary(rows=rows, date=date)

from pyiceberg.catalog import Catalog
from pyiceberg.table import Table

from iceberg_schema_evolution.models import (
    CATALOG_MANAGED_NAMESPACE_PROPERTIES,
    CATALOG_MANAGED_TABLE_PROPERTIES,
    IcebergIdentifier,
    IcebergMetadata,
    IcebergSupportedObjectType,
    qualified_name,
)


class UnexpectedListingError(Exception):
    """The catalog lists a table outside the requested namespace. It is raised before the first change."""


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
            return IcebergMetadata(
                resource_type=IcebergSupportedObjectType.NAMESPACE,
                schema=None,
                properties={
                    k: v
                    for k, v in catalog.load_namespace_properties(identifier.path).items()
                    if k not in CATALOG_MANAGED_NAMESPACE_PROPERTIES
                },
            )
        case IcebergSupportedObjectType.TABLE:
            return table_metadata(catalog.load_table(identifier.path))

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
    )

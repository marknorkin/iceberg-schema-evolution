import logging

from pyiceberg.catalog import Catalog

from iceberg_schema_evolution.plan.diff.db_diff import DatabaseDiff

logger = logging.getLogger(__name__)


def apply_diff_to_database(catalog: Catalog, db_name: str, diff: DatabaseDiff) -> None:
    """
    Applies changes atomically using the Catalog API.
    """
    if not diff.has_changes:
        logger.info(f"No changes detected for database {db_name} to apply.")
        return

    # This single call applies ALL updates (including location/comment) and removals,
    # update_namespace_properties is an atomic operation
    catalog.update_namespace_properties(
        (db_name,), updates=diff.properties_to_set, removals=set(diff.properties_to_remove)
    )
    logger.info(f"Applied updates to database {db_name}")

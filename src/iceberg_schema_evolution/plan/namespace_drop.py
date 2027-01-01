"""
Binds the drop of a namespace to the tables that the plan lists.

PyIceberg drops only an empty namespace, so apply drops its tables first. The plan holds each of these tables with its
UUID, and apply drops no other table. A nested namespace blocks the drop: PyIceberg checks only for tables, and would
delete the properties of the parent.
"""

from pyiceberg.catalog import Catalog

from iceberg_schema_evolution.catalogs.common_catalog_functions import (
    UnexpectedListingError,
    list_table_identifiers,
    load_table,
    table_metadata,
)
from iceberg_schema_evolution.models import IcebergSupportedObjectType, qualified_name
from iceberg_schema_evolution.plan.models import EvolutionPlan, NamespaceTable, PlanAction
from iceberg_schema_evolution.sensitive import error_text


class NamespaceDropError(Exception):
    """A planned namespace drop cannot be executed. It is raised before the first change."""


def read_namespace_tables(catalog: Catalog, namespace: str) -> tuple[list[NamespaceTable], list[str]]:
    """
    Returns the tables of the namespace, sorted by name, and one error for each object that blocks the drop.

    The errors are returned, not raised: they block a drop, but a run without --allow-drops skips it.
    """
    try:
        identifiers = sorted(list_table_identifiers(catalog, namespace))
    except UnexpectedListingError:
        raise
    except Exception as e:
        return [], [f"{qualified_name((namespace,))}: its tables cannot be listed ({_summary(e)})"]
    try:
        nested = sorted(catalog.list_namespaces((namespace,)))
    except Exception as e:
        return [], [f"{qualified_name((namespace,))}: its nested namespaces cannot be listed ({_summary(e)})"]

    tables, errors = [], [f"{qualified_name(n)}: is a nested namespace" for n in nested]
    if "\\" in namespace:
        # PyIceberg puts the name in a LIKE pattern, in which Postgres reads a backslash as an escape character.
        errors.append(f"{qualified_name((namespace,))}: its nested namespaces cannot be listed reliably (backslash)")
    for identifier in identifiers:
        name = qualified_name(identifier)
        try:
            table = load_table(catalog, identifier)
            described = table_metadata(table)
        except Exception as e:  # any type: PyIceberg before 0.12 lists a view as a table, and fails with a KeyError
            errors.append(f"{name}: cannot be read as a table ({_summary(e)})")
            continue
        # Format v1 does not require a UUID. PyIceberg then makes a new random one on each load.
        if "table_uuid" not in table.metadata.model_fields_set:
            errors.append(f"{name}: has no stored table UUID, so the tool cannot detect a replaced table")
            continue
        tables.append(NamespaceTable(identifier=identifier, uuid=str(table.metadata.table_uuid), metadata=described))
    return tables, errors


def check_drops_are_possible(plans: list[EvolutionPlan]) -> None:
    """Fails if the tool cannot drop a namespace safely."""
    errors = [error for plan in _namespace_drops(plans) for error in plan.errors]
    if errors:
        raise NamespaceDropError(
            "Cannot drop a namespace safely:\n  "
            + "\n  ".join(errors)
            + "\nNothing was applied, and no plan was saved. An object that cannot be read can be a view, or a table "
            "whose metadata file is missing or not accessible. Fix the access and run again. If nobody needs the "
            "object or the namespace, remove it with another catalog client first."
        )


def check_tables_are_unchanged(catalog: Catalog, plans: list[EvolutionPlan]) -> None:
    """Reads the tables of each namespace to drop again, and fails if they are not the planned ones."""
    for plan in _namespace_drops(plans):
        tables, errors = read_namespace_tables(catalog, plan.identifier.db)
        planned = set(plan.namespace_tables)
        changed = sorted({t.name for t in planned.symmetric_difference(tables)})
        if changed or errors:
            raise NamespaceDropError(
                f"The tables of namespace {plan.identifier.fully_qualified_name} are not the planned ones, "
                "or it cannot be dropped safely:\n  "
                + "\n  ".join(errors or changed)
                + "\nNothing was applied. Run dry-run again and review the new plan."
            )


def _summary(error: Exception) -> str:
    """The type and the first line. The next lines of a validation error quote the metadata file."""
    first_line = error_text(error).partition("\n")[0]
    return f"{type(error).__name__}: {first_line}"


def _namespace_drops(plans: list[EvolutionPlan]) -> list[EvolutionPlan]:
    return [
        p for p in plans if p.action == PlanAction.DROP and p.identifier.type == IcebergSupportedObjectType.NAMESPACE
    ]

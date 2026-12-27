"""
Binds the drop of a namespace to the tables that the plan lists.

PyIceberg drops only an empty namespace, so apply drops its tables first. The plan holds each of these tables with its
UUID, and apply drops no other table.
"""

from pyiceberg.catalog import Catalog

from iceberg_schema_evolution.models import IcebergSupportedObjectType
from iceberg_schema_evolution.plan.models import EvolutionPlan, NamespaceTable, PlanAction


class NamespaceDropError(Exception):
    """A planned namespace drop cannot be executed. It is raised before the first change."""


def read_namespace_tables(catalog: Catalog, namespace: str) -> tuple[list[NamespaceTable], list[str]]:
    """
    Returns the tables of the namespace, sorted by name, and one error for each object that apply cannot drop safely.

    The errors are returned, not raised: they block a drop, but a run without --allow-drops skips it.
    """
    try:
        identifiers = sorted(catalog.list_tables(namespace))
    except Exception as e:
        return [], [f"{namespace}: its tables cannot be listed ({_summary(e)})"]

    tables, errors = [], []
    for identifier in identifiers:
        name = ".".join(identifier)
        try:
            metadata = catalog.load_table(identifier).metadata
        except Exception as e:  # any type: PyIceberg before 0.12 lists a view as a table, and fails with a KeyError
            errors.append(f"{name}: cannot be read as a table ({_summary(e)})")
            continue
        # Format v1 does not require a UUID. PyIceberg then makes a new random one on each load.
        if "table_uuid" not in metadata.model_fields_set:
            errors.append(f"{name}: has no stored table UUID, so the tool cannot detect a replaced table")
            continue
        tables.append(NamespaceTable(identifier=identifier, uuid=str(metadata.table_uuid)))
    return tables, errors


def check_drops_are_possible(plans: list[EvolutionPlan]) -> None:
    """Fails if a namespace to drop holds an object that the tool cannot read or identify."""
    errors = [error for plan in _namespace_drops(plans) for error in plan.errors]
    if errors:
        raise NamespaceDropError(
            "Cannot drop a namespace that holds an object the tool cannot identify:\n  "
            + "\n  ".join(errors)
            + "\nNothing was applied, and no plan was saved. The object can be a view, or a table whose metadata file "
            "is missing or not accessible. Fix the access and run again. If nobody needs the object, remove it with "
            "another catalog client first."
        )


def check_tables_are_unchanged(catalog: Catalog, plans: list[EvolutionPlan]) -> None:
    """Reads the tables of each namespace to drop again, and fails if they are not the planned ones."""
    for plan in _namespace_drops(plans):
        tables, errors = read_namespace_tables(catalog, plan.identifier.db)
        planned = set(plan.namespace_tables)
        changed = sorted({t.name for t in planned.symmetric_difference(tables)})
        if changed or errors:
            raise NamespaceDropError(
                f"The tables of namespace {plan.identifier.db} are not the planned ones, or cannot be read:\n  "
                + "\n  ".join(errors or changed)
                + "\nNothing was applied. Run dry-run again and review the new plan."
            )


def _summary(error: Exception) -> str:
    """The type and the first line. The next lines of a validation error quote the metadata file."""
    first_line = str(error).partition("\n")[0]
    return f"{type(error).__name__}: {first_line}"


def _namespace_drops(plans: list[EvolutionPlan]) -> list[EvolutionPlan]:
    return [
        p for p in plans if p.action == PlanAction.DROP and p.identifier.type == IcebergSupportedObjectType.NAMESPACE
    ]

from dataclasses import dataclass, field
from enum import Enum

from pyiceberg.table import Table

from iceberg_schema_evolution.models import IcebergIdentifier, IcebergMetadata, qualified_name
from iceberg_schema_evolution.plan.diff.db_diff import DatabaseDiff
from iceberg_schema_evolution.plan.diff.table_diff import TableDiff


class PlanAction(Enum):
    """
    Represents the high-level operation to be performed on a resource.
    """

    CREATE = "CREATE"  # Resource exists locally but not in target
    UPDATE = "UPDATE"  # Resource exists in both; changes detected
    DROP = "DROP"  # Resource exists in target but not locally (optional support)
    NO_OP = "NO_OP"  # Resource exists in both; no changes detected


@dataclass(frozen=True)
class NamespaceTable:
    """A table inside a namespace to drop. The UUID shows that a table with the same name is still the same table."""

    identifier: tuple[str, ...]
    uuid: str
    # For the report only: a change to it does not make the table another table.
    metadata: IcebergMetadata | None = field(default=None, compare=False, repr=False)

    @property
    def name(self) -> str:
        return qualified_name(self.identifier)


@dataclass
class EvolutionPlan:
    """
    Encapsulates the entire lifecycle story for a single resource (Table or Database).
    It holds the 'Before' state, 'After' state, and the calculated differences.
    """

    identifier: IcebergIdentifier
    action: PlanAction

    # State Snapshots
    # None if the resource is being created (current=None) or dropped (desired=None)
    current_metadata: IcebergMetadata | None = None
    desired_metadata: IcebergMetadata | None = None

    # Execution Instructions
    # Only one of these will be populated if action == UPDATE
    table_diff: TableDiff | None = None
    database_diff: DatabaseDiff | None = None

    # The tables inside the namespace, sorted by name (DROP of a namespace only). Apply drops these and no others.
    namespace_tables: list[NamespaceTable] = field(default_factory=list)

    # Validation
    # Capture any errors preventing this plan from being executed
    errors: list[str] = field(default_factory=list)

    # The target table as loaded for planning (UPDATE only). Apply commits its transaction on this object, so the
    # transaction's requirements (schema and spec ids, table UUID) are checked against the state that was diffed.
    target_table: Table | None = field(default=None, compare=False, repr=False)

    @property
    def has_changes(self) -> bool:
        """Helper to quickly check if this plan requires execution."""
        return self.action in (PlanAction.CREATE, PlanAction.UPDATE, PlanAction.DROP)

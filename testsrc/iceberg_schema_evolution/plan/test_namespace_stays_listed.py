"""
A declared namespace stays listed in a JDBC catalog, which lists a namespace only while it has a property or a table.
Real SQLite catalogs, from the plan to the executed change. Spark is not needed: the desired state is a catalog too.
"""

from io import StringIO

import pytest
from pyiceberg.catalog.sql import SqlCatalog
from pyiceberg.schema import Schema
from pyiceberg.types import IntegerType, NestedField
from rich.console import Console

from iceberg_schema_evolution.catalogs.local.file_loader.file_loader_models import LoadedDatabase, LoadedDDLs
from iceberg_schema_evolution.main import _execute_plans
from iceberg_schema_evolution.models import IcebergIdentifier, IcebergSupportedObjectType
from iceberg_schema_evolution.plan.models import EvolutionPlan, PlanAction
from iceberg_schema_evolution.plan.plan import build_evolution_plans

DB = "sales"


@pytest.fixture
def open_catalog(tmp_path):
    """Opens a catalog by its name and database file. Each call returns a new client."""
    catalogs = []

    def _open(name: str = "prod", database: str = "target") -> SqlCatalog:
        catalog = SqlCatalog(name, uri=f"sqlite:///{tmp_path / database}.db", warehouse=f"file://{tmp_path}/{database}")
        catalogs.append(catalog)
        return catalog

    yield _open
    for catalog in catalogs:
        catalog.engine.dispose()


@pytest.fixture
def target(open_catalog):
    return open_catalog()


class Run:
    """One run of the tool that declares DB with the given properties and no tables."""

    def __init__(self, open_catalog, declared: dict[str, str] | None = None, allow_drops: bool = False):
        self.target = open_catalog()
        self.local = open_catalog("local", f"local_{'_'.join(declared or ['empty'])}_{allow_drops}")
        self.local.create_namespace_if_not_exists(DB, properties=declared or {})
        self.allow_drops = allow_drops
        self.plans: list[EvolutionPlan] = []

    def plan(self) -> list[EvolutionPlan]:
        """Returns the pending plans."""
        identifier = IcebergIdentifier(None, DB, None, IcebergSupportedObjectType.NAMESPACE)
        ddls = LoadedDDLs(databases={DB: LoadedDatabase(identifier=identifier, file_info=None, tables=[])})
        self.plans = build_evolution_plans(ddls, self.local, self.target, allow_drops=self.allow_drops)
        return [p for p in self.plans if p.action != PlanAction.NO_OP]

    def apply(self) -> None:
        _execute_plans(Console(file=StringIO()), self.target, self.plans, self.allow_drops)


def _create_table(catalog, name: str = "orders") -> None:
    catalog.create_table(f"{DB}.{name}", schema=Schema(NestedField(1, "id", IntegerType())))


def _is_listed(catalog) -> bool:
    return (DB,) in catalog.list_namespaces()


def _namespace_changes(plans: list[EvolutionPlan]) -> list[tuple[dict[str, str], list[str]]]:
    return [(p.database_diff.properties_to_set, p.database_diff.properties_to_remove) for p in plans if p.database_diff]


def test_namespace_that_loses_its_last_property(open_catalog, target):
    target.create_namespace(DB, properties={"team": "data"})
    run = Run(open_catalog)

    assert _namespace_changes(run.plan()) == [({"exists": "true"}, ["team"])]
    run.apply()

    assert _is_listed(target)
    assert target.load_namespace_properties(DB) == {"exists": "true"}
    assert run.plan() == []


def test_namespace_that_loses_one_of_its_properties(open_catalog, target):
    # A concurrent run can remove the property that remains.
    target.create_namespace(DB, properties={"team": "data", "tier": "1"})
    run = Run(open_catalog, {"tier": "1"})

    run.plan()
    run.apply()

    assert target.load_namespace_properties(DB) == {"tier": "1", "exists": "true"}
    assert run.plan() == []


def test_namespace_without_properties_that_loses_its_last_table(open_catalog, target):
    target.create_namespace(DB, properties={"team": "data"})
    _create_table(target)
    target.update_namespace_properties(DB, removals={"team"})
    assert target.load_namespace_properties(DB) == {}
    run = Run(open_catalog, allow_drops=True)

    # The namespace update comes first: after the drop there is no namespace to update.
    assert [p.action for p in run.plan()] == [PlanAction.UPDATE, PlanAction.DROP]
    run.apply()

    assert target.list_tables(DB) == []
    assert _is_listed(target)
    assert target.load_namespace_properties(DB) == {"exists": "true"}
    assert run.plan() == []


def test_property_removal_and_table_drop_make_one_namespace_update(open_catalog, target):
    target.create_namespace(DB, properties={"team": "data"})
    _create_table(target)
    run = Run(open_catalog, allow_drops=True)

    assert _namespace_changes(run.plan()) == [({"exists": "true"}, ["team"])]
    run.apply()

    assert target.list_tables(DB) == []
    assert _is_listed(target)
    assert run.plan() == []


def test_stored_exists_property_is_not_written_again(open_catalog, target):
    target.create_namespace(DB, properties={"team": "data", "exists": "stored"})
    _create_table(target)
    run = Run(open_catalog, allow_drops=True)

    assert _namespace_changes(run.plan()) == [({}, ["team"])]
    run.apply()

    assert _is_listed(target)
    assert target.load_namespace_properties(DB) == {"exists": "stored"}
    assert run.plan() == []


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_two_runs_that_remove_different_properties(open_catalog, target, order):
    target.create_namespace(DB, properties={"team": "data", "tier": "1"})
    runs = [Run(open_catalog, {"team": "data"}), Run(open_catalog, {"tier": "1"})]

    # Both runs have planned before either one writes.
    for run in runs:
        run.plan()
    for index in order:
        runs[index].apply()
        assert _is_listed(target)

    assert target.load_namespace_properties(DB) == {"exists": "true"}


def test_skipped_table_drop_does_not_update_the_namespace(open_catalog, target):
    target.create_namespace(DB, properties={"team": "data"})
    _create_table(target)
    run = Run(open_catalog, {"team": "data"})

    for _ in range(2):
        assert [p.action for p in run.plan()] == [PlanAction.DROP]
        run.apply()

        assert target.table_exists(f"{DB}.orders")
        assert target.load_namespace_properties(DB) == {"team": "data"}


def test_property_removal_next_to_a_skipped_table_drop(open_catalog, target):
    target.create_namespace(DB, properties={"team": "data"})
    _create_table(target)
    run = Run(open_catalog)

    run.plan()
    run.apply()

    assert target.table_exists(f"{DB}.orders")
    assert target.load_namespace_properties(DB) == {"exists": "true"}
    # The namespace no longer depends on the table.
    assert [p.action for p in run.plan()] == [PlanAction.DROP]
    target.drop_table(f"{DB}.orders")
    assert _is_listed(target)


def test_other_catalog_in_the_same_database_is_unchanged(open_catalog, target):
    # Its 'exists' property does not count for the target catalog, and it is not changed.
    sibling = open_catalog("staging")
    sibling.create_namespace(DB, properties={"team": "data", "exists": "sibling"})
    target.create_namespace(DB, properties={"team": "data"})
    run = Run(open_catalog)

    run.plan()
    run.apply()

    assert _is_listed(target)
    assert target.load_namespace_properties(DB) == {"exists": "true"}
    assert sibling.load_namespace_properties(DB) == {"team": "data", "exists": "sibling"}

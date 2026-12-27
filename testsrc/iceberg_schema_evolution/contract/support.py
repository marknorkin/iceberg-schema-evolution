"""Helpers that both the container scripts and the injected-answer scripts use."""

from importlib.metadata import version

import pytest

needs_pyiceberg_0_12 = pytest.mark.skipif(
    tuple(int(part) for part in version("pyiceberg").split(".")[:2]) < (0, 12),
    reason="REST catalogs need PyIceberg 0.12",
)

NO_AUTH = {"type": "noop"}


def outcome(call) -> str:
    """'ok', or the public exception and the HTTP status that its cause carries. Never the server's message."""
    try:
        call()
    except Exception as exc:
        response = getattr(exc.__cause__ or exc, "response", None)
        status = getattr(response, "status_code", None)
        return type(exc).__name__ + (f" (HTTP {status})" if status else "")
    return "ok"


def schema(*extra):
    from pyiceberg.schema import Schema
    from pyiceberg.types import IntegerType, NestedField, StringType, StructType

    return Schema(
        NestedField(1, "id", IntegerType(), required=False),
        NestedField(2, "name", StringType(), required=False),
        NestedField(3, "address", StructType(NestedField(4, "city", StringType(), required=False)), required=False),
        *extra,
    )


def view_version(namespace: str):
    from pyiceberg.view.metadata import SQLViewRepresentation, ViewVersion

    return ViewVersion(
        schema_id=0,
        representations=[SQLViewRepresentation(type="sql", sql="SELECT 1 AS id", dialect="spark")],
        default_namespace=(namespace,),
    )


def add_columns(table) -> None:
    """A top-level and a nested column in one commit."""
    from pyiceberg.types import LongType, StringType

    with table.update_schema() as update:
        update.add_column("total", LongType())
        update.add_column(("address", "street"), StringType())


def changed_keys(first: dict, second: dict) -> list[str]:
    """The keys that were added, removed or changed between two reads."""
    return sorted(k for k in first.keys() | second.keys() if first.get(k) != second.get(k))


def steps(**calls) -> dict[str, str]:
    """The outcome of each call, in order. After a failure, the later calls are 'not attempted'."""
    seen: dict[str, str] = {}
    for name, call in calls.items():
        failed = any(result != "ok" for result in seen.values())
        seen[name.replace("_", " ")] = "not attempted" if failed else outcome(call)
    return seen

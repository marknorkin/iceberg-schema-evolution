import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from pyiceberg.partitioning import PartitionSpec
from pyiceberg.schema import Schema
from pyiceberg.table.sorting import SortOrder

# Table properties owned by the catalog or by the run that created the table, never by the schema files.
# - location: where the table lives; it is the run-specific local staging path on the desired side and the
#   warehouse path on the target, so it can never match. It is not a settable property either.
# - owner: Spark stamps the OS user of the session; it differs between a laptop, CI and the Docker image.
# Both are reserved by Spark (cannot be set via TBLPROPERTIES), so excluding them loses nothing user-defined.
CATALOG_MANAGED_TABLE_PROPERTIES: frozenset[str] = frozenset({"location", "owner"})

_CATALOG_CONFIGURATION = "Set it in the PyIceberg catalog configuration (.pyiceberg.yaml)"

# Table properties that make PyIceberg import a Python class, or send the storage requests (which can hold a session
# token) to another host. The value is what to do instead. PyIceberg reads them only from a table, but a value such as
# a proxy URL can hold a password, so they are hidden properties (is_hidden_property) of a namespace too.
# Use is_refused_table_property: letter case is ignored.
REFUSED_TABLE_PROPERTIES: dict[str, str] = {
    "py-io-impl": f"{_CATALOG_CONFIGURATION}.",
    "s3.retry-strategy-impl": f"{_CATALOG_CONFIGURATION}.",
    "write.py-location-provider.impl": "Set it on the table with another tool.",
    "s3.endpoint": "Use --s3-endpoint.",
    # Not the proxy environment variables: PyArrow ignores them for storage requests.
    "s3.proxy-uri": f"{_CATALOG_CONFIGURATION}, or route the traffic at the network level.",
}


def is_refused_table_property(key: str) -> bool:
    return key.lower() in REFUSED_TABLE_PROPERTIES


_SENSITIVE_WORDS = frozenset({"password", "passwd", "secret", "token", "credential", "credentials", "apikey"})
_SENSITIVE_WORD_PAIRS = frozenset({("api", "key"), ("access", "key"), ("private", "key")})


def is_sensitive_key(key: str) -> bool:
    """Whether a property key says that its value is a secret. The words between '.', '-' and '_' count."""
    words = [word for word in re.split(r"[.\-_]", key.lower()) if word]
    return not _SENSITIVE_WORDS.isdisjoint(words) or not _SENSITIVE_WORD_PAIRS.isdisjoint(zip(words, words[1:]))


def is_hidden_property(key: str) -> bool:
    """
    The one rule for table and namespace properties that stay out of the plan file, the logs and the report. The schema
    files cannot declare them, and the diff never sets, changes or removes them on the target.
    """
    return is_sensitive_key(key) or is_refused_table_property(key)


def shown_properties(properties: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in properties.items() if not is_hidden_property(k)}


def hidden_property_count(properties: Mapping[str, str]) -> int:
    return sum(is_hidden_property(k) for k in properties)


def hidden_properties_problem(object_type: "IcebergSupportedObjectType", keys: Iterable[str]) -> str | None:
    """Why the schema files cannot declare some of these keys, and what to do instead. It never holds a value."""
    hidden = sorted(k for k in keys if is_hidden_property(k))
    sensitive = [k for k in hidden if is_sensitive_key(k)]
    refused = [k for k in hidden if not is_sensitive_key(k)]
    problems = []
    if sensitive:
        problems.append(
            f"properties {sensitive} are not allowed in the schema files, because their names say that they hold a "
            "secret. Remove them. Keep secrets in a secret store. If the value is not a secret, use another name."
        )
    if refused and object_type is IcebergSupportedObjectType.TABLE:
        advice = " ".join(f"'{k}': {REFUSED_TABLE_PROPERTIES[k.lower()]}" for k in refused)
        problems.append(
            f"properties {refused} are not allowed in the schema files, because they can load Python code or redirect "
            f"storage requests. Remove them. {advice}"
        )
    elif refused:
        problems.append(
            f"properties {refused} are not allowed in the schema files, because their values can hold credentials. "
            "PyIceberg does not read them from a database, so they have no effect there. Remove them."
        )
    return " ".join(problems) or None


def reject_hidden_properties(object_type: "IcebergSupportedObjectType", name: str, keys: Iterable[str]) -> None:
    if problem := hidden_properties_problem(object_type, keys):
        kind = "Table" if object_type is IcebergSupportedObjectType.TABLE else "Database"
        raise ValueError(f"{kind} {name}: {problem}")


# The JDBC catalog lists a namespace only while it has a property or a table. PyIceberg stores this property for a
# namespace created without properties. The planner adds it when a declared namespace loses a property or a table.
NAMESPACE_EXISTS_PROPERTY = "exists"

# Namespace properties owned by Spark or the catalog:
# - owner: as for tables, the OS user of the Spark session (Spark refuses it in DBPROPERTIES).
# - exists: see above.
# The namespace 'location' and 'comment' are user-managed and stay in the diff.
CATALOG_MANAGED_NAMESPACE_PROPERTIES: frozenset[str] = frozenset({"owner", NAMESPACE_EXISTS_PROPERTY})

# Namespace names that start with this prefix are reserved for the tool, which may keep its own data in the target
# catalog later. They are never planned (so never dropped), and the schema files cannot declare them.
RESERVED_NAMESPACE_PREFIX = "_schema_evolution"


def is_reserved_namespace(name: str) -> bool:
    """Ignores letter case, so that no spelling is both refused in the schema files and dropped from the target."""
    return name.lower().startswith(RESERVED_NAMESPACE_PREFIX)


# Properties the engine writes as a default when it creates a table (Iceberg >= 1.4 pins the Parquet codec).
# They are copied to the target on create, but diffed only when the schema files declare them: otherwise adopting
# a table created by another tool would silently change how it is written.
ENGINE_DEFAULT_TABLE_PROPERTIES: frozenset[str] = frozenset({"write.parquet.compression-codec"})

# The table format version is a field of the Iceberg table metadata, not a property: Iceberg consumes the
# 'format-version' table property on create and never stores it. It is diffed only when declared.
FORMAT_VERSION_PROPERTY = "format-version"
# Highest version PyIceberg (which performs every write to the target) can create or upgrade to. Every PyIceberg in
# the supported range (0.10-0.12) refuses to write v3 metadata. Raise it only with a PyIceberg floor that writes v3
# (checked end to end); it is reported by --version and in compatibility.json.
MAX_TARGET_FORMAT_VERSION = 2


class IcebergSupportedObjectType(StrEnum):
    NAMESPACE = "NAMESPACE"
    TABLE = "TABLE"


def has_outer_whitespace(name: str) -> bool:
    """PyIceberg trims the namespace name on a JDBC catalog, also in a tuple, and then acts on another namespace."""
    return name != name.strip()


def qualified_name(parts: Iterable[str]) -> str:
    """
    The name of an object for the output and the plan file, never for a PyIceberg call.

    A part is in double quotes if it is empty, holds a dot, a double quote or a control character, starts or ends with
    whitespace, or holds a backslash at its end or before a [. So na."me.orders" is not na.me.orders. Inside the quotes,
    each double quote and backslash is doubled. Two different names then never look the same on the console, where
    `display.visible` shows a tab as \\x09, and Rich removes a backslash before a [ or a style tag.
    """
    return ".".join(_quoted(p) if _needs_quotes(p) else p for p in parts)


def _needs_quotes(part: str) -> bool:
    return (
        not part
        or not part.isprintable()
        or "." in part
        or '"' in part
        or has_outer_whitespace(part)
        or part.endswith("\\")
        or "\\[" in part
    )


def _quoted(part: str) -> str:
    return '"' + part.replace("\\", "\\\\").replace('"', '""') + '"'


@dataclass(frozen=True)
class IcebergIdentifier:
    catalog: str | None
    db: str
    table: str | None

    type: IcebergSupportedObjectType

    @property
    def path(self) -> tuple[str, ...]:
        """The identifier for PyIceberg. Never give it a string: PyIceberg splits a string at each dot."""
        match self.type:
            case IcebergSupportedObjectType.NAMESPACE:
                return (self.db,)
            case IcebergSupportedObjectType.TABLE:
                return (self.db, self.table)
            case _:
                raise ValueError(f"Unsupported object type: {self.type}")

    @property
    def fully_qualified_name(self) -> str:
        """The name for the output."""
        parts = (self.catalog, *self.path) if self.catalog else self.path
        return qualified_name(str(p) for p in parts)


@dataclass(frozen=True)
class SnapshotSummary:
    """For the report only: both values change with each append of data. None: the table does not say."""

    rows: int | None = None
    date: str | None = None


@dataclass
class IcebergMetadata:
    resource_type: IcebergSupportedObjectType
    properties: dict[str, str]
    # Table specific
    schema: Schema | None
    partition_spec: PartitionSpec | None = None
    sort_order: SortOrder | None = None
    # Table format version. On a desired state used for diffing, None means "not declared": don't compare.
    format_version: int | None = None
    # Never compared and never in the plan file.
    snapshot: SnapshotSummary = field(default=SnapshotSummary(), compare=False)

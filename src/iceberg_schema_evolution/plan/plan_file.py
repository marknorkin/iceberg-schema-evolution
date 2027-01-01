"""
Plan files: what `dry-run --plan-out` records and `apply --plan` checks before it changes anything.

A plan file is a guard, never instructions. `apply --plan` recomputes the plan exactly as a plain apply does, renders it
the same way, and runs only that recomputed plan, and only if it equals the file. Nothing from the file is executed,
so a tampered file can only make apply refuse. The file is read as untrusted input: size-capped, strict JSON, exact
fields, and a digest that must match its content.

Format: canonical JSON (sorted keys, ASCII, no timestamp) and a sha256 digest of that content. It holds the tool and
format version that wrote it, a digest of the schema files, the target's identity (never credentials), the options
that change what is planned or executed, and the plans themselves, sorted. A file is valid only for the exact tool
version and format version that wrote it: anything else is refused, with no migration path.
"""

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

from iceberg_schema_evolution.catalogs.local.file_loader.file_loader_models import LoadedDDLs
from iceberg_schema_evolution.models import (
    IcebergMetadata,
    IcebergSupportedObjectType,
    hidden_property_count,
    qualified_name,
    shown_properties,
)
from iceberg_schema_evolution.plan.diff.db_diff import DatabaseDiff
from iceberg_schema_evolution.plan.diff.table_diff import TableDiff
from iceberg_schema_evolution.plan.models import EvolutionPlan, PlanAction

# Bump on any change to what the file holds or how it is rendered. Files of another version are refused.
# 1: v0.3.0. 2: changes.add_nested_columns. 3: tables of a namespace DROP. 4: quoted table names, and their parts.
# 5: no hidden properties, and their number for a CREATE.
PLAN_FILE_FORMAT_VERSION = 5
# A plan file is read before anything else is done: refuse a huge one rather than parse it.
MAX_PLAN_FILE_BYTES = 64 * 1024 * 1024

_DIGEST_PREFIX = "sha256:"
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
_FIELDS = frozenset({"format_version", "tool_version", "schemas_digest", "target", "options", "plans", "digest"})
_MAX_NAME_SHOWN = 120
_RERUN = "Re-run dry-run with --plan-out, review the new plan, then apply it."


class PlanFileError(Exception):
    """The plan file cannot be used: unreadable, malformed, tampered with, or written by another version."""


class StalePlanError(PlanFileError):
    """The plan file is valid but no longer describes this run: nothing has been applied."""


@dataclass(frozen=True)
class PlanContext:
    """Everything besides the plans that a plan file pins."""

    tool_version: str
    schemas_digest: str
    target: dict[str, Any]
    options: dict[str, Any]


def plan_context(args, loaded_ddls: LoadedDDLs, tool_version: str) -> PlanContext:
    return PlanContext(
        tool_version=tool_version,
        schemas_digest=schemas_digest(loaded_ddls, args.schemas_dir),
        target=target_identity(args),
        options=plan_options(args),
    )


def schemas_digest(loaded_ddls: LoadedDDLs, schemas_dir: str) -> str:
    """sha256 over every schema file the run loaded: its path relative to the schemas dir, and its bytes."""
    root = Path(schemas_dir)
    paths = {db.file_info.file_path for db in loaded_ddls.databases.values()}
    paths |= {t.file_info.file_path for db in loaded_ddls.databases.values() for t in db.tables}
    entries = sorted((Path(p).relative_to(root).as_posix(), Path(p).read_bytes()) for p in paths)
    h = hashlib.sha256()
    for rel, content in entries:
        for part in (rel.encode("utf-8"), content):
            h.update(len(part).to_bytes(8, "big"))
            h.update(part)
    return _DIGEST_PREFIX + h.hexdigest()


def target_identity(args) -> dict[str, Any]:
    """
    Which target the plan was made for, without credentials: URLs keep only scheme, host, port and path (no
    user info, no query string: libpq takes a password from either). The DB user is left out on purpose, so a
    dry-run with read-only credentials can be applied with write credentials.
    """
    return {
        "catalog_type": args.target_catalog_type,
        "catalog_name": args.target_catalog_name,
        "uri": _catalog_uri_without_credentials(getattr(args, "uri", None)),
        "warehouse": _url_without_credentials(getattr(args, "warehouse", None)),
        "s3_endpoint": _url_without_credentials(getattr(args, "s3_endpoint", None)),
        "s3_region": getattr(args, "s3_region", None),
    }


_UNPARSEABLE = "<unparseable>"


def _catalog_uri_without_credentials(uri: str | None) -> str | None:
    """
    The catalog URI parsed the way the catalog itself parses it (SQLAlchemy: the password runs up to the next '@', so
    it may hold an unencoded '/', '?' or '#' that a generic URL parser would take for the path), then rebuilt from
    driver, host, port and database only. An unencoded '@' in the password leaves the rest of it in the host, and an
    unencoded '/' in the user name moves the credentials into the database name (the catalog can't connect with
    either): those are refused before rendering, which would percent-encode the '@' out of sight of _checked.
    """
    if uri is None:
        return None
    try:
        url = make_url(uri)
        if any("@" in (part or "") for part in (url.host, url.database)):
            return _UNPARSEABLE
        reduced = URL.create(url.drivername, host=url.host, port=url.port, database=url.database)
        return _checked(reduced.render_as_string(hide_password=False))
    except (ArgumentError, ValueError, TypeError):
        return _UNPARSEABLE


def _url_without_credentials(url: str | None) -> str | None:
    """
    scheme://authority/path with everything up to the last '@' after the scheme dropped first (so an unencoded '/',
    '?' or '#' in a password can't hide the user info), then the query and fragment.

    Known limitation, accepted: an '@' in the path also cuts the bucket and the path before it, so
    s3://bucket-a/team@corp/wh and s3://bucket-b/team@corp/wh both reduce to s3://corp/wh and the target check can't
    tell them apart. Syntax can't separate that case from s3://key:pa/ss@wh/p (a password with an unencoded '/'),
    and keeping the bucket in the first would write the password in the second: never leaking wins.
    """
    if url is None:
        return None
    scheme, sep, rest = url.partition("://")
    if not sep:
        return _checked(url)
    rest = rest.rpartition("@")[2]
    rest = rest.partition("?")[0].partition("#")[0]
    return _checked(f"{scheme}://{rest}")


def _checked(reduced: str) -> str:
    """Belt and braces: a reduced value that still has an '@' might still hold user info, so it is not written."""
    return _UNPARSEABLE if "@" in reduced else reduced


def plan_options(args) -> dict[str, Any]:
    """The flags that change what is planned or what apply executes: apply must run with the same ones."""
    return {
        "ddl_format": args.ddl_format,
        "allow_drops": bool(getattr(args, "allow_drops", False)),
        "allow_format_upgrade": bool(getattr(args, "allow_format_upgrade", False)),
        "max_format_version": getattr(args, "max_format_version", None),
    }


# --- Rendering -------------------------------------------------------------------------------------------------------


def build_plan_document(context: PlanContext, plans: list[EvolutionPlan]) -> dict[str, Any]:
    body = {
        "format_version": PLAN_FILE_FORMAT_VERSION,
        "tool_version": context.tool_version,
        "schemas_digest": context.schemas_digest,
        "target": context.target,
        "options": context.options,
        "plans": sorted((_plan_entry(p, context.options["allow_drops"]) for p in plans), key=_canonical),
    }
    return {**body, "digest": _digest(body)}


def render(document: dict[str, Any]) -> str:
    """The file's text: indented for review, but sorted and ASCII, so equal plans give byte-identical files."""
    return json.dumps(document, sort_keys=True, ensure_ascii=True, allow_nan=False, indent=2) + "\n"


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def _digest(body: dict[str, Any]) -> str:
    return _DIGEST_PREFIX + hashlib.sha256(_canonical(body).encode("ascii")).hexdigest()


def _plan_entry(plan: EvolutionPlan, allow_drops: bool) -> dict[str, Any]:
    ident = plan.identifier
    entry: dict[str, Any] = {
        "object": {"type": ident.type.value, "database": ident.db, "table": ident.table},
        "action": plan.action.value,
    }
    match plan.action:
        case PlanAction.CREATE:
            entry["desired"] = _metadata(plan.desired_metadata)
            # Apply sets them, so a new or a missing one makes the plan stale. Never their names or values, or a hash.
            # An UPDATE and a DROP hold no number: there, the properties are not part of the change.
            entry["sensitive_properties"] = hidden_property_count(plan.desired_metadata.properties)
        case PlanAction.UPDATE:
            # The changes are computed against this state, so a change to it makes the plan stale.
            entry["current"] = _metadata(plan.current_metadata)
            entry["changes"] = _table_diff(plan.table_diff) if plan.table_diff else _database_diff(plan.database_diff)
        case PlanAction.DROP:
            entry["current"] = _metadata(plan.current_metadata)
            # Without --allow-drops the namespace is skipped, so a change to its tables does not make the plan stale.
            if allow_drops and ident.type == IcebergSupportedObjectType.NAMESPACE:
                entry["tables"] = [
                    {"name": t.name, "identifier": list(t.identifier), "uuid": t.uuid} for t in plan.namespace_tables
                ]
    return entry


def _model(value) -> Any:
    return None if value is None else json.loads(value.model_dump_json())


def _metadata(meta: IcebergMetadata | None) -> dict[str, Any] | None:
    if meta is None:
        return None
    return {
        "properties": shown_properties(meta.properties),
        "schema": _model(meta.schema),
        "partition_spec": _model(meta.partition_spec),
        "sort_order": _model(meta.sort_order),
        "format_version": meta.format_version,
    }


def _table_diff(diff: TableDiff) -> dict[str, Any]:
    alter = []
    for change in diff.schema_diff.columns_to_alter:
        rendered = {"column": change["column"]}
        if "desired" in change:
            rendered["type"] = _model(change["desired"])
        if "required" in change:
            rendered["required"] = change["required"]
        if "doc" in change:
            rendered["doc"] = change["doc"]
        alter.append(rendered)
    return {
        "add_columns": [_model(c) for c in diff.schema_diff.columns_to_add],
        "add_nested_columns": [
            {"path": list(path), "field": _model(c)} for path, c in diff.schema_diff.nested_columns_to_add
        ],
        "drop_columns": list(diff.schema_diff.columns_to_drop),
        "alter_columns": alter,
        "set_properties": dict(diff.properties_to_set),
        "remove_properties": sorted(diff.properties_to_remove),
        "partition_spec": _model(diff.desired_partition_spec) if diff.partition_spec_changed else None,
        "sort_order": _model(diff.desired_sort_order) if diff.sort_order_changed else None,
        "format_version": (
            {"from": diff.current_format_version, "to": diff.desired_format_version}
            if diff.format_version_changed
            else None
        ),
    }


def _database_diff(diff: DatabaseDiff) -> dict[str, Any]:
    return {"set_properties": dict(diff.properties_to_set), "remove_properties": sorted(diff.properties_to_remove)}


# --- Writing ---------------------------------------------------------------------------------------------------------


# --- Reading (untrusted input) ---------------------------------------------------------------------------------------


def read_plan_file(path: str, tool_version: str) -> dict[str, Any]:
    """
    Reads and validates a plan file: size, strict JSON, format and tool version, exact fields, digest. Returns the
    document, which the caller only ever compares with its own; nothing in it is acted on.
    """
    document = _parse(_read_capped(path))
    if not isinstance(document, dict):
        raise PlanFileError("The plan file is not a plan: its top level is not a JSON object.")

    version = document.get("format_version")
    if type(version) is not int or version != PLAN_FILE_FORMAT_VERSION:
        raise PlanFileError(
            f"The plan file has format version {_shown(version)}; this tool reads only version "
            f"{PLAN_FILE_FORMAT_VERSION}. {_RERUN}"
        )
    written_by = document.get("tool_version")
    if written_by != tool_version:
        raise PlanFileError(
            f"The plan file was written by tool version {_shown(written_by)}; this is version {tool_version}, and a "
            f"plan is valid only for the version that wrote it. {_RERUN}"
        )
    if set(document) != _FIELDS:
        raise PlanFileError(f"The plan file is not a valid plan: unexpected fields. {_RERUN}")

    digest = document["digest"]
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise PlanFileError(f"The plan file is not a valid plan: malformed digest. {_RERUN}")
    body = {k: v for k, v in document.items() if k != "digest"}
    try:
        expected = _digest(body)
    except RecursionError:  # nesting the parser accepted (Python 3.14 parses deeper) but rendering doesn't
        raise PlanFileError(f"The plan file is not a valid plan: nested too deeply. {_RERUN}") from None
    if expected != digest:
        raise PlanFileError(
            f"The plan file's content does not match its digest: it was modified or corrupted. {_RERUN}"
        )
    return document


def _read_capped(path: str) -> bytes:
    try:
        # O_NONBLOCK: a FIFO must not hang the run; it is refused below as not a regular file.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as e:
        raise PlanFileError(f"Cannot read the plan file {path}: {e.strerror or e}") from None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise PlanFileError(f"The plan file {path} is not a regular file.")
    with os.fdopen(fd, "rb") as f:
        content = f.read(MAX_PLAN_FILE_BYTES + 1)
    if len(content) > MAX_PLAN_FILE_BYTES:
        raise PlanFileError(f"The plan file {path} is larger than {MAX_PLAN_FILE_BYTES // (1024 * 1024)} MiB.")
    return content


def _parse(content: bytes) -> Any:
    try:
        text = content.decode("utf-8")
        return json.loads(text, object_pairs_hook=_no_duplicate_keys, parse_constant=_no_constants)
    except (ValueError, RecursionError):
        # UnicodeDecodeError and JSONDecodeError are ValueErrors; their messages may quote the content: not shown.
        raise PlanFileError(f"The plan file is not valid JSON. {_RERUN}") from None


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _no_constants(name: str) -> Any:
    raise ValueError(f"{name} is not allowed")


def _shown(value: Any) -> str:
    """A value from the file, for an error message: short, and always a Python literal."""
    text = repr(value)
    return text if len(text) <= 40 else text[:37] + "..."


# --- Checking --------------------------------------------------------------------------------------------------------


def check_context(document: dict[str, Any], context: PlanContext) -> None:
    """The checks that need no Spark session, so a plan for other files, another target or other flags fails fast."""
    if document["schemas_digest"] != context.schemas_digest:
        raise StalePlanError(f"Saved plan is stale: the schema files changed since the plan was made. {_RERUN}")
    if document["target"] != context.target:
        raise StalePlanError(f"The plan file was made for a different target catalog. {_RERUN}")
    if document["options"] != context.options:
        theirs = document["options"] if isinstance(document["options"], dict) else {}
        names = sorted(k for k in context.options if theirs.get(k, object()) != context.options[k])
        raise StalePlanError(
            f"The plan file was made with different options ({', '.join(names) or 'unexpected fields'}). Run apply "
            f"with the options of the dry-run that wrote it, or re-run dry-run with these options and review that plan."
        )


def check_plans(document: dict[str, Any], recomputed: dict[str, Any]) -> None:
    """All or nothing: any difference between the saved plan and the recomputed one, and nothing is applied."""
    check_context(
        document,
        PlanContext(
            tool_version=recomputed["tool_version"],
            schemas_digest=recomputed["schemas_digest"],
            target=recomputed["target"],
            options=recomputed["options"],
        ),
    )
    if document["digest"] == recomputed["digest"]:
        return
    changed = _changed_objects(document["plans"], recomputed["plans"])
    shown = ", ".join(changed[:10]) + (f" and {len(changed) - 10} more" if len(changed) > 10 else "")
    raise StalePlanError(
        "Saved plan is stale: the target catalog changed since the plan was made"
        + (f" (differences in: {shown})" if shown else "")
        + f". Nothing was applied. {_RERUN}"
    )


def _changed_objects(saved: Any, recomputed: list[dict[str, Any]]) -> list[str]:
    saved_entries = saved if isinstance(saved, list) else []
    saved_by_name: dict[str, set[str]] = {}
    for entry in saved_entries:
        saved_by_name.setdefault(_object_name(entry), set()).add(_canonical(entry))
    recomputed_by_name: dict[str, set[str]] = {}
    for entry in recomputed:
        recomputed_by_name.setdefault(_object_name(entry), set()).add(_canonical(entry))
    names = set(saved_by_name) | set(recomputed_by_name)
    return sorted(n for n in names if saved_by_name.get(n) != recomputed_by_name.get(n))


def _object_name(entry: Any) -> str:
    """The object a plan entry is about, from a saved (untrusted) or recomputed entry."""
    obj = entry.get("object") if isinstance(entry, dict) else None
    if not isinstance(obj, dict):
        return "<unreadable entry>"
    db, table = obj.get("database"), obj.get("table")
    if not isinstance(db, str) or not (table is None or isinstance(table, str)):
        return "<unreadable entry>"
    name = qualified_name((db, table) if table is not None else (db,))
    # Names from a forged file can be arbitrarily long: shown shortened, like every value from the file.
    return name if len(name) <= _MAX_NAME_SHOWN else name[: _MAX_NAME_SHOWN - 3] + "..."

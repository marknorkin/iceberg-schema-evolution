import re
from itertools import takewhile
from pathlib import Path

import sqlglot
from sqlglot import exp
from sqlglot.dialects.spark import Spark
from sqlglot.errors import TokenError
from sqlglot.tokens import Token, TokenType

from iceberg_schema_evolution.catalogs.local.file_loader.object_names import check_declared_name
from iceberg_schema_evolution.models import (
    CATALOG_MANAGED_NAMESPACE_PROPERTIES,
    CATALOG_MANAGED_TABLE_PROPERTIES,
    RESERVED_NAMESPACE_PREFIX,
    IcebergIdentifier,
    IcebergSupportedObjectType,
    is_reserved_namespace,
    reject_hidden_properties,
)

_SUPPORTED_KINDS = frozenset({"DATABASE", "SCHEMA", "TABLE"})


class DisallowedDDLError(ValueError):
    """A schema file declares something other than a plain Iceberg database or table."""


def extract_iceberg_object_identifier(ddl_sql: str, file: Path | None = None) -> IcebergIdentifier:
    """
    Parses SQL and returns IcebergIdentifier(catalog_name, schema_name, table_name).

    The statement is also checked against an allow-list (see `_check_table_ddl` / `_check_namespace_ddl`): schema
    files are executed by a local Spark session, so they may only declare objects, never run anything.
    file: the schema file, whose declared name is then checked too (`check_declared_name`).
    """
    _reject_lexer_differences(ddl_sql)
    sql_without_db_properties, db_properties = _split_namespace_properties(ddl_sql)
    parsed = _parse_single_statement(sql_without_db_properties)

    if not isinstance(parsed, exp.Create):
        if isinstance(parsed, exp.Command) and parsed.name.upper() == "CREATE":
            raise DisallowedDDLError(
                "Unsupported CREATE syntax: only plain CREATE DATABASE/SCHEMA and CREATE TABLE statements are allowed."
            )
        raise ValueError(f"Not a CREATE statement, but {type(parsed).__name__}.")

    # Before the name is read: sqlglot gives an index or a function a target node without name parts.
    if parsed.kind not in _SUPPORTED_KINDS:
        raise DisallowedDDLError(f"Unsupported object type: {parsed.kind}.")

    # Unwraps the Schema to get the Table if columns are present, otherwise keeps parsed.this
    target_node = parsed.this.this if isinstance(parsed.this, exp.Schema) else parsed.this

    name_parts = [p.name for p in target_node.parts]

    match parsed.kind:
        case "DATABASE" | "SCHEMA":
            schema_name = name_parts[-1]
            catalog_name = name_parts[-2] if len(name_parts) > 1 else None
            identifier = IcebergIdentifier(catalog_name, schema_name, None, IcebergSupportedObjectType.NAMESPACE)
            _reject_reserved_namespace("Database", name_parts, name_parts)
            if file is not None:
                check_declared_name(file, identifier.type, name_parts)
            reject_hidden_properties(identifier.type, identifier.fully_qualified_name, db_properties)
            _reject_catalog_managed_namespace_properties(db_properties, identifier)
            _check_namespace_ddl(parsed, identifier)
            return identifier
        case "TABLE":
            table_name = name_parts[-1]
            schema_name = name_parts[-2] if len(name_parts) > 1 else None
            catalog_name = name_parts[-3] if len(name_parts) > 2 else None
            identifier = IcebergIdentifier(catalog_name, schema_name, table_name, IcebergSupportedObjectType.TABLE)
            _reject_reserved_namespace("Table", name_parts, name_parts[:-1])
            if file is not None:
                check_declared_name(file, identifier.type, name_parts)
            reject_hidden_properties(identifier.type, identifier.fully_qualified_name, _key_value_properties(parsed))
            _reject_catalog_managed_table_clauses(parsed, identifier)
            _check_table_ddl(parsed, identifier)
            return identifier
        case _:
            raise AssertionError(f"{parsed.kind} is in _SUPPORTED_KINDS, but nothing handles it")


# Spark's CREATE DATABASE accepts both spellings of the property clause.
_NAMESPACE_PROPERTY_CLAUSES = frozenset({"DBPROPERTIES", "PROPERTIES"})
_NAMESPACE_KINDS = frozenset({TokenType.DATABASE, TokenType.SCHEMA})


def _split_namespace_properties(ddl_sql: str) -> tuple[str, dict[str, str]]:
    """
    sqlglot (read="spark") cannot parse `WITH DBPROPERTIES (...)` / `WITH PROPERTIES (...)` on CREATE DATABASE and
    falls back to an opaque exp.Command. Cut the clause out of the statement (by token offsets, so quotes, parentheses
    and comments inside it are handled by the tokenizer) and parse its key/value list on its own.

    Returns the statement without the clause and the declared properties ({} when there is no clause). Statements
    other than CREATE DATABASE/SCHEMA are returned unchanged.
    """
    try:
        tokens = Spark().tokenize(ddl_sql)
    except TokenError as e:  # such as a quote that is never closed
        raise _unparseable(e) from None
    if len(tokens) < 2 or tokens[0].token_type != TokenType.CREATE or tokens[1].token_type not in _NAMESPACE_KINDS:
        return ddl_sql, {}

    for i in range(len(tokens) - 2):
        with_, clause, l_paren = tokens[i], tokens[i + 1], tokens[i + 2]
        if (
            with_.token_type == TokenType.WITH
            and clause.text.upper() in _NAMESPACE_PROPERTY_CLAUSES
            and l_paren.token_type == TokenType.L_PAREN
        ):
            r_paren = _matching_r_paren(tokens, i + 2)
            if r_paren is None:
                raise ValueError(f"Unbalanced parentheses in the WITH {clause.text} clause (line {clause.line}).")
            properties_sql = ddl_sql[l_paren.start : r_paren.end + 1]
            # Blanks in place of the clause: the positions in a later error stay those of the file.
            blanks = re.sub(r"[^\n]", " ", ddl_sql[with_.start : r_paren.end + 1])
            remaining_sql = ddl_sql[: with_.start] + blanks + ddl_sql[r_paren.end + 1 :]
            return remaining_sql, _parse_property_list(properties_sql, clause)

    return ddl_sql, {}


def _matching_r_paren(tokens: list[Token], l_paren_index: int) -> Token | None:
    depth = 0
    for token in tokens[l_paren_index:]:
        if token.token_type == TokenType.L_PAREN:
            depth += 1
        elif token.token_type == TokenType.R_PAREN:
            depth -= 1
            if depth == 0:
                return token
    return None


def _parse_property_list(properties_sql: str, clause: Token) -> dict[str, str]:
    problem = f"Invalid WITH {clause.text} clause (line {clause.line}), expected ('key'='value', ...)."
    # Same key/value grammar as TBLPROPERTIES, so databases and tables accept the same property syntax.
    try:
        parsed = sqlglot.parse_one(f"CREATE TABLE _ TBLPROPERTIES {properties_sql}", read="spark")
    except Exception:  # any exception, for the reason given in _parse_single_statement
        raise DisallowedDDLError(problem) from None
    properties = parsed.args.get("properties")
    entries = properties.expressions if properties else []
    if not entries or not all(type(p) is exp.Property and _is_property_entry(p) for p in entries):
        raise DisallowedDDLError(problem)
    return _key_value_properties(parsed)


def _reject_reserved_namespace(kind: str, name_parts: list[str], namespace_parts: list[str]) -> None:
    # Every part, not only the database: Spark and PyIceberg read a first part that names no catalog as a namespace,
    # so a.b.t can be the table t in the nested namespace a.b.
    if any(is_reserved_namespace(part) for part in namespace_parts):
        raise ValueError(
            f"{kind} {'.'.join(name_parts)}: database names that start with '{RESERVED_NAMESPACE_PREFIX}' are "
            f"reserved for this tool, in any letter case; use another name."
        )


def _reject_catalog_managed_namespace_properties(properties: dict[str, str], identifier: IcebergIdentifier) -> None:
    """Spark sets the namespace owner itself and the catalog owns the 'exists' marker; neither can be declared."""
    reserved = sorted(k for k in properties if k.lower() in CATALOG_MANAGED_NAMESPACE_PROPERTIES)
    if reserved:
        raise ValueError(
            f"Database {identifier.fully_qualified_name}: DBPROPERTIES {reserved} are reserved and managed by the "
            f"catalog; remove them."
        )


def _reject_catalog_managed_table_clauses(parsed: exp.Create, identifier: IcebergIdentifier) -> None:
    """
    A table's location and owner are decided by the target catalog, not by the schema files: the tool never sends
    them to the target, so accepting them here would silently ignore what the developer wrote.
    """
    name = identifier.fully_qualified_name
    if parsed.find(exp.LocationProperty):
        raise ValueError(
            f"Table {name}: LOCATION is not supported on CREATE TABLE. Tables are created under their database's "
            f"location in the target catalog; set LOCATION on the CREATE DATABASE statement instead."
        )
    reserved = sorted(k for k in _key_value_properties(parsed) if k.lower() in CATALOG_MANAGED_TABLE_PROPERTIES)
    if reserved:
        raise ValueError(
            f"Table {name}: TBLPROPERTIES {reserved} are reserved and managed by the catalog; remove them. "
            f"To place tables in a specific location, set LOCATION on the CREATE DATABASE statement."
        )


def extract_declared_properties(ddl_sql: str) -> dict[str, str]:
    """Returns the TBLPROPERTIES of a CREATE TABLE exactly as written in the DDL."""
    return _key_value_properties(sqlglot.parse_one(ddl_sql, read="spark"))


def _key_value_properties(parsed: exp.Expression) -> dict[str, str]:
    # Only plain 'key'='value' entries: clauses such as LOCATION or USING are Property subclasses.
    return {
        _property_text(p.this): _property_text(p.args["value"])
        for p in parsed.find_all(exp.Property)
        if type(p) is exp.Property
    }


def _property_text(node: exp.Expression) -> str:
    # Spark stores keys and values as plain strings: an unquoted key such as write.format.default is a Dot of
    # identifiers, and a boolean value is stored as 'true'/'false'.
    if isinstance(node, exp.Dot):
        return ".".join(part.name for part in node.flatten())
    if isinstance(node, exp.Boolean):
        return "true" if node.this else "false"
    if isinstance(node, exp.Concat):
        return "".join(_property_text(part) for part in node.expressions)
    return node.name


# --- Allow-list -----------------------------------------------------------------------------------------------------
#
# Every DDL is executed by the local Spark session before anything is planned, and Spark will happily run a query
# (CREATE TABLE ... AS SELECT), read another table (LIKE) or open a connection (USING <provider> OPTIONS (...)) on the
# way. Schema files are a desired state, not a script: only the declarative subset below is accepted, node by node,
# and anything sqlglot cannot place in it is rejected rather than passed through.

# Create args that may be set. Everything else (AS <query>, OR REPLACE, CLONE, ...) is rejected.
_ALLOWED_CREATE_ARGS = frozenset({"this", "kind", "exists", "properties"})
_ALLOWED_TABLE_ARGS = frozenset({"this", "db", "catalog"})

# Iceberg partition transforms accepted by Spark's PARTITIONED BY, by name (sqlglot parses most as exp.Anonymous).
# Shared with the Spark-side check (local_catalog), so both accept the same transforms.
ICEBERG_PARTITION_TRANSFORMS = frozenset(
    {"identity", "bucket", "truncate", "years", "months", "days", "hours", "date_hour", "year", "month", "day", "hour"}
)
# Transforms sqlglot recognizes as typed nodes instead of exp.Anonymous.
_PARTITION_TRANSFORM_NODES = (
    exp.PartitionedByBucket,
    exp.PartitionByTruncate,
    exp.Year,
    exp.Month,
    exp.Day,
    exp.Hour,
)
# What a transform's arguments may be made of: a column reference and integer parameters (bucket count, width).
# TsOrDsToDate is how sqlglot represents the column inside year()/month()/day().
_PARTITION_ARGUMENT_NODES = (exp.Column, exp.Identifier, exp.TsOrDsToDate, exp.Literal)


# Spark continues a `--` comment onto the next line when the line ends with a backslash; sqlglot ends it at the
# newline. A string that sqlglot sees starting on that next line would be comment text to Spark, and its contents
# code. A false positive (the pattern inside a string literal) only rejects a harmless file.
_CONTINUED_LINE_COMMENT = re.compile(r"--[^\n]*\\\r?\n")


def _reject_lexer_differences(ddl_sql: str) -> None:
    """
    The allow-list checks how sqlglot reads a statement, but Spark executes the original text. Reject the inputs on
    which the two lexers are known to disagree. (The local Spark session also re-checks every statement with Spark's
    own parser before running it: `local_catalog.apply_declared_ddl_locally`.)
    """
    if (variable := ddl_sql.find("${")) >= 0:
        # Spark expands ${...} (including ${env:NAME} and ${system:prop}) before lexing, even inside string literals.
        # The local session turns substitution off; the text is rejected anyway so that no file depends on it.
        raise DisallowedDDLError(
            f"'${{' is not allowed in schema files (line {_line_of(ddl_sql, variable)}): Spark would treat it as a "
            "variable reference."
        )
    if comment := _CONTINUED_LINE_COMMENT.search(ddl_sql):
        raise DisallowedDDLError(
            f"A '--' comment ending with a backslash is not allowed (line {_line_of(ddl_sql, comment.start())}): Spark "
            "continues it onto the next line."
        )


def _line_of(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def _unparseable(error: Exception) -> DisallowedDDLError:
    """
    Only the position: the message of sqlglot quotes the statement, which can hold a secret. For the same reason, no
    error about a statement has its text, and the original exception is not chained.
    """
    line = col = None
    if details := getattr(error, "errors", None):  # ParseError
        line, col = details[0].get("line"), details[0].get("col")
    elif match := _TOKEN_ERROR_POSITION.search(str(error.__cause__ or "")):  # TokenError, about an open quote
        line, col = int(match[1]), int(match[2])
    position = f" at line {line}, column {col}" if isinstance(line, int) and isinstance(col, int) else ""
    return DisallowedDDLError(
        f"Could not parse DDL: syntax error{position}. Check the quotes, the parentheses and the commas."
    )


_TOKEN_ERROR_POSITION = re.compile(r"from (\d+):(\d+)\Z")


def _parse_single_statement(sql: str) -> exp.Expression:
    try:
        statements = [s for s in sqlglot.parse(sql, read="spark") if s is not None]
    except Exception as e:
        # What cannot be parsed cannot be checked, so it is not passed on to Spark either. Any exception: on some
        # malformed input, an older sqlglot fails with an IndexError (`map ( int` on 28.5) instead of a ParseError.
        raise _unparseable(e) from None
    if len(statements) != 1:
        raise DisallowedDDLError(f"Expected exactly one statement per schema file, found {len(statements)}.")
    return statements[0]


def _disallowed(identifier: IcebergIdentifier, what: str) -> DisallowedDDLError:
    kind = "Database" if identifier.type is IcebergSupportedObjectType.NAMESPACE else "Table"
    return DisallowedDDLError(
        f"{kind} {identifier.fully_qualified_name}: {what} is not allowed. Schema files may only declare Iceberg "
        f"databases and tables (columns, PARTITIONED BY transforms, COMMENT, LOCATION on databases, and "
        f"TBLPROPERTIES/DBPROPERTIES with literal values)."
    )


# The words that an error message may repeat from a refused clause.
_CLAUSE_WORDS = frozenset(
    "ALWAYS AS BUCKETS BY CHECK CLUSTER CLUSTERED COLLATE COLLATION COMMENT CONSTRAINT DEFAULT DELIMITED EXTERNAL "
    "FOREIGN FORMAT GENERATED IDENTITY KEY LIKE LOCATION OPTIONS PARTITIONED PRIMARY REFERENCES ROW SERDE SORTED "
    "STORED TBLPROPERTIES TEMPORARY UNIQUE USING WITH".split()
)


def _kind(node: exp.Expression | None) -> str:
    """Which syntax it is, for an error message. Never the rest of its text, which can hold a secret."""
    if isinstance(node, exp.Anonymous) and re.fullmatch(r"\w+", node.name):
        return f"{node.name}(...)"
    words = re.findall(r"\w+", node.sql(dialect="spark")) if node else []
    return " ".join(takewhile(_CLAUSE_WORDS.__contains__, words)) or type(node).__name__


def _column_name(column: exp.Expression) -> str:
    return column.this.name if isinstance(column.this, exp.Identifier) else "without a name"


def _check_create_args(parsed: exp.Create, identifier: IcebergIdentifier) -> None:
    if parsed.args.get("expression") is not None or parsed.find(exp.Query):
        raise _disallowed(identifier, "a query (AS SELECT ...)")
    if parsed.args.get("replace"):
        raise _disallowed(identifier, "CREATE OR REPLACE")
    extra = sorted(k for k, v in parsed.args.items() if v and k not in _ALLOWED_CREATE_ARGS)
    if extra:
        raise _disallowed(identifier, f"the clause(s) {extra}")


def _check_object_name(table: exp.Expression, identifier: IcebergIdentifier) -> None:
    if not isinstance(table, exp.Table):
        raise _disallowed(identifier, "this object name")
    set_args = {k for k, v in table.args.items() if v}
    if not set_args <= _ALLOWED_TABLE_ARGS or not all(isinstance(table.args[k], exp.Identifier) for k in set_args):
        raise _disallowed(identifier, "this object name")


def _properties(parsed: exp.Create) -> list[exp.Expression]:
    properties = parsed.args.get("properties")
    return list(properties.expressions) if properties else []


def _is_string_literal(node: exp.Expression | None) -> bool:
    """A string literal; Spark (and sqlglot) read adjacent ones, such as 'it''s', as one concatenated string."""
    if isinstance(node, exp.Concat):
        return bool(node.expressions) and all(_is_string_literal(e) for e in node.expressions)
    return isinstance(node, exp.Literal) and node.is_string


def _is_property_entry(prop: exp.Property) -> bool:
    """A 'key' = value entry: a quoted or dotted key, and a string, unsigned number or boolean value, as in Spark."""
    key, value = prop.this, prop.args.get("value")
    key_ok = (
        _is_string_literal(key)
        or isinstance(key, exp.Var | exp.Identifier)
        or (isinstance(key, exp.Dot) and all(isinstance(p, exp.Identifier | exp.Var) for p in key.flatten()))
    )
    return key_ok and (_is_string_literal(value) or isinstance(value, exp.Literal | exp.Boolean))


def _check_namespace_ddl(parsed: exp.Create, identifier: IcebergIdentifier) -> None:
    _check_create_args(parsed, identifier)
    _check_object_name(parsed.this, identifier)
    for prop in _properties(parsed):
        if isinstance(prop, exp.SchemaCommentProperty | exp.LocationProperty) and _is_string_literal(prop.this):
            continue
        raise _disallowed(identifier, f"the clause {_kind(prop)}")


def _check_table_ddl(parsed: exp.Create, identifier: IcebergIdentifier) -> None:
    _check_create_args(parsed, identifier)

    target = parsed.this
    if isinstance(target, exp.Schema):
        for column in target.expressions:
            _check_column(column, identifier)
        target = target.this
    _check_object_name(target, identifier)

    for prop in _properties(parsed):
        _check_table_property(prop, identifier)


def _check_column(column: exp.Expression, identifier: IcebergIdentifier) -> None:
    """A column (or struct field): a name, a data type, and optionally NOT NULL and a COMMENT."""
    if not isinstance(column, exp.ColumnDef) or not isinstance(column.this, exp.Identifier):
        raise _disallowed(identifier, f"the column definition {_kind(column)}")
    if not isinstance(column.args.get("kind"), exp.DataType):
        raise _disallowed(identifier, f"the column {_column_name(column)} (no data type)")
    extra = sorted(k for k, v in column.args.items() if v and k not in {"this", "kind", "constraints"})
    if extra:
        raise _disallowed(identifier, f"the column {_column_name(column)} with {extra}")

    for constraint in column.args.get("constraints") or []:
        kind = constraint.args.get("kind") if isinstance(constraint, exp.ColumnConstraint) else None
        if isinstance(kind, exp.NotNullColumnConstraint) and not kind.args.get("allow_null"):
            continue
        if isinstance(kind, exp.CommentColumnConstraint) and _is_string_literal(kind.this):
            continue
        raise _disallowed(identifier, f"the column constraint {_kind(kind)} on {_column_name(column)}")

    _check_data_type(column.args["kind"], identifier)


def _check_data_type(data_type: exp.DataType, identifier: IcebergIdentifier) -> None:
    for child in data_type.iter_expressions():
        if isinstance(child, exp.ColumnDef):  # STRUCT<name: type ...>
            _check_column(child, identifier)
        elif isinstance(child, exp.DataType):  # ARRAY<type>, MAP<type, type>
            _check_data_type(child, identifier)
        elif isinstance(child, exp.DataTypeParam) and isinstance(child.this, exp.Literal) and not child.this.is_string:
            continue  # DECIMAL(10, 2)
        else:
            raise _disallowed(identifier, f"the parameter {_kind(child)} of a data type")


def _check_table_property(prop: exp.Expression, identifier: IcebergIdentifier) -> None:
    if isinstance(prop, exp.FileFormatProperty):
        provider = prop.this
        if (
            not prop.args.get("hive_format")
            and isinstance(provider, exp.Var | exp.Identifier)
            and provider.name.lower() == "iceberg"
        ):
            return
        raise _disallowed(identifier, "this provider (only USING iceberg, or no USING clause)")
    if isinstance(prop, exp.SchemaCommentProperty) and _is_string_literal(prop.this):
        return
    if type(prop) is exp.Property and _is_property_entry(prop):
        return
    if isinstance(prop, exp.PartitionedByProperty) and isinstance(prop.this, exp.Schema):
        for field in prop.this.expressions:
            _check_partition_field(field, identifier)
        return
    raise _disallowed(identifier, f"the clause {_kind(prop)}")


def _check_partition_field(field: exp.Expression, identifier: IcebergIdentifier) -> None:
    """A column, or an Iceberg transform of a column such as days(ts) or bucket(16, id)."""
    if isinstance(field, exp.Identifier) or (isinstance(field, exp.Column) and isinstance(field.this, exp.Identifier)):
        return
    is_transform = isinstance(field, _PARTITION_TRANSFORM_NODES) or (
        isinstance(field, exp.Anonymous) and field.name.lower() in ICEBERG_PARTITION_TRANSFORMS
    )
    arguments = list(field.iter_expressions()) if is_transform else []
    if (
        is_transform
        and any(isinstance(a, exp.Column) for a in field.walk())
        and all(
            isinstance(a, _PARTITION_ARGUMENT_NODES) and not (isinstance(a, exp.Literal) and a.is_string)
            for argument in arguments
            for a in argument.walk()
        )
    ):
        return
    raise _disallowed(identifier, f"the partition field {_kind(field)}")


# --- Fragments ------------------------------------------------------------------------------------------------------
# The YAML format takes a column's type and a partition field as free SQL text. Each fragment is checked in a probe
# statement of its own, so it cannot close the clause it is rendered into and open another one.

_PROBE_IDENTIFIER = IcebergIdentifier(None, "yaml", "fragment", IcebergSupportedObjectType.TABLE)


def check_column_type(type_sql: str, context: str) -> None:
    """Raises DisallowedDDLError unless `type_sql` is exactly one data type, such as decimal(10, 2) or array<string>."""
    _check_fragment_text(type_sql, context, "column type")
    parsed = _parse_fragment(f"CREATE TABLE _probe (_c {type_sql})", context, "column type")
    columns = parsed.this.expressions if isinstance(parsed.this, exp.Schema) else []
    if (
        len(columns) != 1
        or not isinstance(columns[0], exp.ColumnDef)
        or columns[0].args.get("constraints")
        or parsed.args.get("properties")
    ):
        raise DisallowedDDLError(f"{context}: column type is not a single data type.")
    _check_fragment(lambda: _check_table_ddl(parsed, _PROBE_IDENTIFIER), context, "column type")


def check_partition_field(field_sql: str, context: str) -> None:
    """Raises DisallowedDDLError unless `field_sql` is one column or Iceberg transform, such as days(ts)."""
    what = "partition field"
    _check_fragment_text(field_sql, context, what)
    parsed = _parse_fragment(f"CREATE TABLE _probe (_c INT) PARTITIONED BY ({field_sql})", context, what)
    partitions = [p for p in _properties(parsed) if isinstance(p, exp.PartitionedByProperty)]
    fields = partitions[0].this.expressions if partitions and isinstance(partitions[0].this, exp.Schema) else []
    if len(_properties(parsed)) != 1 or len(fields) != 1:
        raise DisallowedDDLError(f"{context}: {what} is not a single column or partition transform.")
    _check_fragment(lambda: _check_table_ddl(parsed, _PROBE_IDENTIFIER), context, what)


def _check_fragment_text(fragment: str, context: str, what: str) -> None:
    """
    A probe statement only confines a fragment that cannot change how the text after it is read. A type or a
    partition field is one line of SQL without comments, so line breaks, comments and ${ are rejected outright.
    """
    if any(marker in fragment for marker in ("\r", "\n", "--", "/*", "${")):
        raise DisallowedDDLError(f"{context}: {what} must be a single line without comments.")
    try:
        tokens = Spark().tokenize(fragment)
    except TokenError:
        raise DisallowedDDLError(f"{context}: {what} could not be parsed.") from None
    if any(token.comments for token in tokens):
        raise DisallowedDDLError(f"{context}: {what} must be a single line without comments.")


def _parse_fragment(probe_sql: str, context: str, what: str) -> exp.Create:
    try:
        parsed = _parse_single_statement(probe_sql)
    except ValueError:
        raise DisallowedDDLError(f"{context}: {what} could not be parsed.") from None
    if not isinstance(parsed, exp.Create):
        raise DisallowedDDLError(f"{context}: {what} could not be parsed.")
    return parsed


def _check_fragment(check, context: str, what: str) -> None:
    try:
        check()
    except DisallowedDDLError:
        raise DisallowedDDLError(f"{context}: {what} is not allowed.") from None

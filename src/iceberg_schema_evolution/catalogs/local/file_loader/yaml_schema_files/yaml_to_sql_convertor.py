from dataclasses import dataclass
from typing import Any

from jinja2 import Environment, Template

from iceberg_schema_evolution.catalogs.local.file_loader.sql_schema_files.sql_parse import (
    DisallowedDDLError,
    check_column_type,
    check_partition_field,
    extract_iceberg_object_identifier,
)
from iceberg_schema_evolution.models import IcebergSupportedObjectType


def sql_string(value: Any) -> str:
    """A Spark SQL string literal. Spark reads backslash escapes inside quotes, so both ' and \\ are escaped."""
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def sql_identifier(value: Any) -> str:
    """A backtick-quoted Spark SQL identifier (a backtick inside it is doubled)."""
    return "`" + str(value).replace("`", "``") + "`"


# Every value is rendered through `sql_string` or `sql_identifier`, except a column's `type` and the `partitioning`
# entries, which are SQL by design and are checked on their own in `_check_fragments` before rendering.
_ENV = Environment(autoescape=False, keep_trailing_newline=True)
_ENV.filters["sql_string"] = sql_string
_ENV.filters["ident"] = sql_identifier


@dataclass(frozen=True)
class SQLTemplates:
    NAMESPACE_DDL_TEMPLATE: Template = _ENV.from_string("""
        CREATE DATABASE {{ database_name | ident }}
        {%- if comment %}
        COMMENT {{ comment | sql_string }}
        {%- endif %}
        {%- if location %}
        LOCATION {{ location | sql_string }}
        {%- endif %}
        {%- if properties %}
        WITH DBPROPERTIES (
            {% for key, value in properties.items() %}
            {{ key | sql_string }} = {{ value | sql_string }}{% if not loop.last %},{% endif %}
            {% endfor %}
        )
        {%- endif %}
        ;
        """)
    TABLE_DDL_TEMPLATE: Template = _ENV.from_string("""
        CREATE TABLE {{ database_name | ident }}.{{ table_name | ident }} (
            {% for col in columns %}
            {{ col.name | ident }} {{ col.type }}
            {%- if col.nullable is defined and col.nullable == false %} NOT NULL{% endif %}
            {%- if col.comment %} COMMENT {{ col.comment | sql_string }}{% endif %}
            {%- if not loop.last %},{% endif %}
            {% endfor %}
        )
        USING iceberg
        {% if partitioning %}
        PARTITIONED BY (
            {{ partitioning | join(', ') }}
        )
        {% endif %}
        {% if comment %}
        COMMENT {{ comment | sql_string }}
        {% endif %}
        {% if properties %}
        TBLPROPERTIES (
            {% for key, value in properties.items() %}
            {{ key | sql_string }} = {{ value | sql_string }}{% if not loop.last %},{% endif %}
            {% endfor %}
        )
        {% endif %}
        ;
        """)


def convert(parsed_yaml_content: dict, object_type: IcebergSupportedObjectType) -> str:
    """
    Renders a database or table YAML definition as a Spark SQL statement, and runs the result through the same
    allow-list as SQL schema files before it can reach Spark.
    """
    match object_type:
        case IcebergSupportedObjectType.NAMESPACE:
            sql = SQLTemplates.NAMESPACE_DDL_TEMPLATE.render(parsed_yaml_content)
        case IcebergSupportedObjectType.TABLE:
            _check_fragments(parsed_yaml_content)
            sql = SQLTemplates.TABLE_DDL_TEMPLATE.render(parsed_yaml_content)
        case _:
            raise ValueError(f"Unsupported object type: {object_type}")

    _check_rendered_sql(sql, parsed_yaml_content, object_type)
    return sql


def _object_name(parsed_yaml_content: dict) -> str:
    table = parsed_yaml_content.get("table_name")
    db = parsed_yaml_content.get("database_name")
    return f"Table {db}.{table}" if table else f"Database {db}"


def _check_fragments(parsed_yaml_content: dict) -> None:
    context = _object_name(parsed_yaml_content)
    if parsed_yaml_content.get("sort_order"):
        # Spark's CREATE TABLE has no WRITE ORDERED BY clause (it is an Iceberg ALTER TABLE extension), and the tool
        # never evolves a sort order, so there is no statement this could be rendered into.
        raise DisallowedDDLError(
            f"{context}: 'sort_order' is not supported: Spark cannot set a sort order in CREATE TABLE. Remove it."
        )
    for column in parsed_yaml_content.get("columns") or []:
        check_column_type(str(column.get("type", "")), f"{context}, column {column.get('name')}")
    for number, field in enumerate(parsed_yaml_content.get("partitioning") or [], start=1):
        check_partition_field(str(field), f"{context}, partitioning entry {number}")


def _check_rendered_sql(sql: str, parsed_yaml_content: dict, object_type: IcebergSupportedObjectType) -> None:
    identifier = extract_iceberg_object_identifier(sql)
    expected = (str(parsed_yaml_content.get("database_name")), parsed_yaml_content.get("table_name"))
    actual = (identifier.db, identifier.table)
    if object_type is IcebergSupportedObjectType.NAMESPACE:
        expected, actual = expected[:1], actual[:1]
    if actual != expected:
        raise DisallowedDDLError(
            f"{_object_name(parsed_yaml_content)}: the generated statement declares {identifier.fully_qualified_name} "
            f"instead."
        )

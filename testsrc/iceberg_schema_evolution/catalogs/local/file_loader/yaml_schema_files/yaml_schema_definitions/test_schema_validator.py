import pytest
import yaml

from iceberg_schema_evolution.catalogs.local.file_loader.yaml_schema_files.yaml_parse import InvalidYamlError
from iceberg_schema_evolution.catalogs.local.file_loader.yaml_schema_files.yaml_schema_definitions.schema_validator import (  # noqa: E501
    validate_yaml_schema,
)


def test_validate_database_happy_path():
    # given: A valid raw YAML string
    yaml_str = """
    kind: Database
    database_name: marketing_prod
    location: s3://my-datalake/marketing.db
    comment: "Primary marketing database"
    """

    # when: We parse it and validate
    parsed_content = yaml.safe_load(yaml_str)
    result = validate_yaml_schema(parsed_content)

    # then: Success
    assert result is None


def test_validate_table_happy_path():
    # given: A valid complex Table YAML
    yaml_str = """
    kind: Table
    database_name: marketing_prod
    table_name: clicks
    format: iceberg
    columns:
      - name: user_id
        type: bigint
        comment: "The unique user identifier"
      - name: click_ts
        type: timestamp
        nullable: false
    partitioning:
      - days(click_ts)
    """

    # when
    parsed_content = yaml.safe_load(yaml_str)
    result = validate_yaml_schema(parsed_content)

    # then
    assert result is None


def test_validate_database_fails_regex():
    # given: YAML with invalid uppercase database name
    yaml_str = """
    kind: Database
    database_name: Marketing_Prod_BAD
    location: s3://bucket
    """

    # when/then
    parsed_content = yaml.safe_load(yaml_str)
    with pytest.raises(InvalidYamlError) as excinfo:
        validate_yaml_schema(parsed_content)

    assert "$.database_name: does not match" in str(excinfo.value)


def test_validate_table_fails_missing_field():
    # given: YAML missing the required 'format' field
    yaml_str = """
    kind: Table
    database_name: marketing_prod
    table_name: bad_table
    columns:
      - name: id
        type: int
    """

    # when/then
    parsed_content = yaml.safe_load(yaml_str)
    with pytest.raises(InvalidYamlError) as excinfo:
        validate_yaml_schema(parsed_content)

    assert "'format' is a required property" in str(excinfo.value)


def test_validate_fails_extra_fields():
    # given: YAML with an unknown field 'cost_center'
    yaml_str = """
    kind: Database
    database_name: finance_db
    cost_center: "CC-123"
    """

    # when/then
    parsed_content = yaml.safe_load(yaml_str)
    with pytest.raises(InvalidYamlError) as excinfo:
        validate_yaml_schema(parsed_content)

    assert "'cost_center' was unexpected" in str(excinfo.value)


def test_validate_fails_wrong_kind_value():
    # given: 'kind' is 'database' (lowercase), but schema requires strict 'Database'
    yaml_str = """
    kind: database
    database_name: valid_name
    """

    # when/then
    parsed_content = yaml.safe_load(yaml_str)
    with pytest.raises(InvalidYamlError) as excinfo:
        validate_yaml_schema(parsed_content)

    assert "$.kind: must be 'Database'" in str(excinfo.value)


def test_validate_table_with_sort_order_and_properties():
    # given: A valid table with 'sort_order' and 'properties' map
    yaml_str = """
    kind: Table
    database_name: marketing_prod
    table_name: complex_table
    format: iceberg
    columns:
      - name: id
        type: int
    sort_order:
      - id ASC NULLS LAST
    properties:
      team: data_engineering
      retention_days: "365"
    """
    content = yaml.safe_load(yaml_str)

    # when/then: Should pass
    validate_yaml_schema(content)


def test_validate_database_with_properties():
    # given: A valid database with a 'properties' map
    yaml_str = """
    kind: Database
    database_name: marketing_prod
    properties:
      business_unit: marketing
      cost_center: "1234"
    """
    content = yaml.safe_load(yaml_str)

    # when/then: Should pass
    validate_yaml_schema(content)


def test_validate_table_fails_invalid_sort_order_type():
    # given: 'sort_order' should be an array of strings, not a single string
    yaml_str = """
    kind: Table
    database_name: db
    table_name: tbl
    format: iceberg
    columns: [{name: id, type: int}]
    sort_order: "id ASC"
    """
    content = yaml.safe_load(yaml_str)

    # when/then
    with pytest.raises(InvalidYamlError) as exc:
        validate_yaml_schema(content)
    assert "$.sort_order: must be of type 'array'. The value is not shown." in str(exc.value)


def test_validate_column_fails_missing_type():
    # given: A column missing the required 'type' field
    yaml_str = """
    kind: Table
    database_name: db
    table_name: tbl
    format: iceberg
    columns:
      - name: user_id
        # type is missing!
    """
    content = yaml.safe_load(yaml_str)

    # when/then
    with pytest.raises(InvalidYamlError) as exc:
        validate_yaml_schema(content)
    assert "'type' is a required property" in str(exc.value)


def test_validate_column_fails_invalid_nullable_type():
    # given: 'nullable' must be boolean, but we provide a string
    yaml_str = """
    kind: Table
    database_name: db
    table_name: tbl
    format: iceberg
    columns:
      - name: user_id
        type: int
        nullable: "yes"
    """
    content = yaml.safe_load(yaml_str)

    # when/then
    with pytest.raises(InvalidYamlError) as exc:
        validate_yaml_schema(content)
    assert "$.columns[0].nullable: must be of type 'boolean'" in str(exc.value)


def test_validate_properties_fails_invalid_type():
    # given: 'properties' must be an object (dict), not a list
    yaml_str = """
    kind: Database
    database_name: marketing_prod
    properties:
      - owner=me
    """
    content = yaml.safe_load(yaml_str)

    # when/then
    with pytest.raises(InvalidYamlError) as exc:
        validate_yaml_schema(content)
    assert "$.properties: must be of type 'object'" in str(exc.value)


def test_validate_table_fails_on_top_level_location():
    # given: a table-level location, which the tool cannot honour on the target
    yaml_str = """
    kind: Table
    database_name: sales
    table_name: orders
    format: iceberg
    location: s3://bucket/sales/orders
    columns:
      - name: id
        type: bigint
    """

    # then
    with pytest.raises(InvalidYamlError, match="'location' was unexpected"):
        validate_yaml_schema(yaml.safe_load(yaml_str))


@pytest.mark.parametrize("prop", ["location", "owner", "Owner"])
def test_validate_table_fails_on_reserved_properties(prop):
    # given
    yaml_str = f"""
    kind: Table
    database_name: sales
    table_name: orders
    format: iceberg
    columns:
      - name: id
        type: bigint
    properties:
      {prop}: x
      custom: y
    """

    # then
    with pytest.raises(ValueError, match=rf"sales\.orders: properties \['{prop}'\] are reserved"):
        validate_yaml_schema(yaml.safe_load(yaml_str))


@pytest.mark.parametrize("prop", ["owner", "exists", "OWNER"])
def test_validate_database_fails_on_reserved_properties(prop):
    # given
    yaml_str = f"""
    kind: Database
    database_name: sales
    location: s3://bucket/sales
    properties:
      {prop}: x
    """

    # then
    with pytest.raises(ValueError, match=rf"Database sales: properties \['{prop}'\] are reserved"):
        validate_yaml_schema(yaml.safe_load(yaml_str))


def _table_yaml(**overrides) -> dict:
    return {
        "kind": "Table",
        "database_name": "marketing",
        "table_name": "events",
        "format": "iceberg",
        "columns": [{"name": "id", "type": "int"}],
    } | overrides


@pytest.mark.parametrize(
    "content",
    [
        _table_yaml(database_name="marketing; DROP"),
        _table_yaml(database_name="Marketing"),
        _table_yaml(table_name="events` AS SELECT 1 --"),
        _table_yaml(table_name="my.events"),
        _table_yaml(columns=[{"name": "id int, other", "type": "int"}]),
        _table_yaml(columns=[{"name": "", "type": "int"}]),
    ],
)
def test_validate_table_rejects_names_outside_the_identifier_pattern(content):
    with pytest.raises(InvalidYamlError, match="does not match"):
        validate_yaml_schema(content)


@pytest.mark.parametrize(
    "content",
    [
        # `$` in a pattern also matches before a trailing newline, so line breaks are excluded separately
        _table_yaml(database_name="marketing\n"),
        _table_yaml(table_name="events\n"),
        _table_yaml(columns=[{"name": "id\n", "type": "int"}]),
        _table_yaml(columns=[{"name": "id", "type": "int\n"}]),
        _table_yaml(columns=[{"name": "id", "type": "int\r"}]),
        _table_yaml(partitioning=["id\n"]),
        {"kind": "Database", "database_name": "marketing\n"},
    ],
)
def test_validate_rejects_line_breaks_in_names_types_and_partitions(content):
    with pytest.raises(InvalidYamlError, match="must not hold a line break"):
        validate_yaml_schema(content)


def test_validate_table_accepts_comment_and_mixed_case_names():
    validate_yaml_schema(_table_yaml(table_name="Events_2024", comment="customer's events"))


@pytest.mark.parametrize("db", ["_schema_evolution", "_schema_evolution_lock"])
def test_validate_fails_on_a_reserved_database_name(db):
    with pytest.raises(ValueError, match=rf"^Database {db}: database names .* are reserved"):
        validate_yaml_schema({"kind": "Database", "database_name": db})
    with pytest.raises(ValueError, match=rf"^Table {db}\.events: database names .* are reserved"):
        validate_yaml_schema(_table_yaml(database_name=db))


@pytest.mark.parametrize("db", ["schema_evolution", "my_schema_evolution", "__schema_evolution"])
def test_validate_accepts_a_similar_database_name(db):
    validate_yaml_schema({"kind": "Database", "database_name": db})
    validate_yaml_schema(_table_yaml(database_name=db))

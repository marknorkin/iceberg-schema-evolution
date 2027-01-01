import yaml

from iceberg_schema_evolution.models import IcebergIdentifier, IcebergSupportedObjectType


class InvalidYamlError(ValueError):
    """A YAML schema file that cannot be parsed, or that is not a valid definition. The message quotes no value."""


def parse_yaml(raw_content: str) -> dict:
    """The errors of PyYAML quote the file, which can hold a secret: only their type and position are kept."""
    try:
        content = yaml.safe_load(raw_content)
    except (yaml.YAMLError, ValueError, RecursionError) as e:  # ValueError: such as a date that does not exist
        mark = getattr(e, "problem_mark", None)
        position = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise InvalidYamlError(
            f"Could not parse YAML: {type(e).__name__}{position}. Check the indentation, the quotes and the colons."
        ) from None
    if not isinstance(content, dict):
        raise InvalidYamlError("The file must hold one mapping with 'kind' and 'database_name'.")
    return content


def extract_iceberg_object_identifier(parsed_yaml_content: dict) -> IcebergIdentifier:
    kind = parsed_yaml_content.get("kind")

    if not kind:
        raise ValueError("Unsupported object type: 'kind' is missing.")

    match kind.upper():
        case "DATABASE":
            return IcebergIdentifier(
                None, parsed_yaml_content.get("database_name"), None, IcebergSupportedObjectType.NAMESPACE
            )
        case "TABLE":
            return IcebergIdentifier(
                None,
                parsed_yaml_content.get("database_name"),
                parsed_yaml_content.get("table_name"),
                IcebergSupportedObjectType.TABLE,
            )
        case _:
            raise ValueError("Unsupported object type: 'kind' must be Database or Table.")

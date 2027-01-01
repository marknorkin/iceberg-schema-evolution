"""
Keeps hidden property values (models.is_hidden_property) out of error messages, tracebacks, warnings and logs.

The plan file and the report leave these properties out themselves. This module covers text that other libraries write:
- a value that the tool has read (remember_hidden_values) is replaced wherever it appears;
- a few known messages quote a class name or a statement that the tool has not read yet. Only these are changed, so
  every other message of the same library stays as it is.
"""

import logging
import re
import traceback
import warnings
from collections.abc import Mapping
from urllib.parse import unquote, urlsplit

from pydantic import ValidationError

from iceberg_schema_evolution.models import is_hidden_property, is_refused_table_property

NOT_SHOWN = "<not shown>"

# Shorter values and these words are too common in ordinary text to replace them.
_MIN_LENGTH = 4
_COMMON_VALUES = frozenset({"true", "false", "none", "null"})

_known_values: set[str] = set()

# Messages of PyIceberg about the classes in the refused properties, and of sqlglot about a statement it cannot parse.
_QUOTING_MESSAGES = (
    re.compile(r"((?:Loaded|Could not initialize) (?:FileIO|LocationProvider|S3 retry strategy): ).*"),
    re.compile(r"(should be full path \([^)]*\), got: ).*"),
    re.compile(r"()'.*'(?= contains unsupported syntax\. Falling back to parsing as a 'Command')", re.DOTALL),
)

# The end of a Spark setting for the local catalog that becomes a property of each new table.
_TABLE_PROPERTY_CONF = re.compile(r"\.table-(?:default|override)\.(.+)\Z")


def remember_hidden_values(properties: Mapping[str, str]) -> None:
    """Call it with the properties of each object that the tool reads, before anything can print them."""
    for key, value in properties.items():
        if not is_hidden_property(key) or not isinstance(value, str):
            continue
        parts = [value, *_passwords(value)]
        if is_refused_table_property(key) and "://" not in value and not value.startswith("pyiceberg."):
            parts += value.rpartition(".")[::2]  # Python's import errors name the module and the class separately
        _known_values.update(p for p in parts if len(p) >= _MIN_LENGTH and p.lower() not in _COMMON_VALUES)


def remember_hidden_spark_conf(conf: Mapping[str, str]) -> None:
    remember_hidden_values(
        {(match[1] if (match := _TABLE_PROPERTY_CONF.search(key)) else key): value for key, value in conf.items()}
    )


def forget_hidden_values() -> None:
    _known_values.clear()


def redact(text: str) -> str:
    for pattern in _QUOTING_MESSAGES:
        text = pattern.sub(rf"\g<1>{NOT_SHOWN}", text)
    # The longest first: one value can be a part of another one.
    for value in sorted(_known_values, key=len, reverse=True):
        text = text.replace(value, NOT_SHOWN)
    return text


def error_text(error: BaseException) -> str:
    """str(error) without hidden values. A Pydantic error quotes its input, such as the metadata of a table."""
    if isinstance(error, ValidationError):
        return f"{error.error_count()} validation errors for {error.title}. The invalid values are not shown."
    return redact(str(error))


def error_traceback(error: BaseException) -> str:
    """Like traceback.format_exc(), with error_text for each exception in the chain."""
    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        frames = "".join(traceback.format_tb(current.__traceback__))
        parts.append(
            f"Traceback (most recent call last):\n{redact(frames)}{type(current).__qualname__}: {error_text(current)}\n"
        )
        if current.__cause__ is not None:
            parts.append("\nThe above exception was the direct cause of the following exception:\n\n")
            current = current.__cause__
        elif current.__context__ is not None and not current.__suppress_context__:
            parts.append("\nDuring handling of the above exception, another exception occurred:\n\n")
            current = current.__context__
        else:
            current = None
    if parts[-1].startswith("\n"):  # a cycle in the chain
        parts.pop()
    return "".join(reversed(parts))


class HideQuotedInput(logging.Filter):
    """Changes only the known messages above. Their traceback quotes the same input, so it goes too."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if any(pattern.search(message) for pattern in _QUOTING_MESSAGES):
            record.msg, record.args = redact(message), None
            record.exc_info = record.exc_text = None
        return True


def install_warning_redaction() -> None:
    """Warnings go to stderr as before, through redact. Filters and other handlers of warnings keep working."""
    show = warnings.showwarning
    if getattr(show, "redacts", False):
        return

    def showwarning(message, category, filename, lineno, file=None, line=None):
        shown = redact(str(message))
        show(message if shown == str(message) else category(shown), category, filename, lineno, file, line)

    showwarning.redacts = True
    warnings.showwarning = showwarning


def _passwords(value: str) -> list[str]:
    try:
        password = urlsplit(value).password
    except ValueError:
        return []
    return [password, unquote(password)] if password else []

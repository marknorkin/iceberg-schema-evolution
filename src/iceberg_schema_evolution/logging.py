import logging

from rich.console import Console
from rich.logging import RichHandler

from iceberg_schema_evolution.display import visible
from iceberg_schema_evolution.sensitive import HideQuotedInput, install_warning_redaction, redact

# Create a SINGLE shared console instance
# record=True allows you to export the run to HTML/Text later.
# emoji=False: no literal string uses :code: emoji (they use the characters), so a ":white_check_mark:" in data stays
# text instead of putting a check mark next to anything.
console = Console(record=True, emoji=False)


class _VisibleFormatter(logging.Formatter):
    """Log messages interpolate data (paths, names, exception text): control characters are shown, not acted on.
    Hidden property values are left out."""

    def format(self, record: logging.LogRecord) -> str:
        return visible(redact(super().format(record)), multiline=True)

    def formatMessage(self, record: logging.LogRecord) -> str:  # RichHandler's path for records with a traceback
        return visible(redact(super().formatMessage(record)), multiline=True)


def setup_logging(log_level: str = "INFO"):
    """
    Configures the root logger to output to the shared Rich console.
    """
    # Prevent duplicate handlers if function is called twice
    logging.getLogger().handlers.clear()

    base_level = getattr(logging, log_level.upper(), logging.INFO)

    handler = RichHandler(
        console=console,  # pass the shared console here
        # Plain tracebacks: they go through the formatter below, which makes control characters in an exception's
        # text visible. Rich's own traceback rendering would print that text unfiltered.
        rich_tracebacks=False,
        show_path=False,
        # No markup: log messages interpolate data (paths, names, exception text), which must print as is.
        markup=False,
    )
    handler.setFormatter(_VisibleFormatter("%(message)s", datefmt="[%X]"))
    handler.addFilter(HideQuotedInput())
    install_warning_redaction()
    logging.basicConfig(level=base_level, handlers=[handler])

    # Silence chatty libraries
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("py4j").setLevel(logging.WARNING)

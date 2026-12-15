import logging

from rich.console import Console
from rich.logging import RichHandler

# Create a SINGLE shared console instance
# record=True allows you to export the run to HTML/Text later
console = Console(record=True)


def setup_logging(log_level: str = "INFO"):
    """
    Configures the root logger to output to the shared Rich console.
    """
    # Prevent duplicate handlers if function is called twice
    logging.getLogger().handlers.clear()

    base_level = getattr(logging, log_level.upper(), logging.INFO)

    logging.basicConfig(
        level=base_level,
        format="%(message)s",
        datefmt="[%X]",
        handlers=[
            RichHandler(
                console=console,  # pass the shared console here
                rich_tracebacks=True,
                show_path=False,
                # No markup: log messages interpolate data (paths, names, exception text), which must print as is.
                markup=False,
            )
        ],
    )

    # Silence chatty libraries
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("py4j").setLevel(logging.WARNING)

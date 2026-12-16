import io
import logging
from unittest.mock import MagicMock, patch

# Import your function
from iceberg_schema_evolution.logging import setup_logging
from testsrc.iceberg_schema_evolution.conftest import quiet_background_loggers


def test_setup_logging_defaults():
    """Test that default settings apply correctly."""
    with patch("logging.basicConfig") as mock_basic_config, patch("logging.getLogger") as mock_get_logger:
        # Setup mocks
        root_logger_mock = MagicMock()
        mock_get_logger.return_value = root_logger_mock

        # 1. Run the function
        setup_logging()

        # 2. Assert handlers were cleared
        root_logger_mock.handlers.clear.assert_called_once()

        # 3. Assert basicConfig called with INFO level
        mock_basic_config.assert_called_once()
        args, kwargs = mock_basic_config.call_args
        assert kwargs["level"] == logging.INFO

        # 4. Assert handlers were added
        assert "handlers" in kwargs
        # Check that one of the handlers is a RichHandler
        # (You can inspect the class name without importing Rich if needed)
        assert kwargs["handlers"][0].__class__.__name__ == "RichHandler"


def test_setup_logging_custom_level():
    """Test that passing 'DEBUG' works."""
    with patch("logging.basicConfig") as mock_basic_config:
        setup_logging("DEBUG")

        _, kwargs = mock_basic_config.call_args
        assert kwargs["level"] == logging.DEBUG


def test_setup_logging_invalid_level_defaults_to_info():
    """Test that garbage input doesn't crash the app."""
    with patch("logging.basicConfig") as mock_basic_config:
        # Pass a nonsense string
        setup_logging("SUPER_LOUD")

        # getattr(..., "SUPER_LOUD", logging.INFO) should default to INFO
        _, kwargs = mock_basic_config.call_args
        assert kwargs["level"] == logging.INFO


def test_suite_never_runs_live_logging(pytestconfig):
    """Guards the test setup, not the app: live logging suspends/resumes output capture from the logging thread,
    and py4j's finalizer thread logs every collected Java object. Both together corrupted capsys and crashed
    xdist workers ("worker finished while running a test"); see the comments in pyproject.toml and conftest.py."""
    assert not pytestconfig.getini("log_cli")


def test_conftest_quiets_py4j(monkeypatch):
    # Reset first: setup_logging (called by the tests above) also sets py4j to WARNING and never resets it.
    py4j = logging.getLogger("py4j")
    monkeypatch.setattr(py4j, "level", logging.NOTSET)
    quiet_background_loggers()
    assert py4j.getEffectiveLevel() >= logging.WARNING


def test_log_messages_are_not_rich_markup():
    """The handler setup_logging installs prints a message with markup in it as is (data, not styling)."""
    from rich.console import Console

    from iceberg_schema_evolution import logging as tool_logging

    out = Console(record=True, width=200, file=io.StringIO())
    # Only the handler is used, on a private logger: the root logger (and pytest's capture on it) stays untouched.
    with patch.object(tool_logging, "console", out), patch("logging.basicConfig") as basic_config:
        setup_logging()
    (handler,) = basic_config.call_args.kwargs["handlers"]
    logger = logging.getLogger("iceberg_schema_evolution.test.markup_check")
    logger.propagate = False
    logger.addHandler(handler)
    try:
        logger.warning("Loaded [bold red]FAKE[/bold red] from '[link=x]y[/link]'")
    finally:
        logger.removeHandler(handler)

    assert "Loaded [bold red]FAKE[/bold red] from '[link=x]y[/link]'" in out.export_text()


def _emit_through_tool_handler(emit) -> str:
    from rich.console import Console

    from iceberg_schema_evolution import logging as tool_logging

    out = Console(record=True, width=200, file=io.StringIO())
    with patch.object(tool_logging, "console", out), patch("logging.basicConfig") as basic_config:
        setup_logging()
    (handler,) = basic_config.call_args.kwargs["handlers"]
    logger = logging.getLogger("iceberg_schema_evolution.test.control_check")
    logger.propagate = False
    logger.addHandler(handler)
    try:
        emit(logger)
    finally:
        logger.removeHandler(handler)
    return out.export_text()


def test_log_messages_show_control_characters():
    text = _emit_through_tool_handler(lambda log: log.warning("Loaded %s", "x\x1b[2K:white_check_mark:"))

    assert "Loaded x\\x1b[2K:white_check_mark:" in text
    assert "\x1b" not in text


def test_log_messages_with_a_traceback_show_control_characters():
    def emit(log):
        try:
            raise ValueError("boom")
        except ValueError:
            log.exception("Failed on %s", "t\x1b[2K")

    text = _emit_through_tool_handler(emit)

    assert "Failed on t\\x1b[2K" in text
    assert "\x1b" not in text


def test_exception_text_in_a_logged_traceback_shows_control_characters():
    """The exception's own text, not only the message: ESC c (RIS) resets and clears the whole terminal."""

    def emit(log):
        try:
            raise ValueError("x\x1bc and \x1b]0;title\x07")
        except ValueError:
            log.exception("Failed")

    text = _emit_through_tool_handler(emit)

    assert "ValueError: x\\x1bc and \\x1b]0;title\\x07" in text
    assert "\x1b" not in text
    assert "\x07" not in text

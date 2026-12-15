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

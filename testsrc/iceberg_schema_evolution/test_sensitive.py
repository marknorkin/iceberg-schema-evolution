import logging
import subprocess
import sys
import warnings

import pytest
from pydantic import BaseModel, ValidationError

from iceberg_schema_evolution import sensitive
from iceberg_schema_evolution.sensitive import error_text, error_traceback, redact, remember_hidden_values

SECRET = "sentinel-4711"


@pytest.fixture(autouse=True)
def no_values():
    sensitive.forget_hidden_values()
    yield
    sensitive.forget_hidden_values()


def test_only_the_values_of_hidden_properties_are_replaced():
    remember_hidden_values({"demo.password": SECRET, "team": "analytics", "short.token": "abc", "use.token": "true"})

    text = redact(f"{SECRET} of analytics, abc is true")

    assert text == "<not shown> of analytics, abc is true"


def test_the_password_in_a_url_is_replaced_also_when_it_is_decoded():
    remember_hidden_values({"s3.proxy-uri": "http://user:p%40ss-4711@proxy:3128"})
    assert redact("a http://user:p%40ss-4711@proxy:3128 b p%40ss-4711 c p@ss-4711") == (
        "a <not shown> b <not shown> c <not shown>"
    )


def test_the_longest_value_is_replaced_first():
    remember_hidden_values({"a.token": "abcd", "b.token": "abcdefgh"})
    assert redact("abcdefgh") == "<not shown>"


def test_the_module_and_the_class_of_a_refused_property_are_replaced():
    remember_hidden_values({"py-io-impl": f"{SECRET}.module.Loader"})
    assert SECRET not in redact(f"No module named '{SECRET}.module'") and "Loader" not in redact("no Loader")


def test_a_built_in_class_does_not_hide_the_name_of_pyiceberg():
    remember_hidden_values({"py-io-impl": "pyiceberg.io.pyarrow.PyArrowFileIO"})
    assert redact("pyiceberg.io.pyarrow failed") == "pyiceberg.io.pyarrow failed"


def test_table_defaults_of_the_spark_configuration_are_remembered():
    sensitive.remember_hidden_spark_conf(
        {
            "spark.sql.catalog.local_iceberg.table-default.s3.proxy-uri": f"http://u:{SECRET}@proxy",
            "spark.driver.memory": "sentinel-2g",
        }
    )
    assert redact(f"{SECRET} sentinel-2g") == "<not shown> sentinel-2g"


def test_the_traceback_keeps_the_chain_without_the_values():
    remember_hidden_values({"demo.password": SECRET})
    try:
        try:
            try:
                raise KeyError(SECRET)
            except KeyError as e:
                raise ValueError(f"cause {SECRET}") from e
        except ValueError:
            raise RuntimeError(f"outer {SECRET}")
    except RuntimeError as e:
        text = error_traceback(e)

    assert SECRET not in text
    assert text.index("KeyError") < text.index("ValueError: cause") < text.index("RuntimeError: outer <not shown>")
    assert "direct cause" in text and "During handling" in text and "test_sensitive.py" in text


def test_a_hidden_context_stays_hidden_and_a_cycle_ends():
    a, b = ValueError("a"), ValueError("b")
    a.__cause__, b.__cause__ = b, a
    assert error_traceback(a).count("ValueError") == 2

    c = ValueError("c")
    c.__context__, c.__suppress_context__ = ValueError(SECRET), True
    assert SECRET not in error_traceback(c)


def test_a_validation_error_does_not_quote_its_input():
    class Model(BaseModel):
        number: int

    with pytest.raises(ValidationError) as e:
        Model(number=SECRET)
    assert error_text(e.value) == "1 validation errors for Model. The invalid values are not shown."


QUOTING = [
    f"Loaded FileIO: {SECRET}.Class",
    f"Could not initialize FileIO: {SECRET}.Class",
    f"Loaded LocationProvider: {SECRET}.Class",
    f"py-io-impl should be full path (module.CustomFileIO), got: {SECRET}",
    f"'CREATE x {SECRET}\n{SECRET}' contains unsupported syntax. Falling back to parsing as a 'Command'.",
]


@pytest.mark.parametrize("message", QUOTING)
def test_known_messages_that_quote_input_lose_the_quote(message):
    assert SECRET not in redact(message) and "<not shown>" in redact(message)


RUN = f"""
import logging, sys, warnings
from iceberg_schema_evolution.logging import setup_logging
from iceberg_schema_evolution.sensitive import remember_hidden_values
setup_logging("DEBUG")
remember_hidden_values({{"demo.password": "{SECRET}"}})
library = logging.getLogger("pyiceberg.io")
library.warning("Loaded FileIO: unknown-4711.Class")
library.debug("ordinary diagnostics about %s", "{SECRET}")
logging.getLogger("other").info("unrelated third-party line")
try:
    raise ValueError("{SECRET}")
except ValueError:
    library.exception("failed")
warnings.warn("careful with {SECRET}", UserWarning)
warnings.warn("ordinary warning", UserWarning)
"""


def test_logs_and_warnings_of_a_process_hold_no_value_and_keep_the_rest():
    result = subprocess.run([sys.executable, "-c", RUN], capture_output=True, text=True, check=True)
    text = result.stdout + result.stderr

    assert SECRET not in text and "unknown-4711" not in text
    for kept in ("Loaded FileIO: <not shown>", "ordinary diagnostics about <not shown>", "third-party line"):
        assert kept in " ".join(text.split())
    assert "Traceback" in text and "UserWarning: careful with <not shown>" in result.stderr
    assert "UserWarning: ordinary warning" in result.stderr


def test_warning_redaction_is_installed_once_and_can_be_recorded():
    with warnings.catch_warnings():
        sensitive.install_warning_redaction()
        first = warnings.showwarning
        sensitive.install_warning_redaction()
        assert warnings.showwarning is first
    with pytest.warns(UserWarning, match="still raised"):
        warnings.warn("still raised", UserWarning, stacklevel=1)


def test_the_filter_does_not_change_an_ordinary_record():
    record = logging.LogRecord("x", logging.INFO, "f", 1, "value %s", ("a",), None)
    assert sensitive.HideQuotedInput().filter(record)
    assert (record.msg, record.args) == ("value %s", ("a",))

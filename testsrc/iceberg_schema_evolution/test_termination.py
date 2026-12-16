import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from iceberg_schema_evolution import termination


def test_sigterm_unwinds_and_the_previous_handler_comes_back():
    before = signal.getsignal(signal.SIGTERM)
    with termination.sigterm_unwinds():
        with pytest.raises(SystemExit) as exit_info:
            signal.raise_signal(signal.SIGTERM)
        assert exit_info.value.code == 143
        assert termination.received() == signal.SIGTERM
    assert signal.getsignal(signal.SIGTERM) is before


def test_sigterm_unwinds_starts_each_run_without_a_received_signal():
    with termination.sigterm_unwinds(), pytest.raises(SystemExit):
        signal.raise_signal(signal.SIGTERM)
    with termination.sigterm_unwinds():
        assert termination.received() is None


def test_sigterm_unwinds_does_nothing_outside_the_main_thread():
    before = signal.getsignal(signal.SIGTERM)
    errors = []

    def run():
        try:
            with termination.sigterm_unwinds():
                assert signal.getsignal(signal.SIGTERM) is before
        except BaseException as e:  # reported to the main thread
            errors.append(e)

    worker = threading.Thread(target=run)
    worker.start()
    worker.join()
    assert errors == []


def test_deferred_acts_on_the_signal_when_the_block_is_done():
    steps = []
    with termination.sigterm_unwinds(), pytest.raises(SystemExit) as exit_info:
        with termination.deferred():
            signal.raise_signal(signal.SIGTERM)
            steps.append("finished the step")  # not cut short
            with termination.deferred():  # nested: still held until the outermost block ends
                pass
            steps.append("after the inner block")
    assert steps == ["finished the step", "after the inner block"]
    assert exit_info.value.code == 143


def test_deferred_without_a_signal_changes_nothing():
    with termination.sigterm_unwinds():
        with termination.deferred():
            pass
        assert termination.received() is None


def test_deferred_signal_replaces_an_error_from_the_block():
    with termination.sigterm_unwinds(), pytest.raises(SystemExit) as exit_info, termination.deferred():
        signal.raise_signal(signal.SIGTERM)
        raise RuntimeError("the step failed too")
    assert isinstance(exit_info.value.__context__, RuntimeError)


_SIGTERM_SCRIPT = """
import time
from iceberg_schema_evolution import termination
from iceberg_schema_evolution.catalogs.local.config import local_run_dir

with termination.sigterm_unwinds(), local_run_dir() as run_dir:
    run_dir.sqlite_db.write_bytes(b"desired state")
    print(run_dir.root, flush=True)
    time.sleep(60)
"""


def test_sigterm_removes_the_run_dir():
    """What docker stop, Kubernetes and CI cancellation do to a real run: exit 143, and nothing left behind."""
    proc = subprocess.Popen(
        [sys.executable, "-c", _SIGTERM_SCRIPT], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    try:
        run_dir = Path(proc.stdout.readline().strip())
        assert run_dir.is_dir()
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=30) == 143, proc.stderr.read()
    finally:
        proc.kill()
        proc.wait()
    assert not run_dir.exists()

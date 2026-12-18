"""
Stopping a run on SIGTERM (docker stop, Kubernetes, timeout, CI cancellation) the way it stops on an error or Ctrl-C:
the stack unwinds, so the Spark session stops and the private run dir is removed. Python's default SIGTERM action ends
the process without running any finally block.

Some steps must not be cut short: if SystemExit unwinds through PySpark's gateway launch, PySpark removes the dir the
half-started JVM is about to write its connection file to, and that JVM, which does not watch its parent yet, outlives
the CLI. Such a step runs inside deferred(): the signal is recorded and acted on when the step has finished.
"""

import signal
from collections.abc import Generator
from contextlib import contextmanager

_received: int | None = None  # the signal that asked this run to stop, once one has
_deferring = 0  # depth of deferred() blocks
_pending: int | None = None  # a signal received inside deferred(), not acted on yet


def exit_code(signum: int) -> int:
    """The shell convention for a process ended by a signal: 128 + its number (143 for SIGTERM)."""
    return 128 + signum


def received() -> int | None:
    """The signal that asked this run to stop, if any: then an error that follows is a consequence, not the cause."""
    return _received


@contextmanager
def sigterm_unwinds() -> Generator[None, None, None]:
    """
    Turns SIGTERM into SystemExit(143) while the block runs, and puts the previous handler back afterwards (main() is
    also called in-process, by the tests). Only the main thread can set a handler; elsewhere this does nothing.
    """
    global _received, _pending
    _received = _pending = None
    try:
        previous = signal.signal(signal.SIGTERM, _on_signal)
    except ValueError:
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _on_signal(signum, _frame):
    global _received, _pending
    _received = signum
    if _deferring:
        _pending = signum
        return
    raise SystemExit(exit_code(signum))


@contextmanager
def deferred() -> Generator[None, None, None]:
    """
    Holds back the SystemExit of a termination signal until the block has finished, then raises it. Only for steps
    that end on their own (such as a process launch): the run stops as soon as the block is done.

    The cost: the signal waits for the whole step. For the Spark launch that is about a second (the jars are on disk
    by then: pre-downloaded or in the verified cache), but with the spark.jars.packages opt-in and a cold Ivy cache
    (or a slow mirror) the launch includes the jar download, which can outlast a short grace period (docker stop:
    10 s, Kubernetes: 30 s). The SIGKILL that follows is still safe for the JVM (launch_gateway's cleanup never runs,
    so the JVM gets its connection file and exits when its stdin closes), but the run dir is left in $TMPDIR (mode
    0700, safe to delete).
    """
    global _deferring, _pending
    _deferring += 1
    try:
        yield
    finally:
        _deferring -= 1
        if not _deferring and _pending is not None:
            signum, _pending = _pending, None
            raise SystemExit(exit_code(signum))

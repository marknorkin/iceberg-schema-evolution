import json
import os
from pathlib import Path

import pytest

from .recorder import Recorder, assert_no_secret, normalize, sanitize, write_trace

EXPECTED = Path(__file__).parent / "expected"
TRACES = Path(__file__).resolve().parents[3] / "docs" / "catalogs" / "traces"
# Set to 1 to replace the committed results and traces with what this run observes. Review the difference.
RECORD = os.environ.get("CONTRACT_RECORD") == "1"


@pytest.fixture
def recorder():
    with Recorder() as started:
        yield started


@pytest.fixture
def storage():
    """Records every storage request and denies it."""
    with Recorder(default_status=403) as listener:
        yield listener


@pytest.fixture
def observe(server, request):
    """observe(results) compares what a script saw with the committed results of that server, and keeps the trace."""
    topic = request.node.originalname.removeprefix("test_")
    server.proxy.exchanges.clear()
    server.storage.exchanges.clear()

    def check(results: dict) -> None:
        results = json.loads(normalize(json.dumps(results)))
        assert sanitize(results) == results
        assert_no_secret(json.dumps(results), server.secrets)
        file = EXPECTED / f"{server.image.name}.json"
        known = json.loads(file.read_text()) if file.exists() else {}
        if RECORD:
            known[topic] = results
            file.write_text(json.dumps(known, indent=2, sort_keys=True) + "\n")
            write_trace(TRACES / server.image.name / f"{topic}.jsonl", server.proxy.exchanges, server.secrets)
        assert results == known.get(topic), f"{server.image.name} no longer behaves as recorded"

    yield check
    server.proxy.rules.clear()
    server.storage.rules.clear()

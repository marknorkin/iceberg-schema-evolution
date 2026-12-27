import json
import os
from pathlib import Path

import pytest

from .recorder import Recorder, assert_no_secret, normalize, render_example, sanitize, write_trace

EXPECTED = Path(__file__).parent / "expected"
REPO = Path(__file__).resolve().parents[3]
EXAMPLES = REPO / "docs" / "catalogs" / "examples"
# Git ignores the full transcripts. Every run writes them again.
TRACES = REPO / "contract-traces"
# Set to 1 to replace the committed results and examples with what this run observes. Review the difference.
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


class Observer:
    """Compares what a script saw with the committed results of that server, and keeps the full transcript."""

    def __init__(self, server, topic: str):
        self.server, self.topic = server, topic
        server.proxy.exchanges.clear()
        server.storage.exchanges.clear()

    def __call__(self, results: dict) -> None:
        name, secrets = self.server.image.name, self.server.secrets
        write_trace(TRACES / name / f"{self.topic}.jsonl", self.server.proxy.exchanges, secrets)
        results = json.loads(normalize(json.dumps(results)))
        assert sanitize(results) == results
        assert_no_secret(json.dumps(results), secrets)
        file = EXPECTED / f"{name}.json"
        known = json.loads(file.read_text()) if file.exists() else {}
        if RECORD:
            known[self.topic] = results
            file.write_text(json.dumps(known, indent=2, sort_keys=True) + "\n")
        assert results == known.get(self.topic), f"{name} no longer behaves as recorded"

    def example(self, server: str, name: str, shows: str, exchanges: list[dict]) -> None:
        """Publish these exchanges as an example, if this is the server that the example is about."""
        if server != self.server.image.name:
            return
        text = render_example(shows, server, exchanges, self.server.secrets)
        file = EXAMPLES / f"{name}.json"
        if RECORD:
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text)
        assert file.read_text() == text, f"the example {file.name} is out of date"


@pytest.fixture
def observe(server, request):
    yield Observer(server, request.node.originalname.removeprefix("test_"))
    server.proxy.rules.clear()
    server.storage.rules.clear()

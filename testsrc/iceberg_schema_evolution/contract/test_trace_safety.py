"""Nothing that a trace publishes may hold a credential. Every credential here is synthetic."""

import ast
import json
import urllib.request
from pathlib import Path

import pytest

from .recorder import Recorder, is_sensitive_key, sanitize, write_trace

SENTINELS = {f"sentinel-{n}" for n in ("bearer", "cookie", "set-cookie", "client", "access", "s3", "proxy", "page")}
TRACES = Path(__file__).resolve().parents[3] / "docs" / "catalogs" / "traces"


@pytest.mark.parametrize(
    "key",
    ["demo.password", "s3.secret-access-key", "service_token", "API-Key", "s3.access-key-id", "clientSecret"]
    + ["storage-credentials", "client.PRIVATE_KEY", "apikey", "db.passwd", "pageToken"],
)
def test_sensitive_keys(key):
    assert is_sensitive_key(key)


@pytest.mark.parametrize("key", ["tokenizer.version", "secretary", "partition-key", "owner", "write.format.default"])
def test_ordinary_keys(key):
    assert not is_sensitive_key(key)


def _post(uri, body, headers):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    urllib.request.urlopen(urllib.request.Request(uri, data, headers, method="POST"), timeout=10).close()


def test_a_trace_holds_no_credential(tmp_path):
    with Recorder() as proxy:
        proxy.inject("POST", "/oauth/tokens", lambda *_: _reply({"access_token": "sentinel-access", "scope": "all"}))
        proxy.inject(
            "POST",
            "/tables",
            lambda *_: _reply(
                {
                    "config": {"token": "sentinel-access", "s3.secret-access-key": "sentinel-s3", "owner": "visible"},
                    "storage-credentials": [{"prefix": "s3://b", "config": {"x": "sentinel-s3"}}],
                    "metadata": {"properties": {"s3.proxy-uri": "http://u:sentinel-proxy@proxy"}},
                    "location": "https://user:sentinel-proxy@host/path",
                    "signed": "https://host/file?X-Amz-Signature=sentinel-s3",
                }
            ),
        )
        headers = {"Authorization": "Bearer sentinel-bearer", "Cookie": "session=sentinel-cookie"}
        _post(f"{proxy.uri}/v1/oauth/tokens", b"client_id=me&client_secret=sentinel-client", headers)
        _post(f"{proxy.uri}/v1/tables?pageToken=sentinel-page", {"credential": "sentinel-client"}, headers)
        write_trace(tmp_path / "trace.jsonl", proxy.exchanges, SENTINELS)

    text = (tmp_path / "trace.jsonl").read_text()
    assert "sentinel" not in text
    login, table = (json.loads(line) for line in text.splitlines())
    assert login["request"] == login["response"] == "<omitted>"
    assert login["credential_sent"] and login["headers"] == {}
    assert table["response"]["config"] == {"owner": "visible", "<sensitive entries omitted>": 2}


def _reply(body):
    from .recorder import Reply

    return Reply(200, body)


@pytest.mark.parametrize(
    "leak",
    ["sentinel-client", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2ln", "http://user:pw@host/", "http://h/?sig=abc"],
)
def test_a_trace_with_a_credential_in_an_ordinary_field_is_not_written(tmp_path, leak):
    file = tmp_path / "trace.jsonl"
    with pytest.raises(AssertionError) as raised:
        write_trace(file, [{"path": "/v1/x", "response": {"message": leak}}], SENTINELS)
    assert not file.exists()
    assert leak not in str(raised.value)


def test_the_published_traces_are_clean():
    traces = sorted(TRACES.glob("*/*.jsonl"))
    assert traces
    for trace in traces:
        text = trace.read_text()
        assert "sentinel" not in text and "eyJ" not in text, trace
        for line in text.splitlines():
            exchange = json.loads(line)
            names = {name.lower() for name in exchange["headers"]}
            assert not names & {"authorization", "cookie", "set-cookie"}, trace
            assert sanitize(exchange["request"]) == exchange["request"], trace
            assert sanitize(exchange["response"]) == exchange["response"], trace
            if exchange["path"].endswith("/oauth/tokens"):
                assert exchange["request"] == exchange["response"] == "<omitted>", trace


def test_the_scripts_use_only_the_public_pyiceberg_api():
    for file in Path(__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(file.read_text())):
            if isinstance(node, ast.Attribute) and node.attr.startswith("_") and not node.attr.startswith("__"):
                assert isinstance(node.value, ast.Name) and node.value.id == "self", f"{file.name}: {node.attr}"
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("pyiceberg"):
                assert not any(alias.name.startswith("_") for alias in node.names), f"{file.name}:{node.lineno}"

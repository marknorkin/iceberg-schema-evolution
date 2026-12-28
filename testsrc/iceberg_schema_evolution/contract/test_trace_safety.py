"""Nothing that a trace publishes may hold a credential. Every credential here is synthetic."""

import ast
import json
import re
import urllib.request
from pathlib import Path

import pytest

from .recorder import (
    EXAMPLE_FIELDS,
    OMITTED,
    SHOWN_REQUEST_HEADERS,
    Recorder,
    Reply,
    assert_no_secret,
    is_sensitive_key,
    is_token_path,
    normalize,
    render_example,
    sanitize,
    sanitize_path,
    write_trace,
)

SENTINELS = {f"sentinel-{n}" for n in ("bearer", "cookie", "set-cookie", "client", "access", "s3", "proxy", "page")}
REPO = Path(__file__).resolve().parents[3]
EXAMPLES = REPO / "docs" / "catalogs" / "examples"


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


JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2ln"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"py-io-impl": "ordinary.Class"}, {"<sensitive entries omitted>": 1}),
        ({"updates": [{"db.password": "x"}]}, {"updates": [{"<sensitive entries omitted>": 1}]}),
        ({"removals": ["db.password", "py-io-impl", "owner"]}, {"removals": [OMITTED, OMITTED, "owner"]}),
        ({"message": f"bad token {JWT}"}, {"message": OMITTED}),
        ({"message": f"bad token {JWT[:12]}..."}, {"message": OMITTED}),
        ({"a": "https://user:pw@host/"}, {"a": OMITTED}),
        ({"a": "https://h/?X-Amz-Signature=x"}, {"a": OMITTED}),
        ({"a": "https://h/?X-Amz-Credential=x"}, {"a": OMITTED}),
        ({"a": "https://h/?X-Amz-Security-Token=x"}, {"a": OMITTED}),
        ({"a": "https://h/?b=1&sig=x"}, {"a": OMITTED}),
        ({"a": "https://h/?signature=x"}, {"a": OMITTED}),
        ({"s3.signer.endpoint": "v1/main/s3sign/H4sIAAAA"}, {"s3.signer.endpoint": OMITTED}),
    ],
)
def test_each_rule_hides_its_value(value, expected):
    assert sanitize(value) == expected


@pytest.mark.parametrize("path", ["/v1/oauth/tokens", "/realms/x/token", "/token?a=b"])
def test_token_paths(path):
    assert is_token_path(path)


def test_a_body_that_is_not_json_is_not_shown():
    with Recorder() as proxy:
        proxy.inject("POST", "/x", Reply(200))
        _post(f"{proxy.uri}/x", b"plain sentinel", {})
    assert proxy.exchanges[0]["request"] == "<14 bytes, not JSON>"


def _post(uri, body, headers):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    urllib.request.urlopen(urllib.request.Request(uri, data, headers, method="POST"), timeout=10).close()


def test_a_commit_hash_is_normalized():
    assert normalize(f'{{"a": "{"0f" * 32}"}}') == '{"a": "<hash>"}'


def _exchange(**changes) -> dict:
    empty = {"method": "GET", "path": "/v1/x", "credential_sent": False, "headers": {}, "source": "server"}
    return {**empty, "request": None, "status": 200, "response": None, **changes}


def test_a_trace_holds_no_credential(tmp_path):
    cookies = {"Set-Cookie": "session=sentinel-set-cookie"}
    with Recorder() as proxy:
        proxy.inject("POST", "/oauth/tokens", Reply(200, {"access_token": "sentinel-access", "scope": "all"}))
        proxy.inject(
            "POST",
            "/tables",
            lambda *_: Reply(
                200,
                {
                    "config": {"token": "sentinel-access", "s3.secret-access-key": "sentinel-s3", "owner": "visible"},
                    "storage-credentials": [{"prefix": "s3://b", "config": {"x": "sentinel-s3"}}],
                    "metadata": {"properties": {"s3.proxy-uri": "http://u:sentinel-proxy@proxy"}},
                    "location": "https://user:sentinel-proxy@host/path",
                    "signed": "https://host/file?X-Amz-Signature=sentinel-s3",
                },
                headers=cookies,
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


@pytest.mark.parametrize(
    "leak",
    ["sentinel-client", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2ln", "http://user:pw@host/", "http://h/?sig=abc"],
)
def test_traffic_with_a_credential_in_an_ordinary_field_is_not_written(tmp_path, leak):
    file = tmp_path / "trace.jsonl"
    with pytest.raises(AssertionError) as raised:
        write_trace(file, [_exchange(response={"message": leak})], SENTINELS)
    assert not file.exists()
    assert leak not in str(raised.value)

    with pytest.raises(AssertionError) as raised:
        render_example("why", "server", [_exchange(response={"message": leak})], SENTINELS)
    assert leak not in str(raised.value)


def test_a_cookie_of_the_server_is_not_recorded(tmp_path):
    """The server sends a real Set-Cookie header, directly and through the proxy."""
    with Recorder() as server:
        server.inject("GET", "/x", Reply(200, {"a": "b"}, headers={"Set-Cookie": "session=sentinel-set-cookie"}))
        with urllib.request.urlopen(f"{server.uri}/x", timeout=10) as answer:
            assert "sentinel-set-cookie" in answer.headers["Set-Cookie"]
        with Recorder(server.uri) as proxy:
            urllib.request.urlopen(f"{proxy.uri}/x", timeout=10).close()
        for exchanges in (server.exchanges, proxy.exchanges):
            write_trace(tmp_path / "trace.jsonl", exchanges, set())
            text = (tmp_path / "trace.jsonl").read_text()
            assert "cookie" not in text.lower() and '{"a": "b"}' in text


@pytest.mark.parametrize(
    "extra", [{"response_headers": {"Set-Cookie": "session=x"}}, {"headers": {"X-Api-Key": "x"}}, {"note": "x"}]
)
def test_an_unknown_field_or_header_is_not_written(tmp_path, extra):
    with pytest.raises(AssertionError):
        write_trace(tmp_path / "trace.jsonl", [_exchange(**extra)], set())
    assert not list(tmp_path.iterdir())


def test_an_example_shows_only_what_it_needs():
    error = {"error": {"code": 409, "message": "m", "stack": ["at org.apache"]}}
    text = render_example(
        "why",
        "server",
        [
            _exchange(path="/v1/config"),
            _exchange(request={"removals": ["b", "a"]}, response=error, headers={"Polaris-Realm": "R"}),
            _exchange(response={"metadata": {"schemas": []}}),
        ],
        set(),
    )
    first, second = json.loads(text)["exchanges"]
    assert first["request"] == {"removals": ["a", "b"]}
    assert first["response"] == {"error": {"code": 409, "message": "m"}} and first["headers"] == {}
    assert second["response"] == "<table, not shown>"


def test_only_the_removals_of_a_namespace_update_are_sorted(tmp_path):
    requests = [
        {"removals": ["b", "a"], "updates": {"removals": "team"}},
        {"namespace": ["n"], "properties": {"removals": "team"}},
        {"removals": "team"},
        {"updates": [{"action": "remove-properties", "removals": ["b", "a"]}]},
    ]
    expected = [{**requests[0], "removals": ["a", "b"]}, *requests[1:]]
    exchanges = [_exchange(request=r, response={"removals": ["b", "a"]}) for r in requests]
    write_trace(tmp_path / "trace.jsonl", exchanges, set())
    written = [json.loads(line) for line in (tmp_path / "trace.jsonl").read_text().splitlines()]
    shown = json.loads(render_example("why", "server", exchanges, set()))["exchanges"]
    for result in (written, shown):
        assert [e["request"] for e in result] == expected
        assert all(e["response"] == {"removals": ["b", "a"]} for e in result)


def _assert_clean(text: str) -> None:
    assert_no_secret(text, {"sentinel", "contract-root"})


def test_the_published_examples_are_clean():
    files = sorted(EXAMPLES.glob("*.json"))
    assert files
    for file in files:
        _assert_clean(file.read_text())
        example = json.loads(file.read_text())
        assert set(example) == {"shows", "server", "exchanges"}, file
        for exchange in example["exchanges"]:
            assert set(exchange) == EXAMPLE_FIELDS, file
            assert set(exchange["headers"]) <= set(SHOWN_REQUEST_HEADERS), file
            assert sanitize_path(exchange["path"]) == exchange["path"], file
            assert sanitize(exchange["request"]) == exchange["request"], file
            assert sanitize(exchange["response"]) == exchange["response"], file
            if is_token_path(exchange["path"]):
                assert exchange["request"] == exchange["response"] == OMITTED, file


def test_the_recorded_results_are_clean():
    files = sorted((Path(__file__).parent / "expected").glob("*.json"))
    assert files
    for file in files:
        _assert_clean(file.read_text())
        results = json.loads(file.read_text())
        assert sanitize(results) == results, file


def test_the_scripts_use_only_the_public_pyiceberg_api():
    """Names that start with `_` on PyIceberg's classes. A private helper of this package is fine."""
    from pyiceberg.catalog.rest import RestCatalog
    from pyiceberg.io import FileIO
    from pyiceberg.table import Table, Transaction

    private = {n for c in (RestCatalog, Table, Transaction, FileIO) for n in dir(c) if re.match("_[^_]", n)}
    # Set on the instance, so `dir` of the class does not show them.
    private |= {"_session", "_auth_manager", "_supported_endpoints"}
    for file in Path(__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(file.read_text())):
            if isinstance(node, ast.Attribute) and node.attr in private:
                assert isinstance(node.value, ast.Name) and node.value.id == "self", f"{file.name}: {node.attr}"
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("pyiceberg"):
                assert not any(alias.name.startswith("_") for alias in node.names), f"{file.name}:{node.lineno}"

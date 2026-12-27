"""
What PyIceberg does with answers that a real server doesn't give on demand. No container: the recorder answers.

These scripts record behaviour, also where it is not what a caller would want.
"""

import json
import logging
import time

import pytest

from .recorder import Reply, error
from .support import NO_AUTH, add_columns, changed_keys, needs_pyiceberg_0_12, outcome, schema, steps

pytestmark = needs_pyiceberg_0_12

READ = "GET /v1/{prefix}/namespaces"
NAMESPACE = "/v1/{prefix}/namespaces/{namespace}"
ENDPOINTS = [
    READ,
    "POST /v1/{prefix}/namespaces",
    f"GET {NAMESPACE}",
    f"DELETE {NAMESPACE}",
    f"POST {NAMESPACE}/properties",
    f"GET {NAMESPACE}/tables",
    f"POST {NAMESPACE}/tables",
    f"GET {NAMESPACE}/tables/{{table}}",
    f"POST {NAMESPACE}/tables/{{table}}",
    f"DELETE {NAMESPACE}/tables/{{table}}",
    f"GET {NAMESPACE}/views",
    f"GET {NAMESPACE}/views/{{view}}",
    f"DELETE {NAMESPACE}/views/{{view}}",
]


def catalog(recorder, endpoints=ENDPOINTS, overrides=None, defaults=None, **settings):
    from pyiceberg.catalog.rest import RestCatalog

    body = {"defaults": defaults or {}, "overrides": overrides or {}}
    recorder.inject("GET", "/v1/config", Reply(200, body if endpoints is None else {**body, "endpoints": endpoints}))
    return RestCatalog("injected", **{"uri": recorder.uri, "auth": NO_AUTH, **settings})


def table_answer(location="s3://bucket/table", config=None, properties=None, log=0):
    from pyiceberg.partitioning import UNPARTITIONED_PARTITION_SPEC
    from pyiceberg.table.metadata import new_table_metadata
    from pyiceberg.table.sorting import UNSORTED_SORT_ORDER

    metadata = new_table_metadata(
        schema(), UNPARTITIONED_PARTITION_SPEC, UNSORTED_SORT_ORDER, location, dict(properties or {})
    )
    body = json.loads(metadata.model_dump_json())
    body["metadata-log"] = [{"metadata-file": f"{location}/metadata/{n}.json", "timestamp-ms": n} for n in range(log)]
    return {"metadata-location": f"{location}/metadata/current.json", "metadata": body, "config": config or {}}


def serve_table(recorder, answer, committed=None):
    recorder.inject("GET", "/tables/t$", Reply(200, answer))
    recorder.inject("POST", "/tables/t$", Reply(200, committed or answer))


CALLS = {
    "list_tables": ("GET", lambda c: c.list_tables("db")),
    "load_table": ("GET", lambda c: c.load_table("db.t")),
    "list_views": ("GET", lambda c: c.list_views("db")),
    "load_view": ("GET", lambda c: c.load_view("db.v")),
    "create_namespace": ("POST", lambda c: c.create_namespace("db")),
    "update_namespace": ("POST", lambda c: c.update_namespace_properties("db", updates={"a": "b"})),
    "create_table": ("POST", lambda c: c.create_table("db.t", schema())),
    "drop_table": ("DELETE", lambda c: c.drop_table("db.t")),
    "drop_view": ("DELETE", lambda c: c.drop_view("db.v")),
    "drop_namespace": ("DELETE", lambda c: c.drop_namespace("db")),
}
COMMON = {
    400: "BadRequestError",
    401: "UnauthorizedError",
    403: "ForbiddenError",
    406: "RESTError",
    419: "AuthorizationExpiredError",
    429: "TooManyRequestsError",
    500: "ServerError",
    502: "ServerError",
    503: "ServiceUnavailableError",
    504: "ServerError",
}
SPECIFIC = {
    "list_tables": {404: "NoSuchNamespaceError", 409: "RESTError"},
    "load_table": {404: "NoSuchTableError", 409: "RESTError"},
    "list_views": {404: "NoSuchNamespaceError", 409: "RESTError"},
    "load_view": {404: "NoSuchViewError", 409: "RESTError"},
    "create_namespace": {404: "RESTError", 409: "NamespaceAlreadyExistsError"},
    "update_namespace": {404: "NoSuchNamespaceError", 409: "RESTError"},
    "create_table": {404: "NoSuchNamespaceError", 409: "TableAlreadyExistsError"},
    "drop_table": {404: "NoSuchTableError", 409: "RESTError"},
    "drop_view": {404: "NoSuchViewError", 409: "RESTError"},
    "drop_namespace": {404: "NoSuchNamespaceError", 409: "NamespaceNotEmptyError"},
}


@pytest.mark.parametrize("name", CALLS)
def test_the_exception_of_each_status(recorder, name):
    method, call = CALLS[name]
    client = catalog(recorder)
    for status, exception in (COMMON | SPECIFIC[name]).items():
        recorder.inject(method, "/namespaces", error(status))
        recorder.exchanges.clear()
        assert outcome(lambda: call(client)) == f"{exception} (HTTP {status})"
        # PyIceberg repeats each call once after 401 and 419, a write too. It repeats nothing else.
        assert len(recorder.exchanges) == (2 if status in (401, 419) else 1), status


def test_the_exception_of_each_status_of_a_commit(recorder):
    client = catalog(recorder)
    serve_table(recorder, table_answer())
    table = client.load_table("db.t")
    expected = COMMON | {
        404: "RESTError",
        409: "CommitFailedException",
        500: "CommitStateUnknownException",
        502: "CommitStateUnknownException",
        504: "CommitStateUnknownException",
    }
    for status, exception in expected.items():
        recorder.inject("POST", "/tables/t$", error(status))
        recorder.exchanges.clear()
        assert outcome(lambda: add_columns(table)) == f"{exception} (HTTP {status})"
        assert len(recorder.calls("POST")) == (2 if status in (401, 419) else 1), status


def test_the_status_is_not_in_the_message(recorder):
    """With the standard error body or none, the status is only on `exc.__cause__.response.status_code`."""
    client = catalog(recorder)
    recorder.inject("GET", "/tables", error(429))
    with pytest.raises(Exception) as raised:
        client.list_tables("db")
    assert "429" not in str(raised.value)


def test_an_error_body_of_another_shape_is_in_the_message(recorder):
    """A gateway can send such a body. The message then holds the status and the whole body."""
    client = catalog(recorder)
    recorder.inject("GET", "/tables", Reply(429, {"m": "from-the-gateway"}))
    with pytest.raises(Exception) as raised:
        client.list_tables("db")
    assert type(raised.value).__name__ == "TooManyRequestsError"
    assert "429" in str(raised.value) and "from-the-gateway" in str(raised.value)


def test_a_connection_that_breaks_during_a_write(recorder):
    client = catalog(recorder)
    serve_table(recorder, table_answer())
    table = client.load_table("db.t")
    recorder.inject("POST", "/tables", Reply(close=True))
    assert outcome(lambda: client.create_table("db.t", schema())) == "ConnectionError"
    assert outcome(lambda: add_columns(table)) == "ConnectionError"
    assert len(recorder.calls("POST")) == 2


def test_no_client_timeout_reaches_requests(recorder, monkeypatch):
    """A server that never answers blocks PyIceberg: it passes no timeout to Requests."""
    import requests

    timeouts = []
    send = requests.Session.send
    monkeypatch.setattr(
        requests.Session, "send", lambda self, r, **kw: timeouts.append(kw.get("timeout")) or send(self, r, **kw)
    )
    client = catalog(recorder)
    recorder.inject("GET", "/tables", Reply(200, {"identifiers": []}))
    client.list_tables("db")
    assert timeouts == [None, None]


def test_missing_endpoints(recorder):
    without_views = [e for e in ENDPOINTS if "views" not in e]
    client = catalog(recorder, endpoints=without_views)
    recorder.exchanges.clear()
    assert client.list_views("db") == []  # the same answer as "no views": the caller can't tell them apart
    assert outcome(lambda: client.load_view("db.v")) == "NotImplementedError"
    assert outcome(lambda: client.drop_view("db.v")) == "NotImplementedError"
    assert outcome(lambda: catalog(recorder, endpoints=[READ]).load_table("db.t")) == "NotImplementedError"
    assert not recorder.calls("", "/namespaces")


def test_a_server_that_lists_no_endpoints(recorder):
    client = catalog(recorder, endpoints=None)
    recorder.inject("GET", "/tables$", Reply(200, {"identifiers": []}))
    recorder.inject("GET", "/views$", Reply(200, {"identifiers": [{"namespace": ["db"], "name": "v"}]}))
    assert client.list_tables("db") == []
    assert client.list_views("db") == []
    assert client.list_views("db") == [] and not recorder.calls("GET", "/views")
    assert catalog(recorder, endpoints=None, **{"view-endpoints-supported": "true"}).list_views("db") == [("db", "v")]


def test_view_listings(recorder):
    client = catalog(recorder)
    recorder.inject("GET", "/views", Reply(200, {"identifiers": []}))
    assert client.list_views("db") == []

    pages = {
        False: {"identifiers": [{"namespace": ["db"], "name": "v1"}], "next-page-token": "2"},
        True: {"identifiers": [{"namespace": ["db"], "name": "v2"}]},
    }
    recorder.inject("GET", "/views", lambda path, _body: Reply(200, pages["pageToken" in path]))
    assert client.list_views("db") == [("db", "v1"), ("db", "v2")]

    recorder.inject("GET", "/views\\?.*pageToken", error(403))
    assert outcome(lambda: client.list_views("db")) == "ForbiddenError (HTTP 403)"


@pytest.mark.parametrize(
    ("body", "expected"),
    [({}, {}), ({"properties": None}, {}), ({"properties": {}}, {}), ({"properties": {"a": "b"}}, {"a": "b"})],
)
def test_namespace_properties(recorder, body, expected):
    recorder.inject("GET", "/namespaces/db$", Reply(200, {"namespace": ["db"], **body}))
    result = catalog(recorder).load_namespace_properties("db")
    assert result == expected


def test_the_effective_settings_are_public(recorder):
    other = f"{recorder.uri}/moved"
    client = catalog(
        recorder,
        overrides={"uri": other, "prefix": "p1", "warehouse": "effective"},
        defaults={"prefix": "ignored"},
        warehouse="configured",
    )
    assert client.uri == other
    assert (client.properties["prefix"], client.properties["warehouse"]) == ("p1", "effective")
    recorder.inject("GET", "/tables", Reply(200, {"identifiers": []}))
    client.list_tables("db")
    assert recorder.exchanges[-1]["path"] == "/moved/v1/p1/namespaces/db/tables"


STORES = {
    "s3": (
        "s3://bucket/table",
        lambda uri: {
            "s3.endpoint": uri,
            "s3.region": "us-east-1",
            "s3.access-key-id": "sentinel",
            "s3.secret-access-key": "sentinel",
        },
    ),
    "gs": (
        "gs://bucket/table",
        lambda uri: {
            "gcs.service.host": uri,
            "gcs.oauth2.token": "sentinel",
            "gcs.oauth2.token-expires-at": "4102444800000",
        },
    ),
    "abfss": (
        "abfss://container@account.dfs.core.windows.net/table",
        lambda uri: {
            # The storage client that PyIceberg prefers for Azure needs a package that this project does not install.
            "py-io-impl": "pyiceberg.io.pyarrow.PyArrowFileIO",
            "adls.account-name": "account",
            "adls.account-key": "c2VudGluZWw=",
            "adls.blob-storage-authority": uri.removeprefix("http://"),
            "adls.dfs-storage-authority": uri.removeprefix("http://"),
            "adls.blob-storage-scheme": "http",
            "adls.dfs-storage-scheme": "http",
        },
    ),
}


@pytest.mark.parametrize("store", STORES)
def test_catalog_operations_send_no_storage_request(recorder, storage, store):
    location, config = STORES[store]
    answer = table_answer(location, config(storage.uri))
    serve_table(recorder, answer)
    recorder.inject("POST", "/tables$", Reply(200, answer))
    recorder.inject("DELETE", "/tables/t", Reply(204))
    client = catalog(recorder)
    client.create_table("db.t", schema())
    client.create_table("db.t", schema(), location=location)
    table = client.load_table("db.t")
    add_columns(table)
    table.update_spec().add_identity("name").commit()
    with table.transaction() as transaction:
        transaction.set_properties(owner="team")
    client.drop_table("db.t")
    assert len(recorder.calls("POST", "/tables$")) == 2
    assert len(recorder.calls("POST", "/tables/t$")) == 3
    assert len(recorder.calls("DELETE")) == 1
    assert storage.exchanges == []

    # The listener does see this client: a read of the metadata file reaches it.
    assert outcome(lambda: table.io.new_input(table.metadata_location).open().read()) != "ok"
    assert storage.exchanges


def test_a_denied_metadata_cleanup_is_only_a_warning(recorder, storage, caplog):
    config = STORES["s3"][1](storage.uri)
    enabled = {"write.metadata.delete-after-commit.enabled": "true", "write.metadata.previous-versions-max": "1"}
    before = table_answer(config=config, properties=enabled, log=2)
    after = json.loads(json.dumps(before))
    after["metadata"]["metadata-log"] = after["metadata"]["metadata-log"][1:]
    serve_table(recorder, before, after)
    table = catalog(recorder).load_table("db.t")
    assert storage.exchanges == []
    with caplog.at_level(logging.WARNING):
        assert outcome(lambda: add_columns(table)) == "ok"
    assert {(e["method"], e["path"]) for e in storage.exchanges} <= {
        ("DELETE", "/bucket/table/metadata/0.json"),
        ("HEAD", "/bucket/table/metadata/0.json"),
    }
    assert storage.calls("DELETE") or storage.calls("HEAD")
    assert "Failed to delete metadata file s3://bucket/table/metadata/0.json" in caplog.text


def test_metadata_cleanup_on_azure_without_its_package(recorder):
    """
    PyIceberg prefers a storage client that needs the `adlfs` package. Without it the cleanup never runs: PyIceberg
    gives a Python warning, not a log message, and the commit succeeds.
    """
    enabled = {"write.metadata.delete-after-commit.enabled": "true", "write.metadata.previous-versions-max": "1"}
    before = table_answer("abfss://container@account.dfs.core.windows.net/table", properties=enabled, log=2)
    after = json.loads(json.dumps(before))
    after["metadata"]["metadata-log"] = after["metadata"]["metadata-log"][1:]
    serve_table(recorder, before, after)
    table = catalog(recorder).load_table("db.t")
    with pytest.warns(UserWarning, match="Failed to delete old metadata after commit: No module named 'adlfs'"):
        assert outcome(lambda: add_columns(table)) == "ok"
    assert [e["status"] for e in recorder.calls("POST", "/tables/t$")] == [200]


def test_noop_sends_no_credential_and_the_default_does(recorder):
    client = catalog(recorder)
    recorder.inject("GET", "/tables", Reply(200, {"identifiers": []}))
    client.list_tables("db")
    assert not any(e["credential_sent"] for e in recorder.exchanges)

    # Without `auth`, PyIceberg sends "Authorization: Bearer None".
    catalog(recorder, auth=None).list_tables("db")
    assert recorder.exchanges[-1]["credential_sent"]


@pytest.mark.parametrize(
    ("mode", "commit", "later"),
    [
        ("noop", "Bearer sentinel-table", "Bearer sentinel-table"),
        ("static", "Bearer sentinel", "Bearer sentinel"),
        ("legacy", "Bearer sentinel", "Bearer sentinel"),
        ("oauth2", "Bearer sentinel", "Bearer sentinel"),
    ],
)
def test_the_token_of_a_table(recorder, mode, commit, later):
    """
    With noop, the token from a table's config stays on the session: later calls for other objects send it too.
    In the other modes the catalog's credential replaces it, also for the commit on that table.
    """
    _logins(recorder)
    serve_table(recorder, table_answer(config={"token": "sentinel-table"}))
    recorder.inject("GET", "/other/tables", Reply(200, {"identifiers": []}))
    client = catalog(recorder, **_credential_settings(recorder, mode))
    table = client.load_table("db.t")
    client.list_tables("other")
    assert recorder.authorizations[-1] == (None if mode == "noop" else "Bearer sentinel")
    add_columns(table)
    assert recorder.exchanges[-1]["method"] == "POST"
    assert recorder.authorizations[-1] == commit
    client.list_tables("other")
    assert recorder.authorizations[-1] == later


def _logins(recorder, expires_in=3600):
    recorder.inject(
        "POST", "/token", Reply(200, {"access_token": "sentinel", "token_type": "bearer", "expires_in": expires_in})
    )


def _credential_settings(recorder, mode):
    url = f"{recorder.uri}/token"
    if mode == "noop":
        return {}
    if mode == "static":
        return {"auth": None, "token": "sentinel"}
    if mode == "legacy":
        return {"auth": None, "credential": "id:sentinel", "oauth2-server-uri": url}
    return {"auth": {"type": "oauth2", "oauth2": {"client_id": "id", "client_secret": "sentinel", "token_url": url}}}


@pytest.mark.parametrize(("mode", "logins", "result"), [("legacy", 1, "ok"), ("oauth2", 0, "UnauthorizedError")])
def test_a_token_that_the_server_rejects_once(recorder, mode, logins, result):
    """The legacy flow logs in again after a 401. The oauth2 flow repeats the call with the same token."""
    _logins(recorder)
    client = catalog(recorder, **_credential_settings(recorder, mode))
    recorder.inject("GET", "/tables", Reply(200, {"identifiers": []}))
    client.list_tables("db")
    recorder.exchanges.clear()

    def answer(_path, _body):
        return Reply(200, {"identifiers": []}) if recorder.calls("POST", "/token") else error(401)

    recorder.inject("GET", "/tables", answer)
    assert outcome(lambda: client.list_tables("db")).startswith(result)
    assert len(recorder.calls("POST", "/token")) == logins
    assert len(recorder.calls("GET", "/tables")) == 2


def test_oauth2_logs_in_again_before_the_token_expires(recorder):
    """PyIceberg renews a token 60 seconds before it expires, so a token of 60 seconds or less is never reused."""
    recorder.inject("GET", "/tables", Reply(200, {"identifiers": []}))
    for lifetime, extra in ((3600, 0), (60, 2)):
        _logins(recorder, lifetime)
        client = catalog(recorder, **_credential_settings(recorder, "oauth2"))
        client.list_tables("db")
        recorder.exchanges.clear()
        client.list_tables("db")
        client.list_tables("db")
        assert len(recorder.calls("POST", "/token")) == extra


def test_oauth2_renews_a_cached_token(recorder, monkeypatch):
    """A token of one hour is reused for 59 minutes, and then renewed. The test moves the clock."""
    clock, ahead = time.monotonic, [0]
    monkeypatch.setattr(time, "monotonic", lambda: clock() + ahead[0])
    recorder.inject("GET", "/tables", Reply(200, {"identifiers": []}))
    _logins(recorder, 3600)
    client = catalog(recorder, **_credential_settings(recorder, "oauth2"))
    client.list_tables("db")
    recorder.exchanges.clear()
    ahead[0] = 3000
    client.list_tables("db")
    assert not recorder.calls("POST", "/token")
    ahead[0] = 3541
    client.list_tables("db")
    assert len(recorder.calls("POST", "/token")) == 1


@pytest.mark.parametrize(("mode", "expected"), [("legacy", "OAuthError"), ("oauth2", "HTTPError")])
def test_a_rejected_login(recorder, mode, expected):
    recorder.inject("POST", "/token", Reply(401, {"error": "invalid_client"}))
    assert outcome(lambda: catalog(recorder, **_credential_settings(recorder, mode))) == f"{expected} (HTTP 401)"


def test_a_rejected_oauth2_login_has_its_status_on_the_exception(recorder):
    """`requests.HTTPError` has no cause, and its message shows the token URL."""
    recorder.inject("POST", "/token", Reply(401, {"error": "invalid_client"}))
    with pytest.raises(Exception) as raised:
        catalog(recorder, **_credential_settings(recorder, "oauth2"))
    assert raised.value.__cause__ is None
    assert raised.value.response.status_code == 401
    assert f"{recorder.uri}/token" in str(raised.value)


def test_changed_keys_sees_every_kind_of_change():
    assert changed_keys({"same": "1", "gone": "1", "other": "1"}, {"same": "1", "new": "1", "other": "2"}) == [
        "gone",
        "new",
        "other",
    ]


def test_steps_stop_after_a_failure():
    assert steps(first=lambda: None, second=lambda: {}["x"], third=lambda: None) == {
        "first": "ok",
        "second": "KeyError",
        "third": "not attempted",
    }

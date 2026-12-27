"""
What real REST catalog servers do with PyIceberg. Needs Docker; run with `uv run task contract`.

Each script compares what it saw with `expected/<server>.json`. A recorded failure is a passing script: the results
state what happens, not what should happen. `CONTRACT_RECORD=1` replaces the results and the traces.
"""

import logging
import re
import time

import pytest

from .recorder import is_sensitive_key
from .servers import FIXTURE, IMAGES, POLARIS_SHORT_TOKENS, SHORT_TOKEN_SECONDS, oauth2, running
from .support import (
    add_columns,
    changed_keys,
    needs_pyiceberg_0_12,
    outcome,
    schema,
    steps,
    view_version,
)

pytestmark = [pytest.mark.contract, needs_pyiceberg_0_12]


def _params(images):
    return [pytest.param(i, id=i.name, marks=pytest.mark.xdist_group(i.name)) for i in images]


every_server = pytest.mark.parametrize("server", _params(IMAGES), indirect=True)
full_servers = pytest.mark.parametrize("server", _params(i for i in IMAGES if i.full), indirect=True)
# The compatibility subset also runs on the previous Polaris minor version.
main_servers = pytest.mark.parametrize(
    "server", _params(i for i in IMAGES if i.full or i.kind == "polaris"), indirect=True
)


@pytest.fixture(scope="session")
def server(request):
    with running(request.param) as started:
        yield started


def shown(properties) -> dict:
    """Ordinary properties, plus how many sensitive ones there are."""
    kept = {k: v for k, v in properties.items() if not is_sensitive_key(k) and k != "s3.endpoint"}
    return {**kept, "<sensitive or endpoint>": len(properties) - len(kept)}


@main_servers
def test_operations(server, observe):
    """Every operation that a schema tool needs, through the public class only."""
    from pyiceberg.partitioning import PartitionField, PartitionSpec
    from pyiceberg.table.sorting import SortField, SortOrder
    from pyiceberg.transforms import BucketTransform, IdentityTransform

    catalog = server.catalog()
    seen = {}

    def step(name, call):
        seen[name] = outcome(call)

    step("create_namespace", lambda: catalog.create_namespace("ops", {"owner": "team"}))
    step("list_namespaces", lambda: catalog.list_namespaces())
    step("load_namespace_properties", lambda: catalog.load_namespace_properties("ops"))
    step("update_namespace_properties", lambda: catalog.update_namespace_properties("ops", {"owner"}, {"a": "b"}))
    step(
        "create_table",
        lambda: catalog.create_table(
            "ops.t",
            schema(),
            partition_spec=PartitionSpec(PartitionField(1, 1000, BucketTransform(4), "id_bucket")),
            sort_order=SortOrder(SortField(2, IdentityTransform())),
        ),
    )
    step("list_tables", lambda: catalog.list_tables("ops"))
    step("load_table", lambda: catalog.load_table("ops.t"))
    step("commit_schema", lambda: add_columns(catalog.load_table("ops.t")))
    step("commit_spec", lambda: catalog.load_table("ops.t").update_spec().add_identity("name").commit())
    step(
        "commit_properties",
        lambda: catalog.load_table("ops.t").transaction().set_properties(a="b").commit_transaction(),
    )
    step("create_view", lambda: catalog.create_view("ops.v", schema(), view_version("ops")))
    step("list_views", lambda: catalog.list_views("ops"))
    step("load_view", lambda: catalog.load_view("ops.v"))
    step("drop_view", lambda: catalog.drop_view("ops.v"))
    step("drop_table", lambda: catalog.drop_table("ops.t"))
    step("drop_namespace", lambda: catalog.drop_namespace("ops"))
    observe(seen)


@every_server
def test_add_schema_without_last_column_id(server, observe):
    catalog = server.catalog()
    catalog.create_namespace("cols")
    table = catalog.create_table("cols.t", schema())
    result = outcome(lambda: add_columns(table))
    sent = [u for e in server.proxy.calls("POST", "/tables/t$") for u in e["request"]["updates"]]
    added = [u for u in sent if u["action"] == "add-schema"]
    loaded = catalog.load_table("cols.t")
    observe(
        {
            "commit": result,
            "add-schema fields sent": [sorted(u) for u in added],
            "columns": loaded.schema().column_names,
            "last-column-id": loaded.metadata.last_column_id,
        }
    )


@main_servers
def test_server_added_keys(server, observe):
    """What the server adds or changes. A second read, two seconds later, shows the keys that change by themselves."""
    catalog = server.catalog()
    catalog.create_namespace("added", {"owner-team": "a"})
    first = catalog.load_namespace_properties("added")
    catalog.create_namespace("empty")
    created = catalog.create_table("added.t", schema(), properties={"mine": "1"})
    loaded = catalog.load_table("added.t")
    time.sleep(2)
    second = catalog.load_namespace_properties("added")
    again = catalog.load_table("added.t")
    reads = dict(loaded.properties), dict(again.properties)  # before the commit replaces the metadata of `again`
    add_columns(again)
    after = catalog.load_table("added.t")
    seen = {
        "namespace": first,
        "namespace keys that change between reads": changed_keys(first, second),
        "namespace without properties": catalog.load_namespace_properties("empty"),
        "remove namespace location": outcome(lambda: catalog.update_namespace_properties("added", {"location"})),
        "namespace after that": catalog.load_namespace_properties("added"),
        "create a table after that": outcome(lambda: catalog.create_table("added.later", schema())),
        "table properties": shown(loaded.properties),
        "create answer equals load": created.properties == loaded.properties,
        "table properties after a commit": shown(after.properties),
        "table keys that change between reads": changed_keys(*reads),
        "table keys that change with a commit": changed_keys(reads[1], dict(after.properties)),
        "format version": loaded.metadata.format_version,
        "location": loaded.location(),
        "schema equals the request": loaded.schema().as_struct() == schema().as_struct(),
        "sort order": str(loaded.sort_order().fields),
        "config keys": sorted(k for k in loaded.config if not is_sensitive_key(k) and k != "s3.endpoint"),
        "config names the storage endpoint": "s3.endpoint" in loaded.config,
        "sensitive config entries": sum(map(is_sensitive_key, loaded.config)),
        "effective prefix": catalog.properties.get("prefix"),
        "effective uri is the configured one": catalog.uri == server.proxy.uri,
        "effective warehouse": catalog.properties.get("warehouse"),
    }
    observe(seen)


@main_servers
def test_declared_location(server, observe):
    """A namespace location that the client sets, at the default path and at another one."""
    catalog = server.catalog()
    base = "s3://contract/warehouse"
    seen = {}
    for label, name, location in (
        ("default path", "loc1", f"{base}/loc1"),
        ("default path with a slash", "loc2", f"{base}/loc2/"),
        ("other path", "loc3", f"{base}/elsewhere"),
    ):
        created = outcome(lambda: catalog.create_namespace(name, {"location": location}))
        stored = catalog.load_namespace_properties(name)["location"] if created == "ok" else None
        if created != "ok":
            catalog.create_namespace(name)
        updated = outcome(lambda: catalog.update_namespace_properties(name, updates={"location": location}))
        seen[label] = {
            "declared": location,
            "create": created,
            "stored": stored,
            "update": updated,
            "stored after the update": catalog.load_namespace_properties(name)["location"],
        }
    observe(seen)


@main_servers
def test_remove_added_table_properties(server, observe):
    """Can a client remove or set the properties that the server adds, and do they come back?"""
    catalog = server.catalog()
    catalog.create_namespace("own")
    catalog.create_table("own.t", schema())
    seen = {}
    for key in ("created-at", "write.parquet.compression-codec"):
        table = catalog.load_table("own.t")
        before = key in table.properties
        removed = outcome(lambda: table.transaction().remove_properties(key).commit_transaction())
        gone = key not in catalog.load_table("own.t").properties
        catalog.load_table("own.t").transaction().set_properties(other=key).commit_transaction()
        seen[key] = {
            "added": before,
            "remove": removed,
            "gone": gone,
            "back after a later commit": key in catalog.load_table("own.t").properties,
        }
    catalog.load_table("own.t").transaction().set_properties({"created-at": "mine"}).commit_transaction()
    catalog.create_table("own.set", schema(), properties={"created-at": "mine"})
    seen["created-at set by the client"] = {
        "in a commit": catalog.load_table("own.t").properties["created-at"],
        "in a create": catalog.load_table("own.set").properties["created-at"],
    }
    observe(seen)


@main_servers
def test_storage(server, observe):
    """The server writes the metadata files. PyIceberg must not contact the store."""
    catalog = server.catalog()
    catalog.create_namespace("store")
    catalog.create_table("store.t", schema())
    table = catalog.load_table("store.t")
    add_columns(table)
    table.update_spec().add_identity("name").commit()
    table.transaction().set_properties(owner="team").commit_transaction()
    catalog.list_tables("store")
    catalog.create_table("store.dropped", schema())
    catalog.drop_table("store.dropped")
    requests = [f"{e['method']} {e['path']}" for e in server.storage.exchanges]
    assert requests == []
    # The listener does see this client: a read of the metadata file reaches it.
    outcome(lambda: table.io.new_input(table.metadata_location).open().read())
    assert server.storage.exchanges
    observe({"scheme": table.metadata_location.split(":")[0], "storage requests": requests})


@main_servers
def test_namespace_property_updates(server, observe):
    """What each kind of update changes, also when the server answers with an error."""
    catalog = server.catalog()
    updates = {
        "set": (set(), {"new": "1"}),
        "remove": ({"owner"}, {}),
        "remove two": ({"owner", "second"}, {}),
        "set and remove in one request": ({"owner"}, {"new": "1"}),
        "set, and remove a missing key": ({"missing"}, {"new": "1"}),
    }
    seen = {}
    for n, (label, (removals, changes)) in enumerate(updates.items()):
        namespace = f"props{n}"
        catalog.create_namespace(namespace, {"owner": "team", "second": "2"})
        start = len(server.proxy.exchanges)
        results = [outcome(lambda: catalog.update_namespace_properties(namespace, removals, changes))]
        results.append(catalog.load_namespace_properties(namespace))
        # The same request again: does a second run repair the namespace?
        results.append(outcome(lambda: catalog.update_namespace_properties(namespace, removals, changes)))
        results.append(catalog.load_namespace_properties(namespace))
        # What a new diff would send after that: the sets are done, so only the removals are left.
        left = removals & set(catalog.load_namespace_properties(namespace))
        results.append(
            outcome(lambda: catalog.update_namespace_properties(namespace, left)) if left else "nothing left"
        )
        results.append(catalog.load_namespace_properties(namespace))
        names = (
            "result",
            "properties",
            "again",
            "properties after again",
            "only the removals",
            "properties at the end",
        )
        seen[label] = dict(zip(names, results, strict=True))
        if label == "set and remove in one request":
            observe.example(
                "polaris-1.10.0",
                "polaris-partial-update-with-409",
                "Polaris answers 409, but the next read shows that it applied the set. The same request fails again. "
                "A request with only the removal works.",
                server.proxy.exchanges[start:],
            )
    seen["three runs with a location without a slash"] = _three_runs(server, catalog, observe)
    # The same request without PyIceberg.
    catalog.create_namespace("props_raw", {"owner": "team"})
    status, _ = server.raw("POST", "namespaces/props_raw/properties", {"removals": ["owner"], "updates": {"new": "1"}})
    seen["set and remove without PyIceberg"] = {
        "status": status,
        "properties": catalog.load_namespace_properties("props_raw"),
    }
    observe(seen)


def _three_runs(server, catalog, observe) -> dict:
    """What a tool does that sends each new diff in one request."""
    location = "s3://contract/warehouse/runs"
    catalog.create_namespace("runs", {"location": location, "team": "a"})
    declared = {"location": location, "new": "1"}
    start = len(server.proxy.exchanges)
    seen = {}
    for run in ("run 1", "run 2", "run 3"):
        stored = catalog.load_namespace_properties("runs")
        sets = {k: v for k, v in declared.items() if stored.get(k) != v}
        removals = stored.keys() - declared.keys()
        result = "no difference"
        if sets or removals:
            result = outcome(lambda: catalog.update_namespace_properties("runs", removals, sets))
        seen[run] = {"set": sorted(sets), "remove": sorted(removals), "result": result}
    observe.example(
        "polaris-1.10.0",
        "polaris-location-never-converges",
        "The declared location has no slash at the end. Polaris stores it with one, so each new diff sets it again "
        "next to the removal, and each request gets 409.",
        server.proxy.exchanges[start:],
    )
    stored = catalog.load_namespace_properties("runs")
    if removals := stored.keys() - declared.keys():
        seen["the removal in its own request"] = outcome(lambda: catalog.update_namespace_properties("runs", removals))
    seen["at the end"] = catalog.load_namespace_properties("runs")
    return seen


@full_servers
def test_metadata_cleanup(server, observe, caplog):
    from .recorder import Reply

    catalog = server.catalog()
    catalog.create_namespace("clean")
    enabled = {"write.metadata.delete-after-commit.enabled": "true", "write.metadata.previous-versions-max": "1"}
    table = catalog.create_table("clean.t", schema(), properties=enabled)
    commits = [outcome(lambda n=n: table.transaction().set_properties(n=str(n)).commit_transaction()) for n in range(3)]
    methods = [f"{e['method']} {e['status']}" for e in server.storage.exchanges]
    server.storage.exchanges.clear()
    server.storage.inject("*", ".", Reply(403))
    with caplog.at_level(logging.WARNING):
        denied = outcome(lambda: table.transaction().set_properties(n="denied").commit_transaction())
    observe(
        {
            "commits": commits,
            "storage requests": methods,
            "commit with denied storage": denied,
            "denied storage requests": [f"{e['method']} {e['status']}" for e in server.storage.exchanges],
            "warning": "Failed to delete metadata file" in caplog.text,
            "committed": catalog.load_table("clean.t").properties["n"],
        }
    )


@full_servers
def test_delegation_header(server, observe):
    catalog = server.catalog()
    catalog.create_namespace("deleg")
    catalog.create_table("deleg.t", schema())
    seen = {}
    forms = {
        "not set": None,
        "vending": "vended-credentials",
        "signing": "remote-signing",
        "vending and signing": "vended-credentials,remote-signing",
        "none": "none",
        "empty": "",
    }
    loads = []
    logins = {"metadata rights only": {}}
    if server.engine[0]:
        logins["data rights"] = {"auth": oauth2(f"{server.proxy.uri}/v1/oauth/tokens", *server.engine)}
    for rights, login in logins.items():
        for label, form in forms.items():
            client = server.catalog(**{**login, "header.X-Iceberg-Access-Delegation": form})
            tables = []
            start = len(server.proxy.exchanges)
            result = outcome(lambda: tables.append(client.load_table("deleg.t")))
            if rights == "metadata rights only" and label in ("not set", "empty"):
                loads += server.proxy.exchanges[start:]
            seen[f"{rights}: {label}"] = {
                "header sent": server.proxy.exchanges[-1]["headers"].get("X-Iceberg-Access-Delegation"),
                "load": result,
                "write": steps(
                    create=lambda: client.create_table("deleg.t2", schema()),
                    load=lambda: tables.append(client.load_table("deleg.t2")),
                    commit=lambda: add_columns(tables[-1]),
                ),
                "sensitive config entries": sum(map(is_sensitive_key, tables[0].config)) if tables else None,
            }
            outcome(lambda: catalog.drop_table("deleg.t2"))
    observe.example(
        "polaris-1.10.0",
        "polaris-default-delegation-denied",
        "A principal with only metadata rights loads a table: 403 with the default header of PyIceberg, 200 with an "
        "empty one.",
        loads,
    )
    observe(seen)


@main_servers
def test_views(server, observe):
    catalog = server.catalog()
    catalog.create_namespace("views")
    empty = catalog.list_views("views")
    catalog.create_view("views.v", schema(), view_version("views"))
    seen = {
        "empty listing": empty,
        "list": catalog.list_views("views"),
        "tables list shows the view": ("views", "v") in catalog.list_tables("views"),
        "load": outcome(lambda: catalog.load_view("views.v")),
        "stable uuid": catalog.load_view("views.v").metadata.view_uuid
        == catalog.load_view("views.v").metadata.view_uuid,
        "load the view as a table": outcome(lambda: catalog.load_table("views.v")),
        "drop namespace that holds only the view": outcome(lambda: catalog.drop_namespace("views")),
        "view after that": outcome(lambda: catalog.load_view("views.v")),
        "drop the view": outcome(lambda: catalog.drop_view("views.v")),
        "drop a missing view": outcome(lambda: catalog.drop_view("views.v")),
        "drop the empty namespace": outcome(lambda: catalog.drop_namespace("views")),
    }
    observe(seen)


@main_servers
def test_failures(server, observe):
    from pyiceberg.types import LongType

    catalog = server.catalog()
    catalog.create_namespace("fail", {"a": "b"})
    first = catalog.create_table("fail.t", schema())
    stale = catalog.load_table("fail.t")
    first.update_schema().add_column("x", LongType()).commit()
    seen = {
        "create existing namespace": outcome(lambda: catalog.create_namespace("fail")),
        "load missing namespace": outcome(lambda: catalog.load_namespace_properties("missing")),
        "update missing namespace": outcome(lambda: catalog.update_namespace_properties("missing", updates={"a": "b"})),
        "drop missing namespace": outcome(lambda: catalog.drop_namespace("missing")),
        "drop namespace with a table": outcome(lambda: catalog.drop_namespace("fail")),
        "list tables of a missing namespace": outcome(lambda: catalog.list_tables("missing")),
        "list views of a missing namespace": outcome(lambda: catalog.list_views("missing")),
        "create existing table": outcome(lambda: catalog.create_table("fail.t", schema())),
        "create table in a missing namespace": outcome(lambda: catalog.create_table("missing.t", schema())),
        "load missing table": outcome(lambda: catalog.load_table("fail.missing")),
        "drop missing table": outcome(lambda: catalog.drop_table("fail.missing")),
        "load missing view": outcome(lambda: catalog.load_view("fail.missing")),
        "commit on a stale schema": outcome(lambda: stale.update_schema().add_column("y", LongType()).commit()),
        "columns after the refused commit": catalog.load_table("fail.t").schema().column_names,
        "remove a property that is not set": outcome(lambda: catalog.update_namespace_properties("fail", {"zz"})),
        "set and remove the same key": outcome(lambda: catalog.update_namespace_properties("fail", {"a"}, {"a": "c"})),
        "empty property update": outcome(lambda: catalog.update_namespace_properties("fail")),
    }
    catalog.drop_table("fail.t")
    seen["commit on a dropped table"] = outcome(lambda: stale.transaction().set_properties(a="b").commit_transaction())
    observe(seen)


@full_servers
def test_listings_and_names(server, observe):
    catalog = server.catalog(**{"rest-page-size": "1"})
    for n in range(3):
        catalog.create_namespace(f"page{n}")
        catalog.create_table(f"page0.t{n}", schema())
        catalog.create_view(f"page0.v{n}", schema(), view_version("page0"))
    seen = {}
    for kind, call, path in (
        ("namespaces", lambda: [n for n in catalog.list_namespaces() if n[0].startswith("page")], "/namespaces\\?"),
        ("tables", lambda: catalog.list_tables("page0"), "/tables\\?"),
        ("views", lambda: catalog.list_views("page0"), "/views\\?"),
    ):
        start = len(server.proxy.exchanges)
        listed = call()
        answers = [e["response"] for e in server.proxy.exchanges[start:] if re.search(path, e["path"])]
        largest = max(len(a.get("identifiers", a.get("namespaces", []))) for a in answers)
        seen[f"{kind}, page size 1"] = {
            "returned": sorted(listed),  # a missing or repeated name shows here
            "more than one page": len(answers) > 1,
            "server respects the size": largest == 1,
        }
    names = {
        "dot": ("na.me",),
        "space": ("na me",),
        "slash": ("na/me",),
        "percent": ("na%2Fme",),
        "unicode": ("námé",),
        "upper case": ("NaMe",),
        "nested": ("page1", "child"),
    }
    client = server.catalog()
    for label, namespace in names.items():
        identifier = (*namespace, f"t {label}" if label == "space" else namespace[-1])
        results = {
            "create namespace": outcome(lambda: client.create_namespace(namespace)),
            "create table": outcome(lambda: client.create_table(identifier, schema())),
            "load table": outcome(lambda: client.load_table(identifier)),
            "listing": _listing(client, namespace),
        }
        if label == "nested":
            results["top level listing shows it"] = namespace in client.list_namespaces()
            results["parent listing shows it"] = namespace in client.list_namespaces("page1")
            start = len(server.proxy.exchanges)
            results["drop parent"] = outcome(lambda: client.drop_namespace("page1"))
            results["load table after that"] = outcome(lambda: client.load_table(identifier))
            observe.example(
                "fixture-1.10.1",
                "fixture-drops-parent-of-a-namespace",
                "The fixture drops a namespace that still holds a nested namespace with a table. The table stays.",
                server.proxy.exchanges[start:],
            )
        results["drop table"] = outcome(lambda: client.drop_table(identifier))
        results["drop namespace"] = outcome(lambda: client.drop_namespace(namespace))
        seen[f"name with {label}"] = results
    observe(seen)


def _listing(catalog, namespace):
    listed = []
    result = outcome(lambda: listed.extend(catalog.list_tables(namespace)))
    return listed if result == "ok" else result


@full_servers
def test_sort_order(server, observe):
    from pyiceberg.table.sorting import SortField, SortOrder
    from pyiceberg.transforms import IdentityTransform

    catalog = server.catalog()
    catalog.create_namespace("sorts")
    catalog.create_table("sorts.t", schema(), sort_order=SortOrder(SortField(2, IdentityTransform())))
    table = catalog.load_table("sorts.t")
    created = [f.source_id for f in table.sort_order().fields]
    result = outcome(lambda: table.update_sort_order().desc("id", IdentityTransform()).commit())
    after = [f.source_id for f in catalog.load_table("sorts.t").sort_order().fields]
    observe({"create": created, "update": result, "after the update": after})


@full_servers
def test_format_version_3(server, observe):
    catalog = server.catalog()
    catalog.create_namespace("v3")
    v3 = {"format-version": "3"}
    seen = {"create with PyIceberg": outcome(lambda: catalog.create_table("v3.p", schema(), properties=v3))}
    field = {"id": 1, "name": "id", "type": "int", "required": False}
    request = {"name": "t", "schema": {"type": "struct", "schema-id": 0, "fields": [field]}, "properties": v3}
    seen["create without PyIceberg"] = server.raw("POST", "namespaces/v3/tables", request)[0]
    seen["format version of the PyIceberg table"] = catalog.load_table("v3.p").metadata.format_version
    seen["load"] = outcome(lambda: catalog.load_table("v3.t"))
    table = catalog.load_table("v3.t")
    seen["format version"] = table.metadata.format_version
    seen["add a column"] = outcome(lambda: _add_long(table))
    seen["set a property"] = outcome(lambda: table.transaction().set_properties(a="b").commit_transaction())
    seen["upgrade a v2 table"] = outcome(
        lambda: catalog.create_table("v3.v2", schema()).transaction().upgrade_table_version(3).commit_transaction()
    )
    loaded = catalog.load_table("v3.t")
    seen["columns and properties"] = [loaded.schema().column_names, loaded.properties.get("a")]
    seen["drop"] = outcome(lambda: catalog.drop_table("v3.t"))
    observe(seen)


def _add_long(table) -> None:
    from pyiceberg.types import LongType

    table.update_schema().add_column("x", LongType()).commit()


@pytest.mark.parametrize("server", _params([FIXTURE]), indirect=True)
def test_no_auth(server, observe):
    server.catalog().list_namespaces()
    sent = [e["credential_sent"] for e in server.proxy.exchanges]
    assert sent == [False, False]
    observe({"credential sent": any(sent)})


@pytest.mark.parametrize("server", _params(i for i in IMAGES if i.kind == "polaris"), indirect=True)
def test_auth_modes(server, observe):
    from .recorder import Recorder

    same_host = f"{server.proxy.uri}/v1/oauth/tokens"
    credential = "contract-root:sentinel-root-client-secret"
    scope = "PRINCIPAL_ROLE:ALL"
    no_auth = {"auth": None}
    with Recorder(server.proxy.upstream) as issuer:  # the same issuer at another address
        other_host = f"{issuer.uri}/v1/oauth/tokens"
        modes = {
            "oauth2, same-host issuer": {"auth": oauth2(same_host)},
            "oauth2, separate issuer": {"auth": oauth2(other_host)},
            "credential, same-host issuer": {
                **no_auth,
                "credential": credential,
                "scope": scope,
                "oauth2-server-uri": same_host,
            },
            "credential, separate issuer": {
                **no_auth,
                "credential": credential,
                "scope": scope,
                "oauth2-server-uri": other_host,
            },
            "credential, no issuer set": {**no_auth, "credential": credential, "scope": scope},
            "static token": {**no_auth, "token": server.token()},
            "none": {"auth": {"type": "noop"}},
            "oauth2, wrong secret": {"auth": oauth2(same_host, secret="sentinel-wrong")},
            "credential, wrong secret": {
                **no_auth,
                "credential": "contract-root:sentinel-wrong",
                "scope": scope,
                "oauth2-server-uri": same_host,
            },
            "static token, not valid": {**no_auth, "token": "sentinel-wrong"},
        }
        seen = {}
        for name, settings in modes.items():
            issuer.exchanges.clear()
            seen[name] = {**_write(server, settings, name), "separate issuer used": bool(issuer.exchanges)}
    server.secrets.add("sentinel-wrong")
    observe(seen)


def _write(server, settings, name) -> dict[str, str]:
    """Each step on its own: a role can be able to create a table and not to load it."""
    namespace = "auth" + "".join(c for c in name if c.isalnum())
    made = []
    return steps(
        connect=lambda: made.append(server.catalog(**settings)),
        create_namespace=lambda: made[0].create_namespace(namespace),
        create_table=lambda: made[0].create_table(f"{namespace}.t", schema()),
        load=lambda: made.append(made[0].load_table(f"{namespace}.t")),
        commit=lambda: add_columns(made[1]),
    )


@pytest.mark.parametrize("server", _params(i for i in IMAGES if i.kind == "polaris"), indirect=True)
def test_denied(server, observe):
    """A principal without any grant."""
    admin = server.catalog()
    admin.create_namespace("denied")
    table = admin.create_table("denied.t", schema())
    admin.create_view("denied.v", schema(), view_version("denied"))
    login = {"auth": oauth2(f"{server.proxy.uri}/v1/oauth/tokens", *server.denied)}
    start = outcome(lambda: server.catalog(**login))
    seen = {"start": start}
    if start == "ok":
        nobody = server.catalog(**login)
        seen |= {
            "list_namespaces": outcome(lambda: nobody.list_namespaces()),
            "list_tables": outcome(lambda: nobody.list_tables("denied")),
            "load_table": outcome(lambda: nobody.load_table("denied.t")),
            "list_views": outcome(lambda: nobody.list_views("denied")),
            "load_view": outcome(lambda: nobody.load_view("denied.v")),
            "drop_view": outcome(lambda: nobody.drop_view("denied.v")),
            "create_table": outcome(lambda: nobody.create_table("denied.x", schema())),
            "drop_table": outcome(lambda: nobody.drop_table("denied.t")),
            "drop_namespace": outcome(lambda: nobody.drop_namespace("denied")),
        }
    seen["table unchanged"] = admin.load_table("denied.t").metadata.table_uuid == table.metadata.table_uuid
    observe(seen)


@pytest.mark.parametrize("server", _params([POLARIS_SHORT_TOKENS]), indirect=True)
def test_long_pause(server, observe):
    """The token expires during a pause, and then PyIceberg writes."""
    issuer = f"{server.proxy.uri}/v1/oauth/tokens"
    clients = {
        "oauth2": server.catalog(auth=oauth2(issuer)),
        "legacy credential": server.catalog(
            auth=None,
            credential="contract-root:sentinel-root-client-secret",
            scope="PRINCIPAL_ROLE:ALL",
            **{"oauth2-server-uri": issuer},
        ),
        "static token": server.catalog(auth=None, token=server.token()),
    }
    time.sleep(SHORT_TOKEN_SECONDS + 2)
    seen = {}
    for name, client in clients.items():
        start = len(server.proxy.exchanges)
        before = len(server.proxy.calls("POST", "/namespaces$"))
        result = outcome(lambda: client.create_namespace(f"after {name}"))
        seen[name] = {"write": result, "sent": len(server.proxy.calls("POST", "/namespaces$")) - before}
        if name == "legacy credential":
            observe.example(
                "polaris-1.10.0-short-tokens",
                "pyiceberg-repeats-a-write-after-401",
                "The token expired. PyIceberg sends the create, gets 401, logs in and sends the create again.",
                server.proxy.exchanges[start:],
            )
    observe(seen)

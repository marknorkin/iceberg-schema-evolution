"""
What real REST catalog servers do with PyIceberg. Needs Docker; run with `uv run task contract`.

Each script compares what it saw with `expected/<server>.json`. A recorded failure is a passing script: the results
state what happens, not what should happen. `CONTRACT_RECORD=1` replaces the results and the traces.
"""

import logging
import re
import time
import warnings

import pytest

from iceberg_schema_evolution.models import is_refused_table_property

from .recorder import is_sensitive_key
from .servers import FIXTURE, IMAGES, POLARIS_SHORT_TOKENS, SHORT_TOKEN_SECONDS, running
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
# These have an external token issuer.
external_issuer_servers = pytest.mark.parametrize(
    "server", _params(i for i in IMAGES if i.external_issuer), indirect=True
)

DELEGATION_FORMS = {
    "not set": None,
    "vending": "vended-credentials",
    "signing": "remote-signing",
    "vending and signing": "vended-credentials,remote-signing",
    "none": "none",
    "empty": "",
}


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
        "config keys": sorted(k for k in loaded.config if not is_sensitive_key(k) and not is_refused_table_property(k)),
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


@external_issuer_servers
def test_namespace_location_changes(server, observe):
    """A location that changes or goes after the create, also next to an ordinary property."""
    catalog = server.catalog()
    base = "s3://contract/warehouse"
    seen = {}

    def step(label, namespace, removals=(), updates=None):
        result = outcome(lambda: catalog.update_namespace_properties(namespace, set(removals), updates or {}))
        seen[label] = {"result": result, "properties": catalog.load_namespace_properties(namespace)}

    catalog.create_namespace("moves", {"location": f"{base}/moves", "owner": "team"})
    seen["created without a slash"] = catalog.load_namespace_properties("moves")
    stored = seen["created without a slash"]["location"]
    step("set the stored value", "moves", updates={"location": stored})
    step("add or remove the slash", "moves", updates={"location": stored[:-1] if stored[-1] == "/" else f"{stored}/"})
    step("another path", "moves", updates={"location": f"{base}/moved"})
    start = len(server.proxy.exchanges)
    step("another path, with a set and a removal", "moves", {"owner"}, {"location": f"{base}/again", "new": "1"})
    observe.example(
        "lakekeeper-0.15.3",
        "lakekeeper-refuses-a-location-change",
        "Lakekeeper refuses a request that holds a location. It does not apply the other changes in it.",
        server.proxy.exchanges[start:],
    )
    step("a path outside the warehouse, with a set", "moves", updates={"location": "gs://elsewhere/x", "bad": "1"})
    step("remove", "moves", {"location"})
    step("remove, with a set", "moves", {"location"}, {"last": "1"})
    seen["create outside the warehouse"] = outcome(
        lambda: catalog.create_namespace("outside", {"location": "s3://elsewhere/x"})
    )
    observe(seen)


@external_issuer_servers
def test_key_case(server, observe):
    """Upper case in a key, and two keys that differ only in case."""
    catalog = server.catalog()
    keys = {"Owner.Team": "a", "owner.team": "b"}
    seen = {"create a namespace": outcome(lambda: catalog.create_namespace("cases", keys))}
    if seen["create a namespace"] != "ok":
        catalog.create_namespace("cases", {"owner.team": "b"})
    calls = {
        "set on a namespace": lambda: catalog.update_namespace_properties("cases", updates={"Other.Key": "c"}),
        "remove another spelling from a namespace": lambda: catalog.update_namespace_properties(
            "cases", {"OWNER.TEAM"}
        ),
        "create a table": lambda: catalog.create_table("cases.t", schema(), properties=keys),
        "remove one spelling from a table": lambda: (
            catalog.load_table("cases.t").transaction().remove_properties("Owner.Team").commit_transaction()
        ),
    }
    seen |= {label: outcome(call) for label, call in calls.items()}
    stored = catalog.load_namespace_properties("cases"), catalog.load_table("cases.t").properties
    for kind, properties in zip(("namespace", "table"), stored, strict=True):
        seen[f"{kind} keys at the end"] = sorted(k for k in properties if k.lower() in ("owner.team", "other.key"))
    observe(seen)


@external_issuer_servers
def test_change_added_keys(server, observe):
    """Can a client remove or set each key that the server adds? And one of the client with the prefix of Nessie?"""
    catalog = server.catalog()
    catalog.create_namespace("mark")
    catalog.create_table("mark.t", schema(), properties={"nessie.user": "theirs"})

    def update_table(change):
        change(catalog.load_table("mark.t").transaction()).commit_transaction()

    def update_namespace(**change):
        catalog.update_namespace_properties("mark", **change)

    kinds = {
        "namespace": (
            lambda: catalog.load_namespace_properties("mark"),
            lambda key: update_namespace(removals={key}),
            lambda key: update_namespace(updates={key: "mine"}),
        ),
        "table": (
            lambda: dict(catalog.load_table("mark.t").properties),
            lambda key: update_table(lambda t: t.remove_properties(key)),
            lambda key: update_table(lambda t: t.set_properties({key: "mine"})),
        ),
    }
    seen = {}
    for kind, (read, remove, put) in kinds.items():
        for key in sorted(read().keys() - {"location"}):
            removed = outcome(lambda: remove(key))
            still_there = key in read()
            result = outcome(lambda: put(key))
            stored = read().get(key) == "mine"
            seen[f"{kind}: {key}"] = {
                "remove": removed,
                "there after the removal": still_there,
                "set": result,
                "holds the set value": stored,
            }
    observe(seen)


@external_issuer_servers
def test_table_config(server, observe):
    """What the answer to a table load tells the client about storage, for each form of the delegation header."""
    catalog = server.catalog()
    catalog.create_namespace("conf")
    catalog.create_table("conf.t", schema())
    logins = {"all rights": {}}
    if server.reader[0]:
        logins["reader"] = {"auth": server.login(*server.reader)}
    seen = {}
    for rights, login in logins.items():
        for label, form in DELEGATION_FORMS.items():
            table = server.catalog(**{**login, "header.X-Iceberg-Access-Delegation": form}).load_table("conf.t")
            seen[f"{rights}: {label}"] = {
                "Python class that the server names": table.config.get("py-io-impl"),
                "offers remote signing": "s3.signer.endpoint" in table.config,
            }
    observe(seen)


@external_issuer_servers
def test_keys_that_change_with_other_objects(server, observe):
    """Which keys of an object change when a client changes only another object?"""
    catalog = server.catalog()
    catalog.create_namespace("still", {"a": "b"})
    catalog.create_table("still.t", schema())

    def read():
        table = catalog.load_table("still.t")
        return catalog.load_namespace_properties("still"), dict(table.properties), table.metadata_location

    # Only one commit is between the first two reads.
    catalog.create_namespace("busy")
    other = catalog.create_table("busy.t", schema())
    before = read()
    add_columns(other)
    after = read()
    add_columns(catalog.load_table("still.t"))
    own = read()
    observe(
        {
            "namespace keys, other object": changed_keys(before[0], after[0]),
            "table keys, other object": changed_keys(before[1], after[1]),
            "metadata location changes, other object": before[2] != after[2],
            "namespace keys, commit to its table": changed_keys(after[0], own[0]),
            "table keys, own commit": changed_keys(after[1], own[1]),
        }
    )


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
    from pyiceberg.io import load_file_io

    catalog = server.catalog()
    # PyIceberg turns each error of the cleanup after a commit into a warning.
    with warnings.catch_warnings(record=True) as given:
        warnings.simplefilter("always", UserWarning)
        catalog.create_namespace("store")
        catalog.create_table("store.t", schema())
        table = catalog.load_table("store.t")
        add_columns(table)
        table.update_spec().add_identity("name").commit()
        table.transaction().set_properties(owner="team").commit_transaction()
        catalog.list_tables("store")
        catalog.create_table("store.dropped", schema())
        catalog.drop_table("store.dropped")
    assert [str(w.message) for w in given if issubclass(w.category, UserWarning)] == []
    requests = [f"{e['method']} {e['path']}" for e in server.storage.exchanges]
    assert requests == []
    seen = {"scheme": table.metadata_location.split(":")[0], "storage requests": requests}
    # The listener does see this client: a read of the metadata file reaches it.
    read = outcome(lambda: table.io.new_input(table.metadata_location).open().read())
    if server.image.external_issuer:
        # The server names a storage client that needs `s3fs`, which is not installed. A storage request of the
        # calls above would raise the same error, or give a warning in the cleanup after a commit. Another client
        # shows that the listener works.
        seen["read a file with the storage client that the server names"] = read
        settings = {**server.client, "s3.endpoint": server.storage.uri, "s3.region": "us-east-1"}
        outcome(lambda: load_file_io(settings).new_input(table.metadata_location).open().read())
    assert server.storage.exchanges
    observe(seen)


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
                "lakekeeper-0.15.3",
                "lakekeeper-applies-an-update-that-pyiceberg-reports-as-failed",
                "Lakekeeper applies the update and answers 200 without `missing`. PyIceberg 0.12.0 needs it, so "
                "it raises ValidationError. The next read shows both changes.",
                server.proxy.exchanges[start : start + 2],
            )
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
    with caplog.at_level(logging.WARNING), warnings.catch_warnings(record=True) as given:
        warnings.simplefilter("always", UserWarning)
        denied = outcome(lambda: table.transaction().set_properties(n="denied").commit_transaction())
    seen = {
        "commits": commits,
        "storage requests": methods,
        "commit with denied storage": denied,
        "denied storage requests": [f"{e['method']} {e['status']}" for e in server.storage.exchanges],
        "warning": "Failed to delete metadata file" in caplog.text,
        "committed": catalog.load_table("clean.t").properties["n"],
    }
    if server.image.external_issuer:
        seen["Python warning"] = [str(w.message) for w in given if w.category is UserWarning]
        seen["old metadata files in the log"] = len(catalog.load_table("clean.t").metadata.metadata_log)
    observe(seen)


@full_servers
def test_delegation_header(server, observe):
    catalog = server.catalog()
    catalog.create_namespace("deleg")
    catalog.create_table("deleg.t", schema())
    seen = {}
    loads = []
    # Root on Lakekeeper and Nessie may do everything.
    logins = {"all rights" if server.image.external_issuer else "metadata rights only": {}}
    if server.engine[0]:
        logins["data rights"] = {"auth": server.login(*server.engine)}
    if server.reader[0]:
        logins["reader"] = {"auth": server.login(*server.reader)}
    for rights, login in logins.items():
        for label, form in DELEGATION_FORMS.items():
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
    external = server.image.external_issuer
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
        **({"value of that key": catalog.load_namespace_properties("fail").get("a")} if external else {}),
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
    request["stage-create"] = False  # the default, but Nessie answers 500 without it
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


@pytest.mark.parametrize("server", _params(i for i in IMAGES if i.kind != "fixture"), indirect=True)
def test_auth_modes(server, observe):
    from .recorder import Recorder

    same_host = f"{server.proxy.uri}/v1/oauth/tokens"
    credential = "contract-root:sentinel-root-client-secret"
    scope = server.scope
    no_auth = {"auth": None}
    base, slash, path = server.token_url.partition("/v1/" if server.image.kind == "polaris" else "/realms/")
    working = same_host if server.image.kind == "polaris" else server.token_url
    with Recorder(base) as issuer:  # the same issuer at another address
        other_host = f"{issuer.uri}{slash}{path}"
        modes = {
            "oauth2, same-host issuer": {"auth": server.login(token_url=same_host)},
            "oauth2, separate issuer": {"auth": server.login(token_url=other_host)},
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
            "oauth2, wrong secret": {"auth": server.login(secret="sentinel-wrong", token_url=working)},
            "credential, wrong secret": {
                **no_auth,
                "credential": "contract-root:sentinel-wrong",
                "scope": scope,
                "oauth2-server-uri": working,
            },
            "static token, not valid": {**no_auth, "token": "sentinel-wrong"},
        }
        if server.image.external_issuer:
            modes["credential, no scope set"] = {**no_auth, "credential": credential, "oauth2-server-uri": working}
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


@pytest.mark.parametrize("server", _params(i for i in IMAGES if i.kind != "fixture"), indirect=True)
def test_denied(server, observe):
    """A principal without any grant."""
    admin = server.catalog()
    admin.create_namespace("denied")
    table = admin.create_table("denied.t", schema())
    admin.create_view("denied.v", schema(), view_version("denied"))
    login = {"auth": server.login(*server.denied)}
    start = outcome(lambda: server.catalog(**login))
    seen = {"start": start}
    if start == "ok":
        first = len(server.proxy.exchanges)
        nobody = server.catalog(**login)
        nobody_lists = outcome(lambda: nobody.list_namespaces())
        observe.example(
            "nessie-0.110.2",
            "nessie-answers-500-to-a-denied-call",
            "A principal without any grant lists the namespaces. Nessie answers 500, not 403.",
            server.proxy.exchanges[first:],
        )
        seen |= {"list_namespaces": nobody_lists, **_denied_calls(nobody)}
    if server.reader[0]:
        reader = server.catalog(auth=server.login(*server.reader))
        seen["reader"] = {
            "list_namespaces": outcome(lambda: reader.list_namespaces()),
            **_denied_calls(reader),
            "commit": outcome(lambda: add_columns(reader.load_table("denied.t"))),
            "metadata unchanged after the commit": (
                admin.load_table("denied.t").metadata_location == table.metadata_location
            ),
            "update_namespace_properties": outcome(
                lambda: reader.update_namespace_properties("denied", updates={"a": "b"})
            ),
            "create_namespace": outcome(lambda: reader.create_namespace("denied2")),
        }
    seen["table unchanged"] = admin.load_table("denied.t").metadata.table_uuid == table.metadata.table_uuid
    observe(seen)


def _denied_calls(client) -> dict[str, str]:
    return {
        "list_tables": outcome(lambda: client.list_tables("denied")),
        "load_table": outcome(lambda: client.load_table("denied.t")),
        "list_views": outcome(lambda: client.list_views("denied")),
        "load_view": outcome(lambda: client.load_view("denied.v")),
        "drop_view": outcome(lambda: client.drop_view("denied.v")),
        "create_table": outcome(lambda: client.create_table("denied.x", schema())),
        "drop_table": outcome(lambda: client.drop_table("denied.t")),
        "drop_namespace": outcome(lambda: client.drop_namespace("denied")),
    }


@pytest.mark.parametrize("server", _params([POLARIS_SHORT_TOKENS]), indirect=True)
def test_long_pause(server, observe):
    """The token expires during a pause, and then PyIceberg writes."""
    issuer = f"{server.proxy.uri}/v1/oauth/tokens"
    clients = {
        "oauth2": server.catalog(auth=server.login(token_url=issuer)),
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

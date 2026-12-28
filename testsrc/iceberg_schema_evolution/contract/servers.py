"""The pinned REST catalog servers, and how to start one next to an S3 store."""

import json
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from typing import Any

from .recorder import Recorder

S3MOCK = "adobe/s3mock:5.2.3@sha256:ab01a6946750f451ca215a47e91030695b260e4003b8a5a6201d25029b8fca92"
# Lakekeeper and Nessie have no token endpoint. Keycloak issues their tokens.
KEYCLOAK = "quay.io/keycloak/keycloak:26.8.4@sha256:d6fa62cdbf02f731d58ecc23d26dc90d3696a7bd839d6452189ad19b454bb165"
# Lakekeeper keeps its catalog in Postgres and its grants in OpenFGA.
POSTGRES = "postgres:17-alpine@sha256:84962f84a57fd2e6333de040999ad81cb6497e10bbf428579955fec06c5db325"
OPENFGA = "openfga/openfga:v1.23.1@sha256:f13741663ffebe9ad606fe9f6ed8b38120f55555cf91cdc6e7f322f642517f54"
BUCKET = "contract"
REALM = "POLARIS"
# Synthetic credentials. They exist only inside the containers of one test run.
ROOT_ID, ROOT_SECRET = "contract-root", "sentinel-root-client-secret"
S3_KEY, S3_SECRET = "sentinel-s3-access-key", "sentinel-s3-secret-key"
POLARIS_SCOPE = "PRINCIPAL_ROLE:ALL"
KEYCLOAK_SCOPE = "openid"
KEYCLOAK_CLIENTS = {  # client id -> secret
    ROOT_ID: ROOT_SECRET,
    "nobody": "sentinel-nobody-client-secret",
    "reader": "sentinel-reader-client-secret",
}
ADMIN_PASSWORD, DATABASE_PASSWORD = "sentinel-keycloak-admin", "sentinel-database"
S3_INTERNAL = "http://s3:9090"  # the store, as the servers see it
SHORT_TOKEN_SECONDS = 4
# An empty value asks for no storage credentials. PyIceberg asks for them if the header is not set.
NO_DELEGATION = {"header.X-Iceberg-Access-Delegation": ""}


REPOSITORIES = {
    "fixture": "apache/iceberg-rest-fixture",
    "polaris": "apache/polaris",
    "lakekeeper": "quay.io/lakekeeper/catalog",
    "nessie": "ghcr.io/projectnessie/nessie",
}
# The path before `/v1`, the port, and the port and path of the health check.
ENDPOINTS = {
    "fixture": ("", 8181, 8181, "/v1/config"),
    "polaris": ("/api/catalog", 8181, 8182, "/q/health/ready"),
    "lakekeeper": ("/catalog", 8181, 8181, "/health"),
    "nessie": ("/iceberg", 19120, 9000, "/q/health/ready"),
}


@dataclass(frozen=True)
class Image:
    name: str  # also the file name of its expected results and the directory of its traces
    kind: str
    tag: str
    digest: str
    full: bool = False  # runs every script; the others run the compatibility subset
    short_tokens: bool = False

    @property
    def external_issuer(self) -> bool:
        """True for a server without a token endpoint: Lakekeeper and Nessie."""
        return self.kind in ("lakekeeper", "nessie")

    @property
    def reference(self) -> str:
        return f"{REPOSITORIES[self.kind]}:{self.tag}@sha256:{self.digest}"


FIXTURE = Image(
    "fixture-1.10.1", "fixture", "1.10.1", "f7d679d30ac9c640bdeb2c015dff533cd3c8f1c7d491ebcb5d436f9a42db1d6f", True
)
POLARIS = Image(
    "polaris-1.10.0", "polaris", "1.10.0", "995bc8a05662032b966fb8de4e4fc0c20e08e10eb7cc0f48ee98eb9b1994c101", True
)
# Only for the script that waits until a token expires.
POLARIS_SHORT_TOKENS = Image("polaris-1.10.0-short-tokens", "polaris", "1.10.0", POLARIS.digest, short_tokens=True)
IMAGES = (
    FIXTURE,
    # A development build of Iceberg's main branch (revision 810f7d3), not a release.
    Image(
        "fixture-unreleased",
        "fixture",
        "latest",
        "8361786d5c18e09857a176bd417b270a23ec598f1887f767fa3512da014617eb",
        True,
    ),
    POLARIS,
    Image(
        "lakekeeper-0.15.3",
        "lakekeeper",
        "v0.15.3",
        "44c71546537d905e6b0a4c4e0b754998e0f8c65b6eab0b7b3c40849082dfb628",
        True,
    ),
    Image(
        "nessie-0.110.2", "nessie", "0.110.2", "ddf3938c4f381f8ac90b04b2db13e68136212fafa4575eecdc65f5eba6d557d6", True
    ),
    Image("polaris-1.9.1", "polaris", "1.9.1", "f2a9a03f4e6ef40045c629bbd0d83d404f638e5900759438f5f4b6711a93d61c"),
    Image("fixture-1.10.0", "fixture", "1.10.0", "df2e9dd421928b7aab01557678ce8e2bb73064d0e253baebd72adad3439ffc2e"),
    Image("fixture-1.9.2", "fixture", "1.9.2", "96b708651ed7f8ead8db584bb9270bcc6406025e69ef2c212a866ee76e1862a5"),
    Image("fixture-1.9.1", "fixture", "1.9.1", "1cd0b86579b423cf260508bc8bdbb0220268f2447b86ddef71482baf74aca1d7"),
    Image("fixture-1.9.0", "fixture", "1.9.0", "78d4e0695f1152b5ed16879c33e5f5aab189474cb249bf1f473f01e6a23f8c76"),
    Image("fixture-1.8.1", "fixture", "1.8.1", "8921def9ab4e42df83972ee9d228d3d2c275100b55e6127cdf811b1f6bc53f72"),
)


@dataclass
class Server:
    image: Image
    proxy: Recorder  # PyIceberg reaches the server only through this proxy
    storage: Recorder  # every storage request of PyIceberg arrives here, never one of the server
    secrets: set[str]
    client: dict[str, Any] = field(default_factory=dict)  # the working client settings
    denied: tuple[str, str] = ("", "")  # a client id and secret without any grant (all except the fixture)
    engine: tuple[str, str] = ("", "")  # one that may read and write table data (Polaris; root may not)
    reader: tuple[str, str] = ("", "")  # one that may read metadata and not change it (Lakekeeper, Nessie)
    token_url: str = ""  # the token issuer, not through the proxy
    scope: str = POLARIS_SCOPE
    prefix: str = ""  # what the server puts between `/v1/` and the resource

    def catalog(self, **changes):
        from pyiceberg.catalog.rest import RestCatalog

        settings = {"uri": self.proxy.uri, **self.client, **changes}
        return RestCatalog("contract", **{k: v for k, v in settings.items() if v is not None})

    def token(self, client_id: str = ROOT_ID, secret: str = ROOT_SECRET) -> str:
        form = {"grant_type": "client_credentials", "client_id": client_id, "client_secret": secret}
        body = urllib.parse.urlencode({**form, "scope": self.scope}).encode()
        with urllib.request.urlopen(self.token_url, body, timeout=30) as response:
            token = json.load(response)["access_token"]
        self.secrets.add(token)
        return token

    def raw(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        """A request that does not go through PyIceberg or the proxy: setup, and what the server really holds."""
        headers = {"Content-Type": "application/json"}
        if self.token_url:
            headers["Authorization"] = f"Bearer {self.token()}"
        return _http(method, f"{self.proxy.upstream}/v1/{self.prefix}{path}", body, headers)

    def login(self, client_id: str = ROOT_ID, secret: str = ROOT_SECRET, token_url: str = "") -> dict[str, Any]:
        """The `auth` setting for a client of the token issuer."""
        settings = {"client_id": client_id, "client_secret": secret, "scope": self.scope}
        return {"type": "oauth2", "oauth2": {**settings, "token_url": token_url or self.token_url}}


def _http(method: str, url: str, body: Any = None, headers: dict[str, str] | None = None) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data, headers or {}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, json.loads(exc.read() or b"null")


@contextmanager
def running(image: Image):
    """The server, its S3 store, the recording proxy and the storage listener."""
    from testcontainers.core.container import DockerContainer
    from testcontainers.core.network import Network
    from testcontainers.core.wait_strategies import HttpWaitStrategy

    with Network() as network:
        s3 = (
            DockerContainer(S3MOCK)
            .with_network(network)
            .with_network_aliases("s3")
            .with_exposed_ports(9090)
            .with_env("COM_ADOBE_TESTING_S3MOCK_STORE_INITIAL_BUCKETS", BUCKET)
            .waiting_for(HttpWaitStrategy(9090, "/").for_status_code(200).with_startup_timeout(120))
        )
        base, port, health_port, health = ENDPOINTS[image.kind]
        ready = HttpWaitStrategy(health_port, health).for_status_code(200).with_startup_timeout(120)
        server = DockerContainer(image.reference).with_network(network).with_exposed_ports(*{port, health_port})
        for key, value in _environment(image).items():
            server = server.with_env(key, value)
        with s3, _keycloak(network) if image.external_issuer else nullcontext("") as token_url:
            with _lakekeeper_backends(network, server) if image.kind == "lakekeeper" else nullcontext():
                with server.waiting_for(ready):
                    s3_uri = f"http://{s3.get_container_host_ip()}:{s3.get_exposed_port(9090)}"
                    server_uri = f"http://{server.get_container_host_ip()}:{server.get_exposed_port(port)}"
                    with Recorder(server_uri + base) as proxy, Recorder(s3_uri) as storage:
                        started = Server(image, proxy, storage, {ROOT_SECRET, S3_KEY, S3_SECRET}, token_url=token_url)
                        started.client = _client(started, server_uri)
                        yield started


@contextmanager
def _keycloak(network):
    """A token issuer with a few clients. Yields its token URL on the host."""
    from testcontainers.core.container import DockerContainer
    from testcontainers.core.wait_strategies import HttpWaitStrategy

    keycloak = (
        DockerContainer(KEYCLOAK)
        .with_network(network)
        .with_network_aliases("idp")
        .with_exposed_ports(8080)
        .with_env("KC_BOOTSTRAP_ADMIN_USERNAME", "admin")
        .with_env("KC_BOOTSTRAP_ADMIN_PASSWORD", ADMIN_PASSWORD)
        .with_env("KC_HOSTNAME", "http://idp:8080")  # the issuer name in each token, also for a client on the host
        .with_command("start-dev")
        .waiting_for(HttpWaitStrategy(8080, "/realms/master").for_status_code(200).with_startup_timeout(120))
    )
    with keycloak:
        uri = f"http://{keycloak.get_container_host_ip()}:{keycloak.get_exposed_port(8080)}"
        form = {"grant_type": "password", "client_id": "admin-cli", "username": "admin", "password": ADMIN_PASSWORD}
        login = urllib.parse.urlencode(form).encode()
        with urllib.request.urlopen(f"{uri}/realms/master/protocol/openid-connect/token", login, timeout=30) as answer:
            headers = {
                "Authorization": f"Bearer {json.load(answer)['access_token']}",
                "Content-Type": "application/json",
            }
        clients = [
            {"clientId": name, "secret": secret, "serviceAccountsEnabled": True}
            for name, secret in KEYCLOAK_CLIENTS.items()
        ]
        realm = {"realm": BUCKET, "enabled": True, "sslRequired": "none", "clients": clients}
        status, answer = _http("POST", f"{uri}/admin/realms", realm, headers)
        assert status == 201, answer
        yield f"{uri}/realms/{BUCKET}/protocol/openid-connect/token"


@contextmanager
def _lakekeeper_backends(network, server):
    """The database and the grants store of Lakekeeper. Also creates its tables."""
    from testcontainers.core.container import DockerContainer
    from testcontainers.core.wait_strategies import HttpWaitStrategy
    from testcontainers.postgres import PostgresContainer

    database = PostgresContainer(POSTGRES, password=DATABASE_PASSWORD, username="postgres", dbname="postgres")
    openfga = (
        DockerContainer(OPENFGA)
        .with_network(network)
        .with_network_aliases("openfga")
        .with_exposed_ports(8080)
        .with_command("run")
        .waiting_for(HttpWaitStrategy(8080, "/healthz").for_status_code(200).with_startup_timeout(120))
    )
    with database.with_network(network).with_network_aliases("db"), openfga:
        migrate = DockerContainer(server.image).with_network(network).with_command("migrate")
        migrate.env = dict(server.env)
        with migrate:
            assert migrate.get_wrapped_container().wait(timeout=120)["StatusCode"] == 0, migrate.get_logs()
        server.with_command("serve")
        yield


def _environment(image: Image) -> dict[str, str]:
    aws = {"AWS_REGION": "us-east-1", "AWS_ACCESS_KEY_ID": S3_KEY, "AWS_SECRET_ACCESS_KEY": S3_SECRET}
    if image.kind == "fixture":
        return aws | {
            "CATALOG_WAREHOUSE": f"s3://{BUCKET}/warehouse",
            "CATALOG_IO__IMPL": "org.apache.iceberg.aws.s3.S3FileIO",
            "CATALOG_S3_ENDPOINT": S3_INTERNAL,
            "CATALOG_S3_PATH__STYLE__ACCESS": "true",
        }
    issuer = f"http://idp:8080/realms/{BUCKET}"
    if image.kind == "lakekeeper":
        database = f"postgresql://postgres:{DATABASE_PASSWORD}@db:5432/postgres"
        return {
            "LAKEKEEPER__PG_ENCRYPTION_KEY": "sentinel-encryption-key",
            "LAKEKEEPER__PG_DATABASE_URL_READ": database,
            "LAKEKEEPER__PG_DATABASE_URL_WRITE": database,
            "LAKEKEEPER__OPENID_PROVIDER_URI": issuer,
            "LAKEKEEPER__AUTHZ_BACKEND": "openfga",
            "LAKEKEEPER__OPENFGA__ENDPOINT": "http://openfga:8081",
        }
    if image.kind == "nessie":
        s3 = "nessie.catalog.service.s3.default-options"
        return {
            "nessie.version.store.type": "IN_MEMORY",
            "nessie.server.authentication.enabled": "true",
            "quarkus.oidc.auth-server-url": issuer,
            "quarkus.oidc.client-id": ROOT_ID,
            "nessie.server.authorization.enabled": "true",
            "nessie.server.authorization.rules.root": f"role=='service-account-{ROOT_ID}'",
            "nessie.server.authorization.rules.reader": "role=='service-account-reader' && op in ['VIEW_REFERENCE', "
            "'READ_ENTRIES', 'READ_ENTITY_VALUE', 'LIST_COMMIT_LOG', 'READ_CONTENT_KEY']",
            "nessie.catalog.default-warehouse": BUCKET,
            f"nessie.catalog.warehouses.{BUCKET}.location": f"s3://{BUCKET}/warehouse",
            f"{s3}.endpoint": S3_INTERNAL,
            f"{s3}.region": "us-east-1",
            f"{s3}.path-style-access": "true",
            f"{s3}.access-key": "urn:nessie-secret:quarkus:nessie.catalog.secrets.access-key",
            "nessie.catalog.secrets.access-key.name": S3_KEY,
            "nessie.catalog.secrets.access-key.secret": S3_SECRET,
        }
    settings = aws | {
        "POLARIS_BOOTSTRAP_CREDENTIALS": f"{REALM},{ROOT_ID},{ROOT_SECRET}",
        "polaris.realm-context.realms": REALM,
    }
    if image.short_tokens:
        settings["polaris.authentication.token-broker.max-token-generation"] = f"PT{SHORT_TOKEN_SECONDS}S"
    return settings


def _client(server: Server, server_uri: str) -> dict[str, Any]:
    if server.image.kind == "fixture":
        # The fixture does not say where its files are. The listener takes the place of the store for PyIceberg.
        return NO_DELEGATION | {
            "auth": {"type": "noop"},
            "s3.endpoint": server.storage.uri,
            "s3.access-key-id": S3_KEY,
            "s3.secret-access-key": S3_SECRET,
            "s3.region": "us-east-1",
        }
    if server.image.external_issuer:
        return _client_with_external_issuer(server, server_uri)
    server.token_url = f"{server.proxy.upstream}/v1/oauth/tokens"
    server.prefix = f"{BUCKET}/"
    storage = {
        "storageType": "S3",
        "allowedLocations": [f"s3://{BUCKET}/"],
        "region": "us-east-1",
        "endpoint": server.storage.uri,  # what the server tells clients
        "endpointInternal": S3_INTERNAL,  # what the server uses itself
        "stsUnavailable": True,
        "pathStyleAccess": True,
    }
    headers = {"Authorization": f"Bearer {server.token()}", "Content-Type": "application/json"}
    management = f"{server_uri}/api/management/v1"
    catalog = {
        "name": BUCKET,
        "type": "INTERNAL",
        "properties": {"default-base-location": f"s3://{BUCKET}/warehouse"},
        "storageConfigInfo": storage,
    }
    status, answer = _http("POST", f"{management}/catalogs", {"catalog": catalog}, headers)
    assert status == 201, answer

    def setup(method: str, path: str, body: Any) -> Any:
        status, answer = _http(method, f"{management}/{path}", body, headers)
        assert status in (200, 201, 204), (method, path, status)
        return answer

    def principal(name: str) -> tuple[str, str]:
        credentials = setup("POST", "principals", {"principal": {"name": name}})["credentials"]
        server.secrets.add(credentials["clientSecret"])
        return credentials["clientId"], credentials["clientSecret"]

    server.denied = principal("nobody")
    server.engine = principal("engine")
    setup("POST", "principal-roles", {"principalRole": {"name": "engine"}})
    setup("PUT", "principals/engine/principal-roles", {"principalRole": {"name": "engine"}})
    setup("POST", f"catalogs/{BUCKET}/catalog-roles", {"catalogRole": {"name": "engine"}})
    setup("PUT", f"principal-roles/engine/catalog-roles/{BUCKET}", {"catalogRole": {"name": "engine"}})
    grant = {"grant": {"type": "catalog", "privilege": "CATALOG_MANAGE_CONTENT"}}
    setup("PUT", f"catalogs/{BUCKET}/catalog-roles/engine/grants", grant)
    return NO_DELEGATION | {
        "warehouse": BUCKET,
        "header.Polaris-Realm": REALM,
        "auth": server.login(token_url=f"{server.proxy.uri}/v1/oauth/tokens"),
        # The listener forwards to the store, which accepts any key.
        "s3.access-key-id": S3_KEY,
        "s3.secret-access-key": S3_SECRET,
    }


def _client_with_external_issuer(server: Server, server_uri: str) -> dict[str, Any]:
    server.scope = KEYCLOAK_SCOPE
    server.secrets |= {*KEYCLOAK_CLIENTS.values(), ADMIN_PASSWORD, DATABASE_PASSWORD}
    server.denied = ("nobody", KEYCLOAK_CLIENTS["nobody"])
    server.reader = ("reader", KEYCLOAK_CLIENTS["reader"])
    if server.image.kind == "lakekeeper":
        _create_warehouse(server, f"{server_uri}/management/v1")
    headers = {"Authorization": f"Bearer {server.token()}"}
    status, config = _http("GET", f"{server.proxy.upstream}/v1/config?warehouse={BUCKET}", None, headers)
    assert status == 200, config
    server.prefix = ({**config["defaults"], **config["overrides"]})["prefix"] + "/"

    def through_the_recorders(_method: str, _path: str, answer: Any) -> Any:
        """
        Both servers tell clients their own address and the one of the store. Replace them with the recorders.

        If `s3fs` is installed, Nessie refuses to sign the address of the listener (403 "URI not allowed for signing").
        This replacement causes that answer. Do not record it as a behaviour of Nessie.
        """
        text = json.dumps(answer).replace(S3_INTERNAL, server.storage.uri)
        return json.loads(text.replace(server.proxy.upstream, server.proxy.uri))

    server.proxy.rewrite = through_the_recorders
    keys = {"s3.access-key-id": S3_KEY, "s3.secret-access-key": S3_SECRET}
    return NO_DELEGATION | {"warehouse": BUCKET, "auth": server.login()} | keys


def _create_warehouse(server: Server, management: str) -> None:
    def setup(method: str, path: str, body: Any = None, token: str = "") -> Any:
        headers = {"Authorization": f"Bearer {token or server.token()}", "Content-Type": "application/json"}
        status, answer = _http(method, f"{management}/{path}", body, headers)
        assert status in (200, 201, 204), (method, path, status, answer)
        return answer

    setup("POST", "bootstrap", {"accept-terms-of-use": True})
    profile = {
        "type": "s3",
        "bucket": BUCKET,
        "key-prefix": "warehouse",
        "endpoint": S3_INTERNAL,
        "region": "us-east-1",
        "path-style-access": True,
        "flavor": "s3-compat",
        "sts-enabled": False,
    }
    keys = {"aws-access-key-id": S3_KEY, "aws-secret-access-key": S3_SECRET}
    credential = {"type": "s3", "credential-type": "access-key", **keys}
    warehouse = {"warehouse-name": BUCKET, "storage-profile": profile, "storage-credential": credential}
    created = setup("POST", "warehouse", warehouse)
    user = setup("POST", "user", {}, server.token(*server.reader))["id"]
    grant = {"writes": [{"type": "describe", "user": user}]}
    setup("POST", f"permissions/warehouse/{created['warehouse-id']}/assignments", grant)

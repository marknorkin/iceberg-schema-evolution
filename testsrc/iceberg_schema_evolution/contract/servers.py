"""The pinned REST catalog servers, and how to start one next to an S3 store."""

import json
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from .recorder import Recorder

S3MOCK = "adobe/s3mock:5.2.3@sha256:ab01a6946750f451ca215a47e91030695b260e4003b8a5a6201d25029b8fca92"
BUCKET = "contract"
REALM = "POLARIS"
# Synthetic credentials. They exist only inside the containers of one test run.
ROOT_ID, ROOT_SECRET = "contract-root", "sentinel-root-client-secret"
S3_KEY, S3_SECRET = "sentinel-s3-access-key", "sentinel-s3-secret-key"
POLARIS_SCOPE = "PRINCIPAL_ROLE:ALL"
SHORT_TOKEN_SECONDS = 4
# An empty value asks for no storage credentials. PyIceberg asks for them if the header is not set.
NO_DELEGATION = {"header.X-Iceberg-Access-Delegation": ""}


@dataclass(frozen=True)
class Image:
    name: str  # also the file name of its expected results and the directory of its traces
    kind: str
    tag: str
    digest: str
    full: bool = False  # runs every script; the others run the compatibility subset
    short_tokens: bool = False

    @property
    def reference(self) -> str:
        repository = "apache/iceberg-rest-fixture" if self.kind == "fixture" else "apache/polaris"
        return f"{repository}:{self.tag}@sha256:{self.digest}"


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
    denied: tuple[str, str] = ("", "")  # a client id and secret without any grant (Polaris)
    engine: tuple[str, str] = ("", "")  # one that may read and write table data (Polaris; root may not)

    def catalog(self, **changes):
        from pyiceberg.catalog.rest import RestCatalog

        settings = {"uri": self.proxy.uri, **self.client, **changes}
        return RestCatalog("contract", **{k: v for k, v in settings.items() if v is not None})

    def token(self, client_id: str = ROOT_ID, secret: str = ROOT_SECRET) -> str:
        form = {"grant_type": "client_credentials", "client_id": client_id, "client_secret": secret}
        body = urllib.parse.urlencode({**form, "scope": POLARIS_SCOPE}).encode()
        with urllib.request.urlopen(f"{self.proxy.upstream}/v1/oauth/tokens", body, timeout=30) as response:
            token = json.load(response)["access_token"]
        self.secrets.add(token)
        return token

    def raw(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        """A request that does not go through PyIceberg or the proxy: setup, and what the server really holds."""
        headers = {"Content-Type": "application/json"}
        prefix = ""
        if self.image.kind == "polaris":
            headers["Authorization"] = f"Bearer {self.token()}"
            prefix = f"{BUCKET}/"
        return _http(method, f"{self.proxy.upstream}/v1/{prefix}{path}", body, headers)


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
        server = DockerContainer(image.reference).with_network(network)
        for key, value in _environment(image).items():
            server = server.with_env(key, value)
        if image.kind == "polaris":
            ready = HttpWaitStrategy(8182, "/q/health/ready").for_status_code(200)
            server = server.with_exposed_ports(8181, 8182)
        else:
            ready = HttpWaitStrategy(8181, "/v1/config").for_status_code(200)
            server = server.with_exposed_ports(8181)
        with s3, server.waiting_for(ready.with_startup_timeout(120)):
            s3_uri = f"http://{s3.get_container_host_ip()}:{s3.get_exposed_port(9090)}"
            server_uri = f"http://{server.get_container_host_ip()}:{server.get_exposed_port(8181)}"
            base = "/api/catalog" if image.kind == "polaris" else ""
            with Recorder(server_uri + base) as proxy, Recorder(s3_uri) as storage:
                started = Server(image, proxy, storage, {ROOT_SECRET, S3_KEY, S3_SECRET})
                started.client = _client(started, server_uri)
                yield started


def _environment(image: Image) -> dict[str, str]:
    aws = {"AWS_REGION": "us-east-1", "AWS_ACCESS_KEY_ID": S3_KEY, "AWS_SECRET_ACCESS_KEY": S3_SECRET}
    if image.kind == "fixture":
        return aws | {
            "CATALOG_WAREHOUSE": f"s3://{BUCKET}/warehouse",
            "CATALOG_IO__IMPL": "org.apache.iceberg.aws.s3.S3FileIO",
            "CATALOG_S3_ENDPOINT": "http://s3:9090",
            "CATALOG_S3_PATH__STYLE__ACCESS": "true",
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
    storage = {
        "storageType": "S3",
        "allowedLocations": [f"s3://{BUCKET}/"],
        "region": "us-east-1",
        "endpoint": server.storage.uri,  # what the server tells clients
        "endpointInternal": "http://s3:9090",  # what the server uses itself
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
        "auth": oauth2(f"{server.proxy.uri}/v1/oauth/tokens"),
        # The listener forwards to the store, which accepts any key.
        "s3.access-key-id": S3_KEY,
        "s3.secret-access-key": S3_SECRET,
    }


def oauth2(token_url: str, client_id: str = ROOT_ID, secret: str = ROOT_SECRET, **extra) -> dict[str, Any]:
    settings = {"client_id": client_id, "client_secret": secret, "token_url": token_url, "scope": POLARIS_SCOPE}
    return {"type": "oauth2", "oauth2": {**settings, **extra}}

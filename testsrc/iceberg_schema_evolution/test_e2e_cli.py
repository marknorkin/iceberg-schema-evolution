import json
import logging
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import quote

import pyarrow as pa
import pytest
import sqlalchemy
import yaml
from pyiceberg.catalog import load_catalog
from pyiceberg.exceptions import NoSuchNamespaceError, NoSuchTableError
from pyiceberg.schema import Schema
from pyiceberg.types import IntegerType, NestedField, StringType
from rich.console import Console
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import IntegrityError

from iceberg_schema_evolution.main import _execute_plans, main
from iceberg_schema_evolution.models import IcebergIdentifier, IcebergSupportedObjectType
from iceberg_schema_evolution.plan.diff.db_diff import DatabaseDiff
from iceberg_schema_evolution.plan.models import EvolutionPlan, PlanAction

TEST_BUCKET = "test-bucket"
# MinIO images are no longer pullable from Docker Hub / quay.io; S3Mock is a free S3-compatible stand-in.
S3_IMAGE = "adobe/s3mock:5.2.3"
S3_PORT = 9090
# S3Mock does not validate credentials; any non-empty values work.
S3_ACCESS_KEY = "test-access-key"
S3_SECRET_KEY = "test-secret-key"
# Special characters prove the password is escaped when it is merged into the catalog URI.
PG_USER = "schema_admin"
PG_PASSWORD = "p@ss:w/rd%#?"
TARGET_CATALOG_NAME = "prod_catalog"

logger = logging.getLogger(__name__)


@pytest.fixture(scope="session")
def docker_setup():
    """
    Global session setup to configure Docker compatibility.
    Runs before any tests to ensure environment is correct.
    """
    # -------------------------------------------------------------------------
    # 1. Disable Ryuk (The Cleanup Container)
    # -------------------------------------------------------------------------
    # Rancher Desktop/Colima often block the connection to Ryuk.
    # Since we use 'with PostgresContainer(...)' context managers,
    # cleanup is handled automatically by Python, making Ryuk optional.
    os.environ["TESTCONTAINERS_RYUK_DISABLED"] = "true"
    logger.info("🚫 Ryuk Disabled: Using context managers for container cleanup.")

    # -------------------------------------------------------------------------
    # 2. Auto-Detect Docker Socket (If missing)
    # -------------------------------------------------------------------------
    if "DOCKER_HOST" not in os.environ:
        try:
            logger.info("🐳 Auto-detecting Docker socket...")
            # Ask Docker CLI where the socket is (works for Rancher, Colima, OrbStack, Docker Desktop)
            result = subprocess.run(
                ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
                capture_output=True,
                text=True,
                check=True,
            )
            socket_path = result.stdout.strip()
            if socket_path:
                os.environ["DOCKER_HOST"] = socket_path
                logger.info(f"✅ Auto-configured DOCKER_HOST={socket_path}")
        except Exception as e:
            logger.warning(f"⚠️  Could not detect Docker socket. Tests may fail if Docker is required. Error: {e}")

    # -------------------------------------------------------------------------
    # 3. Configure Socket Override (Compatibility Mode)
    # -------------------------------------------------------------------------
    # Even if Ryuk is disabled, other 'Docker-in-Docker' tools might need this.
    # If the socket path points to a user directory (Rancher/Colima/OrbStack),
    # we tell containers to map it to the standard internal path: /var/run/docker.sock

    current_host = os.environ.get("DOCKER_HOST", "")

    # Check for common non-standard socket paths
    needs_override = any(x in current_host for x in [".rd/docker.sock", ".colima", ".orbstack"])

    if needs_override and "TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE" not in os.environ:
        os.environ["TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE"] = "/var/run/docker.sock"
        logger.info("🔧 Applied Socket Override: Mapped host socket to /var/run/docker.sock inside containers")


@pytest.fixture(scope="session")
def e2e_postgres(docker_setup):
    """
    Spin up Postgres. Logic runs AFTER docker_setup finishes.
    """
    from testcontainers.postgres import PostgresContainer

    with PostgresContainer("postgres:15-alpine", username=PG_USER, password=PG_PASSWORD) as postgres:
        yield postgres


@pytest.fixture(scope="session")
def e2e_s3(docker_setup):
    """
    Spin up an S3-compatible object store (Adobe S3Mock) with TEST_BUCKET created.

    S3Mock accepts any credentials and serves path-style requests on plain HTTP,
    which matches the tool's PyIceberg S3 config (custom endpoint, path-style access).
    """
    from testcontainers.core.container import DockerContainer
    from testcontainers.core.wait_strategies import HttpWaitStrategy

    container = (
        DockerContainer(S3_IMAGE)
        .with_exposed_ports(S3_PORT)
        .with_env("COM_ADOBE_TESTING_S3MOCK_STORE_INITIAL_BUCKETS", TEST_BUCKET)
        .waiting_for(HttpWaitStrategy(S3_PORT, "/").for_status_code(200).with_startup_timeout(120))
    )
    with container as s3:
        endpoint = f"http://{s3.get_container_host_ip()}:{s3.get_exposed_port(S3_PORT)}"
        bucket_url = f"{endpoint}/{TEST_BUCKET}"
        try:
            urllib.request.urlopen(urllib.request.Request(bucket_url, method="HEAD"), timeout=10).close()
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            urllib.request.urlopen(urllib.request.Request(bucket_url, method="PUT"), timeout=10).close()
            logger.info(f"Created '{TEST_BUCKET}' in S3Mock")
        yield {"endpoint": endpoint, "access_key": S3_ACCESS_KEY, "secret_key": S3_SECRET_KEY}


@pytest.fixture(scope="session")
def e2e_infrastructure(e2e_postgres, e2e_s3):
    """
    Combines connection details from both containers into a dictionary
    suitable for passing as environment variables to the CLI.

    PG_URI holds no credentials: the CLI gets them from DB_USER / DB_PASSWORD_FILE and has to merge them in.
    """
    pg_url = URL.create(
        "postgresql+psycopg2",
        host=e2e_postgres.get_container_host_ip(),
        port=int(e2e_postgres.get_exposed_port(5432)),
        database=e2e_postgres.dbname,
    ).render_as_string()

    return {
        "PG_URI": pg_url,
        "PG_USER": e2e_postgres.username,
        "PG_PASSWORD": e2e_postgres.password,
        "S3_ENDPOINT": e2e_s3["endpoint"],
        "S3_ACCESS_KEY": e2e_s3["access_key"],
        "S3_SECRET_KEY": e2e_s3["secret_key"],
        "WAREHOUSE_PATH": f"s3://{TEST_BUCKET}/warehouse",
    }


# Set per test by cli_credentials_env; run_main_safe applies it to each run.
CLI_CREDENTIALS_ENV: dict[str, str] = {}
SECRET_ENV_NAMES = [
    f"{base}{suffix}"
    for base in ("DB_USER", "DB_PASSWORD", "S3_ACCESS_KEY", "S3_SECRET_KEY", "MINIO_ACCESS_KEY", "MINIO_SECRET_KEY")
    for suffix in ("", "_FILE")
]


@pytest.fixture(autouse=True)
def cli_credentials_env(e2e_infrastructure, monkeypatch, tmp_path):
    """
    Hands the secrets to the CLI the way the Docker image does: env vars and a secret file, never argv.
    """
    for name in SECRET_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    password_file = tmp_path / "db_password"
    password_file.write_text(e2e_infrastructure["PG_PASSWORD"] + "\n", encoding="utf-8")
    monkeypatch.setattr(
        sys.modules[__name__],
        "CLI_CREDENTIALS_ENV",
        {
            "DB_USER": e2e_infrastructure["PG_USER"],
            "DB_PASSWORD_FILE": str(password_file),
            "S3_ACCESS_KEY": e2e_infrastructure["S3_ACCESS_KEY"],
            "S3_SECRET_KEY": e2e_infrastructure["S3_SECRET_KEY"],
        },
    )


@pytest.fixture
def catalog_client(e2e_infrastructure):
    """
    Returns a PyIceberg catalog client connected to the test infrastructure.
    """
    uri_with_credentials = (
        make_url(e2e_infrastructure["PG_URI"])
        .set(username=e2e_infrastructure["PG_USER"], password=e2e_infrastructure["PG_PASSWORD"])
        .render_as_string(hide_password=False)
    )
    return load_catalog(
        TARGET_CATALOG_NAME,
        **{
            "type": "sql",
            "uri": uri_with_credentials,
            "warehouse": e2e_infrastructure["WAREHOUSE_PATH"],
            "s3.endpoint": e2e_infrastructure["S3_ENDPOINT"],
            "s3.access-key-id": e2e_infrastructure["S3_ACCESS_KEY"],
            "s3.secret-access-key": e2e_infrastructure["S3_SECRET_KEY"],
            "s3.region": "us-east-1",
        },
    )


@pytest.fixture
def unique_db_name(unique_db_name, catalog_client):
    """
    Overrides the conftest fixture: the target catalog is shared by the whole session, so each test
    drops its own database afterwards. Otherwise later runs would plan it as an orphan (DROP).
    """
    yield unique_db_name

    try:
        table_identifiers = catalog_client.list_tables(unique_db_name)
    except NoSuchNamespaceError:
        return  # e.g. a dry-run test never created it
    for table_identifier in table_identifiers:
        catalog_client.drop_table(table_identifier)
    catalog_client.drop_namespace(unique_db_name)


def run_main_safe(args):
    """
    Wrapper to run main() in-process, with the credentials in the env (main removes them from it once read,
    so each run gets them afresh).
    """
    with patch.dict(os.environ, CLI_CREDENTIALS_ENV):
        try:
            main(args)
            code = 0
        except SystemExit as e:
            code = e.code
        except Exception as e:
            pytest.fail(f"Tool crashed with exception: {e}")
        leftover = [name for name in SECRET_ENV_NAMES if name in os.environ]
        assert not leftover, f"credential env vars left for child processes: {leftover}"
    return code


def assert_no_secrets(text: str) -> None:
    """The DB password (plain or URL-encoded, as in a rendered URI) and the S3 secret never reach the output."""
    for secret in (PG_PASSWORD, quote(PG_PASSWORD, safe=""), S3_SECRET_KEY):
        assert secret not in text


def build_cli_args(schemas_dir, infrastructure, mode="apply", allow_drops=False, ddl_format="yaml", log_level="INFO"):
    """Helper to construct the heavy argument list."""
    cmd = [
        "--log-level",
        log_level,
        "--schemas-dir",
        str(schemas_dir),
        "--target-catalog-name",
        TARGET_CATALOG_NAME,
        "--mode",
        mode,
        "--ddl-format",
        ddl_format,  # Explicitly set format
        "jdbc",
        "--uri",
        infrastructure["PG_URI"],
        "--warehouse",
        infrastructure["WAREHOUSE_PATH"],
        "--s3-endpoint",
        infrastructure["S3_ENDPOINT"],
        "--s3-region",
        "us-east-1",
        # Credentials come from the env (cli_credentials_env), not from argv.
    ]
    if allow_drops:
        cmd.insert(0, "--allow-drops")
    return cmd


def create_database_file(schemas_dir: Path, namespace: str):
    """
    Creates the required Database definition file.
    """
    data = {"kind": "Database", "database_name": namespace}
    (schemas_dir / f"{namespace}_db.yaml").write_text(yaml.dump(data))


def create_schema_file(
    path: Path, namespace: str, table_name: str, columns: list[dict], partitioning: list[str] | None = None
):
    """
    Creates a Table definition file.
    """
    data: dict[str, Any] = {
        "kind": "Table",
        "format": "iceberg",
        "database_name": namespace,
        "table_name": table_name,
        "columns": columns,
    }
    if partitioning:
        data["partitioning"] = partitioning

    path.write_text(yaml.dump(data))
    return path


@pytest.mark.e2e
def test_full_lifecycle_fresh_install(e2e_infrastructure, tmp_path, unique_db_name, catalog_client):
    schemas_dir = tmp_path / "schemas"
    schemas_dir.mkdir()

    # 1. Define Database
    create_database_file(schemas_dir, unique_db_name)

    # 2. Define Table
    create_schema_file(
        schemas_dir / "users.yaml",
        unique_db_name,
        "users",
        [{"name": "user_id", "type": "long"}, {"name": "name", "type": "string"}],
    )

    # 3. Run Apply
    assert run_main_safe(build_cli_args(schemas_dir, e2e_infrastructure)) == 0

    # 4. Verify State
    table = catalog_client.load_table(f"{unique_db_name}.users")
    assert len(table.schema().fields) == 2
    assert table.schema().fields[1].name == "name"


@pytest.mark.e2e
def test_schema_evolution_add_column(e2e_infrastructure, tmp_path, unique_db_name, catalog_client):
    schemas_dir = tmp_path / "schemas"
    schemas_dir.mkdir()

    # 1. Define Database
    create_database_file(schemas_dir, unique_db_name)

    # 2. V1 Table
    schema_file = schemas_dir / "logs.yaml"
    create_schema_file(schema_file, unique_db_name, "logs", [{"name": "msg", "type": "string"}])

    assert run_main_safe(build_cli_args(schemas_dir, e2e_infrastructure)) == 0

    # 3. V2 Table (Add column)
    create_schema_file(
        schema_file, unique_db_name, "logs", [{"name": "msg", "type": "string"}, {"name": "level", "type": "int"}]
    )

    assert run_main_safe(build_cli_args(schemas_dir, e2e_infrastructure)) == 0

    # 4. Verify
    table = catalog_client.load_table(f"{unique_db_name}.logs")
    assert len(table.schema().fields) == 2
    assert table.schema().fields[1].name == "level"


@pytest.mark.e2e
def test_dry_run_safety(e2e_infrastructure, tmp_path, unique_db_name, catalog_client):
    schemas_dir = tmp_path / "schemas"
    schemas_dir.mkdir()

    create_database_file(schemas_dir, unique_db_name)
    create_schema_file(schemas_dir / "ghost.yaml", unique_db_name, "ghost", [{"name": "id", "type": "int"}])

    # 1. Run Dry Run
    cmd = build_cli_args(schemas_dir, e2e_infrastructure, mode="dry-run")
    assert run_main_safe(cmd) == 0

    # 2. Verify it DOES NOT exist
    with pytest.raises(NoSuchTableError):
        catalog_client.load_table(f"{unique_db_name}.ghost")


@pytest.mark.e2e
def test_idempotency_no_changes(e2e_infrastructure, tmp_path, unique_db_name, catalog_client, capsys):
    schemas_dir = tmp_path / "schemas"
    schemas_dir.mkdir()

    create_database_file(schemas_dir, unique_db_name)
    create_schema_file(schemas_dir / "items.yaml", unique_db_name, "items", [{"name": "id", "type": "int"}])

    # Run 1 (at DEBUG, so the leak check below covers every log line)
    assert run_main_safe(build_cli_args(schemas_dir, e2e_infrastructure, log_level="DEBUG")) == 0
    first = capsys.readouterr()
    assert_no_secrets(first.out + first.err)

    # Run 2: a dry-run right after apply must report the target as in sync
    assert run_main_safe(build_cli_args(schemas_dir, e2e_infrastructure, mode="dry-run", log_level="DEBUG")) == 0
    second = capsys.readouterr()
    output = second.out
    assert "already in sync" in output, output
    assert_no_secrets(second.out + second.err)

    # Verify integrity: the local staging location must not leak into the target as a table property
    table = catalog_client.load_table(f"{unique_db_name}.items")
    assert len(table.schema().fields) == 1
    assert "location" not in table.properties


@pytest.mark.e2e
def test_sql_database_with_dbproperties_apply_then_dry_run_in_sync(
    e2e_infrastructure, tmp_path, unique_db_name, catalog_client, capsys
):
    """SQL database definitions can declare WITH DBPROPERTIES; they reach the target and stay in sync."""
    schemas_dir = tmp_path / "schemas"
    schemas_dir.mkdir()
    (schemas_dir / "db.sql").write_text(
        f"CREATE DATABASE {unique_db_name} COMMENT 'sales' "
        "WITH DBPROPERTIES ('team' = 'data_eng', 'cost.center' = 'mkt_101');"
    )
    (schemas_dir / "orders.sql").write_text(f"CREATE TABLE {unique_db_name}.orders (id BIGINT) USING iceberg")

    # Run 1: apply
    assert run_main_safe(build_cli_args(schemas_dir, e2e_infrastructure, ddl_format="sql")) == 0
    first = capsys.readouterr()
    assert_no_secrets(first.out + first.err)

    ns_props = catalog_client.load_namespace_properties(unique_db_name)
    assert ns_props["team"] == "data_eng"
    assert ns_props["cost.center"] == "mkt_101"
    assert ns_props["comment"] == "sales"
    assert "owner" not in ns_props

    # Run 2: a dry-run right after apply must report the target as in sync
    assert run_main_safe(build_cli_args(schemas_dir, e2e_infrastructure, mode="dry-run", ddl_format="sql")) == 0
    second = capsys.readouterr()
    output = second.out
    assert "already in sync" in output, output
    assert_no_secrets(second.out + second.err)


@pytest.mark.e2e
def test_drop_column_protection(e2e_infrastructure, tmp_path, unique_db_name, catalog_client):
    schemas_dir = tmp_path / "schemas"
    schemas_dir.mkdir()

    create_database_file(schemas_dir, unique_db_name)

    # 1. Create with 2 cols
    schema_file = schemas_dir / "safe.yaml"
    create_schema_file(
        schema_file, unique_db_name, "safe_table", [{"name": "a", "type": "int"}, {"name": "b", "type": "int"}]
    )
    run_main_safe(build_cli_args(schemas_dir, e2e_infrastructure))

    # 2. Remove col 'b' from file
    create_schema_file(schema_file, unique_db_name, "safe_table", [{"name": "a", "type": "int"}])

    # 3. Run WITHOUT allow-drops -> Expect Failure
    cmd_fail = build_cli_args(schemas_dir, e2e_infrastructure, allow_drops=False)
    assert run_main_safe(cmd_fail) != 0

    # Verify column 'b' still exists (Validation that the drop was blocked)
    table = catalog_client.load_table(f"{unique_db_name}.safe_table")
    assert len(table.schema().fields) == 2


@pytest.mark.e2e
def test_apply_with_drops_keeps_a_reserved_namespace(e2e_infrastructure, tmp_path, unique_db_name, catalog_client):
    schemas_dir = tmp_path / "schemas"
    schemas_dir.mkdir()
    reserved_db = f"_schema_evolution_{unique_db_name}"
    schema = Schema(NestedField(1, "id", IntegerType()))
    for db in (reserved_db, unique_db_name):
        catalog_client.create_namespace(db, properties={"team": "data"})
        catalog_client.create_table(f"{db}.t", schema=schema)

    try:
        assert run_main_safe(build_cli_args(schemas_dir, e2e_infrastructure, allow_drops=True)) == 0

        namespaces = catalog_client.list_namespaces()
        assert (unique_db_name,) not in namespaces  # the ordinary orphan is dropped
        assert (reserved_db,) in namespaces
        assert catalog_client.load_namespace_properties(reserved_db)["team"] == "data"
        assert catalog_client.list_tables(reserved_db) == [(reserved_db, "t")]
    finally:
        # The catalog is shared by the session, and the tool never drops this namespace.
        if (reserved_db,) in catalog_client.list_namespaces():
            catalog_client.drop_table(f"{reserved_db}.t")
            catalog_client.drop_namespace(reserved_db)


@pytest.mark.e2e
def test_plan_file_applies_the_reviewed_plan_and_holds_no_secrets(
    e2e_infrastructure, tmp_path, unique_db_name, catalog_client, capsys
):
    """dry-run --plan-out, then apply --plan: the reviewed plan is applied; the file carries no credential."""
    schemas_dir = tmp_path / "schemas"
    schemas_dir.mkdir()
    create_database_file(schemas_dir, unique_db_name)
    create_schema_file(schemas_dir / "orders.yaml", unique_db_name, "orders", [{"name": "id", "type": "long"}])
    plan, report = tmp_path / "plan.json", tmp_path / "report.md"

    dry_run = build_cli_args(schemas_dir, e2e_infrastructure, mode="dry-run", log_level="DEBUG")
    assert run_main_safe(["--plan-out", str(plan), "--report-out", str(report), *dry_run]) == 0
    with pytest.raises(NoSuchTableError):
        catalog_client.load_table(f"{unique_db_name}.orders")

    content = plan.read_text()
    for text in (content, report.read_text()):
        assert_no_secrets(text)
        for credential in (PG_USER, S3_ACCESS_KEY):
            assert credential not in text
    document = json.loads(content)
    assert document["target"]["catalog_name"] == TARGET_CATALOG_NAME
    assert document["target"]["uri"] == e2e_infrastructure["PG_URI"]
    assert "### TABLE CREATE: " in report.read_text()
    assert_no_secrets(capsys.readouterr().out)

    assert run_main_safe(["--plan", str(plan)] + build_cli_args(schemas_dir, e2e_infrastructure)) == 0
    out = capsys.readouterr().out
    assert "Plan file matches the target" in out
    assert [f.name for f in catalog_client.load_table(f"{unique_db_name}.orders").schema().fields] == ["id"]


@pytest.mark.e2e
def test_plan_file_is_refused_once_the_target_changed(
    e2e_infrastructure, tmp_path, unique_db_name, catalog_client, capsys
):
    schemas_dir = tmp_path / "schemas"
    schemas_dir.mkdir()
    create_database_file(schemas_dir, unique_db_name)
    create_schema_file(schemas_dir / "orders.yaml", unique_db_name, "orders", [{"name": "id", "type": "long"}])
    assert run_main_safe(build_cli_args(schemas_dir, e2e_infrastructure)) == 0

    columns = [{"name": "id", "type": "long"}, {"name": "note", "type": "string"}]
    create_schema_file(schemas_dir / "orders.yaml", unique_db_name, "orders", columns)
    plan = tmp_path / "plan.json"
    dry_run = ["--plan-out", str(plan)] + build_cli_args(schemas_dir, e2e_infrastructure, mode="dry-run")
    assert run_main_safe(dry_run) == 0

    # Between review and apply, someone else changes the table.
    with catalog_client.load_table(f"{unique_db_name}.orders").update_schema() as update:
        update.add_column("added_elsewhere", StringType())
    capsys.readouterr()

    assert run_main_safe(["--plan", str(plan)] + build_cli_args(schemas_dir, e2e_infrastructure)) == 1
    output = capsys.readouterr()
    assert "Saved plan is stale" in output.out
    assert "Applying" not in output.out
    assert_no_secrets(output.out + output.err)
    fields = [f.name for f in catalog_client.load_table(f"{unique_db_name}.orders").schema().fields]
    assert fields == ["id", "added_elsewhere"]


@pytest.mark.e2e
def test_plan_file_binds_the_tables_of_a_dropped_namespace(
    e2e_infrastructure, tmp_path, unique_db_name, catalog_client, capsys
):
    """A table that another job adds after the review is not dropped with its namespace."""
    schemas_dir = tmp_path / "schemas"
    schemas_dir.mkdir()
    schema = Schema(NestedField(1, "id", IntegerType()))
    catalog_client.create_namespace(unique_db_name, properties={"team": "data"})
    orders = catalog_client.create_table(
        f"{unique_db_name}.orders", schema=schema, properties={"demo.password": "sentinel-4711"}
    )
    orders.append(pa.table({"id": pa.array([1, 2, 3], pa.int32())}))
    plan, report = tmp_path / "plan.json", tmp_path / "report.md"
    dry_run = build_cli_args(schemas_dir, e2e_infrastructure, mode="dry-run", allow_drops=True)
    dry_run = ["--plan-out", str(plan), "--report-out", str(report)] + dry_run
    apply = ["--plan", str(plan)] + build_cli_args(schemas_dir, e2e_infrastructure, allow_drops=True)

    assert run_main_safe(dry_run) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "DESTRUCTIVE CHANGES: 2 (2 permitted, 0 skipped, 0 violations)" in out
    assert "orders DROP TABLE rows: 3, last snapshot: 2" in out
    assert "1 sensitive property omitted from this report" in out
    assert "sentinel-4711" not in out + plan.read_text() + report.read_text()
    catalog_client.create_table(f"{unique_db_name}.late", schema=schema)

    assert run_main_safe(apply) == 1
    assert "Saved plan is stale" in capsys.readouterr().out
    assert sorted(catalog_client.list_tables(unique_db_name)) == [(unique_db_name, "late"), (unique_db_name, "orders")]
    assert catalog_client.load_namespace_properties(unique_db_name)["team"] == "data"

    # A new review shows both tables, and its plan drops them. Without properties, the last table drop already removes
    # the namespace from the catalog.
    catalog_client.update_namespace_properties(unique_db_name, removals={"team"})
    assert run_main_safe(dry_run) == 0
    assert " late DROP TABLE rows: unknown" in " ".join(capsys.readouterr().out.split())
    assert run_main_safe(apply) == 0
    assert (unique_db_name,) not in catalog_client.list_namespaces()


@pytest.mark.e2e
def test_struct_column_table_evolves_and_stays_in_sync(
    e2e_infrastructure, tmp_path, unique_db_name, catalog_client, capsys
):
    """
    A table with a STRUCT column gains a top-level column, then a nested field, then a partition on the column
    added in step 2. Spark numbers the local ids differently from the target's after each step (top-level first),
    so only a by-name diff keeps every apply working and every dry-run after it in sync.
    """
    schemas_dir = tmp_path / "schemas"
    schemas_dir.mkdir()
    create_database_file(schemas_dir, unique_db_name)
    schema_file = schemas_dir / "user_events.yaml"
    event_id = {"name": "event_id", "type": "string"}
    country = {"name": "country", "type": "string"}
    device_v1 = {"name": "device", "type": "struct<os: string, version: string>"}
    device_v2 = {"name": "device", "type": "struct<os: string, version: string, browser: string>"}

    steps = [
        ([event_id, device_v1], None),
        ([event_id, device_v1, country], None),
        ([event_id, device_v2, country], None),
        ([event_id, device_v2, country], ["country"]),
    ]
    for columns, partitioning in steps:
        create_schema_file(schema_file, unique_db_name, "user_events", columns, partitioning)
        assert run_main_safe(build_cli_args(schemas_dir, e2e_infrastructure)) == 0, columns
        capsys.readouterr()
        assert run_main_safe(build_cli_args(schemas_dir, e2e_infrastructure, mode="dry-run")) == 0
        assert "already in sync" in capsys.readouterr().out, (columns, partitioning)

    table = catalog_client.load_table(f"{unique_db_name}.user_events")
    schema = table.schema()
    assert [f.name for f in schema.fields] == ["event_id", "device", "country"]
    assert schema.find_field("device.browser").field_type == StringType()
    assert [schema.find_column_name(f.source_id) for f in table.spec().fields] == ["country"]


@pytest.mark.e2e
def test_namespace_stays_listed_after_its_last_property_and_table_are_removed(
    e2e_infrastructure, tmp_path, unique_db_name, catalog_client, capsys
):
    schemas_dir = tmp_path / "schemas"
    schemas_dir.mkdir()
    database_file = schemas_dir / "db.sql"
    table_file = schemas_dir / "orders.sql"
    database_file.write_text(f"CREATE DATABASE {unique_db_name} WITH DBPROPERTIES ('team' = 'data_eng')")
    table_file.write_text(f"CREATE TABLE {unique_db_name}.orders (id BIGINT) USING iceberg")
    assert run_main_safe(build_cli_args(schemas_dir, e2e_infrastructure, ddl_format="sql")) == 0
    before = catalog_client.load_namespace_properties(unique_db_name)
    assert before["team"] == "data_eng"
    assert "exists" not in before

    # The database is still declared, but without its property and its only table.
    database_file.write_text(f"CREATE DATABASE {unique_db_name}")
    table_file.unlink()
    assert run_main_safe(build_cli_args(schemas_dir, e2e_infrastructure, ddl_format="sql", allow_drops=True)) == 0

    assert (unique_db_name,) in catalog_client.list_namespaces()
    assert catalog_client.list_tables(unique_db_name) == []
    after = catalog_client.load_namespace_properties(unique_db_name)
    assert after["exists"] == "true"
    assert "team" not in after

    capsys.readouterr()
    dry_run = build_cli_args(schemas_dir, e2e_infrastructure, mode="dry-run", ddl_format="sql", allow_drops=True)
    assert run_main_safe(dry_run) == 0
    assert "already in sync" in capsys.readouterr().out


@pytest.mark.e2e
def test_overlapping_namespace_updates_fail_one_run_and_a_retry_converges(unique_db_name, catalog_client):
    """
    Two runs remove different properties at the same moment, and both add 'exists'. The first commits between the
    delete and the insert of the second, whose insert then breaks the primary key.
    """
    catalog_client.create_namespace(unique_db_name, properties={"a": "1", "b": "2"})
    first = load_catalog(catalog_client.name, **catalog_client.properties)

    def removal_of(key: str) -> EvolutionPlan:
        return EvolutionPlan(
            identifier=IcebergIdentifier(None, unique_db_name, None, IcebergSupportedObjectType.NAMESPACE),
            action=PlanAction.UPDATE,
            database_diff=DatabaseDiff(
                has_changes=True, properties_to_set={"exists": "true"}, properties_to_remove=[key]
            ),
        )

    committed = []

    def commit_first(_conn, _cursor, statement, *_):
        if statement.startswith("INSERT INTO iceberg_namespace_properties") and not committed:
            committed.append(True)
            _execute_plans(Console(quiet=True), first, [removal_of("a")], allow_drops=False)

    console = Console(record=True, width=200)
    sqlalchemy.event.listen(catalog_client.engine, "before_cursor_execute", commit_first)
    try:
        with pytest.raises(IntegrityError):
            _execute_plans(console, catalog_client, [removal_of("b")], allow_drops=False)
    finally:
        sqlalchemy.event.remove(catalog_client.engine, "before_cursor_execute", commit_first)

    # The report is accurate: the failed update left nothing behind, and the namespace is listed.
    assert committed == [True]
    text = console.export_text()
    assert f"Failed: UPDATE {unique_db_name} (a single commit: none of it was applied)" in text
    assert catalog_client.load_namespace_properties(unique_db_name) == {"b": "2", "exists": "true"}
    assert (unique_db_name,) in catalog_client.list_namespaces()

    _execute_plans(console, catalog_client, [removal_of("b")], allow_drops=False)
    assert catalog_client.load_namespace_properties(unique_db_name) == {"exists": "true"}


@pytest.mark.e2e
def test_drops_never_change_another_object_with_a_similar_name(
    e2e_infrastructure, tmp_path, unique_db_name, catalog_client, capsys
):
    schemas_dir = tmp_path / "schemas"
    schemas_dir.mkdir()
    database_file, table_file = schemas_dir / "db.sql", schemas_dir / "kept.sql"
    database_file.write_text(f"CREATE DATABASE {unique_db_name} WITH DBPROPERTIES ('team' = 'data')")
    table_file.write_text(f"CREATE TABLE local_iceberg.{unique_db_name}.kept (id BIGINT) USING iceberg")
    schema = Schema(NestedField(1, "id", IntegerType()))
    dotted, nested = (unique_db_name, "sub.orders"), (unique_db_name, "sub", "orders")
    catalog_client.create_namespace((unique_db_name,), properties={"team": "data"})
    catalog_client.create_namespace(nested[:2], properties={"level": "nested"})
    catalog_client.create_table(dotted, schema=schema)
    uuid = catalog_client.create_table(nested, schema=schema).metadata.table_uuid
    apply = build_cli_args(schemas_dir, e2e_infrastructure, ddl_format="sql", allow_drops=True)

    def execute(statement: str) -> None:
        with catalog_client.engine.begin() as connection:
            connection.execute(
                sqlalchemy.text(statement), {"catalog": TARGET_CATALOG_NAME, "namespace": f"{unique_db_name} "}
            )

    def output() -> str:
        return " ".join(capsys.readouterr().out.split())  # the console wraps long lines

    try:
        # A dot in the name of a table
        assert run_main_safe(apply) == 0
        assert f'{unique_db_name}."sub.orders"' in output()
        assert catalog_client.list_tables((unique_db_name,)) == [(unique_db_name, "kept")]
        assert catalog_client.load_table(nested).metadata.table_uuid == uuid

        # Whitespace at the end of the name of a namespace. PyIceberg would trim it, so the row needs SQL.
        execute("INSERT INTO iceberg_namespace_properties VALUES (:catalog, :namespace, 'raw', 'yes')")
        assert run_main_safe(apply) == 1
        assert "starts or ends with whitespace" in output()
        execute("DELETE FROM iceberg_namespace_properties WHERE catalog_name = :catalog AND namespace = :namespace")

        # A nested namespace in a namespace that is no longer declared
        database_file.unlink()
        table_file.unlink()
        assert run_main_safe(apply) == 1
        assert f"{unique_db_name}.sub: is a nested namespace" in output()
        assert catalog_client.list_tables((unique_db_name,)) == [(unique_db_name, "kept")]
        assert catalog_client.load_namespace_properties((unique_db_name,))["team"] == "data"
    finally:
        # The catalog is shared by the session, and the fixture does not clean up these objects.
        execute("DELETE FROM iceberg_namespace_properties WHERE catalog_name = :catalog AND namespace = :namespace")
        catalog_client.drop_table(nested)
        catalog_client.drop_namespace(nested[:2])

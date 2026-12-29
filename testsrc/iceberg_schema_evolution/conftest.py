import fcntl
import logging
import sqlite3
import tempfile
import uuid
from pathlib import Path

import pytest
from pyiceberg.catalog import load_catalog

from iceberg_schema_evolution.catalogs.local.config import LocalRunDir
from iceberg_schema_evolution.catalogs.local.local_catalog import create_spark_session


def quiet_background_loggers():
    """As the CLI does (logging.setup_logging), but from the start of the session rather than from the first test
    that happens to call it: py4j's background finalizer thread logs every garbage-collected Java object at DEBUG,
    and a log handler that touches output capture (live logging) must not run off the main thread."""
    logging.getLogger("py4j").setLevel(logging.WARNING)


quiet_background_loggers()


def pytest_collection_modifyitems(items):
    """
    Hook to modify tests after collection.
    Automatically forces all tests marked with 'e2e' to run in the same xdist group.
    This ensures they run sequentially on a single worker, even if -n2 or -n auto is used.
    """
    for item in items:
        # Check if the test has the 'e2e' marker
        if "e2e" in item.keywords:
            # Apply the xdist_group marker with a shared name
            item.add_marker(pytest.mark.xdist_group(name="e2e_serial_group"))


# SHARED LOGIC HELPERS (pytest fixture scope agnostic)


def _setup_physical_environment(root_path: Path, unique_id: str) -> dict:
    """
    Core logic to create directories, init SQLite DBs with WAL mode,
    and return the configuration dictionary.
    """
    source_dir = root_path / "source_warehouse"
    source_dir.mkdir(parents=True, exist_ok=True)
    source_db_path = root_path / "source.db"

    target_dir = root_path / "target_warehouse"
    target_dir.mkdir(parents=True, exist_ok=True)
    target_db_path = root_path / "target.db"

    # Enable WAL Mode for concurrency safety
    for db_path in [source_db_path, target_db_path]:
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")

    return {
        "source": {
            "name": f"local_source_{unique_id}",
            "uri": f"sqlite:///{source_db_path}",
            "jdbc": f"jdbc:sqlite:{source_db_path}",
            "warehouse": str(source_dir),
        },
        "target": {
            "name": f"local_target_{unique_id}",
            "uri": f"sqlite:///{target_db_path}",
            "jdbc": f"jdbc:sqlite:{target_db_path}",
            "warehouse": str(target_dir),
        },
    }


def _create_spark_session_helper(env_config_entry):
    """
    Helper to spin up a Spark Session with standard overrides.
    """
    catalog_name = env_config_entry["name"]
    warehouse = env_config_entry["warehouse"]

    # Extract the JDBC URI part (strip extra params for PyIceberg if needed,
    # but for Spark JDBC catalog we usually need the full JDBC URL)
    jdbc_url = env_config_entry["jdbc"]

    overrides = {
        f"spark.sql.catalog.{catalog_name}.uri": jdbc_url,
        f"spark.sql.catalog.{catalog_name}.warehouse": warehouse,
        "spark.sql.defaultCatalog": catalog_name,
    }

    # Serialized across xdist workers, so that sessions start one at a time. (The jar cache takes its own lock; this
    # one dates from the Ivy default, where two cold resolutions at once corrupted each other's ~/.ivy2 downloads.)
    with open(Path(tempfile.gettempdir()) / "iceberg-schema-evolution-spark-start.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            # The catalog URI and warehouse are overridden; the run dir still holds the session's scratch space.
            run_dir = LocalRunDir(Path(warehouse).parent / f"spark_run_{catalog_name}")
            return create_spark_session(catalog_name, run_dir, spark_config_overrides=overrides)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _new_session_with_own_catalog(owner, env_config_entry):
    """
    Returns a new session on the Spark context of `owner`. Its default catalog is the one in env_config_entry, with the
    settings that create_spark_session gave the catalog of `owner`, except for the database and the warehouse.
    """
    context_conf = dict(owner.sparkContext.getConf().getAll())
    owner_prefix = f"spark.sql.catalog.{context_conf['spark.sql.defaultCatalog']}"
    prefix = f"spark.sql.catalog.{env_config_entry['name']}"

    session = owner.newSession()
    for key, value in context_conf.items():
        if key == owner_prefix or key.startswith(f"{owner_prefix}."):
            session.conf.set(prefix + key.removeprefix(owner_prefix), value)
    session.conf.set(f"{prefix}.uri", env_config_entry["jdbc"])
    session.conf.set(f"{prefix}.warehouse", env_config_entry["warehouse"])
    session.conf.set("spark.sql.defaultCatalog", env_config_entry["name"])
    return session


def _set_active_session(session):
    """
    Makes `session` the active one in the JVM and in PySpark, which keeps its own reference (SparkSession.active()
    returns that one). There is no public API for this. The package of the JVM class differs between Spark 3.5 and 4.x.
    """
    jvm_class = session._jsparkSession.getClass().getName()
    getattr(session._jvm, jvm_class).setActiveSession(session._jsparkSession)
    type(session)._activeSession = session


# STANDARD FIXTURES (Session Scope) - most of the test cases shall use session-scoped fixtures for fast execution


@pytest.fixture(scope="session")
def worker_id(request):
    if hasattr(request.config, "workerinput"):
        return request.config.workerinput["workerid"]
    return "master"


@pytest.fixture(scope="session")
def env_config(tmp_path_factory, worker_id):
    """Created ONCE per test run (or per parallel worker)."""
    root = tmp_path_factory.mktemp(f"infra_{worker_id}")
    return _setup_physical_environment(root, worker_id)


@pytest.fixture(scope="session")
def spark_session(env_config):
    """Owns the Spark context of the worker: no other fixture or test may stop it."""
    spark = _create_spark_session_helper(env_config["source"])
    yield spark
    spark.stop()


@pytest.fixture(scope="session")
def source_ice_catalog(env_config):
    conf = env_config["source"]
    return load_catalog(conf["name"], **{"type": "sql", "uri": conf["uri"], "warehouse": conf["warehouse"]})


@pytest.fixture(scope="session")
def target_ice_catalog(env_config):
    conf = env_config["target"]
    return load_catalog(conf["name"], **{"type": "sql", "uri": conf["uri"], "warehouse": conf["warehouse"]})


@pytest.fixture(scope="session")
def source_test_catalog_name(env_config):
    """Returns the name of the session-scoped source catalog."""
    return env_config["source"]["name"]


@pytest.fixture(scope="session")
def target_test_catalog_name(env_config):
    """Returns the name of the session-scoped target catalog."""
    return env_config["target"]["name"]


# ISOLATED FIXTURES (Function Scoped) - when a test needs its own catalog instead of the shared one


@pytest.fixture(scope="function")
def isolated_env_config(tmp_path):
    """Created FRESH for EVERY test that requests it."""
    unique_id = uuid.uuid4().hex
    root = tmp_path / f"iso_{unique_id}"
    root.mkdir()
    return _setup_physical_environment(root, unique_id)


@pytest.fixture(scope="function")
def isolated_spark_session(spark_session, isolated_env_config):
    """A session with its own catalog and SQL settings, on the Spark context that `spark_session` owns. Spark allows
    one context per JVM, so this fixture must not stop it: that would break every later test of the worker."""
    session = _new_session_with_own_catalog(spark_session, isolated_env_config["source"])
    # As in the CLI, where the only session is the active one: Iceberg's SQL parser reads the active session.
    _set_active_session(session)
    yield session
    _set_active_session(spark_session)


@pytest.fixture(scope="function")
def isolated_source_catalog(isolated_env_config):
    conf = isolated_env_config["source"]
    return load_catalog(conf["name"], **{"type": "sql", "uri": conf["uri"], "warehouse": conf["warehouse"]})


@pytest.fixture(scope="function")
def isolated_target_catalog(isolated_env_config):
    conf = isolated_env_config["target"]
    return load_catalog(conf["name"], **{"type": "sql", "uri": conf["uri"], "warehouse": conf["warehouse"]})


@pytest.fixture(scope="function")
def unique_db_name():
    return f"test_db_{uuid.uuid4().hex}"

"""
The real CLI in a process of its own, with nothing replaced: what it writes to stdout and stderr at DEBUG, and what its
child processes get. Each secret has its own sentinel.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pyiceberg.catalog.sql import SqlCatalog
from pyiceberg.schema import Schema
from pyiceberg.types import LongType, NestedField

SENTINEL = "sentinel"
# Runs the CLI and records the arguments and the environment of each process that it starts.
RECORDING_CLI = """
import json, os, subprocess, sys
record, *arguments = sys.argv[1:]
start = subprocess.Popen.__init__
def recorded(self, args, *rest, **kwargs):
    with open(record, "a") as f:
        json.dump([args, dict(kwargs.get("env") or os.environ)], f, default=str)
    start(self, args, *rest, **kwargs)
subprocess.Popen.__init__ = recorded
from iceberg_schema_evolution.main import main
main(arguments)
"""
SECRET_ENV = {
    "S3_ACCESS_KEY": f"{SENTINEL}-env-access",
    "S3_SECRET_KEY": f"{SENTINEL}-env-secret",
    "AWS_SESSION_TOKEN": f"{SENTINEL}-env-session",
    "PGPASSWORD": f"{SENTINEL}-env-pg",
}


def start(tmp_path: Path, mode: str, *flags: str, record: Path | None = None) -> subprocess.Popen:
    arguments = ["--schemas-dir", str(tmp_path / "schemas"), "--target-catalog-name", "prod", "--mode", mode]
    arguments += ["--ddl-format", "sql", "--log-level", "DEBUG", *flags]
    arguments += ["jdbc", "--uri", f"sqlite:///{tmp_path}/target.db", "--warehouse", f"file://{tmp_path}/wh"]
    arguments += ["--s3-endpoint", "http://localhost:9000"]
    return subprocess.Popen(
        [sys.executable, "-c", RECORDING_CLI, str(record or tmp_path / "children"), *arguments],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env={**os.environ, **SECRET_ENV, "COLUMNS": "200"},
    )


def finish(process: subprocess.Popen) -> tuple[int, str]:
    output, _ = process.communicate(timeout=240)
    return process.returncode, output


# --- Files that cannot be read ---------------------------------------------------------------------------------------

MALFORMED = {
    "open quote": ("sql", f"CREATE DATABASE db\nWITH DBPROPERTIES ('k'='{SENTINEL})", "line 2, column"),
    "open bracket": ("sql", f"CREATE TABLE db.t (id INT\nCOMMENT '{SENTINEL}'", "syntax error at line"),
    "bad property": ("sql", f"CREATE DATABASE db WITH DBPROPERTIES ('k' '{SENTINEL}' 1)", "WITH DBPROPERTIES clause"),
    "unknown clause": (
        "sql",
        f"CREATE TABLE db.t (id INT) OPTIONS (password '{SENTINEL}')",
        ("Table db.t:", "syntax error at line 1"),
    ),
    "unknown statement": ("sql", f"CREATE USER x IDENTIFIED BY '{SENTINEL}'", "Unsupported CREATE syntax"),
    "other statement": ("sql", f"SET x.password='{SENTINEL}'", "Not a CREATE statement"),
    "two statements": ("sql", f"CREATE DATABASE db; SELECT '{SENTINEL}'", "found 2"),
    "variable": ("sql", f"CREATE DATABASE db COMMENT '${{env:{SENTINEL}}}'", "variable reference"),
    "yaml syntax": ("yaml", f"kind: Database\nx: '{SENTINEL}", "ScannerError at line 2, column"),
    "yaml text": ("yaml", f"password {SENTINEL}", "must hold one mapping"),
    "yaml type": ("yaml", f"{{kind: Database, database_name: db, location: [{SENTINEL}]}}", "$.location: must be"),
    "yaml kind": ("yaml", f"{{kind: {SENTINEL}, database_name: db}}", "'kind'"),
    "not utf-8": ("sql", b"CREATE DATABASE db COMMENT 'sentinel\xff'", "not valid UTF-8 (byte 36)"),
}


def test_a_malformed_file_is_named_and_never_quoted(tmp_path):
    """Apply also prints a traceback, and DEBUG shows the messages of the libraries."""
    runs = {}
    for name, (extension, content, _) in MALFORMED.items():
        directory = tmp_path / name.replace(" ", "_")
        (directory / "schemas").mkdir(parents=True)
        (directory / "schemas" / f"broken.{extension}").write_bytes(
            content if isinstance(content, bytes) else content.encode()
        )
        runs[name] = directory, extension
    names = list(runs)
    for batch in (names[i : i + 3] for i in range(0, len(names), 3)):
        # The last --ddl-format wins.
        processes = {n: start(runs[n][0], "apply", "--ddl-format", runs[n][1]) for n in batch}
        for name, process in processes.items():
            code, output = finish(process)
            text = " ".join(output.split())
            assert code == 1, (name, output)
            assert SENTINEL not in output, (name, output)
            assert "CRITICAL FAILURE" in output and "Traceback" in output, (name, output)
            expected = MALFORMED[name][2]  # more than one text: the supported versions of sqlglot differ
            assert any(e in text for e in ([expected] if isinstance(expected, str) else expected)), (name, output)
            assert f"broken.{runs[name][1]}" in text, (name, output)


@pytest.mark.parametrize(
    ("clauses", "expected"),
    [
        (f"PARTITIONED BY ({SENTINEL}_column)", "Spark could not create the object locally: "),
        # Spark's parser refuses this one, and PySpark 4 has a logger of its own that writes the statement to stderr.
        (f"TBLPROPERTIES ('a'='{SENTINEL}', 'a'='2')", "Spark could not parse the statement: DUPLICATE_KEY at line 1"),
    ],
)
def test_a_statement_that_spark_refuses_is_named_and_never_quoted(tmp_path, clauses, expected):
    schemas = tmp_path / "schemas"
    schemas.mkdir()
    (schemas / "db.sql").write_text("CREATE DATABASE db")
    (schemas / "broken.sql").write_text(f"CREATE TABLE db.t (id INT COMMENT '{SENTINEL}') USING iceberg {clauses}")

    code, output = finish(start(tmp_path, "apply"))

    assert code == 1
    assert SENTINEL not in output
    text = " ".join(output.split())
    assert "Table db.t (in " in text and expected in text


# --- Whole runs ------------------------------------------------------------------------------------------------------


def conf(value: str) -> tuple[str, str]:
    return "--spark-conf", f"spark.sql.catalog.local_iceberg.table-default.{value}"


@pytest.fixture
def target(tmp_path):
    """The target has hidden properties in an updated table, in a table to drop and in a namespace to drop."""
    schemas = tmp_path / "schemas"
    schemas.mkdir()
    (schemas / "db.sql").write_text("CREATE DATABASE db WITH DBPROPERTIES ('team' = 'data')")
    (schemas / "new.sql").write_text("CREATE TABLE db.new (id BIGINT) USING iceberg")
    (schemas / "old.sql").write_text("CREATE TABLE db.old (id BIGINT) USING iceberg TBLPROPERTIES ('note' = 'plain')")

    def open_target():
        return SqlCatalog("prod", uri=f"sqlite:///{tmp_path}/target.db", warehouse=f"file://{tmp_path}/wh")

    catalog = open_target()
    schema = Schema(NestedField(1, "id", LongType()))
    catalog.create_namespace("db", properties={"team": "data"})
    catalog.create_namespace("gone", properties={"demo.password": f"{SENTINEL}-namespace"})
    for table in ("db.old", "gone.t"):
        properties = {"s3.proxy-uri": f"http://u:{SENTINEL}-{table}@proxy", "service_token": f"{SENTINEL}-token"}
        properties["py-io-impl"] = "pyiceberg.io.pyarrow.PyArrowFileIO"
        catalog.create_table(table, schema, properties=properties)
    yield catalog
    catalog.engine.dispose()


def test_no_secret_leaves_a_run(tmp_path, target):
    plan, report = tmp_path / "plan.json", tmp_path / "report.md"
    hidden = "s3.proxy-uri=http://u:{}@proxy"

    code, output = finish(
        start(
            tmp_path,
            "dry-run",
            *("--allow-drops", "--plan-out", str(plan), "--report-out", str(report)),
            *conf(hidden.format(f"{SENTINEL}-conf-1")),
        )
    )
    assert code == 0, output
    outputs = [output, plan.read_text(), report.read_text()]
    before = sorted(target.list_tables("db"))

    # Another number of hidden properties: nothing is applied. A dry-run first, so that no two runs use one target.
    code, output = finish(
        start(
            tmp_path,
            "apply",
            *("--allow-drops", "--plan", str(plan)),
            *conf(hidden.format(f"{SENTINEL}-conf-1")),
            *conf(f"demo.password={SENTINEL}-conf-2"),
        )
    )
    assert code == 1 and "Saved plan is stale" in output, output
    assert sorted(target.list_tables("db")) == before and ("gone",) in target.list_namespaces()
    outputs.append(output)

    # Another value: the plan is still valid.
    code, output = finish(
        start(
            tmp_path,
            "apply",
            *("--allow-drops", "--plan", str(plan)),
            *conf(hidden.format(f"{SENTINEL}-conf-3")),
        )
    )
    assert code == 0, output
    assert target.load_table("db.new").properties["s3.proxy-uri"] == f"http://u:{SENTINEL}-conf-3@proxy"
    old = target.load_table("db.old").properties
    assert old["note"] == "plain" and old["service_token"] == f"{SENTINEL}-token"
    assert ("gone",) not in target.list_namespaces()
    outputs.append(output)

    for text in outputs:
        for part in (SENTINEL, "s3.proxy-uri", "service_token", "demo.password"):
            assert part not in text, (part, [line for line in text.splitlines() if part in line])
    assert "apply sets 1 sensitive property that this report does not show" in " ".join(outputs[0].split())
    assert json.loads(outputs[1])["plans"]
    # Spark needs the --spark-conf values on its own command line. No other secret goes there.
    children = (tmp_path / "children").read_text()
    assert "java" in children or "spark-submit" in children
    for part in (*SECRET_ENV, "-env-", "-namespace", "-db.old", "-gone.t", "-token"):
        assert part not in children, part

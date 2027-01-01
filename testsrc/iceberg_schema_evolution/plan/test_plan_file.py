import json
import os
from argparse import Namespace
from dataclasses import replace
from pathlib import Path

import pytest
from pyiceberg.partitioning import PartitionField, PartitionSpec
from pyiceberg.schema import Schema
from pyiceberg.table.sorting import UNSORTED_SORT_ORDER
from pyiceberg.transforms import DayTransform
from pyiceberg.types import DecimalType, LongType, NestedField, StringType

from iceberg_schema_evolution.catalogs.local.file_loader.file_loader_models import (
    FileInfo,
    LoadedDatabase,
    LoadedDDLs,
    LoadedTable,
)
from iceberg_schema_evolution.models import IcebergIdentifier, IcebergMetadata, IcebergSupportedObjectType
from iceberg_schema_evolution.plan import plan_file
from iceberg_schema_evolution.plan.diff.db_diff import DatabaseDiff
from iceberg_schema_evolution.plan.diff.table_diff import SchemaDiff, TableDiff
from iceberg_schema_evolution.plan.models import EvolutionPlan, PlanAction
from iceberg_schema_evolution.plan.plan_file import PlanFileError, StalePlanError

TOOL = "1.2.3"
SECRET = "s3cr3t-p@ss"


def _args(**overrides) -> Namespace:
    values = {
        "schemas_dir": "/schemas",
        "ddl_format": "yaml",
        "target_catalog_type": "jdbc",
        "target_catalog_name": "prod",
        "uri": "postgresql+psycopg2://host:5432/catalog",
        "warehouse": "s3://warehouse/",
        "s3_endpoint": "https://s3.example.com",
        "s3_region": "eu-west-1",
        "allow_drops": False,
        "allow_format_upgrade": False,
        "max_format_version": None,
        "db_user": "admin",
        "db_password": SECRET,
        "s3_access_key": "AKIA-ACCESS",
        "s3_secret_key": SECRET,
        "spark_conf": [("spark.hadoop.fs.s3a.secret.key", SECRET)],
    }
    values.update(overrides)
    return Namespace(**values)


def _context(**overrides) -> plan_file.PlanContext:
    args = _args(**overrides)
    return plan_file.PlanContext(
        tool_version=TOOL,
        schemas_digest="sha256:" + "0" * 64,
        target=plan_file.target_identity(args),
        options=plan_file.plan_options(args),
    )


def _ident(db, table=None):
    kind = IcebergSupportedObjectType.TABLE if table else IcebergSupportedObjectType.NAMESPACE
    return IcebergIdentifier(catalog=None, db=db, table=table, type=kind)


SCHEMA = Schema(NestedField(1, "id", LongType(), required=True), NestedField(2, "amount", DecimalType(10, 2)))
SPEC = PartitionSpec(PartitionField(1, 1000, DayTransform(), "id_day"))


def _plans() -> list[EvolutionPlan]:
    """One plan of each action, with every kind of change a table diff can hold."""
    table_meta = IcebergMetadata(
        resource_type=IcebergSupportedObjectType.TABLE,
        properties={"b": "2", "a": "1"},
        schema=SCHEMA,
        partition_spec=SPEC,
        sort_order=UNSORTED_SORT_ORDER,
        format_version=2,
    )
    ns_meta = IcebergMetadata(resource_type=IcebergSupportedObjectType.NAMESPACE, properties={"x": "y"}, schema=None)
    table_diff = TableDiff(
        has_changes=True,
        schema_diff=SchemaDiff(
            columns_to_add=[NestedField(3, "note", StringType(), doc="free text")],
            nested_columns_to_add=[(("payment", "card"), NestedField(9, "card", StringType()))],
            columns_to_drop=["legacy"],
            columns_to_alter=[{"column": "amount", "desired": DecimalType(12, 2), "doc": "in EUR", "required": False}],
        ),
        properties_to_set={"z": "1"},
        properties_to_remove=["old2", "old1"],
        partition_spec_changed=True,
        desired_partition_spec=SPEC,
        current_format_version=1,
        desired_format_version=2,
    )
    return [
        EvolutionPlan(identifier=_ident("sales"), action=PlanAction.CREATE, desired_metadata=ns_meta),
        EvolutionPlan(identifier=_ident("sales", "orders"), action=PlanAction.CREATE, desired_metadata=table_meta),
        EvolutionPlan(
            identifier=_ident("ops", "events"),
            action=PlanAction.UPDATE,
            current_metadata=table_meta,
            desired_metadata=table_meta,
            table_diff=table_diff,
        ),
        EvolutionPlan(
            identifier=_ident("ops"),
            action=PlanAction.UPDATE,
            current_metadata=ns_meta,
            database_diff=DatabaseDiff(has_changes=True, properties_to_set={"k": "v"}, properties_to_remove=["r"]),
        ),
        EvolutionPlan(identifier=_ident("ops", "same"), action=PlanAction.NO_OP, current_metadata=table_meta),
        EvolutionPlan(identifier=_ident("gone", "t"), action=PlanAction.DROP, current_metadata=table_meta),
    ]


def _write(tmp_path: Path, document: dict, name="plan.json") -> Path:
    path = tmp_path / name
    path.write_text(plan_file.render(document))
    return path


def _rewrite(path: Path, mutate, *, redigest: bool) -> None:
    """Edits a plan file the way an attacker would: optionally recomputing the (unkeyed) digest."""
    document = json.loads(path.read_text())
    mutate(document)
    if redigest:
        body = {k: v for k, v in document.items() if k != "digest"}
        document["digest"] = plan_file._digest(body)
    path.write_text(json.dumps(document))


# --- Round trip and determinism --------------------------------------------------------------------------------------


def test_round_trip_reads_back_the_written_document(tmp_path):
    document = plan_file.build_plan_document(_context(), _plans())
    path = _write(tmp_path, document)

    read = plan_file.read_plan_file(str(path), TOOL)

    assert read == document
    plan_file.check_plans(read, plan_file.build_plan_document(_context(), _plans()))
    assert {k for k in read} == plan_file._FIELDS
    assert read["format_version"] == plan_file.PLAN_FILE_FORMAT_VERSION
    assert read["tool_version"] == TOOL


def test_rendering_is_deterministic_whatever_the_plan_and_dict_order(tmp_path):
    plans = _plans()
    shuffled = list(reversed(_plans()))
    shuffled[3].table_diff.properties_to_remove.reverse()

    first = _write(tmp_path, plan_file.build_plan_document(_context(), plans), "a.json").read_bytes()
    second = _write(tmp_path, plan_file.build_plan_document(_context(), shuffled), "b.json").read_bytes()

    assert first == second
    assert first.isascii() and first.endswith(b"\n")
    assert b"time" not in first  # nothing run-specific


def test_entries_record_what_each_action_depends_on():
    entries = {
        (e["object"]["database"], e["object"]["table"], e["action"]): e
        for e in plan_file.build_plan_document(_context(), _plans())["plans"]
    }
    update = entries[("ops", "events", "UPDATE")]
    assert update["current"]["schema"]["fields"][1]["type"] == "decimal(10, 2)"
    assert update["changes"]["add_columns"][0]["name"] == "note"
    nested = update["changes"]["add_nested_columns"]
    assert [(n["path"], n["field"]["name"], n["field"]["type"]) for n in nested] == [
        (["payment", "card"], "card", "string")
    ]
    assert update["changes"]["alter_columns"] == [
        {"column": "amount", "type": "decimal(12, 2)", "doc": "in EUR", "required": False}
    ]
    assert update["changes"]["remove_properties"] == ["old1", "old2"]
    assert update["changes"]["format_version"] == {"from": 1, "to": 2}
    assert update["changes"]["partition_spec"]["fields"][0]["transform"] == "day"
    assert entries[("ops", None, "UPDATE")]["changes"] == {"set_properties": {"k": "v"}, "remove_properties": ["r"]}
    assert entries[("sales", "orders", "CREATE")]["desired"]["format_version"] == 2
    assert entries[("gone", "t", "DROP")]["current"]["properties"] == {"a": "1", "b": "2"}
    assert set(entries[("ops", "same", "NO_OP")]) == {"object", "action"}


def test_write_is_atomic_and_leaves_no_temp_file(tmp_path):
    path = _write(tmp_path, plan_file.build_plan_document(_context(), _plans()))
    _write(tmp_path, plan_file.build_plan_document(_context(), []))

    assert json.loads(path.read_text())["plans"] == []
    assert sorted(p.name for p in tmp_path.iterdir()) == ["plan.json"]


# --- No secrets ------------------------------------------------------------------------------------------------------


def test_the_file_holds_no_credentials(tmp_path):
    args = _args(
        uri=f"postgresql://admin:{SECRET.replace('@', '/')}@db.internal:5432/catalog?sslmode=require&password={SECRET}",
        warehouse=f"s3://key:{SECRET}@warehouse/path",
        s3_endpoint=f"https://user:{SECRET}@s3.example.com",
    )
    context = plan_file.PlanContext(
        tool_version=TOOL,
        schemas_digest="sha256:" + "0" * 64,
        target=plan_file.target_identity(args),
        options=plan_file.plan_options(args),
    )
    text = _write(tmp_path, plan_file.build_plan_document(context, _plans())).read_text()

    for secret in (SECRET, "admin", "AKIA-ACCESS", "spark.hadoop"):
        assert secret not in text
    assert context.target == {
        "catalog_type": "jdbc",
        "catalog_name": "prod",
        "uri": "postgresql://db.internal:5432/catalog",
        "warehouse": "s3://warehouse/path",
        "s3_endpoint": "https://s3.example.com",
        "s3_region": "eu-west-1",
    }


@pytest.mark.parametrize(
    "uri, reduced",
    [
        # Passwords with an unencoded '/', '?' or '#': SQLAlchemy (the catalog's parser) reads up to the last '@'.
        ("postgresql+psycopg2://user:pa/ss@db.example:5432/cat", "postgresql+psycopg2://db.example:5432/cat"),
        ("postgresql://user:p?w#x@db/cat", "postgresql://db/cat"),
        ("postgresql://user:Zm9v/YmFy+@db/cat?sslmode=require", "postgresql://db/cat"),
        # An unencoded '@' splits the password (the catalog can't connect either): the host would hold the rest.
        ("postgresql://user:a@b@db/cat", "<unparseable>"),
        # An unencoded '/' in the user name: the credentials land in the database name, where rendering would
        # percent-encode the '@' (er%3Apw%40h): refused on the parsed parts.
        ("postgresql+psycopg2://us/er:pw@h/db", "<unparseable>"),
        ("postgresql://[::1]:5432/cat", "postgresql://[::1]:5432/cat"),
        ("sqlite:////tmp/catalog.db", "sqlite:////tmp/catalog.db"),
        ("not a url", "<unparseable>"),
    ],
)
def test_the_catalog_uri_is_reduced_as_the_catalog_parses_it(uri, reduced):
    assert plan_file._catalog_uri_without_credentials(uri) == reduced


@pytest.mark.parametrize(
    "url, reduced",
    [
        ("s3://key:pa/ss@warehouse/path", "s3://warehouse/path"),
        ("https://user:p?w#x@s3.example.com", "https://s3.example.com"),
        ("https://user:Zm9v/YmFy+@s3.example.com:9000/?x=1", "https://s3.example.com:9000/"),
        ("https://s3.example.com/a#frag", "https://s3.example.com/a"),
        ("/local/warehouse", "/local/warehouse"),
        ("user:secret@host", "<unparseable>"),
        # Accepted limitation: an '@' in the path cuts the bucket too (never leaking wins over precision).
        ("s3://bucket-a/team@corp/wh", "s3://corp/wh"),
        ("s3://key:pa/ss@corp/wh", "s3://corp/wh"),
    ],
)
def test_other_urls_lose_everything_up_to_the_last_at_sign(url, reduced):
    assert plan_file._url_without_credentials(url) == reduced


def test_unencoded_password_characters_never_reach_the_file(tmp_path):
    for secret in ("pa/ss-Zm9v", "p?w#x-Zm9v", "Zm9v/YmFy+"):
        args = _args(
            uri=f"postgresql+psycopg2://admin:{secret}@db:5432/cat",
            warehouse=f"s3://k:{secret}@wh/p",
            s3_endpoint=f"https://k:{secret}@s3",
        )
        context = plan_file.PlanContext(TOOL, "sha256:" + "0" * 64, plan_file.target_identity(args), {})
        text = _write(tmp_path, plan_file.build_plan_document(context, [])).read_text()
        assert "Zm9v" not in text and "admin" not in text and "@" not in text


def test_the_db_user_is_not_part_of_the_target_identity():
    """A dry-run with read-only credentials makes a plan that the apply job, with write credentials, accepts."""
    assert plan_file.target_identity(_args(db_user="reader")) == plan_file.target_identity(_args(db_user="writer"))


# --- Version and integrity checks ------------------------------------------------------------------------------------


def test_another_tool_version_is_refused(tmp_path):
    path = _write(tmp_path, plan_file.build_plan_document(_context(), _plans()))

    with pytest.raises(PlanFileError, match=r"tool version '1\.2\.3'; this is version 1\.2\.4.*Re-run dry-run"):
        plan_file.read_plan_file(str(path), "1.2.4")


@pytest.mark.parametrize("version", [1, 2, 3, 4, 6, 0, "3", True, None, 3.0])
def test_another_format_version_is_refused(tmp_path, version):
    path = _write(tmp_path, plan_file.build_plan_document(_context(), _plans()))
    _rewrite(path, lambda d: d.update(format_version=version), redigest=True)

    with pytest.raises(
        PlanFileError, match=f"format version .*reads only version {plan_file.PLAN_FILE_FORMAT_VERSION}"
    ):
        plan_file.read_plan_file(str(path), TOOL)


def test_an_edited_plan_fails_the_digest(tmp_path):
    path = _write(tmp_path, plan_file.build_plan_document(_context(), _plans()))
    _rewrite(path, lambda d: d["plans"].pop(), redigest=False)

    with pytest.raises(PlanFileError, match="does not match its digest"):
        plan_file.read_plan_file(str(path), TOOL)


def test_an_edited_plan_with_a_recomputed_digest_is_still_refused(tmp_path):
    """The digest is unkeyed: it catches corruption, not an attacker. The comparison with the recomputed plan
    is what makes a forged file harmless: it can only cause a refusal."""
    document = plan_file.build_plan_document(_context(), _plans())
    path = _write(tmp_path, document)

    def forge(d):
        drop = next(e for e in d["plans"] if e["action"] == "DROP")
        drop["object"]["database"] = "victim"

    _rewrite(path, forge, redigest=True)
    forged = plan_file.read_plan_file(str(path), TOOL)

    with pytest.raises(StalePlanError, match=r"differences in: gone\.t, victim\.t\)\. Nothing was applied"):
        plan_file.check_plans(forged, document)


@pytest.mark.parametrize(
    "content, message",
    [
        (b"\xff\xfe", "not valid JSON"),
        (b"[1, 2]", "top level is not a JSON object"),
        (b'{"format_version": 1, "format_version": 1}', "not valid JSON"),
        (b'{"format_version": NaN}', "not valid JSON"),
        # Python <= 3.13 stops parsing; 3.14 parses it, and the top level is then not an object: refused either way.
        (b"[" * 100_000 + b"]" * 100_000, "not valid JSON|top level is not a JSON object"),
        (b'{"format_version": %d, "tool_version": "1.2.3"}' % plan_file.PLAN_FILE_FORMAT_VERSION, "unexpected fields"),
    ],
)
def test_malformed_files_are_refused(tmp_path, content, message):
    path = tmp_path / "plan.json"
    path.write_bytes(content)

    with pytest.raises(PlanFileError, match=message):
        plan_file.read_plan_file(str(path), TOOL)


@pytest.mark.parametrize("digest", ["", "sha256:XYZ", "md5:" + "0" * 32, None, 7])
def test_a_malformed_digest_is_refused(tmp_path, digest):
    path = _write(tmp_path, plan_file.build_plan_document(_context(), _plans()))
    _rewrite(path, lambda d: d.update(digest=digest), redigest=False)

    with pytest.raises(PlanFileError, match="malformed digest"):
        plan_file.read_plan_file(str(path), TOOL)


def test_a_huge_file_is_refused_before_parsing(tmp_path, monkeypatch):
    monkeypatch.setattr(plan_file, "MAX_PLAN_FILE_BYTES", 10)
    path = tmp_path / "plan.json"
    path.write_text("{" + " " * 20 + "}")

    with pytest.raises(PlanFileError, match="larger than"):
        plan_file.read_plan_file(str(path), TOOL)


def test_a_missing_or_special_file_is_refused(tmp_path):
    with pytest.raises(PlanFileError, match="Cannot read the plan file"):
        plan_file.read_plan_file(str(tmp_path / "missing.json"), TOOL)
    with pytest.raises(PlanFileError, match="not a regular file"):
        plan_file.read_plan_file(str(tmp_path), TOOL)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with pytest.raises(PlanFileError, match="not a regular file"):
        plan_file.read_plan_file(str(fifo), TOOL)


def test_long_values_from_the_file_are_cut_in_messages(tmp_path):
    path = _write(tmp_path, plan_file.build_plan_document(_context(), _plans()))
    _rewrite(path, lambda d: d.update(tool_version="x" * 1000), redigest=True)

    with pytest.raises(PlanFileError) as error:
        plan_file.read_plan_file(str(path), TOOL)
    assert "x" * 100 not in str(error.value)


# --- Stale checks ----------------------------------------------------------------------------------------------------


def test_changed_schema_files_make_the_plan_stale():
    document = plan_file.build_plan_document(_context(), _plans())
    other = plan_file.PlanContext(**{**_context().__dict__, "schemas_digest": "sha256:" + "1" * 64})

    with pytest.raises(StalePlanError, match="schema files changed"):
        plan_file.check_context(document, other)


def test_another_target_is_refused():
    document = plan_file.build_plan_document(_context(), _plans())

    with pytest.raises(StalePlanError, match="different target catalog"):
        plan_file.check_context(document, _context(uri="postgresql://other-host/catalog"))


def test_other_options_are_refused_and_named():
    document = plan_file.build_plan_document(_context(), _plans())

    with pytest.raises(StalePlanError, match=r"different options \(allow_drops, max_format_version\)"):
        plan_file.check_context(document, _context(allow_drops=True, max_format_version=2))


def test_a_changed_target_object_makes_the_whole_plan_stale():
    saved = plan_file.build_plan_document(_context(), _plans())
    plans = _plans()
    plans[5].current_metadata = replace(plans[5].current_metadata, properties={"changed": "by someone else"})

    with pytest.raises(StalePlanError, match=r"stale: the target catalog changed.*\(differences in: gone\.t\)"):
        plan_file.check_plans(saved, plan_file.build_plan_document(_context(), plans))


def test_a_new_object_in_the_target_makes_the_plan_stale():
    saved = plan_file.build_plan_document(_context(), _plans())
    plans = _plans() + [EvolutionPlan(identifier=_ident("new", "t"), action=PlanAction.DROP)]

    with pytest.raises(StalePlanError, match=r"differences in: new\.t\)"):
        plan_file.check_plans(saved, plan_file.build_plan_document(_context(), plans))


def test_unreadable_saved_entries_are_named_safely():
    assert plan_file._changed_objects("not a list", []) == []
    assert plan_file._changed_objects([1, {"object": {"database": 5}}, {"object": "x"}], []) == ["<unreadable entry>"]


def test_many_differences_are_summarised():
    saved = plan_file.build_plan_document(_context(), [])
    plans = [EvolutionPlan(identifier=_ident("db", f"t{i:02}"), action=PlanAction.DROP) for i in range(12)]

    with pytest.raises(StalePlanError, match=r"db\.t09 and 2 more\)"):
        plan_file.check_plans(saved, plan_file.build_plan_document(_context(), plans))


# --- Schemas digest --------------------------------------------------------------------------------------------------


def _loaded(root: Path) -> LoadedDDLs:
    db_file, table_file = root / "db.sql", root / "nested" / "t.sql"
    table = LoadedTable(identifier=_ident("db", "t"), file_info=FileInfo(table_file, ""))
    db = LoadedDatabase(identifier=_ident("db"), file_info=FileInfo(db_file, ""), tables=[table])
    return LoadedDDLs(databases={"db": db})


def test_schemas_digest_covers_content_and_relative_paths(tmp_path):
    for root in (tmp_path / "a", tmp_path / "b"):
        (root / "nested").mkdir(parents=True)
        (root / "db.sql").write_text("CREATE DATABASE db;")
        (root / "nested" / "t.sql").write_text("CREATE TABLE db.t (id INT) USING iceberg;")

    digest_a = plan_file.schemas_digest(_loaded(tmp_path / "a"), str(tmp_path / "a"))
    assert digest_a == plan_file.schemas_digest(_loaded(tmp_path / "b"), str(tmp_path / "b"))

    (tmp_path / "b" / "nested" / "t.sql").write_text("CREATE TABLE db.t (id BIGINT) USING iceberg;")
    assert digest_a != plan_file.schemas_digest(_loaded(tmp_path / "b"), str(tmp_path / "b"))


def test_deep_nesting_inside_a_plan_is_refused(tmp_path):
    """Nesting the parser accepts but rendering can't (3.14 parses deeper than json.dumps recurses) is refused too."""
    document = plan_file.build_plan_document(_context(), [])
    text = plan_file.render(document)
    nested = "[" * 100_000 + "]" * 100_000
    path = tmp_path / "plan.json"
    path.write_text(text.replace('"plans": []', f'"plans": {nested}'))

    # Refused cleanly on every Python: by the parser, by rendering (<= 3.13), or by the digest (3.14 renders it).
    with pytest.raises(PlanFileError, match="not valid JSON|nested too deeply|does not match its digest"):
        plan_file.read_plan_file(str(path), TOOL)


def test_long_names_from_a_forged_file_are_shortened():
    saved = plan_file.build_plan_document(_context(), [])
    saved["plans"] = [{"object": {"database": "x" * 5000, "table": None}, "action": "DROP"}]
    saved["digest"] = plan_file._digest({k: v for k, v in saved.items() if k != "digest"})

    with pytest.raises(StalePlanError) as error:
        plan_file.check_plans(saved, plan_file.build_plan_document(_context(), []))
    assert "x" * 121 not in str(error.value)
    assert len(str(error.value)) < 400

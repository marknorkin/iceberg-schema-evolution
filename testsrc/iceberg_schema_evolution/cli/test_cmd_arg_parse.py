import os
import sys
from unittest.mock import patch

import pytest

from iceberg_schema_evolution.cli.cmd_arg_parse import parse_args, scrub_secret_env


@pytest.fixture
def global_args():
    """Arguments that must appear BEFORE the subcommand."""
    return ["--schemas-dir", "/tmp/schemas", "--target-catalog-name", "prod_catalog"]


@pytest.fixture
def jdbc_args():
    """Arguments that must appear AFTER the 'jdbc' subcommand."""
    return [
        "--uri",
        "postgresql://localhost:5432/iceberg",
        "--warehouse",
        "s3://warehouse",
        "--s3-endpoint",
        "http://minio:9000",
    ]


class _ParserError(Exception):
    pass


def _raise_parser_error(message: str):
    raise _ParserError(message)


def _parse_error(argv: list[str], env: dict[str, str]) -> str:
    """The message parse_args fails with, read from parser.error itself (not from the captured stderr)."""
    with (
        patch.dict("os.environ", env, clear=True),
        patch("argparse.ArgumentParser.error", side_effect=_raise_parser_error),
        pytest.raises(_ParserError) as exc,
    ):
        parse_args(argv)
    return str(exc.value)


def test_parse_args_success_with_cli_credentials(global_args, jdbc_args):
    """
    Scenario: All credentials provided directly via CLI flags.
    """
    jdbc_creds = [
        "--db-user",
        "admin",
        "--db-password",
        "secret",
        "--s3-access-key",
        "minio",
        "--s3-secret-key",
        "minio123",
    ]

    # Order: [Global] -> [Subcommand] -> [Subcommand Args]
    cli_input = global_args + ["jdbc"] + jdbc_args + jdbc_creds

    with patch.object(sys, "argv", ["prog"] + cli_input):
        args = parse_args()

    assert args.schemas_dir == "/tmp/schemas"
    assert args.target_catalog_type == "jdbc"
    assert args.db_user == "admin"
    assert args.s3_access_key == "minio"
    # Defaults
    assert args.mode == "dry-run"
    assert args.ddl_format == "yaml"
    assert args.allow_drops is False
    assert args.allow_format_upgrade is False


def test_parse_args_success_with_env_credentials(global_args, jdbc_args):
    """
    Scenario: Credentials missing from CLI but present in Environment Variables.
    """
    cli_input = global_args + ["jdbc"] + jdbc_args

    env_vars = {
        "DB_USER": "env_admin",
        "DB_PASSWORD": "env_password",
        "MINIO_ACCESS_KEY": "env_access",
        "MINIO_SECRET_KEY": "env_secret",
    }

    with patch.object(sys, "argv", ["prog"] + cli_input), patch.dict("os.environ", env_vars):
        args = parse_args()

    assert args.db_user == "env_admin"
    assert args.db_password == "env_password"
    assert args.s3_access_key == "env_access"
    assert args.s3_secret_key == "env_secret"


def test_parse_args_db_credentials_are_optional(global_args, jdbc_args):
    """
    Scenario: no DB credentials anywhere: the URI is used as is (credentials in it, PGPASSWORD, ~/.pgpass).
    """
    cli_input = global_args + ["jdbc"] + jdbc_args + ["--s3-access-key", "key", "--s3-secret-key", "secret"]

    with patch.dict("os.environ", {}, clear=True):
        args = parse_args(cli_input)

    assert args.db_user is None
    assert args.db_password is None


def test_parse_args_s3_keys_are_optional(global_args, jdbc_args):
    """
    Scenario: no S3 keys anywhere: PyArrow falls back to the default AWS credential chain.
    """
    cli_input = global_args + ["jdbc"] + jdbc_args + ["--db-user", "user", "--db-password", "pass"]

    with patch.dict("os.environ", {}, clear=True):
        args = parse_args(cli_input)

    assert args.s3_access_key is None
    assert args.s3_secret_key is None


@pytest.mark.parametrize(
    "env",
    [{"S3_ACCESS_KEY": "only-access"}, {"S3_SECRET_KEY": "only-secret"}, {"MINIO_ACCESS_KEY": "only-access"}],
)
def test_parse_args_fails_with_only_one_s3_key(global_args, jdbc_args, env):
    assert "Set both S3 keys" in _parse_error(global_args + ["jdbc"] + jdbc_args, env)


def test_parse_args_reads_s3_env_vars(global_args, jdbc_args):
    env = {"S3_ACCESS_KEY": "s3-access", "S3_SECRET_KEY": "s3-secret"}
    with patch.dict("os.environ", env, clear=True):
        args = parse_args(global_args + ["jdbc"] + jdbc_args)
    assert (args.s3_access_key, args.s3_secret_key) == ("s3-access", "s3-secret")


def test_parse_args_s3_env_vars_take_precedence_over_minio_aliases(global_args, jdbc_args):
    env = {
        "S3_ACCESS_KEY": "s3-access",
        "S3_SECRET_KEY": "s3-secret",
        "MINIO_ACCESS_KEY": "minio-access",
        "MINIO_SECRET_KEY": "minio-secret",
    }
    with patch.dict("os.environ", env, clear=True):
        args = parse_args(global_args + ["jdbc"] + jdbc_args)
    assert (args.s3_access_key, args.s3_secret_key) == ("s3-access", "s3-secret")


def test_parse_args_cli_flags_take_precedence_over_env(global_args, jdbc_args):
    env = {"DB_PASSWORD": "env-password", "S3_ACCESS_KEY": "env-access", "S3_SECRET_KEY": "env-secret"}
    cli = ["--db-password", "cli-password", "--s3-access-key", "cli-access", "--s3-secret-key", "cli-secret"]
    with patch.dict("os.environ", env, clear=True):
        args = parse_args(global_args + ["jdbc"] + jdbc_args + cli)
    assert (args.db_password, args.s3_access_key, args.s3_secret_key) == ("cli-password", "cli-access", "cli-secret")


def test_parse_args_reads_secret_files(global_args, jdbc_args, tmp_path):
    files = {
        "DB_USER": "file-user\n",
        "DB_PASSWORD": "p@ss word:/%\r\n",
        "S3_ACCESS_KEY": "file-access",
        "S3_SECRET_KEY": "file-secret\n",
    }
    env = {}
    for name, content in files.items():
        path = tmp_path / name.lower()
        path.write_text(content, encoding="utf-8", newline="")
        env[f"{name}_FILE"] = str(path)

    with patch.dict("os.environ", env, clear=True):
        args = parse_args(global_args + ["jdbc"] + jdbc_args)

    assert args.db_user == "file-user"
    assert args.db_password == "p@ss word:/%"
    assert args.s3_access_key == "file-access"
    assert args.s3_secret_key == "file-secret"


def test_parse_args_secret_file_keeps_inner_whitespace(global_args, jdbc_args, tmp_path):
    path = tmp_path / "pw"
    path.write_text(" two\nlines \n\n", encoding="utf-8")
    with patch.dict("os.environ", {"DB_PASSWORD_FILE": str(path)}, clear=True):
        args = parse_args(global_args + ["jdbc"] + jdbc_args)
    assert args.db_password == " two\nlines \n"


def test_parse_args_fails_when_env_and_file_are_both_set(global_args, jdbc_args, tmp_path):
    path = tmp_path / "pw"
    path.write_text("from-file", encoding="utf-8")
    env = {"DB_PASSWORD": "from-env", "DB_PASSWORD_FILE": str(path)}
    err = _parse_error(global_args + ["jdbc"] + jdbc_args, env)
    assert "Both DB_PASSWORD and DB_PASSWORD_FILE are set" in err
    assert "from-env" not in err and "from-file" not in err


@pytest.mark.parametrize(
    "content", [None, b"", b"\n", b"ab\xffSECRET\n"], ids=["missing", "empty", "newline-only", "not-utf8"]
)
def test_parse_args_fails_on_unusable_secret_file(global_args, jdbc_args, tmp_path, content):
    path = tmp_path / "secret"
    if content is not None:
        path.write_bytes(content)
    err = _parse_error(global_args + ["jdbc"] + jdbc_args, {"S3_SECRET_KEY_FILE": str(path)})
    assert "S3_SECRET_KEY_FILE" in err
    assert "0x" not in err and "SECRET\n" not in err


def test_parse_args_reads_file_when_the_plain_var_is_empty(global_args, jdbc_args, tmp_path):
    """CI systems expand an unset secret to "": that must not count as setting both NAME and NAME_FILE."""
    path = tmp_path / "pw"
    path.write_text("from-file", encoding="utf-8")
    with patch.dict("os.environ", {"DB_PASSWORD": "", "DB_PASSWORD_FILE": str(path)}, clear=True):
        args = parse_args(global_args + ["jdbc"] + jdbc_args)
    assert args.db_password == "from-file"


def test_scrub_secret_env_removes_only_the_credential_vars():
    secret_vars = {
        name: "x"
        for base in ("DB_USER", "DB_PASSWORD", "S3_ACCESS_KEY", "S3_SECRET_KEY", "MINIO_ACCESS_KEY", "MINIO_SECRET_KEY")
        for name in (base, f"{base}_FILE")
    }
    kept_vars = {"AWS_ACCESS_KEY_ID": "a", "AWS_SECRET_ACCESS_KEY": "b", "AWS_SESSION_TOKEN": "c", "PATH": "/bin"}
    with patch.dict("os.environ", {**secret_vars, **kept_vars}, clear=True):
        scrub_secret_env()
        assert dict(os.environ) == kept_vars


def test_parse_args_fails_when_uri_has_other_credentials(global_args):
    argv = global_args + [
        "jdbc",
        "--uri",
        "postgresql://uri-user:uri-password@localhost:5432/iceberg",
        "--warehouse",
        "s3://warehouse",
        "--s3-endpoint",
        "http://minio:9000",
    ]
    err = _parse_error(argv, {"DB_PASSWORD": "env-password"})
    assert "already contains a password" in err
    assert "uri-password" not in err and "env-password" not in err


def test_parse_args_optional_flags(global_args, jdbc_args):
    """
    Scenario: Testing non-required flags like mode, format, allow-drops.
    """
    creds = ["--db-user", "u", "--db-password", "p", "--s3-access-key", "k", "--s3-secret-key", "s"]

    optional_flags = ["--mode", "apply", "--ddl-format", "sql", "--allow-drops", "--allow-format-upgrade"]

    cli_input = global_args + optional_flags + ["jdbc"] + jdbc_args + creds

    with patch.object(sys, "argv", ["prog"] + cli_input):
        args = parse_args()

    assert args.mode == "apply"
    assert args.ddl_format == "sql"
    assert args.allow_drops is True
    assert args.allow_format_upgrade is True


def test_parse_args_fails_invalid_mode(global_args, jdbc_args):
    """
    Scenario: Invalid choice for --mode.
    """
    # Invalid flag position doesn't matter if value is invalid,
    # but let's place it correctly to ensure we test the value check.
    cli_input = global_args + ["--mode", "destroy", "jdbc"] + jdbc_args

    with patch.object(sys, "argv", ["prog"] + cli_input), pytest.raises(SystemExit):
        parse_args()


def test_parse_args_fails_missing_subcommand(global_args):
    """
    Scenario: No catalog implementation provided (e.g., missing 'jdbc').
    """
    cli_input = global_args  # Ends without 'jdbc'

    with patch.object(sys, "argv", ["prog"] + cli_input), pytest.raises(SystemExit):
        parse_args()


_CREDS = ["--db-user", "u", "--db-password", "p", "--s3-access-key", "a", "--s3-secret-key", "s"]


def test_spark_conf_defaults_to_empty(global_args, jdbc_args):
    args = parse_args(global_args + ["jdbc"] + jdbc_args + _CREDS)
    assert args.spark_conf == []


def test_spark_conf_is_repeatable_and_keeps_equals_in_value(global_args, jdbc_args):
    argv = global_args + [
        "--spark-conf",
        "spark.jars.repositories=https://nexus.example.com/maven",
        "--spark-conf",
        "spark.driver.extraJavaOptions=-Dfoo=bar",
    ]
    args = parse_args(argv + ["jdbc"] + jdbc_args + _CREDS)
    assert dict(args.spark_conf) == {
        "spark.jars.repositories": "https://nexus.example.com/maven",
        "spark.driver.extraJavaOptions": "-Dfoo=bar",
    }


@pytest.mark.parametrize("bad", ["no-equals-sign", "=value-without-key"])
def test_spark_conf_rejects_malformed_values(global_args, jdbc_args, bad):
    with pytest.raises(SystemExit):
        parse_args(global_args + ["--spark-conf", bad, "jdbc"] + jdbc_args + _CREDS)


def test_version_prints_the_installed_stack_without_other_args(capsys):
    with pytest.raises(SystemExit) as exc:
        parse_args(["--version"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert out.startswith("iceberg-schema-evolution ")
    assert "pyspark" in out and "pyiceberg" in out


def test_max_format_version(global_args, jdbc_args):
    creds = ["--db-user", "u", "--db-password", "p", "--s3-access-key", "a", "--s3-secret-key", "s"]
    assert parse_args(global_args + ["jdbc"] + jdbc_args + creds).max_format_version is None
    args = parse_args(global_args + ["--max-format-version", "1", "jdbc"] + jdbc_args + creds)
    assert args.max_format_version == 1
    with pytest.raises(SystemExit):
        parse_args(global_args + ["--max-format-version", "4", "jdbc"] + jdbc_args + creds)


def test_plan_out_is_for_dry_run_and_plan_for_apply(jdbc_args, capsys):
    base = ["--schemas-dir", "/s", "--target-catalog-name", "c"]
    dry_run = parse_args(base + ["--mode", "dry-run", "--plan-out", "p.json", "jdbc"] + jdbc_args + _CREDS)
    assert (dry_run.plan_out, dry_run.plan) == ("p.json", None)
    apply = parse_args(base + ["--mode", "apply", "--plan", "p.json", "jdbc"] + jdbc_args + _CREDS)
    assert (apply.plan_out, apply.plan) == (None, "p.json")

    with pytest.raises(SystemExit):
        parse_args(base + ["--mode", "apply", "--plan-out", "p.json", "jdbc"] + jdbc_args + _CREDS)
    assert "--plan-out is for --mode dry-run" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        parse_args(base + ["--mode", "apply", "--report-out", "r.md", "jdbc"] + jdbc_args + _CREDS)
    assert "--report-out is for --mode dry-run" in capsys.readouterr().err
    assert parse_args(base + ["--report-out", "r.md", "jdbc"] + jdbc_args + _CREDS).report_out == "r.md"
    with pytest.raises(SystemExit):
        parse_args(base + ["--plan", "p.json", "jdbc"] + jdbc_args + _CREDS)
    assert "--plan is for --mode apply" in capsys.readouterr().err


def test_a_malformed_spark_conf_is_not_quoted(global_args, jdbc_args, capsys):
    with pytest.raises(SystemExit):
        parse_args(global_args + ["--spark-conf", "demo.password sentinel", "jdbc"] + jdbc_args + _CREDS)
    error = capsys.readouterr().err
    assert "expected KEY=VALUE" in error and "sentinel" not in error

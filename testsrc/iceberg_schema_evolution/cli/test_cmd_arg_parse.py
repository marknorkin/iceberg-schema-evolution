import sys
from unittest.mock import patch

import pytest

from iceberg_schema_evolution.cli.cmd_arg_parse import parse_args


@pytest.fixture
def global_args():
    """Arguments that must appear BEFORE the subcommand."""
    return ["--schemas-dir", "/tmp/schemas", "--target-catalog-name", "prod_catalog"]


@pytest.fixture
def jdbc_args():
    """Arguments that must appear AFTER the 'jdbc' subcommand."""
    return [
        "--uri",
        "jdbc:postgresql://localhost:5432/iceberg",
        "--warehouse",
        "s3://warehouse",
        "--s3-endpoint",
        "http://minio:9000",
    ]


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


def test_parse_args_fails_missing_db_credentials(global_args, jdbc_args):
    """
    Scenario: DB User/Pass missing from both CLI and Env Vars.
    """
    # Provide S3 keys but omit DB creds
    cli_input = global_args + ["jdbc"] + jdbc_args + ["--s3-access-key", "key", "--s3-secret-key", "secret"]

    with (
        patch.object(sys, "argv", ["prog"] + cli_input),
        patch.dict("os.environ", {}, clear=True),
        pytest.raises(SystemExit),
    ):
        parse_args()


def test_parse_args_fails_missing_s3_credentials(global_args, jdbc_args):
    """
    Scenario: S3 Keys missing from both CLI and Env Vars.
    """
    # Provide DB creds but omit S3 keys
    cli_input = global_args + ["jdbc"] + jdbc_args + ["--db-user", "user", "--db-password", "pass"]

    with (
        patch.object(sys, "argv", ["prog"] + cli_input),
        patch.dict("os.environ", {}, clear=True),
        pytest.raises(SystemExit),
    ):
        parse_args()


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

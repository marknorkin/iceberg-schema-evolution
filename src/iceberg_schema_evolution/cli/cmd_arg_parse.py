import argparse
import os
from pathlib import Path

from iceberg_schema_evolution.catalogs.local.file_loader.file_loader_models import DDLsFileFormat
from iceberg_schema_evolution.catalogs.target.target_catalog import CatalogCredentialsError, merge_credentials_into_uri

# Secret args and the env vars they fall back to, in order. Each name also has a NAME_FILE variant
# (the Docker / Kubernetes secret-file convention) that holds the path of a file with the value.
SECRET_ENV_FALLBACKS: dict[str, tuple[str, ...]] = {
    "db_user": ("DB_USER",),
    "db_password": ("DB_PASSWORD",),
    "s3_access_key": ("S3_ACCESS_KEY", "MINIO_ACCESS_KEY"),
    "s3_secret_key": ("S3_SECRET_KEY", "MINIO_SECRET_KEY"),
}


def parse_args(argv: list[str] = None) -> argparse.Namespace:
    """
    Parses command line arguments for the Iceberg Schema Evolution Tool.
    """
    parser = argparse.ArgumentParser(
        description="Iceberg Schema Evolution Tool: Manages declarative schema changes.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )

    parser.add_argument(
        "--version",
        action=_VersionAction,
        help="Show the tool version, the installed Python/PySpark/PyIceberg stack and whether it is supported.",
    )

    # --- Core Options ---
    parser.add_argument(
        "--schemas-dir",
        type=str,
        required=True,
        help="Absolute path to the directory containing DDLs in either SQL/YAML format.",
    )

    parser.add_argument(
        "--target-catalog-name",
        type=str,
        required=True,
        help="Name of the target Iceberg catalog (e.g., 'prod', 'staging') as defined in PyIceberg config.",
    )

    # Dynamic choices from Enum
    available_formats = [e.name.lower() for e in DDLsFileFormat]
    parser.add_argument(
        "--ddl-format",
        choices=available_formats,
        default="yaml",
        help=f"Format of definition files. Options: {available_formats}",
    )

    parser.add_argument(
        "--mode",
        choices=["dry-run", "apply"],
        default="dry-run",
        help="Execution mode. 'dry-run' previews changes; 'apply' executes them.",
    )

    parser.add_argument(
        "--plan-out",
        metavar="FILE",
        default=None,
        help="dry-run only: write the plan to FILE (JSON, no secrets), for a later 'apply --plan FILE'.",
    )

    parser.add_argument(
        "--report-out",
        metavar="FILE",
        default=None,
        help="dry-run only: write the full report of the changes to FILE (Markdown), for a reviewer.",
    )

    parser.add_argument(
        "--plan",
        metavar="FILE",
        default=None,
        help="apply only: a plan file from 'dry-run --plan-out'. Apply recomputes the plan and changes nothing "
        "unless it equals the file (same tool version, schema files, target, options and plans).",
    )

    parser.add_argument(
        "--allow-drops",
        action="store_true",
        help=(
            "SAFETY OVERRIDE: If set, the tool is allowed to DROP tables or databases "
            "that exist in the Target but are missing from the Local definitions. "
            "Use with extreme caution."
        ),
    )

    parser.add_argument(
        "--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"], help="Set the logging level"
    )

    parser.add_argument(
        "--allow-format-upgrade",
        action="store_true",
        default=False,
        help="Allow upgrading a table's format version (e.g. v1 -> v2) when the schema files declare a higher "
        "'format-version'. Upgrades cannot be undone and drop support for readers of the old version.",
    )

    parser.add_argument(
        "--max-format-version",
        type=int,
        choices=[1, 2, 3],
        default=None,
        help="Highest table format version the engines reading the target support. Planning fails if a table "
        "would be created or upgraded beyond it (a table whose files don't declare 'format-version' is created "
        "with the engine default, v2). Default: no limit beyond what PyIceberg can write.",
    )

    parser.add_argument(
        "--spark-conf",
        action="append",
        default=[],
        type=_parse_spark_conf,
        metavar="KEY=VALUE",
        help=(
            "Extra config for the local Spark session; repeatable. "
            "E.g. spark.driver.memory=2g. Setting spark.jars.packages opts in to resolving the Spark jars "
            "through Ivy, which checks no sha256 (default: verified jars, mirror via MAVEN_REPO_URL)."
        ),
    )

    # --- Catalog Implementation Sub-commands ---
    subparsers = parser.add_subparsers(
        dest="target_catalog_type", required=True, help="Target Iceberg Catalog Type Implementation"
    )

    # Parent parser for shared S3 args (avoids duplication)
    s3_parser = argparse.ArgumentParser(add_help=False)
    s3_group = s3_parser.add_argument_group("S3 / MinIO Storage Options")
    s3_group.add_argument("--s3-endpoint", required=True, help="S3 or MinIO Endpoint URL")
    s3_group.add_argument(
        "--s3-access-key",
        default=None,
        help="Prefer the S3_ACCESS_KEY or S3_ACCESS_KEY_FILE env var (MINIO_ACCESS_KEY also works): "
        "command-line values are visible to other processes. Leave both S3 keys unset to use the default "
        "AWS credential chain (env, shared config, instance profile, IRSA).",
    )
    s3_group.add_argument(
        "--s3-secret-key",
        default=None,
        help="Prefer the S3_SECRET_KEY or S3_SECRET_KEY_FILE env var (MINIO_SECRET_KEY also works).",
    )
    s3_group.add_argument("--s3-region", default="us-east-1", help="S3 Region")

    # JDBC Catalog Parser
    jdbc_parser = subparsers.add_parser(
        "jdbc", parents=[s3_parser], help="Use JDBC Catalog (e.g. Postgres/MySQL backing)"
    )
    jdbc_parser.add_argument("--uri", required=True, help="JDBC Connection URI (e.g. postgresql://host:5432/db)")
    jdbc_parser.add_argument("--warehouse", required=True, help="Warehouse Root Path (e.g. s3a://warehouse/)")
    jdbc_parser.add_argument(
        "--db-user",
        default=None,
        help="Prefer the DB_USER or DB_USER_FILE env var. Merged into --uri; leave unset to use the URI as is.",
    )
    jdbc_parser.add_argument(
        "--db-password",
        default=None,
        help="Prefer the DB_PASSWORD or DB_PASSWORD_FILE env var: command-line values are visible to other "
        "processes. Merged into --uri; leave unset to use the URI as is (or PGPASSWORD / ~/.pgpass).",
    )

    if argv is None:
        args = parser.parse_args()
    else:
        args = parser.parse_args(argv)

    # Post-Parsing Validation
    if args.plan_out is not None and args.mode != "dry-run":
        parser.error("--plan-out is for --mode dry-run; apply a saved plan with --plan.")
    if args.report_out is not None and args.mode != "dry-run":
        parser.error("--report-out is for --mode dry-run.")
    if args.plan is not None and args.mode != "apply":
        parser.error("--plan is for --mode apply; write a plan with --mode dry-run --plan-out.")
    if args.target_catalog_type == "jdbc":
        _validate_jdbc_args(args, parser)

    return args


class _VersionAction(argparse.Action):
    """Like action="version", but builds the report only when asked (it inspects the installed packages)."""

    def __init__(self, option_strings, dest=argparse.SUPPRESS, default=argparse.SUPPRESS, help=None):
        super().__init__(option_strings=option_strings, dest=dest, default=default, nargs=0, help=help)

    def __call__(self, parser, namespace, values, option_string=None):
        from iceberg_schema_evolution.compat import describe_installed

        print(describe_installed())  # stdout, like argparse's own version action
        parser.exit()


def _parse_spark_conf(value: str) -> tuple[str, str]:
    key, sep, conf_value = value.partition("=")
    key = key.strip()
    if not sep or not key:
        raise argparse.ArgumentTypeError(
            "expected KEY=VALUE (the given text is not shown, because it can hold a secret)"
        )
    return key, conf_value


def _validate_jdbc_args(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    """Fills the credentials from the env and checks they can be used. Messages never include secret values."""
    for dest, env_names in SECRET_ENV_FALLBACKS.items():
        if not getattr(args, dest, None):
            try:
                setattr(args, dest, _secret_from_env(env_names))
            except ValueError as e:
                parser.error(str(e))

    if bool(args.s3_access_key) != bool(args.s3_secret_key):
        parser.error(
            "Set both S3 keys (S3_ACCESS_KEY and S3_SECRET_KEY, or --s3-access-key and --s3-secret-key), "
            "or neither to use the default AWS credential chain."
        )

    try:
        merge_credentials_into_uri(args.uri, args.db_user, args.db_password)
    except CatalogCredentialsError as e:
        parser.error(str(e))


def _secret_from_env(env_names: tuple[str, ...]) -> str | None:
    """
    The value of the first of env_names that is set, read either from NAME or from the file NAME_FILE points to
    (one trailing newline stripped). Setting both NAME and NAME_FILE is an error.
    """
    for name in env_names:
        value = os.environ.get(name)
        file_name = os.environ.get(f"{name}_FILE")
        if value and file_name:
            raise ValueError(f"Both {name} and {name}_FILE are set; set only one.")
        if value:
            return value
        if file_name:
            try:
                content = Path(file_name).read_text(encoding="utf-8")
            except OSError as e:
                raise ValueError(f"Cannot read {name}_FILE ({file_name}): {e.strerror or e}") from None
            except UnicodeDecodeError:  # its message would quote a byte of the secret
                raise ValueError(f"{name}_FILE ({file_name}) is not valid UTF-8.") from None
            content = content.removesuffix("\n").removesuffix("\r")
            if not content:
                raise ValueError(f"{name}_FILE ({file_name}) is empty.")
            return content
    return None


def scrub_secret_env() -> None:
    """
    Removes the credential env vars (and their *_FILE variants) once parse_args has read them, so that child
    processes such as the local Spark JVM don't inherit them. AWS_* stay: PyArrow's default credential chain
    reads them.
    """
    for env_names in SECRET_ENV_FALLBACKS.values():
        for name in env_names:
            os.environ.pop(name, None)
            os.environ.pop(f"{name}_FILE", None)

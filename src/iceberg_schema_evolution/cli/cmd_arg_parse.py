import argparse
import os

from iceberg_schema_evolution.catalogs.local.file_loader.file_loader_models import DDLsFileFormat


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
            "E.g. spark.jars.repositories=https://nexus.example.com/maven to resolve jars through a mirror."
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
        "--s3-access-key", default=os.environ.get("MINIO_ACCESS_KEY"), help="Defaults to MINIO_ACCESS_KEY env var"
    )
    s3_group.add_argument(
        "--s3-secret-key", default=os.environ.get("MINIO_SECRET_KEY"), help="Defaults to MINIO_SECRET_KEY env var"
    )
    s3_group.add_argument("--s3-region", default="us-east-1", help="S3 Region")

    # JDBC Catalog Parser
    jdbc_parser = subparsers.add_parser(
        "jdbc", parents=[s3_parser], help="Use JDBC Catalog (e.g. Postgres/MySQL backing)"
    )
    jdbc_parser.add_argument("--uri", required=True, help="JDBC Connection URI (e.g. postgresql://host:5432/db)")
    jdbc_parser.add_argument("--warehouse", required=True, help="Warehouse Root Path (e.g. s3a://warehouse/)")
    jdbc_parser.add_argument("--db-user", default=os.environ.get("DB_USER"), help="Defaults to DB_USER env var")
    jdbc_parser.add_argument(
        "--db-password", default=os.environ.get("DB_PASSWORD"), help="Defaults to DB_PASSWORD env var"
    )

    if argv is None:
        args = parser.parse_args()
    else:
        args = parser.parse_args(argv)

    # Post-Parsing Validation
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
        raise argparse.ArgumentTypeError(f"expected KEY=VALUE, got '{value}'")
    return key, conf_value


def _validate_jdbc_args(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    """Validates that all required credentials are present."""
    if not args.db_user:
        parser.error("Database user is required. Set --db-user or DB_USER env var.")
    if not args.db_password:
        parser.error("Database password is required. Set --db-password or DB_PASSWORD env var.")

    if not args.s3_access_key:
        parser.error("S3 Access Key is required. Set --s3-access-key or MINIO_ACCESS_KEY env var.")
    if not args.s3_secret_key:
        parser.error("S3 Secret Key is required. Set --s3-secret-key or MINIO_SECRET_KEY env var.")

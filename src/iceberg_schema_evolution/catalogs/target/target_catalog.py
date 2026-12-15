from pyiceberg.catalog import Catalog, load_catalog
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


class CatalogCredentialsError(ValueError):
    """The catalog URI and the --db-user/--db-password values can't be combined. Never carries the secrets."""


def load_target_catalog(catalog_name: str, props: dict[str, str]) -> Catalog:
    """Loads the target Iceberg catalog using PyIceberg"""
    return load_catalog(catalog_name, **props)


def build_catalog_props_from_jdbc_related_args(args) -> dict[str, str]:
    """
    Builds the PyIceberg `sql` catalog properties. The result holds credentials: never log it.

    S3 keys are passed only when set; without them PyArrow falls back to the default AWS credential
    chain (env, shared config, instance profile, IRSA / web identity).
    """
    iceberg_properties = {
        "type": "sql",
        # PyIceberg's SqlCatalog only reads the URI, so the DB credentials have to go inside it.
        "uri": merge_credentials_into_uri(args.uri, args.db_user, args.db_password),
        "warehouse": args.warehouse,
        # MinIO / S3 Configuration
        "s3.endpoint": args.s3_endpoint,
        "s3.region": args.s3_region,
        # Critical for MinIO compatibility
        "s3.path-style-access": "true",
        # Explicitly tell PyIceberg to use S3FileIO
        "io-impl": "org.apache.iceberg.aws.s3.S3FileIO",
    }
    if args.s3_access_key:
        iceberg_properties["s3.access-key-id"] = args.s3_access_key
    if args.s3_secret_key:
        iceberg_properties["s3.secret-access-key"] = args.s3_secret_key
    return iceberg_properties


def merge_credentials_into_uri(uri: str, user: str | None, password: str | None) -> str:
    """
    Returns the SQLAlchemy URI with the user and password set (special characters escaped).
    Without either, the URI is used as is (credentials in the URI, PGPASSWORD or ~/.pgpass still work).

    A URI that already carries credentials is accepted only if they match the given ones.
    Error messages never include the URI or the credentials.
    """
    if not user and not password:
        return uri
    try:
        url = make_url(uri)
    except (ArgumentError, ValueError):  # ValueError: e.g. a non-numeric port
        raise CatalogCredentialsError(
            "The catalog --uri is not a valid SQLAlchemy URL (expected e.g. postgresql+psycopg2://host:5432/db, "
            "without a 'jdbc:' prefix)."
        ) from None
    if url.get_backend_name() == "sqlite":
        raise CatalogCredentialsError("A SQLite catalog takes no credentials: unset --db-user/--db-password.")

    # The driver also takes ?user= / ?password=, and those override the userinfo, so check both places.
    for field, userinfo_value, given in (("user", url.username, user), ("password", url.password, password)):
        query_value = url.query.get(field)
        embedded_values = [userinfo_value, *(query_value if isinstance(query_value, tuple) else (query_value,))]
        if given and any(embedded is not None and embedded != given for embedded in embedded_values):
            raise CatalogCredentialsError(
                f"The catalog --uri already contains a {field} that differs from the one given with "
                f"--db-{field} / DB_{field.upper()}. Remove the credentials from the URI."
            )

    url = url.set(username=user or url.username, password=password or url.password)
    return url.render_as_string(hide_password=False)

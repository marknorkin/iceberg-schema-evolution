from argparse import Namespace

import pytest
from pyiceberg.catalog import Catalog
from sqlalchemy.engine import make_url

from iceberg_schema_evolution.catalogs.target.target_catalog import (
    CatalogCredentialsError,
    build_catalog_props_from_jdbc_related_args,
    load_target_catalog,
    merge_credentials_into_uri,
)


def test_build_catalog_props_correctly_maps_args():
    """
    Verifies that CLI arguments are correctly translated into the specific
    dictionary keys required by PyIceberg's JDBC catalog configuration.
    """
    # given
    args = Namespace(
        uri="postgresql+psycopg2://localhost:5432/iceberg_catalog",
        warehouse="s3://my-bucket/warehouse",
        db_user="admin",
        db_password="secret_password",
        # S3 / MinIO args
        s3_endpoint="http://minio:9000",
        s3_access_key="minio",
        s3_secret_key="minio123",
        s3_region="us-east-1",
    )

    # when
    props = build_catalog_props_from_jdbc_related_args(args)

    # then
    expected_props = {
        "type": "sql",
        "uri": "postgresql+psycopg2://admin:secret_password@localhost:5432/iceberg_catalog",
        "warehouse": "s3://my-bucket/warehouse",
        "s3.endpoint": "http://minio:9000",
        "s3.access-key-id": "minio",
        "s3.secret-access-key": "minio123",
        "s3.region": "us-east-1",
        "s3.path-style-access": "true",
        "io-impl": "org.apache.iceberg.aws.s3.S3FileIO",
    }

    assert props == expected_props


def test_build_catalog_props_handles_missing_optional_s3_args():
    """
    Verifies behavior when optional S3 args might be missing (None).
    """
    # given
    args = Namespace(
        uri="sqlite:///:memory:",
        warehouse="/tmp/warehouse",
        db_user=None,
        db_password=None,
        s3_endpoint=None,
        s3_access_key=None,
        s3_secret_key=None,
        s3_region="us-east-1",
    )

    # when
    props = build_catalog_props_from_jdbc_related_args(args)

    # then
    # Verify core keys exist
    assert props["type"] == "sql"
    assert props["io-impl"] == "org.apache.iceberg.aws.s3.S3FileIO"

    assert props["uri"] == "sqlite:///:memory:"
    # No static keys: PyArrow uses the default AWS credential chain
    assert "s3.access-key-id" not in props
    assert "s3.secret-access-key" not in props


@pytest.mark.parametrize(
    "uri, user, password, expected",
    [
        ("postgresql://h:5432/db", "u", "p", "postgresql://u:p@h:5432/db"),
        ("postgresql+psycopg2://h/db?sslmode=require", "u", "p", "postgresql+psycopg2://u:p@h/db?sslmode=require"),
        ("postgresql://u@h/db", None, "p", "postgresql://u:p@h/db"),
        ("postgresql://h/db", "u", None, "postgresql://u@h/db"),
        # Matching credentials in the URI are accepted
        ("postgresql://u:p@h/db", "u", "p", "postgresql://u:p@h/db"),
        ("postgresql://h/db?password=p", "u", "p", "postgresql://u:p@h/db?password=p"),
        # Nothing given: the URI is kept verbatim, whatever it holds
        ("postgresql://u:p@h/db", None, None, "postgresql://u:p@h/db"),
        ("sqlite:///:memory:", None, None, "sqlite:///:memory:"),
    ],
)
def test_merge_credentials_into_uri(uri, user, password, expected):
    assert merge_credentials_into_uri(uri, user, password) == expected


def test_merge_credentials_escapes_special_characters():
    password = "p@ss:w/rd%#? x"
    merged = merge_credentials_into_uri("postgresql://h:5432/db", "us@r", password)
    url = make_url(merged)
    assert (url.username, url.password, url.host, url.port, url.database) == ("us@r", password, "h", 5432, "db")


@pytest.mark.parametrize(
    "uri, user, password, match",
    [
        ("postgresql://other:p@h/db", "u", "p", "already contains a user"),
        ("postgresql://u:other@h/db", "u", "p", "already contains a password"),
        ("postgresql://h/db?password=other", "u", "p", "already contains a password"),
        ("postgresql://h/db?user=other", "u", "p", "already contains a user"),
        ("postgresql://h/db?password=p&password=other", "u", "p", "already contains a password"),
        ("jdbc:postgresql://h/db", "u", "p", "not a valid SQLAlchemy URL"),
        ("postgresql://h:abc/db", "u", "p", "not a valid SQLAlchemy URL"),
        ("sqlite:////tmp/catalog.db", "u", "p", "SQLite catalog takes no credentials"),
    ],
)
def test_merge_credentials_rejects_conflicts_without_leaking(uri, user, password, match):
    with pytest.raises(CatalogCredentialsError, match=match) as exc:
        merge_credentials_into_uri(uri, user, password)
    message = str(exc.value)
    assert "other" not in message and ":p@" not in message
    assert exc.value.__cause__ is None


def test_load_target_catalog_integration(tmp_path):
    """
    Verifies that load_target_catalog actually creates a valid PyIceberg Catalog instance
    connected to a real (SQLite) database.
    """
    # given
    db_path = tmp_path / "test_catalog.db"
    warehouse_path = tmp_path / "warehouse"
    warehouse_path.mkdir()

    catalog_name = "integration_test_catalog"
    props = {
        "type": "sql",  # Using 'sql' for PyIceberg < 0.7.0 compat or 'jdbc' for newer
        "uri": f"sqlite:///{db_path}",
        "warehouse": str(warehouse_path),
    }

    # when
    catalog = load_target_catalog(catalog_name, props)

    # then
    assert isinstance(catalog, Catalog)
    assert catalog.name == catalog_name

    # Verify functionality
    assert catalog.list_namespaces() == []
    catalog.create_namespace("test_ns")
    assert ("test_ns",) in catalog.list_namespaces()

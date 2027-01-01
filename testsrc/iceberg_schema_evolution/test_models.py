import pytest

from iceberg_schema_evolution.models import (
    REFUSED_TABLE_PROPERTIES,
    IcebergMetadata,
    IcebergSupportedObjectType,
    SnapshotSummary,
    hidden_properties_problem,
    hidden_property_count,
    is_hidden_property,
    is_sensitive_key,
    shown_properties,
)

TABLE, NAMESPACE = IcebergSupportedObjectType.TABLE, IcebergSupportedObjectType.NAMESPACE


@pytest.mark.parametrize(
    "key",
    [
        "demo.password",
        "s3.secret-access-key",
        "service_token",
        "API-Key",
        "passwd",
        "db..CREDENTIAL",
        "x-credentials",
        "apikey",
        "ssl_private.key",
        "access.key",
    ],
)
def test_a_key_with_a_secret_word_is_sensitive(key):
    assert is_sensitive_key(key) and is_hidden_property(key)


@pytest.mark.parametrize(
    "key", ["tokenizer.version", "secretary", "partition-key", "key.api", "api.version.key", "accesskey", "", "..."]
)
def test_other_keys_are_not_sensitive(key):
    assert not is_sensitive_key(key) and not is_hidden_property(key)


@pytest.mark.parametrize("key", [*REFUSED_TABLE_PROPERTIES, "S3.Proxy-URI"])
def test_the_refused_properties_are_hidden_but_not_sensitive_by_name(key):
    assert is_hidden_property(key) and not is_sensitive_key(key)


def test_hidden_properties_are_counted_and_left_out():
    properties = {"team": "data", "demo.password": "x", "s3.proxy-uri": "y"}
    assert shown_properties(properties) == {"team": "data"}
    assert hidden_property_count(properties) == 2


def test_the_advice_fits_the_object():
    table = hidden_properties_problem(TABLE, ["team", "s3.endpoint", "db.password"])
    namespace = hidden_properties_problem(NAMESPACE, ["team", "s3.endpoint", "db.password"])

    for problem in (table, namespace):
        assert "properties ['db.password'] are not allowed" in problem and "Keep secrets in a secret store" in problem
        assert "properties ['s3.endpoint'] are not allowed" in problem and "team" not in problem
    assert "--s3-endpoint" in table and "--s3-endpoint" not in namespace
    assert "PyIceberg does not read them from a database" in namespace and "does not read" not in table
    assert hidden_properties_problem(TABLE, ["team"]) is None


def test_a_snapshot_is_not_part_of_the_comparison():
    one, other = (IcebergMetadata(TABLE, None, {}, snapshot=SnapshotSummary(rows=n)) for n in (1, 2))
    assert one == other

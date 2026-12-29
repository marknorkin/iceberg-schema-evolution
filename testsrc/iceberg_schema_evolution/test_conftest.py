"""Tests of the shared fixtures in conftest.py."""

import pytest
from pyspark.sql import SparkSession


def _assert_active(session):
    """The JVM and PySpark each keep a reference. The JVM comes first, because PySpark calls can change it."""
    jvm_class = getattr(session._jvm, session._jsparkSession.getClass().getName())
    assert jvm_class.getActiveSession().get().equals(session._jsparkSession)
    assert SparkSession.active() is session
    assert SparkSession.getActiveSession() is session


@pytest.fixture
def shared_session_works_after_the_test(spark_session):
    """Request it before isolated_spark_session: pytest then runs this check after the teardown of that fixture."""
    yield
    _assert_active(spark_session)
    assert spark_session.sql("SELECT 1").collect()[0][0] == 1


def test_isolated_session_is_active_only_during_its_test(
    shared_session_works_after_the_test,
    isolated_spark_session,
    source_ice_catalog,
    isolated_source_catalog,
    unique_db_name,
):
    _assert_active(isolated_spark_session)
    SparkSession.active().sql(f"CREATE DATABASE {unique_db_name}")

    assert (unique_db_name,) in isolated_source_catalog.list_namespaces()
    assert (unique_db_name,) not in source_ice_catalog.list_namespaces()

    # PySpark makes the session of this call the active one. The teardown must undo that too.
    isolated_spark_session.createDataFrame([(1,)], ["id"])

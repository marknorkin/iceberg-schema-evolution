from pathlib import Path

import pytest

from iceberg_schema_evolution.catalogs.local.file_loader.file_loader_models import LoadedDDLs
from iceberg_schema_evolution.catalogs.local.file_loader.sql_schema_files.sql_schemas_file_loader import (
    load_schemas_from_directory,
)


def test_load_schemas_from_directory_success(tmp_path: Path):
    """
    Scenario:
    - 2 Databases: 'marketing_db' and 'finance_db'
    - 'marketing_db' has 2 tables: 'campaigns', 'clicks'
    - 'finance_db' has 1 table: 'revenue'
    """

    # --- 1. Setup Directory Structure ---
    schemas_dir = tmp_path / "schemas"
    schemas_dir.mkdir()

    # --- 2. Create Database DDLs ---
    marketing_db_sql = "CREATE DATABASE marketing_db COMMENT 'Marketing Data';"
    finance_db_sql = "CREATE DATABASE finance_db;"

    (schemas_dir / "01_marketing_db.sql").write_text(marketing_db_sql)
    (schemas_dir / "02_finance_db.sql").write_text(finance_db_sql)

    # --- 3. Create Table DDLs ---
    # Marketing Tables
    campaigns_sql = """
                    CREATE TABLE marketing_db.campaigns
                    (
                        id   INT,
                        name STRING
                    ) USING iceberg; \
                    """
    clicks_sql = """
                 CREATE TABLE marketing_db.clicks
                 (
                     user_id INT,
                     ts      TIMESTAMP
                 ); \
                 """
    (schemas_dir / "marketing_campaigns.sql").write_text(campaigns_sql)
    (schemas_dir / "marketing_clicks.sql").write_text(clicks_sql)

    # Finance Table
    revenue_sql = "CREATE TABLE finance_db.revenue (amount DECIMAL(10,2));"
    (schemas_dir / "finance_revenue.sql").write_text(revenue_sql)

    # --- 4. Run the Function ---
    result: LoadedDDLs = load_schemas_from_directory(str(schemas_dir))

    # --- 5. Assertions ---

    # Verify Databases are loaded
    assert len(result.databases) == 2
    assert "marketing_db" in result.databases
    assert "finance_db" in result.databases

    # Verify Marketing Database content
    marketing = result.databases["marketing_db"]
    assert marketing.identifier.db == "marketing_db"
    assert marketing.file_info.file_content == marketing_db_sql
    assert len(marketing.tables) == 2

    # Check table names in marketing (using set for order-independent comparison)
    marketing_table_names = {t.identifier.table for t in marketing.tables}
    assert marketing_table_names == {"campaigns", "clicks"}

    # Verify Finance Database content
    finance = result.databases["finance_db"]
    assert len(finance.tables) == 1
    assert finance.tables[0].identifier.table == "revenue"
    assert finance.tables[0].file_info.file_content == revenue_sql


def test_load_schemas_raises_error_for_orphan_table(tmp_path: Path):
    """
    Scenario: A table DDL is provided for a database that has not been defined.
    Expected: A ValueError identifying the missing database.
    """
    # given
    schemas_dir = tmp_path / "bad_schemas"
    schemas_dir.mkdir()
    orphan_table_sql = "CREATE TABLE unknown_db.ghost_table (id INT);"
    (schemas_dir / "ghost_table.sql").write_text(orphan_table_sql)

    # when
    with pytest.raises(ValueError) as excinfo:
        load_schemas_from_directory(str(schemas_dir))

    # then
    error_msg = str(excinfo.value)
    assert "references unknown database" in error_msg
    assert "'unknown_db'" in error_msg


def test_load_schemas_records_declared_table_properties(tmp_path: Path):
    # given
    (tmp_path / "db.sql").write_text("CREATE DATABASE sales;")
    (tmp_path / "orders.sql").write_text(
        "CREATE TABLE sales.orders (id INT) USING iceberg TBLPROPERTIES ('format-version'='1', 'team'='x')"
    )

    # when
    result = load_schemas_from_directory(str(tmp_path))

    # then
    assert result.databases["sales"].tables[0].declared_properties == {"format-version": "1", "team": "x"}


SAMPLE_SQL_SCHEMAS = Path(__file__).parents[6] / "src" / "resources" / "schemas_sql"


def test_load_schemas_from_directory_sample_schemas():
    # the samples shipped in src/resources pass the DDL allow-list
    result = load_schemas_from_directory(str(SAMPLE_SQL_SCHEMAS))

    assert {db: sorted(t.identifier.table for t in loaded.tables) for db, loaded in result.databases.items()} == {
        "bronze_db": ["raw_events", "raw_orders"],
        "silver_db": ["orders", "user_events"],
        "gold_db": ["customer_revenue", "daily_active_users"],
    }

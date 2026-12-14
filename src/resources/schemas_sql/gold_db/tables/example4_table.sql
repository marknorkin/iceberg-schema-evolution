CREATE TABLE gold_db.customer_revenue
(
    customer_id     BIGINT NOT NULL,
    revenue_eur     DECIMAL(18, 2),
    orders_by_month MAP<STRING, BIGINT> COMMENT 'yyyy-MM to order count'
) USING iceberg
PARTITIONED BY (bucket(8, customer_id))
TBLPROPERTIES ('write.format.default' = 'parquet');

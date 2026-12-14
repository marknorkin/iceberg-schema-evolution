CREATE TABLE bronze_db.raw_orders
(
    order_id    BIGINT NOT NULL,
    customer_id BIGINT,
    amount      DECIMAL(12, 2),
    currency    STRING,
    ordered_at  TIMESTAMP
) USING iceberg
PARTITIONED BY (months(ordered_at));

CREATE TABLE silver_db.orders
(
    order_id    BIGINT NOT NULL,
    customer_id BIGINT NOT NULL,
    amount_eur  DECIMAL(12, 2),
    tags        ARRAY<STRING>,
    ordered_at  TIMESTAMP
) USING iceberg
PARTITIONED BY (months(ordered_at))
COMMENT 'Orders with amounts converted to EUR';

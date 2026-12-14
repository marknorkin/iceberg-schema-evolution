CREATE TABLE gold_db.daily_active_users
(
    activity_date DATE   NOT NULL,
    category      STRING NOT NULL,
    active_users  BIGINT
) USING iceberg
PARTITIONED BY (activity_date);

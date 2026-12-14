CREATE TABLE silver_db.user_events
(
    event_id   STRING NOT NULL,
    event_time TIMESTAMP NOT NULL,
    user_id    BIGINT NOT NULL,
    category   STRING,
    device     STRUCT<os: STRING, version: STRING>
) USING iceberg
PARTITIONED BY (days(event_time), bucket(16, user_id))
TBLPROPERTIES ('history.expire.max-snapshot-age-ms' = '432000000');

CREATE TABLE bronze_db.raw_events
(
    event_id   STRING    NOT NULL COMMENT 'UUID of the event',
    event_time TIMESTAMP NOT NULL,
    user_id    BIGINT,
    payload    STRING COMMENT 'The source\'s JSON body, unparsed'
) USING iceberg
PARTITIONED BY (days(event_time))
COMMENT 'Clickstream events as received'
TBLPROPERTIES ('write.format.default' = 'parquet');

-- One wal2json slot for each application, in a file of its own: a slot cannot be created in a transaction that wrote.
SELECT pg_create_logical_replication_slot('${PG_SLOT}', 'wal2json');
SELECT pg_create_logical_replication_slot('${PG_SLOT}_child', 'wal2json');

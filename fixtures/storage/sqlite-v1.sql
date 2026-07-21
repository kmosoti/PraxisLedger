-- Reviewable PraxisLedger storage fixture at migration version 1.
PRAGMA foreign_keys = ON;

CREATE TABLE schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    applied_at TEXT NOT NULL
) STRICT;

CREATE TABLE artifacts (
    digest TEXT PRIMARY KEY
        CHECK (
            length(digest) = 71
            AND substr(digest, 1, 7) = 'sha256:'
            AND substr(digest, 8) NOT GLOB '*[^0-9a-f]*'
        ),
    media_type TEXT NOT NULL,
    original_byte_size INTEGER NOT NULL CHECK (original_byte_size >= 0),
    stored_byte_size INTEGER NOT NULL CHECK (stored_byte_size >= 0),
    storage_encoding TEXT NOT NULL CHECK (storage_encoding IN ('identity', 'zstd')),
    created_at TEXT NOT NULL,
    provenance_json TEXT NOT NULL CHECK (json_valid(provenance_json)),
    metadata_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata_json))
) STRICT;

CREATE TABLE evidence_events (
    event_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    source_json TEXT NOT NULL CHECK (json_valid(source_json)),
    metadata_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata_json))
) STRICT;

CREATE TABLE observations (
    event_id TEXT NOT NULL REFERENCES evidence_events(event_id) ON DELETE RESTRICT,
    observation_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    body TEXT NOT NULL CHECK (length(body) > 0),
    attributes_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(attributes_json)),
    PRIMARY KEY (event_id, observation_id)
) STRICT, WITHOUT ROWID;

CREATE TABLE entities (
    entity_id TEXT PRIMARY KEY,
    entity_type TEXT NOT NULL,
    name TEXT NOT NULL CHECK (length(name) > 0),
    first_observed_at TEXT NOT NULL,
    attributes_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(attributes_json))
) STRICT;

CREATE TABLE event_artifacts (
    event_id TEXT NOT NULL REFERENCES evidence_events(event_id) ON DELETE RESTRICT,
    digest TEXT NOT NULL REFERENCES artifacts(digest) ON DELETE RESTRICT,
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    PRIMARY KEY (event_id, digest),
    UNIQUE (event_id, ordinal)
) STRICT, WITHOUT ROWID;

CREATE TABLE observation_entities (
    event_id TEXT NOT NULL,
    observation_id TEXT NOT NULL,
    entity_id TEXT NOT NULL REFERENCES entities(entity_id) ON DELETE RESTRICT,
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    PRIMARY KEY (event_id, observation_id, entity_id),
    UNIQUE (event_id, observation_id, ordinal),
    FOREIGN KEY (event_id, observation_id)
        REFERENCES observations(event_id, observation_id) ON DELETE RESTRICT
) STRICT, WITHOUT ROWID;

CREATE TABLE entity_aliases (
    entity_id TEXT NOT NULL REFERENCES entities(entity_id) ON DELETE CASCADE,
    alias TEXT NOT NULL CHECK (length(alias) > 0),
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    PRIMARY KEY (entity_id, alias),
    UNIQUE (entity_id, ordinal)
) STRICT, WITHOUT ROWID;

INSERT INTO schema_migrations(version, name, applied_at)
VALUES (1, 'canonical_evidence', '2026-07-20T12:00:00Z');

INSERT INTO artifacts(
    digest, media_type, original_byte_size, stored_byte_size, storage_encoding,
    created_at, provenance_json, metadata_json
) VALUES (
    'sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
    'text/plain', 8, 8, 'identity', '2026-07-20T12:00:00Z',
    '{"source_type":"document","ingested_at":"2026-07-20T12:00:00Z"}', '{}'
);

INSERT INTO evidence_events(
    event_id, event_type, observed_at, recorded_at, source_json, metadata_json
) VALUES (
    'evt_migration_fixture', 'document.reviewed', '2026-07-20T12:00:00Z',
    '2026-07-20T12:00:01Z', '{"system":"fixture"}', '{}'
);

INSERT INTO entities(entity_id, entity_type, name, first_observed_at, attributes_json)
VALUES ('ent_migration_fixture', 'fixture.entity', 'Migration fixture',
        '2026-07-20T12:00:00Z', '{}');

INSERT INTO event_artifacts(event_id, digest, ordinal)
VALUES ('evt_migration_fixture',
        'sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 0);

INSERT INTO observations(event_id, observation_id, kind, body, attributes_json)
VALUES ('evt_migration_fixture', 'obs_migration_fixture', 'fixture.observation',
        'Preserve this observation during upgrade.', '{}');

INSERT INTO observation_entities(event_id, observation_id, entity_id, ordinal)
VALUES ('evt_migration_fixture', 'obs_migration_fixture', 'ent_migration_fixture', 0);

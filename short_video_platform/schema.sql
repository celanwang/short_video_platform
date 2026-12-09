CREATE TABLE IF NOT EXISTS videos (
    id text PRIMARY KEY,
    title text NOT NULL,
    media_key text NOT NULL,
    duration_ms integer NOT NULL CHECK (duration_ms > 0),
    segments jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(segments) = 'array')
);

CREATE TABLE IF NOT EXISTS result_lists (
    id text PRIMARY KEY,
    session_id text NOT NULL,
    scene text NOT NULL CHECK (scene IN ('search', 'feed')),
    query text,
    source_entry_id text,
    source_request_id text REFERENCES result_lists (id),
    idempotency_key text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    items jsonb NOT NULL CHECK (jsonb_typeof(items) = 'array'),
    decision jsonb NOT NULL,
    UNIQUE (session_id, scene, idempotency_key)
);

CREATE TABLE IF NOT EXISTS player_events (
    id text PRIMARY KEY,
    request_id text NOT NULL REFERENCES result_lists (id),
    position integer NOT NULL CHECK (position >= 1),
    type text NOT NULL CHECK (type IN ('impression', 'watch', 'seek', 'ended', 'ad_click')),
    from_ms integer,
    to_ms integer,
    occurred_at timestamptz NOT NULL,
    received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    exposure_version text,
    CHECK ((type = 'impression') = (exposure_version IS NOT NULL)),
    CHECK (
        (type IN ('watch', 'seek') AND from_ms IS NOT NULL AND to_ms IS NOT NULL
            AND from_ms >= 0 AND to_ms >= 0 AND from_ms <> to_ms
            AND (type <> 'watch' OR from_ms < to_ms))
        OR (type NOT IN ('watch', 'seek') AND from_ms IS NULL AND to_ms IS NULL)
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS one_impression_per_entry
    ON player_events (request_id, position) WHERE type = 'impression';
CREATE INDEX IF NOT EXISTS player_events_request_type_idx
    ON player_events (request_id, type);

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

ALTER TABLE result_lists ADD COLUMN IF NOT EXISTS previous_feed_request_id text REFERENCES result_lists (id);
CREATE UNIQUE INDEX IF NOT EXISTS one_continuation_per_feed_page
    ON result_lists (previous_feed_request_id) WHERE previous_feed_request_id IS NOT NULL;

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

-- Existing catalog rows retain their content and receive a readable initial version.
ALTER TABLE videos ADD COLUMN IF NOT EXISTS description text NOT NULL DEFAULT '';
ALTER TABLE videos ADD COLUMN IF NOT EXISTS is_visible boolean NOT NULL DEFAULT true;
ALTER TABLE videos ADD COLUMN IF NOT EXISTS content_version bigint NOT NULL DEFAULT 1;
CREATE SEQUENCE IF NOT EXISTS video_content_version_seq START WITH 2;

CREATE OR REPLACE FUNCTION validate_video_content() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    segment jsonb;
    start_ms numeric;
    end_ms numeric;
    segment_key text;
    seen_keys text[] := '{}';
BEGIN
    IF TG_OP = 'UPDATE' AND
        (NEW.id, NEW.title, NEW.media_key, NEW.duration_ms, NEW.segments, NEW.description, NEW.is_visible)
            IS NOT DISTINCT FROM
        (OLD.id, OLD.title, OLD.media_key, OLD.duration_ms, OLD.segments, OLD.description, OLD.is_visible)
    THEN
        NEW.content_version := OLD.content_version;
        RETURN NEW;
    END IF;

    FOR segment IN SELECT value FROM jsonb_array_elements(NEW.segments) LOOP
        IF jsonb_typeof(segment) <> 'object'
            OR jsonb_typeof(segment->'start_ms') IS DISTINCT FROM 'number'
            OR jsonb_typeof(segment->'end_ms') IS DISTINCT FROM 'number'
            OR (segment ? 'text' AND jsonb_typeof(segment->'text') <> 'string')
            OR (segment ? 'action' AND jsonb_typeof(segment->'action') <> 'string')
            OR (nullif(btrim(segment->>'text'), '') IS NULL
                AND nullif(btrim(segment->>'action'), '') IS NULL)
            OR (segment ? 'id' AND (jsonb_typeof(segment->'id') <> 'string'
                OR segment->>'id' !~ '^[A-Za-z0-9_-]{1,80}$' OR segment->>'id' LIKE 'legacy-%'))
        THEN
            RAISE EXCEPTION 'invalid evidence record in video %', NEW.id USING ERRCODE = '23514';
        END IF;

        start_ms := (segment->>'start_ms')::numeric;
        end_ms := (segment->>'end_ms')::numeric;
        IF start_ms <> trunc(start_ms) OR end_ms <> trunc(end_ms)
            OR start_ms < 0 OR start_ms >= end_ms OR end_ms > NEW.duration_ms
        THEN
            RAISE EXCEPTION 'invalid segment interval in video %', NEW.id USING ERRCODE = '23514';
        END IF;

        segment_key := coalesce(segment->>'id',
            jsonb_build_array(trunc(start_ms), trunc(end_ms),
                              coalesce(segment->>'text', ''), coalesce(segment->>'action', ''))::text);
        IF segment_key = ANY(seen_keys) THEN
            RAISE EXCEPTION 'duplicate segment in video %', NEW.id USING ERRCODE = '23514';
        END IF;
        seen_keys := array_append(seen_keys, segment_key);
    END LOOP;
    NEW.content_version := nextval('video_content_version_seq'::regclass);
    RETURN NEW;
END;
$$;

CREATE OR REPLACE TRIGGER validate_video_content
    BEFORE INSERT OR UPDATE ON videos FOR EACH ROW EXECUTE FUNCTION validate_video_content();

CREATE TABLE IF NOT EXISTS search_indexes (
    namespace text PRIMARY KEY,
    generation text NOT NULL,
    fingerprint text NOT NULL
);

-- Failed attempts have their own replay IDs. Retries can reuse the saved search plan.
CREATE TABLE IF NOT EXISTS search_failures (
    id text PRIMARY KEY,
    query text NOT NULL,
    source_entry_id text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    decision jsonb NOT NULL
);

ALTER TABLE search_failures ADD COLUMN IF NOT EXISTS session_id text;
ALTER TABLE search_failures ADD COLUMN IF NOT EXISTS idempotency_key text;
CREATE INDEX IF NOT EXISTS search_failures_retry_idx
    ON search_failures (session_id, idempotency_key, created_at DESC)
    WHERE idempotency_key IS NOT NULL;

ALTER TABLE search_indexes ADD COLUMN IF NOT EXISTS embedding_version text;
ALTER TABLE search_indexes ADD COLUMN IF NOT EXISTS index_format text NOT NULL DEFAULT 'camp-search-v1';
ALTER TABLE search_indexes ADD COLUMN IF NOT EXISTS evidence_level text NOT NULL DEFAULT 'action';

CREATE TABLE IF NOT EXISTS ad_campaigns (
    campaign_id text PRIMARY KEY,
    creative_id text NOT NULL UNIQUE,
    video_id text NOT NULL REFERENCES videos (id),
    product_name text NOT NULL,
    creative_text text NOT NULL,
    product_aliases text[] NOT NULL,
    keywords text[] NOT NULL,
    landing_url text NOT NULL CHECK (landing_url LIKE '/%' AND landing_url NOT LIKE '//%'),
    price_cents integer CHECK (price_cents > 0),
    price_source text,
    CHECK ((price_cents IS NULL) = (price_source IS NULL)),
    enabled boolean NOT NULL DEFAULT true,
    scenes text[] NOT NULL CHECK (scenes <@ ARRAY['search', 'feed']),
    starts_at timestamptz,
    ends_at timestamptz,
    CHECK (starts_at < ends_at),
    bid_cents integer NOT NULL CHECK (bid_cents > 0),
    budget_cents integer NOT NULL CHECK (budget_cents >= 0),
    frequency_cap integer NOT NULL CHECK (frequency_cap > 0),
    frequency_window_seconds integer NOT NULL CHECK (frequency_window_seconds > 0)
);

-- Product identity and quoted material are curated separately from paid campaign settings.
CREATE TABLE IF NOT EXISTS ad_products (
    product_id text PRIMARY KEY CHECK (product_id ~ '^[a-z0-9][a-z0-9-]{0,63}$'),
    name text NOT NULL UNIQUE CHECK (btrim(name) <> ''),
    aliases text[] NOT NULL DEFAULT '{}',
    landing_copy text NOT NULL,
    landing_quote text
);

CREATE TABLE IF NOT EXISTS ad_product_media (
    product_id text NOT NULL REFERENCES ad_products (product_id),
    video_id text NOT NULL REFERENCES videos (id),
    PRIMARY KEY (product_id, video_id)
);

ALTER TABLE ad_campaigns ADD COLUMN IF NOT EXISTS product_id text REFERENCES ad_products (product_id);
ALTER TABLE ad_campaigns ADD COLUMN IF NOT EXISTS advertiser_id text;

CREATE TABLE IF NOT EXISTS ad_ledger (
    request_id text NOT NULL REFERENCES result_lists (id),
    position integer NOT NULL CHECK (position >= 1),
    campaign_id text NOT NULL REFERENCES ad_campaigns (campaign_id),
    amount_cents integer NOT NULL CHECK (amount_cents > 0),
    state text NOT NULL DEFAULT 'reserved' CHECK (state IN ('reserved', 'settled', 'released')),
    reserved_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL CHECK (expires_at > reserved_at),
    exposure_event_id text UNIQUE REFERENCES player_events (id),
    exposed_at timestamptz,
    billing_event_id text UNIQUE REFERENCES player_events (id),
    closed_at timestamptz,
    PRIMARY KEY (request_id, position),
    CHECK ((exposure_event_id IS NULL) = (exposed_at IS NULL)),
    CHECK ((state = 'settled') = (billing_event_id IS NOT NULL)),
    CHECK (state <> 'settled' OR exposure_event_id IS NOT NULL),
    CHECK ((state = 'reserved') = (closed_at IS NULL))
);

CREATE INDEX IF NOT EXISTS ad_ledger_campaign_idx ON ad_ledger (campaign_id);
CREATE INDEX IF NOT EXISTS ad_ledger_expiry_idx ON ad_ledger (expires_at) WHERE state = 'reserved';

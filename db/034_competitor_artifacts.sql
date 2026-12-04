-- Evidence belongs to the same transaction and lifetime as its observation.
-- A shared database also makes local-browser evidence available to the API host.
CREATE TABLE IF NOT EXISTS competitor_artifacts (
    run_id uuid NOT NULL REFERENCES competitor_runs(id) ON DELETE CASCADE,
    page integer NOT NULL CHECK (page BETWEEN 1 AND 17),
    kind text NOT NULL CHECK (kind IN ('screenshot','html')),
    mime_type text NOT NULL,
    sha256 text NOT NULL CHECK (sha256 ~ '^[a-f0-9]{64}$'),
    size_bytes integer NOT NULL CHECK (size_bytes > 0),
    content bytea NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id,page,kind),
    CHECK (size_bytes = octet_length(content)),
    CHECK (sha256 = encode(digest(content, 'sha256'), 'hex')),
    CHECK ((kind='screenshot' AND mime_type='image/jpeg' AND size_bytes<=5242880)
        OR (kind='html' AND mime_type='application/gzip' AND size_bytes<=2097152))
);

CREATE OR REPLACE FUNCTION competitor_artifact_immutable() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'Observation evidence cannot be overwritten; create a new observation';
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS competitor_artifact_no_update ON competitor_artifacts;
CREATE TRIGGER competitor_artifact_no_update BEFORE UPDATE ON competitor_artifacts
    FOR EACH ROW EXECUTE FUNCTION competitor_artifact_immutable();

INSERT INTO schema_migrations(version) VALUES ('034_competitor_artifacts.sql') ON CONFLICT DO NOTHING;

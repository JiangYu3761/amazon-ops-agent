-- Keep existing target IDs (and thus subscriptions, evidence, reviews and tasks).
ALTER TABLE competitor_targets ADD COLUMN max_pages integer;
UPDATE competitor_targets SET max_pages=CASE WHEN kind='asin' THEN 1 ELSE 3 END;
ALTER TABLE competitor_targets
  ALTER COLUMN max_pages SET NOT NULL,
  ADD CONSTRAINT competitor_depth_range CHECK (
    (kind='asin' AND max_pages=1) OR (kind='keyword' AND max_pages BETWEEN 1 AND 17)
  ),
  DROP CONSTRAINT competitor_targets_marketplace_kind_value_postal_code_key,
  ADD CONSTRAINT competitor_target_scope UNIQUE(marketplace,kind,value,postal_code,max_pages);

-- A target's coverage is part of its identity; a new depth starts a new history.
CREATE FUNCTION competitor_target_depth() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP='INSERT' AND NEW.max_pages IS NULL THEN
    NEW.max_pages := CASE WHEN NEW.kind='asin' THEN 1 ELSE 3 END;
  ELSIF TG_OP='UPDATE' AND NEW.max_pages IS DISTINCT FROM OLD.max_pages THEN
    RAISE EXCEPTION 'Create a new competitor target to change search depth';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER competitor_depth_config BEFORE INSERT OR UPDATE OF max_pages
  ON competitor_targets FOR EACH ROW EXECUTE FUNCTION competitor_target_depth();

INSERT INTO schema_migrations(version) VALUES('011_competitor_search_depth.sql') ON CONFLICT DO NOTHING;

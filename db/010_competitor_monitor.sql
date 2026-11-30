-- Sampling identity is independent of the product using a sample.
CREATE TABLE IF NOT EXISTS competitor_targets (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  marketplace text NOT NULL,
  kind text NOT NULL CHECK (kind IN ('keyword','asin')),
  value text NOT NULL,
  postal_code text NOT NULL,
  next_due_at timestamptz NOT NULL DEFAULT now(),
  retry_at timestamptz,
  attempt integer NOT NULL DEFAULT 0,
  last_success_at timestamptz,
  lease_token uuid,
  lease_expires_at timestamptz,
  UNIQUE(marketplace,kind,value,postal_code)
);
CREATE INDEX IF NOT EXISTS competitor_due_idx ON competitor_targets(next_due_at);

CREATE TABLE IF NOT EXISTS competitor_subscriptions (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  product_id uuid NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  target_id uuid NOT NULL REFERENCES competitor_targets(id) ON DELETE CASCADE,
  label text NOT NULL DEFAULT 'watch' CHECK (label IN ('watch','own','competitor')),
  enabled boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE(product_id,target_id)
);
CREATE INDEX IF NOT EXISTS competitor_active_target_idx
  ON competitor_subscriptions(target_id) WHERE enabled;

CREATE TABLE IF NOT EXISTS competitor_runs (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  target_id uuid NOT NULL REFERENCES competitor_targets(id) ON DELETE CASCADE,
  scheduled_at timestamptz NOT NULL,
  attempt integer NOT NULL DEFAULT 1,
  observed_at timestamptz NOT NULL DEFAULT now(),
  status text NOT NULL CHECK (status IN ('success','failed')),
  error text,
  data jsonb,
  evidence jsonb,
  UNIQUE(target_id,scheduled_at,attempt)
);
CREATE INDEX IF NOT EXISTS competitor_run_time_idx ON competitor_runs(target_id,observed_at DESC);

-- A product may see only the runs published to its subscription while active.
CREATE TABLE IF NOT EXISTS competitor_subscription_runs (
  subscription_id uuid NOT NULL REFERENCES competitor_subscriptions(id) ON DELETE CASCADE,
  run_id uuid NOT NULL REFERENCES competitor_runs(id) ON DELETE CASCADE,
  PRIMARY KEY(subscription_id,run_id)
);
CREATE TABLE IF NOT EXISTS competitor_changes (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  subscription_id uuid NOT NULL REFERENCES competitor_subscriptions(id) ON DELETE CASCADE,
  run_id uuid NOT NULL,
  previous_run_id uuid NOT NULL,
  field text NOT NULL,
  before_value jsonb,
  after_value jsonb,
  created_at timestamptz NOT NULL DEFAULT now(),
  status text NOT NULL DEFAULT 'open' CHECK (status IN ('open','following','closed')),
  owner_id uuid REFERENCES app_users(id),
  notes text NOT NULL DEFAULT '',
  review_at date,
  task_id uuid REFERENCES tasks(id) ON DELETE SET NULL,
  FOREIGN KEY (subscription_id,run_id)
    REFERENCES competitor_subscription_runs(subscription_id,run_id) ON DELETE CASCADE,
  FOREIGN KEY (subscription_id,previous_run_id)
    REFERENCES competitor_subscription_runs(subscription_id,run_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS competitor_change_time_idx ON competitor_changes(subscription_id,created_at DESC);
CREATE TABLE IF NOT EXISTS competitor_worker_heartbeat (
  worker_id text PRIMARY KEY,
  updated_at timestamptz NOT NULL DEFAULT now()
);

-- Preserve legacy configurations and ranks without enrolling sample/old queries in live collection.
INSERT INTO schema_migrations(version) VALUES('010_competitor_monitor.sql') ON CONFLICT DO NOTHING;

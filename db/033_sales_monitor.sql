ALTER TABLE sales_daily ADD COLUMN IF NOT EXISTS day_complete boolean NOT NULL DEFAULT false;
ALTER TABLE sales_daily ADD COLUMN IF NOT EXISTS sessions integer CHECK (sessions >= 0);
ALTER TABLE sales_daily ADD COLUMN IF NOT EXISTS buy_box_percentage numeric(7,4) CHECK (buy_box_percentage BETWEEN 0 AND 100);

CREATE TABLE IF NOT EXISTS sales_monitor_schedule (
    product_id uuid PRIMARY KEY REFERENCES products(id) ON DELETE CASCADE,
    checked_through date, dirty_from date, dirty_through date,
    next_run_at timestamptz NOT NULL DEFAULT now(), last_checked_at timestamptz, last_error text,
    threshold_pct integer NOT NULL DEFAULT 30 CHECK (threshold_pct BETWEEN 1 AND 300),
    min_units integer NOT NULL DEFAULT 3 CHECK (min_units BETWEEN 1 AND 10000),
    policy_version integer NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS sales_monitor_due ON sales_monitor_schedule(next_run_at);
CREATE TABLE IF NOT EXISTS sales_monitor_days (
    product_id uuid NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    sku text NOT NULL, business_day date NOT NULL, assessment jsonb NOT NULL,
    revision integer NOT NULL DEFAULT 1, checked_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(product_id,business_day,sku)
);
CREATE TABLE IF NOT EXISTS sales_monitor_reviews (
    product_id uuid NOT NULL, business_day date NOT NULL, sku text NOT NULL,
    version integer NOT NULL, assessment_revision integer NOT NULL, assessment jsonb NOT NULL,
    status text NOT NULL CHECK (status IN ('investigating','observing','closed')),
    module text, action text NOT NULL, verify_on date, outcome text,
    actor_id uuid NOT NULL REFERENCES app_users(id), created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(product_id,business_day,sku,version),
    FOREIGN KEY(product_id,business_day,sku) REFERENCES sales_monitor_days(product_id,business_day,sku) ON DELETE CASCADE
);
INSERT INTO schema_migrations(version) VALUES ('033_sales_monitor.sql') ON CONFLICT DO NOTHING;

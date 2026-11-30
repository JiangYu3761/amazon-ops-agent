CREATE TABLE IF NOT EXISTS operating_batch_plans (
    product_id uuid NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    sku text NOT NULL,
    inputs jsonb NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    updated_by uuid NOT NULL REFERENCES app_users(id),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (product_id, sku)
);

INSERT INTO schema_migrations(version) VALUES ('032_batch_planning.sql') ON CONFLICT DO NOTHING;

-- =====================================================================
-- 06_structures.sql
-- Alternative data structures for the data-structure experiment:
--   ml.order_documents     one JSONB document per order (document model)
--   ml.order_features_mat  materialized (precomputed) copy of ml.order_features
--   ml.benchmark_results   timing results written by src/benchmark_structures.py
-- Run with:
--   docker exec olist-db psql -U olist_user -d olist -f /sql/06_structures.sql
-- =====================================================================

\set ON_ERROR_STOP on

-- ---------------------------------------------------------------------
-- 1. Document model: one JSONB document per order
--    Customer, items, payments and reviews are embedded in the order.
--    Reviews are stored newest first, so the label is reviews[0].score.
-- ---------------------------------------------------------------------

DROP TABLE IF EXISTS ml.order_documents;

CREATE TABLE ml.order_documents AS
SELECT
    o.order_id,
    jsonb_build_object(
        'order_id',              o.order_id,
        'status',                o.order_status,
        'purchased_at',          o.purchased_at,
        'delivered_customer_at', o.delivered_customer_at,
        'estimated_delivery_at', o.estimated_delivery_at,
        'customer', jsonb_build_object(
            'customer_id', c.customer_id,
            'unique_id',   c.customer_unique_id,
            'city',        c.city,
            'state',       c.state
        ),
        'items', COALESCE((
            SELECT jsonb_agg(jsonb_build_object(
                       'item_id',    i.order_item_id,
                       'product_id', i.product_id,
                       'seller_id',  i.seller_id,
                       'price',      i.price,
                       'freight',    i.freight_value
                   ) ORDER BY i.order_item_id)
            FROM core.order_items i
            WHERE i.order_id = o.order_id
        ), '[]'::jsonb),
        'payments', COALESCE((
            SELECT jsonb_agg(jsonb_build_object(
                       'sequential',   p.payment_sequential,
                       'type',         p.payment_type,
                       'installments', p.payment_installments,
                       'value',        p.payment_value
                   ) ORDER BY p.payment_sequential)
            FROM core.order_payments p
            WHERE p.order_id = o.order_id
        ), '[]'::jsonb),
        'reviews', COALESCE((
            SELECT jsonb_agg(jsonb_build_object(
                       'review_id',   r.review_id,
                       'score',       r.review_score,
                       'created_at',  r.created_at,
                       'answered_at', r.answered_at
                   ) ORDER BY r.answered_at DESC NULLS LAST, r.created_at DESC NULLS LAST)
            FROM core.order_reviews r
            WHERE r.order_id = o.order_id
        ), '[]'::jsonb)
    ) AS doc
FROM core.orders o
JOIN core.customers c ON c.customer_id = o.customer_id;

ALTER TABLE ml.order_documents ADD PRIMARY KEY (order_id);

COMMENT ON TABLE ml.order_documents IS
    'Document model: one JSONB document per order with embedded customer, items, payments and reviews.';

-- ---------------------------------------------------------------------
-- 2. Precomputed features: materialized copy of the feature view
-- ---------------------------------------------------------------------

DROP MATERIALIZED VIEW IF EXISTS ml.order_features_mat;

CREATE MATERIALIZED VIEW ml.order_features_mat AS
SELECT * FROM ml.order_features;

CREATE UNIQUE INDEX uq_order_features_mat_order ON ml.order_features_mat (order_id);

COMMENT ON MATERIALIZED VIEW ml.order_features_mat IS
    'Precomputed copy of ml.order_features; must be refreshed when core data changes.';

-- ---------------------------------------------------------------------
-- 3. Table for the benchmark results
-- ---------------------------------------------------------------------

DROP TABLE IF EXISTS ml.benchmark_results;

CREATE TABLE ml.benchmark_results (
    benchmark_id      SERIAL PRIMARY KEY,
    run_at            TIMESTAMP NOT NULL DEFAULT now(),
    comparison        TEXT      NOT NULL,
    structure         TEXT      NOT NULL,
    rows_returned     INTEGER   NOT NULL,
    median_total_ms   NUMERIC(10,1) NOT NULL,
    median_server_ms  NUMERIC(10,1) NOT NULL,
    notes             TEXT
);

ANALYZE ml.order_documents;
ANALYZE ml.order_features_mat;

-- ---------------------------------------------------------------------
-- 4. Verification
-- ---------------------------------------------------------------------

SELECT COUNT(*) AS documents FROM ml.order_documents;

-- Storage: order-related normalized tables vs JSONB documents vs precomputed features
SELECT 'core: orders + customers + items + payments + reviews' AS structure,
       pg_size_pretty(SUM(pg_total_relation_size(c.oid))) AS total_size
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'core'
  AND c.relname IN ('orders', 'customers', 'order_items', 'order_payments', 'order_reviews')
UNION ALL
SELECT 'ml.order_documents (JSONB)',
       pg_size_pretty(pg_total_relation_size('ml.order_documents'))
UNION ALL
SELECT 'ml.order_features_mat (precomputed)',
       pg_size_pretty(pg_total_relation_size('ml.order_features_mat'));

-- One example document with several items
SELECT jsonb_pretty(doc) AS example_document
FROM ml.order_documents
WHERE jsonb_array_length(doc -> 'items') > 1
  AND jsonb_array_length(doc -> 'reviews') > 0
LIMIT 1;
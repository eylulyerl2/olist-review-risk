"""REST API that serves the model results stored in PostgreSQL to the dashboard.

Run from the project root:
    python -m uvicorn api:app --app-dir src --reload
Then open http://127.0.0.1:8000 (dashboard) or http://127.0.0.1:8000/docs (API docs).
"""

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from sqlalchemy import text

from db import PROJECT_ROOT, get_engine

app = FastAPI(
    title="Olist Review Risk API",
    description="Serves negative-review risk predictions stored in PostgreSQL.",
    version="1.0.0",
)
engine = get_engine()
DASHBOARD_FILE = PROJECT_ROOT / "static" / "index.html"


def fetch_all(sql: str, params: dict | None = None) -> list[dict]:
    with engine.connect() as conn:
        rows = conn.execute(text(sql), params or {}).mappings().all()
    return [dict(row) for row in rows]


def fetch_one(sql: str, params: dict | None = None) -> dict | None:
    rows = fetch_all(sql, params)
    return rows[0] if rows else None


@app.get("/", include_in_schema=False)
def dashboard() -> FileResponse:
    return FileResponse(DASHBOARD_FILE)


@app.get("/api/health")
def health() -> dict:
    """Checks that the API can reach the database."""
    version = fetch_one("SELECT version() AS version")
    return {"status": "ok", "database": version["version"].split(",")[0]}


@app.get("/api/summary")
def summary() -> dict:
    """Test metrics of the selected model and counts from ml.predictions."""
    model = fetch_one("""
        SELECT r.run_id,
               r.model_name,
               r.threshold::float        AS threshold,
               r.trained_at,
               m.n_rows,
               m.accuracy::float         AS accuracy,
               m.precision_score::float  AS precision_score,
               m.recall_score::float     AS recall_score,
               m.f1_score::float         AS f1_score,
               m.roc_auc::float          AS roc_auc,
               m.tn, m.fp, m.fn, m.tp
        FROM ml.model_runs r
        JOIN ml.model_metrics m ON m.run_id = r.run_id AND m.split = 'test'
        WHERE r.is_selected
    """)
    if model is None:
        raise HTTPException(status_code=404, detail="No selected model. Run src/train.py first.")

    counts = fetch_one("""
        WITH reviewed AS (
            SELECT DISTINCT order_id FROM core.order_reviews
        )
        SELECT COUNT(*)                                                             AS scored_orders,
               COUNT(*) FILTER (WHERE p.predicted_negative)                         AS flagged_orders,
               COUNT(*) FILTER (WHERE rv.order_id IS NULL)                          AS unreviewed_orders,
               COUNT(*) FILTER (WHERE p.predicted_negative AND rv.order_id IS NULL) AS unreviewed_flagged
        FROM ml.predictions p
        LEFT JOIN reviewed rv ON rv.order_id = p.order_id
        WHERE p.run_id = :run_id
    """, {"run_id": model["run_id"]})

    return {**model, **counts}


@app.get("/api/models")
def models() -> list[dict]:
    """All models of the latest training session, with test and validation metrics."""
    return fetch_all("""
        SELECT r.run_id,
               r.model_name,
               r.is_selected,
               r.threshold::float        AS threshold,
               r.train_seconds::float    AS train_seconds,
               t.accuracy::float         AS accuracy,
               t.precision_score::float  AS precision_score,
               t.recall_score::float     AS recall_score,
               t.f1_score::float         AS f1_score,
               t.roc_auc::float          AS roc_auc,
               v.f1_score::float         AS val_f1
        FROM ml.model_runs r
        JOIN ml.model_metrics t ON t.run_id = r.run_id AND t.split = 'test'
        JOIN ml.model_metrics v ON v.run_id = r.run_id AND v.split = 'validation'
        WHERE r.trained_at = (SELECT trained_at FROM ml.model_runs WHERE is_selected)
        ORDER BY r.run_id
    """)


@app.get("/api/delay-impact")
def delay_impact() -> list[dict]:
    """Negative review rate of delivered orders, grouped by delivery delay."""
    return fetch_all("""
        WITH latest_review AS (
            SELECT DISTINCT ON (order_id) order_id, review_score
            FROM core.order_reviews
            ORDER BY order_id, answered_at DESC NULLS LAST, created_at DESC NULLS LAST
        ),
        delivered AS (
            SELECT EXTRACT(EPOCH FROM o.delivered_customer_at - o.estimated_delivery_at) / 86400.0
                       AS delay_days,
                   (lr.review_score <= 2)::int AS is_negative
            FROM core.orders o
            JOIN latest_review lr ON lr.order_id = o.order_id
            WHERE o.order_status = 'delivered'
              AND o.delivered_customer_at IS NOT NULL
              AND o.estimated_delivery_at IS NOT NULL
        ),
        bucketed AS (
            SELECT CASE
                       WHEN delay_days <= -7 THEN 1
                       WHEN delay_days <= 0  THEN 2
                       WHEN delay_days <= 3  THEN 3
                       WHEN delay_days <= 7  THEN 4
                       WHEN delay_days <= 14 THEN 5
                       ELSE 6
                   END AS bucket_order,
                   is_negative
            FROM delivered
        )
        SELECT bucket_order,
               (ARRAY['Early by 7+ days', 'Early by 0-7 days', 'Late by up to 3 days',
                      'Late by 3-7 days', 'Late by 7-14 days', 'Late by 14+ days'])[bucket_order]
                                         AS bucket,
               bucket_order >= 3         AS is_late,
               COUNT(*)                  AS orders,
               AVG(is_negative)::float   AS negative_rate
        FROM bucketed
        GROUP BY bucket_order
        ORDER BY bucket_order
    """)


@app.get("/api/high-risk")
def high_risk(
    limit: int = Query(20, ge=1, le=200, description="Number of orders to return"),
    unreviewed_only: bool = Query(True, description="Only orders without a review yet"),
) -> list[dict]:
    """Highest-risk orders according to the selected model."""
    return fetch_all("""
        SELECT p.order_id,
               p.risk_score::float AS risk_score,
               p.predicted_negative,
               o.purchased_at,
               ROUND(EXTRACT(EPOCH FROM o.delivered_customer_at - o.estimated_delivery_at)
                     / 86400.0, 1)::float AS delay_days,
               c.city  AS customer_city,
               c.state AS customer_state,
               (SELECT COALESCE(cat.category_name_english, 'unknown')
                FROM core.order_items i
                JOIN core.products pr ON pr.product_id = i.product_id
                LEFT JOIN core.categories cat ON cat.category_name = pr.category_name
                WHERE i.order_id = p.order_id
                ORDER BY i.price DESC
                LIMIT 1) AS main_category,
               EXISTS (SELECT 1 FROM core.order_reviews r
                       WHERE r.order_id = p.order_id) AS has_review
        FROM ml.predictions p
        JOIN core.orders    o ON o.order_id    = p.order_id
        JOIN core.customers c ON c.customer_id = o.customer_id
        WHERE p.run_id = (SELECT run_id FROM ml.model_runs WHERE is_selected)
          AND (NOT :unreviewed_only
               OR NOT EXISTS (SELECT 1 FROM core.order_reviews r WHERE r.order_id = p.order_id))
        ORDER BY p.risk_score DESC
        LIMIT :limit
    """, {"limit": limit, "unreviewed_only": unreviewed_only})
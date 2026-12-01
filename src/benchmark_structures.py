"""Measure how the data structure affects data processing time.

Comparison 1 - relational vs document:
    the same 9 model columns are computed from the normalized `core` tables
    (joins + aggregations) and from one JSONB document per order.
Comparison 2 - computed vs precomputed:
    the full feature set is read from the ml.order_features view (computed on
    every query) and from its materialized copy ml.order_features_mat.

Each query is run once as a warm-up and then REPEATS times; the median is
reported. Results are printed and stored in ml.benchmark_results (only the
latest benchmark run is kept).
"""

import statistics
import time

import pandas as pd
from sqlalchemy import text

from db import get_engine

REPEATS = 5

RELATIONAL_QUERY = """
WITH latest_review AS (
    SELECT DISTINCT ON (order_id) order_id, review_score
    FROM core.order_reviews
    ORDER BY order_id, answered_at DESC NULLS LAST, created_at DESC NULLS LAST
),
items AS (
    SELECT order_id,
           COUNT(*)           AS n_items,
           SUM(price)         AS total_price,
           SUM(freight_value) AS total_freight
    FROM core.order_items
    GROUP BY order_id
),
payments AS (
    SELECT order_id,
           SUM(payment_value)        AS total_payment,
           MAX(payment_installments) AS max_installments
    FROM core.order_payments
    GROUP BY order_id
)
SELECT o.order_id,
       ROUND(EXTRACT(EPOCH FROM o.delivered_customer_at - o.estimated_delivery_at) / 86400.0, 2) AS delay_days,
       ROUND(EXTRACT(EPOCH FROM o.delivered_customer_at - o.purchased_at) / 86400.0, 2)          AS delivery_days,
       it.n_items,
       it.total_price,
       it.total_freight,
       pay.total_payment,
       pay.max_installments,
       CASE WHEN lr.review_score IS NULL THEN NULL
            WHEN lr.review_score <= 2   THEN 1
            ELSE 0
       END AS is_negative
FROM core.orders o
JOIN items it          ON it.order_id  = o.order_id
LEFT JOIN payments pay ON pay.order_id = o.order_id
LEFT JOIN latest_review lr ON lr.order_id = o.order_id
WHERE o.order_status = 'delivered'
  AND o.delivered_customer_at IS NOT NULL
  AND o.estimated_delivery_at IS NOT NULL
"""

DOCUMENT_QUERY = """
SELECT d.order_id,
       ROUND(EXTRACT(EPOCH FROM (d.doc ->> 'delivered_customer_at')::timestamp
                               - (d.doc ->> 'estimated_delivery_at')::timestamp) / 86400.0, 2) AS delay_days,
       ROUND(EXTRACT(EPOCH FROM (d.doc ->> 'delivered_customer_at')::timestamp
                               - (d.doc ->> 'purchased_at')::timestamp) / 86400.0, 2)          AS delivery_days,
       jsonb_array_length(d.doc -> 'items') AS n_items,
       (SELECT SUM((i ->> 'price')::numeric)
        FROM jsonb_array_elements(d.doc -> 'items') i)          AS total_price,
       (SELECT SUM((i ->> 'freight')::numeric)
        FROM jsonb_array_elements(d.doc -> 'items') i)          AS total_freight,
       (SELECT SUM((p ->> 'value')::numeric)
        FROM jsonb_array_elements(d.doc -> 'payments') p)       AS total_payment,
       (SELECT MAX((p ->> 'installments')::int)
        FROM jsonb_array_elements(d.doc -> 'payments') p)       AS max_installments,
       CASE WHEN jsonb_array_length(d.doc -> 'reviews') = 0 THEN NULL
            WHEN (d.doc -> 'reviews' -> 0 ->> 'score')::int <= 2 THEN 1
            ELSE 0
       END AS is_negative
FROM ml.order_documents d
WHERE d.doc ->> 'status' = 'delivered'
  AND d.doc ->> 'delivered_customer_at' IS NOT NULL
  AND d.doc ->> 'estimated_delivery_at' IS NOT NULL
  AND jsonb_array_length(d.doc -> 'items') > 0
"""

VIEW_QUERY = "SELECT * FROM ml.order_features"
MATERIALIZED_QUERY = "SELECT * FROM ml.order_features_mat"

EXPERIMENTS = [
    ("relational_vs_document", "relational (normalized tables + joins)", RELATIONAL_QUERY),
    ("relational_vs_document", "document (one JSONB document per order)", DOCUMENT_QUERY),
    ("computed_vs_precomputed", "view (computed on every query)", VIEW_QUERY),
    ("computed_vs_precomputed", "materialized view (precomputed)", MATERIALIZED_QUERY),
]


def time_read(engine, sql: str):
    """Median wall-clock time to run the query AND load the result into pandas."""
    pd.read_sql(text(sql), engine)  # warm-up
    durations = []
    df = None
    for _ in range(REPEATS):
        start = time.perf_counter()
        df = pd.read_sql(text(sql), engine)
        durations.append((time.perf_counter() - start) * 1000)
    return df, statistics.median(durations)


def server_time(engine, sql: str) -> float:
    """Median execution time inside PostgreSQL (EXPLAIN ANALYZE), without data transfer."""
    times = []
    with engine.connect() as conn:
        for _ in range(REPEATS):
            plan = conn.execute(text("EXPLAIN (ANALYZE, FORMAT JSON) " + sql)).scalar_one()
            times.append(plan[0]["Execution Time"])
    return statistics.median(times)


def refresh_time(engine) -> float:
    """Median time to rebuild the materialized view (the cost of precomputing)."""
    times = []
    for _ in range(3):
        with engine.begin() as conn:
            start = time.perf_counter()
            conn.execute(text("REFRESH MATERIALIZED VIEW ml.order_features_mat"))
            times.append((time.perf_counter() - start) * 1000)
    return statistics.median(times)


def count_differences(a: pd.DataFrame, b: pd.DataFrame):
    """Number of rows that differ between two results (None if shapes differ).

    Two cells are considered equal if their values are equal OR both are missing
    (NULL/NaN). Comparing string representations is not reliable in pandas 3,
    where missing values stay missing after astype(str) and NaN != NaN.
    """
    if a.shape != b.shape or list(a.columns) != list(b.columns):
        return None
    a = a.sort_values("order_id").reset_index(drop=True)
    b = b.sort_values("order_id").reset_index(drop=True)
    equal = (a == b) | (a.isna() & b.isna())
    return int((~equal).any(axis=1).sum())


def main() -> None:
    engine = get_engine()
    results = []
    frames = {}

    for comparison, structure, sql in EXPERIMENTS:
        print(f"Measuring: {structure} ...")
        df, total_ms = time_read(engine, sql)
        server_ms = server_time(engine, sql)
        frames[structure] = df
        results.append({
            "comparison": comparison,
            "structure": structure,
            "rows_returned": len(df),
            "median_total_ms": round(total_ms, 1),
            "median_server_ms": round(server_ms, 1),
            "notes": None,
        })

    print("Measuring: REFRESH MATERIALIZED VIEW ...")
    refresh_ms = refresh_time(engine)

    diff_doc = count_differences(frames[EXPERIMENTS[0][1]], frames[EXPERIMENTS[1][1]])
    diff_mat = count_differences(frames[EXPERIMENTS[2][1]], frames[EXPERIMENTS[3][1]])

    results[1]["notes"] = f"rows differing from relational result: {diff_doc}"
    results[3]["notes"] = (
        f"rows differing from view: {diff_mat}; refresh cost {refresh_ms:.0f} ms"
    )

    with engine.begin() as conn:
        conn.execute(text("DELETE FROM ml.benchmark_results"))
        for r in results:
            conn.execute(
                text("""
                    INSERT INTO ml.benchmark_results
                        (comparison, structure, rows_returned,
                         median_total_ms, median_server_ms, notes)
                    VALUES
                        (:comparison, :structure, :rows_returned,
                         :median_total_ms, :median_server_ms, :notes)
                """),
                r,
            )

    summary = pd.DataFrame(results)[
        ["comparison", "structure", "rows_returned", "median_server_ms", "median_total_ms"]
    ]
    print(f"\nMedian of {REPEATS} runs (ms):")
    print(summary.to_string(index=False))
    print(f"\nRows differing (relational vs document):    {diff_doc}")
    print(f"Rows differing (view vs materialized view): {diff_mat}")
    print(f"Materialized view refresh cost:             {refresh_ms:.0f} ms")
    print("\nResults saved to ml.benchmark_results")


if __name__ == "__main__":
    main()
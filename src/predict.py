"""Score delivered orders with the selected model and write the results back
to PostgreSQL (ml.predictions).

Data flow:
    PostgreSQL (ml.order_features) -> selected model -> PostgreSQL (ml.predictions)
"""

import joblib
import pandas as pd
from sqlalchemy import text

from db import get_engine
from train import MODEL_PATH, NUMERIC_FEATURES


def load_orders(engine, features: list) -> pd.DataFrame:
    """Read every delivered order (labeled or not) from the feature view."""
    columns = ", ".join(["order_id", *features])
    df = pd.read_sql(f"SELECT {columns} FROM ml.order_features", engine)
    df[NUMERIC_FEATURES] = df[NUMERIC_FEATURES].astype(float)
    return df


def main() -> None:
    bundle = joblib.load(MODEL_PATH)
    pipeline = bundle["pipeline"]
    threshold = bundle["threshold"]
    run_id = bundle["run_id"]
    features = bundle["features"]
    print(f"Loaded model '{bundle['model_name']}' (run_id={run_id}, threshold={threshold:.2f})")

    engine = get_engine()
    orders = load_orders(engine, features)
    print(f"Scoring {len(orders)} delivered orders ...")

    scores = pipeline.predict_proba(orders[features])[:, 1]
    predictions = pd.DataFrame({
        "order_id": orders["order_id"],
        "run_id": run_id,
        "risk_score": scores.round(4),
        "predicted_negative": scores >= threshold,
    })

    # Replace previous predictions of this model run in a single transaction.
    with engine.begin() as conn:
        deleted = conn.execute(
            text("DELETE FROM ml.predictions WHERE run_id = :run_id"),
            {"run_id": run_id},
        ).rowcount
        predictions.to_sql(
            "predictions",
            conn,
            schema="ml",
            if_exists="append",
            index=False,
            method="multi",
            chunksize=2000,
        )
    print(f"Replaced {deleted} old rows; wrote {len(predictions)} rows to ml.predictions")

    # Read the results back from the database to verify the round trip.
    summary = pd.read_sql(
        text("""
            SELECT COUNT(*)                                   AS scored_orders,
                   COUNT(*) FILTER (WHERE predicted_negative) AS flagged_high_risk,
                   ROUND(AVG(risk_score), 4)                  AS avg_risk_score
            FROM ml.predictions
            WHERE run_id = :run_id
        """),
        engine,
        params={"run_id": run_id},
    )
    print("\nSummary read back from ml.predictions:")
    print(summary.to_string(index=False))

    top_unreviewed = pd.read_sql(
        text("""
            SELECT p.order_id,
                   p.risk_score,
                   f.delay_days,
                   f.main_category,
                   f.customer_state
            FROM ml.predictions p
            JOIN ml.order_features f ON f.order_id = p.order_id
            WHERE p.run_id = :run_id
              AND f.is_negative IS NULL
            ORDER BY p.risk_score DESC
            LIMIT 10
        """),
        engine,
        params={"run_id": run_id},
    )
    print("\nTop 10 highest-risk orders that have NOT been reviewed yet:")
    print(top_unreviewed.to_string(index=False))


if __name__ == "__main__":
    main()
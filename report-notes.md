# Report Notes

## Implementation & Setup – Database environment

- The database runs in a Docker container using the official `postgres:16` image
  (PostgreSQL 16.15), defined in a `docker-compose.yml` file so the whole
  environment can be started with a single command: `docker compose up -d`.
- Credentials are stored in a separate `.env` file that is excluded from version
  control via `.gitignore`.
- The container exposes PostgreSQL on host port 5434 (mapped to the default
  container port 5432) to avoid conflicts with other local PostgreSQL instances.
- A named Docker volume (`olist_pgdata`) persists the database files, so data
  survives container restarts or re-creation.
- The raw Olist CSV files are mounted read-only into the container at `/data/raw`,
  allowing them to be bulk-loaded with PostgreSQL's server-side `COPY` command.
- A healthcheck based on `pg_isready` confirms the database is ready to accept
  connections.
- DBeaver (with the PostgreSQL JDBC driver 42.7.13) is used as a GUI client to
  inspect the schema and run queries.
- Dataset: Brazilian E-Commerce Public Dataset by Olist (Kaggle), 9 CSV files,
  ~121 MB in total.
  
## Data loading – Staging layer

- The raw CSV files were loaded into a dedicated `staging` schema using
  PostgreSQL's server-side `COPY ... WITH (FORMAT csv, HEADER true)` command
  (script: `sql/01_staging.sql`).
- All staging columns are `TEXT`, so no rows are rejected because of type
  errors; type conversion and validation happen in the next layer.
- Loaded row counts: orders 99,441; customers 99,441; order_items 112,650;
  order_payments 103,886; order_reviews 99,224; products 32,951; sellers 3,095;
  category_translation 71; geolocation 1,000,163.
- Note: the reviews file has 104,720 physical lines but only 99,224 records,
  because some review comments contain line breaks inside quoted fields. A
  proper CSV parser (PostgreSQL COPY in CSV mode) handles this correctly.
- The script is idempotent: it drops and recreates the staging schema, so it
  can be re-run safely.
  
## Data quality profiling (sql/02_profile_staging.sql)

- Natural keys are unique: order_id, customer_id, product_id, seller_id;
  (order_id, order_item_id) and (order_id, payment_sequential) are unique
  composite keys.
- All referential checks returned 0 violations (items -> products/sellers,
  reviews -> orders), so foreign keys can be enforced without dropping data.
- 99,441 customer_id values map to 96,096 customer_unique_id values: customer_id
  is order-scoped, customer_unique_id identifies the real person (indexed).
- review_id alone is NOT unique (814 duplicates) but (review_id, order_id) is,
  so it is used as the composite primary key of order_reviews.
- 547 orders have more than one review -> the most recent review is used as the
  label. 768 orders have no review -> excluded from training but scored by the
  model (realistic "not yet reviewed" use case).
- Class imbalance: 14.69% of reviews are negative (1-2 stars). Accuracy alone
  is misleading; precision, recall and F1 are the primary metrics.
- Scope: 2,963 orders are not delivered and 8 delivered orders lack a delivery
  date. The prediction moment is "right after delivery", so the model uses
  delivered orders with a delivery date.
- 610 products have no category (kept as NULL, treated as "unknown"); 2
  categories lack an English translation (fallback: original name).
- Geolocation has 1,000,163 rows but only 19,015 distinct zip prefixes, so it is
  aggregated to one row per zip prefix (mean lat/lng) before use.
  
## Database design – Core layer (sql/03_core.sql)

- A normalized `core` schema (9 tables) is built from staging inside a single
  transaction (BEGIN ... COMMIT) with ON_ERROR_STOP, so a failure leaves no
  partially built schema.
- Data types: timestamps as TIMESTAMP, monetary values as NUMERIC(10,2),
  review score as SMALLINT, hash identifiers as VARCHAR(32). Zip code prefixes
  are kept as text to preserve leading zeros (e.g. "01037").
- Integrity is enforced by the database: 9 primary keys, 7 foreign keys
  (orders->customers; order_items->orders/products/sellers;
  order_payments->orders; order_reviews->orders; products->categories) and
  4 CHECK constraints (non-negative price, freight and payment value; review
  score between 1 and 5).
- Composite primary keys: order_items (order_id, order_item_id),
  order_payments (order_id, payment_sequential), order_reviews
  (review_id, order_id).
- No rows were lost during type conversion: all row counts match staging.
- categories (73 rows) = 71 translated categories + 2 untranslated ones
  (fallback: original Portuguese name).
- zip_locations: 1,000,163 raw geolocation rows aggregated to 19,010 zip
  prefixes (mean lat/lng); points outside Brazil's bounding box were discarded
  as invalid (5 zip prefixes had only invalid points).
- Secondary B-tree indexes on foreign key / filter columns:
  customers(customer_unique_id), orders(customer_id), orders(purchased_at),
  order_items(product_id), order_items(seller_id), order_reviews(order_id),
  products(category_name). Primary keys are indexed automatically.
- Table comments are stored in the database (COMMENT ON TABLE) as built-in
  documentation.
  
## Feature engineering – ml.order_features view (sql/04_features.sql)

- A SQL view in the `ml` schema computes one row per delivered order with
  model features and the label. The Python model reads its training data
  directly from this view (no CSV export).
- Scope: 96,470 delivered orders with a delivery date; 95,824 are labeled and
  646 have no review (scored later by the model).
- Label: `is_negative = 1` if the most recent review score is 1 or 2.
  Negative rate within scope: 12.81% (lower than the overall 14.69% because
  undelivered orders, which mostly receive bad reviews, are out of scope).
- Feature groups: delivery (delivery days, estimated days, delay days, late
  flag, approval hours, carrier hand-off days), basket (items, products,
  sellers, total price, freight, freight ratio), payment (total, installments,
  main payment type), product (main category, weight, photos, description
  length), location (customer/seller state, same-state flag, customer-seller
  distance), customer history (number of earlier orders of the same person,
  computed with a window function to avoid future leakage) and purchase
  weekday.
- Customer-seller distance is computed in SQL with the Haversine formula from
  zip centroids; it is NULL for 477 orders whose zip has no valid coordinates.
- Bug found during validation: PostgreSQL's LEAST() ignores NULLs, so missing
  coordinates initially produced ~20,015 km distances. The NULL case is now
  handled explicitly; after the fix there are 0 implausible distances
  (max 3,399 km).
- Key insight: negative review rate is 9.22% for on-time deliveries vs 54.07%
  for late deliveries (about 6x higher).
  
## Python environment and database access

- Python 3.13.2 in a project-local virtual environment (`.venv`), with exact
  dependency versions pinned in `requirements.txt` for reproducibility:
  pandas 3.1.1, scikit-learn 1.9.1, SQLAlchemy 2.1.9, psycopg 3.3.9,
  python-dotenv 1.2.4.
- `src/db.py` builds a SQLAlchemy engine (`postgresql+psycopg` driver) from the
  values in `.env`, so credentials are never hard-coded in the source code.
- `src/check_connection.py` verifies the integration: Python connects to
  PostgreSQL 16.15 and reads `ml.order_features` directly with `pandas.read_sql`
  (96,470 orders, 95,824 labeled, 30 columns). No CSV export is involved.
- Of the 30 columns, 26 are model features; `order_id` (identifier),
  `purchased_at` (used for the time-based train/test split), `review_score` and
  `is_negative` (label) are excluded from the feature set to avoid data leakage.
- Development environment: Visual Studio Code with the Python and Container
  Tools extensions; DBeaver as the database GUI client.
  
## Model training and evaluation (src/train.py, sql/05_ml_tables.sql)

- Results tables in the `ml` schema: `model_runs` (one row per trained model,
  hyperparameters as JSONB, a partial unique index guarantees at most one
  selected model), `model_metrics` (metrics + confusion matrix per model and
  split, PK (run_id, split)) and `predictions` (risk score per order).
- Training data is read directly from `ml.order_features` (95,824 labeled
  orders). Chronological split: train 70% (2016-09 -> 2018-04, 67,076 rows),
  validation 15% (2018-04 -> 2018-06, 14,374), test 15% (2018-06 -> 2018-08,
  14,374).
- Preprocessing (scikit-learn Pipeline + ColumnTransformer): median imputation
  and standardization (StandardScaler) for 22 numeric features; most-frequent
  imputation and one-hot encoding for 4 categorical features.
- Models: majority-class baseline, Logistic Regression (class_weight=balanced),
  kNN (k=25, distance-weighted) and Random Forest (300 trees,
  min_samples_leaf=5, balanced_subsample).
- The decision threshold of each model is tuned on the validation set to
  maximize F1; the best model is selected by validation F1; the test set is
  used only once for the final report.
- Test results:
  | Model | Accuracy | Precision | Recall | F1 | ROC AUC |
  |---|---|---|---|---|---|
  | Baseline (majority) | 0.9045 | 0.0000 | 0.0000 | 0.0000 | 0.5000 |
  | Logistic Regression | 0.8620 | 0.3040 | 0.3445 | 0.3230 | 0.6907 |
  | kNN | 0.8673 | 0.3057 | 0.3066 | 0.3062 | 0.6522 |
  | Random Forest (selected) | 0.8790 | 0.3568 | 0.3321 | 0.3440 | 0.6871 |
- The baseline has the highest accuracy but detects no negative reviews,
  showing why accuracy is misleading for imbalanced data.
- Random Forest confusion matrix (test): TN 12,179, FP 822, FN 917, TP 456.
  Precision 35.7% vs a 9.55% base rate = ~3.7x lift over random selection.
- Top features: delay_days, delivery_days, is_late, carrier_handoff_days,
  total_freight, distance_km -> the model independently learned the
  late-delivery effect found in the SQL analysis.
- Data drift: the negative rate falls from 13.95% (train) to 10.72%
  (validation) and 9.55% (test), which a random split would have hidden.
- Limitation: review sentiment also depends on unobserved factors (product
  quality, expectations, damage), which caps achievable performance with
  logistics and basket features only.
- Note on timing: kNN "training" only stores the data; its cost is paid at
  prediction time.
  
## Writing predictions back to the database (src/predict.py)

- The selected model (Random Forest, run_id 4, threshold 0.44) is loaded from
  `models/review_risk_model.joblib` and scores all 96,470 delivered orders
  read from `ml.order_features`.
- Results are written to `ml.predictions` (order_id, run_id, risk_score,
  predicted_negative, predicted_at) inside one transaction that first deletes
  the previous predictions of the same run, so the script is idempotent.
- The script then reads the results back from the database to verify the
  round trip: 96,470 scored orders, 15,105 (15.7%) flagged as high risk,
  average risk score 0.281.
- The average score is higher than the true negative rate (~13%) because the
  model was trained with balanced class weights; scores should be interpreted
  as a risk ranking rather than calibrated probabilities.
- Predictions for training orders are in-sample and optimistic; model quality
  is always reported with the held-out test metrics. The main operational use
  is the 646 delivered orders without a review yet.
- The 10 highest-risk unreviewed orders were all delivered late (5.8 to 36.8
  days) and 9 of them went to Rio de Janeiro (RJ), consistent with the
  importance of delivery delay.
- This completes the two-way data flow: database -> model -> database.

## API and dashboard (src/api.py, static/index.html)

- Architecture: Browser (HTML + JavaScript, Chart.js) -> HTTP/JSON -> FastAPI
  (Uvicorn ASGI server) -> SQL -> PostgreSQL. The ML model writes to the same
  database, so the dashboard always shows the latest stored results. Single
  machine deployment: PostgreSQL in Docker, API and model scripts on the host.
- Started with: `python -m uvicorn api:app --app-dir src --reload`;
  dashboard at http://127.0.0.1:8000, interactive API docs (OpenAPI/Swagger,
  generated automatically by FastAPI) at http://127.0.0.1:8000/docs.
- Endpoints (all read live from PostgreSQL):
  `/api/health` (database connectivity), `/api/summary` (selected model test
  metrics + prediction counts), `/api/models` (comparison of the latest
  training session), `/api/delay-impact` (negative review rate per delay
  bucket), `/api/high-risk?limit=&unreviewed_only=` (highest-risk orders).
- Queries use bound parameters (no string concatenation) and the
  `idx_predictions_run_risk (run_id, risk_score DESC)` index for the
  "highest risk first" listing.
- Dashboard shows: KPI cards, negative review rate by delivery delay (bar
  chart), confusion matrix, model comparison table and a filterable list of the
  highest-risk orders.
- Of the 646 delivered orders without a review, 221 are flagged as high risk:
  this is the actionable list for customer service.
- Delay insight (delivered + reviewed orders): early deliveries have ~9-10%
  negative reviews, up to 3 days late ~19%, 3-7 days late ~61%, more than
  7 days late ~78-79%. Customers tolerate small delays, but the negative
  rate jumps sharply after about 3 days. Business recommendation: proactively
  contact customers whose orders are expected to be more than 3 days late.
- The 20 highest-risk unreviewed orders were all delivered late (+5.8 to +36.8
  days), most of them to the state of Rio de Janeiro (RJ).
  
## Impact of the data structure (sql/06_structures.sql, src/benchmark_structures.py)

- Two experiments, each query run once as a warm-up and then 5 times (median).
  "Server" = PostgreSQL execution time from EXPLAIN ANALYZE; "total" = query +
  transfer + conversion into a pandas DataFrame. All 96,470 delivered orders.
- Experiment 1 - relational vs document: the same 9 model columns computed from
  the normalized `core` tables (joins + aggregations) and from
  `ml.order_documents` (one JSONB document per order with embedded customer,
  items, payments and reviews; reviews stored newest first).
  | Structure | Server (ms) | Total (ms) |
  |---|---|---|
  | Relational (normalized + joins) | 413 | 825 |
  | Document (JSONB) | 706 | 1,084 |
  JSONB was ~1.7x slower for this analytical workload: every document's arrays
  must be unnested (jsonb_array_elements) and values cast from text to numbers,
  while relational columns are already typed and aggregation is optimized.
  JSONB advantages: retrieving one complete order without joins, flexible
  schema. Disadvantages: redundancy (e.g. product_id/seller_id repeated in
  every item), no type or referential integrity, key order not preserved.
- Experiment 2 - computed vs precomputed: the full 30-column feature set from
  the `ml.order_features` view vs its materialized copy `ml.order_features_mat`.
  | Structure | Server (ms) | Total (ms) |
  |---|---|---|
  | View (computed on every query) | 1,708 | 2,734 |
  | Materialized view (precomputed) | 6 | 1,106 |
  ~280x faster inside the database, ~2.5x end-to-end: once precomputed, data
  transfer and DataFrame conversion (~1.1 s) dominate. Cost: REFRESH
  MATERIALIZED VIEW takes ~1,750 ms and the data is stale until refreshed.
  Suitable design: refresh after each data load, then train/score from the
  materialized view.
- Correctness: both comparisons returned identical data (0 differing rows out
  of 96,470), so the data structure affects processing time and storage, not
  model performance, as long as the same features are produced.
- Storage (incl. indexes): order-related normalized tables 129 MB, JSONB
  documents 104 MB, precomputed features 30 MB. Not a perfectly fair
  comparison: the relational size includes 7 secondary indexes and review
  comment texts, which the documents do not contain.
- Lesson learned: the first comparison wrongly reported differences because in
  pandas 3, astype(str) keeps missing values as missing and NaN != NaN; the
  check now treats "both missing" as equal.
- Results are stored in `ml.benchmark_results` (latest run only).

## Diagrams (docs/diagrams)

- `er_core_schema.png`: ER diagram of the normalized `core` schema, exported
  from DBeaver. Shows the 9 tables, primary keys (bold) and the 7 foreign keys.
- `zip_locations` is intentionally not connected with a foreign key: some
  customer and seller zip prefixes have no valid coordinates in the
  geolocation data (477 orders lack a distance), so an FK would have rejected
  those customers/sellers. The relation is resolved with LEFT JOINs instead.
- `er_ml_schema.png`: ER diagram of the `ml` schema: model_metrics -> model_runs
  and predictions -> model_runs, plus the feature views and the experiment
  tables. predictions also references core.orders (cross-schema FK, not drawn
  by DBeaver).
- `architecture.png` / `architecture.svg`: system architecture (components,
  data flow, protocols, single-machine deployment). The SVG is the editable
  source; the PNG is used in the report and on Medium.
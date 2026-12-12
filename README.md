# Olist Review Risk

**Predicting negative customer reviews in e-commerce with PostgreSQL and machine learning.**

This project integrates a relational database with a machine learning model in a two-way data flow: training data is read directly from PostgreSQL with SQL, and the model's outputs (model runs, evaluation metrics and a risk score for every delivered order) are written back to PostgreSQL. A FastAPI service and a web dashboard then serve those stored results.

The business question: *which delivered orders are likely to receive a negative (1-2 star) review, so that customer service can contact those customers before they write one?*

Course project for **Database Management** · Author: **Eylül Yerli**

![System architecture](docs/diagrams/architecture.png)

## Key results

- **Late delivery is the main driver of negative reviews.** Orders delivered early get about 9-10% negative reviews; orders 3-7 days late get about 61%; orders more than 7 days late get about 78-79%.
- **Selected model: Random Forest** (test set = the most recent 15% of orders, 14,374 orders):

  | Model | Accuracy | Precision | Recall | F1 | ROC AUC |
  |---|---|---|---|---|---|
  | Baseline (majority class) | 0.905 | 0.000 | 0.000 | 0.000 | 0.500 |
  | Logistic Regression | 0.862 | 0.304 | 0.345 | 0.323 | 0.691 |
  | kNN | 0.867 | 0.306 | 0.307 | 0.306 | 0.652 |
  | **Random Forest** | **0.879** | **0.357** | **0.332** | **0.344** | **0.687** |

  The baseline has the highest accuracy but finds no negative reviews, which is why precision, recall and F1 are the primary metrics. The Random Forest's precision (35.7%) is about 3.7x the base rate of negative reviews in the test period (9.55%).
- **221 of the 646 delivered orders without a review** are flagged as high risk: the actionable list for customer service.
- **Data structure matters for processing time, not for model quality.** The same features computed from normalized tables took 413 ms in PostgreSQL vs 706 ms from JSONB documents; a materialized view returned the full feature set in 6 ms vs 1,708 ms for the regular view. Both comparisons returned identical data (0 differing rows).

## Tech stack

| Layer | Technology |
|---|---|
| Database | PostgreSQL 16 in Docker (Docker Compose) |
| Data access | SQLAlchemy 2 + psycopg 3, pandas |
| Machine learning | scikit-learn (Logistic Regression, kNN, Random Forest) |
| API | FastAPI + Uvicorn |
| Dashboard | HTML + JavaScript, Chart.js |
| Tools | VS Code, DBeaver, Git/GitHub |

## Project structure

```
olist-review-risk/
├── docker-compose.yml          PostgreSQL 16 container
├── .env.example                database settings template (copy to .env)
├── requirements.txt            pinned Python dependencies
├── sql/
│   ├── 01_staging.sql          load the raw CSV files into the staging schema
│   ├── 02_profile_staging.sql  data quality checks
│   ├── 03_core.sql             normalized core schema (PK, FK, CHECK, indexes)
│   ├── 04_features.sql         ml.order_features view (one row per order)
│   ├── 05_ml_tables.sql        tables for model runs, metrics and predictions
│   └── 06_structures.sql       JSONB documents + materialized view (benchmark)
├── src/
│   ├── db.py                   database connection (reads .env)
│   ├── check_connection.py     connection test
│   ├── train.py                train, evaluate and compare models
│   ├── predict.py              score orders and write predictions to PostgreSQL
│   ├── benchmark_structures.py relational vs JSONB, view vs materialized view
│   └── api.py                  FastAPI service
├── static/
│   └── index.html              dashboard
└── docs/diagrams/              ER and architecture diagrams
```

## Database design

The database has three schemas:

- **staging**: the 9 CSV files loaded as-is (all columns `TEXT`), so no rows are rejected during loading.
- **core**: a normalized, typed model with 9 tables, 9 primary keys, 7 foreign keys, 4 CHECK constraints and 7 secondary indexes. All design decisions are based on measured data quality checks (for example, `review_id` alone is not unique, so `order_reviews` uses the composite key `(review_id, order_id)`).
- **ml**: the feature view used by the model, and the tables the model writes its results to.

![ER diagram of the core schema](docs/diagrams/er_core_schema.png)

## How to run

### Prerequisites

- [Docker Desktop](https://www.docker.com/products/docker-desktop/)
- [Python 3.13](https://www.python.org/downloads/)
- The [Brazilian E-Commerce Public Dataset by Olist](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce) from Kaggle (free account required)

The commands below are for Windows PowerShell.

### 1. Get the code and the data

```powershell
git clone https://github.com/eylulyerl2/olist-review-risk.git
cd olist-review-risk
```

Download the dataset from Kaggle and extract the 9 CSV files into `data/raw/`. The data is not included in this repository because of its license and size.

### 2. Start PostgreSQL

```powershell
Copy-Item .env.example .env
docker compose up -d
docker ps
```

Wait until the `olist-db` container shows `(healthy)`. PostgreSQL is available on `localhost:5434`.

### 3. Build the database

```powershell
docker exec olist-db psql -U olist_user -d olist -f /sql/01_staging.sql
docker exec olist-db psql -U olist_user -d olist -f /sql/02_profile_staging.sql
docker exec olist-db psql -U olist_user -d olist -f /sql/03_core.sql
docker exec olist-db psql -U olist_user -d olist -f /sql/04_features.sql
docker exec olist-db psql -U olist_user -d olist -f /sql/05_ml_tables.sql
docker exec olist-db psql -U olist_user -d olist -f /sql/06_structures.sql
```

`02_profile_staging.sql` only prints data quality checks; the others build the schema. Every script can be re-run safely.

### 4. Set up Python

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Run the following steps with `.\.venv\Scripts\python.exe` (or activate the virtual environment first and use `python`).

### 5. Train, predict and benchmark

```powershell
.\.venv\Scripts\python.exe src/check_connection.py
.\.venv\Scripts\python.exe src/train.py
.\.venv\Scripts\python.exe src/predict.py
.\.venv\Scripts\python.exe src/benchmark_structures.py
```

- `train.py` reads the training data from `ml.order_features`, trains four models with a chronological 70/15/15 split, writes every run and its metrics to `ml.model_runs` / `ml.model_metrics`, and saves the selected model to `models/`.
- `predict.py` scores all 96,470 delivered orders and writes the results to `ml.predictions`.
- `benchmark_structures.py` measures the data structure experiments and stores them in `ml.benchmark_results`.

### 6. Start the API and the dashboard

```powershell
.\.venv\Scripts\python.exe -m uvicorn api:app --app-dir src
```

- Dashboard: http://127.0.0.1:8000
- Interactive API documentation: http://127.0.0.1:8000/docs

| Endpoint | Description |
|---|---|
| `GET /api/health` | database connectivity check |
| `GET /api/summary` | test metrics of the selected model and prediction counts |
| `GET /api/models` | comparison of all models from the latest training run |
| `GET /api/delay-impact` | negative review rate by delivery delay |
| `GET /api/high-risk?limit=20&unreviewed_only=true` | highest-risk orders |

## Limitations

- Review sentiment also depends on factors not in the data (product quality, expectations, damage in transit), which limits the achievable performance with logistics and basket features alone.
- Risk scores come from a model trained with balanced class weights; they rank orders by risk and are not calibrated probabilities.
- The negative review rate decreases over time (13.95% in training, 9.55% in the test period), so the model should be retrained regularly.

## Links

- Report on Medium: [Predicting Negative Customer Reviews with PostgreSQL and Machine Learning](https://medium.com/@eylulyerl2/predicting-negative-customer-reviews-with-postgresql-and-machine-learning-b48bed002498)
- Demo video: [YouTube](https://youtu.be/cygG7tREAjg)

## Data source and license

Brazilian E-Commerce Public Dataset by Olist, available on [Kaggle](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce) under the CC BY-NC-SA 4.0 license.

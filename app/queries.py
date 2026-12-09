from flask import current_app

from .db import get_db

PAGE_SIZE = 50


def build_where(filters):
    """Turn a dict of cleaned filters into a SQL WHERE fragment and its parameters.

    Only filters that were actually supplied add a clause, so any mix of the
    six parameters combines correctly. Values are returned separately as
    placeholders rather than pasted into the SQL string, which is what keeps
    this safe from SQL injection.
    """
    clauses = []
    params = []

    if filters.get("county"):
        clauses.append("county = ?")
        params.append(filters["county"])

    # Compare the column directly against a full date string so SQLite can
    # still use idx_sales_date. Wrapping the column in substr() would make
    # the index unusable and force a scan of every row.
    if filters.get("year_from"):
        clauses.append("date_of_sale >= ?")
        params.append(f"{filters['year_from']}-01-01")

    if filters.get("year_to"):
        clauses.append("date_of_sale <= ?")
        params.append(f"{filters['year_to']}-12-31")

    if filters.get("price_min") is not None:
        clauses.append("price >= ?")
        params.append(filters["price_min"])

    if filters.get("price_max") is not None:
        clauses.append("price <= ?")
        params.append(filters["price_max"])

    if filters.get("property_type"):
        clauses.append("description_of_property = ?")
        params.append(filters["property_type"])

    where = " AND ".join(clauses) if clauses else "1 = 1"
    return where, params


def get_sales_page(page, filters=None):
    """Return one page of sales plus the counts the page needs.

    Rows flagged "Not Full Market Price" are left out of the listing because
    they are not open-market transactions, but the number left out is returned
    so the exclusion is visible to the user rather than silent.
    """
    filters = filters or {}
    db = get_db()
    where, params = build_where(filters)

    # One pass over the filtered rows gives both counts.
    counts = db.execute(
        f"""
        SELECT
            SUM(CASE WHEN not_full_market_price = 0 THEN 1 ELSE 0 END) AS included,
            SUM(CASE WHEN not_full_market_price = 1 THEN 1 ELSE 0 END) AS excluded
        FROM sales
        WHERE {where}
        """,
        params,
    ).fetchone()

    total = counts["included"] or 0
    excluded = counts["excluded"] or 0

    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(1, min(page, total_pages))
    offset = (page - 1) * PAGE_SIZE

    sales = db.execute(
        f"""
        SELECT date_of_sale, address, county, price, description_of_property
        FROM sales
        WHERE {where} AND not_full_market_price = 0
        ORDER BY date_of_sale DESC, id DESC
        LIMIT ? OFFSET ?
        """,
        params + [PAGE_SIZE, offset],
    ).fetchall()

    return sales, page, total_pages, total, excluded


def _app_cache():
    """Per-process store for values that only change when the data is reloaded.

    Kept on the app object, so each worker builds it once and a reload of the
    web app (which every deploy does) starts it empty again. Tests get a new
    app per test, so they never see another test's lists.
    """
    return current_app.extensions.setdefault("ippe_cache", {})


def _cached(key, load):
    cache = _app_cache()
    if key not in cache:
        cache[key] = load()
    # Hand back a copy so a caller cannot change the cached list.
    return list(cache[key])


def _load_counties():
    rows = get_db().execute(
        "SELECT DISTINCT county FROM sales ORDER BY county"
    ).fetchall()
    return [r["county"] for r in rows]


def get_counties():
    """Distinct counties actually present in the data, for the filter dropdown.

    Measured on the live server this DISTINCT took 0.72 s per page view, so it
    runs once per worker and is reused afterwards.
    """
    return _cached("counties", _load_counties)


def _load_property_types():
    rows = get_db().execute(
        """
        SELECT DISTINCT description_of_property
        FROM sales
        WHERE description_of_property IS NOT NULL
          AND description_of_property <> ''
        ORDER BY description_of_property
        """
    ).fetchall()
    return [r["description_of_property"] for r in rows]


def get_property_types():
    """Distinct property descriptions actually present in the data.

    A full-table scan that took 2.12 s of the 4.47 s home page on the live
    server, so it is cached the same way as the county list.
    """
    return _cached("property_types", _load_property_types)


def resolve_county(name):
    """Match a county name against the data, ignoring case and surrounding space.

    Returns the canonical spelling as stored, or None if it is not a county
    present in the register. Doing the lookup here means an unrecognised name
    is a None to handle rather than a query that quietly returns nothing.
    """
    if not name:
        return None
    target = name.strip().lower()
    for county in get_counties():
        if county.lower() == target:
            return county
    return None


def get_county_comparison(county_a, county_b, year_from=None, year_to=None):
    """Median sale price per year for two counties, for years both of them have.

    The median is computed in SQL with a window function rather than by pulling
    every matching row into Python. ROW_NUMBER() numbers the sales within each
    county and year from cheapest to dearest, COUNT() gives how many there are,
    and the rows whose number is (n+1)/2 or (n+2)/2 are the middle one when the
    count is odd, or the middle two when it is even. Averaging those gives a
    true median, not an average of everything.
    """
    db = get_db()

    clauses = ["county IN (?, ?)", "not_full_market_price = 0"]
    params = [county_a, county_b]

    # Same index-friendly date comparison as build_where().
    if year_from:
        clauses.append("date_of_sale >= ?")
        params.append(f"{year_from}-01-01")
    if year_to:
        clauses.append("date_of_sale <= ?")
        params.append(f"{year_to}-12-31")

    where = " AND ".join(clauses)

    rows = db.execute(
        f"""
        WITH filtered AS (
            SELECT county,
                   CAST(substr(date_of_sale, 1, 4) AS INTEGER) AS year,
                   price
            FROM sales
            WHERE {where}
        ),
        ranked AS (
            SELECT county,
                   year,
                   price,
                   ROW_NUMBER() OVER (PARTITION BY county, year ORDER BY price) AS rn,
                   COUNT(*)     OVER (PARTITION BY county, year)                AS n
            FROM filtered
        )
        SELECT county,
               year,
               AVG(price) AS median_price,
               MAX(n)     AS sales
        FROM ranked
        WHERE rn IN ((n + 1) / 2, (n + 2) / 2)
        GROUP BY county, year
        ORDER BY year
        """,
        params,
    ).fetchall()

    by_year_a = {r["year"]: r for r in rows if r["county"] == county_a}
    by_year_b = {r["year"]: r for r in rows if r["county"] == county_b}

    # Only years both counties actually have sales in, so the comparison is
    # like for like rather than implying one county had no market that year.
    shared_years = sorted(set(by_year_a) & set(by_year_b))

    return [
        {
            "year": year,
            "a_median": by_year_a[year]["median_price"],
            "a_sales": by_year_a[year]["sales"],
            "b_median": by_year_b[year]["median_price"],
            "b_sales": by_year_b[year]["sales"],
        }
        for year in shared_years
    ]

def get_aggregate_stats(filters=None):
    """Return count, mean, median and excluded count for filtered sales.

    Uses the existing shared WHERE builder.
    Non-market sales are excluded from price statistics.
    """
    filters = filters or {}
    db = get_db()
    where, params = build_where(filters)

    summary = db.execute(
        f"""
        SELECT
            COUNT(CASE WHEN not_full_market_price = 0 THEN 1 END)
                AS sale_count,
            AVG(CASE WHEN not_full_market_price = 0 THEN price END)
                AS mean_price,
            COUNT(CASE WHEN not_full_market_price = 1 THEN 1 END)
                AS excluded_count
        FROM sales
        WHERE {where}
        """,
        params,
    ).fetchone()

    count = summary["sale_count"]
    excluded = summary["excluded_count"]

    if count == 0:
        return {
            "count": 0,
            "mean": 0,
            "median": 0,
            "excluded": excluded,
        }

    # Find the middle one or two sorted prices.
    middle_rows = 1 if count % 2 else 2
    offset = (count - 1) // 2

    median = db.execute(
        f"""
        SELECT AVG(price) AS median_price
        FROM (
            SELECT price
            FROM sales
            WHERE {where} AND not_full_market_price = 0
            ORDER BY price
            LIMIT ? OFFSET ?
        )
        """,
        params + [middle_rows, offset],
    ).fetchone()["median_price"]

    return {
        "count": count,
        "mean": summary["mean_price"],
        "median": median,
        "excluded": excluded,
    }

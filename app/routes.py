from flask import Blueprint, Response, render_template, request

from .charts import median_price_by_year, render_trend_chart
from .commentary import generate_commentary
from .queries import (
    _app_cache,
    get_counties,
    get_county_comparison,
    get_property_types,
    get_sales_page,
    resolve_county,
    get_aggregate_stats,
)

bp = Blueprint("main", __name__)

# The register covers 1 January 2010 onwards. Anything outside a sane window
# is treated as a typo and ignored rather than returning a server error.
MIN_YEAR = 2010
MAX_YEAR = 2100


def _int_arg(name, minimum=None, maximum=None):
    """Read one query parameter as an int, or None if it is missing or unusable.

    Returning None means "no filter", which is how an invalid or out-of-range
    value falls back to a sensible default instead of raising.
    """
    raw = request.args.get(name, "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    if minimum is not None and value < minimum:
        return None
    if maximum is not None and value > maximum:
        return None
    return value


def _str_arg(name):
    """Read one query parameter as a trimmed string, or None if it is blank."""
    value = request.args.get(name, "").strip()
    return value or None


def read_filters():
    """Build the cleaned filter dict from the query string."""
    year_from = _int_arg("year_from", MIN_YEAR, MAX_YEAR)
    year_to = _int_arg("year_to", MIN_YEAR, MAX_YEAR)
    price_min = _int_arg("price_min", 0)
    price_max = _int_arg("price_max", 0)

    # A reversed range is a typo, not a request for zero results, so swap it.
    if year_from and year_to and year_from > year_to:
        year_from, year_to = year_to, year_from
    if price_min is not None and price_max is not None and price_min > price_max:
        price_min, price_max = price_max, price_min

    filters = {
        "county": _str_arg("county"),
        "year_from": year_from,
        "year_to": year_to,
        "price_min": price_min,
        "price_max": price_max,
        "property_type": _str_arg("property_type"),
    }

    # Drop the empties so the dict can be splatted straight into url_for()
    # when building pagination links.
    return {k: v for k, v in filters.items() if v is not None}


@bp.route("/")
def index():
    page = _int_arg("page", 1) or 1
    filters = read_filters()

    sales, page, total_pages, total, excluded = get_sales_page(page, filters)
    stats = get_aggregate_stats(filters)

    summary = {
        "count": stats["count"],
        "mean": stats["mean"],
        "median": stats["median"],
        "excluded": stats["excluded"],
        "county": filters.get("county"),
        "year_from": filters.get("year_from"),
        "year_to": filters.get("year_to"),
    }
    try:
        commentary = generate_commentary(summary)
    except Exception:
        commentary = None

    return render_template(
        "index.html",
        sales=sales,
        page=page,
        total_pages=total_pages,
        total=total,
        excluded=excluded,
        filters=filters,
        counties=get_counties(),
        property_types=get_property_types(),
        mean=stats["mean"],
        median=stats["median"],
        commentary=commentary,
    )


@bp.route("/compare")
def compare():
    """Compare median price per year for two counties side by side."""
    raw_a = _str_arg("county_a")
    raw_b = _str_arg("county_b")

    year_from = _int_arg("year_from", MIN_YEAR, MAX_YEAR)
    year_to = _int_arg("year_to", MIN_YEAR, MAX_YEAR)
    if year_from and year_to and year_from > year_to:
        year_from, year_to = year_to, year_from

    county_a = resolve_county(raw_a)
    county_b = resolve_county(raw_b)

    rows = []
    message = None

    if not raw_a or not raw_b:
        message = "Pick two counties to compare."
    elif county_a is None or county_b is None:
        unknown = [
            raw for raw, resolved in ((raw_a, county_a), (raw_b, county_b))
            if resolved is None
        ]
        message = (
            "Not a county in the register: "
            + ", ".join(unknown)
            + "."
        )
    elif county_a == county_b:
        message = (
            f"Pick two different counties. Comparing {county_a} with itself "
            "would not tell you anything."
        )
    else:
        rows = get_county_comparison(county_a, county_b, year_from, year_to)
        if not rows:
            message = (
                f"No years where both {county_a} and {county_b} have sales "
                "in that range."
            )

    return render_template(
        "compare.html",
        rows=rows,
        message=message,
        county_a=county_a or raw_a,
        county_b=county_b or raw_b,
        year_from=year_from,
        year_to=year_to,
        counties=get_counties(),
        filters=read_filters(),
        property_types=get_property_types(),
        sales=[],
        page=1,
        total_pages=1,
        total=0,
        excluded=0,
    )


@bp.route("/chart/trend.png")
def trend_chart():
    filters = read_filters()
    label = filters.get("county", "All counties")

    def draw():
        return render_trend_chart(
            {label: median_price_by_year(filters)},
            f"Median sale price per year: {label}",
        )

    # The unfiltered chart is what every visitor to the home page loads first,
    # and it took 2.62 s on the live server. It only changes when the data is
    # reloaded, so draw it once per worker. Filtered charts are still drawn
    # fresh, since there are too many combinations to keep.
    if filters:
        png = draw()
    else:
        cache = _app_cache()
        if "trend_all" not in cache:
            cache["trend_all"] = draw()
        png = cache["trend_all"]
    return Response(png, mimetype="image/png")


@bp.route("/chart/compare.png")
def compare_chart():
    filters = read_filters()
    filters.pop("county", None)

    counties = []
    for raw in (_str_arg("county_a"), _str_arg("county_b")):
        county = resolve_county(raw)
        if county and county not in counties:
            counties.append(county)

    series = {
        county: median_price_by_year({**filters, "county": county})
        for county in counties
    }
    png = render_trend_chart(
        series,
        "Median sale price per year: " + " vs ".join(counties),
    )
    return Response(png, mimetype="image/png")


@bp.route("/health")
def health():
    return {"status": "ok"}
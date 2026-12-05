"""The dropdown lists and the unfiltered chart are built once per app, then reused.

Measured on the live server on 4 December, the two DISTINCT queries behind the
dropdowns were 63% of the home page's 4.47 s, and the unfiltered chart took
2.62 s. These tests check the cached values are reused, and that a new app
(which is what a reload after a deploy gives) starts fresh.
"""
import sqlite3
from pathlib import Path

import pytest

from app import create_app
from app.queries import get_counties, get_property_types

SCHEMA = Path(__file__).resolve().parents[1] / "scripts" / "schema.sql"
INSERT = (
    "INSERT INTO sales (date_of_sale, address, county, price, "
    "not_full_market_price, description_of_property) VALUES (?, ?, ?, ?, ?, ?)"
)


def _make_app(db_path):
    app = create_app("testing")
    app.config["DATABASE"] = str(db_path)
    return app


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "cache.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA.read_text())
    conn.executemany(INSERT, [
        ("2024-01-01", "1 Test St", "Cork", 100000, 0, "Apartment"),
        ("2024-02-01", "2 Test St", "Dublin", 200000, 0, "Second-Hand Dwelling house /Apartment"),
        ("2023-02-01", "3 Test St", "Dublin", 150000, 0, "Apartment"),
    ])
    conn.commit()
    conn.close()
    return path


def _add_row(db_path, county, description):
    conn = sqlite3.connect(db_path)
    conn.execute(INSERT, ("2024-06-01", "9 New St", county, 123000, 0, description))
    conn.commit()
    conn.close()


def test_lists_are_reused_within_one_app(db_path):
    app = _make_app(db_path)
    with app.app_context():
        assert get_counties() == ["Cork", "Dublin"]
        assert get_property_types() == ["Apartment", "Second-Hand Dwelling house /Apartment"]

    _add_row(db_path, "Galway", "New Dwelling house /Apartment")

    with app.app_context():
        # Same app: the cached lists come back, the database is not asked again.
        assert get_counties() == ["Cork", "Dublin"]
        assert "New Dwelling house /Apartment" not in get_property_types()


def test_new_app_reads_the_lists_again(db_path):
    with _make_app(db_path).app_context():
        get_counties()
    _add_row(db_path, "Galway", "New Dwelling house /Apartment")

    # A reload after a deploy is a new app, so it picks up the new data.
    with _make_app(db_path).app_context():
        assert "Galway" in get_counties()
        assert "New Dwelling house /Apartment" in get_property_types()


def test_caller_cannot_change_the_cached_list(db_path):
    app = _make_app(db_path)
    with app.app_context():
        get_counties().append("Atlantis")
        assert "Atlantis" not in get_counties()


def test_unfiltered_chart_is_drawn_once(db_path, monkeypatch):
    import app.routes as routes

    calls = []
    real = routes.render_trend_chart

    def counting(series, title):
        calls.append(title)
        return real(series, title)

    monkeypatch.setattr(routes, "render_trend_chart", counting)
    client = _make_app(db_path).test_client()

    first = client.get("/chart/trend.png")
    second = client.get("/chart/trend.png")

    assert first.status_code == second.status_code == 200
    assert first.data == second.data
    assert len(calls) == 1


def test_filtered_chart_is_still_drawn_each_time(db_path, monkeypatch):
    import app.routes as routes

    calls = []
    real = routes.render_trend_chart

    def counting(series, title):
        calls.append(title)
        return real(series, title)

    monkeypatch.setattr(routes, "render_trend_chart", counting)
    client = _make_app(db_path).test_client()

    client.get("/chart/trend.png?county=Cork")
    client.get("/chart/trend.png?county=Cork")

    assert len(calls) == 2

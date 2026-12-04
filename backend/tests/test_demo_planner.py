import sqlite3
from datetime import date

import pytest

from app.agent.demo_data import DEMO_QUESTIONS, plan_demo_query
from app.agent.sql import validate_select_sql


def test_demo_has_recruiter_friendly_question_set() -> None:
    assert 8 <= len(DEMO_QUESTIONS) <= 10


def test_demo_planner_maps_region_followup() -> None:
    previous = plan_demo_query(DEMO_QUESTIONS[0])
    plan = plan_demo_query("Now group it by region", {"last_question": DEMO_QUESTIONS[0], "last_sql": previous["sql"] + " LIMIT 200"})
    assert plan["matched"]
    assert "regions" in plan["sql"]
    assert plan["chart"] == "bar"
    assert "2026-01-01" in plan["sql"]


def test_demo_planner_returns_select_sql() -> None:
    plan = plan_demo_query("Which products generated the most revenue?")
    assert plan["sql"].strip().lower().startswith("select")


@pytest.mark.parametrize("question", DEMO_QUESTIONS)
def test_all_listed_demo_questions_produce_valid_sql(question):
    plan = plan_demo_query(question)
    assert plan["matched"]
    assert validate_select_sql(plan["sql"], dialect="sqlite").ok


@pytest.mark.parametrize("question", [
    "Show revenue by moon phase on Mars", "What is total revenue by month in 2025?",
    "Show revenue by region for only North", "How many orders are cancelled?",
    "Show products with unit price over 1000", "Show only last month", "Plot this as a bar chart",
])
def test_unsupported_demo_questions_never_run_an_unrelated_template(question):
    plan = plan_demo_query(question)
    assert not plan["matched"]
    assert plan["sql"] is None
    assert plan["error"]


def test_chart_followup_keeps_exact_reviewed_sql():
    sql = "SELECT 'custom' AS segment, 42 AS edited_value LIMIT 1"
    plan = plan_demo_query("Plot this as a bar chart", {"last_question": "Custom question", "last_sql": sql})
    assert plan["matched"]
    assert plan["sql"] == sql
    assert plan["chart"] == "bar"


def test_data_followup_does_not_discard_reviewer_edits():
    previous = plan_demo_query("Show revenue by region")
    plan = plan_demo_query("Now group it by region", {
        "last_question": "Show revenue by region", "last_sql": previous["sql"].replace("'paid'", "'pending'"),
    })
    assert not plan["matched"]
    assert plan["sql"] is None


def test_last_month_is_previous_calendar_month_and_preserves_followup_dimension():
    plan = plan_demo_query("Show last month revenue by region", today=date(2027, 1, 12))
    assert "2026-12-01" in plan["sql"]
    assert "2027-01-01" in plan["sql"]
    previous = plan_demo_query("Which products generated the most revenue?")
    followup = plan_demo_query("Show only last month", {
        "last_question": "Which products generated the most revenue?", "last_sql": previous["sql"],
    }, today=date(2026, 12, 4))
    assert followup["matched"]
    assert "2026-11-01" in followup["sql"]
    assert "products" in followup["sql"]
    assert "regions" not in followup["sql"]


def test_monthly_2026_query_excludes_other_years():
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE orders (id INTEGER, order_date TEXT)")
        connection.execute("CREATE TABLE payments (order_id INTEGER, amount REAL, status TEXT)")
        connection.executemany("INSERT INTO orders VALUES (?, ?)", [(1, "2025-01-01"), (2, "2026-01-01")])
        connection.executemany("INSERT INTO payments VALUES (?, ?, ?)", [(1, 100, "paid"), (2, 50, "paid")])
        rows = connection.execute(plan_demo_query(DEMO_QUESTIONS[0])["sql"]).fetchall()
    assert rows == [("2026-01", 50)]


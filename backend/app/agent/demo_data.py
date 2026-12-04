import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import sqlglot


DEMO_SQL: Dict[str, Dict[str, str]] = {
    "monthly_revenue": {
        "question": "What is total revenue by month in 2026?",
        "chart": "line",
        "sql": """
SELECT
  substr(CAST(o.order_date AS TEXT), 1, 7) AS month,
  ROUND(SUM(p.amount), 2) AS revenue
FROM orders o
JOIN payments p ON p.order_id = o.id
WHERE p.status = 'paid'
  AND o.order_date >= '2026-01-01'
  AND o.order_date < '2027-01-01'
GROUP BY substr(CAST(o.order_date AS TEXT), 1, 7)
ORDER BY month
""",
    },
    "top_products": {
        "question": "Which products generated the most revenue?",
        "chart": "bar",
        "sql": """
SELECT
  pr.name AS product,
  pr.category,
  ROUND(SUM(p.amount), 2) AS revenue
FROM orders o
JOIN products pr ON pr.id = o.product_id
JOIN payments p ON p.order_id = o.id
WHERE p.status = 'paid'
GROUP BY pr.name, pr.category
ORDER BY revenue DESC
LIMIT 5
""",
    },
    "revenue_by_region": {
        "question": "Show revenue by region.",
        "chart": "bar",
        "sql": """
SELECT
  r.name AS region,
  ROUND(SUM(p.amount), 2) AS revenue
FROM orders o
JOIN customers c ON c.id = o.customer_id
JOIN regions r ON r.id = c.region_id
JOIN payments p ON p.order_id = o.id
WHERE p.status = 'paid'
GROUP BY r.name
ORDER BY revenue DESC
""",
    },
    "segment_aov": {
        "question": "What is average order value by customer segment?",
        "chart": "bar",
        "sql": """
SELECT
  c.segment,
  ROUND(AVG(o.total_amount), 2) AS average_order_value,
  COUNT(o.id) AS orders
FROM orders o
JOIN customers c ON c.id = o.customer_id
WHERE o.status <> 'cancelled'
GROUP BY c.segment
ORDER BY average_order_value DESC
""",
    },
    "unpaid_orders": {
        "question": "Which customers have pending or failed payments?",
        "chart": "table",
        "sql": """
SELECT
  c.name AS customer,
  c.segment,
  r.name AS region,
  COUNT(o.id) AS open_orders,
  ROUND(SUM(p.amount), 2) AS outstanding_amount
FROM orders o
JOIN customers c ON c.id = o.customer_id
JOIN regions r ON r.id = c.region_id
JOIN payments p ON p.order_id = o.id
WHERE p.status IN ('pending', 'failed')
GROUP BY c.name, c.segment, r.name
ORDER BY outstanding_amount DESC
""",
    },
    "category_margin": {
        "question": "Which product categories produce the highest gross margin?",
        "chart": "bar",
        "sql": """
SELECT
  pr.category,
  ROUND(SUM(p.amount * pr.margin_percent / 100.0), 2) AS estimated_gross_margin,
  ROUND(SUM(p.amount), 2) AS revenue
FROM orders o
JOIN products pr ON pr.id = o.product_id
JOIN payments p ON p.order_id = o.id
WHERE p.status = 'paid'
GROUP BY pr.category
ORDER BY estimated_gross_margin DESC
""",
    },
    "payment_methods": {
        "question": "Break down revenue by payment method.",
        "chart": "pie",
        "sql": """
SELECT
  p.method,
  ROUND(SUM(p.amount), 2) AS revenue,
  COUNT(*) AS payments
FROM payments p
WHERE p.status = 'paid'
GROUP BY p.method
ORDER BY revenue DESC
""",
    },
    "last_month_region": {
        "question": "Show last month revenue by region.",
        "chart": "bar",
        "sql": """
SELECT
  r.name AS region,
  ROUND(SUM(p.amount), 2) AS revenue
FROM orders o
JOIN customers c ON c.id = o.customer_id
JOIN regions r ON r.id = c.region_id
JOIN payments p ON p.order_id = o.id
WHERE p.status = 'paid'
  AND o.order_date >= '{{last_month_start}}'
  AND o.order_date < '{{this_month_start}}'
GROUP BY r.name
ORDER BY revenue DESC
""",
    },
    "repeat_customers": {
        "question": "Who are our repeat customers by total spend?",
        "chart": "bar",
        "sql": """
SELECT
  c.name AS customer,
  COUNT(o.id) AS orders,
  ROUND(SUM(p.amount), 2) AS total_spend
FROM customers c
JOIN orders o ON o.customer_id = c.id
JOIN payments p ON p.order_id = o.id
WHERE p.status = 'paid'
GROUP BY c.name
HAVING COUNT(o.id) > 1
ORDER BY total_spend DESC
LIMIT 10
""",
    },
    "sales_managers": {
        "question": "Which sales managers own the most revenue?",
        "chart": "bar",
        "sql": """
SELECT
  r.sales_manager,
  r.name AS region,
  ROUND(SUM(p.amount), 2) AS revenue
FROM regions r
JOIN customers c ON c.region_id = r.id
JOIN orders o ON o.customer_id = c.id
JOIN payments p ON p.order_id = o.id
WHERE p.status = 'paid'
GROUP BY r.sales_manager, r.name
ORDER BY revenue DESC
""",
    },
}


DEMO_QUESTIONS = [item["question"] for item in DEMO_SQL.values()]


DEMO_ALIASES = {
    "monthly_revenue": ["show monthly revenue in 2026", "show total revenue by month in 2026", "revenue by month in 2026"],
    "top_products": ["top products by revenue", "show top products by revenue", "show revenue by product"],
    "revenue_by_region": ["revenue by region", "show total revenue by region", "what is total revenue by region", "create a table of revenue by region"],
    "segment_aov": ["show average order value by customer segment", "average order value by customer segment"],
    "unpaid_orders": ["show customers with pending or failed payments", "customers with pending or failed payments"],
    "category_margin": ["show gross margin by product category", "gross margin by product category"],
    "payment_methods": ["show revenue by payment method", "revenue by payment method"],
    "last_month_region": ["show last month revenue by region", "last month revenue by region"],
    "repeat_customers": ["show repeat customers by total spend", "repeat customers by total spend"],
    "sales_managers": ["show revenue by sales manager", "revenue by sales manager"],
}


def normalize_question(question: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", question.lower()))


def plan_demo_query(
    question: str, memory: Optional[Dict[str, Any]] = None, today: Optional[date] = None
) -> Dict[str, Any]:
    normalized = normalize_question(question)
    today = today or datetime.now(timezone.utc).date()
    this_month = today.replace(day=1)
    last_month = (this_month - timedelta(days=1)).replace(day=1)
    memory = memory or {}

    def matched(key: str) -> Dict[str, Any]:
        item = DEMO_SQL[key]
        sql = item["sql"].replace("{{last_month_start}}", last_month.isoformat())
        sql = sql.replace("{{this_month_start}}", this_month.isoformat())
        chart = "table" if normalized.startswith("create a table of ") else item["chart"]
        return {**item, "sql": sql, "chart": chart, "key": key, "matched": True, "match_score": 1.0}

    chart = re.fullmatch(r"(?:plot|show|display)(?: this| it)?(?: as)?(?: a)? (bar|line|pie) chart", normalized)
    if chart and memory.get("last_sql"):
        return {"sql": memory["last_sql"], "chart": chart.group(1), "key": "followup_chart", "matched": True, "match_score": 1.0}

    # Demo mode supports known requests, never a low-similarity guess which can
    # silently ignore filters, years, or dimensions in the user's question.
    for key, item in DEMO_SQL.items():
        aliases = [item["question"], *DEMO_ALIASES.get(key, [])]
        if normalized in {normalize_question(alias) for alias in aliases}:
            return matched(key)

    group_region = normalized in {"now group it by region", "group it by region", "now group by region"}
    filter_month = normalized in {"show only last month", "now show only last month", "filter to last month"}
    if (group_region or filter_month) and memory.get("last_sql") and memory.get("last_question"):
        previous = plan_demo_query(memory["last_question"], today=today)
        if previous["matched"]:
            try:
                reviewed = sqlglot.parse_one(memory["last_sql"])
                expected = sqlglot.parse_one(previous["sql"])
                reviewed.set("limit", None)
                expected.set("limit", None)
                if reviewed == expected:
                    if group_region and previous["key"] in {
                        "monthly_revenue", "top_products", "revenue_by_region", "last_month_region", "sales_managers"
                    }:
                        plan = matched("revenue_by_region")
                        tree = sqlglot.parse_one(plan["sql"])
                        tree.set("where", reviewed.args.get("where"))
                        return {**plan, "sql": tree.sql()}
                    if filter_month:
                        date_column = "p.payment_date" if previous["key"] == "payment_methods" else "o.order_date"
                        filtered = sqlglot.parse_one(previous["sql"]).where(
                            f"{date_column} >= '{last_month.isoformat()}' AND {date_column} < '{this_month.isoformat()}'"
                        )
                        return {**previous, "sql": filtered.sql(), "key": "followup_last_month"}
            except (ValueError, sqlglot.errors.SqlglotError):
                pass
    return {
        "sql": None,
        "chart": "table",
        "key": None,
        "matched": False,
        "match_score": 0.0,
        "error": "Demo mode cannot reliably answer this request. Choose a listed demo question, edit its SQL, or enable an LLM provider. Chart-only follow-ups require a previously completed query.",
    }


import base64
import json
import math

import pytest

from app.agent.visualization import generate_matplotlib_png, generate_plotly_json


@pytest.mark.parametrize("rows, hint", [
    ([], None), ([{"month": "2026-01", "status": "paid"}], "line"),
    ([{"region": "North", "value": None}], "bar"),
    ([{"region": "North", "value": 1}, {"region": "South", "value": "unknown"}], "bar"),
    ([{"region": "North", "value": True}], "pie"),
])
def test_unplottable_results_remain_tables(rows, hint):
    assert generate_plotly_json(rows, "Results", hint)["data"] == []
    assert generate_matplotlib_png(rows, hint) is None


def test_chart_uses_requested_metric_not_first_numeric_column():
    rows = [{"customer": f"Customer {index}", "orders": 2, "total_spend": index * 100} for index in range(1, 11)]
    chart = generate_plotly_json(rows, "Who are our repeat customers by total spend?")
    assert chart["chart_type"] == "bar"
    assert chart["data"][0]["name"] == "total_spend"
    assert list(chart["data"][0]["y"]) == list(range(100, 1100, 100))


def test_null_and_nonfinite_values_are_gaps_and_json_serializable():
    rows = [{"month": f"2026-0{i}", "revenue": value} for i, value in enumerate([10, None, float("nan"), float("inf")], 1)]
    chart = generate_plotly_json(rows, "Revenue by month")
    assert list(chart["data"][0]["y"]) == [10, None, None, None]
    json.dumps(chart, allow_nan=False)


@pytest.mark.parametrize("values", [[-1, 2], [0, 0], [None, None]])
def test_invalid_pie_values_do_not_generate_misleading_charts(values):
    rows = [{"label": str(index), "value": value} for index, value in enumerate(values)]
    assert generate_plotly_json(rows, "Pie chart", "pie")["data"] == []
    assert generate_matplotlib_png(rows, "pie") is None


def test_png_is_real_image_and_does_not_turn_null_into_zero(monkeypatch):
    from matplotlib.axes import Axes

    observed = []
    original = Axes.bar

    def capture(self, x, height, *args, **kwargs):
        observed.extend(height)
        return original(self, x, height, *args, **kwargs)

    monkeypatch.setattr(Axes, "bar", capture)
    rows = [{"customer": "A", "orders": 1, "total_spend": 100}, {"customer": "B", "orders": 2, "total_spend": None}]
    png = generate_matplotlib_png(rows, "bar", "Total spend by customer")
    assert png and base64.b64decode(png).startswith(b"\x89PNG\r\n\x1a\n")
    assert observed[0] == 100
    assert math.isnan(observed[1])


def test_explicit_chart_followup_changes_chart_type():
    rows = [{"month": "2026-01", "revenue": 10}, {"month": "2026-02", "revenue": 20}]
    assert generate_plotly_json(rows, "Plot this as a bar chart")["chart_type"] == "bar"


def test_single_numeric_column_uses_row_positions_even_when_named_row():
    chart = generate_plotly_json([{"Row": 42}, {"Row": 99}], "Results")
    assert list(chart["data"][0]["x"]) == ["1", "2"]
    assert list(chart["data"][0]["y"]) == [42, 99]


def test_presentation_table_request_does_not_create_a_chart():
    rows = [{"region": "North", "revenue": 100}]
    question = "Create a table of revenue by region"
    assert generate_plotly_json(rows, question)["data"] == []
    assert generate_matplotlib_png(rows, question=question) is None

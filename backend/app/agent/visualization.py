import base64
import io
import math
import re
from decimal import Decimal
from typing import Any, Dict, List, Optional


def _is_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, ValueError):
        return False


def _is_missing(value: Any) -> bool:
    return value is None or (isinstance(value, (float, Decimal)) and not _is_number(value))


def chart_hint_from_question(question: str) -> Optional[str]:
    match = re.search(r"\b(bar|line|pie)\s+chart\b", question, flags=re.IGNORECASE)
    if match:
        return match.group(1).lower()
    if re.search(r"\b(?:as a|as|in a) table\b|\b(?:create|make|show)(?: a)? table (?:of|showing|for)\b", question, flags=re.IGNORECASE):
        return "table"
    return None


def _numeric_columns(rows: List[Dict[str, Any]]) -> List[str]:
    columns = list(dict.fromkeys(column for row in rows for column in row))
    return [
        column for column in columns
        if any(_is_number(row.get(column)) for row in rows)
        and all(_is_number(row.get(column)) or _is_missing(row.get(column)) for row in rows)
    ]


def infer_chart_type(rows: List[Dict[str, Any]], hint: Optional[str] = None) -> str:
    if not rows or not _numeric_columns(rows) or hint == "table":
        return "table"
    if hint in {"bar", "line", "pie"}:
        return hint
    columns = list(rows[0])
    if len(columns) >= 2 and any(word in columns[0].lower() for word in ["month", "date"]):
        return "line"
    return "bar" if len(rows) <= 30 else "table"


def _chart_data(rows: List[Dict[str, Any]], hint: Optional[str], question: str = "") -> Optional[Dict[str, Any]]:
    chart_type = infer_chart_type(rows, hint or chart_hint_from_question(question))
    if chart_type == "table":
        return None
    numeric = _numeric_columns(rows)
    columns = list(dict.fromkeys(column for row in rows for column in row))
    question_terms = {term.rstrip("s") for term in re.findall(r"[a-z]+", question.lower())}

    def relevance(column: str) -> int:
        return len(question_terms & {term.rstrip("s") for term in re.findall(r"[a-z]+", column.lower())})

    # Prefer the requested metric when a count precedes it, e.g. orders,total_spend.
    y_col = max(numeric, key=relevance)
    categories = [column for column in columns if column not in numeric and any(row.get(column) is not None for row in rows)]
    if categories:
        x_col = categories[0]
    elif len(numeric) > 1:
        if not relevance(y_col):
            y_col = numeric[-1]
        x_col = next(column for column in numeric if column != y_col)
    else:
        x_col = "Row"

    def label(value: Any) -> Any:
        if _is_missing(value):
            return None
        if _is_number(value):
            return float(value) if isinstance(value, Decimal) else value
        return str(value)

    use_row_numbers = not categories and len(numeric) == 1
    x = [str(index + 1) if use_row_numbers else label(row.get(x_col)) for index, row in enumerate(rows)]
    y = [float(row[y_col]) if _is_number(row.get(y_col)) else None for row in rows]
    if chart_type == "pie":
        pairs = [(x_value, y_value) for x_value, y_value in zip(x, y) if y_value is not None]
        if not pairs or any(y_value < 0 for _, y_value in pairs):
            return None
        total = sum(y_value for _, y_value in pairs)
        if not math.isfinite(total) or total <= 0:
            return None
        x, y = [pair[0] for pair in pairs], [pair[1] for pair in pairs]
    return {"type": chart_type, "x_col": x_col, "y_col": y_col, "x": x, "y": y}


def _table_chart(message: str = "No chart generated for this result shape.") -> Dict[str, Any]:
    return {
        "data": [],
        "layout": {"title": "Table result", "annotations": [{"text": message, "showarrow": False}]},
        "chart_type": "table",
    }


def generate_plotly_json(rows: List[Dict[str, Any]], question: str, hint: Optional[str] = None) -> Dict[str, Any]:
    data = _chart_data(rows, hint, question)
    if data is None:
        return _table_chart()
    try:
        import plotly.graph_objects as go

        if data["type"] == "line":
            trace = go.Scatter(x=data["x"], y=data["y"], mode="lines+markers", name=data["y_col"])
        elif data["type"] == "pie":
            trace = go.Pie(labels=data["x"], values=data["y"], hole=0.35)
        else:
            trace = go.Bar(x=data["x"], y=data["y"], marker_color="#2563eb", name=data["y_col"])
        fig = go.Figure(data=[trace])
        fig.update_layout(
            title=question, template="plotly_white", margin={"l": 32, "r": 24, "t": 56, "b": 48},
            xaxis_title=data["x_col"] if data["type"] != "pie" else None,
            yaxis_title=data["y_col"] if data["type"] != "pie" else None,
        )
        payload = fig.to_plotly_json()
        payload["chart_type"] = data["type"]
        return payload
    except Exception:
        return _table_chart("Chart unavailable. The query results are still available in the table.")


def generate_matplotlib_png(
    rows: List[Dict[str, Any]], hint: Optional[str] = None, question: str = ""
) -> Optional[str]:
    data = _chart_data(rows, hint, question)
    if data is None:
        return None
    fig = None
    try:
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        from matplotlib.figure import Figure

        # Separate Figure objects avoid pyplot's shared figure state across requests.
        fig = Figure(figsize=(9, 4.8))
        FigureCanvasAgg(fig)
        ax = fig.subplots()
        x = [str(value) if value is not None else "NULL" for value in data["x"]]
        y = [value if value is not None else float("nan") for value in data["y"]]
        if data["type"] == "line":
            ax.plot(x, y, marker="o", color="#2563eb")
        elif data["type"] == "pie":
            ax.pie(y, labels=x, autopct="%1.1f%%")
        else:
            ax.bar(x, y, color="#2563eb")
        if data["type"] != "pie":
            ax.set_xlabel(data["x_col"])
            ax.set_ylabel(data["y_col"])
            ax.tick_params(axis="x", rotation=30)
        fig.tight_layout()
        buffer = io.BytesIO()
        fig.savefig(buffer, format="png", dpi=150)
        return base64.b64encode(buffer.getvalue()).decode("ascii")
    except Exception:
        return None
    finally:
        if fig is not None:
            fig.clear()

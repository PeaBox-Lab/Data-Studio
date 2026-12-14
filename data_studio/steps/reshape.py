"""Pivot and unpivot steps.

``pivot`` is the simple single-value DuckDB PIVOT. ``pivot_multi`` promotes
the web Pivot view's conditional-aggregate engine (multiple values, each
with its own aggregation) into a pipeline step by compiling the same SQL.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..engine.duckdb_engine import DuckDBTable
from .registry import StepContext, StepDefinition, StepError, StepParam
from .sql import as_table, q, require_columns, wrap

_PIVOT_AGGREGATES = {
    "sum": "SUM",
    "mean": "AVG",
    "count": "COUNT",
    "min": "MIN",
    "max": "MAX",
}


def _pivot(
    context: StepContext,
    table: DuckDBTable,
    params: Mapping[str, Any],
) -> DuckDBTable:
    index = require_columns(table, params["index"], label="index column")
    column = require_columns(table, (params["columns"],), label="pivot column")[0]
    value = require_columns(table, (params["values"],), label="value column")[0]
    aggregate = _PIVOT_AGGREGATES[params["aggregate"]]
    sql = (
        f"SELECT * FROM (PIVOT {wrap(table)} ON {q(column)} "
        f"USING {aggregate}({q(value)}) "
        f"GROUP BY {', '.join(q(name) for name in index)}) AS _pivot"
    )
    return as_table(context, sql, table, base_schema=table.schema.select(*index))


def _unpivot(
    context: StepContext,
    table: DuckDBTable,
    params: Mapping[str, Any],
) -> DuckDBTable:
    keep = tuple(params["keep"] or ())
    if keep:
        keep = require_columns(table, keep)
    columns = tuple(params["columns"] or ())
    if columns:
        columns = require_columns(table, columns)
    else:
        columns = tuple(name for name in table.schema.names if name not in set(keep))
    if not columns:
        raise StepError("No columns selected to unpivot.")

    name_column = params["name_column"] or "variable"
    value_column = params["value_column"] or "value"
    if name_column == value_column:
        raise StepError("Unpivot name and value columns must differ.")
    for column in (name_column, value_column):
        if column in keep:
            raise StepError(f"Output column {column!r} collides with a kept column.")

    sql = (
        f"SELECT * FROM (UNPIVOT {wrap(table)} ON "
        f"{', '.join(q(column) for column in columns)} "
        f"INTO NAME {q(name_column)} VALUE {q(value_column)}) AS _unpivot"
    )
    return as_table(context, sql, table)


def _pivot_multi(
    context: StepContext,
    table: DuckDBTable,
    params: Mapping[str, Any],
) -> DuckDBTable:
    from ..pivot import PivotError, PivotQuery, PivotValue, build_pivot_sql

    raw_values = params["values"] or ()
    values = []
    for item in raw_values:
        if not isinstance(item, Mapping):
            raise StepError("Each pivot value must be an object with column/function.")
        aggregation = str(item.get("aggregation") or item.get("function") or "sum")
        column = item.get("column")
        if aggregation == "count" and column in (None, "*", ""):
            column = None
        values.append(
            PivotValue(
                column=str(column) if column is not None else None,
                aggregation=aggregation,
                label=item.get("label") or item.get("output"),
            )
        )
    try:
        query = PivotQuery(
            rows=tuple(params["rows"] or ()),
            columns=params["columns"],
            values=tuple(values),
            limit=params["limit"],
        )
        sql, _aliases, _rows, _values, _pivot_values = build_pivot_sql(
            context.engine, table, query
        )
    except PivotError as exc:
        raise StepError(str(exc)) from exc
    return as_table(context, sql, table)


STEPS = (
    StepDefinition(
        name="pivot",
        title="Pivot wider",
        category="reshape",
        description="Turn distinct values of one column into new columns.",
        params=(
            StepParam("index", "columns", description="Columns that identify a row."),
            StepParam("columns", "column", description="Column whose values become headers."),
            StepParam("values", "column", description="Column to aggregate."),
            StepParam(
                "aggregate",
                "enum",
                required=False,
                default="sum",
                choices=tuple(_PIVOT_AGGREGATES),
                description="Aggregate function.",
            ),
        ),
        compile=_pivot,
    ),
    StepDefinition(
        name="unpivot",
        title="Unpivot longer",
        category="reshape",
        description="Turn several columns into name/value pairs.",
        params=(
            StepParam(
                "columns",
                "columns",
                required=False,
                default=(),
                description="Columns to unpivot; all non-kept when empty.",
            ),
            StepParam(
                "keep",
                "columns",
                required=False,
                default=(),
                description="Columns to keep as identifiers.",
            ),
            StepParam(
                "name_column",
                "column",
                required=False,
                default="variable",
                description="Name output column.",
            ),
            StepParam(
                "value_column",
                "column",
                required=False,
                default="value",
                description="Value output column.",
            ),
        ),
        compile=_unpivot,
    ),
    StepDefinition(
        name="pivot_multi",
        title="Pivot with multiple values",
        category="reshape",
        description=(
            "Excel-style pivot: row fields, one pivot column, and several "
            "aggregations side by side (the web Pivot view as a pipeline step)."
        ),
        params=(
            StepParam(
                "rows",
                "columns",
                required=False,
                default=(),
                description="Row fields identifying each output row.",
            ),
            StepParam(
                "columns",
                "column",
                required=False,
                default=None,
                description="Pivot column whose values become headers; omit for totals only.",
            ),
            StepParam(
                "values",
                "aggregations",
                description="Aggregations as {column, function, label?} objects.",
            ),
            StepParam(
                "limit",
                "integer",
                required=False,
                default=None,
                description="Maximum output rows.",
            ),
        ),
        compile=_pivot_multi,
    ),
)

__all__ = ["STEPS"]

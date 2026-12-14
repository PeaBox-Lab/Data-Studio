"""Column and row transformation steps."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from ..engine.duckdb_engine import DuckDBTable
from ..kernel.schema import NUMERIC_TYPES, TableSchema
from .expr import compile_expression
from .registry import StepContext, StepDefinition, StepError, StepParam
from .sql import (
    CAST_TYPES,
    as_table,
    cast_expression,
    literal,
    q,
    replace_column_role,
    require_columns,
    retable,
    sort_clause,
    wrap,
)


def _select(
    context: StepContext,
    table: DuckDBTable,
    params: Mapping[str, Any],
) -> DuckDBTable:
    columns = require_columns(table, params["columns"])
    sql = f"SELECT {', '.join(q(column) for column in columns)} FROM {wrap(table)} AS _src"
    return as_table(context, sql, table, base_schema=table.schema.select(*columns))


def _drop(
    context: StepContext,
    table: DuckDBTable,
    params: Mapping[str, Any],
) -> DuckDBTable:
    drop = set(require_columns(table, params["columns"]))
    remaining = tuple(column for column in table.schema.names if column not in drop)
    if not remaining:
        raise StepError("Dropping these columns would leave the table empty.")
    sql = f"SELECT {', '.join(q(column) for column in remaining)} FROM {wrap(table)} AS _src"
    return as_table(context, sql, table, base_schema=table.schema.select(*remaining))


def _rename(
    context: StepContext,
    table: DuckDBTable,
    params: Mapping[str, Any],
) -> DuckDBTable:
    mapping = params["columns"]
    if not mapping:
        raise StepError("Rename needs at least one column mapping.")
    require_columns(table, tuple(mapping))
    new_names = [str(value).strip() for value in mapping.values()]
    if any(not name for name in new_names):
        raise StepError("New column names must not be empty.")
    final_names = [mapping.get(column, column) for column in table.schema.names]
    lowered = [name.casefold() for name in final_names]
    if len(set(lowered)) != len(lowered):
        raise StepError("Renaming would create duplicate column names.")

    parts = [
        q(column) if column not in mapping else f"{q(column)} AS {q(mapping[column])}"
        for column in table.schema.names
    ]
    renamed_columns = tuple(
        replace(column, name=mapping.get(column.name, column.name))
        for column in table.schema.columns
    )
    schema = TableSchema(columns=renamed_columns, primary_key=())
    sql = f"SELECT {', '.join(parts)} FROM {wrap(table)} AS _src"
    return as_table(context, sql, table, base_schema=schema)


def _cast(
    context: StepContext,
    table: DuckDBTable,
    params: Mapping[str, Any],
) -> DuckDBTable:
    column = params["column"]
    require_columns(table, (column,))
    output = params["output"] or column
    if output != column and output in table.schema:
        raise StepError(f"Output column {output!r} already exists.")
    expression = cast_expression(q(column), params["dtype"], try_cast=params["try_cast"])
    parts = [
        f"{expression} AS {q(output)}" if name == column else q(name) for name in table.schema.names
    ]
    sql = f"SELECT {', '.join(parts)} FROM {wrap(table)} AS _src"
    result = as_table(context, sql, table)
    if output in result.schema:
        result = retable(result, replace_column_role(result.schema, output))
    return result


def _derive(
    context: StepContext,
    table: DuckDBTable,
    params: Mapping[str, Any],
) -> DuckDBTable:
    output = params["column"]
    if output in table.schema and not params["replace"]:
        raise StepError(f"Column {output!r} already exists; set replace=true to overwrite it.")
    expression = compile_expression(params["expression"], table.schema)
    parts = [
        f"{expression} AS {q(output)}" if name == output else q(name)
        for name in table.schema.names
        if name != output or params["replace"]
    ]
    if output not in table.schema:
        parts.append(f"{expression} AS {q(output)}")
    sql = f"SELECT {', '.join(parts)} FROM {wrap(table)} AS _src"
    return as_table(context, sql, table)


def _filter(
    context: StepContext,
    table: DuckDBTable,
    params: Mapping[str, Any],
) -> DuckDBTable:
    expression = compile_expression(params["expression"], table.schema)
    sql = f"SELECT * FROM {wrap(table)} AS _src WHERE {expression}"
    return as_table(context, sql, table)


def _sort(
    context: StepContext,
    table: DuckDBTable,
    params: Mapping[str, Any],
) -> DuckDBTable:
    columns = require_columns(table, params["columns"])
    directions = params.get("directions")
    if directions:
        if isinstance(directions, str):
            directions = [part.strip().lower() for part in directions.split(",") if part.strip()]
        directions = [str(item).strip().lower() for item in directions]
        if len(directions) != len(columns):
            raise StepError(
                "Sort directions must match the number of sort columns "
                f"({len(directions)} given for {len(columns)} columns)."
            )
        invalid = [item for item in directions if item not in ("asc", "desc")]
        if invalid:
            raise StepError(f"Sort directions must be asc/desc, got {invalid!r}.")
        order = " ORDER BY " + ", ".join(
            f"{q(column)} {direction.upper()}"
            for column, direction in zip(columns, directions, strict=True)
        )
    else:
        order = sort_clause(table, columns, descending=params["descending"])
    sql = f"SELECT * FROM {wrap(table)} AS _src{order}"
    return as_table(context, sql, table)


def _bin(
    context: StepContext,
    table: DuckDBTable,
    params: Mapping[str, Any],
) -> DuckDBTable:
    """Bucket a numeric column into labelled intervals (Tableau-style bins)."""

    column = params["column"]
    require_columns(table, (column,))
    if table.schema.column(column).dtype not in NUMERIC_TYPES:
        raise StepError(f"Bin column {column!r} must be numeric.")
    output = params["output"] or f"{column}_bin"
    if output in table.schema:
        raise StepError(f"Output column {output!r} already exists.")
    x = q(column)
    mode = params["mode"]
    label_mode = params["label"]
    bins = int(params["bins"] or 10)
    if bins < 1:
        raise StepError("Bin count must be at least 1.")

    if mode == "width":
        row = context.engine.query_one(
            f"SELECT MIN({x}), MAX({x}) FROM {wrap(table)} AS _range"
        )
        minimum, maximum = row[0], row[1]
        if minimum is None:
            raise StepError(f"Column {column!r} has no numeric values to bin.")
        width_param = params["width"]
        if width_param is not None:
            width = float(width_param)
            if width <= 0:
                raise StepError("Bin width must be greater than 0.")
        elif float(maximum) > float(minimum):
            width = (float(maximum) - float(minimum)) / bins
        else:
            width = 1.0
        start = float(params["start"]) if params["start"] is not None else float(minimum)
        lower = (
            f"(FLOOR(({x} - {literal(start)}) / {literal(width)}) "
            f"* {literal(width)} + {literal(start)})"
        )
        upper = f"({lower} + {literal(width)})"
        number = f"(FLOOR(({x} - {literal(start)}) / {literal(width)}) + 1)"
    else:  # count: equal-count bins via NTILE, boundaries from tile min/max
        lower = f"MIN({x}) OVER (PARTITION BY __ds_tile)"
        upper = f"MAX({x}) OVER (PARTITION BY __ds_tile)"
        number = "__ds_tile"

    if label_mode == "range":
        label_expr = f"CAST({lower} AS VARCHAR) || ' - ' || CAST({upper} AS VARCHAR)"
    elif label_mode == "lower":
        label_expr = lower
    else:
        label_expr = number

    all_columns = ", ".join(q(name) for name in table.schema.names)
    if mode == "count":
        inner = (
            f"SELECT {all_columns}, NTILE({bins}) OVER (ORDER BY {x}) AS __ds_tile "
            f"FROM {wrap(table)} AS _src"
        )
        sql = f"SELECT {all_columns}, {label_expr} AS {q(output)} FROM ({inner}) AS _binned"
    else:
        sql = f"SELECT {all_columns}, {label_expr} AS {q(output)} FROM {wrap(table)} AS _src"
    return as_table(context, sql, table)


def _lookup_column(
    context: StepContext,
    table: DuckDBTable,
    params: Mapping[str, Any],
) -> DuckDBTable:
    """XLOOKUP-style first-match lookup within the same table."""

    key, lookup_key, lookup_value = params["key"], params["lookup_key"], params["lookup_value"]
    for role, name in (("key", key), ("lookup_key", lookup_key), ("lookup_value", lookup_value)):
        if name not in table.schema:
            raise StepError(f"Unknown {role} column {name!r}.")
    output = params["output"] or f"{lookup_value}_lookup"
    if output in table.schema:
        raise StepError(f"Output column {output!r} already exists.")
    subquery = (
        f"(SELECT {q(lookup_value)} FROM {wrap(table)} AS _lk "
        f"WHERE _lk.{q(lookup_key)} IS NOT DISTINCT FROM _src.{q(key)} LIMIT 1)"
    )
    fallback = params["if_not_found"]
    expression = f"COALESCE({subquery}, {literal(fallback)})" if fallback is not None else subquery
    sql = f"SELECT *, {expression} AS {q(output)} FROM {wrap(table)} AS _src"
    return as_table(context, sql, table)


def _conditional_column(
    context: StepContext,
    table: DuckDBTable,
    params: Mapping[str, Any],
) -> DuckDBTable:
    """Power Query's Add Conditional Column: if condition then X else Y."""

    output = params["output"]
    if output in table.schema:
        raise StepError(f"Output column {output!r} already exists.")
    condition = compile_expression(params["condition"], table.schema)
    expression = (
        f"CASE WHEN {condition} THEN {literal(params['then_value'])} "
        f"ELSE {literal(params['else_value'])} END"
    )
    sql = f"SELECT *, {expression} AS {q(output)} FROM {wrap(table)} AS _src"
    return as_table(context, sql, table)


def _add_index(
    context: StepContext,
    table: DuckDBTable,
    params: Mapping[str, Any],
) -> DuckDBTable:
    """Power Query's index column: 1..n row numbers, optionally per group."""

    output = params["output"] or "index"
    if output in table.schema:
        raise StepError(f"Output column {output!r} already exists.")
    start = int(params["start"] or 1)
    partition_by = tuple(params["group_by"] or ())
    if partition_by:
        require_columns(table, partition_by)
    partition = (
        "PARTITION BY " + ", ".join(q(name) for name in partition_by) + " "
        if partition_by
        else ""
    )
    expression = f"(ROW_NUMBER() OVER ({partition}) + {start - 1})"
    sql = f"SELECT *, {expression} AS {q(output)} FROM {wrap(table)} AS _src"
    return as_table(context, sql, table)


def _promote_header(
    context: StepContext,
    table: DuckDBTable,
    params: Mapping[str, Any],
) -> DuckDBTable:
    """Use a data row as the header (Power Query 'Use First Row as Headers')."""

    header_row = int(params["row"] or 1)
    if header_row < 1:
        raise StepError("Header row must be at least 1.")
    rows = context.engine.query(
        f"SELECT * FROM {wrap(table)} AS _src LIMIT {header_row}"
    )
    if len(rows) < header_row:
        raise StepError(f"Table has fewer than {header_row} row(s) to promote.")
    header_values = rows[-1]
    taken: set[str] = set()
    names: list[str] = []
    for position, value in enumerate(header_values):
        base = str(value).strip() if value is not None else ""
        base = base or f"column_{position + 1}"
        candidate = base
        counter = 2
        while candidate.casefold() in taken:
            candidate = f"{base}_{counter}"
            counter += 1
        taken.add(candidate.casefold())
        names.append(candidate)
    select_list = ", ".join(
        f"{q(original)} AS {q(new)}"
        for original, new in zip(table.schema.names, names, strict=True)
    )
    sql = (
        f"SELECT {select_list} FROM ("
        f"SELECT *, ROW_NUMBER() OVER () AS __ds_rn FROM {wrap(table)} AS _src"
        f") AS _numbered WHERE __ds_rn > {header_row}"
    )
    return as_table(context, sql, table)


def _distinct(
    context: StepContext,
    table: DuckDBTable,
    params: Mapping[str, Any],
) -> DuckDBTable:
    columns = params["columns"] or table.schema.names
    columns = require_columns(table, columns)
    sql = f"SELECT DISTINCT {', '.join(q(column) for column in columns)} FROM {wrap(table)} AS _src"
    return as_table(context, sql, table, base_schema=table.schema.select(*columns))


STEPS = (
    StepDefinition(
        name="select",
        title="Select columns",
        category="transform",
        description="Keep only the named columns, in the given order.",
        params=(StepParam("columns", "columns", description="Columns to keep."),),
        compile=_select,
    ),
    StepDefinition(
        name="drop",
        title="Drop columns",
        category="transform",
        description="Remove the named columns.",
        params=(StepParam("columns", "columns", description="Columns to drop."),),
        compile=_drop,
    ),
    StepDefinition(
        name="rename",
        title="Rename columns",
        category="transform",
        description="Rename columns with an old-name to new-name mapping.",
        params=(StepParam("columns", "mapping", description="Mapping of old name to new name."),),
        compile=_rename,
    ),
    StepDefinition(
        name="cast",
        title="Change column type",
        category="transform",
        description="Cast a column to a logical type; try_cast yields nulls instead of failing.",
        params=(
            StepParam("column", "column", description="Column to cast."),
            StepParam("dtype", "enum", choices=CAST_TYPES, description="Target logical type."),
            StepParam(
                "output",
                "column",
                required=False,
                default=None,
                description="Optional output column.",
            ),
            StepParam(
                "try_cast",
                "boolean",
                required=False,
                default=False,
                description="Return null instead of failing.",
            ),
        ),
        compile=_cast,
    ),
    StepDefinition(
        name="derive",
        title="Add calculated column",
        category="transform",
        description="Add or replace a column from a checked expression.",
        params=(
            StepParam("column", "column", description="New column name."),
            StepParam("expression", "expression", description="Expression, e.g. amount * 1.1."),
            StepParam(
                "replace",
                "boolean",
                required=False,
                default=False,
                description="Overwrite an existing column.",
            ),
        ),
        compile=_derive,
    ),
    StepDefinition(
        name="filter",
        title="Filter rows",
        category="transform",
        description="Keep rows where an expression is true.",
        params=(StepParam("expression", "expression", description="Boolean expression."),),
        compile=_filter,
    ),
    StepDefinition(
        name="sort",
        title="Sort rows",
        category="transform",
        description="Order rows by one or more columns.",
        params=(
            StepParam("columns", "columns", description="Sort columns."),
            StepParam(
                "descending",
                "boolean",
                required=False,
                default=False,
                description="Sort descending (all columns).",
            ),
            StepParam(
                "directions",
                "any",
                required=False,
                default=None,
                description="Per-column directions, e.g. ['desc','asc']; overrides descending.",
            ),
        ),
        compile=_sort,
    ),
    StepDefinition(
        name="distinct",
        title="Distinct rows",
        category="transform",
        description="Remove duplicate rows across all or selected columns.",
        params=(
            StepParam(
                "columns",
                "columns",
                required=False,
                default=(),
                description="Columns to compare; all when empty.",
            ),
        ),
        compile=_distinct,
    ),
    StepDefinition(
        name="bin",
        title="Bin numeric column",
        category="transform",
        description="Bucket a numeric column into equal-width or equal-count ranges.",
        params=(
            StepParam("column", "column", description="Numeric column to bin."),
            StepParam(
                "mode",
                "enum",
                required=False,
                default="width",
                choices=("width", "count"),
                description="Equal-width ranges or equal-count bins.",
            ),
            StepParam(
                "width",
                "number",
                required=False,
                default=None,
                description="Bin width for width mode; defaults to (max-min)/bins.",
            ),
            StepParam(
                "bins",
                "integer",
                required=False,
                default=10,
                description="Number of bins when width is omitted.",
            ),
            StepParam(
                "start",
                "number",
                required=False,
                default=None,
                description="First bin edge for width mode; defaults to the minimum.",
            ),
            StepParam(
                "label",
                "enum",
                required=False,
                default="range",
                choices=("range", "lower", "number"),
                description="Show ranges, lower edges, or bin numbers.",
            ),
            StepParam(
                "output", "column", required=False, default=None, description="Output column name."
            ),
        ),
        compile=_bin,
    ),
    StepDefinition(
        name="lookup_column",
        title="Lookup column (XLOOKUP)",
        category="transform",
        description="Fill a new column with the first match of a key within the same table.",
        params=(
            StepParam("key", "column", description="Column whose values you look up."),
            StepParam("lookup_key", "column", description="Key column in the lookup pairs."),
            StepParam("lookup_value", "column", description="Value column to bring back."),
            StepParam(
                "output", "column", required=False, default=None, description="Output column name."
            ),
            StepParam(
                "if_not_found",
                "any",
                required=False,
                default=None,
                description="Value used when there is no match.",
            ),
        ),
        compile=_lookup_column,
    ),
    StepDefinition(
        name="conditional_column",
        title="Conditional column",
        category="transform",
        description="Add a column with one value when a condition holds, another otherwise.",
        params=(
            StepParam("output", "string", description="New column name."),
            StepParam("condition", "expression", description="Boolean expression."),
            StepParam("then_value", "any", description="Value when the condition is true."),
            StepParam("else_value", "any", description="Value when it is false."),
        ),
        compile=_conditional_column,
    ),
    StepDefinition(
        name="add_index",
        title="Add index column",
        category="transform",
        description="Add row numbers 1..n, optionally restarting per group.",
        params=(
            StepParam(
                "output", "column", required=False, default=None, description="Output column name."
            ),
            StepParam(
                "start",
                "integer",
                required=False,
                default=1,
                description="First index value.",
            ),
            StepParam(
                "group_by",
                "columns",
                required=False,
                default=(),
                description="Restart numbering per group.",
            ),
        ),
        compile=_add_index,
    ),
    StepDefinition(
        name="promote_header",
        title="Use row as header",
        category="transform",
        description="Turn the given data row into column names and drop rows above it.",
        params=(
            StepParam(
                "row",
                "integer",
                required=False,
                default=1,
                description="1-based row whose values become headers.",
            ),
        ),
        compile=_promote_header,
    ),
)

__all__ = ["STEPS"]

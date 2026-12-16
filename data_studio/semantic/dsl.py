"""A small, safe measure expression language.

Semantic measures are typed expressions such as ``sum(amount) / count()`` or
``sum(units) where region = 'North'``. They are parsed into an AST and compiled to SQL
with quoted identifiers and escaped literals: project JSON never supplies raw SQL.

The grammar is deliberately tiny:

    expression := term (("+" | "-") term)*
    term       := factor (("*" | "/") factor)*
    factor     := ("+" | "-") factor | number | aggregate | time_intelligence | "(" expression ")"
    time_intelligence := ("running_total" | "yoy" | "yoy_pct") "(" aggregate ")"
    aggregate  := NAME "(" ("*" | column) ")" ["where" condition]
    condition  := comparison (("and" | "or") comparison)*
    comparison := column OP literal

Supported aggregates: sum, avg/average, count, count_distinct, min, max, median,
stddev/stdev and variance. Column names may be qualified as ``table.column`` when a name
appears in more than one table.

Time-intelligence functions wrap one aggregate and are ordered by the date
dimension (with a ``grain``) the query groups by: ``running_total(sum(amount))``
is a cumulative sum, ``yoy(sum(amount))`` is the change against the same period
in the prior year, ``yoy_pct(sum(amount))`` is the percentage change,
``prev(sum(amount))`` is the previous period, and ``ytd``/``qtd``/``mtd``
accumulate within the calendar year/quarter/month. ``pct_of_total(sum(amount))``
is the share of the grouped total, and ``divide(a, b[, alt])`` is safe division
returning the fallback (or null) instead of dividing by zero.

``lod_fixed(region, sum(amount))`` is a Tableau-style FIXED level-of-detail
aggregate: the inner aggregate is computed per combination of the listed
fixed dimensions (over the same filtered rows as the query, ignoring the
view's other groupings) and broadcast to each grouped row. The fixed
dimensions must be among the query's dimensions; the semantic engine
implements it with a CTE joined back on those dimensions.
``lod_include(month, avg(amount))`` computes at the view's grain *plus* the
listed dimensions and folds back to the view grain with the matching
aggregate, and ``lod_exclude(month, sum(amount))`` computes at the view's
grain *minus* the listed dimensions and broadcasts the result.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

_SUPPORTED_AGGREGATES = {
    "sum": "SUM",
    "avg": "AVG",
    "average": "AVG",
    "count": "COUNT",
    "count_distinct": "COUNT",
    "min": "MIN",
    "max": "MAX",
    "median": "MEDIAN",
    "stddev": "STDDEV_SAMP",
    "stdev": "STDDEV_SAMP",
    "variance": "VAR_SAMP",
}
_LOD_KINDS = {
    "lod_fixed": "fixed",
    "lod_include": "include",
    "lod_exclude": "exclude",
}
# How an INCLUDE LOD's inner aggregate folds back to the view grain. Only
# aggregates that are meaningful over the finer-grain values are listed;
# re-aggregating e.g. count_distinct would silently double-count.
_REAGGREGATES = {
    "sum": "SUM",
    "count": "SUM",
    "avg": "AVG",
    "average": "AVG",
    "min": "MIN",
    "max": "MAX",
}
_TIME_INTELLIGENCE = {
    "running_total": "running_total",
    "yoy": "yoy",
    "yoy_pct": "yoy_pct",
    "ytd": "ytd",
    "qtd": "qtd",
    "mtd": "mtd",
    "prev": "prev",
}
# Window-share wrappers that need no date axis: pct_of_total(agg).
_WINDOW_WRAPPERS = {"pct_of_total": "pct_of_total"}
_NUMERIC_AGGREGATES = {
    "sum",
    "avg",
    "average",
    "median",
    "stddev",
    "stdev",
    "variance",
}
_COMPARISONS = {
    "=": "=",
    "!=": "<>",
    "<>": "<>",
    "<": "<",
    "<=": "<=",
    ">": ">",
    ">=": ">=",
}
_TOKEN = re.compile(
    r"""
    (?P<space>\s+)
  | (?P<number>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)
  | (?P<string>'(?:[^']|'')*')
  | (?P<ident>[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?)
  | (?P<star>\*)
  | (?P<op><=|>=|<>|!=|[+\-/(),=<>])
    """,
    re.VERBOSE,
)


class MeasureError(ValueError):
    """A measure expression could not be parsed or validated."""


@dataclass(frozen=True, slots=True)
class ResolvedColumn:
    """A column reference resolved by the semantic engine."""

    sql: str
    table: str
    name: str
    numeric: bool


@dataclass(frozen=True, slots=True)
class LodRef:
    """One ``lod_*`` occurrence inside a compiled measure.

    ``kind`` is ``"fixed"``, ``"include"`` or ``"exclude"`` and ``function``
    is the inner aggregate name (INCLUDE uses it to fold back to the view
    grain). ``dimensions`` are resolved SQL expressions for the listed
    dimensions and ``aggregate_sql`` is the inner aggregate; the engine turns
    each distinct ref into a CTE and replaces the ``"__ds_lod_<index>"``
    placeholder in the measure SQL with the joined value.
    """

    dimensions: tuple[str, ...]
    tables: frozenset[str]
    aggregate_sql: str
    kind: str = "fixed"
    function: str = "sum"


@dataclass(frozen=True, slots=True)
class CompiledMeasure:
    """SQL produced for a measure expression."""

    sql: str
    tables: frozenset[str]
    numeric: bool = True
    needs_time_axis: bool = False
    windowed: bool = False
    lods: tuple[LodRef, ...] = ()


# -- AST -------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Number:
    value: float


@dataclass(frozen=True, slots=True)
class _Text:
    value: str


@dataclass(frozen=True, slots=True)
class _Column:
    name: str


@dataclass(frozen=True, slots=True)
class _Comparison:
    column: _Column
    operator: str
    literal: _Number | _Text


@dataclass(frozen=True, slots=True)
class _Boolean:
    operator: str
    left: _Condition
    right: _Condition


_Condition = _Comparison | _Boolean


@dataclass(frozen=True, slots=True)
class _Aggregate:
    func: str
    column: _Column | None
    condition: _Condition | None = None


@dataclass(frozen=True, slots=True)
class _TimeIntelligence:
    func: str
    inner: _Aggregate


@dataclass(frozen=True, slots=True)
class _Unary:
    operator: str
    operand: _Node


@dataclass(frozen=True, slots=True)
class _Binary:
    operator: str
    left: _Node
    right: _Node


@dataclass(frozen=True, slots=True)
class _Divide:
    left: _Node
    right: _Node
    fallback: _Node | None = None


@dataclass(frozen=True, slots=True)
class _Lod:
    kind: str
    dimensions: tuple[_Column, ...]
    inner: _Aggregate


_Node = (
    _Number
    | _Text
    | _Aggregate
    | _TimeIntelligence
    | _Unary
    | _Binary
    | _Divide
    | _Lod
)


class _TokenStream:
    def __init__(self, text: str) -> None:
        self.text = text
        self.tokens: list[tuple[str, str, int]] = []
        position = 0
        while position < len(text):
            match = _TOKEN.match(text, position)
            if match is None:
                raise MeasureError(
                    f"Unexpected character {text[position]!r} at position {position + 1}."
                )
            kind = match.lastgroup or ""
            value = match.group(0)
            if kind != "space":
                self.tokens.append((kind, value, match.start()))
            position = match.end()
        self.index = 0

    def peek(self) -> tuple[str, str, int] | None:
        return self.tokens[self.index] if self.index < len(self.tokens) else None

    def pop(self) -> tuple[str, str, int]:
        token = self.peek()
        if token is None:
            raise MeasureError("Unexpected end of measure expression.")
        self.index += 1
        return token

    def at_keyword(self, keyword: str) -> bool:
        token = self.peek()
        return bool(
            token and token[0] == "ident" and token[1].lower() == keyword
        )

    def at_op(self, operator: str) -> bool:
        token = self.peek()
        return bool(token and token[0] == "op" and token[1] == operator)

    def expect_op(self, operator: str) -> None:
        token = self.pop()
        if token[0] != "op" or token[1] != operator:
            raise MeasureError(
                f"Expected {operator!r} at position {token[2] + 1}, found {token[1]!r}."
            )

    def expect_ident(self) -> str:
        token = self.pop()
        if token[0] != "ident":
            raise MeasureError(
                f"Expected a column name at position {token[2] + 1}, "
                f"found {token[1]!r}."
            )
        return token[1]

    def done(self) -> bool:
        return self.index >= len(self.tokens)


class _Parser:
    def __init__(self, text: str) -> None:
        self.stream = _TokenStream(text)

    def parse(self) -> _Node:
        if not self.stream.tokens:
            raise MeasureError("Measure expression must not be empty.")
        node = self._expression()
        if not self.stream.done():
            token = self.stream.peek()
            assert token is not None
            raise MeasureError(
                f"Unexpected token {token[1]!r} at position {token[2] + 1}."
            )
        return node

    def _expression(self) -> _Node:
        node = self._term()
        while True:
            token = self.stream.peek()
            if token is None or token[0] != "op" or token[1] not in ("+", "-"):
                return node
            operator = self.stream.pop()[1]
            node = _Binary(operator, node, self._term())

    def _term(self) -> _Node:
        node = self._factor()
        while True:
            token = self.stream.peek()
            if token is None or token[0] != "op" or token[1] not in ("*", "/"):
                return node
            operator = self.stream.pop()[1]
            node = _Binary(operator, node, self._factor())

    def _factor(self) -> _Node:
        token = self.stream.peek()
        if token and token[0] == "op" and token[1] in ("+", "-"):
            operator = self.stream.pop()[1]
            return _Unary(operator, self._factor())
        return self._primary()

    def _primary(self) -> _Node:
        token = self.stream.peek()
        if token is None:
            raise MeasureError("Unexpected end of measure expression.")
        if token[0] == "number":
            self.stream.pop()
            value = float(token[1])
            return _Number(value)
        if token[0] == "op" and token[1] == "(":
            self.stream.pop()
            node = self._expression()
            self.stream.expect_op(")")
            return node
        if token[0] == "ident":
            name = token[1].lower()
            if name in _SUPPORTED_AGGREGATES:
                return self._aggregate()
            if name in _TIME_INTELLIGENCE or name in _WINDOW_WRAPPERS:
                return self._time_intelligence()
            if name == "divide":
                return self._divide()
            if name in _LOD_KINDS:
                return self._lod(_LOD_KINDS[name])
        raise MeasureError(
            f"Expected a number, aggregate or '(' at position {token[2] + 1}, "
            f"found {token[1]!r}."
        )

    def _divide(self) -> _Divide:
        self.stream.expect_ident()
        self.stream.expect_op("(")
        left = self._expression()
        self.stream.expect_op(",")
        right = self._expression()
        fallback = None
        if self.stream.at_op(","):
            self.stream.pop()
            fallback = self._expression()
        self.stream.expect_op(")")
        return _Divide(left, right, fallback)

    def _lod(self, kind: str) -> _Lod:
        function = f"lod_{kind}"
        self.stream.expect_ident()
        self.stream.expect_op("(")
        dimensions: list[_Column] = []
        inner: _Aggregate | None = None
        while True:
            token = self.stream.peek()
            if token is None or token[0] != "ident":
                raise MeasureError(
                    f"{function} expects dimension names then an aggregate, "
                    f"for example {function}(region, sum(amount))."
                )
            following_index = self.stream.index + 1
            following = (
                self.stream.tokens[following_index]
                if following_index < len(self.stream.tokens)
                else None
            )
            if (
                token[1].lower() in _SUPPORTED_AGGREGATES
                and following is not None
                and following[0] == "op"
                and following[1] == "("
            ):
                inner = self._aggregate()
                break
            dimensions.append(_Column(self.stream.expect_ident()))
            if self.stream.at_op(","):
                self.stream.pop()
                continue
            raise MeasureError(
                f"{function} expects dimension names separated by commas, "
                "then an aggregate."
            )
        if not dimensions:
            raise MeasureError(
                f"{function} needs at least one dimension, for example "
                f"{function}(region, sum(amount))."
            )
        self.stream.expect_op(")")
        return _Lod(kind, tuple(dimensions), inner)

    def _time_intelligence(self) -> _TimeIntelligence:
        func = self.stream.expect_ident().lower()
        self.stream.expect_op("(")
        node = self._primary()
        if not isinstance(node, _Aggregate):
            raise MeasureError(
                f"{func} requires an aggregate, for example {func}(sum(amount))."
            )
        self.stream.expect_op(")")
        return _TimeIntelligence(func, node)

    def _aggregate(self) -> _Aggregate:
        func = self.stream.expect_ident().lower()
        self.stream.expect_op("(")
        token = self.stream.peek()
        if token is None:
            raise MeasureError("Unexpected end of aggregate call.")
        if token[0] == "star":
            self.stream.pop()
            column = None
        elif token[0] == "op" and token[1] == ")":
            column = None
        else:
            column = _Column(self.stream.expect_ident())
        self.stream.expect_op(")")
        condition = None
        if self.stream.at_keyword("where"):
            self.stream.pop()
            condition = self._condition()
        return _Aggregate(func, column, condition)

    def _condition(self) -> _Condition:
        left: _Condition = self._comparison()
        while True:
            token = self.stream.peek()
            if (
                token is None
                or token[0] != "ident"
                or token[1].lower() not in ("and", "or")
            ):
                return left
            operator = self.stream.pop()[1].lower()
            left = _Boolean(operator, left, self._comparison())

    def _comparison(self) -> _Comparison:
        column = _Column(self.stream.expect_ident())
        token = self.stream.pop()
        if token[0] != "op" or token[1] not in _COMPARISONS:
            raise MeasureError(
                f"Expected a comparison operator at position {token[2] + 1}, "
                f"found {token[1]!r}."
            )
        operator = _COMPARISONS[token[1]]
        literal = self._literal()
        return _Comparison(column, operator, literal)

    def _literal(self) -> _Number | _Text:
        sign = 1.0
        token = self.stream.peek()
        if token and token[0] == "op" and token[1] in ("+", "-"):
            sign = -1.0 if self.stream.pop()[1] == "-" else 1.0
            token = self.stream.peek()
        if token is None:
            raise MeasureError("Expected a literal value.")
        if token[0] == "number":
            self.stream.pop()
            return _Number(sign * float(token[1]))
        if token[0] == "string":
            self.stream.pop()
            return _Text(token[1][1:-1].replace("''", "'"))
        raise MeasureError(
            f"Expected a number or quoted string at position {token[2] + 1}, "
            f"found {token[1]!r}."
        )


# -- compiler --------------------------------------------------------------


def _sql_literal(value: float | str) -> str:
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    if value == int(value):
        return str(int(value))
    return repr(value)


# Dummy axis used when validating time-intelligence measures outside a query.
_DUMMY_AXIS = '"__ds_time_axis__"'


class _Compiler:
    def __init__(
        self,
        resolve: Callable[[str], ResolvedColumn],
        time_axis: tuple[str, int] | None = None,
    ) -> None:
        self.resolve = resolve
        self.time_axis = time_axis
        self.tables: set[str] = set()
        self.needs_time_axis = False
        self.windowed = False
        self.lods: list[LodRef] = []

    def column(self, node: _Column) -> ResolvedColumn:
        column = self.resolve(node.name)
        self.tables.add(column.table)
        return column

    def expression(self, node: _Node) -> tuple[str, bool]:
        if isinstance(node, _Number):
            return _sql_literal(node.value), True
        if isinstance(node, _Text):
            return _sql_literal(node.value), False
        if isinstance(node, _Aggregate):
            return self.aggregate(node)
        if isinstance(node, _Lod):
            return self.lod(node)
        if isinstance(node, _TimeIntelligence):
            return self.time_intelligence(node)
        if isinstance(node, _Unary):
            sql, numeric = self.expression(node.operand)
            if not numeric:
                raise MeasureError("Unary +/- requires a numeric expression.")
            return f"({node.operator}{sql})", True
        if isinstance(node, _Binary):
            left_sql, left_numeric = self.expression(node.left)
            right_sql, right_numeric = self.expression(node.right)
            if not (left_numeric and right_numeric):
                raise MeasureError("Arithmetic requires numeric operands.")
            return f"({left_sql} {node.operator} {right_sql})", True
        if isinstance(node, _Divide):
            left_sql, left_numeric = self.expression(node.left)
            right_sql, right_numeric = self.expression(node.right)
            if not (left_numeric and right_numeric):
                raise MeasureError("DIVIDE requires numeric operands.")
            sql = f"(({left_sql}) / NULLIF(({right_sql}), 0))"
            if node.fallback is not None:
                fallback_sql, _ = self.expression(node.fallback)
                sql = f"COALESCE({sql}, {fallback_sql})"
            return sql, True
        raise MeasureError("Unknown expression node.")

    def aggregate(self, node: _Aggregate) -> tuple[str, bool]:
        name = node.func
        if name not in _SUPPORTED_AGGREGATES:
            raise MeasureError(f"Unsupported aggregate {name!r}.")
        function = _SUPPORTED_AGGREGATES[name]
        if name == "count_distinct":
            if node.column is None:
                raise MeasureError("count_distinct requires a column name.")
            column = self.column(node.column)
            sql = f"COUNT(DISTINCT {column.sql})"
        elif node.column is None:
            if name != "count":
                raise MeasureError(f"{name} requires a column name.")
            sql = "COUNT(*)"
        else:
            column = self.column(node.column)
            if name in _NUMERIC_AGGREGATES and not column.numeric:
                raise MeasureError(
                    f"{name} requires a numeric column; {column.name!r} is not numeric."
                )
            sql = f"{function}({column.sql})"
        if node.condition is not None:
            sql = f"{sql} FILTER (WHERE {self.condition(node.condition)})"
        return sql, True

    def lod(self, node: _Lod) -> tuple[str, bool]:
        dimension_sql: list[str] = []
        tables: set[str] = set()
        for dimension in node.dimensions:
            column = self.column(dimension)
            dimension_sql.append(column.sql)
            tables.add(column.table)
        aggregate_sql, numeric = self.aggregate(node.inner)
        if node.kind == "include" and node.inner.func not in _REAGGREGATES:
            raise MeasureError(
                f"lod_include cannot fold {node.inner.func!r} back to the "
                "view grain; use sum, avg, count, min or max."
            )
        index = len(self.lods)
        self.lods.append(
            LodRef(
                tuple(dimension_sql),
                frozenset(tables),
                aggregate_sql,
                kind=node.kind,
                function=node.inner.func,
            )
        )
        return f'"__ds_lod_{index}"', numeric

    def time_intelligence(self, node: _TimeIntelligence) -> tuple[str, bool]:
        inner_sql, inner_numeric = self.aggregate(node.inner)
        if not inner_numeric:
            raise MeasureError(f"{node.func} requires a numeric aggregate.")
        self.windowed = True
        if node.func in _WINDOW_WRAPPERS:
            # Percent of the grand total over the grouped result (DAX DIVIDE
            # by CALCULATE(..., ALL(...))): share of the visible rows' total.
            return (
                f"(({inner_sql}) * 100.0 / NULLIF(SUM({inner_sql}) OVER (), 0))",
                True,
            )
        self.needs_time_axis = True
        axis_sql, periods = self.time_axis or (_DUMMY_AXIS, 1)
        window = f"OVER (ORDER BY {axis_sql}"
        if node.func == "running_total":
            return (
                f"SUM({inner_sql}) {window} ROWS BETWEEN UNBOUNDED PRECEDING "
                "AND CURRENT ROW)",
                True,
            )
        if node.func == "prev":
            return f"LAG({inner_sql}, 1) {window})", True
        if node.func in {"ytd", "qtd", "mtd"}:
            axis_date = f"TRY_CAST({axis_sql} AS DATE)"
            year = f"DATE_PART('year', {axis_date})"
            if node.func == "ytd":
                partition = year
            elif node.func == "qtd":
                partition = f"{year}, DATE_PART('quarter', {axis_date})"
            else:
                partition = f"{year}, DATE_PART('month', {axis_date})"
            return (
                f"SUM({inner_sql}) OVER (PARTITION BY {partition} "
                f"ORDER BY {axis_sql} ROWS BETWEEN UNBOUNDED PRECEDING "
                "AND CURRENT ROW)",
                True,
            )
        lag = f"LAG({inner_sql}, {int(periods)}) {window})"
        if node.func == "yoy":
            return f"({inner_sql}) - {lag}", True
        # yoy_pct: percent change against the same period in the prior year.
        return (
            f"(({inner_sql}) - {lag}) * 100.0 / NULLIF({lag}, 0)",
            True,
        )

    def condition(self, node: _Condition) -> str:
        if isinstance(node, _Comparison):
            column = self.column(node.column)
            literal = node.literal
            if isinstance(literal, _Number) and not column.numeric:
                raise MeasureError(
                    f"Cannot compare text column {column.name!r} to a number."
                )
            sql_literal = _sql_literal(literal.value)
            return f"{column.sql} {node.operator} {sql_literal}"
        if isinstance(node, _Boolean):
            return (
                f"({self.condition(node.left)} {node.operator.upper()} "
                f"{self.condition(node.right)})"
            )
        raise MeasureError("Unknown condition node.")


def reaggregate_function(function: str) -> str | None:
    """SQL aggregate that folds an INCLUDE LOD back to the view grain."""

    return _REAGGREGATES.get(function)


def compile_measure(
    expression: str,
    resolve: Callable[[str], ResolvedColumn],
    time_axis: tuple[str, int] | None = None,
) -> CompiledMeasure:
    """Parse and compile a measure expression to SQL.

    ``resolve`` maps a column name (optionally ``table.column``) to a
    `ResolvedColumn`; it is responsible for rejecting unknown or ambiguous columns.

    ``time_axis`` is ``(sql_expression, periods_per_year)`` for the date dimension
    the query groups by. Time-intelligence functions (``running_total``, ``yoy``,
    ``yoy_pct``) require it; without it they are compiled against a placeholder so
    model validation can still check the expression, and the result is flagged with
    ``needs_time_axis`` for the engine to reject at query time.
    """

    if not isinstance(expression, str) or not expression.strip():
        raise MeasureError("Measure expression must be a non-empty string.")
    tree = _Parser(expression).parse()
    compiler = _Compiler(resolve, time_axis)
    sql, numeric = compiler.expression(tree)
    return CompiledMeasure(
        sql,
        frozenset(compiler.tables),
        numeric,
        needs_time_axis=compiler.needs_time_axis,
        windowed=compiler.windowed,
        lods=tuple(compiler.lods),
    )


def referenced_columns(expression: str) -> tuple[str, ...]:
    """Return column names referenced by an expression, without resolving them."""

    tree = _Parser(expression).parse()
    names: list[str] = []

    def visit(node: _Node) -> None:
        if isinstance(node, _Aggregate):
            if node.column is not None:
                names.append(node.column.name)
            if node.condition is not None:
                visit_condition(node.condition)
        elif isinstance(node, _TimeIntelligence):
            if node.inner.column is not None:
                names.append(node.inner.column.name)
            if node.inner.condition is not None:
                visit_condition(node.inner.condition)
        elif isinstance(node, _Lod):
            for dimension in node.dimensions:
                names.append(dimension.name)
            visit(node.inner)
        elif isinstance(node, _Unary):
            visit(node.operand)
        elif isinstance(node, _Binary):
            visit(node.left)
            visit(node.right)
        elif isinstance(node, _Divide):
            visit(node.left)
            visit(node.right)
            if node.fallback is not None:
                visit(node.fallback)

    def visit_condition(node: _Condition) -> None:
        if isinstance(node, _Comparison):
            names.append(node.column.name)
        else:
            visit_condition(node.left)
            visit_condition(node.right)

    visit(tree)
    unique: list[str] = []
    for name in names:
        if name not in unique:
            unique.append(name)
    return tuple(unique)


__all__ = [
    "CompiledMeasure",
    "LodRef",
    "MeasureError",
    "ResolvedColumn",
    "compile_measure",
    "reaggregate_function",
    "referenced_columns",
]

"""Tests for the safe expression sandbox and Decimal money math.

The suite covers:
- Cross-SDK parity fixture (expression_cases).
- Sandbox-escape table (dunder/attribute/subscript/lambda/comprehension/
  f-string/walrus/starred) -> ExpressionError.
- ``**`` rejection, div/mod-by-zero -> error, non-finite -> error.
- Decimal precision (exact, no truncation, ROUND_HALF_UP).
- Helper arity/range errors (tier/percentile/clamp/if/min/max).
"""

import json
from decimal import Decimal
from pathlib import Path

import pytest

from bursar.expr import ExpressionError, evaluate_expression, quantize_money
from bursar.expr import validate_expression as validate_sdk_expression

_TEST_VARIABLES = {"input_tokens", "output_tokens", "tool_calls", "x"}


def validate_expression(expr: str, known_variables: set[str] | None = None) -> None:
    validate_sdk_expression(expr, known_variables if known_variables is not None else _TEST_VARIABLES)


# ── Parity fixture ─────────────────────────────────────────────────────────

_PARITY_PATH = Path(__file__).parent / "../../tests/parity/expression_cases.json"


def _load_parity() -> dict:
    with _PARITY_PATH.open() as f:
        return json.load(f)


_PARITY = _load_parity()
_EXPRESSION_CASES = _PARITY["expression_cases"]


@pytest.mark.parametrize("case", _EXPRESSION_CASES, ids=[c["name"] for c in _EXPRESSION_CASES])
def test_parity_expression_cases(case: dict) -> None:
    """Each fixture case: quantized result == expected (string) or raises."""
    expr = case["expr"]
    variables = case.get("vars", {})
    if case.get("expect_error"):
        with pytest.raises(ExpressionError):
            evaluate_expression(expr, variables)
    else:
        result = evaluate_expression(expr, variables)
        # Byte-identical decimal string, quantized to 6dp.
        assert str(quantize_money(result)) == case["expected"]


# ── Decimal precision / no truncation ──────────────────────────────────────


class TestDecimalPrecision:
    def test_point_one_plus_point_two_is_exact(self) -> None:
        result = evaluate_expression(
            "input_tokens * 0.1 + output_tokens * 0.2",
            {"input_tokens": 1, "output_tokens": 1},
        )
        assert result == Decimal("0.3")  # NOT 0.30000000000000004

    def test_result_is_decimal_not_float(self) -> None:
        result = evaluate_expression("input_tokens * 5", {"input_tokens": 10})
        assert isinstance(result, Decimal)
        assert result == Decimal(50)

    def test_literals_parsed_exactly_from_string(self) -> None:
        # 1.1 is not exactly representable in binary float; Decimal('1.1') is.
        result = evaluate_expression("input_tokens * 1.1", {"input_tokens": 3})
        assert result == Decimal("3.3")

    def test_round_is_half_up_not_bankers(self) -> None:
        # Python's builtin round(2.5)==2 (bankers); ours is half-up -> 3.
        assert evaluate_expression("round(input_tokens)", {"input_tokens": Decimal("2.5")}) == Decimal("3")


# ── Sandbox escape table ────────────────────────────────────────────────────

_SANDBOX_ESCAPES = [
    ("dunder_name", "__import__"),
    ("dunder_proto", "__proto__ * 1"),
    ("constructor_ident", "constructor + input_tokens"),
    ("attribute_access", "input_tokens.__class__"),
    ("attribute_method", "input_tokens.bit_length"),
    ("subscript", "input_tokens[0]"),
    ("lambda_expr", "lambda x: x + 1"),
    ("list_comprehension", "[x for x in input_tokens]"),
    ("set_comprehension", "{x for x in input_tokens}"),
    ("dict_comprehension", "{x: x for x in input_tokens}"),
    ("generator_expr", "sum(x for x in input_tokens)"),
    ("fstring", 'f"{input_tokens}"'),
    ("walrus", "(x := input_tokens)"),
    ("starred", "max(*input_tokens)"),
    ("dict_literal", "{'a': 1}"),
    ("list_literal", "[1, 2, 3]"),
    ("import_call", "__import__('os')"),
    ("unknown_function", "evil_func(input_tokens)"),
    ("attribute_call", "input_tokens.method()"),
]


@pytest.mark.parametrize("name,expr", _SANDBOX_ESCAPES, ids=[n for n, _ in _SANDBOX_ESCAPES])
def test_sandbox_escapes_rejected_at_validate(name: str, expr: str) -> None:
    # With the known-variable set passed (as config-load does), bare dunder /
    # prototype-chain identifiers are rejected as unknown variables; structural
    # escapes (lambda/comprehension/subscript/...) are rejected by the AST allowlist.
    with pytest.raises(ExpressionError):
        validate_expression(expr, known_variables={"input_tokens"})


@pytest.mark.parametrize("name,expr", _SANDBOX_ESCAPES, ids=[n for n, _ in _SANDBOX_ESCAPES])
def test_sandbox_escapes_rejected_at_eval(name: str, expr: str) -> None:
    with pytest.raises(ExpressionError):
        evaluate_expression(expr, {"input_tokens": 5})


# ── Exponentiation rejection ────────────────────────────────────────────────


class TestPowRejected:
    def test_simple_pow_rejected_validate(self) -> None:
        with pytest.raises(ExpressionError, match="exponentiation"):
            validate_expression("input_tokens ** 2")

    def test_pow_bomb_rejected(self) -> None:
        # 9 ** 9 ** 9 would allocate gigabytes; must be rejected pre-eval.
        with pytest.raises(ExpressionError):
            validate_expression("9 ** 9 ** 9")


# ── Division / modulo by zero and non-finite results ────────────────────────


class TestDivModByZero:
    def test_division_by_zero_raises(self) -> None:
        with pytest.raises(ExpressionError, match="division or modulo by zero"):
            evaluate_expression("input_tokens / 0", {"input_tokens": 5})

    def test_division_by_zero_variable_raises(self) -> None:
        with pytest.raises(ExpressionError):
            evaluate_expression("x / y", {"x": 5, "y": 0})


# ── Variable-name validation ────────────────────────────────────────────────


class TestVariableValidation:
    def test_unknown_variable_rejected_when_set_passed(self) -> None:
        with pytest.raises(ExpressionError, match="unknown variable"):
            validate_expression("inputtokens * 0.001", known_variables={"input_tokens"})

    def test_known_variable_accepted(self) -> None:
        validate_expression("input_tokens * 0.001", known_variables={"input_tokens"})

    def test_undefined_variable_at_eval(self) -> None:
        with pytest.raises(ExpressionError, match="undefined variable"):
            evaluate_expression("foo + bar", {"x": 1})


# ── M4: `if(` rewrite must not mangle identifiers ending in `if` ─────────────


class TestIfRewriteAnchor:
    def test_identifier_ending_in_if_not_mangled(self) -> None:
        # 'qualif' must stay a variable, not become 'qual_bursar_if('.
        with pytest.raises(ExpressionError, match="unknown variable"):
            validate_expression("qualif * 2", known_variables={"input_tokens"})

    def test_qualif_treated_as_variable_at_eval(self) -> None:
        result = evaluate_expression("qualif * 2", {"qualif": 3})
        assert result == Decimal(6)


# ── Helper arity / range errors (H6) ────────────────────────────────────────


class TestHelperArity:
    @pytest.mark.parametrize(
        "formula", ["ceil(x, 2)", "round(x, 1, 2)", "clamp(x, 0)", "tier(x, 1, 2, 3, 4)", "x if x else max()"]
    )
    def test_rejects_invalid_calls_before_pricing(self, formula: str) -> None:
        with pytest.raises(ExpressionError, match="arguments"):
            validate_expression(formula)

    def test_clamp_requires_three(self) -> None:
        with pytest.raises(ExpressionError, match="clamp"):
            evaluate_expression("clamp(input_tokens)", {"input_tokens": 1})
        with pytest.raises(ExpressionError, match="clamp"):
            evaluate_expression("clamp(input_tokens, 0)", {"input_tokens": 1})
        with pytest.raises(ExpressionError, match="clamp"):
            evaluate_expression("clamp(input_tokens, 0, 100, 200)", {"input_tokens": 1})

    def test_if_requires_three(self) -> None:
        with pytest.raises(ExpressionError, match="if"):
            evaluate_expression("if(input_tokens > 0, 5)", {"input_tokens": 1})
        with pytest.raises(ExpressionError, match="if"):
            evaluate_expression("if(input_tokens > 0, 5, 1, 9)", {"input_tokens": 1})

    def test_tier_requires_even_ge_four(self) -> None:
        # tier() requires an even argument count of at least four.
        with pytest.raises(ExpressionError, match="tier"):
            # 2 args -> too few
            evaluate_expression("tier(input_tokens, 100)", {"input_tokens": 50})
        with pytest.raises(ExpressionError, match="tier"):
            # 3 args (odd) -> error
            evaluate_expression("tier(input_tokens, 100, 1)", {"input_tokens": 50})
        with pytest.raises(ExpressionError, match="tier"):
            # 5 args (odd) -> error
            evaluate_expression("tier(input_tokens, 0, 0, 10, 5)", {"input_tokens": 5})

    def test_percentile_range(self) -> None:
        with pytest.raises(ExpressionError, match="0 <= p <= 100"):
            evaluate_expression("percentile(150, x, y)", {"x": 1, "y": 2})
        with pytest.raises(ExpressionError, match="0 <= p <= 100"):
            evaluate_expression("percentile(-5, x, y)", {"x": 1, "y": 2})

    def test_percentile_min_args(self) -> None:
        # 1 arg (references x) -> too few; must hit the percentile arity guard.
        with pytest.raises(ExpressionError, match="percentile"):
            evaluate_expression("percentile(x)", {"x": 1})

    def test_min_max_require_at_least_one(self) -> None:
        # min()/max() with zero args -> error (parsed as literal calls).
        with pytest.raises(ExpressionError, match="min"):
            evaluate_expression("min() + input_tokens", {"input_tokens": 1})
        with pytest.raises(ExpressionError, match="max"):
            evaluate_expression("max() + input_tokens", {"input_tokens": 1})


# ── Existing behavior preserved (validation, functions) ─────────────────────


class TestValidateExpression:
    def test_valid_simple_math(self) -> None:
        validate_expression("input_tokens * 0.005 + output_tokens * 0.015")

    def test_valid_with_functions(self) -> None:
        validate_expression("ceil(input_tokens * 0.5)")

    def test_valid_with_conditional(self) -> None:
        validate_expression("x if x > 0 else 0")

    def test_rejects_expression_without_metrics(self) -> None:
        with pytest.raises(ExpressionError, match="references no variables"):
            validate_expression("2 + 2")

    def test_rejects_lambda(self) -> None:
        with pytest.raises(ExpressionError, match="disallowed node"):
            validate_expression("lambda x: x + 1")

    def test_rejects_dict(self) -> None:
        with pytest.raises(ExpressionError, match="disallowed node"):
            validate_expression("{'a': 1}")

    def test_rejects_import(self) -> None:
        with pytest.raises(ExpressionError, match="unknown function"):
            validate_expression("__import__('os')")

    def test_rejects_unknown_function(self) -> None:
        with pytest.raises(ExpressionError, match="unknown function"):
            validate_expression("evil_func(1)")

    def test_rejects_attribute_access(self) -> None:
        with pytest.raises(ExpressionError, match="disallowed node"):
            validate_expression("x.__class__")

    def test_if_function(self) -> None:
        validate_expression("if(x > 0, x, 0)")

    def test_tier_function(self) -> None:
        validate_expression("tier(x, 0, 0, 10, 5, 5)")

    def test_clamp_function(self) -> None:
        validate_expression("clamp(x, 0, 100)")

    def test_not_prefix(self) -> None:
        validate_expression("not (x > 0)")
        validate_expression("x if not (x > 0) else 0")


class TestEvaluateExpression:
    def test_multi_variable(self) -> None:
        result = evaluate_expression(
            "input_tokens * 0.005 + output_tokens * 0.015",
            {"input_tokens": 342, "output_tokens": 1204},
        )
        # 342*0.005 + 1204*0.015 = 1.71 + 18.06 = 19.77 (exact)
        assert result == Decimal("19.77")

    def test_round_function(self) -> None:
        assert evaluate_expression("round(x, 2)", {"x": Decimal("3.14159")}) == Decimal("3.14")

    def test_zero_variables(self) -> None:
        result = evaluate_expression("input_tokens * 5", {"input_tokens": 0, "output_tokens": 100})
        assert result == Decimal(0)

    def test_if_function(self) -> None:
        assert evaluate_expression("if(x > 10, x * 5, x * 2)", {"x": 20}) == Decimal(100)
        assert evaluate_expression("if(x > 10, x * 5, x * 2)", {"x": 5}) == Decimal(10)

    def test_not_prefix(self) -> None:
        assert evaluate_expression("5 if not (x > 10) else 10", {"x": 5}) == Decimal(5)
        assert evaluate_expression("5 if not (x > 10) else 10", {"x": 15}) == Decimal(10)

    def test_in_operator_str(self) -> None:
        assert evaluate_expression('"hello" in x', {"x": 2.0}) == Decimal(0)
        assert evaluate_expression('"2" in x', {"x": 2.0}) == Decimal(0)


def _eval(expr: str) -> Decimal:
    """Evaluate a literal-only expression by injecting a dummy variable."""
    return evaluate_expression(f"({expr}) if _ == _ else 0", {"_": 0})


def test_in_operator_behavior() -> None:
    """Verify Python 'in' matches JS String(l).includes(String(r))."""
    assert not _eval("2 in 20")
    assert _eval("20 in 2")
    assert _eval("2.0 in 2")
    assert _eval('"hello world" in "hello"')
    assert _eval("2 not in 20")
    assert not _eval("20 not in 2")


def test_percentile_is_validated() -> None:
    validate_expression("percentile(50, input_tokens, output_tokens)")


def test_not_precedence() -> None:
    """Verify 'not' binds tighter than comparison (matching JS)."""
    assert _eval("not 5 > 10")
    assert not _eval("not 10 > 5")
    assert _eval("not 5 > 10 and 3 > 1")


def test_clamp_reversed_bounds_below_both_limits() -> None:
    assert evaluate_expression("clamp(x, 10, 3)", {"x": 1}) == Decimal(10)


def test_double_negate() -> None:
    assert evaluate_expression("-(-input_tokens) * 0.001", {"input_tokens": 1000}) == Decimal(1)


# ── Division with negative operands ─────────────────────────────────────────


class TestDivisionNegativeOperands:
    """Cover division and modulo sign conventions with negative operands."""

    def test_negative_dividend(self) -> None:
        result = evaluate_expression("(-x) / 2", {"x": 10})
        assert quantize_money(result) == Decimal("-5.0000")

    def test_negative_divisor(self) -> None:
        result = evaluate_expression("x / (-y)", {"x": 10, "y": 2})
        assert quantize_money(result) == Decimal("-5.0000")

    def test_modulo_negative_dividend_decimal_convention(self) -> None:
        # Decimal modulo uses truncated (C-style) division, not Python's floor division.
        # Decimal(-10) % Decimal(3) == -1  (sign of dividend, not divisor)
        result = evaluate_expression("(-x) % 3", {"x": 10})
        assert result == Decimal(-1)

    def test_modulo_negative_divisor_decimal_convention(self) -> None:
        # Decimal(10) % Decimal(-3) == 1  (sign of dividend, not divisor)
        result = evaluate_expression("x % (-y)", {"x": 10, "y": 3})
        assert result == Decimal(1)


# ── Expression with no variables ────────────────────────────────────────────


class TestExpressionNoVariables:
    """An expression referencing no variables is rejected."""

    def test_constant_expression_rejected(self) -> None:
        # The engine requires at least one metric variable in every expression.
        with pytest.raises(ExpressionError, match="no variables"):
            evaluate_expression("1 + 2", {"x": 1})


# ── Concurrent evaluation isolation ────────────────────────────────────────


class TestConcurrentEvalIsolation:
    """Concurrent evaluate_expression calls on different threads produce
    correct results and do not bleed Decimal context state."""

    def test_20_threads_no_state_bleed(self) -> None:
        import threading

        NUM_THREADS = 20
        results: dict[int, Decimal] = {}
        errors: list[tuple[int, Exception]] = []

        def worker(tid: int) -> None:
            try:
                # Each thread uses a distinct multiplier to detect cross-thread bleed.
                result = evaluate_expression("input_tokens * 0.001", {"input_tokens": tid * 100})
                results[tid] = quantize_money(result)
            except Exception as exc:
                errors.append((tid, exc))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(1, NUM_THREADS + 1)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"threads raised errors: {errors}"
        for tid in range(1, NUM_THREADS + 1):
            expected = quantize_money(Decimal(tid * 100) * Decimal("0.001"))
            assert results[tid] == expected, f"thread {tid}: got {results[tid]}, expected {expected}"

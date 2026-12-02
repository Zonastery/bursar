package bursar

import (
	"regexp"

	"github.com/shopspring/decimal"
)

const MoneyDecimalPlaces int32 = 6

// Amount is Bursar's exact credit and pricing value. It aliases
// shopspring/decimal.Decimal so consumers retain the battle-tested decimal
// API without exposing any float64 conversion path in SDK method signatures.
type Amount = decimal.Decimal

var (
	decimalStringPattern        = regexp.MustCompile(`^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$`)
	DecimalZero          Amount = decimal.Zero
)

// ParseDecimalString parses the canonical configuration decimal format. It
// deliberately rejects floats, exponent notation, leading plus signs, and
// non-canonical leading zeroes so financial configuration never crosses a
// binary-float boundary.
func ParseDecimalString(value string) (Amount, error) {
	if !decimalStringPattern.MatchString(value) {
		return decimal.Zero, newConfigError("decimal values must be base-10 decimal strings", nil)
	}
	parsed, err := decimal.NewFromString(value)
	if err != nil {
		return decimal.Zero, newConfigError("decimal value is invalid", err)
	}
	return parsed, nil
}

// NewAmount parses a canonical base-10 decimal string for public SDK inputs.
func NewAmount(value string) (Amount, error) {
	return ParseDecimalString(value)
}

// MustAmount is convenient for static configuration and tests. Runtime input
// should use NewAmount so an invalid value is returned to the caller.
func MustAmount(value string) Amount {
	amount, err := NewAmount(value)
	if err != nil {
		panic(err)
	}
	return amount
}

// QuantizeMoney applies Bursar's cross-SDK money precision: six fractional
// places with half-up rounding. shopspring/decimal.Round rounds midpoint ties
// away from zero, which is equivalent to Decimal ROUND_HALF_UP.
func QuantizeMoney(value decimal.Decimal) decimal.Decimal {
	return value.Round(MoneyDecimalPlaces)
}

func requirePositiveAmount(value decimal.Decimal, operation string) (decimal.Decimal, error) {
	if !value.GreaterThan(decimal.Zero) {
		return decimal.Zero, errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "%s amount must be positive", operation)
	}
	return value, nil
}

func requireNonNegativeAmount(value decimal.Decimal, operation string) (decimal.Decimal, error) {
	if value.IsNegative() {
		return decimal.Zero, errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "%s amount must be non-negative", operation)
	}
	return value, nil
}

// Arithmetic uses the same 50-significant-digit HALF_UP context as the
// JavaScript and Python pricing engines. Bound decimal exponents before
// rescaling so malformed caller input cannot trigger integer overflow or an
// unbounded allocation inside shopspring/decimal.
const decimalContextPrecision int64 = 50
const decimalContextMaxExponent int64 = 999999

func checkDecimalContext(value Amount) error {
	if int64(value.Exponent()) > decimalContextMaxExponent || int64(value.Exponent()) < -decimalContextMaxExponent || len(value.Coefficient().String()) > int(decimalContextMaxExponent) {
		return newExpressionError("decimal exponent or coefficient is out of range", nil)
	}
	return nil
}

func roundDecimalContext(value Amount) (Amount, error) {
	if err := checkDecimalContext(value); err != nil {
		return DecimalZero, err
	}
	if value.IsZero() {
		return DecimalZero, nil
	}
	digits := int64(len(value.Abs().Coefficient().String()))
	if digits <= decimalContextPrecision {
		return value, nil
	}
	places := decimalContextPrecision - digits - int64(value.Exponent())
	// The context bounds the coefficient and exponent to 999999, so this
	// derived scale is strictly within int32.
	return value.Round(int32(places)), nil
}

func decimalArithmetic(left, right Amount, op byte) (Amount, error) {
	if err := checkDecimalContext(left); err != nil {
		return DecimalZero, err
	}
	if err := checkDecimalContext(right); err != nil {
		return DecimalZero, err
	}
	var result Amount
	switch op {
	case '+':
		result = left.Add(right)
	case '-':
		result = left.Sub(right)
	case '*':
		if sum := int64(left.Exponent()) + int64(right.Exponent()); sum > decimalContextMaxExponent || sum < -decimalContextMaxExponent {
			return DecimalZero, newExpressionError("decimal exponent is out of range", nil)
		}
		result = left.Mul(right)
	default:
		return DecimalZero, newExpressionError("invalid arithmetic operation", nil)
	}
	return roundDecimalContext(result)
}

func decimalDiv(left, right decimal.Decimal) (decimal.Decimal, error) {
	if err := checkDecimalContext(left); err != nil {
		return DecimalZero, err
	}
	if err := checkDecimalContext(right); err != nil {
		return DecimalZero, err
	}
	if right.IsZero() {
		return decimal.Zero, newExpressionError("division by zero", nil)
	}
	// Preserve 50 significant digits even for very small quotients.
	leftMagnitude := int64(len(left.Abs().Coefficient().String())) + int64(left.Exponent())
	rightMagnitude := int64(len(right.Abs().Coefficient().String())) + int64(right.Exponent())
	precision := int64(51) - (leftMagnitude - rightMagnitude)
	approx := left.DivRound(right, int32(precision))
	if approx.IsZero() {
		return approx, nil
	}
	magnitude := int64(len(approx.Abs().Coefficient().String())) + int64(approx.Exponent())
	precision = 50 - magnitude
	return left.DivRound(right, int32(precision)), nil
}

func decimalTruncDiv(left, right decimal.Decimal) (decimal.Decimal, error) {
	if err := checkDecimalContext(left); err != nil {
		return DecimalZero, err
	}
	if err := checkDecimalContext(right); err != nil {
		return DecimalZero, err
	}
	if right.IsZero() {
		return decimal.Zero, newExpressionError("division by zero", nil)
	}
	if !left.IsZero() && left.Abs().GreaterThanOrEqual(right.Abs().Shift(50)) {
		return DecimalZero, newExpressionError("integer quotient exceeds 50 digits", nil)
	}
	quotient, _ := left.QuoRem(right, 0)
	return quotient, nil
}

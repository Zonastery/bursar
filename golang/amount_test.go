package bursar

import (
	"github.com/shopspring/decimal"
	"testing"
)

func TestAmountParsesOnlyCanonicalDecimalStringsAndQuantizesHalfUp(t *testing.T) {
	amount, err := NewAmount("1.2345675")
	if err != nil {
		t.Fatalf("NewAmount: %v", err)
	}
	if got := QuantizeMoney(amount).StringFixed(MoneyDecimalPlaces); got != "1.234568" {
		t.Fatalf("quantized = %s", got)
	}
	for _, input := range []string{"1e3", "+1", "01", ".5"} {
		if _, err := NewAmount(input); err == nil {
			t.Fatalf("NewAmount(%q) accepted a non-canonical value", input)
		}
	}
}

func TestDivisionPreservesSmallValuesAndTruncatesExactly(t *testing.T) {
	divisor := MustAmount("1000000000000000000000000000000000000")
	fraction, err := decimalDiv(MustAmount("1"), divisor)
	if err != nil || !fraction.Mul(divisor).Equal(MustAmount("1")) {
		t.Fatalf("small quotient = %s, error = %v", fraction, err)
	}
	quotient, err := decimalTruncDiv(MustAmount("9999999999999999999999999999999999999"), MustAmount("10000000000000000000000000000000000000"))
	if err != nil || !quotient.IsZero() {
		t.Fatalf("truncated quotient = %s, error = %v", quotient, err)
	}
}

func TestDecimalArithmeticContextRoundingAndBounds(t *testing.T) {
	huge := MustAmount("10000000000000000000000000000000000000000000000000000")
	added, err := decimalArithmetic(huge, MustAmount("1"), '+')
	if err != nil {
		t.Fatal(err)
	}
	cancelled, err := decimalArithmetic(added, huge, '-')
	if err != nil || !cancelled.IsZero() {
		t.Fatalf("cancellation=%s error=%v", cancelled, err)
	}
	aboveHalf := MustAmount("1.00000000000000000000000000000000000000000000000005")
	product, err := decimalArithmetic(aboveHalf, MustAmount("1"), '*')
	if err != nil || !product.Equal(MustAmount("1.0000000000000000000000000000000000000000000000001")) {
		t.Fatalf("product=%s error=%v", product, err)
	}
	if zero, err := decimalArithmetic(DecimalZero, DecimalZero, '+'); err != nil || !zero.IsZero() {
		t.Fatalf("zero=%s error=%v", zero, err)
	}
	invalid := decimal.New(1, 1000000)
	if _, err := decimalArithmetic(invalid, MustAmount("1"), '+'); err == nil {
		t.Fatal("out of range exponent accepted")
	}
	if _, err := decimalDiv(MustAmount("1"), invalid); err == nil {
		t.Fatal("out of range division exponent accepted")
	}
}

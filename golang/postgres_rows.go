package bursar

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"math"
	"strconv"
	"strings"
	"time"

	"github.com/jackc/pgx/v5/pgtype"
	"github.com/shopspring/decimal"
)

func rowRequired(rows []map[string]any, operation string) (map[string]any, error) {
	if len(rows) == 0 || rows[0] == nil {
		return nil, NewStoreError(operation+" returned no result", ErrorOptions{})
	}
	return rows[0], nil
}

func rowOptional(rows []map[string]any) map[string]any {
	if len(rows) == 0 || rows[0] == nil {
		return nil
	}
	for _, value := range rows[0] {
		// JSON null is scanned as a typed nil byte slice, which is non-nil
		// as an interface but still represents a SQL NULL field.
		if raw, ok := value.([]byte); ok && raw == nil {
			continue
		}
		if value != nil {
			return rows[0]
		}
	}
	return nil
}

func firstScalar(row map[string]any, operation string) (any, error) {
	if len(row) != 1 {
		return nil, NewStoreError(operation+" returned an invalid scalar result", ErrorOptions{})
	}
	for _, value := range row {
		return value, nil
	}
	return nil, NewStoreError(operation+" returned no scalar result", ErrorOptions{})
}

func rowValue(row map[string]any, key string) any {
	if row == nil {
		return nil
	}
	return row[key]
}

func requiredRowText(row map[string]any, key, operation string) (string, error) {
	value := rowValue(row, key)
	text, ok := textValue(value)
	if !ok || strings.TrimSpace(text) == "" {
		return "", NewStoreError(operation+" returned an invalid "+key, ErrorOptions{})
	}
	return text, nil
}

func optionalRowText(row map[string]any, key string) string {
	text, _ := textValue(rowValue(row, key))
	return text
}

func textValue(value any) (string, bool) {
	switch typed := value.(type) {
	case nil:
		return "", false
	case string:
		return typed, true
	case []byte:
		return string(typed), true
	case pgtype.UUID:
		return typed.String(), typed.Valid
	case [16]byte:
		return pgtype.UUID{Bytes: typed, Valid: true}.String(), true
	case fmt.Stringer:
		return typed.String(), true
	default:
		return fmt.Sprint(typed), true
	}
}

func rowBool(row map[string]any, key, operation string) (bool, error) {
	value := rowValue(row, key)
	switch typed := value.(type) {
	case bool:
		return typed, nil
	case string:
		parsed, err := strconv.ParseBool(typed)
		if err == nil {
			return parsed, nil
		}
	case []byte:
		parsed, err := strconv.ParseBool(string(typed))
		if err == nil {
			return parsed, nil
		}
	}
	return false, NewStoreError(operation+" returned an invalid "+key, ErrorOptions{})
}

func scalarBool(value any, operation string) (bool, error) {
	return rowBool(map[string]any{"value": value}, "value", operation)
}

func rowInt(row map[string]any, key, operation string) (int, error) {
	value := rowValue(row, key)
	switch typed := value.(type) {
	case int:
		return typed, nil
	case int8:
		return int(typed), nil
	case int16:
		return int(typed), nil
	case int32:
		return int(typed), nil
	case int64:
		if int64(int(typed)) == typed {
			return int(typed), nil
		}
	case uint:
		if typed <= math.MaxInt {
			return int(typed), nil
		}
	case uint8:
		return int(typed), nil
	case uint16:
		return int(typed), nil
	case uint32:
		if uint64(typed) <= math.MaxInt {
			return int(typed), nil
		}
	case uint64:
		if typed <= math.MaxInt {
			return int(typed), nil
		}
	case string:
		parsed, err := strconv.Atoi(typed)
		if err == nil {
			return parsed, nil
		}
	case json.Number:
		parsed, err := strconv.Atoi(typed.String())
		if err == nil {
			return parsed, nil
		}
	case []byte:
		parsed, err := strconv.Atoi(string(typed))
		if err == nil {
			return parsed, nil
		}
	}
	return 0, NewStoreError(operation+" returned an invalid "+key, ErrorOptions{})
}

func scalarInt(value any, operation string) (int, error) {
	return rowInt(map[string]any{"value": value}, "value", operation)
}

func parseAmount(value any, field string) (Amount, error) {
	if value == nil {
		return DecimalZero, NewStoreError("PostgreSQL returned a null "+field, ErrorOptions{})
	}
	if amount, ok := value.(Amount); ok {
		return amount, nil
	}
	var text string
	switch typed := value.(type) {
	case string:
		text = typed
	case json.Number:
		// Historical JSONB can contain numeric exponent notation. Parse its
		// original token directly; a binary float has already lost precision.
		amount, err := decimal.NewFromString(typed.String())
		if err != nil {
			return DecimalZero, NewStoreError("PostgreSQL returned an invalid "+field, ErrorOptions{Cause: err})
		}
		return amount, nil
	case []byte:
		text = string(typed)
	case pgtype.Numeric:
		if !typed.Valid || typed.Int == nil || typed.NaN || typed.InfinityModifier != pgtype.Finite {
			return DecimalZero, NewStoreError("PostgreSQL returned a null "+field, ErrorOptions{})
		}
		return decimal.NewFromBigInt(typed.Int, typed.Exp), nil
	case int:
		return decimal.NewFromInt(int64(typed)), nil
	case int8:
		return decimal.NewFromInt(int64(typed)), nil
	case int16:
		return decimal.NewFromInt(int64(typed)), nil
	case int32:
		return decimal.NewFromInt32(typed), nil
	case int64:
		return decimal.NewFromInt(typed), nil
	case uint:
		return decimal.NewFromUint64(uint64(typed)), nil
	case uint8:
		return decimal.NewFromUint64(uint64(typed)), nil
	case uint16:
		return decimal.NewFromUint64(uint64(typed)), nil
	case uint32:
		return decimal.NewFromUint64(uint64(typed)), nil
	case uint64:
		return decimal.NewFromUint64(typed), nil
	default:
		return DecimalZero, NewStoreError("PostgreSQL returned an invalid "+field, ErrorOptions{})
	}
	amount, err := NewAmount(text)
	if err != nil {
		return DecimalZero, NewStoreError("PostgreSQL returned an invalid "+field, ErrorOptions{Cause: err})
	}
	return amount, nil
}

func rowAmount(row map[string]any, key, operation string) (Amount, error) {
	return parseAmount(rowValue(row, key), operation+"."+key)
}

func optionalRowAmount(row map[string]any, key, operation string) (*Amount, error) {
	if rowValue(row, key) == nil {
		return nil, nil
	}
	amount, err := rowAmount(row, key, operation)
	if err != nil {
		return nil, err
	}
	return creditAmountPointer(amount), nil
}

func rowTime(row map[string]any, key, operation string) (time.Time, error) {
	value := rowValue(row, key)
	switch typed := value.(type) {
	case time.Time:
		return typed.UTC(), nil
	case string:
		parsed, err := time.Parse(time.RFC3339Nano, typed)
		if err == nil {
			return parsed.UTC(), nil
		}
	case []byte:
		parsed, err := time.Parse(time.RFC3339Nano, string(typed))
		if err == nil {
			return parsed.UTC(), nil
		}
	}
	return time.Time{}, NewStoreError(operation+" returned an invalid "+key, ErrorOptions{})
}

func optionalRowTime(row map[string]any, key, operation string) (*time.Time, error) {
	if rowValue(row, key) == nil {
		return nil, nil
	}
	value, err := rowTime(row, key, operation)
	if err != nil {
		return nil, err
	}
	return timePointer(value), nil
}

func jsonMap(value any, field string) (map[string]any, error) {
	if value == nil {
		return nil, nil
	}
	if mapped, ok := value.(map[string]any); ok {
		return maps.Clone(mapped), nil
	}
	var raw []byte
	switch typed := value.(type) {
	case []byte:
		raw = typed
	case string:
		raw = []byte(typed)
	default:
		return nil, NewStoreError("PostgreSQL returned an invalid "+field, ErrorOptions{})
	}
	var mapped map[string]any
	if err := decodeJSONUseNumber(raw, &mapped); err != nil {
		return nil, NewStoreError("PostgreSQL returned invalid JSON for "+field, ErrorOptions{Cause: err})
	}
	return mapped, nil
}

func decodeJSONUseNumber(data []byte, destination any) error {
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	if err := decoder.Decode(destination); err != nil {
		return err
	}
	var trailing any
	if err := decoder.Decode(&trailing); !errors.Is(err, io.EOF) {
		if err == nil {
			return errors.New("JSON contains multiple values")
		}
		return err
	}
	return nil
}

func jsonValue(value any, field string) (any, error) {
	var raw []byte
	switch typed := value.(type) {
	case []byte:
		raw = typed
	case string:
		raw = []byte(typed)
	default:
		return value, nil
	}
	var decoded any
	if err := decodeJSONUseNumber(raw, &decoded); err != nil {
		return nil, NewStoreError("PostgreSQL returned invalid JSON for "+field, ErrorOptions{Cause: err})
	}
	return decoded, nil
}

func amountMap(value any, field string) (map[string]Amount, error) {
	mapped, err := jsonMap(value, field)
	if err != nil {
		return nil, err
	}
	if mapped == nil {
		return nil, nil
	}
	result := make(map[string]Amount, len(mapped))
	for key, raw := range mapped {
		amount, err := parseAmount(raw, field+"."+key)
		if err != nil {
			return nil, err
		}
		result[key] = amount
	}
	return result, nil
}

func stringSlice(value any, field string) ([]string, error) {
	if value == nil {
		return nil, nil
	}
	switch typed := value.(type) {
	case []string:
		return append([]string(nil), typed...), nil
	case []any:
		result := make([]string, len(typed))
		for index, item := range typed {
			text, ok := textValue(item)
			if !ok {
				return nil, NewStoreError("PostgreSQL returned an invalid "+field, ErrorOptions{})
			}
			result[index] = text
		}
		return result, nil
	case []byte, string:
		var result []string
		var raw []byte
		if bytes, ok := typed.([]byte); ok {
			raw = bytes
		} else {
			raw = []byte(typed.(string))
		}
		if err := json.Unmarshal(raw, &result); err == nil {
			return result, nil
		}
	}
	return nil, NewStoreError("PostgreSQL returned an invalid "+field, ErrorOptions{})
}

func floatSlice(value any, field string) ([]float64, error) {
	if value == nil {
		return nil, nil
	}
	decode := func(item any) (float64, error) {
		switch number := item.(type) {
		case float64:
			return number, nil
		case float32:
			return float64(number), nil
		case int:
			return float64(number), nil
		case int8:
			return float64(number), nil
		case int16:
			return float64(number), nil
		case int32:
			return float64(number), nil
		case int64:
			return float64(number), nil
		case json.Number:
			return strconv.ParseFloat(number.String(), 64)
		case string:
			return strconv.ParseFloat(number, 64)
		case []byte:
			return strconv.ParseFloat(string(number), 64)
		default:
			return 0, fmt.Errorf("invalid number")
		}
	}
	if encoded, ok := value.([]byte); ok {
		var items []any
		if err := decodeJSONUseNumber(encoded, &items); err != nil {
			return nil, NewStoreError("PostgreSQL returned an invalid "+field, ErrorOptions{Cause: err})
		}
		return floatSlice(items, field)
	}
	if encoded, ok := value.(string); ok {
		var items []any
		if err := decodeJSONUseNumber([]byte(encoded), &items); err != nil {
			return nil, NewStoreError("PostgreSQL returned an invalid "+field, ErrorOptions{Cause: err})
		}
		return floatSlice(items, field)
	}
	items, ok := value.([]any)
	if !ok {
		if numbers, ok := value.([]float64); ok {
			return append([]float64(nil), numbers...), nil
		}
		if numbers, ok := value.([]int); ok {
			result := make([]float64, len(numbers))
			for index, number := range numbers {
				result[index] = float64(number)
			}
			return result, nil
		}
		if numbers, ok := value.([]int32); ok {
			result := make([]float64, len(numbers))
			for index, number := range numbers {
				result[index] = float64(number)
			}
			return result, nil
		}
		if numbers, ok := value.([]int64); ok {
			result := make([]float64, len(numbers))
			for index, number := range numbers {
				result[index] = float64(number)
			}
			return result, nil
		}
		if numbers, ok := value.(pgtype.FlatArray[int32]); ok {
			result := make([]float64, len(numbers))
			for index, number := range numbers {
				result[index] = float64(number)
			}
			return result, nil
		}
		if numbers, ok := value.(pgtype.FlatArray[int64]); ok {
			result := make([]float64, len(numbers))
			for index, number := range numbers {
				result[index] = float64(number)
			}
			return result, nil
		}
		return nil, NewStoreError("PostgreSQL returned an invalid "+field, ErrorOptions{})
	}
	result := make([]float64, len(items))
	for index, item := range items {
		parsed, err := decode(item)
		if err != nil {
			return nil, NewStoreError("PostgreSQL returned an invalid "+field, ErrorOptions{Cause: err})
		}
		result[index] = parsed
	}
	return result, nil
}

// JSON marshaling helpers deliberately return json.RawMessage rather than a
// bare []byte. pgx encodes a bare byte slice as bytea, while RawMessage uses
// its JSON codec when PostgreSQL resolves an RPC argument as json/jsonb.
func marshalCreditMetadata(metadata CreditMetadata) (json.RawMessage, error) {
	if err := validateMetadataAliases(metadata); err != nil {
		return nil, err
	}
	return marshalMetadata(callerMetadata(metadata, false))
}

func marshalMetadata(metadata CreditMetadata) (json.RawMessage, error) {
	if metadata == nil {
		return json.RawMessage("{}"), nil
	}
	encoded, err := json.Marshal(metadata)
	if err != nil {
		return nil, NewError("credit metadata must be JSON serializable", ErrorOptions{Code: ErrorCodeConfig, Category: ErrorCategoryInvalidRequest, Cause: err})
	}
	return encoded, nil
}

func marshalMeasures(measures map[string]Amount) (json.RawMessage, error) {
	if measures == nil {
		return json.RawMessage("{}"), nil
	}
	encoded, err := json.Marshal(measures)
	if err != nil {
		return nil, NewError("credit measures must be JSON serializable", ErrorOptions{Code: ErrorCodeConfig, Category: ErrorCategoryInvalidRequest, Cause: err})
	}
	return encoded, nil
}

func marshalDimensions(dimensions map[string]any) (json.RawMessage, error) {
	if dimensions == nil {
		return json.RawMessage("{}"), nil
	}
	encoded, err := json.Marshal(dimensions)
	if err != nil {
		return nil, NewError("credit dimensions must be JSON serializable", ErrorOptions{Code: ErrorCodeConfig, Category: ErrorCategoryInvalidRequest, Cause: err})
	}
	return encoded, nil
}

func amountArgument(value Amount) string {
	return QuantizeMoney(value).StringFixed(MoneyDecimalPlaces)
}

func nullableText(value string) any {
	if strings.TrimSpace(value) == "" {
		return nil
	}
	return value
}

func nullableTime(value *time.Time) any {
	if value == nil {
		return nil
	}
	return value.UTC()
}

func operationPayload(options OperationUsageOptions, metadata CreditMetadata) (metadataJSON, measuresJSON, dimensionsJSON json.RawMessage, err error) {
	dimensions := make(map[string]any, len(options.Dimensions)+2)
	for key, value := range options.Dimensions {
		dimensions[key] = value
	}
	if options.Model != "" {
		if _, exists := dimensions["model"]; !exists {
			dimensions["model"] = options.Model
		}
	}
	if options.Region != "" {
		if _, exists := dimensions["region"]; !exists {
			dimensions["region"] = options.Region
		}
	}
	metadataJSON, err = marshalCreditMetadata(metadata)
	if err != nil {
		return nil, nil, nil, err
	}
	measuresJSON, err = marshalMeasures(options.Measures)
	if err != nil {
		return nil, nil, nil, err
	}
	dimensionsJSON, err = marshalDimensions(dimensions)
	if err != nil {
		return nil, nil, nil, err
	}
	return metadataJSON, measuresJSON, dimensionsJSON, nil
}

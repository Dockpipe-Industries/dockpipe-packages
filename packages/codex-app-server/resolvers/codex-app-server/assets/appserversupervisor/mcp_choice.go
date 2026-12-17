package appserversupervisor

import (
	"encoding/json"
	"maps"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"

	"dockpipe.packages/codex-app-server/providersession"
)

const mcpChoiceRequest = "mcpServer/elicitation/request"
const maxMCPAnswers = 14

var mcpChoiceName = regexp.MustCompile(`^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$`)

// Elicitations carry no item ID. Only bind them to a single, named, active
// tool call. Keep unrelated tool events usable if their metadata is absent.
func mcpChoiceOrigin(raw json.RawMessage) (string, string) {
	var event struct {
		Item json.RawMessage `json:"item"`
	}
	var tool struct {
		Server string `json:"server"`
		Tool   string `json:"tool"`
	}
	if !uniqueJSONObjectKeys(raw, "item", "threadId", "turnId") || json.Unmarshal(raw, &event) != nil ||
		!uniqueJSONObjectKeys(event.Item, "server", "tool", "id", "type") || json.Unmarshal(event.Item, &tool) != nil ||
		!mcpChoiceName.MatchString(tool.Server) || !mcpChoiceName.MatchString(tool.Tool) {
		return "", ""
	}
	return tool.Server, tool.Tool
}

// Keep required fields in server order. Sort optional fields so JSON object
// iteration cannot change the choice order or the question identifier.
func mcpFieldOrder(properties map[string]json.RawMessage, required []string) ([]string, bool) {
	if len(properties) == 0 || len(properties) > 8 || len(required) > len(properties) {
		return nil, false
	}
	seen := make(map[string]bool)
	for name := range properties {
		key := strings.ToLower(name)
		if !mcpChoiceName.MatchString(name) || seen[key] {
			return nil, false
		}
		seen[key] = true
	}
	mandatory := make(map[string]bool)
	for _, name := range required {
		if properties[name] == nil || mandatory[name] {
			return nil, false
		}
		mandatory[name] = true
	}
	var optional []string
	for name := range properties {
		if !mandatory[name] {
			optional = append(optional, name)
		}
	}
	sort.Strings(optional)
	return append(required, optional...), true
}

// Treat the declaration as an identifier only. All other schema keywords
// still pass through the same bounded form parser. Never resolve a URL.
func supportedMCPDialect(dialect *string) bool {
	if dialect == nil {
		return true
	}
	switch *dialect {
	case "https://json-schema.org/draft/2020-12/schema",
		"https://json-schema.org/draft/2019-09/schema",
		"http://json-schema.org/draft-07/schema#":
		return true
	default:
		return false
	}
}

// Reject constraints or suggestions that cannot be shown faithfully in the review.
func parseMCPChoice(raw json.RawMessage) (providerUserInputQuestion, string, bool) {
	var request struct {
		Mode    string          `json:"mode"`
		Server  string          `json:"serverName"`
		Message string          `json:"message"`
		Schema  json.RawMessage `json:"requestedSchema"`
	}
	fields, ok := objectFields(raw, "threadId", "turnId", "serverName", "mode", "message", "requestedSchema", "_meta")
	if !ok || presentJSON(fields["_meta"]) || json.Unmarshal(raw, &request) != nil ||
		request.Mode != "form" || !mcpChoiceName.MatchString(request.Server) {
		return providerUserInputQuestion{}, "", false
	}
	message, ok := userInputDisplayMetadata(request.Message, 200, true)
	if !ok || message == "" || message != request.Message {
		return providerUserInputQuestion{}, "", false
	}
	var schema struct {
		Dialect    *string         `json:"$schema"`
		Type       string          `json:"type"`
		Properties json.RawMessage `json:"properties"`
		Required   []string        `json:"required"`
	}
	if _, ok := objectFields(request.Schema, "$schema", "type", "properties", "required"); !ok ||
		json.Unmarshal(request.Schema, &schema) != nil || schema.Type != "object" || !supportedMCPDialect(schema.Dialect) {
		return providerUserInputQuestion{}, "", false
	}
	// Present complete answers so Decline and Cancel always apply to the
	// whole request. Never offer a truncated set of combinations.
	var properties map[string]json.RawMessage
	if !uniqueJSONObjectKeys(schema.Properties) || json.Unmarshal(schema.Properties, &properties) != nil {
		return providerUserInputQuestion{}, "", false
	}
	names, ok := mcpFieldOrder(properties, schema.Required)
	if !ok {
		return providerUserInputQuestion{}, "", false
	}
	answers := []map[string]any{{}}
	titles := make(map[string]map[string]string)
	details := make(map[string]map[string]string)
	defaults := make(map[string]any)
	var labels []string
	for index, name := range names {
		fieldTitles := make(map[string]string)
		fieldDetails := make(map[string]string)
		rawField := properties[name]
		property, ok := objectFields(rawField, "type", "enum", "enumNames", "oneOf", "title", "description",
			"minimum", "maximum", "items", "minItems", "maxItems", "default")
		if !ok {
			return providerUserInputQuestion{}, "", false
		}
		suggestion := property["default"]
		delete(property, "default")
		values := mcpFieldValues(rawField, property, fieldTitles, fieldDetails)
		optional := index >= len(schema.Required)
		count := len(values)
		label := name
		if optional {
			count++
			label += " (optional)"
		}
		labels = append(labels, label)
		if len(values) == 0 || len(answers)*count > maxMCPAnswers {
			return providerUserInputQuestion{}, "", false
		}
		if suggestion != nil {
			value, valid := mcpSuggestedValue(suggestion, values)
			if !valid {
				return providerUserInputQuestion{}, "", false
			}
			defaults[name] = value
		}
		if len(fieldTitles) > 0 {
			titles[name] = fieldTitles
		}
		if len(fieldDetails) > 0 {
			details[name] = fieldDetails
		}
		var expanded []map[string]any
		for _, answer := range answers {
			if optional {
				// Omission leaves the key absent, distinct from false, zero and null.
				expanded = append(expanded, answer)
			}
			for _, value := range values {
				content := maps.Clone(answer)
				content[name] = value
				expanded = append(expanded, content)
			}
		}
		answers = expanded
	}

	question := providerUserInputQuestion{id: strings.Join(labels, ", "), summary: message}
	if len(defaults) > 0 {
		encoded, err := json.Marshal(defaults)
		if err != nil {
			return providerUserInputQuestion{}, "", false
		}
		question.summary += " Server defaults (not selected): " + string(encoded)
	}
	if len(details) > 0 {
		encoded, err := json.Marshal(details)
		if err != nil {
			return providerUserInputQuestion{}, "", false
		}
		question.summary += " Server field details: " + string(encoded)
	}
	if len(titles) > 0 {
		// Single-choice clients display the question and exact answer labels.
		// Keep server titles separate from the values returned on acceptance.
		encoded, err := json.Marshal(titles)
		if err != nil {
			return providerUserInputQuestion{}, "", false
		}
		question.summary += " Server labels by field and value: " + string(encoded)
	}
	question.options = []providerUserInputOption{
		{label: "Decline request", answer: "decline"},
		{label: "Cancel request", answer: "cancel"},
	}
	for _, content := range answers {
		encoded, err := json.Marshal(content)
		if err != nil {
			return providerUserInputQuestion{}, "", false
		}
		label := "Send: " + string(encoded)
		if len(content) == 0 {
			label = "Accept with no fields: {}"
		} else if len(names) == 1 && len(schema.Required) == 1 {
			switch value := content[question.id].(type) {
			case bool:
				label = "Send boolean: " + strconv.FormatBool(value)
			case int64:
				label = "Send integer: " + strconv.FormatInt(value, 10)
			case string:
				label = "Send value: " + value
			}
		}
		if len(label) > 128 {
			return providerUserInputQuestion{}, "", false
		}
		question.options = append(question.options, providerUserInputOption{label: label, answer: string(encoded)})
	}
	return question, request.Server, true
}

func validMCPLabel(value string) bool {
	display, ok := userInputDisplayMetadata(value, 128, true)
	return ok && display != "" && display == value
}

// App Server serializes these bounds as doubles. Read the decimal spelling
// directly so a fractional constraint cannot round to an integer.
func mcpIntegerBound(raw json.RawMessage) (int64, bool) {
	const largestExact = 1<<53 - 1
	number := strings.TrimSpace(string(raw))
	if !json.Valid(raw) || number == "" {
		return 0, false
	}
	unsigned, negative := strings.CutPrefix(number, "-")
	if unsigned[0] < '0' || unsigned[0] > '9' {
		return 0, false
	}
	mantissa, power, scientific := strings.Cut(strings.ToLower(unsigned), "e")
	whole, fraction, _ := strings.Cut(mantissa, ".")
	digits := strings.TrimLeft(whole+fraction, "0")
	if digits == "" {
		return 0, true
	}

	// Adjust the decimal point without allocating an exponent-sized integer.
	var exponent int64
	if scientific {
		var err error
		exponent, err = strconv.ParseInt(power, 10, 32)
		if err != nil {
			return 0, false
		}
	}
	point := int64(len(digits)) - int64(len(fraction)) + exponent
	if point < 1 || point > 16 {
		return 0, false
	}
	if point < int64(len(digits)) {
		if strings.TrimRight(digits[point:], "0") != "" {
			return 0, false
		}
		digits = digits[:point]
	} else {
		digits += strings.Repeat("0", int(point)-len(digits))
	}
	value, err := strconv.ParseInt(digits, 10, 64)
	if negative {
		value = -value
	}
	return value, err == nil && value >= -largestExact && value <= largestExact
}

// Only display a default that exactly matches a complete offered value.
// Never add it to an answer or change the order of the options.
func mcpSuggestedValue(raw json.RawMessage, values []any) (any, bool) {
	if len(values) == 0 || !presentJSON(raw) {
		return nil, false
	}
	var candidate any
	switch values[0].(type) {
	case int64:
		integer, ok := mcpIntegerBound(raw)
		if !ok {
			return nil, false
		}
		candidate = integer
	case []string:
		var selected []string
		if json.Unmarshal(raw, &selected) != nil {
			return nil, false
		}
		for _, value := range values {
			if slices.Equal(value.([]string), selected) {
				return value, true
			}
		}
		return nil, false
	case bool:
		var flag bool
		if json.Unmarshal(raw, &flag) != nil {
			return nil, false
		}
		candidate = flag
	case string:
		var name string
		if json.Unmarshal(raw, &name) != nil {
			return nil, false
		}
		candidate = name
	default:
		return nil, false
	}
	return candidate, slices.Contains(values, candidate)
}

func mcpFieldValues(raw json.RawMessage, property map[string]json.RawMessage, titles, details map[string]string) []any {
	var choice struct {
		Type   string            `json:"type"`
		Values []string          `json:"enum"`
		Names  []string          `json:"enumNames"`
		Titled []json.RawMessage `json:"oneOf"`
	}
	if json.Unmarshal(raw, &choice) != nil {
		return nil
	}
	for _, key := range []string{"title", "description"} {
		if presentJSON(property[key]) {
			var text string
			if json.Unmarshal(property[key], &text) != nil || !validMCPLabel(text) {
				return nil
			}
			details[key] = text
		}
		delete(property, key)
	}
	if choice.Type == "array" {
		return mcpMultiSelect(property, titles)
	}
	if choice.Type == "boolean" && len(property) == 1 {
		return []any{false, true}
	}
	if choice.Type == "integer" && len(property) == 3 {
		minimum, minOK := mcpIntegerBound(property["minimum"])
		maximum, maxOK := mcpIntegerBound(property["maximum"])
		if !minOK || !maxOK || minimum > maximum || maximum-minimum >= maxMCPAnswers {
			return nil
		}
		var values []any
		for value := minimum; value <= maximum; value++ {
			values = append(values, value)
		}
		return values
	}
	// Legacy labels are positional. Never infer a partial mapping or
	// combine them with the titles embedded in oneOf.
	if _, exists := property["enumNames"]; exists {
		if property["enum"] == nil || property["oneOf"] != nil {
			return nil
		}
		if choice.Names != nil && len(choice.Names) != len(choice.Values) {
			return nil
		}
		delete(property, "enumNames")
	}
	if choice.Type != "string" || len(property) != 2 {
		return nil
	}
	var values []any
	for _, value := range mcpEnumValues(choice.Values, choice.Titled, titles) {
		values = append(values, value)
	}
	for index, title := range choice.Names {
		if !validMCPLabel(title) {
			return nil
		}
		titles[choice.Values[index]] = title
	}
	return values
}

func mcpEnumValues(values []string, titled []json.RawMessage, titles map[string]string) []string {
	count := len(values) + len(titled)
	if count == 0 || count > maxMCPAnswers {
		return nil
	}
	for _, item := range titled {
		fields, ok := objectFields(item, "const", "title")
		var value, title string
		if !ok || json.Unmarshal(fields["const"], &value) != nil || json.Unmarshal(fields["title"], &title) != nil {
			return nil
		}
		if !validMCPLabel(title) {
			return nil
		}
		values = append(values, value)
		titles[value] = title
	}
	seen := make(map[string]bool)
	for _, value := range values {
		key := strings.ToLower(value)
		if !mcpChoiceName.MatchString(value) || seen[key] {
			return nil
		}
		seen[key] = true
	}
	return values
}

func mcpMultiSelect(property map[string]json.RawMessage, titles map[string]string) []any {
	for key := range property {
		switch key {
		case "type", "items", "minItems", "maxItems":
		default:
			return nil
		}
	}
	raw := property["items"]
	fields, ok := objectFields(raw, "type", "enum", "anyOf")
	var items struct {
		Type   string            `json:"type"`
		Values []string          `json:"enum"`
		Titled []json.RawMessage `json:"anyOf"`
	}
	if !ok || json.Unmarshal(raw, &items) != nil {
		return nil
	}
	if fields["anyOf"] != nil {
		if len(fields) != 1 {
			return nil
		}
	} else if items.Type != "string" || fields["enum"] == nil {
		return nil
	}
	values := mcpEnumValues(items.Values, items.Titled, titles)
	if len(values) == 0 {
		return nil
	}
	var minimum uint64
	maximum := uint64(len(values))
	if bound := property["minItems"]; bound != nil && json.Unmarshal(bound, &minimum) != nil {
		return nil
	}
	if bound := property["maxItems"]; bound != nil && json.Unmarshal(bound, &maximum) != nil {
		return nil
	}
	maximum = min(maximum, uint64(len(values)))
	if minimum > maximum {
		return nil
	}

	// Enumerate distinct subsets in server order, shortest first. Stop as
	// soon as a complete review would exceed the question's choice budget.
	var answers []any
	var selected []string
	var selectValues func([]string, int) bool
	selectValues = func(remaining []string, needed int) bool {
		if needed == 0 {
			if len(answers) == maxMCPAnswers {
				return false
			}
			answers = append(answers, append([]string{}, selected...))
			return true
		}
		for index := 0; index <= len(remaining)-needed; index++ {
			selected = append(selected, remaining[index])
			if !selectValues(remaining[index+1:], needed-1) {
				return false
			}
			selected = selected[:len(selected)-1]
		}
		return true
	}
	for size := int(minimum); size <= int(maximum); size++ {
		if !selectValues(values, size) {
			return nil
		}
	}
	return answers
}

func mcpChoiceResult(response providersession.UserInputResponse, question pendingUserInputQuestion) (map[string]any, bool) {
	if len(response.SelectedOptionRefs) != 1 || response.Text != "" || len(response.Additional) != 0 {
		return nil, false
	}
	action := question.answerByOption[response.SelectedOptionRefs[0]]
	if action == "decline" || action == "cancel" {
		return map[string]any{"action": action}, true
	}
	// The client supplied only an opaque option reference. The encoded
	// answer was constructed locally from the exact reviewed field values.
	if action == "" {
		return nil, false
	}
	return map[string]any{"action": "accept", "content": json.RawMessage(action)}, true
}

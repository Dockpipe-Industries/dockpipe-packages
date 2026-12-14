package appserversupervisor

import "encoding/json"

// Use the same image eligibility rule as dispatch. Unknown inputs must not
// imply that a model accepts images or that it only accepts text.
func inspectionModelDetails(model modelCatalogEntry) string {
	label := model.ID
	if model.IsDefault {
		label += " · Provider default"
	}
	if model.acceptsImages() {
		return label + "\nInputs · Text and images"
	}
	var modalities []string
	if json.Unmarshal(model.InputModalities, &modalities) == nil && len(modalities) == 1 && modalities[0] == "text" {
		return label + "\nInputs · Text only"
	}
	return label + "\nInputs · Unknown"
}

// The provider's capability flags are descriptive. They do not change
// tool configuration, the selected model, or the permissions for a turn.
func projectModelProviderCapabilities(raw json.RawMessage) ([]InspectionOption, error) {
	var capabilities struct {
		ImageGeneration *bool `json:"imageGeneration"`
		NamespaceTools  *bool `json:"namespaceTools"`
		WebSearch       *bool `json:"webSearch"`
	}
	if !uniqueJSONObjectKeys(raw, "imageGeneration", "namespaceTools", "webSearch") ||
		json.Unmarshal(raw, &capabilities) != nil {
		return nil, errInspectionResponse
	}

	var rows []InspectionOption
	for _, feature := range []struct {
		id        string
		label     string
		supported *bool
	}{
		{"imageGeneration", "Image generation", capabilities.ImageGeneration},
		{"namespaceTools", "Namespaced tools", capabilities.NamespaceTools},
		{"webSearch", "Web search", capabilities.WebSearch},
	} {
		if feature.supported == nil {
			return nil, errInspectionResponse
		}
		description := "Not supported"
		if *feature.supported {
			description = "Supported"
		}
		rows = append(rows, InspectionOption{ID: feature.id, Text: feature.label + " · " + description})
	}
	return rows, nil
}

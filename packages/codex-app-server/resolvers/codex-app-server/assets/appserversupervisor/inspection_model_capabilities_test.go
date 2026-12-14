package appserversupervisor

import (
	"encoding/json"
	"errors"
	"testing"
)

func TestModelDetailsReflectDispatchInputs(t *testing.T) {
	for _, test := range []struct {
		modalities string
		want       string
	}{
		{`["text"]`, "Text only"},
		{`["text","image"]`, "Text and images"},
		{`["image","text"]`, "Text and images"},
		{`["image"]`, "Unknown"},
		{`["image","text","audio"]`, "Unknown"},
		{`["text","text"]`, "Unknown"},
		{`null`, "Unknown"},
		{"", "Unknown"},
	} {
		model := modelCatalogEntry{ID: "sample", InputModalities: json.RawMessage(test.modalities)}
		if got := inspectionModelDetails(model); got != "sample\nInputs · "+test.want {
			t.Errorf("modalities %s produced %q", test.modalities, got)
		}
	}
}

func TestModelProviderCapabilitiesRequireUnambiguousFlags(t *testing.T) {
	for _, raw := range []string{
		`{"imageGeneration":true,"namespaceTools":false}`,
		`{"imageGeneration":true,"namespaceTools":false,"webSearch":null}`,
		`{"imageGeneration":"true","namespaceTools":false,"webSearch":false}`,
		`{"imageGeneration":false,"namespaceTools":false,"webSearch":false,"webSearch":true}`,
		`{"imageGeneration":false,"namespaceTools":false,"WebSearch":true}`,
	} {
		options, err := projectModelProviderCapabilities(json.RawMessage(raw))
		if !errors.Is(err, errInspectionResponse) || options != nil {
			t.Errorf("invalid provider capabilities %s produced %+v, %v", raw, options, err)
		}
	}
}

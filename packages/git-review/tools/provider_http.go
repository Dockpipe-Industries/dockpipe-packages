package hostedreview

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
)

func rejectReviewRedirect(*http.Request, []*http.Request) error {
	return http.ErrUseLastResponse
}

func getReviewJSON(ctx context.Context, client *http.Client, address, provider, token string, output any) (bool, error) {
	body, headers, err := getReviewPage(ctx, client, address, provider, token, "application/json")
	if err != nil {
		return false, err
	}
	if json.Unmarshal(body, output) != nil {
		return false, fmt.Errorf("%s returned invalid review data", provider)
	}
	return headers.Get("X-Next-Page") != "", nil
}

func getReviewPage(ctx context.Context, client *http.Client, address, provider, token, accept string) ([]byte, http.Header, error) {
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, address, nil)
	if err != nil {
		return nil, nil, err
	}
	request.Header.Set("Accept", accept)
	if token != "" {
		request.Header.Set("Authorization", "Bearer "+token)
	}

	response, err := client.Do(request)
	if err != nil {
		return nil, nil, fmt.Errorf("cannot reach %s: %w", provider, err)
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return nil, nil, fmt.Errorf("%s returned HTTP %d", provider, response.StatusCode)
	}

	body, err := io.ReadAll(io.LimitReader(response.Body, reviewResponseLimit+1))
	if err != nil {
		return nil, nil, fmt.Errorf("cannot read %s review: %w", provider, err)
	}
	if len(body) > reviewResponseLimit {
		return nil, nil, fmt.Errorf("%s review page exceeds the response limit", provider)
	}
	return body, response.Header, nil
}

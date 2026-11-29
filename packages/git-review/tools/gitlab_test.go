package hostedreview

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"
)

func TestGitLabKeepsRevisionBoundThreads(t *testing.T) {
	head := strings.Repeat("a", 40)
	base := strings.Repeat("b", 40)
	revision := fmt.Sprintf(`"head_sha":%q,"base_sha":%q,"start_sha":%q`, head, base, base)
	metadata := fmt.Sprintf(`{"iid":7,"web_url":"https://gitlab.com/team/sub/project/-/merge_requests/7","state":"opened","diff_refs":{%s}}`, revision)
	var metadataReads int
	transport := reviewTransport(func(request *http.Request) (*http.Response, error) {
		if request.Method != http.MethodGet || request.URL.Host != "gitlab.com" ||
			request.Header.Get("Authorization") != "Bearer fixture-token" ||
			!strings.Contains(request.URL.EscapedPath(), "team%2Fsub%2Fproject") {
			t.Fatalf("unexpected request: %s", request.URL)
		}

		body := metadata
		switch {
		case strings.HasSuffix(request.URL.Path, "/diffs"):
			body = `[{"old_path":"a.txt","new_path":"a.txt","diff":"@@ -1 +1 @@\n-old\n+new"}]`
		case strings.HasSuffix(request.URL.Path, "/discussions"):
			body = fmt.Sprintf(`[{"notes":[{"id":1,"body":"note"}]},{"notes":[
				{"id":2,"body":"inline","position":{%s,"new_path":"a.txt","new_line":1}},
				{"id":3,"body":"reply"}
			]}]`, revision)
		default:
			metadataReads++
		}

		return &http.Response{StatusCode: 200, Header: http.Header{}, Body: io.NopCloser(strings.NewReader(body))}, nil
	})

	result, err := readGitLab(context.Background(), transport, Repository{
		Provider: "gitlab", WebURL: "https://gitlab.com/team/sub/project",
	}, 7, "fixture-token")
	if err != nil {
		t.Fatal(err)
	}
	if metadataReads != 2 || len(result.Files) != 1 || len(result.Comments) != 1 || len(result.Inline) != 2 {
		t.Fatalf("unexpected review: %+v", result)
	}
	if result.Inline[0].CommitID != head || result.Inline[1].InReplyToID != 2 {
		t.Fatalf("inline anchor or reply missing: %+v", result.Inline)
	}
}

package hostedreview

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"
)

func TestBitbucketDiffRedirectStaysOnRepository(t *testing.T) {
	const apiRepo = "/2.0/repositories/work/repo"
	const pull = apiRepo + "/pullrequests/8"
	metadata := `{"id":8,"state":"OPEN","links":{"html":{"href":"https://bitbucket.org/work/repo/pull-requests/8"}},"source":{"commit":{"hash":"aaaaaaaaaaaa"}},"destination":{"commit":{"hash":"bbbbbbbbbbbb"}}}`
	for _, attack := range []bool{false, true} {
		t.Run(fmt.Sprintf("reject redirect=%t", attack), func(t *testing.T) {
			transport := reviewTransport(func(request *http.Request) (*http.Response, error) {
				if request.URL.Host != "api.bitbucket.org" || request.Header.Get("Authorization") != "Bearer fixture" {
					t.Fatalf("unexpected request target: %s", request.URL)
				}
				switch request.URL.Path {
				case pull:
					return fixtureReviewResponse(200, metadata), nil
				case pull + "/diffstat":
					if attack {
						return fixtureReviewRedirect("https://api.bitbucket.org/2.0/repositories/other/repo/diffstat/rev"), nil
					}
					return fixtureReviewRedirect("https://api.bitbucket.org" + apiRepo + "/diffstat/rev"), nil
				case apiRepo + "/diffstat/rev":
					return fixtureReviewResponse(200, `{"values":[{"status":"modified","old":{"path":"a.txt"},"new":{"path":"a.txt"}}]}`), nil
				case pull + "/comments":
					return fixtureReviewResponse(200, `{"values":[{"id":1,"content":{"html":"<p>inline</p>"},"inline":{"path":"a.txt","to":1}},{"id":2,"parent":{"id":1}}]}`), nil
				case pull + "/diff":
					return fixtureReviewRedirect("https://api.bitbucket.org" + apiRepo + "/diff/rev"), nil
				case apiRepo + "/diff/rev":
					diff := "diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-old\n+new"
					return fixtureReviewResponse(200, diff), nil
				default:
					t.Fatalf("unexpected request path: %s", request.URL.Path)
					return nil, nil
				}
			})
			repository := Repository{Provider: "bitbucket", WebURL: "https://bitbucket.org/work/repo"}
			result, err := readBitbucket(context.Background(), transport, repository, 8, "fixture")
			if attack {
				if err == nil {
					t.Fatal("accepted a cross-repository redirect")
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if len(result.Files) != 1 || !strings.Contains(result.Files[0].Patch, "+new") ||
				len(result.Inline) != 2 || result.Inline[0].OriginalLine != 1 ||
				result.Inline[0].CommitID != "" || result.Inline[1].InReplyToID != 1 {
				t.Fatalf("unexpected review: %+v", result)
			}
		})
	}
}

func TestBitbucketPatchesKeepSpacesInHeaderPaths(t *testing.T) {
	for _, test := range []struct {
		name string
		old  string
		new  string
	}{
		{name: "unquoted", old: "a/a b.txt\t", new: "b/a b.txt\t"},
		{name: "quoted", old: "\"a/a b.txt\"\t", new: "\"b/a b.txt\"\t"},
	} {
		t.Run(test.name, func(t *testing.T) {
			raw := fmt.Sprintf("diff --git a/a b.txt b/a b.txt\n--- %s\n+++ %s\n@@ -1 +1 @@\n-old\n+new", test.old, test.new)
			if !strings.Contains(bitbucketPatches(raw)["a b.txt"], "+new") {
				t.Fatal("patch was lost for a filename with spaces")
			}
		})
	}
}

func TestAzureReviewKeepsIterationFilesAndThreads(t *testing.T) {
	head := strings.Repeat("a", 40)
	base := strings.Repeat("b", 40)
	metadata := fmt.Sprintf(`{"pullRequestId":12,"status":"active","repository":{"id":"repo-id","name":"repo"},"lastMergeSourceCommit":{"commitId":%q},"lastMergeTargetCommit":{"commitId":%q}}`, head, base)
	transport := reviewTransport(func(request *http.Request) (*http.Response, error) {
		if request.URL.Host != "dev.azure.com" || request.URL.Query().Get("api-version") != "7.1" {
			t.Fatalf("unexpected request: %s", request.URL)
		}

		switch {
		case strings.HasSuffix(request.URL.Path, "/pullRequests/12"):
			return fixtureReviewResponse(200, metadata), nil
		case strings.HasSuffix(request.URL.Path, "/iterations"):
			iteration := fmt.Sprintf(`{"value":[{"id":2,"sourceRefCommit":{"commitId":%q},"targetRefCommit":{"commitId":%q}}]}`, head, base)
			return fixtureReviewResponse(200, iteration), nil
		case strings.HasSuffix(request.URL.Path, "/iterations/2/changes"):
			return fixtureReviewResponse(200, `{"changeEntries":[{"changeType":"edit","item":{"path":"/file"}}]}`), nil
		case strings.HasSuffix(request.URL.Path, "/threads"):
			threads := `{"value":[{"id":1,"threadContext":{"filePath":"/file","rightFileStart":{"line":5}},"comments":[{"id":1,"content":"thread"},{"id":2,"parentCommentId":1,"content":"reply"}]}]}`
			return fixtureReviewResponse(200, threads), nil
		default:
			t.Fatalf("unexpected request: %s", request.URL)
			return nil, nil
		}
	})

	result, err := readAzure(context.Background(), transport, Repository{
		Provider: "azure-devops", WebURL: "https://dev.azure.com/team/dev%20project/_git/repo",
	}, 12, "fixture")
	if err != nil {
		t.Fatal(err)
	}
	if result.PullRequest.State != "open" || len(result.Files) != 1 ||
		result.Files[0].Filename != "file" || len(result.Inline) != 2 ||
		result.Inline[0].OriginalLine != 5 || result.Inline[1].InReplyToID != result.Inline[0].ID {
		t.Fatalf("unexpected review: %+v", result)
	}
}

func fixtureReviewResponse(status int, body string) *http.Response {
	return &http.Response{StatusCode: status, Header: http.Header{}, Body: io.NopCloser(strings.NewReader(body))}
}

func fixtureReviewRedirect(location string) *http.Response {
	response := fixtureReviewResponse(http.StatusFound, "")
	response.Header.Set("Location", location)
	return response
}

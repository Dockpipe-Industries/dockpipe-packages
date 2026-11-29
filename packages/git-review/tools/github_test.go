package hostedreview

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"reflect"
	"strings"
	"testing"
)

type reviewTransport func(*http.Request) (*http.Response, error)

func (transport reviewTransport) RoundTrip(request *http.Request) (*http.Response, error) {
	return transport(request)
}

func TestGitHubReviewKeepsRichCommentsAndRejectsChangedDiff(t *testing.T) {
	const head = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	const base = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
	const changed = "cccccccccccccccccccccccccccccccccccccccc"
	repository := Repository{Provider: "github", WebURL: "https://github.com/team/project"}

	for _, test := range []struct {
		name           string
		headRepository string
		headRef        string
		finalHead      string
		fileCount      int
	}{
		{name: "stable with more files than fit on one page", headRepository: "team/project",
			headRef: head, finalHead: head, fileCount: githubPageSize + 1},
		{name: "fork stays pinned even if the ref moves and moves back", headRepository: "fork-owner/project",
			headRef: "fork-owner:" + head, finalHead: head, fileCount: 1},
		{name: "push while opening", headRepository: "team/project", headRef: head, finalHead: changed, fileCount: 1},
	} {
		t.Run(test.name, func(t *testing.T) {
			comparePath := "/repos/team/project/compare/" + base + "..." + test.headRef + "?per_page=1&page=1"
			var paths []string
			metadataReads := 0
			transport := reviewTransport(func(request *http.Request) (*http.Response, error) {
				if request.URL.Host != "api.github.com" || request.Method != http.MethodGet ||
					request.Header.Get("Authorization") != "" {
					t.Fatal("unexpected provider request")
				}
				if request.Header.Get("Accept") != "application/vnd.github.full+json" {
					t.Fatal("request did not ask for rendered comment bodies")
				}

				path := request.URL.RequestURI()
				paths = append(paths, path)
				var body string
				switch path {
				case "/repos/team/project/pulls/12":
					sha := head
					if metadataReads > 0 {
						sha = test.finalHead
					}
					metadataReads++
					body = fmt.Sprintf(`{"number":12,"title":"Change","head":{"sha":%q,"repo":{"full_name":%q}},"base":{"sha":%q,"repo":{"full_name":"team/project"}},"changed_files":2,"comments":1,"review_comments":1}`, sha, test.headRepository, base)
				case comparePath:
					files := []string{`{"filename":"src/app.go","patch":"@@ -1 +1 @@\n-old\n+new"}`}
					for i := 1; i < test.fileCount; i++ {
						files = append(files, fmt.Sprintf(`{"filename":"src/file%d.go"}`, i))
					}
					body = fmt.Sprintf(`{"base_commit":{"sha":%q},"merge_base_commit":{"sha":%q},"files":[%s]}`, base, base, strings.Join(files, ","))
				case "/repos/team/project/issues/12/comments?per_page=30":
					body = `[{"id":32,"user":{"login":"review-bot"},"body_html":"<details><summary>Review info</summary>Report</details>"}]`
				case "/repos/team/project/pulls/12/comments?per_page=30":
					body = fmt.Sprintf(`[{"id":45,"path":"src/app.go","line":1,"side":"RIGHT","commit_id":%q}]`, head)
				default:
					t.Fatalf("unexpected GitHub request %s", path)
				}
				return &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(strings.NewReader(body))}, nil
			})

			result, err := readGitHub(context.Background(), transport, repository, 12)
			expectedPaths := []string{
				"/repos/team/project/pulls/12",
				comparePath,
				"/repos/team/project/issues/12/comments?per_page=30",
				"/repos/team/project/pulls/12/comments?per_page=30",
				"/repos/team/project/pulls/12",
			}
			if !reflect.DeepEqual(paths, expectedPaths) {
				t.Fatalf("unexpected request sequence: %v", paths)
			}
			if test.finalHead == changed {
				if err == nil || result.PullRequest.Number != 0 {
					t.Fatal("a changed diff returned a usable review")
				}
				return
			}

			if err != nil {
				t.Fatal(err)
			}
			if !result.More || result.PullRequest.Head.SHA != head ||
				len(result.Files) != min(test.fileCount, githubPageSize) || result.Files[0].Filename != "src/app.go" ||
				!strings.Contains(result.Files[0].Patch, "+new") || len(result.Inline) != 1 ||
				result.Inline[0].CommitID != head || result.Inline[0].Line != 1 ||
				len(result.Comments) != 1 || !strings.Contains(result.Comments[0].BodyHTML, "<details>") {
				t.Fatalf("review lost its page, revision or comment data: %+v", result)
			}
		})
	}
}

func TestGitHubReviewRejectsUntrustedLocationAndRedirect(t *testing.T) {
	requests := 0
	transport := reviewTransport(func(request *http.Request) (*http.Response, error) {
		requests++
		return &http.Response{
			StatusCode: http.StatusMovedPermanently,
			Header:     http.Header{"Location": []string{"https://elsewhere.example/"}},
			Body:       io.NopCloser(strings.NewReader("")),
		}, nil
	})

	for _, address := range []string{
		"https://github.com/team/../project",
		"https://github.com.attacker.example/team/project",
		"https://operator:password@github.com/team/project",
		"https://github.com/team/project?token=secret",
	} {
		if _, err := readGitHub(context.Background(), transport,
			Repository{Provider: "github", WebURL: address}, 12); err == nil {
			t.Fatal("an untrusted repository URL was accepted")
		}
	}
	if requests != 0 {
		t.Fatal("an untrusted repository URL triggered a request")
	}

	_, err := readGitHub(context.Background(), transport,
		Repository{Provider: "github", WebURL: "https://github.com/team/project"}, 12)
	if err == nil || requests != 1 {
		t.Fatalf("redirect was not rejected: requests=%d error=%v", requests, err)
	}
}

func TestGitHubRevisionFilesRejectsWrongComparisonBase(t *testing.T) {
	const base = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
	const head = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	client := &http.Client{Transport: reviewTransport(func(request *http.Request) (*http.Response, error) {
		if !strings.HasSuffix(request.URL.Path, "/compare/"+base+"..."+head) {
			t.Fatalf("unexpected comparison request: %s", request.URL.Path)
		}

		body := fmt.Sprintf(`{"base_commit":{"sha":%q},"merge_base_commit":{"sha":%q},"files":[{"filename":"wrong.go"}]}`, head, base)
		return fixtureReviewResponse(200, body), nil
	})}
	review := PullRequest{Base: Ref{SHA: base}, Head: Ref{SHA: head}, ChangedFiles: 1}
	files, err := githubRevisionFiles(context.Background(), client, "https://api.github.com/repos/team/project", review)
	if err == nil || files != nil {
		t.Fatalf("accepted files from the wrong comparison: %+v, %v", files, err)
	}
}

// Package hostedreview reads hosted reviews on behalf of the client. A remote
// worker identifies its repository but neither receives a provider token nor
// makes a provider request.
package hostedreview

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"
)

const githubPageSize = 30
const githubResponseBytes = 4 * 1024 * 1024 // One page of provider-generated diffs or rich comments.

var githubRepositoryPath = regexp.MustCompile(`^/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$`)
var githubCommitID = regexp.MustCompile(`^[0-9a-f]{40}$`)

// ReadGitHub loads the first page of a review, its files and both sorts of
// comments. BodyHTML is untrusted content and must be sanitized by the renderer.
func ReadGitHub(ctx context.Context, repository Repository, number int) (Review, error) {
	return readGitHub(ctx, http.DefaultTransport, repository, number)
}

// ReadGitHubAuthenticated uses a client-owned GitHub user token. It is never
// accepted by the worker Git catalog or passed to the rich-content renderer.
func ReadGitHubAuthenticated(ctx context.Context, repository Repository, number int, token string) (Review, error) {
	if !gitHubUserToken.MatchString(token) {
		return Review{}, errors.New("connect your GitHub account before loading this review")
	}
	return readGitHub(ctx, gitHubBearerTransport{token: token}, repository, number)
}

type gitHubBearerTransport struct{ token string }

func (transport gitHubBearerTransport) RoundTrip(request *http.Request) (*http.Response, error) {
	if request.URL.Scheme != "https" || request.URL.Host != "api.github.com" {
		return nil, errors.New("invalid GitHub API destination")
	}
	authenticated := request.Clone(request.Context())
	authenticated.Header.Set("Authorization", "Bearer "+transport.token)
	return http.DefaultTransport.RoundTrip(authenticated)
}

func ValidGitHubReviewTarget(webURL string, number int) bool {
	_, path, err := repositoryLocation(Repository{WebURL: webURL}, "github.com", 2)
	return err == nil && number > 0 && githubRepositoryPath.MatchString("/"+path)
}

func readGitHub(ctx context.Context, transport http.RoundTripper, repository Repository, number int) (Review, error) {
	if repository.Provider != "github" || !ValidGitHubReviewTarget(repository.WebURL, number) {
		return Review{}, errors.New("select a GitHub repository and pull request number")
	}
	repositoryName := strings.TrimPrefix(repository.WebURL, "https://github.com/")

	ctx, cancel := context.WithTimeout(ctx, 12*time.Second)
	defer cancel()
	client := &http.Client{
		Transport:     transport,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}

	result := Review{Provider: "github"}
	base := "https://api.github.com/repos/" + repositoryName
	reviewNumber := strconv.Itoa(number)
	pull := base + "/pulls/" + reviewNumber

	if err := githubJSON(ctx, client, pull, &result.PullRequest); err != nil {
		return Review{}, err
	}
	if result.PullRequest.Number != number || !strings.EqualFold(result.PullRequest.Base.Repo.FullName, repositoryName) ||
		!githubCommitID.MatchString(result.PullRequest.Head.SHA) || !githubCommitID.MatchString(result.PullRequest.Base.SHA) {
		return Review{}, errors.New("GitHub returned a different or invalid review")
	}

	files, err := githubRevisionFiles(ctx, client, base, result.PullRequest)
	if err != nil {
		return Review{}, err
	}
	if len(files) > githubPageSize {
		result.More = true
		files = files[:githubPageSize]
	}
	result.Files = files

	page := "?per_page=" + strconv.Itoa(githubPageSize)
	if err := githubJSON(ctx, client, base+"/issues/"+reviewNumber+"/comments"+page, &result.Comments); err != nil {
		return Review{}, err
	}
	if err := githubJSON(ctx, client, pull+"/comments"+page, &result.Inline); err != nil {
		return Review{}, err
	}
	if len(result.Comments) > githubPageSize || len(result.Inline) > githubPageSize {
		return Review{}, errors.New("GitHub returned more items than the requested page size")
	}

	// A push or base change during the fetch can invalidate diff anchors.
	var final PullRequest
	if err := githubJSON(ctx, client, pull, &final); err != nil {
		return Review{}, err
	}
	if final.Number != result.PullRequest.Number || final.Base.Repo.FullName != result.PullRequest.Base.Repo.FullName ||
		final.Head.SHA != result.PullRequest.Head.SHA || final.Base.SHA != result.PullRequest.Base.SHA {
		return Review{}, errors.New("the pull request changed while loading; refresh the review")
	}

	result.PullRequest = final
	result.More = result.More || len(result.Files) < final.ChangedFiles || len(result.Comments) < final.Comments ||
		len(result.Inline) < final.ReviewComments
	return result, nil
}

func githubRevisionFiles(ctx context.Context, client *http.Client, repositoryAPI string, review PullRequest) ([]ChangedFile, error) {
	head := review.Head.SHA
	headRepository := review.Head.Repo.FullName
	if headRepository != "" && !strings.EqualFold(headRepository, review.Base.Repo.FullName) {
		if !githubRepositoryPath.MatchString("/" + headRepository) {
			return nil, errors.New("GitHub returned an invalid pull request fork")
		}
		owner, _, _ := strings.Cut(headRepository, "/")
		head = owner + ":" + head
	}

	// GitHub includes the comparison's files on page one, independent of the
	// commit page size. Pin both refs to SHAs and request a single commit.
	address := repositoryAPI + "/compare/" + review.Base.SHA + "..." + head + "?per_page=1&page=1"
	var comparison struct {
		Base      Ref           `json:"base_commit"`
		MergeBase Ref           `json:"merge_base_commit"`
		Files     []ChangedFile `json:"files"`
	}
	if err := githubJSON(ctx, client, address, &comparison); err != nil {
		return nil, fmt.Errorf("cannot load the GitHub revision diff: %w", err)
	}
	if comparison.Base.SHA != review.Base.SHA || !githubCommitID.MatchString(comparison.MergeBase.SHA) ||
		(comparison.Files == nil && review.ChangedFiles > 0) {
		return nil, errors.New("GitHub did not return the requested revision diff")
	}
	return comparison.Files, nil
}

func githubJSON(ctx context.Context, client *http.Client, address string, output any) error {
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, address, nil)
	if err != nil {
		return err
	}
	request.Header.Set("Accept", "application/vnd.github.full+json")

	response, err := client.Do(request)
	if err != nil {
		return fmt.Errorf("cannot reach GitHub: %w", err)
	}
	defer response.Body.Close()

	if response.StatusCode != http.StatusOK {
		return fmt.Errorf("GitHub returned HTTP %d", response.StatusCode)
	}
	body, err := io.ReadAll(io.LimitReader(response.Body, githubResponseBytes+1))
	if err != nil {
		return fmt.Errorf("cannot read GitHub response: %w", err)
	}
	if len(body) > githubResponseBytes {
		return errors.New("GitHub review page exceeds the 4 MiB response limit")
	}
	if err := json.Unmarshal(body, output); err != nil {
		return errors.New("GitHub returned invalid review data")
	}
	return nil
}

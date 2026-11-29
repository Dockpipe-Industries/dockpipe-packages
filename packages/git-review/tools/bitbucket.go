package hostedreview

import (
	"context"
	"errors"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"
)

type bitbucketLinks struct {
	HTML   struct{ Href string } `json:"html"`
	Avatar struct{ Href string } `json:"avatar"`
}

type bitbucketText struct {
	Raw  string
	HTML string
}

type bitbucketActor struct {
	DisplayName string `json:"display_name"`
	Nickname    string
	Links       bitbucketLinks
}

func (actor bitbucketActor) reviewActor() Actor {
	name := actor.DisplayName
	if name == "" {
		name = actor.Nickname
	}
	return Actor{Login: name, AvatarURL: actor.Links.Avatar.Href}
}

type bitbucketRef struct {
	Commit struct{ Hash string }
	Branch struct{ Name string }
}

type bitbucketReview struct {
	ID          int
	Title       string
	Description string
	Summary     bitbucketText
	State       string
	Draft       bool
	Links       bitbucketLinks
	Author      bitbucketActor
	Reviewers   []bitbucketActor
	Source      bitbucketRef
	Destination bitbucketRef
}

type bitbucketComment struct {
	ID      int64
	Content bitbucketText
	User    bitbucketActor
	Links   bitbucketLinks
	Created string `json:"created_on"`
	Deleted bool
	Parent  *struct{ ID int64 }
	Inline  *struct {
		Path string
		From int
		To   int
	}
}

var bitbucketRevision = regexp.MustCompile(`^[0-9a-f]{7,40}$`)

func readBitbucket(ctx context.Context, transport http.RoundTripper, repository Repository, number int, token string) (Review, error) {
	location, path, err := repositoryLocation(repository, "bitbucket.org", 2)
	if err != nil || strings.Count(path, "/") != 1 || number < 1 {
		return Review{}, errors.New("select a Bitbucket Cloud repository and pull request number")
	}

	ctx, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()

	apiRepository := "/2.0/repositories/" + path
	webURL := location.String() + "/pull-requests/" + strconv.Itoa(number)
	endpoint := "https://api.bitbucket.org" + apiRepository + "/pullrequests/" + strconv.Itoa(number)
	client := &http.Client{Transport: transport, CheckRedirect: func(request *http.Request, via []*http.Request) error {
		if len(via) != 1 || request.URL.Scheme != "https" || request.URL.Host != "api.bitbucket.org" ||
			request.URL.User != nil || request.URL.Fragment != "" || request.URL.RawPath != "" {
			return http.ErrUseLastResponse
		}
		for _, section := range []string{"diff", "diffstat"} {
			if via[0].URL.Path == apiRepository+"/pullrequests/"+strconv.Itoa(number)+"/"+section &&
				strings.HasPrefix(request.URL.Path, apiRepository+"/"+section+"/") &&
				!strings.Contains(strings.TrimPrefix(request.URL.Path, apiRepository+"/"+section+"/"), "/") {
				return nil
			}
		}
		return http.ErrUseLastResponse
	}}

	var metadata bitbucketReview
	if _, err := getReviewJSON(ctx, client, endpoint, "Bitbucket", token, &metadata); err != nil {
		return Review{}, err
	}
	if metadata.ID != number || metadata.Links.HTML.Href != webURL ||
		!bitbucketRevision.MatchString(metadata.Source.Commit.Hash) ||
		!bitbucketRevision.MatchString(metadata.Destination.Commit.Hash) {
		return Review{}, errors.New("Bitbucket returned a different or invalid pull request")
	}

	var files struct {
		Next   string
		Values []struct {
			Status string
			Old    *struct{ Path string }
			New    *struct{ Path string }
		}
	}
	if _, err := getReviewJSON(ctx, client, endpoint+"/diffstat?pagelen=30", "Bitbucket", token, &files); err != nil {
		return Review{}, err
	}
	var comments struct {
		Next   string
		Values []bitbucketComment
	}
	if _, err := getReviewJSON(ctx, client, endpoint+"/comments?pagelen=30", "Bitbucket", token, &comments); err != nil {
		return Review{}, err
	}
	if len(files.Values) > reviewPageSize || len(comments.Values) > reviewPageSize {
		return Review{}, errors.New("Bitbucket exceeded the requested review page size")
	}

	rawDiff, _, err := getReviewPage(ctx, client, endpoint+"/diff", "Bitbucket", token, "text/plain")
	if err != nil {
		return Review{}, err
	}

	var current bitbucketReview
	if _, err := getReviewJSON(ctx, client, endpoint, "Bitbucket", token, &current); err != nil {
		return Review{}, err
	}
	if current.ID != metadata.ID || current.Links.HTML.Href != metadata.Links.HTML.Href ||
		current.Source.Commit != metadata.Source.Commit || current.Destination.Commit != metadata.Destination.Commit {
		return Review{}, errors.New("the pull request changed while loading; refresh the review")
	}

	result := Review{Provider: "bitbucket", More: files.Next != "" || comments.Next != ""}
	state := strings.ToLower(metadata.State)
	result.PullRequest = PullRequest{
		Number: number, Title: metadata.Title, Body: metadata.Description, BodyHTML: metadata.Summary.HTML,
		HTMLURL: webURL, State: state, Draft: metadata.Draft, Merged: state == "merged",
		User: metadata.Author.reviewActor(), ChangedFiles: len(files.Values),
		Base: Ref{SHA: metadata.Destination.Commit.Hash, Label: metadata.Destination.Branch.Name},
		Head: Ref{SHA: metadata.Source.Commit.Hash, Label: metadata.Source.Branch.Name},
	}
	result.PullRequest.Base.Repo.FullName = path
	for _, reviewer := range metadata.Reviewers {
		result.PullRequest.RequestedReviewers = append(result.PullRequest.RequestedReviewers, reviewer.reviewActor())
	}
	patches := bitbucketPatches(string(rawDiff))
	for _, file := range files.Values {
		change := ChangedFile{Status: file.Status}
		if file.New != nil {
			change.Filename = file.New.Path
		} else if file.Old != nil {
			change.Filename = file.Old.Path
		}
		if change.Filename == "" {
			return Review{}, errors.New("Bitbucket returned a file with no path")
		}
		if file.Old != nil && file.Old.Path != change.Filename {
			change.PreviousFilename = file.Old.Path
		}
		change.Patch = patches[change.Filename]
		result.Files = append(result.Files, change)
	}

	byID := make(map[int64]bitbucketComment, len(comments.Values))
	for _, note := range comments.Values {
		byID[note.ID] = note
	}
	for _, note := range comments.Values {
		if note.Deleted {
			continue
		}
		comment := Comment{ID: note.ID, HTMLURL: note.Links.HTML.Href, Body: note.Content.Raw,
			BodyHTML: note.Content.HTML, User: note.User.reviewActor(), CreatedAt: note.Created}
		if note.Parent != nil {
			comment.InReplyToID = note.Parent.ID
		}
		root := note
		for hops := 0; root.Inline == nil && root.Parent != nil && hops < len(byID); hops++ {
			root = byID[root.Parent.ID]
		}
		if root.Inline == nil {
			result.Comments = append(result.Comments, comment)
			continue
		}
		comment.Path = root.Inline.Path
		comment.OriginalLine = root.Inline.To
		if comment.OriginalLine == 0 {
			comment.OriginalLine = root.Inline.From
		}
		// Bitbucket does not return the inline anchor's diff revision.
		result.Inline = append(result.Inline, comment)
	}
	result.PullRequest.Comments = len(result.Comments)
	result.PullRequest.ReviewComments = len(result.Inline)
	return result, nil
}

func bitbucketPatches(raw string) map[string]string {
	patches := make(map[string]string)
	for _, file := range strings.Split("\n"+raw, "\ndiff --git ") {
		header, hunks, found := strings.Cut(file, "\n@@ ")
		if !found {
			continue
		}
		path := ""
		for _, line := range strings.Split(header, "\n") {
			if strings.HasPrefix(line, "+++ ") {
				if next := bitbucketDiffPath(strings.TrimPrefix(line, "+++ "), "b/"); next != "" {
					path = next
				}
			}
			if strings.HasPrefix(line, "--- ") && path == "" {
				path = bitbucketDiffPath(strings.TrimPrefix(line, "--- "), "a/")
			}
		}
		if path != "" {
			patches[path] = "@@ " + strings.TrimSuffix(hunks, "\n")
		}
	}
	return patches
}

func bitbucketDiffPath(value, prefix string) string {
	value = strings.TrimSuffix(value, "\t")
	if strings.HasPrefix(value, `"`) {
		decoded, err := strconv.Unquote(value)
		if err != nil {
			return ""
		}
		value = decoded
	}
	if !strings.HasPrefix(value, prefix) {
		return ""
	}
	return strings.TrimPrefix(value, prefix)
}

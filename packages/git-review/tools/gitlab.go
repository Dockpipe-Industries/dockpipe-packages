package hostedreview

import (
	"context"
	"errors"
	"net/http"
	"net/url"
	"strconv"
	"time"
)

const reviewPageSize = 30
const reviewResponseLimit = 4 * 1024 * 1024

type gitLabRevision struct {
	Base  string `json:"base_sha"`
	Head  string `json:"head_sha"`
	Start string `json:"start_sha"`
}

type gitLabReview struct {
	Number       int            `json:"iid"`
	URL          string         `json:"web_url"`
	Title        string         `json:"title"`
	Description  string         `json:"description"`
	HTML         string         `json:"description_html"`
	State        string         `json:"state"`
	Draft        bool           `json:"draft"`
	Source       string         `json:"source_branch"`
	Target       string         `json:"target_branch"`
	Author       gitLabActor    `json:"author"`
	Reviewers    []gitLabActor  `json:"reviewers"`
	Revision     gitLabRevision `json:"diff_refs"`
	ChangedFiles string         `json:"changes_count"`
}

type gitLabActor struct {
	Username string `json:"username"`
	Avatar   string `json:"avatar_url"`
}

func (actor gitLabActor) reviewActor() Actor {
	return Actor{Login: actor.Username, AvatarURL: actor.Avatar}
}

type gitLabDiff struct {
	OldPath   string `json:"old_path"`
	NewPath   string `json:"new_path"`
	Diff      string `json:"diff"`
	New       bool   `json:"new_file"`
	Deleted   bool   `json:"deleted_file"`
	Renamed   bool   `json:"renamed_file"`
	Collapsed bool   `json:"collapsed"`
	TooLarge  bool   `json:"too_large"`
}

type gitLabPosition struct {
	gitLabRevision
	OldPath string `json:"old_path"`
	NewPath string `json:"new_path"`
	OldLine int    `json:"old_line"`
	NewLine int    `json:"new_line"`
}

type gitLabNote struct {
	ID       int64           `json:"id"`
	Body     string          `json:"body"`
	HTML     string          `json:"body_html"`
	Author   gitLabActor     `json:"author"`
	Created  string          `json:"created_at"`
	System   bool            `json:"system"`
	Position *gitLabPosition `json:"position"`
}

func readGitLab(ctx context.Context, transport http.RoundTripper, repository Repository, number int, token string) (Review, error) {
	location, project, err := repositoryLocation(repository, "gitlab.com", 2)
	if err != nil || number < 1 {
		return Review{}, errors.New("select a GitLab repository and merge request number")
	}

	ctx, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()

	client := &http.Client{Transport: transport, CheckRedirect: rejectReviewRedirect}
	reviewURL := location.String() + "/-/merge_requests/" + strconv.Itoa(number)
	endpoint := "https://gitlab.com/api/v4/projects/" + url.PathEscape(project) + "/merge_requests/" + strconv.Itoa(number)
	page := "?per_page=" + strconv.Itoa(reviewPageSize)
	var metadata gitLabReview
	if _, err := getReviewJSON(ctx, client, endpoint+"?render_html=true", "GitLab", token, &metadata); err != nil {
		return Review{}, err
	}
	if metadata.Number != number || metadata.URL != reviewURL ||
		!githubCommitID.MatchString(metadata.Revision.Head) || !githubCommitID.MatchString(metadata.Revision.Base) ||
		!githubCommitID.MatchString(metadata.Revision.Start) {
		return Review{}, errors.New("GitLab returned a different merge request or the diff is still preparing")
	}

	var files []gitLabDiff
	moreFiles, err := getReviewJSON(ctx, client, endpoint+"/diffs"+page, "GitLab", token, &files)
	if err != nil {
		return Review{}, err
	}

	var discussions []struct {
		Notes []gitLabNote `json:"notes"`
	}
	moreDiscussions, err := getReviewJSON(ctx, client, endpoint+"/discussions"+page+"&render_html=true", "GitLab", token, &discussions)
	if err != nil {
		return Review{}, err
	}
	if len(files) > reviewPageSize || len(discussions) > reviewPageSize {
		return Review{}, errors.New("GitLab exceeded the requested review page size")
	}

	var current gitLabReview
	if _, err := getReviewJSON(ctx, client, endpoint, "GitLab", token, &current); err != nil {
		return Review{}, err
	}
	if current.Revision != metadata.Revision || current.Number != metadata.Number || current.URL != metadata.URL {
		return Review{}, errors.New("the merge request changed while loading; refresh the review")
	}

	state := metadata.State
	if state == "opened" {
		state = "open"
	}
	result := Review{Provider: "gitlab", More: moreFiles || moreDiscussions}
	result.PullRequest = PullRequest{
		Number: number, Title: metadata.Title, Body: metadata.Description, BodyHTML: metadata.HTML,
		HTMLURL: reviewURL, State: state, Draft: metadata.Draft, Merged: state == "merged",
		User:         metadata.Author.reviewActor(),
		Base:         Ref{SHA: metadata.Revision.Base, Label: metadata.Target},
		Head:         Ref{SHA: metadata.Revision.Head, Label: metadata.Source},
		ChangedFiles: len(files),
	}
	result.PullRequest.Base.Repo.FullName = project
	if total, err := strconv.Atoi(metadata.ChangedFiles); err == nil && total > len(files) {
		result.PullRequest.ChangedFiles = total
		result.More = true
	}
	for _, reviewer := range metadata.Reviewers {
		result.PullRequest.RequestedReviewers = append(result.PullRequest.RequestedReviewers, reviewer.reviewActor())
	}
	for _, file := range files {
		result.Files = append(result.Files, file.reviewFile())
		result.More = result.More || file.Collapsed || file.TooLarge
	}
	for _, discussion := range discussions {
		result.addGitLabDiscussion(discussion.Notes, metadata.Revision)
	}
	result.PullRequest.Comments = len(result.Comments)
	result.PullRequest.ReviewComments = len(result.Inline)
	return result, nil
}

func (file gitLabDiff) reviewFile() ChangedFile {
	change := ChangedFile{Filename: file.NewPath, Status: "modified", Patch: file.Diff}
	switch {
	case file.New:
		change.Status = "added"
	case file.Deleted:
		change.Status = "removed"
	case file.Renamed:
		change.Status = "renamed"
		change.PreviousFilename = file.OldPath
	}
	return change
}

func (review *Review) addGitLabDiscussion(notes []gitLabNote, revision gitLabRevision) {
	var rootID int64
	var position *gitLabPosition
	for _, note := range notes {
		if note.System {
			continue
		}

		comment := Comment{
			ID: note.ID, HTMLURL: review.PullRequest.HTMLURL + "#note_" + strconv.FormatInt(note.ID, 10),
			Body: note.Body, BodyHTML: note.HTML, User: note.Author.reviewActor(),
			CreatedAt: note.Created, InReplyToID: rootID,
		}
		if rootID == 0 {
			rootID = note.ID
			position = note.Position
		}
		if position == nil {
			review.Comments = append(review.Comments, comment)
			continue
		}

		comment.Path = position.NewPath
		if comment.Path == "" {
			comment.Path = position.OldPath
		}
		comment.Line, comment.Side = position.NewLine, "RIGHT"
		if comment.Line == 0 {
			comment.Line, comment.Side = position.OldLine, "LEFT"
		}
		comment.OriginalLine = comment.Line
		comment.OriginalCommitID = position.Head
		if position.gitLabRevision == revision {
			comment.CommitID = position.Head
		}
		review.Inline = append(review.Inline, comment)
	}
}

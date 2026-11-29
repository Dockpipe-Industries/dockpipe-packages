package hostedreview

import (
	"context"
	"errors"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"
)

const azureAPIVersion = "api-version=7.1"

var azureRepositorySegment = regexp.MustCompile(`^[\pL\pN_. -]+$`)

type azureIdentity struct {
	DisplayName string
}

func (actor azureIdentity) reviewActor() Actor {
	return Actor{Login: actor.DisplayName}
}

type azureReview struct {
	PullRequestID int
	Title         string
	Description   string
	Status        string
	IsDraft       bool
	SourceRefName string
	TargetRefName string
	CreatedBy     azureIdentity
	Reviewers     []azureIdentity
	Repository    struct {
		ID   string
		Name string
	}
	LastMergeSourceCommit azureCommit
	LastMergeTargetCommit azureCommit
}

type azureCommit struct {
	CommitID string
}

type azureIteration struct {
	ID              int
	SourceRefCommit azureCommit
	TargetRefCommit azureCommit
}

type azureThread struct {
	ID            int64
	IsDeleted     bool
	ThreadContext *struct {
		FilePath       string
		LeftFileStart  struct{ Line int }
		RightFileStart struct{ Line int }
	}
	Comments []struct {
		ID              int64
		ParentCommentID int64
		CommentType     string
		IsDeleted       bool
		Content         string
		PublishedDate   string
		Author          azureIdentity
	}
}

func azureRepository(repository Repository) ([]string, error) {
	location, err := url.Parse(repository.WebURL)
	if err != nil || location.Scheme != "https" || location.Host != "dev.azure.com" ||
		location.User != nil || location.Fragment != "" || location.RawQuery != "" ||
		location.ForceQuery || location.RawPath != "" {
		return nil, errors.New("select an Azure DevOps Services repository")
	}

	parts := strings.Split(strings.TrimPrefix(location.Path, "/"), "/")
	if len(parts) != 4 || parts[2] != "_git" {
		return nil, errors.New("select an Azure DevOps Services repository")
	}
	for _, part := range parts {
		if strings.TrimSpace(part) != part || part == "." || part == ".." ||
			!azureRepositorySegment.MatchString(part) {
			return nil, errors.New("invalid Azure DevOps repository path")
		}
	}
	return parts, nil
}

func readAzure(ctx context.Context, transport http.RoundTripper, repository Repository, number int, token string) (Review, error) {
	parts, err := azureRepository(repository)
	if err != nil || number < 1 {
		return Review{}, errors.New("select an Azure DevOps repository and pull request number")
	}

	ctx, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()

	client := &http.Client{Transport: transport, CheckRedirect: rejectReviewRedirect}
	webURL := repository.WebURL + "/pullrequest/" + strconv.Itoa(number)
	endpoint := "https://dev.azure.com/" + url.PathEscape(parts[0]) + "/" + url.PathEscape(parts[1]) +
		"/_apis/git/repositories/" + url.PathEscape(parts[3]) + "/pullRequests/" + strconv.Itoa(number)

	var metadata azureReview
	if _, err := getReviewJSON(ctx, client, endpoint+"?"+azureAPIVersion, "Azure DevOps", token, &metadata); err != nil {
		return Review{}, err
	}
	if metadata.PullRequestID != number || !strings.EqualFold(metadata.Repository.Name, parts[3]) ||
		metadata.Repository.ID == "" || !githubCommitID.MatchString(metadata.LastMergeSourceCommit.CommitID) ||
		!githubCommitID.MatchString(metadata.LastMergeTargetCommit.CommitID) {
		return Review{}, errors.New("Azure DevOps returned a different or invalid pull request")
	}

	var iterations struct{ Value []azureIteration }
	if _, err := getReviewJSON(ctx, client, endpoint+"/iterations?"+azureAPIVersion, "Azure DevOps", token, &iterations); err != nil {
		return Review{}, err
	}
	var latest azureIteration
	for _, iteration := range iterations.Value {
		if iteration.ID > latest.ID {
			latest = iteration
		}
	}
	if latest.ID == 0 || latest.SourceRefCommit != metadata.LastMergeSourceCommit ||
		latest.TargetRefCommit != metadata.LastMergeTargetCommit {
		return Review{}, errors.New("the Azure DevOps review iteration is unavailable or changed; refresh the review")
	}

	var files struct {
		NextSkip      int
		NextTop       int
		ChangeEntries []struct {
			ChangeType   string
			OriginalPath string
			Item         struct{ Path string }
		}
	}
	filesURL := endpoint + "/iterations/" + strconv.Itoa(latest.ID) + "/changes?$top=30&" + azureAPIVersion
	if _, err := getReviewJSON(ctx, client, filesURL, "Azure DevOps", token, &files); err != nil {
		return Review{}, err
	}
	if len(files.ChangeEntries) > reviewPageSize {
		return Review{}, errors.New("Azure DevOps exceeded the requested file page size")
	}

	var threads struct{ Value []azureThread }
	if _, err := getReviewJSON(ctx, client, endpoint+"/threads?"+azureAPIVersion, "Azure DevOps", token, &threads); err != nil {
		return Review{}, err
	}
	var current azureReview
	if _, err := getReviewJSON(ctx, client, endpoint+"?"+azureAPIVersion, "Azure DevOps", token, &current); err != nil {
		return Review{}, err
	}
	if current.PullRequestID != number || current.Repository.ID != metadata.Repository.ID ||
		current.LastMergeSourceCommit != metadata.LastMergeSourceCommit ||
		current.LastMergeTargetCommit != metadata.LastMergeTargetCommit {
		return Review{}, errors.New("the pull request changed while loading; refresh the review")
	}

	state := metadata.Status
	if state == "active" {
		state = "open"
	}
	result := Review{Provider: "azure-devops", More: files.NextSkip > 0 || files.NextTop > 0}
	result.PullRequest = PullRequest{
		Number: number, Title: metadata.Title, Body: metadata.Description, HTMLURL: webURL,
		State: state, Draft: metadata.IsDraft, Merged: state == "completed", User: metadata.CreatedBy.reviewActor(),
		ChangedFiles: len(files.ChangeEntries),
		Base:         Ref{SHA: metadata.LastMergeTargetCommit.CommitID, Label: strings.TrimPrefix(metadata.TargetRefName, "refs/heads/")},
		Head:         Ref{SHA: metadata.LastMergeSourceCommit.CommitID, Label: strings.TrimPrefix(metadata.SourceRefName, "refs/heads/")},
	}
	result.PullRequest.Base.Repo.FullName = parts[1] + "/" + parts[3]
	for _, reviewer := range metadata.Reviewers {
		result.PullRequest.RequestedReviewers = append(result.PullRequest.RequestedReviewers, reviewer.reviewActor())
	}
	for _, file := range files.ChangeEntries {
		result.Files = append(result.Files, ChangedFile{Filename: strings.TrimPrefix(file.Item.Path, "/"),
			PreviousFilename: strings.TrimPrefix(file.OriginalPath, "/"), Status: file.ChangeType})
	}
	for _, thread := range threads.Value {
		result.addAzureThread(thread)
	}
	result.PullRequest.Comments = len(result.Comments)
	result.PullRequest.ReviewComments = len(result.Inline)
	return result, nil
}

func (review *Review) addAzureThread(thread azureThread) {
	if thread.IsDeleted || thread.ID < 1 || thread.ID > 1<<31-1 {
		return
	}

	for _, note := range thread.Comments {
		if note.IsDeleted || note.CommentType == "system" || note.ID < 1 || note.ID > 1<<21-1 {
			continue
		}
		id := thread.ID<<21 | note.ID
		comment := Comment{ID: id, Body: note.Content, HTMLURL: review.PullRequest.HTMLURL,
			User: note.Author.reviewActor(), CreatedAt: note.PublishedDate}
		if note.ParentCommentID > 0 && note.ParentCommentID <= 1<<21-1 {
			comment.InReplyToID = thread.ID<<21 | note.ParentCommentID
		}
		if thread.ThreadContext == nil {
			review.Comments = append(review.Comments, comment)
			continue
		}

		comment.Path = strings.TrimPrefix(thread.ThreadContext.FilePath, "/")
		comment.OriginalLine = thread.ThreadContext.RightFileStart.Line
		if comment.OriginalLine == 0 {
			comment.OriginalLine = thread.ThreadContext.LeftFileStart.Line
		}
		review.Inline = append(review.Inline, comment)
	}
}

package hostedreview

import (
	"context"
	"errors"
	"net/http"
	"net/url"
	"regexp"
	"strings"
)

type Repository struct {
	Provider string
	WebURL   string
}

func Read(ctx context.Context, repository Repository, number int, token string) (Review, error) {
	switch repository.Provider {
	case "github":
		if token != "" {
			return ReadGitHubAuthenticated(ctx, repository, number, token)
		}
		return ReadGitHub(ctx, repository, number)
	case "gitlab":
		return readGitLab(ctx, http.DefaultTransport, repository, number, token)
	case "bitbucket":
		return readBitbucket(ctx, http.DefaultTransport, repository, number, token)
	case "azure-devops":
		return readAzure(ctx, http.DefaultTransport, repository, number, token)
	default:
		return Review{}, errors.New("unsupported review provider")
	}
}

var repositorySegment = regexp.MustCompile(`^[A-Za-z0-9_.-]+$`)

func repositoryLocation(repository Repository, host string, minimumParts int) (*url.URL, string, error) {
	location, err := url.Parse(repository.WebURL)
	if err != nil || location.Scheme != "https" || location.Host != host ||
		location.User != nil || location.RawQuery != "" || location.Fragment != "" ||
		location.RawPath != "" || location.ForceQuery {
		return nil, "", errors.New("select a recognized HTTPS repository")
	}

	path := strings.TrimPrefix(location.Path, "/")
	parts := strings.Split(path, "/")
	if len(parts) < minimumParts {
		return nil, "", errors.New("repository path is incomplete")
	}
	for _, part := range parts {
		if part == "." || part == ".." || !repositorySegment.MatchString(part) {
			return nil, "", errors.New("invalid repository path")
		}
	}

	return location, path, nil
}

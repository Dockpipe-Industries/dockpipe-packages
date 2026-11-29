package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/signal"
	"time"

	review "github.com/Dockpipe-Industries/dockpipe-packages/packages/git-review/tools"
)

type request struct {
	Provider   string `json:"provider"`
	Repository string `json:"repository"`
	Number     int    `json:"number"`
	Token      string `json:"token"`
	ClientID   string `json:"github_client_id"`
}

type devicePrompt struct {
	Event string `json:"event"`
	Code  string `json:"code"`
	URL   string `json:"url"`
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt)
	defer stop()

	if err := run(ctx, os.Stdin, os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func run(ctx context.Context, input io.Reader, output io.Writer) error {
	const requestLimit = 16 * 1024
	decoder := json.NewDecoder(io.LimitReader(input, requestLimit+1))
	decoder.DisallowUnknownFields()

	var payload request
	if err := decoder.Decode(&payload); err != nil {
		return errors.New("invalid review request")
	}
	var extra json.RawMessage
	if decoder.Decode(&extra) != io.EOF || decoder.InputOffset() > requestLimit ||
		payload.Number < 1 || len(payload.Token) > 4096 {
		return errors.New("invalid review request")
	}

	encoder := json.NewEncoder(output)
	if payload.ClientID != "" {
		if payload.Provider != "github" || payload.Token != "" ||
			!review.ValidGitHubReviewTarget(payload.Repository, payload.Number) {
			return errors.New("invalid GitHub sign-in request")
		}

		authContext, cancel := context.WithTimeout(ctx, 15*time.Minute)
		defer cancel()
		challenge, err := review.StartGitHubDeviceSignIn(authContext, payload.ClientID)
		if err != nil {
			return err
		}
		if err := encoder.Encode(devicePrompt{
			Event: "github-device-sign-in", Code: challenge.UserCode(), URL: challenge.VerificationURL(),
		}); err != nil {
			return err
		}
		payload.Token, err = challenge.Wait(authContext)
		if err != nil {
			return err
		}
	}

	result, err := review.Read(ctx, review.Repository{Provider: payload.Provider, WebURL: payload.Repository}, payload.Number, payload.Token)
	if err != nil {
		return err
	}
	return encoder.Encode(result)
}

# Hosted Git reviews

The Git review resolver reads a single pull or merge request. It owns provider API and authorization code. Dockpipe owns workspace access and renders the returned review. Use canonical HTTPS repository URLs supplied by the authorized workspace.

- **GitHub** reads pull request metadata, files, rich comments and inline threads. It supports anonymous reads, GitHub App user tokens, and GitHub App device authorization.
- **GitLab.com** reads merge request metadata, diffs and discussions. It supports anonymous reads and a caller-supplied OAuth bearer token. A discussion anchored to an earlier revision stays available without an active diff anchor.
- **Bitbucket Cloud** reads pull requests, rich comments, file changes and text diffs. Threads without a provider-authenticated revision retain their file and original line without an active diff anchor.
- **Azure DevOps Services** reads pull requests, iteration file lists and threads. It returns the original path and line for inline threads. Text diffs are still pending.

Bitbucket and Azure DevOps accept caller-supplied provider OAuth bearer tokens. Review access requires provider authorization with read permission.

The executable accepts one JSON object on standard input. Close standard input after writing it. Read one review object on standard output, preceded by a device-code event when GitHub device authorization is requested. Errors use standard error. The in-process Go adapter has the same read contract for builds that cannot run subprocesses.

The review has a `more` boolean. When true, show the review as partial and offer a link to the provider for the full changes and discussion. GitHub returns at most 30 files, 30 conversation comments, and 30 inline comments per request. The file comparison uses the pull request's exact base and head commit SHAs. Private GitHub reads require repository **Pull requests: Read** and **Contents: Read** permissions.

```json
{"provider":"github","repository":"https://github.com/owner/repository","number":123}
```

Supply a provider token in the optional `token` field using a private pipe. Alternatively, set the public `github_client_id` field to request device authorization. The executable emits the verification URL and user code and keeps the resulting token in memory. The hosts are fixed to the named providers. Review content is untrusted and must pass through the app's sanitizer before rendering.

Build with the package's `build` workflow. Set `GO_BIN` to the reviewed absolute Go path and `GIT_REVIEW_OUTPUT_DIR` to an absent absolute directory. The workflow writes an isolated resolver candidate with the executable under `assets/tooling/bin`. Use the `test` workflow or package test hook for protocol and provider fixtures.

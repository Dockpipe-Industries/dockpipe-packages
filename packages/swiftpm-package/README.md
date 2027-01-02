# Swift Package Manager release preparation

Use [sdk-publish](../sdk-publish/README.md) and this package with the same
project root. In `publishing.json`, select `ecosystem` `swiftpm` and a matching
`action`. Use `create` with an empty `previous` field for a first release.
Use `update` with the prior version and a newer target version for an update.

Run the matching workflow from the project root with both packages installed.

```sh
"$DOCKPIPE_BIN" --no-vault --no-op-inject --workflow swiftpm.create --
"$DOCKPIPE_BIN" --no-vault --no-op-inject --workflow swiftpm.update --
```

For a different project-relative manifest, add
`--var PUBLISHING_MANIFEST=release/swiftpm.json` before the final `--`.

Review the local plan and candidate metadata.
Review the package identity, declared products and proposed version tag.
These workflows never submit a release.

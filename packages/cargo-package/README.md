# crates.io release preparation

Use [sdk-publish](../sdk-publish/README.md) and this package with the same
project root. In `publishing.json`, select `ecosystem` `cargo` and a matching
`action`. Use `create` with an empty `previous` field for a first release.
Use `update` with the prior version and a newer target version for an update.

Run the matching workflow from the project root with both packages installed.

```sh
"$DOCKPIPE_BIN" --no-vault --no-op-inject --workflow cargo.create --
"$DOCKPIPE_BIN" --no-vault --no-op-inject --workflow cargo.update --
```

For a different project-relative manifest, add
`--var PUBLISHING_MANIFEST=release/cargo.json` before the final `--`.

Review the local plan and candidate metadata.
Leave `scope` empty unless proposing a new package name. For a rename, set
`scope` to the source package name and `name` to the proposed name. Check
the unchanged library import in a consumer. The required `publish = false`
setting remains a release blocker.
These workflows never submit a release.

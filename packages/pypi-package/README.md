# PyPI release preparation

Use [sdk-publish](../sdk-publish/README.md) and this package with the same
project root. In `publishing.json`, select `ecosystem` `pypi` and a matching
`action`. Use `create` with an empty `previous` field for a first release.
Use `update` with the prior version and a newer target version for an update.

Run the matching workflow from the project root with both packages installed.

```sh
"$DOCKPIPE_BIN" --no-vault --no-op-inject --workflow pypi.create --
"$DOCKPIPE_BIN" --no-vault --no-op-inject --workflow pypi.update --
```

For a different project-relative manifest, add
`--var PUBLISHING_MANIFEST=release/pypi.json` before the final `--`.

Review the local plan and candidate metadata.
Check the distribution name and import namespace against the intended Python package.
These workflows never submit a release.

# NeoDB skills

This personal package targets Erik’s NeoDB server and account.

- `book-discovery` reads shelves to recommend books. It never edits NeoDB.
- `neodb-book-add` looks up books, manages shelves and records reading history.
- `neodb-media-add` manages movies, series and seasons. Its helper imports
  the neighboring book skill’s Python code. Keep the three directories together.

## Use from Pi and Codex

Pi loads this local package through the `packages` array in
`~/.pi/agent/settings.json`, alongside the other Workbench packages.
The entry is `../../Private/code/github/evcraddock/workbench/packages/neodb`.
The manifest exposes all three skills. Codex uses individual symlinks
under `~/.codex/skills/` pointing to these same three skill directories.
Keep the checkout available. Reload Pi and start a new Codex session
after changing discovery settings. No npm publication is needed.

The agent invokes the Python helpers on demand. Resolve paths relative
to each skill. The legacy Vault importer can use `NEODB_SKILLS_DIR`
to point to the package’s `skills/` directory in a different checkout.

Use Python 3.10+ on macOS with the system time zone database. Configure
`NEODB_API_KEY` locally, plus `GOOGLE_BOOKS_API_KEY` for book lookups and
`TMDB_READ_ACCESS_TOKEN` or `TMDB_API_KEY` for movies and TV. Keep credentials,
shelf snapshots, imports and backups outside the package.

The optional legacy BookWyrm exporter uses Node and an external browser-tools
installation with `puppeteer-core`. Set `BROWSER_TOOLS_DIR` to its directory
when using that exporter. It expects an authenticated Chromium session on
localhost port 9222. The three normal NeoDB workflows use Python only.

## Offline checks from the source checkout

Run the suites separately so the two modules named books load independently.

```sh
python3 -B -m unittest discover -s skills/book-discovery/tests
python3 -B -m unittest discover -s skills/neodb-book-add/scripts
python3 -B -m unittest discover -s skills/neodb-media-add/scripts
```

Tests are kept in Workbench and excluded from the npm artifact.

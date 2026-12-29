# Book discovery setup

This skill is part of the Workbench NeoDB package. Run commands from the directory containing this skill’s SKILL.md.

## Requirements

- Python 3 (standard library only).
- HTTPS access to `https://neodb.erikvancraddock.com`.
- `NEODB_API_KEY` for account `erik`, provided in the environment or as a simple literal in `~/.zsh_local`. The helper never executes that file or prints credentials. No Google Books key, password store, BookWyrm, or Audiobookshelf access is needed.
- This source includes private personal marks; keep local caches and recommendation evidence private.

## Commands

From this skill directory:

```bash
python3 scripts/books.py status
python3 scripts/books.py sync --source neodb
python3 scripts/books.py profile
python3 scripts/books.py candidates --genre "fantasy" --limit 60
python3 scripts/books.py candidates --genre "fantasy" --include-blocked
python3 scripts/books.py check --title "Example Title" --author "Example Author"
python3 scripts/books.py details --uuid BOOK_UUID
python3 -B -m unittest discover -s tests -v
```

`sync` defaults to NeoDB; `--source all` is an alias for NeoDB only. Removed source names are rejected. All output is JSON; failures exit nonzero with safe errors. Status/profile/candidates/check operate locally; only sync and details make requests. Missing snapshots make check return `excluded=null`, `history_verified=false`, and `needs_manual_review=true`, not a claim of unread status.

## API and completeness

The helper uses an explicit **read-only endpoint allowlist**:

| GET endpoint | Purpose |
| --- | --- |
| `/api/me` | Verify the authenticated account is `erik`; discard account response after checking. |
| `/api/me/shelf/{wishlist,progress,complete,dropped}?category=book&page=N&page_size=20` | Full personal book history, including private marks. |
| `/api/book/{uuid}` | Optional catalog metadata for one selected edition. |

Shelf responses must contain `data`, `pages`, and `count`. This instance computes page totals using 20 items even when a larger page size is requested, so the helper explicitly requests 20. Every page is followed; counts/page totals must remain stable within each shelf. Duplicate item UUIDs (including moves across shelves), wrong accounts/categories/statuses, malformed marks, missing pages, and count mismatches fail the refresh. Distinct editions remain distinct records, with cross-edition identity/conflicts checked for recommendations. The API has no atomic all-shelf snapshot guarantee.

Requests are sequential and paced at least 0.5 seconds apart. Fixed verified HTTPS origin, Bearer headers only, no automatic redirects, no retry of HTTP 429/503, and a bounded deadline keep requests predictable. The script cannot access catalog fetch/import or write endpoints—even GET catalog fetch is prohibited. No browser fallback, shared catalog updates, shelf changes, or fediverse posts occur.

## Cache and migration

Complete snapshots are stored atomically at `~/.cache/book-discovery/neodb.json`, or `$XDG_CACHE_HOME/book-discovery/neodb.json`, with mode 0600; newly created cache directories use 0700. The snapshot timestamp is the start of the refresh and freshness expires after 24 hours. A failed/interrupted refresh preserves the previous completed file; partial responses are not saved as complete history.

Only schema-versioned NeoDB snapshots for the fixed origin/account are accepted. Legacy `bookwyrm.json`, `audiobookshelf.json`, and progress caches are **ignored**, not deleted. There is no fallback to old integrations, old assumed-read rules, or the Audiobookshelf website. Old snapshot exports are not silently reinterpreted as NeoDB data.

The selected cached fields contain titles, authors, current shelf status/time, visibility, personal rating/comment/tags, explicit favorite flags, and available catalog description/tags/metadata. Catalog community ratings and account responses are not stored. Shelf status times are not independently known start/finish dates. The source does not reconstruct past shelf logs or rereads.

## Recommendation semantics and limitations

- Wishlist means interested/to read, not owned. Read means experience, not liking. Current and Dropped are excluded by default; stopping alone supplies no reason or broad dislike.
- Personal `rating_grade` is 1–10; null/0 means unrated. Personal comments/tags are separate from catalog metadata. Only explicit personal `favorite`/`favorites` tags establish favorites; high ratings are positive evidence but not automatically favorites. No Favorites migration is assumed.
- Candidate filtering uses lexical tags/genres and aliases, not embeddings or taste scores. Default candidates are eligible wishlist entries; missing metadata or ambiguous titles can suppress matches. Inspect `--include-blocked` before manually resolving them.
- Identity is conservative: normalized full title plus compatible author names; harmless edition qualifiers are ignored but volume numbers, adaptations, collection titles, and subtitles are not collapsed. Missing authors, translated titles, differently named editions, and omnibus membership need manual research. Possible title matches are flagged, not automatically excluded/recommended.
- Profile contains every shelf record, with explicit favorites/ratings references. Personal review text over 2,000 characters is labeled truncated in profile output; full text stays in the private snapshot.
- Shelf item summaries often omit ISBN/series/language/format/pages. Read `details` for a selected edition instead of fetching every catalog record. Missing series does not establish series order; research prerequisites.
- No ownership inventory, availability, narrator, or runtime source remains. Catalog format is an edition property, not proof of owning that format. Never revive the removed website to fill gaps; ask for an approved inventory/export for owned-only requests.
- No record in a complete fresh snapshot means not recorded in these NeoDB shelves, **not proven unread**. Missing/stale snapshots and uncertain identity must be disclosed rather than treated as empty reading history.

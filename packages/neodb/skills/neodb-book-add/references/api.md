# API and setup notes

## Credentials

- `GOOGLE_BOOKS_API_KEY`: a Google API key permitted to use the Books API.
- `NEODB_API_KEY`: the NeoDB account access token, with read/write access on **https://neodb.erikvancraddock.com**.
- Export these variables or keep one simple literal assignment each in `~/.zsh_local`. The helper reads only matching assignments, never executes shell content, rejects interpolated/command-generated values, and prefers the inherited environment. Credentials are only held in memory; no secret is saved in this skill.
- Keys are sent in headers (`X-Goog-Api-Key` to Google, `Authorization: Bearer ...` to the fixed NeoDB origin). TLS verification stays enabled. HTTP redirects are never followed automatically, and NeoDB redirect targets must be same-origin book/mark paths.
- Error output omits raw response bodies, credentials, and request URLs; no debug logging or raw environment dumps.

## Read-only Google Books

Official documentation:
- https://developers.google.com/books/docs/v1/using
- https://developers.google.com/books/docs/v1/reference/volumes/list
- https://developers.google.com/books/docs/v1/reference/volumes/get

The helper searches `GET https://www.googleapis.com/books/v1/volumes` with `q=intitle:...`, optional `inauthor:...`, or `isbn:...`. It then reads a selected `GET /volumes/{volumeId}` for fuller metadata. The Google key is in a header, never a query parameter.

Metadata includes title/subtitle, authors, publisher/date, language, page count, ISBNs, cover link, plain-text description, and category tags. **Split each Google category path on `/` into separate lowercased tags**, not one hierarchy string: `Fiction / Science Fiction / Space Opera` yields `fiction`, `science fiction`, `space opera`. Shared components are deduplicated. Original category paths remain available as source metadata only. Explicit custom tags are not automatically split. Search returns candidates, not an automatically selected work. Missing fields remain missing. Google search/detail metadata can differ; the full volume response supplies applied tags.

## NeoDB instance API

- Instance Swagger UI: https://neodb.erikvancraddock.com/developer/
- Instance OpenAPI schema: https://neodb.erikvancraddock.com/api/openapi.json
- General API guide: https://neodb.net/api/
- Google Books source provider: https://github.com/neodb-social/neodb/blob/main/neodb/catalog/sites/google_books.py

Endpoint contracts were checked against this instance's public OpenAPI schema on 2026-09-30. Main upstream source may differ from the installed server version; unsupported imports fail safely rather than inventing a creation endpoint.

| Endpoint | Purpose / safety |
| --- | --- |
| `GET /api/me` | Authenticated status check. |
| `GET /api/me/tag/` | Paginated list of existing tags; does not create or change tags. |
| `GET /api/me/shelf/{type}?category=book` | Paginated own shelves, including private entries; check title/author across all four shelves before catalog import. |
| `DELETE /api/me/shelf/item/{uuid}` | Remove a personal shelf mark only; requires explicit approval for that UUID. Never follow a write redirect/retry. Does not delete the shared catalog book. |
| `GET /api/catalog/search?query=...&category=book` | Read-only candidate search; exact URL/ISBN identity is required for automatic reuse. |
| `GET /api/book/{uuid}` | Read catalog metadata; handle same-origin merged-book redirects. |
| `GET /api/catalog/fetch?url=https://books.google.com/books?id=...` | **May create a catalog record, despite GET. Only called with `--apply`.** |
| `GET /api/me/shelf/item/{uuid}` | Read existing entry; 404 means no mark. Other errors are not treated as absence. |
| `POST /api/me/shelf/item/{uuid}` | Create/update a mark; only with `--apply`. |
| `GET /api/me/shelf/item/{uuid}/logs` | Paginated reading history; read-only date verification/concurrency checks. |

### Catalog import

The server resolves a canonical Google Books URL to a book. HTTP 302 carries the resolved item URL; the helper verifies same-origin target paths and reads the book explicitly. HTTP 202 means pending; polling is sequential, at least 15 seconds apart, capped at 90 seconds (overall request deadline 110 seconds). HTTP 422 can mean this server version lacks a compatible Google Books URL provider; report it and stop. HTTP 429 stops immediately.

NeoDB itself downloads catalog metadata/cover. This skill **does not upload the local Google key to NeoDB** or configure the server. NeoDB may need its own Google Books API settings for server-side fetching. There is no arbitrary catalog create/edit API used here and no browser fallback.

**First check the owner's wishlist, progress, complete, and dropped book shelves by title and author.** The CLI and cached import worker reuse an already-owned work even when its edition/ISBN differs from the cached Google result. Multiple matching owned entries stop the import for review. This avoids adding duplicate personal shelf entries for alternate editions; shared catalog duplicates alone do not imply duplicate shelf marks. `--allow-separate-edition` is permitted only for an explicit request for another edition/copy.

If no owned work matches, imports may reuse a catalog edition identified by Google volume URL or ISBN; they can also resolve to a merged edition. The helper verifies source-volume identity or normalized ISBN (including ISBN-10 → ISBN-13), or title plus overlapping author when identifiers are absent. It rejects conflicting ISBNs even when the title matches, unless the exact Google source URL identifies the record. Identity checks are conservative, not a universal edition resolver. If they fail, inspect the catalog manually; do not force a shelf write. Owned-work reuse is a separate, explicitly verified title/author match and retains the original catalog record rather than claiming its ISBN matches the new source.

### Safe shelf update

NeoDB's mark endpoint **clears rating/comment/tags when those fields are omitted**. The helper therefore sends a complete payload assembled from the latest existing entry:

- Preserve existing shelf/visibility unless explicitly overridden by shelf/status/date intent.
- Preserve rating (`null` becomes the API's unrated value `0`) and personal comment. Preserve creation time for an unchanged shelf unless a supplied reading date explicitly changes it; never carry a wishlist date into a new Read status.
- Preserve all existing tag strings; merge category/user additions case-insensitively without removing any existing tag.
- `post_to_fediverse=false` always.
- New entries default to `shelf_type=wishlist`, `visibility=2`, no rating/comment. `--read`/finish dates select complete; start-only dates select progress; `--dropped-date` selects dropped, optionally recording a supplied start first.

Marking applies tags through NeoDB's mark API; no separate global-tag creation/update is needed. New tags inherit mark visibility in current NeoDB. Existing tag visibility is not changed by this helper. "Private" refers to the personal shelf mark; shared catalog metadata is not private. Don't assume a private shelf makes every pre-existing global tag private.

Unchanged payloads with matching requested history don't POST. The helper checks the mark and (for dates) history immediately before each POST to catch concurrent edits, but NeoDB exposes no conditional-write/ETag contract here: a small read/write race remains. A 307 during POST means the book merged; do not blindly replay the POST against its new destination. Re-preview. After success, read-back verifies shelf/visibility/rating/comment/tags and any submitted timestamp (tag order and equivalent timestamp offsets are ignored).

### Reading dates and Read status

The API accepts `created_time` on a **shelf mark**; it does not accept separate `start_date`/`finish_date` fields. Logs return `shelf_type` and `timestamp`. The helper implements dates through those documented contracts:

1. Validate `YYYY-MM-DD`, date order, nonfuture dates, shelf conflicts, and timezone **before any network/import**.
2. `--start-date` targets a progress mark dated that day; `--finish-date` targets a complete mark dated that day. Finish implies Read. `--read` explicitly selects complete even without dates. Otherwise new-book default remains wishlist; existing shelf remains unchanged.
3. Resolve date-only input to local midnight in an IANA timezone (`--timezone` overrides detected `TZ` or system zone). Historical DST is honored. If midnight doesn't exist in the selected zone, stop; do not silently substitute a different day.
4. Read all history pages. For both dates (or start + explicit Read), create a dated progress mark only if that start day isn't already recorded, then write the final complete mark. Finish-only does not manufacture a start. The intermediate mark preserves the existing rating/comment/tags; the final mark applies requested metadata.
5. Verify each POST and its required logs before proceeding. A second application of the same dates doesn't append duplicate starts or POST unchanged final state. Resume from a partially recorded start only after a fresh preview.

If an existing status already falls on the requested day in the selected zone, retain its exact time. Otherwise a same-shelf date correction uses NeoDB's timestamp update behavior: it can **replace that current log's old timestamp**, not append an independent correction. Older logs are not explicitly deleted by the client. Recording a missing start for an already-read book can temporarily switch it to progress and back, preserving its existing completion time when no replacement finish is supplied. Contradictory existing start/finish chronology stops before shelf writes.

`--read` without a finish date lets NeoDB timestamp a new status change normally, while retaining an existing Read timestamp. The helper reports no supplied finish date in that case; don't claim the status timestamp is a historical reading date. Likewise `--start-date --read` records the start but does not invent a finish.

NeoDB clears numeric/page progress when leaving the progress shelf. Date-history reconstruction isn't an atomic history-edit API: discuss existing progress/date corrections in the preview before approval. No arbitrary old-log editing/deletion endpoint is used. These behaviors were checked against instance OpenAPI and upstream shelf/mark implementation; live date writes were not performed to test this change.

### Dated Dropped imports

`--shelf dropped --dropped-date YYYY-MM-DD` dates the Dropped transition using the same `created_time`/history API, timezone/DST validation, concurrency checks, and read-back verification as reading dates. An optional `--start-date` records a missing historical Reading transition first. No finish date is invented. Read/finish/fallback-Read dates conflict with Dropped dates and fail before network requests.

For the BookWyrm Stopped Reading shelf, **Until** is the explicit stop date. When it is blank, **Shelved** supplies only the source shelf timestamp; preserve that distinction in the separate checkpoint. `--protect-history` refuses to replace an existing Reading entry or retime a conflicting Dropped entry without approval. Existing ratings, reviews, visibility, and tags are preserved; no fediverse posting occurs.

### Correcting old category tags

`repair_tags.py repair --item-uuid UUID` previews replacement of combined tags on explicit book entries; `--apply` backs up the original mark to a private cache and replaces only these memberships. Ordinary tags, shelf, visibility, rating/comment, and reading-history dates are preserved and verified. No Google request is needed for repair.

A global combined-tag record may remain after its memberships are removed. `repair_tags.py remove-unused --tag-uuid UUID` checks the tag's complete membership count; deleting it with `--apply` requires explicit approval. Cleanup refuses tags with remaining members and verifies deletion by GET/404. Neither books nor reading histories are deleted.

### Partial failures

Catalog import and shelf update are separate operations, not a transaction. Import may succeed while shelf write fails. A two-date request may leave a successfully recorded start on the Reading shelf if the final Read step fails. If step verification fails, no further POST is attempted; `steps_completed`, `written`, `verified`, and warnings describe the partial result. If a POST times out, its outcome is unknown. Don't retry writes automatically; inspect a fresh preview and the NeoDB entry. On `written=true, verified=false`, the POST returned success but verification failed: report the uncertainty. No deletion/rollback is attempted, because removing a shared catalog item or existing mark would be destructive.

## Reusable CLI examples

From the skill directory (otherwise resolve absolute paths):

```sh
python3 scripts/books.py lookup "Dune" --author "Frank Herbert"
python3 scripts/books.py lookup --isbn 9780441478125
python3 scripts/books.py volume gD9gDwAAQBAJ
python3 scripts/books.py add --volume-id gD9gDwAAQBAJ --tag "science-fiction"
# External writes only after user authorization:
python3 scripts/books.py add --volume-id gD9gDwAAQBAJ --tag "science-fiction" --apply
python3 scripts/books.py add --volume-id GOOGLE_VOLUME_ID --read --rating 8 --comment "My review" --tag "favorites"
python3 scripts/books.py add --volume-id GOOGLE_VOLUME_ID --start-date 2025-06-01 --finish-date 2025-06-15 --timezone America/Chicago
python3 scripts/books.py status
python3 scripts/books.py tags
python3 scripts/books.py history NEODB_ITEM_UUID
```

Examples with rating/comment/dates are still previews; add `--apply` only when authorized. The helper emits JSON on stdout, safe errors on stderr, and exits nonzero on failure. Stop or surface `verified=false`; don't interpret all exit-zero outputs as a verified write.

## Testing

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s scripts -p 'test_*.py' -v
```

Offline tests cover import/create/update/no-op flows, preview non-mutation, field/tag preservation, identity checks, redirects, credential parsing/redaction, deadlines, pending import, concurrent edits, and write verification. Date tests cover Read intent, unchanged wishlist default, individual/both dates, timezone/DST, bad/future/conflicting dates, timestamp preservation/correction, history pagination, partial-step verification/resume, and idempotency. Live checks during initial setup verified Google Books lookup/detail access and NeoDB authentication/read-only preview. **No live import, shelf write, or fediverse post was performed to validate this date-support update.**

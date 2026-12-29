#!/usr/bin/env python3
"""Google Books lookup and safe NeoDB import. Python standard library only."""
from __future__ import annotations

import argparse
from datetime import date, datetime, time as daytime, timezone
import html
import json
import os
from pathlib import Path
import re
import shlex
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

NEODB = "https://neodb.erikvancraddock.com"
GOOGLE = "https://www.googleapis.com/books/v1"
SHELVES = ("wishlist", "progress", "complete", "dropped")
VISIBILITY = {"public": 0, "followers": 1, "private": 2}
ID_PATTERN = r"[A-Za-z0-9_-]+"
MAX_BODY = 5 * 1024 * 1024


class BookError(Exception):
    """A safe, user-facing error; never include raw responses or request URLs."""


class HistoryConflict(BookError):
    """A batch import must pause for approval before changing existing history."""


def credential(name: str) -> str:
    """Read allowlisted credentials only, without sourcing/evaluating shell code."""
    if name not in {"GOOGLE_BOOKS_API_KEY", "NEODB_API_KEY", "TMDB_READ_ACCESS_TOKEN", "TMDB_API_KEY"}:
        raise BookError("Unsupported credential name.")
    value = os.environ.get(name)
    if not value:
        path = Path.home() / ".zsh_local"
        try:
            lines = path.read_text().splitlines()
        except OSError:
            lines = []
        matches = []
        for line in lines:
            match = re.match(r"^\s*(?:export\s+)?" + name + r"\s*=(.*)$", line)
            if not match:
                continue
            # Refuse interpolation, commands, shell operators and multiline values.
            raw = match.group(1)
            if any(c in raw for c in "$`\\;"):
                raise BookError(f"{name} must be exported or a simple literal in ~/.zsh_local.")
            try:
                parts = shlex.split(raw, comments=True, posix=True)
            except ValueError:
                raise BookError(f"Cannot parse {name} as a literal.") from None
            if len(parts) != 1:
                raise BookError(f"{name} must be a single literal.")
            matches.append(parts[0])
        if len(matches) > 1:
            raise BookError(f"Multiple {name} assignments; export the intended value.")
        value = matches[0] if matches else None
    if not value or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", value):
        raise BookError(f"Missing or invalid {name}; export it or set a literal in ~/.zsh_local.")
    return value


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self):
        self.opener = urllib.request.build_opener(NoRedirect())
        self.deadline = time.monotonic() + 110

    def request(self, service, path, *, params=None, method="GET", payload=None, timeout=20):
        if service not in {"google", "neodb"}:
            raise BookError("Unknown service.")
        if not path.startswith("/") or "?" in path or "#" in path:
            raise BookError("Invalid API path.")
        base = GOOGLE if service == "google" else NEODB
        url = base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"Accept": "application/json", "User-Agent": "neodb-book-add/1.0"}
        if service == "google":
            # Google supports API keys in this header; never put keys in URLs.
            headers["X-Goog-Api-Key"] = credential("GOOGLE_BOOKS_API_KEY")
        else:
            headers["Authorization"] = "Bearer " + credential("NEODB_API_KEY")
        body = None
        if payload is not None:
            body = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise BookError("Command deadline reached. If applying, inspect NeoDB before retrying.")
        timeout = min(timeout, remaining)
        try:
            try:
                response = self.opener.open(request, timeout=timeout)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                status = response.code
                response_headers = dict(response.headers)
                raw = response.read(MAX_BODY + 1)
        except (urllib.error.URLError, TimeoutError, OSError):
            hint = " Write outcome may be unknown; inspect the entry before retrying." if method != "GET" else ""
            raise BookError(f"{service} network/TLS failure.{hint}") from None
        if len(raw) > MAX_BODY:
            raise BookError(f"{service} response exceeds size limit.")
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            data = None
        # Do not expose raw bodies/headers: they can echo credentials or URLs.
        if status not in {200, 202, 302, 307, 404}:
            if status == 429:
                retry = response_headers.get("Retry-After", "")
                retry = retry if retry.isdigit() else "unspecified"
                quota = []
                error_data = data.get("error", {}) if isinstance(data, dict) else {}
                for detail in error_data.get("details", []) if isinstance(error_data, dict) else []:
                    metadata = detail.get("metadata", {}) if isinstance(detail, dict) else {}
                    for key in ("quota_limit", "quota_limit_value", "quota_unit"):
                        value = str(metadata.get(key, ""))
                        if value and re.fullmatch(r"[A-Za-z0-9 /{}._-]{1,150}", value):
                            quota.append(key + "=" + value)
                hint = " " + "; ".join(quota) if quota else ""
                raise BookError(f"{service} rate limited (HTTP 429) on {method} {path}; Retry-After: {retry}.{hint} Stop and retry later.")
            hint = " Check credential permissions." if status in {401, 403} else ""
            raise BookError(f"{service} HTTP {status}.{hint}")
        if status != 404 and not isinstance(data, dict):
            raise BookError(f"{service} returned an unexpected JSON response (HTTP {status}).")
        return status, data, response_headers


def plain_text(value):
    return html.unescape(re.sub(r"<[^>]+>", " ", value or "")).strip()


def normalized(value):
    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFKC", value).casefold()))


def tag_list(values):
    tags = []
    seen = set()
    for value in values:
        if not isinstance(value, str):
            raise BookError("Tags must be strings.")
        tag = " ".join(unicodedata.normalize("NFKC", value).split()).strip().lstrip("# ")
        if not tag or len(tag) > 100 or any(ord(c) < 32 for c in value):
            raise BookError("Each tag must be nonempty, at most 100 characters, and contain no control characters.")
        key = tag.casefold()
        if key not in seen:
            tags.append(tag)
            seen.add(key)
    return tags


def category_tags(categories):
    """Google category hierarchies are individual tags, never slash-delimited tags."""
    return tag_list(part.casefold() for category in categories for part in category.split("/") if part.strip())


def volume_id(value):
    if not re.fullmatch(ID_PATTERN, value):
        raise BookError("Invalid Google Books volume ID.")
    return value


def google_book(volume):
    info = volume.get("volumeInfo") or {}
    ident = volume_id(volume.get("id", ""))
    if not info.get("title"):
        raise BookError("Google Books volume has no title.")
    categories = info.get("categories") or ([info["mainCategory"]] if info.get("mainCategory") else [])
    identifiers = info.get("industryIdentifiers") or []
    images = info.get("imageLinks") or {}
    cover = next((images[size] for size in ("extraLarge", "large", "medium", "small", "thumbnail", "smallThumbnail") if images.get(size)), None)
    if cover and cover.startswith("http://"):
        cover = "https://" + cover[7:]
    return {
        "volume_id": ident,
        "google_books_url": "https://books.google.com/books?id=" + ident,
        "title": info["title"],
        "subtitle": info.get("subtitle"),
        "authors": info.get("authors") or [],
        "publisher": info.get("publisher"),
        "published_date": info.get("publishedDate"),
        "language": info.get("language"),
        "pages": info.get("pageCount"),
        "isbns": [i["identifier"] for i in identifiers if i.get("type") in {"ISBN_10", "ISBN_13"} and i.get("identifier")],
        "categories": categories,
        "category_tags": category_tags(categories),
        "description": plain_text(info.get("description") or volume.get("searchInfo", {}).get("textSnippet")),
        "cover_url": cover,
    }


def get_volume(client, ident):
    status, data, _ = client.request("google", "/volumes/" + volume_id(ident))
    if status != 200:
        raise BookError(f"Google Books volume unavailable (HTTP {status}).")
    book = google_book(data)
    if book["volume_id"] != ident:
        raise BookError("Google Books returned a different volume ID.")
    return book


def lookup(client, title, author=None, isbn=None, limit=5):
    query = ("isbn:" + re.sub(r"[-\s]", "", isbn)) if isbn else "intitle:" + json.dumps(title, ensure_ascii=False)
    if author:
        query += " inauthor:" + json.dumps(author, ensure_ascii=False)
    return search_volumes(client, query, limit)


def search_volumes(client, query, limit=5):
    if not isinstance(query, str) or not query.strip() or not 1 <= limit <= 40:
        raise BookError("Search requires a query and a limit of 1..40.")
    status, data, _ = client.request("google", "/volumes", params={"q": query, "maxResults": limit, "printType": "books"})
    if status != 200:
        raise BookError(f"Google Books search unavailable (HTTP {status}).")
    return {"query": query, "books": [google_book(v) for v in data.get("items", [])], "selection_required": True}


def isbn13(value):
    value = re.sub(r"[-\s]", "", value or "").upper()
    if re.fullmatch(r"\d{13}", value):
        return value
    if re.fullmatch(r"\d{9}[\dX]", value):
        digits = "978" + value[:9]
        check = (10 - sum(int(n) * (1 if i % 2 == 0 else 3) for i, n in enumerate(digits)) % 10) % 10
        return digits + str(check)
    return None


def same_edition(book, item, *, allow_title=False):
    for resource in item.get("external_resources") or []:
        url = resource.get("url", "")
        parsed = urllib.parse.urlsplit(url)
        ids = urllib.parse.parse_qs(parsed.query).get("id", [])
        if parsed.hostname == "books.google.com" and ids == [book["volume_id"]]:
            return True
    expected_isbns = {n for i in book["isbns"] if (n := isbn13(i))}
    actual = isbn13(item.get("isbn"))
    if expected_isbns and actual:
        return actual in expected_isbns
    if not allow_title:
        return False
    # Fetch resolved this URL, but an ISBN may be absent; still verify title+author.
    return normalized(item.get("title", "")) == normalized(book["title"]) and bool(
        {normalized(a) for a in book["authors"]} & {normalized(a) for a in item.get("author", [])}
    )


def redirected_uuid(data, headers, kind):
    # Never follow a server-controlled URL with an Authorization header.
    raw = (data or {}).get("url") or headers.get("Location")
    if not isinstance(raw, str):
        raise BookError("NeoDB redirect is missing its target.")
    target = urllib.parse.urlsplit(urllib.parse.urljoin(NEODB + "/", raw))
    if target.scheme != "https" or target.netloc != urllib.parse.urlsplit(NEODB).netloc or target.query or target.fragment:
        raise BookError("Refused an unexpected NeoDB redirect origin or query.")
    pattern = (r"/(?:api/)?book/(" + ID_PATTERN + r")/?") if kind == "book" else (r"/api/me/shelf/item/(" + ID_PATTERN + r")/?")
    match = re.fullmatch(pattern, target.path)
    if not match:
        raise BookError("Refused an unexpected NeoDB redirect path.")
    return match.group(1)


def get_item(client, ident):
    for _ in range(5):
        if not re.fullmatch(ID_PATTERN, ident):
            raise BookError("Invalid NeoDB item UUID.")
        status, data, headers = client.request("neodb", "/api/book/" + ident)
        if status == 302:
            ident = redirected_uuid(data, headers, "book")
            continue
        if status != 200 or data.get("category") != "book" or data.get("uuid") != ident:
            raise BookError("NeoDB did not resolve a matching book item.")
        return data
    raise BookError("Too many NeoDB book redirects.")


def work_authors(item):
    names = item.get("author") or [c["name"] for c in item.get("credits", []) if c.get("role") == "author"]
    return {normalized(a) for a in names}


def compatible_author(left, right):
    a, b = normalized(left).split(), normalized(right).split()
    if a == b:
        return bool(a)
    if len(a) < 2 or len(b) < 2 or (a[0], a[-1]) != (b[0], b[-1]):
        return False
    # Missing middle names/initials are edition metadata variants; explicitly
    # conflicting middle names still identify potentially different people.
    am, bm = a[1:-1], b[1:-1]
    return not am or not bm or (len(am) == len(bm) and all(x == y or (min(len(x), len(y)) == 1 and x[0] == y[0]) for x, y in zip(am, bm)))


def same_work(book, item):
    def titles(record):
        title = record.get('title', '')
        subtitle = record.get('subtitle')
        return {normalized(title), normalized(title + ' ' + subtitle)} if subtitle else {normalized(title)}
    return bool(titles(book) & titles(item)) and any(
        compatible_author(a, b) for a in book["authors"] for b in work_authors(item))


def list_shelf_marks(client, category="book"):
    """Read all personal shelves for a category, including private entries."""
    marks = []
    for shelf in ("wishlist", "progress", "complete", "dropped"):
        page = 1
        while page <= 100:
            status, data, _ = client.request("neodb", "/api/me/shelf/" + shelf,
                                             params={"category": category, "page": page, "page_size": 100})
            if status != 200 or not isinstance(data, dict) or not isinstance(data.get("data"), list) or not isinstance(data.get("pages"), int):
                raise BookError("Could not fully check existing shelves; refusing to risk a duplicate.")
            marks.extend(data["data"])
            if page >= data["pages"]:
                break
            page += 1
        else:
            raise BookError("Shelf pagination exceeded the safety limit; duplicate check incomplete.")
    return marks


def find_marked_work(client, book):
    candidates = {}
    for mark in list_shelf_marks(client):
        item = mark.get("item", {})
        if same_work(book, item):
            candidates[item["uuid"]] = item
        elif normalized(book['title']) == normalized(item.get('title', '')):
            names = [normalized(a).split() for a in book['authors']]
            owned = [a.split() for a in work_authors(item)]
            if not owned or any(a and b and (sorted(a) == sorted(b) or (a[-1] == b[-1] and a[0][0] == b[0][0])) for a in names for b in owned):
                raise BookError('An owned book has the same title and a potentially matching author variant; inspect before risking a duplicate.')
    if len(candidates) > 1:
        raise BookError("Multiple owned entries match this title and author; resolve duplicates before importing.")
    if not candidates:
        return None
    item = get_item(client, next(iter(candidates)))
    if not same_work(book, item):
        raise BookError("Existing work identity changed during lookup; no import attempted.")
    return item


def find_existing(client, book):
    # Read-only: do NOT call /catalog/fetch for previews; GET fetch can create items.
    query = book["isbns"][0] if book["isbns"] else book["title"]
    status, data, _ = client.request("neodb", "/api/catalog/search", params={"query": query, "category": "book"})
    if status != 200:
        raise BookError("NeoDB catalog search failed.")
    candidates = [item for item in data.get("data", []) if item.get("category") == "book" and same_edition(book, item)]
    if len(candidates) > 1:
        raise BookError("Multiple exact catalog editions found; resolve the duplicate in NeoDB before adding.")
    return get_item(client, candidates[0]["uuid"]) if candidates else None


def fetch_item(client, book, max_wait=90):
    deadline = time.monotonic() + max_wait
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise BookError("NeoDB import is still pending. Catalog may have changed, but no shelf entry was written; retry later.")
        status, data, headers = client.request("neodb", "/api/catalog/fetch", params={"url": book["google_books_url"]}, timeout=min(20, remaining))
        if status == 302:
            return get_item(client, redirected_uuid(data, headers, "book"))
        if status != 202:
            raise BookError(f"NeoDB could not import the Google Books URL (HTTP {status}); no shelf entry written. If unsupported, update the server's Google Books provider.")
        if deadline - time.monotonic() <= 15:
            raise BookError("NeoDB import is still pending. Catalog may have changed, but no shelf entry was written; retry later.")
        time.sleep(15)


def get_mark(client, item):
    ident = item["uuid"]
    for _ in range(5):
        status, data, headers = client.request("neodb", "/api/me/shelf/item/" + ident)
        if status == 302:
            ident = redirected_uuid(data, headers, "mark")
            continue
        if status == 404:
            return ident, None
        if status != 200 or data.get("item", {}).get("uuid") != ident:
            raise BookError("NeoDB returned an unexpected shelf entry.")
        return ident, data
    raise BookError("Too many NeoDB shelf redirects.")


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        raise BookError("NeoDB returned an invalid history timestamp.") from None
    if parsed.tzinfo is None:
        raise BookError("NeoDB history timestamp has no timezone.")
    return parsed


def local_timezone_name():
    # Use an IANA zone, not today's fixed UTC offset: historical DST matters.
    if os.environ.get("TZ"):
        return os.environ["TZ"].removeprefix(":")
    target = str(Path("/etc/localtime").resolve())
    if "/zoneinfo/" in target:
        return target.split("/zoneinfo/", 1)[1]
    try:
        return Path("/etc/timezone").read_text().strip()
    except OSError:
        raise BookError("Cannot detect the local timezone; supply --timezone with an IANA zone.") from None


def reading_intent(args):
    start, finish = args.start_date, args.finish_date
    read_shelf = getattr(args, 'read_shelf_date', None)
    dropped = getattr(args, 'dropped_date', None)
    shelf = args.shelf
    if dropped and (args.read or finish or read_shelf or shelf not in {None, 'dropped'}):
        raise BookError('A Dropped date cannot be combined with Read/finish dates or another shelf.')
    if read_shelf and finish:
        raise BookError('Use an actual finish date instead of a Read-shelf fallback date, not both.')
    if read_shelf and shelf not in {None, 'complete'}:
        raise BookError('A Read-shelf date requires the Read shelf (complete).')
    if args.read and shelf not in {None, "complete"}:
        raise BookError("--read conflicts with the requested shelf.")
    if finish and shelf not in {None, "complete"}:
        raise BookError("A finish date requires the Read shelf (complete).")
    if start and (shelf not in {None, "progress", "complete", "dropped"} or (shelf == 'dropped' and not dropped)):
        raise BookError("A Dropped reading start requires an explicit Dropped date; otherwise use Currently reading or Read.")
    if dropped:
        shelf = 'dropped'
    elif args.read or finish or read_shelf:
        shelf = "complete"
    elif start and shelf is None:
        shelf = "progress"
    intent = {"shelf": shelf, "start_date": start, "finish_date": finish,
              "timezone": None, "start_time": None, "finish_time": None,
              "read_shelf_date": read_shelf, "read_shelf_time": None,
              "dropped_date": dropped, "dropped_time": None}
    if not (start or finish or read_shelf or dropped):
        return intent
    zone_name = args.timezone or local_timezone_name()
    try:
        zone = ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise BookError("Unknown IANA timezone; supply a valid --timezone.") from None
    intent["timezone"] = zone_name
    for kind, value in (("start", start), ("finish", finish), ("read_shelf", read_shelf), ('dropped', dropped)):
        if value is None:
            continue
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                raise ValueError
            day = date.fromisoformat(value)
        except ValueError:
            raise BookError(f"{kind.capitalize()} date must be a valid YYYY-MM-DD date.") from None
        instant = datetime.combine(day, daytime.min, tzinfo=zone)
        if instant.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) != instant.replace(tzinfo=None):
            raise BookError("Selected date has no local midnight in this timezone; choose another timezone.")
        if instant > datetime.now(timezone.utc):
            raise BookError("Reading dates cannot be in the future.")
        intent[kind + "_time"] = instant.isoformat()
    if start and finish and start > finish:
        raise BookError("Start date must not be after finish date.")
    if start and read_shelf and start > read_shelf:
        raise HistoryConflict('Reading start follows the Read-shelf date; inspect this possible reread before importing.')
    if start and dropped and start > dropped:
        raise HistoryConflict('Reading start follows the Dropped date; inspect the source before importing.')
    return intent


def date_matches(value, day, zone_name):
    return timestamp(value).astimezone(ZoneInfo(zone_name)).date().isoformat() == day


def get_history(client, ident):
    if not re.fullmatch(ID_PATTERN, ident):
        raise BookError("Invalid NeoDB item UUID.")
    logs = []
    for page in range(1, 101):
        status, data, _ = client.request("neodb", "/api/me/shelf/item/" + ident + "/logs", params={"page": page, "page_size": 100})
        if status != 200:
            raise BookError("Could not read NeoDB reading history; re-preview before writing.")
        rows, pages = data.get("data"), data.get("pages")
        if not isinstance(rows, list) or not isinstance(pages, int) or pages < 0:
            raise BookError("NeoDB returned unexpected reading-history data.")
        for row in rows:
            if not isinstance(row, dict):
                raise BookError("NeoDB returned unexpected reading-history data.")
            timestamp(row.get("timestamp"))
        logs.extend(rows)
        if page >= pages:
            return logs
    raise BookError("History pagination exceeded safety limit; no complete history available.")


def history_has(logs, shelf, day, zone_name):
    return any(row.get("shelf_type") == shelf and date_matches(row["timestamp"], day, zone_name) for row in logs)


def history_snapshot(logs):
    return sorted(json.dumps(row, sort_keys=True) for row in logs)


def merge_tags(existing, additions):
    # Preserve every existing tag exactly; only deduplicate new additions.
    merged = list(existing)
    seen = {t.casefold() for t in existing}
    for tag in tag_list(additions):
        if tag.casefold() not in seen:
            merged.append(tag)
            seen.add(tag.casefold())
    return merged


def mark_payload(existing, *, tags, shelf=None, visibility=None, rating=None, comment=None):
    existing = existing or {}
    payload = {
        "shelf_type": shelf if shelf is not None else existing.get("shelf_type", "wishlist"),
        "visibility": VISIBILITY[visibility] if visibility is not None else existing.get("visibility", 2),
        "rating_grade": rating if rating is not None else (existing.get("rating_grade") or 0),
        "comment_text": comment if comment is not None else (existing.get("comment_text") or ""),
        "tags": merge_tags(existing.get("tags") or [], tags),
        "post_to_fediverse": False,
    }
    if existing.get("created_time") and payload["shelf_type"] == existing.get("shelf_type"):
        payload["created_time"] = existing["created_time"]
    return payload


def unchanged(existing, payload):
    if not existing:
        return False
    return all(payload[k] == (existing.get(k) or empty) for k, empty in (
        ("shelf_type", ""), ("rating_grade", 0), ("comment_text", "")
    )) and payload["visibility"] == existing.get("visibility") and set(payload["tags"]) == set(existing.get("tags") or []) and (
        "created_time" not in payload or timestamp(payload["created_time"]) == timestamp(existing.get("created_time"))
    )


def reading_plan(existing, payload, intent, logs):
    final = dict(payload)
    if intent["finish_date"]:
        day, desired = intent["finish_date"], intent["finish_time"]
    elif intent.get('read_shelf_date'):
        day, desired = intent['read_shelf_date'], intent['read_shelf_time']
    elif intent.get('dropped_date'):
        day, desired = intent['dropped_date'], intent['dropped_time']
    elif intent["start_date"] and final["shelf_type"] == "progress":
        day, desired = intent["start_date"], intent["start_time"]
    else:
        day, desired = None, None
    if desired:
        # A date-only request need not retime an already-correct entry that day.
        if existing and existing["shelf_type"] == final["shelf_type"] and date_matches(existing["created_time"], day, intent["timezone"]):
            final["created_time"] = existing["created_time"]
        else:
            final["created_time"] = desired
    steps = []
    start = intent["start_date"]
    if start and final["shelf_type"] != "progress" and not history_has(logs, "progress", start, intent["timezone"]):
        entry = mark_payload(existing, tags=[], shelf="progress")
        entry["created_time"] = intent["start_time"]
        steps.append({"reason": "record_start", "entry": entry})
    completion_day = intent['finish_date'] or intent.get('read_shelf_date') or intent.get('dropped_date')
    if existing and completion_day and existing["shelf_type"] == "progress" and not start:
        started = timestamp(existing["created_time"]).astimezone(ZoneInfo(intent["timezone"])).date().isoformat()
        if started > completion_day:
            raise BookError("Finish date precedes the current reading start; supply/correct the start date.")
    if existing and start and final["shelf_type"] == "complete" and not completion_day and existing["shelf_type"] == "complete":
        finished = timestamp(existing["created_time"]).astimezone(ZoneInfo(intent["timezone"])).date().isoformat()
        if start > finished:
            raise BookError("Start date follows the existing completion; supply a finish date for this reading.")
    if steps or not unchanged(existing, final) or not verify_dates(logs, intent):
        steps.append({"reason": "save_final_entry", "entry": final})
    return final, steps


def verify_dates(logs, intent):
    return all(not intent.get(kind + "_date") or history_has(logs, shelf, intent[kind + "_date"], intent["timezone"])
               for kind, shelf in (("start", "progress"), ("finish", "complete"), ('read_shelf', 'complete'), ('dropped', 'dropped')))


def save_mark(client, ident, payload):
    status, _, _ = client.request("neodb", "/api/me/shelf/item/" + ident, method="POST", payload=payload)
    if status == 307:
        # State may differ on the new item. Re-read/re-plan, don't blindly repost.
        raise BookError("Book merged during write; no automatic repost. Run a fresh preview before retrying.")
    if status != 200:
        raise BookError(f"NeoDB shelf write failed (HTTP {status}).")


def add_book(client, args):
    intent = reading_intent(args)  # Reject bad dates/conflicts before any network/import.
    dated = bool(intent["start_date"] or intent["finish_date"] or intent.get('read_shelf_date') or intent.get('dropped_date'))
    book = get_volume(client, args.volume_id)
    tags = tag_list([*([] if args.no_category_tags else book["category_tags"]), *args.tag])
    item = find_marked_work(client, book) if getattr(args, "reuse_marked_work", False) else None
    reused_owned_work = item is not None
    if item is None:
        item = find_existing(client, book)
    if args.apply and item is None:
        item = fetch_item(client, book, args.max_wait)
    if item and not (same_work(book, item) if reused_owned_work else same_edition(book, item, allow_title=True)):
        raise BookError("Imported edition does not match Google Books title/author/ISBN; no shelf entry written.")
    ident, existing = get_mark(client, item) if item else (None, None)
    if item and ident != item["uuid"]:
        item = get_item(client, ident)
        if not (same_work(book, item) if reused_owned_work else same_edition(book, item, allow_title=True)):
            raise BookError("Merged edition identity differs; no shelf entry written.")
    if existing and getattr(args, "protect_history", False):
        if existing["shelf_type"] == "progress":
            raise HistoryConflict("Existing Reading entry may have numeric progress; approval required before replacing it.")
        completion_day = intent['finish_date'] or intent.get('read_shelf_date')
        if existing["shelf_type"] == "complete" and completion_day and not date_matches(existing["created_time"], completion_day, intent["timezone"]):
            approved_from = getattr(args, 'allow_complete_date_correction_from', None)
            if not approved_from or timestamp(existing['created_time']) != timestamp(approved_from):
                raise HistoryConflict("Existing completion date differs from BookWyrm; approval required before retiming it.")
        if existing['shelf_type'] == 'dropped' and intent.get('dropped_date') and not date_matches(existing['created_time'], intent['dropped_date'], intent['timezone']):
            raise HistoryConflict('Existing Dropped date differs from the source; approval required before retiming it.')
    logs = get_history(client, ident) if item and dated else []
    payload = mark_payload(existing, tags=tags, shelf=intent["shelf"], visibility=args.visibility, rating=args.rating, comment=args.comment)
    payload, steps = reading_plan(existing, payload, intent, logs)
    result = {
        "mode": "apply" if args.apply else "preview",
        "book": book,
        "catalog_import_needed": item is None,
        "neodb_url": NEODB + "/book/" + ident if ident else None,
        "existing_entry": existing is not None,
        "reused_owned_work": reused_owned_work,
        "existing_status": {k: existing.get(k) for k in ("shelf_type", "created_time", "visibility")} if existing else None,
        "proposed_entry": payload,
        "reading_dates": {k: intent[k] for k in ("start_date", "finish_date", "timezone")},
        "proposed_steps": steps,
        "warnings": ["Preview never calls the catalog fetch endpoint. An absent exact match in search is not proof the book is absent; import will resolve the source URL."] if item is None else [],
    }
    if intent.get('read_shelf_date'):
        result['status_date_source'] = {'kind': 'read_shelf', 'date': intent['read_shelf_date'], 'timezone': intent['timezone'],
                                      'actual_finish_date_known': False}
    if intent.get('dropped_date'):
        result['dropped_date'] = intent['dropped_date']
    if dated and existing:
        result["warnings"].append("Dates may retime the current status log or temporarily move the book to Reading to record its start. Review the steps; a retimed log replaces its old timestamp.")
    if not args.apply:
        result["written"] = False
        return result
    return apply_steps(client, item, existing, intent, logs, result)


def apply_steps(client, item, existing, intent, logs, result):
    """Apply a previewed shelf plan, verifying each transition before continuing."""
    ident = item["uuid"]
    steps = result["proposed_steps"]
    dated = any(intent.get(k + "_date") for k in ("start", "finish", "read_shelf", "dropped"))
    if not steps:
        result.update(written=False, outcome="already_matches")
        return result
    result.update(written=False, verified=False, steps_completed=0)
    expected = existing
    for step in steps:
        # Check both current mark and history before each write; never blindly replay.
        latest_ident, latest = get_mark(client, item)
        if latest_ident != ident or latest != expected:
            raise BookError("Shelf entry changed during import; run a new preview. No further shelf writes made; earlier steps may have succeeded.")
        if dated and history_snapshot(get_history(client, ident)) != history_snapshot(logs):
            raise BookError("Reading history changed during import; re-preview. No further shelf writes made; earlier steps may have succeeded.")
        save_mark(client, ident, step["entry"])
        result["written"] = True
        result["steps_completed"] += 1
        result["outcome"] = "created" if existing is None else "updated"
        try:
            verified_ident, verified = get_mark(client, item)
            matched = verified_ident == ident and unchanged(verified, step["entry"])
            if dated:
                logs = get_history(client, ident)
                if step["reason"] == "record_start":
                    matched = matched and history_has(logs, "progress", intent["start_date"], intent["timezone"])
                else:
                    matched = matched and verify_dates(logs, intent)
        except BookError:
            matched = False
        if not matched:
            result["warnings"].append("Write succeeded but verification failed; stopped before any further steps. Inspect NeoDB before retrying.")
            return result
        expected = verified
    result["verified"] = True
    return result


def list_tags(client):
    tags = []
    page = 1
    while page <= 100:
        status, data, _ = client.request("neodb", "/api/me/tag/", params={"page": page, "page_size": 100})
        if status != 200:
            raise BookError("NeoDB tag listing failed.")
        tags.extend(data.get("data", []))
        if page >= data.get("pages", 1):
            return {"tags": tags}
        page += 1
    raise BookError("Tag pagination exceeded safety limit; not a complete tag list.")


def collection_rows(client, path):
    rows, expected = [], None
    for page in range(1, 101):
        status, data, _ = client.request('neodb', path, params={'page': page, 'page_size': 20})
        if status != 200 or not isinstance(data, dict) or not isinstance(data.get('data'), list):
            raise BookError('Could not read complete collection data.')
        count, pages = data.get('count'), data.get('pages')
        if type(count) is not int or count < 0 or type(pages) is not int or not 0 <= pages <= 100:
            raise BookError('Invalid collection pagination.')
        if expected is not None and expected != (count, pages):
            raise BookError('Collection changed during pagination; no complete result.')
        expected = (count, pages)
        rows.extend(data['data'])
        if page >= pages:
            if len(rows) != count:
                raise BookError('Incomplete collection item count.')
            return rows
        if not data['data']:
            raise BookError('Missing collection page.')
    raise BookError('Collection pagination exceeded safety limit.')


def collection_data(client, ident):
    if not re.fullmatch(ID_PATTERN, ident):
        raise BookError('Invalid collection UUID.')
    status, collection, _ = client.request('neodb', '/api/me/collection/' + ident)
    if status != 200 or collection.get('uuid') != ident:
        raise BookError('Owned collection not found or identity changed.')
    rows = collection_rows(client, '/api/me/collection/' + ident + '/item/')
    ids = [r['item']['uuid'] for r in rows]
    if len(set(ids)) != len(ids):
        raise BookError('Duplicate collection items; inspect before updating.')
    return {'collection': collection, 'items': rows}


def set_rating(client, args):
    """Rate an existing catalog book without Google or catalog writes."""
    item = get_item(client, args.item_uuid)
    ident, existing = get_mark(client, item)
    if ident != item['uuid']:
        raise BookError('Shelf entry redirected; inspect before rating.')
    if existing is None:
        owned = find_marked_work(client, {'title': item['title'], 'authors': sorted(work_authors(item))})
        if owned is not None:
            raise BookError('Another owned edition matches this collection book; preserve/reconcile that entry before adding a duplicate.')
    logs = get_history(client, ident)
    payload = mark_payload(existing, tags=[], rating=args.rating)
    intent = None
    if args.unread_date and (not existing or existing['shelf_type'] != 'complete'):
        options = parser().parse_args(['add', '--volume-id=unused', '--read',
                                      '--read-shelf-date', args.unread_date,
                                      '--timezone', args.timezone or local_timezone_name()])
        intent = reading_intent(options)
        payload['shelf_type'] = 'complete'
        payload, _ = reading_plan(existing, payload, intent, logs)
    result = {'title': item['title'], 'neodb_url': NEODB + '/book/' + ident,
              'existing_entry': existing, 'proposed_entry': payload, 'written': False}
    if not args.apply:
        return result
    if existing and unchanged(existing, payload) and (not intent or verify_dates(logs, intent)):
        return dict(result, outcome='already_matches', verified=True)
    expected_time = existing.get('created_time') if existing else 'none'
    if args.expected_time != expected_time:
        raise BookError('Fresh preview --expected-time required; no rating write made.')
    backup_dir = Path.home() / '.cache/neodb-book-add/rating-repair'
    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    backup = backup_dir / (ident + '-' + str(time.time_ns()) + '.json')
    fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as output:
        json.dump({'item': item, 'entry': existing, 'history': logs, 'requested': payload}, output)
    latest_ident, latest = get_mark(client, item)
    if latest_ident != ident or latest != existing or history_snapshot(get_history(client, ident)) != history_snapshot(logs):
        raise BookError('Entry/history changed during update; no write made.')
    save_mark(client, ident, payload)
    result.update(written=True, verified=False, backup=str(backup))
    try:
        verified_ident, verified = get_mark(client, item)
        after = get_history(client, ident)
        dates_preserved = sorted((r['shelf_type'], r['timestamp']) for r in logs) == sorted((r['shelf_type'], r['timestamp']) for r in after)
        result['verified'] = verified_ident == ident and unchanged(verified, payload) and (verify_dates(after, intent) if intent else dates_preserved)
    except BookError:
        pass
    result['outcome'] = 'updated' if result['verified'] else 'verification_failed'
    return result


def set_read_date(client, args):
    """Retimestamp one existing Read mark; no Google or catalog import."""
    options = parser().parse_args(['add', '--volume-id=unused', '--read',
                                  '--read-shelf-date', args.date,
                                  '--timezone', args.timezone or local_timezone_name()])
    intent = reading_intent(options)
    item = get_item(client, args.item_uuid)
    ident, existing = get_mark(client, item)
    if ident != item['uuid'] or not existing or existing['shelf_type'] != 'complete':
        raise BookError('Target must be an existing, unmerged Read entry; no update made.')
    logs = get_history(client, ident)
    payload, steps = reading_plan(existing, mark_payload(existing, tags=[]), intent, logs)
    result = {'title': item['title'], 'neodb_url': NEODB + '/book/' + ident,
              'old_timestamp': existing['created_time'], 'proposed_entry': payload,
              'proposed_steps': steps, 'read_date': args.date, 'timezone': intent['timezone'],
              'written': False}
    if not args.apply:
        return result
    if not steps:
        return dict(result, outcome='already_matches', verified=True)
    if not args.expected_time or timestamp(existing['created_time']) != timestamp(args.expected_time):
        raise BookError('A fresh preview and its exact --expected-time are required before retiming.')
    backup_dir = Path.home() / '.cache/neodb-book-add/read-date-repair'
    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    backup = backup_dir / (ident + '-' + str(time.time_ns()) + '.json')
    fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as output:
        json.dump({'item': item, 'entry': existing, 'history': logs, 'requested_date': args.date}, output)
    latest_ident, latest = get_mark(client, item)
    if latest_ident != ident or latest != existing or history_snapshot(get_history(client, ident)) != history_snapshot(logs):
        raise BookError('Entry/history changed during preview; no write made.')
    save_mark(client, ident, payload)
    result.update(written=True, verified=False, backup=str(backup))
    try:
        verified_ident, verified = get_mark(client, item)
        result['verified'] = verified_ident == ident and unchanged(verified, payload) and verify_dates(get_history(client, ident), intent)
    except BookError:
        pass
    result['outcome'] = 'updated' if result['verified'] else 'verification_failed'
    return result


def parser():
    root = argparse.ArgumentParser(description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)
    search = commands.add_parser("lookup", help="Read-only Google Books search; choose an explicit volume ID")
    search.add_argument("title", nargs="?")
    search.add_argument("--author")
    search.add_argument("--isbn")
    search.add_argument("--limit", type=int, choices=range(1, 11), default=5, metavar="1..10")
    raw_search = commands.add_parser("search", help="Read-only plain Google Books query when strict title/ISBN lookup has no results")
    raw_search.add_argument("query")
    raw_search.add_argument("--limit", type=int, choices=range(1, 41), default=10)
    volume = commands.add_parser("volume", help="Read-only complete metadata for one Google Books volume")
    volume.add_argument("volume_id")
    commands.add_parser("status", help="Read-only authentication check (no keys printed)")
    commands.add_parser("tags", help="Read-only list of existing NeoDB tags")
    history = commands.add_parser("history", help="Read-only complete reading history for a NeoDB item UUID")
    history.add_argument("item_uuid")
    commands.add_parser('collections', help='Read all owned NeoDB collections')
    collection = commands.add_parser('collection', help='Read all items in one owned collection')
    collection.add_argument('--uuid', required=True)
    rate = commands.add_parser('rate', help='Preview/update personal rating on an exact catalog book; no Google lookup')
    rate.add_argument('--item-uuid', required=True)
    rate.add_argument('--rating', required=True, type=int, choices=range(1, 11))
    rate.add_argument('--unread-date', metavar='YYYY-MM-DD', help='Make non-Read entries Read on this date; preserve existing Read dates')
    rate.add_argument('--timezone', metavar='IANA_ZONE')
    rate.add_argument('--expected-time', help='Current timestamp from preview, or none for a missing mark')
    rate.add_argument('--apply', action='store_true')
    read_date = commands.add_parser('read-date', help='Preview/update the date of an existing Read mark without Google or catalog changes')
    read_date.add_argument('--item-uuid', required=True)
    read_date.add_argument('--date', required=True, metavar='YYYY-MM-DD')
    read_date.add_argument('--timezone', metavar='IANA_ZONE')
    read_date.add_argument('--expected-time', help='Exact current timestamp from the fresh preview; required for a write')
    read_date.add_argument('--apply', action='store_true')
    add = commands.add_parser("add", help="Preview by default; --apply imports catalog + creates/updates the shelf entry")
    add.add_argument("--volume-id", required=True)
    add.add_argument("--allow-separate-edition", dest="reuse_marked_work", action="store_false", default=True,
                     help="Only when explicitly requested: allow a new shelf entry for another edition of an owned work")
    add.add_argument("--tag", action="append", default=[])
    add.add_argument("--no-category-tags", action="store_true")
    add.add_argument("--shelf", choices=SHELVES, default=None, help="New default: wishlist; existing entries retain shelf unless reading intent supplied")
    add.add_argument("--read", action="store_true", help="Mark as Read without requiring/inventing reading dates")
    add.add_argument("--protect-history", action="store_true", help="Batch guard: stop before retiming Read dates or replacing a Reading entry")
    add.add_argument("--start-date", metavar="YYYY-MM-DD", help="Record reading start; selects Reading unless also finishing/marking Read")
    add.add_argument("--finish-date", metavar="YYYY-MM-DD", help="Record reading finish and select Read")
    add.add_argument('--read-shelf-date', metavar='YYYY-MM-DD', help='Source Read-shelf timestamp when actual finish is unknown; not a finish date')
    add.add_argument('--dropped-date', metavar='YYYY-MM-DD', help='Date the Dropped status; may use source shelf timestamp, not a finish date')
    add.add_argument("--timezone", metavar="IANA_ZONE", help="Date timezone; default is detected local IANA zone")
    add.add_argument("--visibility", choices=VISIBILITY, default=None, help="New default: private; existing entries retain visibility")
    add.add_argument("--rating", type=int, choices=range(0, 11), metavar="0..10", help="Omit to preserve; 0 clears rating")
    add.add_argument("--comment", default=None, help="Omit to preserve; empty string clears comment")
    add.add_argument("--max-wait", type=int, choices=range(15, 91), default=90, metavar="15..90")
    add.add_argument("--apply", action="store_true", help="Explicitly allow external writes, including GET /catalog/fetch")
    return root


def main():
    root = parser()
    args = root.parse_args()
    client = Client()
    try:
        if args.command == "lookup":
            if not args.title and not args.isbn:
                root.error("lookup requires a title or --isbn")
            output = lookup(client, args.title, args.author, args.isbn, args.limit)
        elif args.command == "search":
            output = search_volumes(client, args.query, args.limit)
        elif args.command == "volume":
            output = get_volume(client, args.volume_id)
        elif args.command == "tags":
            output = list_tags(client)
        elif args.command == "history":
            output = {"history": get_history(client, args.item_uuid)}
        elif args.command == 'read-date':
            output = set_read_date(client, args)
        elif args.command == 'collections':
            output = {'collections': collection_rows(client, '/api/me/collection/')}
        elif args.command == 'collection':
            output = collection_data(client, args.uuid)
        elif args.command == 'rate':
            output = set_rating(client, args)
        elif args.command == "status":
            credential("GOOGLE_BOOKS_API_KEY")
            status, data, _ = client.request("neodb", "/api/me")
            if status != 200:
                raise BookError("NeoDB authentication check failed.")
            output = {"neodb": NEODB, "neodb_authenticated": True, "username": data.get("username"), "google_books_key_available": True, "google_books_key_verified": False}
        else:
            output = add_book(client, args)
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0
    except BookError as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1
    except (KeyError, TypeError, ValueError, AttributeError):
        print(json.dumps({"error": "Unexpected API data; stopped safely. Inspect NeoDB before retrying if --apply was used."}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

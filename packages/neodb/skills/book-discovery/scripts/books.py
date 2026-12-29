#!/usr/bin/env python3
"""Read-only personalized book discovery using authenticated NeoDB shelves."""
import argparse
import ast
from datetime import datetime, timezone
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

NEODB = 'https://neodb.erikvancraddock.com'
ACCOUNT = 'erik'
CACHE = Path(os.environ.get('XDG_CACHE_HOME', str(Path.home() / '.cache'))) / 'book-discovery'
TTL = 24 * 60 * 60
REQUEST_INTERVAL = 0.5
SCHEMA_VERSION = 2
SHELVES = {'wishlist': 'To Read', 'progress': 'Currently Reading',
           'complete': 'Read', 'dropped': 'Stopped Reading'}
BLOCKED = {'Read', 'Currently Reading', 'Stopped Reading'}
ID_PATTERN = r'[A-Za-z0-9]{21,22}'
SAFE_PATH = re.compile(r'/api/(?:me|me/shelf/(?:wishlist|progress|complete|dropped)|book/' + ID_PATTERN + r')')


class DataError(Exception):
    pass


def api_key():
    token = os.environ.get('NEODB_API_KEY', '').strip()
    if not token:
        try:
            lines = (Path.home() / '.zsh_local').read_text().splitlines()
        except OSError:
            lines = []
        for line in lines:
            match = re.fullmatch(r'\s*(?:export\s+)?NEODB_API_KEY\s*=\s*(.*?)\s*', line)
            if not match:
                continue
            value = match[1]
            if '$' in value or '`' in value:
                continue
            try:
                parsed = ast.literal_eval(value)
            except (ValueError, SyntaxError):
                parsed = value if re.fullmatch(r'[A-Za-z0-9_./+=-]+', value) else None
            if isinstance(parsed, str):
                token = parsed.strip()
    if not token or any(c in token for c in '\r\n'):
        raise DataError('No usable NEODB_API_KEY; configure the environment or a simple literal in ~/.zsh_local. Do not paste secrets into chat.')
    return token


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise DataError('Redirect refused; inspect the merged item or service URL before proceeding')


def fetch(url, token):
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != 'https' or parts.netloc != urllib.parse.urlsplit(NEODB).netloc or parts.fragment or not SAFE_PATH.fullmatch(parts.path):
        raise DataError('Unexpected origin or non-read-only endpoint refused')
    if not isinstance(token, str) or not token or any(c in token for c in '\r\n'):
        raise DataError('Invalid NeoDB credential')
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'PersonalBookDiscovery/2.0 (read-only)',
                                                 'Accept': 'application/json', 'Authorization': 'Bearer ' + token}, method='GET')
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=20) as response:
            data = json.loads(response.read().decode('utf-8'))
        if not isinstance(data, dict):
            raise DataError('NeoDB returned an invalid JSON object')
        return data
    except urllib.error.HTTPError as exc:
        retry = exc.headers.get('Retry-After') if exc.headers else None
        detail = '; stop requests and retry later' if exc.code in (429, 503) else ''
        if detail and retry and re.fullmatch(r'[\w ,:+-]{1,80}', retry):
            detail += f' (Retry-After: {retry})'
        exc.close()
        raise DataError(f'NeoDB returned HTTP {exc.code}{detail}') from None
    except (UnicodeError, json.JSONDecodeError):
        raise DataError('NeoDB returned non-JSON data') from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise DataError('NeoDB connection failed (credentials and response bodies withheld)') from None


class Client:
    def __init__(self):
        self.token = api_key()
        self.last_request = None
        self.deadline = time.monotonic() + 105

    def get(self, path, **params):
        if not SAFE_PATH.fullmatch(path):
            raise DataError('Non-read-only endpoint refused')
        if self.last_request is not None:
            time.sleep(max(0, REQUEST_INTERVAL - (time.monotonic() - self.last_request)))
        if time.monotonic() + 20 > self.deadline:
            raise DataError('Refresh deadline reached; previous complete snapshot retained')
        self.last_request = time.monotonic()
        return fetch(NEODB + path + ('?' + urllib.parse.urlencode(params) if params else ''), self.token)


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def plain(value):
    parser = PlainText()
    parser.feed(value or '')
    return ' '.join(' '.join(parser.parts).split())


def strings(value):
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        raise DataError('Invalid book names/tags metadata')
    return value


def item_data(item):
    if not isinstance(item, dict) or item.get('category') != 'book' or not re.fullmatch(ID_PATTERN, item.get('uuid', '')) or not isinstance(item.get('title'), str) or not item['title'].strip():
        raise DataError('NeoDB returned an invalid book identity')
    authors = strings(item.get('author'))
    if not authors:
        credits = item.get('credits') or []
        if not isinstance(credits, list) or any(not isinstance(c, dict) for c in credits):
            raise DataError('Invalid book credits')
        authors = strings([c.get('name') for c in credits if c.get('role') == 'author'])
    return {'id': item['uuid'], 'title': item['title'], 'subtitle': item.get('subtitle'),
            'authors': authors, 'author': ', '.join(authors), 'url': NEODB + '/book/' + item['uuid'],
            'description': plain(item.get('description') or item.get('brief')),
            'catalog_tags': strings(item.get('tags')), 'genres': strings(item.get('genre')),
            'series': item.get('series'), 'format': item.get('format'), 'pages': item.get('pages'),
            'isbn': item.get('isbn'), 'language': strings(item.get('language'))}


def mark_data(mark, shelf):
    if not isinstance(mark, dict) or mark.get('shelf_type') != shelf or not isinstance(mark.get('owner'), dict) or mark['owner'].get('username') != ACCOUNT:
        raise DataError('Unexpected shelf or account in NeoDB response')
    book = item_data(mark.get('item'))
    grade = mark.get('rating_grade')
    if grade is not None and (type(grade) is not int or not 0 <= grade <= 10):
        raise DataError('Invalid personal rating')
    if type(mark.get('visibility')) is not int or mark['visibility'] not in (0, 1, 2):
        raise DataError('Invalid shelf visibility')
    comment = mark.get('comment_text')
    if comment is not None and not isinstance(comment, str):
        raise DataError('Invalid personal review')
    try:
        stamp = datetime.fromisoformat(mark['created_time'].replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            raise ValueError
    except (KeyError, AttributeError, ValueError):
        raise DataError('Invalid shelf status timestamp') from None
    tags = strings(mark.get('tags'))
    book.update(shelf_type=shelf, shelves=[SHELVES[shelf]], status_time=mark['created_time'],
                visibility=mark['visibility'], tags=tags, rating_grade=grade or None,
                comment=comment or '', favorite=bool({normalize(t) for t in tags} & {'favorite', 'favorites'}))
    return book


def neodb_snapshot(client=None):
    client = client or Client()
    fetched_at = now()
    if client.get('/api/me').get('username') != ACCOUNT:
        raise DataError('NeoDB credential belongs to an unexpected account')
    books, ids, counts = [], set(), {}
    for shelf, label in SHELVES.items():
        expected = None
        received = 0
        for page in range(1, 101):
            # This instance computes `pages` using 20 even for larger requests.
            data = client.get('/api/me/shelf/' + shelf, category='book', page=page, page_size=20)
            rows, pages, count = data.get('data'), data.get('pages'), data.get('count')
            if not isinstance(rows, list) or type(pages) is not int or not 0 <= pages <= 100 or type(count) is not int or count < 0 or (pages == 0 and count != 0):
                raise DataError('Invalid NeoDB shelf pagination/count')
            if expected is None:
                expected = (pages, count)
            elif expected != (pages, count):
                raise DataError('NeoDB shelf changed during refresh; retry later')
            for mark in rows:
                book = mark_data(mark, shelf)
                if book['id'] in ids:
                    raise DataError('Duplicate/moved NeoDB entry during pagination; previous snapshot retained')
                ids.add(book['id'])
                books.append(book)
            received += len(rows)
            if page >= pages:
                if received != count:
                    raise DataError('Incomplete NeoDB shelf: item count mismatch')
                counts[label] = {'type': shelf, 'count': count, 'pages': pages}
                break
            if not rows:
                raise DataError('Incomplete NeoDB shelf pagination')
        else:
            raise DataError('NeoDB shelf pagination safety limit reached')
    return {'schema_version': SCHEMA_VERSION, 'source': NEODB, 'account': ACCOUNT,
            'transport': 'authenticated-neodb-api', 'fetched_at': fetched_at,
            'coverage': 'All pages of own wishlist, progress, complete, and dropped book shelves, including private entries. No unshelved catalog books, inventory, or historical reading-log reconstruction.',
            'shelves': counts, 'books': books}


def now():
    return datetime.now(timezone.utc).isoformat()


def save(data):
    CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix='neodb-', dir=CACHE)
    try:
        with os.fdopen(fd, 'w') as output:
            json.dump(data, output, ensure_ascii=False)
            output.write('\n')
        os.replace(temporary, CACHE / 'neodb.json')
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def load():
    try:
        data = json.loads((CACHE / 'neodb.json').read_text())
        if data.get('schema_version') != SCHEMA_VERSION or data.get('source') != NEODB or data.get('account') != ACCOUNT or not isinstance(data.get('books'), list) or not isinstance(data.get('shelves'), dict):
            raise ValueError
        return data
    except (OSError, ValueError, AttributeError):
        raise DataError('No usable NeoDB snapshot; run sync --source neodb') from None


def status():
    try:
        data = load()
        stamp = datetime.fromisoformat(data['fetched_at'])
        if stamp.tzinfo is None:
            raise ValueError
        age = (datetime.now(timezone.utc) - stamp).total_seconds()
        return {'fetched_at': data['fetched_at'], 'stale': age < 0 or age > TTL,
                'count': len(data['books']), 'coverage': data['coverage'],
                'transport': data['transport'], 'shelves': data['shelves']}
    except (DataError, KeyError, TypeError, ValueError):
        return {'missing': True, 'stale': True}


def normalize(value):
    value = unicodedata.normalize('NFKD', value or '').casefold()
    return ' '.join(re.sub(r'[^\w\s]', ' ', value).split())


def title_keys(title):
    # Remove only harmless edition qualifiers, never book/volume numbers,
    # subtitles, collections, abridgements, or adaptations.
    title = re.sub(r'\s*\((?:unabridged|\d+(?:st|nd|rd|th) anniversary edition|national book award winner)\)\s*', ' ', title, flags=re.I)
    return {normalize(title)} - {''}


def authors(book):
    return strings(book.get('authors')) or strings(book.get('author'))


def same_author(a, b):
    def identity(value):
        parts = value.split(',')
        if len(parts) == 2 and len(parts[0].split()) == 1:
            value = parts[1] + ' ' + parts[0]
        return normalize(value).split()
    left, right = identity(a), identity(b)
    if left == right:
        return bool(left)
    if len(left) < 2 or len(right) < 2 or left[-1] != right[-1]:
        return False
    def compatible(x, y):
        return x == y or (min(len(x), len(y)) == 1 and x[0] == y[0])
    return compatible(left[0], right[0]) and (not left[1:-1] or not right[1:-1] or
            (len(left[1:-1]) == len(right[1:-1]) and all(compatible(x, y) for x, y in zip(left[1:-1], right[1:-1]))))


def same_book(a, b):
    return bool(title_keys(a['title']) & title_keys(b['title'])) and any(same_author(x, y) for x in authors(a) for y in authors(b))


def possible_title(a, b):
    # Discovery only, not automatic identity: subtitles and omnibus membership
    # can hide an already-read work. All such possibilities require review.
    x, y = normalize(a), normalize(b)
    return bool(x and y) and (x == y or x.startswith(y + ' ') or y.startswith(x + ' ') or
                              normalize(a.split(':')[0]) == normalize(b.split(':')[0]))


def history_for(book, history):
    return [h for h in history if same_book(book, h)]


def blocked(book, history):
    return any(set(h['shelves']) & BLOCKED for h in history_for(book, history))


ALIASES = {'sci fi': 'science fiction', 'scifi': 'science fiction', 'sf': 'science fiction',
           'economics': 'economic', 'memoir': 'memoir'}


def candidates(genre, limit, include_blocked=False):
    data = load()
    query = ALIASES.get(normalize(genre), normalize(genre))
    if not query:
        raise DataError('Genre cannot be empty')
    matches = []
    for book in data['books']:
        fields = (book.get('genres') or []) + (book.get('tags') or []) + (book.get('catalog_tags') or [])
        if not any(re.search(r'(?:^|\s)' + re.escape(query), normalize(f)) for f in fields):
            continue
        history = history_for(book, data['books'])
        possible = [h for h in data['books'] if possible_title(book['title'], h['title']) and h not in history and h['id'] != book['id']]
        conflict = blocked(book, data['books'])
        if not include_blocked and (book['shelf_type'] != 'wishlist' or conflict or possible):
            continue
        item = dict(book, on_to_read=book['shelf_type'] == 'wishlist', excluded=conflict,
                    needs_manual_review=bool(possible), possible_history_matches=possible)
        item['description'] = item.get('description', '')[:1200]
        matches.append(item)
    matches.sort(key=lambda b: (not b['on_to_read'], b['title']))
    return {'genre': genre, 'snapshot': status(), 'total': len(matches), 'books': matches[:limit],
            'note': 'Lexical tags/genre filter, not taste ranking. Default pool is unblocked NeoDB wishlist entries, not an ownership inventory. Missing metadata/possible matches can hide eligible books; inspect --include-blocked and research external discoveries.'}


def check(title, author):
    target = {'title': title, 'author': author}
    snapshot = status()
    if snapshot.get('missing'):
        return {'query': target, 'snapshot': snapshot, 'neodb': {'unavailable': True},
                'excluded': None, 'on_to_read': False, 'history_verified': False, 'needs_manual_review': True}
    rows = load()['books']
    exact = history_for(target, rows)
    possible = [b for b in rows if possible_title(title, b['title']) and b not in exact]
    shelves = {s for b in exact for s in b['shelves']}
    fresh = not snapshot['stale']
    return {'query': target, 'snapshot': snapshot, 'neodb': {'matches': exact, 'possible_title_matches': possible},
            'excluded': bool(shelves & BLOCKED) if fresh or exact else None,
            'on_to_read': 'To Read' in shelves, 'history_verified': fresh,
            'needs_manual_review': not fresh or bool(possible) or ('To Read' in shelves and bool(shelves & BLOCKED)),
            'note': 'No match means not recorded in the checked NeoDB shelves, not proven unread. Resolve editions, collections, adaptations, and prerequisite order manually.'}


def profile():
    data = load()
    books = []
    for row in data['books']:
        compact = {k: v for k, v in row.items() if k != 'description'}
        compact['comment'] = row.get('comment', '')[:2000]
        compact['comment_truncated'] = len(row.get('comment', '')) > 2000
        books.append(compact)
    return {'snapshot': status(), 'shelves': data['shelves'], 'books': books,
            'favorites': [b['id'] for b in books if b['favorite']],
            'rated_books': [b['id'] for b in books if b['rating_grade'] is not None],
            'interpretation': 'Only explicit NeoDB shelves determine current reading status. Read is experience, not liking; wishlist is interest, not ownership. Personal ratings/comments and explicit favorite tags supply taste evidence. Catalog community ratings are not used.'}


def details(ident):
    if not re.fullmatch(ID_PATTERN, ident):
        raise DataError('Invalid NeoDB book UUID')
    data = item_data(Client().get('/api/book/' + ident))
    if data['id'] != ident:
        raise DataError('Book identity changed; inspect the merged edition')
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    sync = commands.add_parser('sync', help='Refresh all own NeoDB book shelves; preserve previous snapshot on failure')
    sync.add_argument('--source', choices=['neodb', 'all'], default='neodb')
    commands.add_parser('status')
    commands.add_parser('profile', help='Complete compact NeoDB history with personal ratings/reviews/tags')
    candidate = commands.add_parser('candidates', help='Unblocked NeoDB wishlist genre pool; not an ownership inventory')
    candidate.add_argument('--genre', required=True)
    candidate.add_argument('--limit', type=int, default=40)
    candidate.add_argument('--include-blocked', action='store_true')
    checker = commands.add_parser('check', help='Check a proposed work against all cached NeoDB book shelves')
    checker.add_argument('--title', required=True)
    checker.add_argument('--author', required=True)
    detail = commands.add_parser('details', help='Read catalog metadata for one exact NeoDB book')
    detail.add_argument('--uuid', required=True)
    args = parser.parse_args()
    try:
        if args.command == 'sync':
            try:
                save(neodb_snapshot())
                result = {'neodb': dict(status(), refreshed=True)}
            except DataError as exc:
                print(json.dumps({'neodb': {'error': str(exc), 'previous_snapshot': status()}}))
                return 1
        elif args.command == 'status':
            result = {'neodb': status()}
        elif args.command == 'profile':
            result = profile()
        elif args.command == 'candidates':
            if args.limit < 1:
                raise DataError('Limit must be positive')
            result = candidates(args.genre, args.limit, args.include_blocked)
        elif args.command == 'details':
            result = details(args.uuid)
        else:
            result = check(args.title, args.author)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except DataError as exc:
        print(json.dumps({'error': str(exc)}), file=sys.stderr)
        return 1
    except Exception as exc:
        print(json.dumps({'error': 'Unexpected data/runtime error', 'type': type(exc).__name__}), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())

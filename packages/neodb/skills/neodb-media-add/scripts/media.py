#!/usr/bin/env python3
"""TMDB discovery and one-at-a-time NeoDB film, series and season imports."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# Share the book skill's credential parser, NeoDB transport and verified shelf planner.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'neodb-book-add' / 'scripts'))
import books as db

Error = db.BookError
PATHS = {'Movie': 'movie', 'TVShow': 'tv', 'TVSeason': 'tv/season'}
TMDB = 'https://www.themoviedb.org/'


def tmdb_auth():
    try:
        return 'TMDB_READ_ACCESS_TOKEN', db.credential('TMDB_READ_ACCESS_TOKEN')
    except Error as exc:
        if not str(exc).startswith('Missing or invalid'):
            raise
    try:
        return 'TMDB_API_KEY', db.credential('TMDB_API_KEY')
    except Error:
        raise Error('Set TMDB_READ_ACCESS_TOKEN (preferred) or TMDB_API_KEY locally.') from None


def tmdb(path, **params):
    name, secret = tmdb_auth()
    headers = {'Accept': 'application/json'}
    if name == 'TMDB_READ_ACCESS_TOKEN' or secret.count('.') == 2:
        headers['Authorization'] = 'Bearer ' + secret
    else:
        params['api_key'] = secret  # Legacy v3 API key. Never log URLs or HTTP bodies.
    query = urllib.parse.urlencode({'language': 'en-US', **params})
    req = urllib.request.Request('https://api.themoviedb.org/3/' + path + '?' + query, headers=headers)
    try:
        with urllib.request.build_opener(db.NoRedirect()).open(req, timeout=20) as response:
            raw = response.read(db.MAX_BODY + 1)
        if len(raw) > db.MAX_BODY:
            raise Error('Oversized TMDB response.')
        data = json.loads(raw)
    except urllib.error.HTTPError as exc:
        raise Error(f'TMDB HTTP {exc.code}; stop. Check local credentials for 401/403, wait for 429.') from None
    except (OSError, ValueError):
        raise Error('TMDB connection or response error.') from None
    if not isinstance(data, dict) or data.get('success') is False:
        raise Error('Unexpected TMDB response.')
    return data


def summary(row, kind):
    movie = kind == 'movie'
    title = row.get('title' if movie else 'name')
    if not title or type(row.get('id')) is not int or row['id'] <= 0:
        raise Error('Missing title or invalid TMDB ID.')
    return {'kind': kind, 'tmdb_id': row['id'], 'title': title,
            'original': row.get('original_title' if movie else 'original_name'),
            'premiere': row.get('release_date' if movie else 'first_air_date'),
            'url': f"{TMDB}{kind}/{row['id']}"}


def lookup(args):
    options = {'query': args.title, 'page': args.page, 'include_adult': 'false'}
    if args.year:
        options['primary_release_year' if args.kind == 'movie' else 'first_air_date_year'] = args.year
    data = tmdb('search/' + args.kind, **options)
    return {'pages': data['total_pages'], 'candidates': [
        {**summary(row, args.kind), 'overview': (row.get('overview') or '')[:280]}
        for row in data['results']]}


def details(kind, ident, season):
    if ident < 1 or (season is not None and (kind != 'tv' or season < 0)):
        raise Error('Use a positive TMDB ID and a nonnegative season number for TV only.')
    path = f'{kind}/{ident}'
    row = tmdb(path)
    work = summary(row, kind)
    if work['tmdb_id'] != ident:
        raise Error('Unexpected TMDB identity.')
    work['genres'] = [g['name'] for g in row['genres']]
    work['type'] = 'Movie' if kind == 'movie' else 'TVShow'
    if season is not None:
        # The canonical season path uses the series ID, never a standalone season ID.
        part = tmdb(f'{path}/season/{season}')
        if part['season_number'] != season or not any(
                s['id'] == part['id'] and s['season_number'] == season for s in row['seasons']):
            raise Error('Season does not match the selected TMDB series.')
        work.update(type='TVSeason', season=season, season_title=part['name'],
                    season_premiere=part.get('air_date'), episodes=len(part['episodes']),
                    episode_titles=[ep.get('name') for ep in part['episodes']],
                    expected_episodes=next(s.get('episode_count') for s in row['seasons'] if s['id'] == part['id']),
                    url=work['url'] + f'/season/{season}')
    return work


def source_urls(item):
    urls = set()
    for resource in item.get('external_resources') or []:
        match = re.fullmatch(r'https?://(?:www\.)?themoviedb\.org/((?:movie|tv)/\d+)(?:-[^/?#]+)?(/season/\d+)?/?', resource['url'])
        if match:
            urls.add(TMDB + match[1] + (match[2] or ''))
    return urls


def inventory(client):
    """Only expose identifiers and names needed for local duplicate screening."""
    return [{'type': item['type'], 'title': item.get('display_title') or item['title'],
             'sources': sorted(source_urls(item))}
            for kind in ('movie', 'tv') for mark in db.list_shelf_marks(client, kind)
            for item in [mark['item']]]


def owned(client, work):
    found = []
    titles = {db.normalized(t) for t in (work['title'], work['original']) if t}
    for mark in db.list_shelf_marks(client, work['kind']):
        item = mark['item']
        if item['type'] != work['type']:
            continue
        urls = source_urls(item)
        if work['url'] in urls:
            found.append(item['uuid'])
        elif not urls and any(db.normalized(item.get(k) or '') in titles for k in ('title', 'display_title')):
            raise Error('Possible existing entry without a TMDB identifier. Review it before importing.')
    if len(found) > 1:
        raise Error('Multiple shelf entries have this TMDB identity. Review them before proceeding.')
    return found[0] if found else None


def catalog_item(client, work, ident):
    if not re.fullmatch(db.ID_PATTERN, ident):
        raise Error('Invalid NeoDB identifier.')
    path = PATHS[work['type']]
    status, item, _ = client.request('neodb', f'/api/{path}/{ident}')
    if (status != 200 or item['uuid'] != ident or item['type'] != work['type']
            or item['category'] != work['kind'] or work['url'] not in source_urls(item)
            or ('season' in work and item.get('season_number') != work['season'])):
        raise Error('Could not verify NeoDB type, TMDB source or season. No shelf write.')
    return item


def catalog_match(client, work):
    """Read the local index only. A title suggests candidates but never proves identity."""
    title = work['title']
    item = search_source(client, work, title)
    if item:
        return item
    # Some long subtitles are indexed poorly. Shorten only the search query,
    # never the TMDB URL or the identity checks on the returned item.
    prefix = re.split(r':|\s+[-–—]\s+', title, maxsplit=1)[0].strip()
    if prefix != title and len(prefix) >= 3:
        return search_source(client, work, prefix)
    return None


def search_source(client, work, query):
    params = {'query': query, 'category': work['kind']}
    status, result, _ = client.request('neodb', '/api/catalog/search', params=params)
    if status != 200 or not isinstance(result.get('data'), list):
        raise Error('Could not check NeoDB catalog progress. No shelf write.')
    matches = {row['uuid'] for row in result['data']
               if row.get('type') == work['type'] and row.get('category') == work['kind']
               and work['url'] in source_urls(row)}
    if len(matches) > 1:
        raise Error('Multiple catalog entries match this TMDB source. No shelf write.')
    return catalog_item(client, work, matches.pop()) if matches else None


def wait_for_catalog(client, work):
    # Repeating /fetch while the worker holds the URL lock can return 429.
    # Leave time in the shared client deadline for the mark and verification.
    deadline = min(client.deadline - 15, time.monotonic() + 90)
    for delay in (15, 15, 20, 25):
        if time.monotonic() + delay >= deadline:
            break
        time.sleep(delay)
        if time.monotonic() >= deadline:
            break
        item = catalog_match(client, work)
        if item:
            return item
    raise Error('Catalog import accepted but not yet verified in the index. Re-preview later; no shelf write.')


def resolve(client, work):
    # This GET can create shared catalog data. Submit once per approved apply.
    status, data, headers = client.request('neodb', '/api/catalog/fetch', params={'url': work['url']})
    if status == 202:
        return wait_for_catalog(client, work)
    if status != 302:
        raise Error(f'NeoDB TMDB import returned HTTP {status}; no shelf write.')
    url = data.get('url') or headers.get('Location', '')
    path = PATHS[work['type']]
    target = re.fullmatch(r'(?:' + re.escape(db.NEODB) + r')?/(?:api/)?' + path + r'/(' + db.ID_PATTERN + r')/?', url)
    if not target:
        raise Error('Unexpected NeoDB catalog redirect; no shelf write.')
    return catalog_item(client, work, target[1])


def add(client, args):
    if args.apply and not args.expect:
        raise Error('Preview first, then pass its --expect fingerprint with --apply.')
    args.read = args.watched  # Adapt shared shelf transitions to watching terminology.
    intent = db.reading_intent(args)
    work = details(args.kind, args.tmdb_id, args.season)
    tags = [] if args.no_genre_tags else [g.casefold() for g in work['genres']]
    ident = owned(client, work)
    if ident and args.skip_existing:
        return {'work': work, 'uuid': ident, 'outcome': 'skipped_existing', 'written': False}
    item, existing, logs = None, None, []
    if ident:
        item = catalog_item(client, work, ident)
        actual, existing = db.get_mark(client, item)
        if actual != ident or not existing:
            raise Error('Existing entry moved or disappeared. Re-preview.')
        if intent['timezone']:
            logs = db.get_history(client, ident)
    payload = db.mark_payload(existing, tags=tags + args.tag, shelf=intent['shelf'],
                              rating=args.rating, comment=args.comment)
    final, steps = db.reading_plan(existing, payload, intent, logs)
    fields = ('created_time', 'shelf_type', 'visibility', 'rating_grade', 'comment_text', 'tags')
    previous = {k: existing.get(k) for k in fields} if existing else None
    plan = {'work': work, 'uuid': ident, 'existing': previous, 'proposed_entry': final,
            'resolve_shared_catalog_on_apply': not ident,
            'proposed_steps': steps, 'watch_dates': intent}
    snapshot = json.dumps([plan, db.history_snapshot(logs)], sort_keys=True).encode()
    plan['expect'] = hashlib.sha256(snapshot).hexdigest()
    plan['written'] = False
    if not args.apply:
        return plan
    if args.expect != plan['expect']:
        raise Error('Preview changed. Inspect a fresh preview before applying.')
    if not item:
        item = resolve(client, work)
        plan['uuid'] = item['uuid']
    plan['neodb_url'] = db.NEODB + '/' + PATHS[work['type']] + '/' + item['uuid']
    return db.apply_steps(client, item, existing, intent, logs, plan)


def parser():
    root = argparse.ArgumentParser(description=__doc__)
    commands = root.add_subparsers(dest='action', required=True)
    commands.add_parser('status', help='Check local TMDB credential presence and NeoDB authentication')
    commands.add_parser('inventory', help='List personal film and TV titles and TMDB sources read-only')
    season = commands.add_parser('season', help='Read TMDB episode titles for a season')
    season.add_argument('--tmdb-id', type=int, required=True)
    season.add_argument('--season', type=int, required=True)
    search = commands.add_parser('lookup')
    search.add_argument('title')
    search.add_argument('--year', type=int)
    search.add_argument('--page', type=int, default=1)
    save = commands.add_parser('add')
    for sub in (search, save):
        sub.add_argument('--kind', choices=('movie', 'tv'), required=True)
    save.add_argument('--tmdb-id', type=int, required=True)
    save.add_argument('--season', type=int)
    save.add_argument('--shelf', choices=db.SHELVES)
    save.add_argument('--watched', action='store_true')
    for option in ('start-date', 'finish-date', 'dropped-date', 'timezone', 'comment', 'expect'):
        save.add_argument('--' + option)
    save.add_argument('--rating', type=int, choices=range(1, 11))
    save.add_argument('--tag', action='append', default=[])
    save.add_argument('--no-genre-tags', action='store_true')
    save.add_argument('--skip-existing', action='store_true', help='Never modify an existing mark')
    save.add_argument('--apply', action='store_true')
    return root


def main():
    args = parser().parse_args()
    try:
        if args.action == 'lookup':
            result = lookup(args)
        elif args.action == 'season':
            result = details('tv', args.tmdb_id, args.season)
        elif args.action == 'inventory':
            result = {'items': inventory(db.Client())}
        elif args.action == 'status':
            name, _ = tmdb_auth()
            status, _, _ = db.Client().request('neodb', '/api/me')
            result = {'tmdb_credential_present': name, 'neodb_authenticated': status == 200}
        else:
            result = add(db.Client(), args)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result.get('verified') is False else 0
    except Error as exc:
        print(str(exc).replace('Reading', 'Watching').replace('reading', 'watching').replace('Book merged', 'Item merged'), file=sys.stderr)
    except (TypeError, KeyError, AttributeError, ValueError):
        print('Invalid service response. Inspect prior changes before retrying.', file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main())

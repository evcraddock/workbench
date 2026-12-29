#!/usr/bin/env python3
"""Resumable, sequential BookWyrm Read -> NeoDB import using books.py."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import time

import books

FOLDER = Path.home() / '.cache/neodb-book-add/bookwyrm-read'
STATE = FOLDER / 'import.json'
SOURCE = FOLDER / 'shelf.json'


def save(state):
    temporary = STATE.with_suffix('.tmp')
    with temporary.open('w', encoding='utf-8') as f:
        os.chmod(temporary, 0o600)
        json.dump(state, f, ensure_ascii=False, indent=2)
    temporary.replace(STATE)


def parse_date(text):
    if not text:
        return None
    text = re.sub(r'\bSept\.', 'Sep', text).replace('.', '')
    for pattern in ('%b %d, %Y', '%B %d, %Y', '%Y-%m-%d'):
        try:
            return datetime.strptime(text, pattern).date().isoformat()
        except ValueError:
            pass
    raise books.BookError('Ambiguous BookWyrm date: ' + text + '; requires review.')


def initialize():
    if STATE.exists():
        return json.loads(STATE.read_text())
    source = json.loads(SOURCE.read_text())
    rows = [r for page in sorted(source['pages'], key=int) for r in source['pages'][page]]
    if not source.get('complete') or len(rows) != source['total'] or len({r['id'] for r in rows}) != len(rows):
        raise books.BookError('A complete, count-verified shelf export is required.')
    jobs = []
    for row in rows:
        job = {'source': row, 'status': 'pending'}
        try:
            job['shelved_date'] = parse_date(row['shelved_text']) if 'shelved_text' in row else None
            job['start_date'] = parse_date(row['start_text'])
            job['finish_date'] = parse_date(row['finish_text'])
            options = options_for(job)
            books.reading_intent(options)
        except books.BookError as error:
            job.update(status='needs_review', error=str(error))
        jobs.append(job)
    state = {'source': source['source'], 'exported_at': source['exported_at'],
             'total': source['total'], 'jobs': jobs, 'halted': None}
    save(state)
    return state


def sync_source_dates(state, source):
    rows = [r for page in source['pages'].values() for r in page]
    by_id = {r['id']: r for r in rows}
    if (not source.get('complete') or source.get('source') != state['source'] or
            len(rows) != state['total'] or len(by_id) != len(rows) or
            set(by_id) != {j['source']['id'] for j in state['jobs']}):
        raise books.BookError('Date backfill requires the same complete, identity-verified source shelf.')
    updates = []
    for job in state['jobs']:
        row = by_id[job['source']['id']]
        if 'shelved_text' not in row:
            raise books.BookError('Source Read-shelf date was not exported; refresh every shelf page first.')
        dates = {key: parse_date(row[text]) for key, text in
                 (('start_date', 'start_text'), ('finish_date', 'finish_text'), ('shelved_date', 'shelved_text'))}
        updates.append((job, row, dates))
    affected = []
    for job, row, dates in updates:
        job.update(dates)
        for key in ('start_text', 'finish_text', 'shelved_text'):
            job['source'][key] = row[key]
        if job['status'] == 'done' and not dates['finish_date'] and dates['shelved_date']:
            recorded = job.get('result', {}).get('status_date_source', {}) or {}
            job['source_date_backfill_requires_verification'] = recorded.get('date') != dates['shelved_date']
            if job['source_date_backfill_requires_verification']:
                affected.append({'id': row['id'], 'title': row['title'], 'read_shelf_date': dates['shelved_date']})
    if state.get('last_audit'):
        state['previous_audit'] = state.pop('last_audit')
    return affected


def options_for(job, apply=False):
    if job.get('source') and not job.get('finish_date') and 'shelved_text' not in job['source']:
        raise books.BookError('Read-shelf date not exported; refresh and sync source dates before importing.')
    return argparse.Namespace(volume_id=job.get('volume_id'), tag=[], no_category_tags=False,
                              shelf=None, visibility=None, rating=None, comment=None,
                              max_wait=45, apply=apply, read=True, protect_history=True, reuse_marked_work=True,
                              start_date=job.get('start_date'), finish_date=job.get('finish_date'),
                              timezone='America/Chicago', read_shelf_date=job.get('shelved_date') if not job.get('finish_date') else None,
                              allow_complete_date_correction_from=job.get('date_correction_approved_from'))


class PacedClient(books.Client):
    def __init__(self, deadline, job=None, cached_only=False):
        super().__init__()
        self.deadline = deadline
        self.last_request = 0
        self.job = job
        self.cached_only = cached_only

    def request(self, service, path, **kwargs):
        detail = service == 'google' and path.startswith('/volumes/')
        cached = self.job.get('google_detail') if detail and self.job is not None else None
        if cached and cached['path'] == path and (self.cached_only or time.time() - cached['saved_at'] < 21600):
            return 200, cached['data'], {}
        if service == 'google' and self.cached_only:
            raise books.BookError('Verified cached metadata missing; Google network requests are disabled for this batch.')
        wait = (2.0 if service == 'google' else 0.5) - (time.monotonic() - self.last_request)
        if wait > 0:
            time.sleep(wait)
        self.last_request = time.monotonic()
        status, data, headers = super().request(service, path, **kwargs)
        if detail and status == 200 and self.job is not None:
            self.job['google_detail'] = {'path': path, 'saved_at': time.time(),
                                        'data': {k: data[k] for k in ('id', 'volumeInfo', 'searchInfo') if k in data}}
        return status, data, headers


def author_match(source, candidate):
    left = books.normalized(re.sub(r'\s+\(duplicate\)$', '', source, flags=re.I)).split()
    right = books.normalized(candidate).split()
    if not left or not right:
        return False
    return books.normalized(source) == books.normalized(candidate) or (
        left[-1] == right[-1] and (left[0] == right[0] or (
            min(len(left[0]), len(right[0])) == 1 and left[0][0] == right[0][0])))


def title_match(source, candidate):
    def main(value):
        return books.normalized(re.split(r'[:(]', value, maxsplit=1)[0])
    return main(source) == main(candidate)


def select_candidate(source, candidates):
    variant = re.compile(r'\b(?:sampler|preview|excerpt|free sample|study guide|workbook|trivia|book summary|summary of|analysis of|abridged)\b', re.I)
    source_variant = bool(variant.search(source['title'] + ' ' + (source.get('subtitle') or '')))
    candidates = [b for b in candidates if source_variant or not variant.search(b['title'] + ' ' + (b.get('subtitle') or ''))]
    expected = {books.isbn13(i) for i in source['isbns']} - {None}
    matching_isbn = [b for b in candidates if expected & {books.isbn13(i) for i in b['isbns']}]
    matching = matching_isbn or [b for b in candidates if title_match(source['title'], b['title']) and
                                any(author_match(a, c) for a in source['authors'] for c in b['authors'])]
    # Exact ISBN is stronger than variant edition titles/author name spellings.
    if matching_isbn:
        reason = 'exact ISBN'
    else:
        identities = {(books.normalized(re.split(r'[:(]', b['title'], maxsplit=1)[0]),
                       tuple((words[0], words[-1]) for a in b['authors'] if (words := books.normalized(a).split()))) for b in matching}
        if len(identities) > 1:
            return None, 'ambiguous title/author matches'
        reason = 'matching title and author'
    if not matching:
        return None, 'no verified Google Books match'
    matching.sort(key=lambda b: (bool(b['authors']), bool(b['description']), bool(b['cover_url']), bool(b['categories']), len(b['isbns'])), reverse=True)
    return matching[0], reason


def match_book(client, source):
    candidates = []
    primary_author = re.sub(r'\s+\(duplicate\)$', '', source['authors'][0], flags=re.I) if source['authors'] else None
    # ISBN first, then a plain title/surname query; strict operators are fallbacks.
    for query in [
        lambda: books.lookup(client, None, isbn=source['isbns'][0], limit=5)['books'] if source['isbns'] else [],
        lambda: books.search_volumes(client, source['title'] + ' ' + (primary_author.split()[-1] if primary_author else ''), limit=20)['books'],
        lambda: books.lookup(client, source['title'], author=primary_author, limit=5)['books'],
        lambda: books.lookup(client, source['title'], author=primary_author.split()[-1] if primary_author else None, limit=10)['books'],
        lambda: books.lookup(client, source['title'], limit=10)['books'],
    ]:
        candidates.extend(query())
        chosen, reason = select_candidate(source, candidates)
        if chosen:
            return chosen, reason, candidates
    return None, reason, candidates


def summary(state):
    counts = dict(Counter(job['status'] for job in state['jobs']))
    return {'total': state['total'], 'counts': counts, 'halted': state['halted'], 'checkpoint': str(STATE),
            'remaining': sum(job['status'] != 'done' for job in state['jobs']),
            'date_backfill_pending': sum(bool(j.get('source_date_backfill_requires_verification')) for j in state['jobs'])}


def run(state, mode, limit, seconds, source_id=None):
    google_pause = state['halted'] and state['halted']['error'].startswith('google ')
    if state['halted'] and not (mode == 'apply-cached' and google_pause):
        return summary(state)
    if mode == 'apply-cached':
        # Check every eligible cached identity before the first external write.
        for job in state['jobs']:
            if job['status'] == 'planned':
                detail = job.get('google_detail', {})
                if detail.get('path') != '/volumes/' + job['volume_id'] or detail.get('data', {}).get('id') != job['volume_id']:
                    raise books.BookError('Batch cache incomplete; no import attempted.')
                books.google_book(detail['data'])
    deadline = time.monotonic() + seconds
    wanted = 'pending' if mode == 'prepare' else 'planned'
    processed = 0
    for job in state['jobs']:
        if job['status'] != wanted or (source_id is not None and job['source']['id'] != source_id):
            continue
        if processed >= limit or time.monotonic() > deadline - 20:
            break
        client = PacedClient(deadline, job, cached_only=mode == 'apply-cached')
        source = job['source']
        try:
            if mode == 'prepare':
                chosen, reason, candidates = match_book(client, source)
                job['candidates'] = [{k: b[k] for k in ('volume_id', 'title', 'authors', 'isbns')} for b in candidates]
                if not chosen:
                    job.update(status='needs_match', error=reason)
                    save(state)
                    processed += 1
                    continue
                job['volume_id'] = chosen['volume_id']
                job['match_reason'] = reason
                job['preview'] = books.add_book(client, options_for(job))
                job['status'] = 'planned'
            else:
                # Refresh the preview immediately before applying. Safety guards also
                # run after source URL resolution in add_book, even if search missed it.
                job['preview'] = books.add_book(client, options_for(job))
                if time.monotonic() > deadline - 60:
                    save(state)
                    break  # Defer before any write if too little time remains.
                job['status'] = 'applying'
                save(state)  # Interrupted/unknown outcomes must never auto-replay.
                result = books.add_book(client, options_for(job, apply=True))
                job['result'] = {k: result.get(k) for k in ('outcome', 'written', 'verified', 'steps_completed', 'neodb_url', 'reading_dates', 'status_date_source', 'warnings')}
                if result.get('verified') or result.get('outcome') == 'already_matches':
                    job['status'] = 'done'
                else:
                    job.update(status='needs_review', error='Write not fully verified; inspect before retrying.')
            save(state)
            print(json.dumps({'id': source['id'], 'title': source['title'], 'status': job['status'], 'start_date': job.get('start_date'), 'finish_date': job.get('finish_date')}, ensure_ascii=False), flush=True)
        except books.BookError as error:
            message = str(error)
            if 'deadline' in message and job['status'] != 'applying':
                job['status'] = wanted
                save(state)
                break  # Only read-only work ran; resume on the next bounded worker.
            job.update(status='needs_review', error=message)
            if 'HTTP 429' in message or 'HTTP 401' in message or 'HTTP 403' in message or 'network/TLS' in message or 'deadline' in message:
                state['halted'] = {'error': message, 'at': datetime.now(timezone.utc).isoformat()}
            save(state)
            print(json.dumps({'id': source['id'], 'title': source['title'], 'status': job['status'], 'error': message}, ensure_ascii=False), flush=True)
            if state['halted']:
                break
        processed += 1
    result = summary(state)
    result['processed_this_run'] = processed
    return result


def retry_one_cached(state, source_id, apply=False, allow_date_correction_from=None):
    """Explicit single-book retry, always re-previewed; never makes Google requests."""
    matches = [j for j in state['jobs'] if j['source']['id'] == source_id]
    if len(matches) != 1 or not matches[0].get('volume_id'):
        raise books.BookError('Retry requires one known source ID with verified cached metadata.')
    job = matches[0]
    if allow_date_correction_from:
        books.timestamp(allow_date_correction_from)
        job['date_correction_approved_from'] = allow_date_correction_from
    client = PacedClient(time.monotonic()+100, job, cached_only=True)
    job['preview'] = books.add_book(client, options_for(job))
    if not apply:
        return job['preview']
    if allow_date_correction_from and job['preview'].get('neodb_url'):
        ident = job['preview']['neodb_url'].rsplit('/', 1)[-1]
        item = books.get_item(client, ident)
        actual_id, entry = books.get_mark(client, item)
        if actual_id != ident or not entry or books.timestamp(entry['created_time']) != books.timestamp(allow_date_correction_from):
            raise books.BookError('Approved correction timestamp changed; no write attempted.')
        backup_dir = FOLDER / 'date-repair'
        backup_dir.mkdir(exist_ok=True, mode=0o700)
        backup = backup_dir / (ident + '-' + str(time.time_ns()) + '.json')
        with backup.open('x') as f:
            os.chmod(backup, 0o600)
            json.dump({'source_id': source_id, 'entry': entry, 'history': books.get_history(client, ident)}, f, indent=2)
        job['date_correction_backup'] = str(backup)
    job['status'] = 'applying'
    save(state)
    try:
        result = books.add_book(client, options_for(job, apply=True))
    except books.BookError as error:
        job.update(status='needs_review', error=str(error))
        state['halted'] = {'error': str(error), 'at': datetime.now(timezone.utc).isoformat()}
        save(state)
        raise
    job['result'] = {k: result.get(k) for k in ('outcome', 'written', 'verified', 'steps_completed', 'neodb_url', 'reading_dates', 'status_date_source', 'warnings')}
    job['status'] = 'done' if result.get('verified') or result.get('outcome') == 'already_matches' else 'needs_review'
    if job['status'] == 'done':
        job.pop('error', None)
        job.pop('source_date_backfill_requires_verification', None)
        if state.get('halted') and state['halted']['error'].startswith('neodb '):
            state['last_halt'] = state['halted']
            state['halted'] = {'error': 'google lookups remain paused after the previous HTTP 429; cached imports only.',
                               'at': datetime.now(timezone.utc).isoformat()}
    save(state)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('prepare', 'prepare-one', 'next', 'apply', 'apply-cached', 'retry-cached', 'inspect', 'audit-completed', 'reconcile-existing', 'ready', 'status', 'review', 'select', 'retry-matches', 'sync-source-dates'))
    parser.add_argument('--limit', type=int, default=30)
    parser.add_argument('--seconds', type=int, choices=range(25, 101), default=85)
    parser.add_argument('--id')
    parser.add_argument('--apply', action='store_true', help='Authorize a single retry-cached write')
    parser.add_argument('--allow-date-correction-from', help='Explicitly approved current Read timestamp; single-book retry only')
    parser.add_argument('--volume-id')
    parser.add_argument('--item-uuid', help='Explicit NeoDB entry to inspect; read-only')
    args = parser.parse_args()
    FOLDER.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (FOLDER / 'import.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('Another import worker is active.')
        state = initialize()
        if args.command == 'sync-source-dates':
            source = json.loads(SOURCE.read_text())
            backup = STATE.with_suffix('.before-shelved-backfill.json')
            if not backup.exists():
                with backup.open('x') as f:
                    os.chmod(backup, 0o600)
                    json.dump(state, f, indent=2)
            affected = sync_source_dates(state, source)
            save(state)
            result = dict(summary(state), affected_completed_entries=affected)
        elif args.command in {'prepare', 'apply', 'apply-cached'}:
            result = run(state, args.command, args.limit, args.seconds, args.id)
        elif args.command == 'next':
            pending = [j for j in state['jobs'] if j['status'] != 'done']
            result = [{'source': j['source'], 'status': j['status'], 'start_date': j.get('start_date'), 'finish_date': j.get('finish_date'), 'error': j.get('error')} for j in pending[:args.limit]]
        elif args.command == 'prepare-one':
            matches = [j for j in state['jobs'] if j['source']['id'] == args.id]
            if len(matches) != 1:
                parser.error('prepare-one requires one known --id')
            job = matches[0]
            eligible = job['status'] in {'pending', 'needs_match'} or (job['status'] == 'needs_review' and job.get('error', '').startswith('google '))
            if not eligible:
                raise books.BookError('This entry needs inspection rather than a new match; not resetting its checkpoint.')
            if state['halted'] and not state['halted']['error'].startswith('google '):
                raise books.BookError('NeoDB/error pause remains active; inspect before resuming.')
            state['last_halt'] = state.get('halted')
            state['halted'] = None
            job['status'] = 'pending'
            job.pop('error', None)
            save(state)
            result = run(state, 'prepare', 1, args.seconds, args.id)
            result['selected_job'] = {k: job.get(k) for k in ('source', 'status', 'error', 'volume_id', 'match_reason', 'candidates', 'preview')}
        elif args.command == 'retry-cached':
            result = retry_one_cached(state, args.id, args.apply, args.allow_date_correction_from)
        elif args.command == 'audit-completed':
            client = PacedClient(time.monotonic()+100, cached_only=True)
            marks = books.list_shelf_marks(client)
            by_id = {m['item']['uuid']: m for m in marks}
            checked = []
            for job in state['jobs']:
                if job['status'] != 'done':
                    continue
                book = books.google_book(job['google_detail']['data'])
                ident = job['result']['neodb_url'].rsplit('/', 1)[-1]
                matching = [m for m in marks if books.same_work(book, m['item'])]
                item = books.get_item(client, ident)
                actual_id, actual = books.get_mark(client, item)
                dates_ok = books.verify_dates(books.get_history(client, ident), books.reading_intent(options_for(job)))
                verified = actual_id == ident and actual is not None and actual['shelf_type'] == 'complete' and actual['visibility'] == job['preview']['proposed_entry']['visibility'] and dates_ok and len(matching) == 1 and ident in by_id and all(t.casefold() in {a.casefold() for a in actual['tags']} for t in book['category_tags'])
                checked.append({'title': job['source']['title'], 'item_uuid': ident, 'shelf': actual['shelf_type'] if actual else None,
                                'dates_verified': dates_ok, 'owned_work_count': len(matching), 'verified': verified})
            result = {'checked': len(checked), 'all_verified': all(j['verified'] for j in checked), 'entries': checked}
            state['last_audit'] = result
            save(state)
        elif args.command == 'reconcile-existing':
            matches = [j for j in state['jobs'] if j['source']['id'] == args.id]
            if len(matches) != 1 or not args.item_uuid:
                parser.error('reconcile-existing requires a known --id and verified --item-uuid')
            job = matches[0]
            client = PacedClient(time.monotonic()+100, job, cached_only=True)
            preview = books.add_book(client, options_for(job))
            if preview['neodb_url'] != books.NEODB + '/book/' + args.item_uuid or preview['proposed_steps']:
                raise books.BookError('Existing entry does not already satisfy the plan; checkpoint left unchanged.')
            job['corrected_result'] = job.get('result')
            job['preview'] = preview
            job['result'] = {'outcome': 'original_preserved', 'written': False, 'verified': True,
                             'neodb_url': preview['neodb_url'], 'reading_dates': preview['reading_dates']}
            job['status'] = 'done'
            save(state)
            result = job['result']
        elif args.command == 'inspect':
            matches = [j for j in state['jobs'] if j['source']['id'] == args.id]
            if len(matches) != 1:
                parser.error('inspect requires a known --id')
            job = matches[0]
            client = PacedClient(time.monotonic()+100, job, cached_only=True)
            book = books.get_volume(client, job['volume_id'])
            url = job.get('result', {}).get('neodb_url')
            item = books.get_item(client, args.item_uuid or url.rsplit('/', 1)[-1]) if args.item_uuid or url else (books.find_marked_work(client, book) or books.find_existing(client, book))
            ident, mark = books.get_mark(client, item) if item else (None, None)
            result = {'source_title': job['source']['title'], 'book': {k: book[k] for k in ('volume_id', 'title', 'authors', 'isbns')}, 'job_status': job['status'], 'item_uuid': ident, 'entry': mark,
                      'history': books.get_history(client, ident) if ident else [], 'saved_dates': {'start': job.get('start_date'), 'finish': job.get('finish_date')}}
        elif args.command == 'ready':
            result = []
            for job in state['jobs']:
                if job['status'] == 'planned':
                    book = books.google_book(job['google_detail']['data'])
                    result.append({'source_title': job['source']['title'], 'book': {k: book[k] for k in ('volume_id', 'title', 'authors', 'publisher', 'published_date', 'language', 'isbns', 'category_tags')},
                                   'start_date': job.get('start_date'), 'finish_date': job.get('finish_date'), 'shelf': 'complete',
                                   'visibility': job['preview']['proposed_entry']['visibility'], 'cache_age_seconds': int(time.time() - job['google_detail']['saved_at'])})
        elif args.command == 'retry-matches':
            for job in state['jobs']:
                if job['status'] == 'needs_match':
                    job['status'] = 'pending'
                    job.pop('error', None)
            save(state)
            result = summary(state)
        elif args.command == 'review':
            result = [{k: job.get(k) for k in ('source', 'status', 'error', 'candidates', 'volume_id', 'result')} for job in state['jobs'] if job['status'] not in {'done', 'planned', 'pending'}]
        elif args.command == 'select':
            matches = [j for j in state['jobs'] if j['source']['id'] == args.id]
            if len(matches) != 1 or not args.volume_id:
                parser.error('select requires a known --id and verified --volume-id')
            job = matches[0]
            if job['status'] not in {'needs_match', 'planned'}:
                parser.error('select only resolves unmatched or unwritten planned books; never overrides history/partial-write guards')
            client = PacedClient(time.monotonic()+100, job)
            books.get_volume(client, args.volume_id)
            job['volume_id'] = args.volume_id
            job['match_reason'] = 'manual verified match'
            job['preview'] = books.add_book(client, options_for(job))
            job['status'] = 'planned'
            save(state)
            result = summary(state)
        else:
            result = summary(state)
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    try:
        main()
    except books.BookError as error:
        print(json.dumps({'error': str(error)}))
        raise SystemExit(1)

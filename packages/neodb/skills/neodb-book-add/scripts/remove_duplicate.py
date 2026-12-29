#!/usr/bin/env python3
"""Remove only an explicitly approved redundant personal shelf mark; never a catalog book."""
import argparse
import json
import os
from pathlib import Path
import time

import books


def authors(item):
    return {books.normalized(a) for a in item.get('author', [])} or {
        books.normalized(c['name']) for c in item.get('credits', []) if c.get('role') == 'author'}


def remove(client, keep, duplicate, apply=False):
    if keep == duplicate:
        raise books.BookError('Original and duplicate must be different UUIDs.')
    original_item = books.get_item(client, keep)
    duplicate_item = books.get_item(client, duplicate)
    if original_item['uuid'] != keep or duplicate_item['uuid'] != duplicate:
        raise books.BookError('Catalog redirects changed the approved targets; no deletion attempted.')
    if books.normalized(original_item['title']) != books.normalized(duplicate_item['title']) or not authors(original_item) & authors(duplicate_item):
        raise books.BookError('Titles/authors do not identify the same work; no deletion attempted.')
    original_id, original = books.get_mark(client, original_item)
    duplicate_id, redundant = books.get_mark(client, duplicate_item)
    if original_id != keep or duplicate_id != duplicate or not original:
        raise books.BookError('Shelf targets changed or the original is missing; no deletion attempted.')
    original_logs = books.get_history(client, keep)
    if redundant is None:
        return {'kept': keep, 'removed': duplicate, 'outcome': 'already_absent', 'verified': True}
    redundant_logs = books.get_history(client, duplicate)
    if not set(books.history_snapshot(redundant_logs)).issubset(books.history_snapshot(original_logs)):
        raise books.BookError('Duplicate has unique history; no deletion attempted.')
    if not set(redundant['tags']).issubset(original['tags']) or any(
            redundant.get(k) != original.get(k) for k in ('shelf_type', 'rating_grade', 'comment_text', 'created_time', 'visibility')):
        raise books.BookError('Duplicate has unique entry data; no deletion attempted.')
    result = {'title': original_item['title'], 'kept': keep, 'removed': duplicate, 'deleted': False,
              'original_history': original_logs}
    if not apply:
        return result
    # Persist a private snapshot before the approved destructive operation.
    folder = Path.home() / '.cache/neodb-book-add/duplicate-repair'
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    backup = folder / (duplicate + '-' + str(time.time_ns()) + '.json')
    with backup.open('x', encoding='utf-8') as f:
        os.chmod(backup, 0o600)
        json.dump({'original': original, 'duplicate': redundant, 'duplicate_history': redundant_logs}, f, ensure_ascii=False, indent=2)
    if books.get_mark(client, original_item) != (keep, original) or books.get_mark(client, duplicate_item) != (duplicate, redundant):
        raise books.BookError('Entries changed during deletion checks; no deletion attempted.')
    status, _, _ = client.request('neodb', '/api/me/shelf/item/' + duplicate, method='DELETE')
    if status != 200:
        raise books.BookError('Deletion did not return success; inspect before retrying. No redirect/retry performed.')
    result['deleted'] = True
    result['backup'] = str(backup)
    result['verified'] = books.get_mark(client, duplicate_item) == (duplicate, None) and books.get_mark(client, original_item) == (keep, original) and books.get_history(client, keep) == original_logs
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--keep', required=True)
    parser.add_argument('--duplicate', required=True)
    parser.add_argument('--apply', action='store_true', help='Requires explicit human approval for these UUIDs')
    args = parser.parse_args()
    result = remove(books.Client(), args.keep, args.duplicate, args.apply)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result.get('verified') is False else 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except books.BookError as error:
        print(json.dumps({'error': str(error)}))
        raise SystemExit(1)

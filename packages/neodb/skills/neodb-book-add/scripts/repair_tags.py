#!/usr/bin/env python3
"""Repair known imported category tags without changing shelves/reading dates."""
import argparse
from datetime import timezone
import json
import os
from pathlib import Path
import re
import time

import books


def repaired_tags(tags):
    combined = [t for t in tags if '/' in t]
    ordinary = [t for t in tags if '/' not in t]
    return books.merge_tags(ordinary, books.category_tags(combined))


def history_dates(logs):
    return sorted((row.get('shelf_type') or '', books.timestamp(row['timestamp']).astimezone(timezone.utc).isoformat()) for row in logs)


def backup(ident, mark, logs):
    folder = Path.home() / '.cache/neodb-book-add/tag-repair'
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = folder / (ident + '-' + str(time.time_ns()) + '.json')
    with target.open('x', encoding='utf-8') as f:
        os.chmod(target, 0o600)
        json.dump({'original_entry': mark, 'history_dates': history_dates(logs)}, f, ensure_ascii=False, indent=2)
    return str(target)


def repair(client, ident, apply=False):
    item = books.get_item(client, ident)
    resolved, original = books.get_mark(client, item)
    if resolved != item['uuid'] or not original:
        raise books.BookError('Entry missing or merged; inspect it before repairing tags.')
    proposed = repaired_tags(original['tags'])
    result = {'title': item['title'], 'item_uuid': resolved, 'old_tags': original['tags'], 'new_tags': proposed, 'written': False}
    if set(proposed) == set(original['tags']):
        result.update(outcome='already_matches', verified=True)
        return result
    if not apply:
        return result
    logs = books.get_history(client, resolved)
    current_id, current = books.get_mark(client, item)
    if current_id != resolved or current != original:
        raise books.BookError('Entry changed during repair preview; no write attempted.')
    payload = books.mark_payload(original, tags=[])
    payload['tags'] = proposed
    result['backup'] = backup(resolved, original, logs)
    books.save_mark(client, resolved, payload)
    result['written'] = True
    try:
        actual_id, actual = books.get_mark(client, item)
        after = books.get_history(client, resolved)
        result['verified'] = actual_id == resolved and books.unchanged(actual, payload) and history_dates(logs) == history_dates(after)
    except books.BookError:
        result['verified'] = False
    if not result['verified']:
        result['warning'] = 'Write returned success but verification failed; inspect before retrying.'
    return result


def remove_unused(client, ident, apply=False):
    if not re.fullmatch(books.ID_PATTERN, ident):
        raise books.BookError('Invalid tag UUID.')
    status, tag, _ = client.request('neodb', '/api/me/tag/' + ident)
    if status == 404:
        return {'tag_uuid': ident, 'outcome': 'already_absent'}
    if status != 200 or '/' not in tag.get('title', ''):
        raise books.BookError('Not a combined category tag; refusing deletion.')
    status, members, _ = client.request('neodb', '/api/me/tag/' + ident + '/item/', params={'page': 1, 'page_size': 100})
    if status != 200 or not isinstance(members, dict) or members.get('count') != 0 or members.get('data') != []:
        raise books.BookError('Combined tag still has members or membership could not be verified; refusing deletion.')
    result = {'tag_uuid': ident, 'title': tag['title'], 'unused': True, 'deleted': False}
    if apply:
        # This global record deletion requires explicit user approval, independent
        # of permission to correct the reversible per-book tag memberships.
        status, _, _ = client.request('neodb', '/api/me/tag/' + ident, method='DELETE')
        if status != 200:
            raise books.BookError('Tag deletion did not return success; inspect before retrying.')
        status, _, _ = client.request('neodb', '/api/me/tag/' + ident)
        result.update(deleted=True, verified=status == 404)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('repair', 'remove-unused'))
    parser.add_argument('--item-uuid', action='append', default=[])
    parser.add_argument('--tag-uuid', action='append', default=[])
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    targets = args.item_uuid if args.command == 'repair' else args.tag_uuid
    if not targets:
        parser.error('Provide explicit item UUIDs for repair or tag UUIDs for remove-unused.')
    client = books.Client()
    for ident in targets:
        result = repair(client, ident, args.apply) if args.command == 'repair' else remove_unused(client, ident, args.apply)
        print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
        if result.get('verified') is False:
            return 1
        time.sleep(0.3)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except books.BookError as error:
        print(json.dumps({'error': str(error)}))
        raise SystemExit(1)

#!/usr/bin/env python3
"""Inspect a Netflix viewing CSV locally. No network, persistence, or shelf actions."""
import argparse
import csv
from datetime import datetime
import json
from pathlib import Path
import re


def inspect_history(stream, limit):
    rows = csv.DictReader(stream, strict=True)
    if rows.fieldnames != ['Title', 'Date']:
        raise ValueError('Expected Netflix Title,Date columns.')
    groups = {}
    total = episodes = untitled = 0
    for row in rows:
        title = (row['Title'] or '').strip()
        stamp = row['Date'] or ''
        if None in row:
            raise ValueError('Bad viewing row.')
        day = datetime.strptime(stamp, '%m/%d/%Y' if len(stamp.split('/')[-1]) == 4 else '%m/%d/%y').date().isoformat()
        total += 1
        if not title:
            untitled += 1
            continue
        match = re.fullmatch(r'(.+): Season (\d+): (.+)', title)
        if match:
            key = (match[1], int(match[2]))
            episodes += 1
        else:
            # Colons can occur in ordinary film titles and in unnumbered episode names.
            key = (title, None)
        group = groups.setdefault(key, {'title': key[0], 'season_hint': key[1], 'rows': 0,
                                       'first_seen': day, 'last_seen': day})
        group['rows'] += 1
        group['first_seen'] = min(group['first_seen'], day)
        group['last_seen'] = max(group['last_seen'], day)
    recent = sorted(groups.values(), key=lambda g: g['last_seen'], reverse=True)
    return {'rows': total, 'numbered_episode_rows': episodes, 'unclassified_rows': total - episodes - untitled,
            'skipped_blank_titles': untitled,
            'candidate_groups': len(groups), 'recent': recent[:limit]}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('csv', type=Path)
    parser.add_argument('--limit', type=int, default=0, help='Show this many recent groups; default is counts only')
    args = parser.parse_args()
    try:
        with args.csv.expanduser().open(encoding='utf-8-sig', newline='') as stream:
            print(json.dumps(inspect_history(stream, max(0, args.limit)), indent=2, ensure_ascii=False))
    except (OSError, csv.Error, ValueError):
        parser.error('Cannot parse file. Expected Netflix Title,Date CSV with US dates.')

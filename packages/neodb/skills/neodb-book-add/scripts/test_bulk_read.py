"""Offline bulk matching/date parsing and existing-history protection tests."""
import copy
import time
import unittest
from unittest.mock import patch

import bulk_read as bulk
from test_books import books, FakeClient, MARK, VOLUME, args


class BulkTests(unittest.TestCase):
    def test_date_parsing(self):
        self.assertIsNone(bulk.parse_date(''))
        self.assertEqual(bulk.parse_date('Sept. 17, 2026'), '2026-09-17')
        self.assertEqual(bulk.parse_date('July 27, 2026'), '2026-07-27')
        self.assertEqual(bulk.parse_date('2020-01-02'), '2020-01-02')
        for text in ['Yesterday', 'Today', 'Sept. 23', 'unknown']:
            with self.assertRaises(bulk.books.BookError):
                bulk.parse_date(text)

    def test_all_bulk_options_are_read_private_by_default(self):
        options = bulk.options_for({'start_date': None, 'finish_date': None})
        self.assertTrue(options.read)
        self.assertTrue(options.protect_history)
        self.assertIsNone(options.visibility)
        self.assertEqual(books.reading_intent(options)['shelf'], 'complete')

    def test_exact_isbn_preferred(self):
        source = {'title': 'Original Title', 'authors': ['An Author'], 'isbns': ['9780441478125']}
        candidate = books.google_book(VOLUME)
        selected, reason = bulk.select_candidate(source, [candidate])
        self.assertEqual(selected['volume_id'], 'test_volume')
        self.assertEqual(reason, 'exact ISBN')

    def test_title_author_fallback(self):
        candidate = books.google_book(VOLUME)
        source = {'title': 'A Test Book: extra subtitle', 'authors': ['Test Author'], 'isbns': []}
        selected, _ = bulk.select_candidate(source, [candidate])
        self.assertEqual(selected['volume_id'], 'test_volume')
        source['authors'] = ['Someone Else']
        self.assertIsNone(bulk.select_candidate(source, [candidate])[0])

    def test_similar_author_name_not_accepted(self):
        self.assertFalse(bulk.author_match('John Smith', 'James Smith'))
        self.assertTrue(bulk.author_match('J. Smith', 'John Smith'))
        self.assertTrue(bulk.author_match('Iain M. Banks', 'Iain Banks'))

    def test_ambiguous_work_matches_require_review(self):
        first = books.google_book(VOLUME)
        second = dict(first, volume_id='other', authors=['T. Author'])
        source = {'title': 'A Test Book', 'authors': ['Test Author'], 'isbns': []}
        self.assertIsNone(bulk.select_candidate(source, [first, second])[0])

    def test_read_dates_guard_blocks_retiming(self):
        client = FakeClient(mark=MARK)
        with self.assertRaises(books.HistoryConflict):
            books.add_book(client, args(protect_history=True, read=True, finish_date='2020-02-01', apply=True))
        self.assertFalse(any(k.get('method') == 'POST' for _, _, k in client.calls))

    def test_read_dates_guard_allows_same_day(self):
        existing = dict(MARK, created_time='2020-02-01T16:00:00Z')
        result = books.add_book(FakeClient(mark=existing), args(protect_history=True, read=True, finish_date='2020-02-01', apply=True))
        self.assertTrue(result['verified'])

    def test_reading_guard_blocks_progress_loss(self):
        client = FakeClient(mark=dict(MARK, shelf_type='progress'))
        with self.assertRaises(books.HistoryConflict):
            books.add_book(client, args(protect_history=True, read=True, apply=True))
        self.assertFalse(any(k.get('method') == 'POST' for _, _, k in client.calls))

    def test_detail_cache_never_stores_headers(self):
        job = {}
        client = bulk.PacedClient(time.monotonic()+20, job)
        with patch.object(bulk.books.Client, 'request', return_value=(200, dict(VOLUME, unrelated='omit'), {'Authorization': 'fake-secret'})) as request:
            result = client.request('google', '/volumes/test_volume')
            cached = client.request('google', '/volumes/test_volume')
        self.assertEqual(request.call_count, 1)
        self.assertEqual(cached[1], VOLUME)
        self.assertNotIn('fake-secret', str(job))
        self.assertNotIn('unrelated', job['google_detail']['data'])


if __name__ == '__main__':
    unittest.main()

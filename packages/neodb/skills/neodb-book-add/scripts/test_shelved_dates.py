"""Read-shelf dates are status provenance, never invented finish dates."""
import copy
import unittest

import bulk_read as bulk
from test_books import books, FakeClient, MARK, args


class ShelvedDateTests(unittest.TestCase):
    def test_shelf_date_applied_verified_and_idempotent_without_finish(self):
        client = FakeClient()
        options = args(read=True, read_shelf_date='2020-02-01', apply=True)
        result = books.add_book(client, options)
        self.assertTrue(result['verified'])
        self.assertIsNone(result['reading_dates']['finish_date'])
        self.assertEqual(result['status_date_source']['kind'], 'read_shelf')
        self.assertFalse(result['status_date_source']['actual_finish_date_known'])
        self.assertEqual(client.mark['created_time'], '2020-02-01T00:00:00-06:00')
        self.assertEqual(books.add_book(client, options)['outcome'], 'already_matches')

    def test_read_shelf_preview_and_bad_dates_never_write(self):
        client = FakeClient(catalog=False)
        result = books.add_book(client, args(read_shelf_date='2020-02-01'))
        self.assertEqual(result['proposed_entry']['shelf_type'], 'complete')
        self.assertFalse(any(p == '/api/catalog/fetch' or k.get('method') == 'POST' for _, p, k in client.calls))
        for change in [dict(read_shelf_date='bad'), dict(read_shelf_date='2099-01-01'),
                       dict(read_shelf_date='2020-02-01', finish_date='2020-02-02'),
                       dict(read_shelf_date='2020-02-01', start_date='2020-03-01'),
                       dict(read_shelf_date='2020-02-01', shelf='progress')]:
            client = FakeClient()
            with self.assertRaises(books.BookError):
                books.add_book(client, args(apply=True, **change))
            self.assertFalse(client.calls)

    def test_exact_approved_timestamp_required_and_fields_preserved(self):
        for approved in [None, '2019-01-01T00:00:00Z']:
            client = FakeClient(mark=MARK)
            with self.assertRaises(books.HistoryConflict):
                books.add_book(client, args(protect_history=True, read_shelf_date='2020-02-01',
                                           allow_complete_date_correction_from=approved, apply=True))
            self.assertFalse(any(k.get('method') == 'POST' for _, _, k in client.calls))
        client = FakeClient(mark=MARK)
        result = books.add_book(client, args(protect_history=True, read_shelf_date='2020-02-01',
                                       allow_complete_date_correction_from=MARK['created_time'], apply=True))
        self.assertTrue(result['verified'])
        for key in ('rating_grade', 'comment_text', 'visibility', 'shelf_type'):
            self.assertEqual(client.mark[key], MARK[key])
        self.assertIn('Favorites', client.mark['tags'])
        self.assertFalse(client.mark['post_to_fediverse'])

    def test_history_verification_and_progress_guard(self):
        intent = books.reading_intent(args(read_shelf_date='2020-02-01'))
        self.assertFalse(books.verify_dates([], intent))
        self.assertTrue(books.verify_dates([{'shelf_type': 'complete', 'timestamp': intent['read_shelf_time']}], intent))
        with self.assertRaises(books.HistoryConflict):
            books.add_book(FakeClient(mark=dict(MARK, shelf_type='progress')),
                           args(protect_history=True, read_shelf_date='2020-02-01',
                                allow_complete_date_correction_from=MARK['created_time'], apply=True))

    def test_finish_preferred_and_missing_export_fails_closed(self):
        job = {'source': {'shelved_text': 'Feb. 1, 2020'}, 'shelved_date': '2020-02-01',
               'start_date': None, 'finish_date': None}
        self.assertEqual(bulk.options_for(job).read_shelf_date, '2020-02-01')
        job['finish_date'] = '2020-02-02'
        self.assertIsNone(bulk.options_for(job).read_shelf_date)
        with self.assertRaises(bulk.books.BookError):
            bulk.options_for({'source': {'id': '1'}, 'finish_date': None})

    def test_source_sync_atomic_and_flags_completed_dates(self):
        row = {'id': '1', 'title': 'Test', 'start_text': '', 'finish_text': '', 'shelved_text': 'Feb. 1, 2020'}
        state = {'source': 'shelf', 'total': 1, 'jobs': [{'source': {'id': '1'}, 'status': 'done'}]}
        source = {'source': 'shelf', 'complete': True, 'pages': {'1': [row]}}
        affected = bulk.sync_source_dates(state, source)
        self.assertEqual(affected[0]['read_shelf_date'], '2020-02-01')
        self.assertTrue(state['jobs'][0]['source_date_backfill_requires_verification'])
        self.assertIsNone(state['jobs'][0]['finish_date'])
        before = copy.deepcopy(state)
        bad = copy.deepcopy(source)
        del bad['pages']['1'][0]['shelved_text']
        with self.assertRaises(bulk.books.BookError):
            bulk.sync_source_dates(state, bad)
        self.assertEqual(state, before)
        bad = copy.deepcopy(source)
        bad['pages']['1'][0]['id'] = 'other'
        with self.assertRaises(bulk.books.BookError):
            bulk.sync_source_dates(state, bad)
        self.assertEqual(state, before)

    def test_cli_and_dst(self):
        parsed = books.parser().parse_args(['add', '--volume-id', 'x', '--read-shelf-date', '2020-07-01', '--timezone', 'America/Chicago'])
        self.assertEqual(books.reading_intent(parsed)['read_shelf_time'], '2020-07-01T00:00:00-05:00')


if __name__ == '__main__':
    unittest.main()

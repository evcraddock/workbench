"""Dated Dropped imports preserve starts and never manufacture finishes."""
import unittest
from test_books import books, FakeClient, MARK, args


class DroppedDateTests(unittest.TestCase):
    def test_start_then_dropped_verified_and_idempotent(self):
        client = FakeClient()
        options = args(shelf='dropped', start_date='2020-01-01', dropped_date='2020-07-01', apply=True)
        result = books.add_book(client, options)
        self.assertTrue(result['verified'])
        self.assertIsNone(result['reading_dates']['finish_date'])
        self.assertEqual(client.mark['shelf_type'], 'dropped')
        self.assertEqual(client.mark['created_time'], '2020-07-01T00:00:00-05:00')
        intent = books.reading_intent(options)
        self.assertTrue(books.verify_dates(client.history, intent))
        self.assertEqual(books.add_book(client, options)['outcome'], 'already_matches')

    def test_preview_and_invalid_intent_never_write(self):
        client = FakeClient(catalog=False)
        result = books.add_book(client, args(dropped_date='2020-07-01'))
        self.assertEqual(result['proposed_entry']['shelf_type'], 'dropped')
        self.assertFalse(any(p == '/api/catalog/fetch' or k.get('method') == 'POST' for _, p, k in client.calls))
        for change in [dict(dropped_date='bad'), dict(dropped_date='2099-01-01'),
                       dict(dropped_date='2020-07-01', read=True),
                       dict(dropped_date='2020-07-01', finish_date='2020-07-01'),
                       dict(dropped_date='2020-07-01', read_shelf_date='2020-07-01'),
                       dict(dropped_date='2020-07-01', shelf='complete'),
                       dict(dropped_date='2020-07-01', start_date='2020-07-02')]:
            client = FakeClient()
            with self.assertRaises(books.BookError):
                books.add_book(client, args(apply=True, **change))
            self.assertFalse(client.calls)

    def test_preserves_fields_and_guards_existing_history(self):
        client = FakeClient(mark=MARK)
        result = books.add_book(client, args(dropped_date='2020-07-01', apply=True))
        self.assertTrue(result['verified'])
        for key in ('visibility', 'rating_grade', 'comment_text'):
            self.assertEqual(client.mark[key], MARK[key])
        self.assertIn('Favorites', client.mark['tags'])
        self.assertFalse(client.mark['post_to_fediverse'])
        for shelf in ('progress', 'dropped'):
            client = FakeClient(mark=dict(MARK, shelf_type=shelf))
            with self.assertRaises(books.HistoryConflict):
                books.add_book(client, args(protect_history=True, dropped_date='2020-07-01', apply=True))
            self.assertFalse(any(k.get('method') == 'POST' for _, _, k in client.calls))


if __name__ == '__main__':
    unittest.main()

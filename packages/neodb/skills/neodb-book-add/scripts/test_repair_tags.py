"""Offline tests for correcting category tags without changing reading history."""
import unittest
from unittest.mock import patch

import repair_tags as repair
from test_books import FakeClient, MARK


class RepairTests(unittest.TestCase):
    def test_split_preserves_ordinary_tags_and_deduplicates(self):
        self.assertEqual(repair.repaired_tags(['Owned', 'science fiction', 'fiction / science fiction / space opera', 'fiction / science fiction / hard science fiction']),
                         ['Owned', 'science fiction', 'fiction', 'space opera', 'hard science fiction'])

    def test_preview_never_writes(self):
        existing = dict(MARK, tags=['fiction / science fiction / space opera', 'Owned'])
        client = FakeClient(mark=existing)
        result = repair.repair(client, 'local_book')
        self.assertFalse(result['written'])
        self.assertFalse(any(k.get('method') == 'POST' for _, _, k in client.calls))
        self.assertEqual(result['new_tags'], ['Owned', 'fiction', 'science fiction', 'space opera'])

    def test_repair_preserves_fields_and_history(self):
        existing = dict(MARK, tags=['fiction / science fiction / space opera', 'Owned'])
        client = FakeClient(mark=existing)
        old_history = list(client.history)
        with patch.object(repair, 'backup', return_value='/private/fake-backup'):
            result = repair.repair(client, 'local_book', True)
        self.assertTrue(result['written'])
        self.assertTrue(result['verified'])
        for field in ['shelf_type', 'visibility', 'created_time', 'rating_grade', 'comment_text']:
            self.assertEqual(client.mark[field], existing[field])
        self.assertEqual(repair.history_dates(client.history), repair.history_dates(old_history))
        self.assertFalse(client.mark['post_to_fediverse'])

    def test_noop_when_already_fixed(self):
        client = FakeClient(mark=MARK)
        result = repair.repair(client, 'local_book', True)
        self.assertEqual(result['outcome'], 'already_matches')
        self.assertFalse(any(k.get('method') == 'POST' for _, _, k in client.calls))

    def test_cleanup_preview_does_not_delete(self):
        class Client:
            def __init__(self): self.calls = []
            def request(self, service, path, **kwargs):
                self.calls.append(kwargs)
                return (200, {'count':0,'data':[]}, {}) if path.endswith('/item/') else (200, {'title':'fiction / space opera'}, {})
        client = Client()
        result = repair.remove_unused(client, 'old_tag')
        self.assertTrue(result['unused'])
        self.assertFalse(result['deleted'])
        self.assertFalse(any(k.get('method') == 'DELETE' for k in client.calls))

    def test_cleanup_refuses_used_or_ordinary_tags(self):
        class Client:
            def __init__(self, title, count): self.title, self.count, self.calls = title, count, []
            def request(self, service, path, **kwargs):
                self.calls.append(kwargs)
                return (200, {'count':self.count,'data':[]}, {}) if path.endswith('/item/') else (200, {'title':self.title}, {})
        for title, count in [('fiction / science fiction', 1), ('Owned', 0)]:
            client = Client(title, count)
            with self.assertRaises(repair.books.BookError):
                repair.remove_unused(client, 'old_tag', True)
            self.assertFalse(any(k.get('method') == 'DELETE' for k in client.calls))


if __name__ == '__main__':
    unittest.main()

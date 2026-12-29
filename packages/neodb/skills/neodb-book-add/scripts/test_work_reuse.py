"""Offline regressions for reusing owned works across different editions."""
import copy
import unittest
from unittest.mock import patch

from test_books import books, FakeClient, ITEM, MARK, VOLUME, args
import bulk_read


class Shelves(FakeClient):
    def __init__(self, *, marked=True, duplicate=False):
        super().__init__(mark=MARK if marked else None, catalog=False)
        self.item['isbn'] = '9780593831847'  # A different edition than the cached source.
        self.item['external_resources'] = [{'url': 'https://books.google.com/books?id=old_edition'}]
        self.duplicate = duplicate

    def request(self, service, path, **kwargs):
        if path in ['/api/me/shelf/'+s for s in ('wishlist','progress','complete','dropped')]:
            self.calls.append((service, path, kwargs))
            rows = [dict(copy.deepcopy(self.mark), item=copy.deepcopy(self.item))] if self.mark and path.endswith('/complete') else []
            if rows and self.duplicate:
                rows.append(dict(rows[0], item=dict(self.item, uuid='second_owned_edition')))
            return 200, {'data': rows, 'pages': 1, 'count': len(rows)}, {}
        return super().request(service, path, **kwargs)


class ReuseTests(unittest.TestCase):
    def test_owned_work_reused_despite_different_isbn(self):
        client = Shelves()
        result = books.add_book(client, args(reuse_marked_work=True, read=True, apply=True))
        self.assertTrue(result['reused_owned_work'])
        self.assertTrue(result['verified'])
        self.assertEqual(result['neodb_url'], books.NEODB+'/book/local_book')
        self.assertFalse(any(p in ('/api/catalog/fetch', '/api/catalog/search') for _,p,_ in client.calls))
        self.assertEqual(client.mark['rating_grade'], 8)
        self.assertEqual(client.mark['comment_text'], 'My review')
        self.assertEqual(client.mark['created_time'], MARK['created_time'])

    def test_multiple_owned_editions_stop_before_import(self):
        client = Shelves(duplicate=True)
        with self.assertRaises(books.BookError):
            books.add_book(client, args(reuse_marked_work=True, read=True, apply=True))
        self.assertFalse(any(p=='/api/catalog/fetch' or k.get('method')=='POST' for _,p,k in client.calls))

    def test_new_work_checks_every_shelf_before_fetching(self):
        client = Shelves(marked=False)
        client.item = copy.deepcopy(ITEM)  # The new fetched edition matches this source.
        result = books.add_book(client, args(reuse_marked_work=True, read=True, apply=True))
        self.assertTrue(result['verified'])
        index = next(i for i,(_,p,_) in enumerate(client.calls) if p=='/api/catalog/fetch')
        self.assertEqual(sum(p.startswith('/api/me/shelf/') and '/item/' not in p for _,p,_ in client.calls[:index]), 4)

    def test_shelf_credit_author_matches_google_author(self):
        source = books.google_book(VOLUME)
        item = dict(ITEM)
        item.pop('author')
        item['credits'] = [{'role':'author','name':'Test Author'},{'role':'publisher','name':'Different Name'}]
        self.assertTrue(books.same_work(source, item))
        item['credits'][0]['name'] = 'Different Author'
        self.assertFalse(books.same_work(source, item))

    def test_cached_only_cannot_make_google_network_requests(self):
        client = bulk_read.PacedClient(1, cached_only=True)
        with patch.object(bulk_read.books.Client, 'request') as network:
            with self.assertRaises(bulk_read.books.BookError):
                client.request('google', '/volumes/missing')
        network.assert_not_called()


if __name__ == '__main__':
    unittest.main()

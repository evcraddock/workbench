"""Small offline regression checks; never contact a service or write book data."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

SPEC = importlib.util.spec_from_file_location('discovery', Path(__file__).resolve().parents[1] / 'scripts/books.py')
books = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(books)


def mark(i, shelf='wishlist', title=None):
    return {'shelf_type': shelf, 'owner': {'username': 'erik'}, 'visibility': 2,
            'created_time': '2024-01-01T06:00:00Z', 'rating_grade': 8,
            'comment_text': 'My review', 'tags': ['science fiction', 'favorite'],
            'item': {'uuid': f'{i:022d}', 'title': title or f'Book {i}', 'category': 'book',
                     'credits': [{'role': 'author', 'name': 'A. Writer'}],
                     'description': '<p>Premise</p>', 'rating': 1.5}}


class DiscoveryTests(unittest.TestCase):
    def test_all_shelves_paginated_and_personal_not_community_ratings(self):
        calls = []
        class Client:
            def get(self, path, **params):
                calls.append((path, params))
                if path == '/api/me': return {'username': 'erik'}
                shelf = path.rsplit('/', 1)[-1]
                page = params['page']
                return {'data': [mark(page)] if shelf == 'wishlist' else [],
                        'pages': 2 if shelf == 'wishlist' else 0,
                        'count': 2 if shelf == 'wishlist' else 0}
        data = books.neodb_snapshot(Client())
        self.assertEqual(len(data['books']), 2)
        self.assertEqual(len(calls), 6)
        self.assertEqual(data['books'][0]['rating_grade'], 8)
        self.assertEqual(data['books'][0]['comment'], 'My review')
        self.assertTrue(data['books'][0]['favorite'])
        self.assertNotIn('rating', data['books'][0])
        self.assertEqual(data['books'][0]['visibility'], 2)

    def test_invalid_counts_and_duplicates_fail(self):
        for response in [{'data': [], 'pages': 1, 'count': 1},
                         {'data': [mark(1), mark(1)], 'pages': 1, 'count': 2}]:
            client = MagicMock()
            client.get.side_effect = [{'username': 'erik'}, response]
            with self.assertRaises(books.DataError): books.neodb_snapshot(client)

    def test_exclusions_wishlist_and_unknown_history(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(books, 'CACHE', Path(tmp)):
            self.assertIsNone(books.check('Book', 'Writer')['excluded'])
            rows = [books.mark_data(mark(i, shelf), shelf) for i, shelf in enumerate(books.SHELVES, 1)]
            books.save({'schema_version': books.SCHEMA_VERSION, 'source': books.NEODB, 'account': 'erik',
                        'fetched_at': books.now(), 'transport': 'test', 'coverage': 'test', 'shelves': {}, 'books': rows})
            self.assertEqual(books.candidates('sci-fi', 20)['total'], 1)
            self.assertFalse(books.check('Book 1', 'A Writer')['excluded'])
            for i in (2, 3, 4): self.assertTrue(books.check(f'Book {i}', 'A Writer')['excluded'])
            self.assertFalse(books.check('New work', 'Another author')['excluded'])
            self.assertFalse(books.same_book({'title': 'Volume 1', 'author': 'Writer'}, {'title': 'Volume 2', 'author': 'Writer'}))
            self.assertEqual((Path(tmp) / 'neodb.json').stat().st_mode & 0o777, 0o600)

    def test_only_safe_get_endpoints_and_no_redirects(self):
        with patch.object(books.urllib.request, 'build_opener') as make:
            response = MagicMock()
            response.__enter__.return_value.read.return_value = b'{"username":"erik"}'
            make.return_value.open.return_value = response
            books.fetch(books.NEODB + '/api/me', 'test-token')
            req = make.return_value.open.call_args.args[0]
            self.assertEqual(req.get_method(), 'GET')
            self.assertEqual(req.get_header('Authorization'), 'Bearer test-token')
            for url in ['https://example.invalid/api/me', books.NEODB + '/api/catalog/fetch', books.NEODB + '/book/123/edit']:
                with self.assertRaises(books.DataError): books.fetch(url, 'test-token')
            self.assertEqual(make.call_count, 1)
        with self.assertRaises(books.DataError): books.NoRedirect().redirect_request(None, None, 302, '', {}, '/api/me')

    def test_literal_credentials_without_shell_execution(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(books.Path, 'home', return_value=Path(tmp)), patch.dict(books.os.environ, {'NEODB_API_KEY': ''}):
            path = Path(tmp) / '.zsh_local'
            path.write_text("export NEODB_API_KEY='literal-test-token'\nNEODB_API_KEY=$(touch NEVER_CREATED)\n")
            self.assertEqual(books.api_key(), 'literal-test-token')
            path.write_text('NEODB_API_KEY=$(echo not-a-literal)\n')
            with self.assertRaises(books.DataError): books.api_key()

    def test_failed_sync_preserves_completed_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(books, 'CACHE', Path(tmp)), patch.object(books, 'neodb_snapshot', side_effect=books.DataError('Unavailable')):
            old = {'schema_version': books.SCHEMA_VERSION, 'source': books.NEODB, 'account': 'erik',
                   'fetched_at': books.now(), 'transport': 'test', 'coverage': 'test', 'shelves': {}, 'books': []}
            books.save(old)
            with patch('sys.argv', ['books.py', 'sync']), patch('builtins.print'):
                self.assertEqual(books.main(), 1)
            self.assertEqual(books.load(), old)


if __name__ == '__main__':
    unittest.main()

import io
import unittest
from unittest.mock import patch
import urllib.error

import media as m
from netflix import inspect_history


MOVIE = {'id': 11, 'title': 'Test', 'release_date': '2020-07-01', 'genres': [{'name': 'Drama'}]}
SERIES = {'id': 11, 'name': 'Example', 'genres': [{'name': 'Drama'}], 'seasons': [{'id': 23, 'season_number': 2, 'episode_count': 2}]}
PART = {'id': 23, 'season_number': 2, 'name': 'Season 2', 'episodes': [{'name': 'A'}, {'name': 'B'}]}


class FakeNeo:
    def __init__(self):
        self.item = {'type': 'Movie', 'category': 'movie', 'uuid': 'abc', 'title': 'Test',
                     'external_resources': [{'url': m.TMDB + 'movie/11'}]}
        self.mark = None
        self.logs = []
        self.writes = []
        self.fetches = 0
        self.searches = 0
        self.pending = False
        self.index = []
        self.deadline = m.time.monotonic() + 110
        self.redirect = '/movie/abc'

    def request(self, service, path, *, params=None, method='GET', payload=None):
        assert service == 'neodb'
        if path == '/api/catalog/fetch':
            self.fetches += 1
            assert params['url'] == m.TMDB + 'movie/11'
            if self.pending:
                if self.fetches > 1:
                    raise m.Error('NeoDB HTTP 429: URL locked')
                return 202, {'message': 'Fetch in progress'}, {}
            return 302, {'url': self.redirect}, {}
        if path == '/api/catalog/search':
            assert method == 'GET' and params == {'query': 'Test', 'category': 'movie'}
            self.searches += 1
            return 200, {'data': self.index}, {}
        if path == '/api/movie/abc':
            return 200, self.item, {}
        if path == '/api/me/shelf/item/abc/logs':
            return 200, {'pages': 1, 'data': list(self.logs)}, {}
        if path == '/api/me/shelf/item/abc':
            if method == 'POST':
                self.writes.append(payload)
                self.mark = dict(payload, item=self.item)
                self.mark.setdefault('created_time', '2020-01-01T00:00:00Z')
                self.logs.append({'shelf_type': payload['shelf_type'], 'timestamp': self.mark['created_time']})
            return (200 if self.mark else 404), self.mark, {}
        assert path.startswith('/api/me/shelf/') and params['category'] == 'movie'
        rows = [self.mark] if self.mark and path.endswith('/' + self.mark['shelf_type']) else []
        return 200, {'pages': 1, 'data': rows}, {}


class MediaTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeNeo()
        self.parser = m.parser()
        mock = patch.object(m, 'tmdb', return_value=MOVIE)
        self.tmdb = mock.start()
        self.addCleanup(mock.stop)

    def args(self, *extra):
        return self.parser.parse_args(['add', '--kind', 'movie', '--tmdb-id', '11', *extra])

    def apply(self, *extra):
        plan = m.add(self.client, self.args(*extra))
        return m.add(self.client, self.args(*extra, '--expect', plan['expect'], '--apply'))

    def test_search(self):
        for kind, row, field in [('tv', SERIES, 'first_air_date_year'), ('movie', MOVIE, 'primary_release_year')]:
            self.tmdb.return_value = {'results': [row], 'total_pages': 1}
            args = self.parser.parse_args(['lookup', '--kind', kind, 'Test', '--year', '2020'])
            self.assertEqual(m.lookup(args)['candidates'][0]['tmdb_id'], 11)
            self.tmdb.assert_called_with('search/' + kind, query='Test', page=1, include_adult='false', **{field: 2020})

    def test_tv_identity(self):
        self.tmdb.side_effect = [SERIES, SERIES, PART]
        self.assertEqual(m.details('tv', 11, None)['type'], 'TVShow')
        season = m.details('tv', 11, 2)
        self.assertEqual(season['url'], m.TMDB + 'tv/11/season/2')
        self.assertEqual(season['episodes'], 2)
        self.assertEqual(season['expected_episodes'], 2)
        self.assertEqual(season['episode_titles'], ['A', 'B'])
        self.assertEqual(season['genres'], ['Drama'])
        self.tmdb.assert_called_with('tv/11/season/2')

    def test_season_cannot_resolve_to_show(self):
        self.tmdb.side_effect = [SERIES, PART]
        season = m.details('tv', 11, 2)
        self.client.redirect = '/tv/abc'
        with patch.object(self.client, 'request', return_value=(302, {'url': '/tv/abc'}, {})):
            with self.assertRaises(m.Error):
                m.resolve(self.client, season)

    def test_subtitle_fallback_checks_source(self):
        work = dict(m.details('movie', 11, None), title='Test: A Long Subtitle')
        unrelated = dict(self.client.item, uuid='other', external_resources=[{'url': m.TMDB + 'movie/12'}])
        empty = (200, {'data': []}, {})
        with patch.object(self.client, 'request', side_effect=[
                empty, (200, {'data': [unrelated, self.client.item]}, {}), (200, self.client.item, {})]) as req:
            self.assertEqual(m.catalog_match(self.client, work), self.client.item)
            self.assertEqual([c.kwargs['params']['query'] for c in req.call_args_list[:2]],
                             ['Test: A Long Subtitle', 'Test'])
            req.assert_called_with('neodb', '/api/movie/abc')
        with patch.object(self.client, 'request', side_effect=[empty, (200, {'data': [unrelated]}, {})]):
            self.assertIsNone(m.catalog_match(self.client, work))

    def test_wrong_season(self):
        self.tmdb.side_effect = [SERIES, dict(PART, id=24)]
        with self.assertRaises(m.Error):
            m.details('tv', 11, 2)
        with self.assertRaises(m.Error):
            m.details('movie', 11, 2)

    def test_preview_no_fetch_no_write(self):
        plan = m.add(self.client, self.args())
        self.assertEqual(self.client.fetches, 0)
        self.assertFalse(self.client.writes)
        self.assertEqual(plan['proposed_entry'], dict(shelf_type='wishlist', visibility=2, rating_grade=0,
                                                       tags=['drama'], comment_text='', post_to_fediverse=False))

    @patch.object(m.time, 'sleep')
    def test_pending_searches_only_until_exact_match(self, sleep):
        self.client.pending = True
        self.client.index = [dict(self.client.item, uuid='remake', external_resources=[
            {'url': m.TMDB + 'movie/112'}])]
        def publish(_delay):
            if self.client.searches == 1:
                self.client.index.append(self.client.item)
        sleep.side_effect = publish
        result = self.apply('--watched', '--skip-existing')
        self.assertTrue(result['verified'])
        self.assertEqual(self.client.fetches, 1)
        self.assertEqual(self.client.searches, 2)
        self.assertEqual(len(self.client.writes), 1)
        self.assertTrue(all(c.args[0] >= 15 for c in sleep.call_args_list))

    @patch.object(m.time, 'sleep')
    def test_pending_timeout_no_resubmission(self, sleep):
        self.client.pending = True
        with self.assertRaisesRegex(m.Error, 'not yet verified'):
            self.apply()
        self.assertEqual(self.client.fetches, 1)
        self.assertEqual(self.client.searches, 4)
        self.assertFalse(self.client.writes)

    @patch.object(m.time, 'sleep')
    def test_pending_deadline(self, sleep):
        self.client.pending = True
        self.client.deadline = m.time.monotonic() + 10
        with self.assertRaisesRegex(m.Error, 'not yet verified'):
            self.apply()
        sleep.assert_not_called()
        self.assertEqual(self.client.searches, 0)
        self.assertFalse(self.client.writes)

    @patch.object(m.time, 'sleep')
    def test_pending_ambiguous_or_unverified(self, sleep):
        self.client.pending = True
        self.client.index = [self.client.item, dict(self.client.item, uuid='other')]
        with self.assertRaisesRegex(m.Error, 'Multiple catalog'):
            self.apply()
        self.client.index.pop()
        self.client.item = dict(self.client.item, external_resources=[])
        self.client.fetches = 0
        with self.assertRaisesRegex(m.Error, 'Could not verify'):
            self.apply()
        self.assertFalse(self.client.writes)

    @patch.object(m.time, 'sleep')
    def test_pending_rate_limit_stops(self, sleep):
        self.client.pending = True
        with patch.object(m, 'catalog_match', side_effect=m.Error('HTTP 429')):
            with self.assertRaisesRegex(m.Error, '429'):
                self.apply()
        self.assertEqual(self.client.fetches, 1)
        self.assertFalse(self.client.writes)
        sleep.assert_called_once()

    def test_catalog_season_requires_correct_number_and_source(self):
        self.tmdb.side_effect = [SERIES, PART]
        work = m.details('tv', 11, 2)
        correct = dict(type='TVSeason', category='tv', season_number=2, uuid='two',
                       external_resources=[{'url': work['url']}])
        wrong = dict(correct, uuid='one', season_number=1,
                     external_resources=[{'url': m.TMDB + 'tv/11/season/1'}])
        rows = [wrong, dict(correct, type='TVShow', uuid='show'), correct]
        with patch.object(self.client, 'request', side_effect=[
                (200, {'data': rows}, {}), (200, correct, {})]) as request:
            self.assertEqual(m.catalog_match(self.client, work), correct)
            request.assert_called_with('neodb', '/api/tv/season/two')

    def test_verify_noop_preserve(self):
        self.assertTrue(self.apply('--watched', '--rating', '9', '--tag', 'Mine', '--comment', 'Review')['verified'])
        self.assertEqual(self.apply()['outcome'], 'already_matches')
        self.apply('--tag', 'Another')
        self.assertEqual(self.client.fetches, 1)
        self.assertEqual(len(self.client.writes), 2)
        mark = self.client.mark
        self.assertEqual(mark['tags'], ['drama', 'Mine', 'Another'])
        self.assertEqual((mark['shelf_type'], mark['rating_grade'], mark['comment_text']), ('complete', 9, 'Review'))
        self.assertFalse(mark['post_to_fediverse'])

    def test_manual_marks_are_never_updated(self):
        self.apply('--rating', '8', '--no-genre-tags')
        original = self.client.mark.copy()
        for extra in [[], ['--apply', '--expect', 'stale']]:
            result = m.add(self.client, self.args('--skip-existing', '--watched', '--tag', 'New', *extra))
            self.assertEqual(result['outcome'], 'skipped_existing')
            self.assertFalse(result['written'])
        self.assertEqual(self.client.mark, original)
        self.assertEqual(len(self.client.writes), 1)

    def test_date_transitions(self):
        options = ['--start-date', '2024-01-01', '--finish-date', '2024-07-01', '--timezone', 'America/Chicago']
        self.assertTrue(self.apply(*options)['verified'])
        self.assertEqual([w['shelf_type'] for w in self.client.writes], ['progress', 'complete'])
        self.assertTrue(self.client.writes[-1]['created_time'].endswith('-05:00'))
        self.assertEqual(self.apply(*options)['outcome'], 'already_matches')

    def test_preview_binding(self):
        plan = m.add(self.client, self.args())
        with self.assertRaises(m.Error):
            m.add(self.client, self.args('--watched', '--apply', '--expect', plan['expect']))
        with self.assertRaises(m.Error):
            m.add(self.client, self.args('--apply'))
        self.assertFalse(self.client.fetches)

    def test_redirect_and_mismatch(self):
        for redirect in ['https://other.invalid/movie/abc', '/tv/abc', '/movie/abc?other', '/movie/abc']:
            self.client.redirect = redirect
            self.client.item['external_resources'] = [{'url': m.TMDB + 'movie/112'}]
            with self.assertRaises(m.Error):
                self.apply()
        self.assertFalse(self.client.writes)

    def test_newly_discovered_existing_mark(self):
        with patch.object(m.db, 'get_mark', return_value=('abc', {'shelf_type': 'complete'})):
            with self.assertRaises(m.Error):
                self.apply()
        self.assertFalse(self.client.writes)

    def test_netflix_local_only(self):
        data = 'Title,Date\n"Test, A: Season 2: B",1/3/22\n"Test, A: Season 2: A",1/2/22\nA: Movie,4/6/2020\n,1/3/19\n'
        report = inspect_history(io.StringIO(data), 2)
        self.assertEqual(report['candidate_groups'], 2)
        self.assertEqual(report['skipped_blank_titles'], 1)
        self.assertEqual(report['recent'][0]['first_seen'], '2022-01-02')
        self.assertEqual(report['recent'][1]['title'], 'A: Movie')
        self.assertIsNone(report['recent'][1]['season_hint'])
        self.tmdb.assert_not_called()


class TransportTests(unittest.TestCase):
    @patch.object(m, 'tmdb_auth', return_value=('TMDB_READ_ACCESS_TOKEN', 'fake-token'))
    @patch.object(m.urllib.request, 'build_opener')
    def test_bearer_isolated(self, opener, _auth):
        opener.return_value.open.side_effect = urllib.error.HTTPError('hidden', 401, 'fake-token', {}, None)
        with self.assertRaises(m.Error) as err:
            m.tmdb('search/tv', query='A & B')
        request = opener.return_value.open.call_args.args[0]
        self.assertEqual(request.get_header('Authorization'), 'Bearer fake-token')
        self.assertEqual(request.host, 'api.themoviedb.org')
        self.assertNotIn('fake-token', request.full_url + str(err.exception))
        self.assertIn('A+%26+B', request.full_url)


if __name__ == '__main__':
    unittest.main()

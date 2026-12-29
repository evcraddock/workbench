"""Offline safety/regression tests: no real credentials or network requests."""
import argparse
import copy
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

SPEC = importlib.util.spec_from_file_location("neodb_books", Path(__file__).with_name("books.py"))
books = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(books)

VOLUME = {
    "id": "test_volume",
    "volumeInfo": {
        "title": "A Test Book", "authors": ["Test Author"],
        "industryIdentifiers": [{"type": "ISBN_13", "identifier": "9780441478125"}],
        "categories": ["Fiction", "Fiction / Science Fiction / General"],
        "description": "<p>A &amp; B</p>",
    },
}
ITEM = {
    "uuid": "local_book", "category": "book", "title": "A Test Book",
    "author": ["Test Author"], "isbn": "9780441478125", "external_resources": [],
}
MARK = {
    "item": ITEM, "shelf_type": "complete", "visibility": 2,
    "rating_grade": 8, "comment_text": "My review", "tags": ["Favorites"],
    "created_time": "2020-01-01T00:00:00Z",
}


class FakeClient:
    def __init__(self, *, catalog=True, mark=None, fetched_item=None, pending=False):
        self.catalog = catalog
        self.mark = copy.deepcopy(mark)
        self.item = copy.deepcopy(fetched_item or ITEM)
        self.calls = []
        self.pending = pending
        self.history = []
        if self.mark:
            self.history.append(self.log_for_mark(self.mark))

    @staticmethod
    def log_for_mark(mark):
        return {"shelf_type": mark["shelf_type"], "timestamp": mark["created_time"],
                "comment_text": mark.get("comment_text"), "rating_grade": mark.get("rating_grade")}

    def request(self, service, path, **kwargs):
        self.calls.append((service, path, kwargs))
        if service == "google":
            return 200, copy.deepcopy(VOLUME), {}
        if path == "/api/catalog/search":
            return 200, {"data": [copy.deepcopy(ITEM)] if self.catalog else []}, {}
        if path == "/api/catalog/fetch":
            if self.pending:
                return 202, {"message": "pending"}, {}
            return 302, {"url": books.NEODB + "/api/book/local_book"}, {}
        if path == "/api/book/local_book":
            return 200, copy.deepcopy(self.item), {}
        if path == "/api/me/shelf/item/local_book/logs":
            return 200, {"data": copy.deepcopy(self.history), "pages": 1, "count": len(self.history)}, {}
        if path == "/api/me/shelf/item/local_book":
            if kwargs.get("method") == "POST":
                previous = self.mark
                payload = copy.deepcopy(kwargs["payload"])
                payload.setdefault("created_time", books.datetime.now(books.timezone.utc).isoformat())
                self.mark = dict(payload, item=ITEM)
                self.mark["rating_grade"] = self.mark["rating_grade"] or None
                self.mark["tags"] = sorted(self.mark["tags"])
                log = self.log_for_mark(self.mark)
                # NeoDB retimes the current status log when the shelf is unchanged.
                old = self.log_for_mark(previous) if previous and previous["shelf_type"] == self.mark["shelf_type"] else None
                for index, row in enumerate(self.history):
                    if row == old or (row["shelf_type"], row["timestamp"]) == (log["shelf_type"], log["timestamp"]):
                        self.history[index] = log
                        break
                else:
                    self.history.append(log)
                return 200, {"message": "OK"}, {}
            return (200, copy.deepcopy(self.mark), {}) if self.mark is not None else (404, {"message": "not marked"}, {})
        raise AssertionError("Unexpected fake request: " + path)


def args(**changes):
    options = dict(volume_id="test_volume", tag=[], no_category_tags=False,
                   shelf=None, visibility=None, rating=None, comment=None,
                   max_wait=15, apply=False, read=False,
                   start_date=None, finish_date=None, timezone="America/Chicago")
    options.update(changes)
    return argparse.Namespace(**options)


class WorkflowTests(unittest.TestCase):
    def test_preview_missing_item_never_fetches_or_posts(self):
        client = FakeClient(catalog=False)
        result = books.add_book(client, args(tag=["owned"]))
        self.assertTrue(result["catalog_import_needed"])
        self.assertFalse(result["written"])
        self.assertEqual(result["proposed_entry"]["shelf_type"], "wishlist")
        self.assertEqual(result["proposed_entry"]["visibility"], 2)
        self.assertIn("fiction", result["proposed_entry"]["tags"])
        self.assertIn("owned", result["proposed_entry"]["tags"])
        self.assertFalse(any(path == "/api/catalog/fetch" or kw.get("method") == "POST" for _, path, kw in client.calls))

    def test_preview_existing_entry_is_read_only(self):
        client = FakeClient(mark=MARK)
        result = books.add_book(client, args())
        self.assertTrue(result["existing_entry"])
        self.assertFalse(result["written"])
        self.assertFalse(any(kw.get("method") == "POST" for _, _, kw in client.calls))

    def test_import_create_verify(self):
        client = FakeClient(catalog=False)
        result = books.add_book(client, args(apply=True, tag=["owned"]))
        self.assertEqual(result["outcome"], "created")
        self.assertTrue(result["verified"])
        self.assertEqual(client.mark["visibility"], 2)
        self.assertEqual(client.mark["shelf_type"], "wishlist")
        self.assertFalse(client.mark["post_to_fediverse"])
        self.assertEqual(sum(path == "/api/catalog/fetch" for _, path, _ in client.calls), 1)
        self.assertEqual(sum(kw.get("method") == "POST" for _, _, kw in client.calls), 1)

    def test_update_preserves_review_rating_shelf_visibility_and_time(self):
        client = FakeClient(mark=MARK)
        result = books.add_book(client, args(apply=True, tag=["Owned"]))
        self.assertTrue(result["verified"])
        for key in ("shelf_type", "visibility", "rating_grade", "comment_text", "created_time"):
            self.assertEqual(client.mark[key], MARK[key])
        self.assertIn("Favorites", client.mark["tags"])
        self.assertIn("Owned", client.mark["tags"])

    def test_second_apply_is_noop(self):
        client = FakeClient(mark=MARK)
        books.add_book(client, args(apply=True))
        calls_before = len(client.calls)
        result = books.add_book(client, args(apply=True))
        self.assertEqual(result["outcome"], "already_matches")
        self.assertFalse(result["written"])
        self.assertFalse(any(kw.get("method") == "POST" for _, _, kw in client.calls[calls_before:]))

    def test_explicit_overrides(self):
        client = FakeClient(mark=MARK)
        result = books.add_book(client, args(apply=True, no_category_tags=True, shelf="progress", visibility="public", rating=9, comment="Updated", tag=["fantasy"]))
        self.assertTrue(result["verified"])
        self.assertEqual(client.mark["shelf_type"], "progress")
        self.assertEqual(client.mark["visibility"], 0)
        self.assertEqual(client.mark["rating_grade"], 9)
        self.assertEqual(client.mark["comment_text"], "Updated")
        self.assertEqual(set(client.mark["tags"]), {"Favorites", "fantasy"})

    def test_identity_mismatch_never_writes_mark(self):
        wrong = dict(ITEM, title="Different Book", author=["Different Author"], isbn="9780765381255")
        client = FakeClient(catalog=False, fetched_item=wrong)
        with self.assertRaises(books.BookError):
            books.add_book(client, args(apply=True))
        self.assertFalse(any(kw.get("method") == "POST" for _, _, kw in client.calls))

    def test_pending_timeout_never_posts(self):
        client = FakeClient(catalog=False, pending=True)
        with patch.object(books.time, "sleep") as sleep:
            with self.assertRaisesRegex(books.BookError, "pending"):
                books.add_book(client, args(apply=True))
        sleep.assert_not_called()
        self.assertFalse(any(kw.get("method") == "POST" for _, _, kw in client.calls))

    def test_concurrent_change_aborts_before_post(self):
        client = FakeClient(mark=MARK)
        first = copy.deepcopy(MARK)
        second = dict(copy.deepcopy(MARK), comment_text="New concurrent review")
        with patch.object(books, "get_mark", side_effect=[("local_book", first), ("local_book", second)]):
            with self.assertRaisesRegex(books.BookError, "changed during"):
                books.add_book(client, args(apply=True))
        self.assertFalse(any(kw.get("method") == "POST" for _, _, kw in client.calls))

    def test_merge_redirect_on_post_not_replayed(self):
        client = FakeClient(mark=MARK)
        with patch.object(client, "request", return_value=(307, {"url": "/api/me/shelf/item/other"}, {})) as request:
            with self.assertRaisesRegex(books.BookError, "merged during write"):
                books.save_mark(client, "local_book", {"tags": []})
        self.assertEqual(request.call_count, 1)

    def test_verification_failure_is_not_false_success(self):
        client = FakeClient(mark=MARK)
        real_get = books.get_mark
        count = 0
        def get_mark(*params):
            nonlocal count
            count += 1
            if count == 3:
                raise books.BookError("verification failure")
            return real_get(*params)
        with patch.object(books, "get_mark", side_effect=get_mark):
            result = books.add_book(client, args(apply=True))
        self.assertTrue(result["written"])
        self.assertFalse(result["verified"])
        self.assertTrue(result["warnings"])


class DataTests(unittest.TestCase):
    def test_metadata(self):
        book = books.google_book(VOLUME)
        self.assertEqual(book["description"], "A & B")
        self.assertEqual(book["google_books_url"], "https://books.google.com/books?id=test_volume")
        self.assertEqual(book["category_tags"], ["fiction", "science fiction", "general"])

    def test_category_paths_split_and_deduplicate_components(self):
        self.assertEqual(books.category_tags(["Fiction / Science Fiction / Space Opera", "Fiction / Science Fiction / Hard Science Fiction"]),
                         ["fiction", "science fiction", "space opera", "hard science fiction"])
        self.assertEqual(books.category_tags([" History / / Civilization "]), ["history", "civilization"])
        self.assertEqual(books.category_tags([]), [])
        # Explicit custom tags are not automatically parsed as Google categories.
        self.assertEqual(books.tag_list(["custom/tag"]), ["custom/tag"])

    def test_isbn10_maps_to_isbn13(self):
        self.assertEqual(books.isbn13("0441478123"), "9780441478125")
        self.assertTrue(books.same_edition(books.google_book(VOLUME), dict(ITEM, isbn="0441478123")))

    def test_title_only_not_accepted_for_search(self):
        self.assertFalse(books.same_edition(books.google_book(VOLUME), dict(ITEM, isbn=None)))
        self.assertTrue(books.same_edition(books.google_book(VOLUME), dict(ITEM, isbn=None), allow_title=True))

    def test_conflicting_isbn_blocks_title_fallback(self):
        self.assertFalse(books.same_edition(books.google_book(VOLUME), dict(ITEM, isbn="9780765381255"), allow_title=True))

    def test_tags_normalize_and_merge_without_deleting_existing(self):
        self.assertEqual(books.tag_list(["#  Science Fiction ", "science fiction", " owned "]), ["Science Fiction", "owned"])
        self.assertEqual(books.merge_tags(["Favorites", "favorites"], ["FAVORITES", "owned"]), ["Favorites", "favorites", "owned"])
        for value in ["", "#", "x" * 101, "line\nbreak"]:
            with self.assertRaises(books.BookError):
                books.tag_list([value])

    def test_verification_ignores_tag_order(self):
        payload = books.mark_payload(MARK, tags=["owned"])
        stored = dict(MARK, tags=["owned", "Favorites"])
        self.assertTrue(books.unchanged(stored, payload))

    def test_redirects_only_allow_fixed_origin_expected_paths(self):
        self.assertEqual(books.redirected_uuid({"url": "/api/book/test"}, {}, "book"), "test")
        self.assertEqual(books.redirected_uuid({"url": books.NEODB + "/book/test"}, {}, "book"), "test")
        self.assertEqual(books.redirected_uuid({}, {"Location": "/api/me/shelf/item/test"}, "mark"), "test")
        for target in ["https://evil.example/api/book/test", "http://neodb.erikvancraddock.com/api/book/test", "//evil.example/book/test", "/api/me", "/api/book/test?key=secret", "/api/book/test#fragment"]:
            with self.assertRaises(books.BookError):
                books.redirected_uuid({"url": target}, {}, "book")

    def test_invalid_volume_id(self):
        for ident in ["", "../secret", "foo?key=x", "https://evil.example"]:
            with self.assertRaises(books.BookError):
                books.volume_id(ident)


class CredentialTests(unittest.TestCase):
    def test_environment_preferred(self):
        with patch.dict(books.os.environ, {"NEODB_API_KEY": "test-token"}, clear=True):
            with patch.object(books.Path, "home", side_effect=AssertionError("Should not read file")):
                self.assertEqual(books.credential("NEODB_API_KEY"), "test-token")

    def test_safe_literal_fallback_and_no_shell_execution(self):
        with tempfile.TemporaryDirectory() as folder:
            local = Path(folder) / ".zsh_local"
            local.write_text("echo $(arbitrary-unrelated-code)\nexport NEODB_API_KEY='literal-token' # comment\n")
            with patch.dict(books.os.environ, {}, clear=True), patch.object(books.Path, "home", return_value=Path(folder)):
                self.assertEqual(books.credential("NEODB_API_KEY"), "literal-token")
                for line in ["NEODB_API_KEY=$(secret-command)", "NEODB_API_KEY=`command`", "NEODB_API_KEY=$OTHER", "NEODB_API_KEY=abc; echo secret", "NEODB_API_KEY='one'\nNEODB_API_KEY='two'"]:
                    local.write_text(line)
                    with self.assertRaises(books.BookError):
                        books.credential("NEODB_API_KEY")

    def test_missing_key_error_does_not_print_other_content(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / ".zsh_local").write_text("UNRELATED_SECRET=not-for-output\n")
            with patch.dict(books.os.environ, {}, clear=True), patch.object(books.Path, "home", return_value=Path(folder)):
                with self.assertRaises(books.BookError) as result:
                    books.credential("NEODB_API_KEY")
                self.assertNotIn("not-for-output", str(result.exception))


class Response(io.BytesIO):
    def __init__(self, status, data, headers=None):
        super().__init__(json.dumps(data).encode())
        self.code = status
        self.headers = headers or {}


class TransportTests(unittest.TestCase):
    def test_keys_are_headers_only(self):
        client = books.Client()
        with patch.object(books, "credential", return_value="FAKE_SECRET"):
            with patch.object(client.opener, "open", return_value=Response(200, {})) as opener:
                client.request("google", "/volumes", params={"q": "Dune"})
                request = opener.call_args.args[0]
                self.assertNotIn("FAKE_SECRET", request.full_url)
                self.assertEqual(request.get_header("X-goog-api-key"), "FAKE_SECRET")
            with patch.object(client.opener, "open", return_value=Response(200, {})) as opener:
                client.request("neodb", "/api/me")
                request = opener.call_args.args[0]
                self.assertEqual(request.get_header("Authorization"), "Bearer FAKE_SECRET")
                self.assertNotIn("FAKE_SECRET", request.full_url)

    def test_redirect_handler_never_forwards_credentials(self):
        self.assertIsNone(books.NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.example"))

    def test_errors_redact_body_and_do_not_retry(self):
        client = books.Client()
        with patch.object(books, "credential", return_value="FAKE_SECRET"):
            with patch.object(client.opener, "open", return_value=Response(403, {"echo": "FAKE_SECRET"})) as opener:
                with self.assertRaises(books.BookError) as result:
                    client.request("google", "/volumes")
                self.assertNotIn("FAKE_SECRET", str(result.exception))
                self.assertEqual(opener.call_count, 1)

    def test_rate_limit_reports_safe_retry_after(self):
        client = books.Client()
        with patch.object(books, "credential", return_value="FAKE_SECRET"):
            with patch.object(client.opener, "open", return_value=Response(429, {"echo": "FAKE_SECRET"}, {"Retry-After": "30"})):
                with self.assertRaisesRegex(books.BookError, "Retry-After: 30"):
                    client.request("neodb", "/api/me")

    def test_network_error_does_not_expose_url(self):
        client = books.Client()
        with patch.object(books, "credential", return_value="FAKE_SECRET"):
            with patch.object(client.opener, "open", side_effect=urllib.error.URLError("https://example.com?key=FAKE_SECRET")):
                with self.assertRaises(books.BookError) as result:
                    client.request("neodb", "/api/me", method="POST", payload={})
                self.assertNotIn("FAKE_SECRET", str(result.exception))
                self.assertIn("outcome may be unknown", str(result.exception))

    def test_command_deadline_stops_requests(self):
        client = books.Client()
        client.deadline = 0
        with patch.object(books, "credential", return_value="FAKE_SECRET"):
            with patch.object(client.opener, "open") as opener:
                with self.assertRaisesRegex(books.BookError, "deadline"):
                    client.request("neodb", "/api/me")
                opener.assert_not_called()


if __name__ == "__main__":
    unittest.main()

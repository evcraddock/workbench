"""Reading dates and explicit Read intent: fully offline, no real book changes."""
import copy
from datetime import datetime, timezone
import unittest
from unittest.mock import patch

from test_books import books, FakeClient, MARK, args


class ReadingIntentTests(unittest.TestCase):
    def test_default_shelf_not_overridden(self):
        self.assertIsNone(books.reading_intent(args())["shelf"])
        result = books.add_book(FakeClient(), args())
        self.assertEqual(result["proposed_entry"]["shelf_type"], "wishlist")

    def test_read_flag_selects_complete_without_dates(self):
        intent = books.reading_intent(args(read=True))
        self.assertEqual(intent["shelf"], "complete")
        self.assertIsNone(intent["start_time"])
        self.assertIsNone(intent["finish_time"])

    def test_date_shelf_inference(self):
        self.assertEqual(books.reading_intent(args(start_date="2020-01-01"))["shelf"], "progress")
        self.assertEqual(books.reading_intent(args(finish_date="2020-02-01"))["shelf"], "complete")
        self.assertEqual(books.reading_intent(args(start_date="2020-01-01", finish_date="2020-02-01"))["shelf"], "complete")
        self.assertEqual(books.reading_intent(args(start_date="2020-01-01", read=True))["shelf"], "complete")

    def test_historical_timezone_offsets(self):
        intent = books.reading_intent(args(start_date="2020-01-01", finish_date="2020-07-01"))
        self.assertEqual(intent["start_time"], "2020-01-01T00:00:00-06:00")
        self.assertEqual(intent["finish_time"], "2020-07-01T00:00:00-05:00")

    def test_automatic_local_timezone(self):
        with patch.object(books, "local_timezone_name", return_value="America/Chicago"):
            intent = books.reading_intent(args(start_date="2020-01-01", timezone=None))
        self.assertEqual(intent["timezone"], "America/Chicago")

    def test_explicit_utc(self):
        intent = books.reading_intent(args(start_date="2020-01-01", timezone="UTC"))
        self.assertEqual(intent["start_time"], "2020-01-01T00:00:00+00:00")

    def test_bad_dates_conflicts_and_timezone_fail_before_network(self):
        changes = [
            {"start_date": "2020-02-30"}, {"finish_date": "2020-2-1"},
            {"start_date": "2099-01-01"}, {"finish_date": "2099-01-01"},
            {"start_date": "2020-03-01", "finish_date": "2020-02-01"},
            {"read": True, "shelf": "wishlist"},
            {"finish_date": "2020-01-01", "shelf": "progress"},
            {"start_date": "2020-01-01", "shelf": "dropped"},
            {"start_date": "2020-01-01", "timezone": "Not/AZone"},
            {"start_date": "2011-12-30", "timezone": "Pacific/Apia"},
        ]
        for change in changes:
            with self.subTest(change=change):
                client = FakeClient(catalog=False)
                with self.assertRaises(books.BookError):
                    books.add_book(client, args(apply=True, **change))
                self.assertEqual(client.calls, [])

    def test_same_day_start_finish_allowed(self):
        intent = books.reading_intent(args(start_date="2020-01-01", finish_date="2020-01-01"))
        self.assertEqual(intent["start_time"], intent["finish_time"])

    def test_timestamp_comparison_accepts_equivalent_offset(self):
        payload = books.mark_payload(MARK, tags=[])
        payload["created_time"] = "2019-12-31T18:00:00-06:00"
        self.assertTrue(books.unchanged(MARK, payload))
        payload["created_time"] = "2020-01-02T00:00:00Z"
        self.assertFalse(books.unchanged(MARK, payload))

    def test_shelf_change_does_not_reuse_wishlist_date(self):
        existing = dict(MARK, shelf_type="wishlist")
        self.assertNotIn("created_time", books.mark_payload(existing, tags=[], shelf="complete"))
        self.assertEqual(books.mark_payload(existing, tags=[])["created_time"], MARK["created_time"])

    def test_cli_flags_and_default(self):
        parsed = books.parser().parse_args(["add", "--volume-id", "test"])
        self.assertFalse(parsed.read)
        self.assertIsNone(parsed.start_date)
        self.assertIsNone(parsed.finish_date)
        self.assertIsNone(parsed.shelf)
        parsed = books.parser().parse_args(["add", "--volume-id", "test", "--read", "--start-date", "2020-01-01", "--finish-date", "2020-02-01"])
        self.assertTrue(parsed.read)
        self.assertEqual(parsed.finish_date, "2020-02-01")


class ReadingWorkflowTests(unittest.TestCase):
    def assert_no_writes(self, client):
        self.assertFalse(any(path == "/api/catalog/fetch" or kw.get("method") == "POST" for _, path, kw in client.calls))

    def test_preview_both_dates_is_read_only(self):
        client = FakeClient(catalog=False)
        result = books.add_book(client, args(start_date="2020-01-01", finish_date="2020-02-01"))
        self.assertEqual([step["entry"]["shelf_type"] for step in result["proposed_steps"]], ["progress", "complete"])
        self.assertEqual(result["reading_dates"]["timezone"], "America/Chicago")
        self.assertEqual(result["proposed_entry"]["created_time"], "2020-02-01T00:00:00-06:00")
        self.assert_no_writes(client)

    def test_start_only_records_reading(self):
        client = FakeClient()
        result = books.add_book(client, args(start_date="2020-01-01", apply=True))
        self.assertTrue(result["verified"])
        self.assertEqual(result["steps_completed"], 1)
        self.assertEqual(client.mark["shelf_type"], "progress")
        self.assertTrue(books.history_has(client.history, "progress", "2020-01-01", "America/Chicago"))
        self.assertFalse(any(row["shelf_type"] == "complete" for row in client.history))

    def test_finish_only_records_read(self):
        client = FakeClient()
        result = books.add_book(client, args(finish_date="2020-02-01", apply=True))
        self.assertTrue(result["verified"])
        self.assertEqual(client.mark["shelf_type"], "complete")
        self.assertTrue(books.history_has(client.history, "complete", "2020-02-01", "America/Chicago"))
        self.assertFalse(any(row["shelf_type"] == "progress" for row in client.history))

    def test_both_dates_survive_and_repeated_apply_is_noop(self):
        client = FakeClient()
        options = args(start_date="2020-01-01", finish_date="2020-02-01", apply=True)
        result = books.add_book(client, options)
        self.assertTrue(result["verified"])
        self.assertEqual(result["steps_completed"], 2)
        self.assertEqual(client.mark["shelf_type"], "complete")
        self.assertEqual(len(client.history), 2)
        self.assertTrue(books.verify_dates(client.history, books.reading_intent(options)))
        count = len(client.calls)
        second = books.add_book(client, options)
        self.assertEqual(second["outcome"], "already_matches")
        self.assertEqual(len(client.history), 2)
        self.assertFalse(any(kw.get("method") == "POST" for _, _, kw in client.calls[count:]))

    def test_read_without_dates_never_requests_history(self):
        client = FakeClient(mark=dict(MARK, shelf_type="wishlist"))
        result = books.add_book(client, args(read=True, apply=True))
        self.assertTrue(result["verified"])
        self.assertEqual(client.mark["shelf_type"], "complete")
        self.assertEqual(result["reading_dates"], {"start_date": None, "finish_date": None, "timezone": None})
        self.assertFalse(any(path.endswith("/logs") for _, path, _ in client.calls))
        post = next(kw["payload"] for _, _, kw in client.calls if kw.get("method") == "POST")
        self.assertNotIn("created_time", post)

    def test_read_start_only_no_guessed_finish_date(self):
        client = FakeClient()
        result = books.add_book(client, args(start_date="2020-01-01", read=True, apply=True))
        self.assertTrue(result["verified"])
        self.assertEqual(client.mark["shelf_type"], "complete")
        self.assertIsNone(result["reading_dates"]["finish_date"])
        self.assertNotIn("created_time", result["proposed_entry"])
        self.assertTrue(books.history_has(client.history, "progress", "2020-01-01", "America/Chicago"))

    def test_existing_read_content_and_finish_preserved_when_adding_start(self):
        existing = dict(MARK, created_time="2020-02-02T12:00:00Z")
        client = FakeClient(mark=existing)
        result = books.add_book(client, args(start_date="2020-01-01", read=True, apply=True))
        self.assertTrue(result["verified"])
        self.assertEqual(client.mark["created_time"], existing["created_time"])
        for key in ["rating_grade", "comment_text", "visibility"]:
            self.assertEqual(client.mark[key], existing[key])
        self.assertIn("Favorites", client.mark["tags"])
        self.assertIn(FakeClient.log_for_mark(existing), client.history)

    def test_supplied_finish_retimes_and_is_verified(self):
        client = FakeClient(mark=MARK)
        result = books.add_book(client, args(finish_date="2020-02-01", apply=True))
        self.assertTrue(result["verified"])
        self.assertEqual(client.mark["created_time"], "2020-02-01T00:00:00-06:00")
        self.assertTrue(books.history_has(client.history, "complete", "2020-02-01", "America/Chicago"))

    def test_same_local_day_preserves_existing_time(self):
        existing = dict(MARK, created_time="2020-02-01T23:30:00Z")
        client = FakeClient(mark=existing)
        result = books.add_book(client, args(finish_date="2020-02-01", apply=True))
        self.assertTrue(result["verified"])
        self.assertEqual(client.mark["created_time"], existing["created_time"])

    def test_partial_start_can_resume_without_duplicate_start(self):
        client = FakeClient(mark=dict(MARK, shelf_type="progress", created_time="2020-01-01T00:00:00-06:00"))
        result = books.add_book(client, args(start_date="2020-01-01", finish_date="2020-02-01", apply=True))
        self.assertTrue(result["verified"])
        self.assertEqual(result["steps_completed"], 1)
        self.assertEqual(len([r for r in client.history if r["shelf_type"] == "progress"]), 1)

    def test_history_failure_prevents_writes(self):
        client = FakeClient()
        real = client.request
        def request(service, path, **kw):
            if path.endswith("/logs"):
                return 404, {}, {}
            return real(service, path, **kw)
        with patch.object(client, "request", side_effect=request):
            with self.assertRaises(books.BookError):
                books.add_book(client, args(start_date="2020-01-01", apply=True))
        self.assert_no_writes(client)

    def test_missing_history_is_repaired_not_claimed_noop(self):
        existing = dict(MARK, created_time="2020-02-01T00:00:00-06:00")
        client = FakeClient(mark=existing)
        client.history = []
        result = books.add_book(client, args(finish_date="2020-02-01", apply=True, no_category_tags=True))
        self.assertTrue(result["written"])
        self.assertTrue(result["verified"])
        self.assertTrue(client.history)

    def test_first_stage_verification_failure_stops_second_write(self):
        client = FakeClient()
        real = client.request
        def request(service, path, **kw):
            if path.endswith("/logs"):
                return 200, {"data": [], "pages": 1}, {}
            return real(service, path, **kw)
        with patch.object(client, "request", side_effect=request):
            result = books.add_book(client, args(start_date="2020-01-01", finish_date="2020-02-01", apply=True))
        self.assertTrue(result["written"])
        self.assertFalse(result["verified"])
        self.assertEqual(result["steps_completed"], 1)
        self.assertEqual(client.mark["shelf_type"], "progress")

    def test_history_concurrent_edit_aborts_before_post(self):
        client = FakeClient()
        with patch.object(books, "get_history", side_effect=[[], [{"timestamp": "2020-01-01T00:00:00Z", "shelf_type": "progress"}]]):
            with self.assertRaisesRegex(books.BookError, "history changed"):
                books.add_book(client, args(start_date="2020-01-01", apply=True))
        self.assert_no_writes(client)

    def test_existing_start_finish_conflicts_fail_before_post(self):
        for existing, options in [
            (dict(MARK, shelf_type="progress", created_time="2020-03-01T12:00:00Z"), args(finish_date="2020-02-01", apply=True)),
            (MARK, args(start_date="2020-03-01", read=True, apply=True)),
        ]:
            client = FakeClient(mark=existing)
            with self.assertRaises(books.BookError):
                books.add_book(client, options)
            self.assert_no_writes(client)

    def test_history_pagination_and_malformed_timestamps(self):
        client = FakeClient()
        first = {"shelf_type": "progress", "timestamp": "2020-01-01T00:00:00Z"}
        second = {"shelf_type": "complete", "timestamp": "2020-02-01T00:00:00Z"}
        with patch.object(client, "request", side_effect=[(200, {"data": [first], "pages": 2}, {}), (200, {"data": [second], "pages": 2}, {})]) as request:
            self.assertEqual(books.get_history(client, "local_book"), [first, second])
            self.assertEqual(request.call_args.kwargs["params"]["page"], 2)
        for value in [None, "bad", "2020-01-01T00:00:00"]:
            with patch.object(client, "request", return_value=(200, {"data": [{"timestamp": value}], "pages": 1}, {})):
                with self.assertRaises(books.BookError):
                    books.get_history(client, "local_book")


if __name__ == "__main__":
    unittest.main()

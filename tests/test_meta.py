import base64
import hashlib
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import common
import fetch as fetch_mod
import report as report_mod
from common import FetchError

NOW = datetime(2026, 12, 31, 4, 0, tzinfo=timezone.utc)

PERIODS = [
    {"id": 775, "event_name": "Ladder",
     "start_ts": "2026-11-10T16:00:00+00:00", "end_ts": None},
    {"id": 776, "event_name": "Traditional_Ladder",
     "start_ts": "2026-11-10T16:00:00+00:00", "end_ts": None},
]
ARCHETYPES = [
    {"primary_tag_group_id": 176, "stats": {"all": {
        "avg_seconds": 439, "total_matches": 83818, "winrate": 55.64}}},
    {"primary_tag_group_id": 999, "stats": {"all": {
        "avg_seconds": 200, "total_matches": 500, "winrate": 50.0}}},
]
SITEMAP = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
    "<url><loc>https://example.invalid/constructed/standard/"
    "archetypes/176/azorius-control</loc></url></urlset>"
).encode()


def json_body(obj):
    return json.dumps(obj).encode()


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, headers):
        self.calls.append(url)
        status, headers_out, body = self.responses.pop(0)
        return status, headers_out, body


def ok(body, content_type="application/json"):
    return (200, {"content-type": content_type}, body)


def make_fetcher(transport):
    sleeps = []
    fetcher = common.Fetcher(transport=transport, sleep=sleeps.append,
                             clock=lambda: 0.0, wall=lambda: NOW)
    return fetcher, sleeps


def fetch_args(data_dir, **overrides):
    args = SimpleNamespace(event="Ladder", period=None, rank="ALL",
                           force=False, data_dir=str(data_dir))
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


class FetcherTest(unittest.TestCase):
    def test_202_retries_then_success(self):
        transport = FakeTransport([
            (202, {}, b""), (202, {}, b""), ok(b"[]")])
        fetcher, sleeps = make_fetcher(transport)
        status, _h, _b = fetcher.get("https://example.invalid/x")
        self.assertEqual(status, 200)
        self.assertEqual(len(transport.calls), 3)
        self.assertIn(15, sleeps)
        self.assertIn(30, sleeps)

    def test_202_attempt_limit(self):
        transport = FakeTransport([(202, {}, b"")] * 5)
        fetcher, _s = make_fetcher(transport)
        with self.assertRaises(FetchError):
            fetcher.get("https://example.invalid/x")
        self.assertEqual(len(transport.calls), 5)

    def test_403_and_429_stop_immediately(self):
        for status in (403, 429):
            transport = FakeTransport([(status, {}, b"")])
            fetcher, _s = make_fetcher(transport)
            with self.assertRaises(FetchError) as ctx:
                fetcher.get("https://example.invalid/x")
            self.assertEqual(ctx.exception.status, status)
            self.assertEqual(len(transport.calls), 1)

    def test_retry_after_longer_than_default(self):
        transport = FakeTransport([
            (202, {"retry-after": "90"}, b""), ok(b"[]")])
        fetcher, sleeps = make_fetcher(transport)
        fetcher.get("https://example.invalid/x")
        self.assertIn(90.0, sleeps)

    def test_retry_after_beyond_deadline_fails_without_waiting(self):
        transport = FakeTransport([
            (202, {"retry-after": "3600"}, b"")])
        fetcher, sleeps = make_fetcher(transport)
        with self.assertRaises(FetchError):
            fetcher.get("https://example.invalid/x")
        self.assertNotIn(3600.0, sleeps)

    def test_retry_after_http_date(self):
        wait = common.parse_retry_after(
            "Thu, 31 Dec 2026 04:01:00 GMT", now=NOW)
        self.assertEqual(wait, 60.0)


class ValidationTest(unittest.TestCase):
    def test_empty_and_broken_json_fail(self):
        with self.assertRaises(FetchError):
            common.parse_json_body(b"", {}, "x")
        with self.assertRaises(FetchError):
            common.parse_json_body(b"{broken", {}, "x")

    def test_archetypes_structure(self):
        with self.assertRaises(FetchError):
            common.validate_archetypes([])
        with self.assertRaises(FetchError):
            common.validate_archetypes([{"primary_tag_group_id": 1}])
        zero = [{"primary_tag_group_id": 1, "stats": {"all": {
            "avg_seconds": 1, "total_matches": 0, "winrate": 50.0}}}]
        with self.assertRaises(FetchError):
            common.validate_archetypes(zero)

    def test_unknown_fields_are_kept(self):
        data = [dict(ARCHETYPES[0], future_field={"x": 1})]
        self.assertEqual(common.validate_archetypes(data), data)

    def test_period_event_mismatch(self):
        with self.assertRaises(FetchError):
            common.select_period(PERIODS, "Ladder", 776)
        with self.assertRaises(FetchError):
            common.select_period(PERIODS, "Ladder", 12345)
        self.assertEqual(
            common.select_period(PERIODS, "Ladder", None)["id"], 775)

    def test_non_utf8_body_roundtrip_and_hash(self):
        body = '{"name": "caf\\u00e9"}'.encode("iso-8859-1").replace(
            b"\\u00e9", "é".encode("iso-8859-1"))
        headers = {"content-type": "application/json; charset=iso-8859-1"}
        data, charset, assumed = common.parse_json_body(body, headers, "x")
        self.assertEqual(data["name"], "café")
        self.assertFalse(assumed)
        record = common.make_response_record(200, headers, body, charset, assumed)
        restored = base64.b64decode(record["raw_body_base64"])
        self.assertEqual(restored, body)
        self.assertEqual(hashlib.sha256(body).hexdigest(), record["sha256"])

    def test_undecodable_body_fails(self):
        with self.assertRaises(FetchError):
            common.decode_body(b"\xff\xfe", {"content-type": "text/plain; charset=utf-8"})


class IntervalTest(unittest.TestCase):
    def test_wilson_known_value(self):
        low, high = common.wilson_interval(50, 100)
        self.assertAlmostEqual(low, 0.4038, places=3)
        self.assertAlmostEqual(high, 0.5962, places=3)

    def test_approx_interval_covers_candidates(self):
        result = common.approx_interval_from_rounded(Decimal("55.64"), 83818)
        self.assertIsNotNone(result)
        low, high, candidates = result
        self.assertGreater(candidates, 1)
        self.assertLess(low, 0.5564)
        self.assertGreater(high, 0.5564)

    def test_approx_interval_no_candidate(self):
        # 試合数3で勝率55.64%に丸まる勝数は存在しない
        self.assertIsNone(
            common.approx_interval_from_rounded(Decimal("55.64"), 3))


class FetchFlowTest(unittest.TestCase):
    def run_fetch(self, data_dir, responses, **overrides):
        transport = FakeTransport(responses)
        fetcher, _s = make_fetcher(transport)
        path, reused = fetch_mod.fetch_snapshot(
            fetch_args(data_dir, **overrides), fetcher=fetcher, now=NOW)
        return path, reused, transport

    def full_responses(self):
        return [ok(json_body(PERIODS)), ok(json_body(ARCHETYPES)),
                ok(SITEMAP, "text/xml")]

    def test_fetch_saves_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, reused, _t = self.run_fetch(tmp, self.full_responses())
            self.assertFalse(reused)
            snap = common.load_snapshot(path)
            self.assertEqual(snap["query"]["period_id"], 775)
            self.assertEqual(
                sorted(snap["responses"]),
                ["archetypes", "meta_periods", "sitemap"])
            self.assertIn("archetypes", snap["requests"])

    def test_refetch_within_six_hours_reuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _r, _t = self.run_fetch(tmp, self.full_responses())
            path2, reused, transport = self.run_fetch(
                tmp, [ok(json_body(PERIODS))])
            self.assertTrue(reused)
            self.assertEqual(path, path2)
            self.assertEqual(len(transport.calls), 1)

    def test_failure_keeps_existing_snapshot_and_records_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _r, _t = self.run_fetch(tmp, self.full_responses())
            before = Path(path).read_bytes()
            transport = FakeTransport([
                ok(json_body(PERIODS)), (403, {}, b"")])
            fetcher, _s = make_fetcher(transport)
            with self.assertRaises(FetchError):
                fetch_mod.fetch_snapshot(
                    fetch_args(tmp, force=True),
                    fetcher=fetcher, now=NOW + timedelta(hours=7))
            self.assertEqual(Path(path).read_bytes(), before)
            state = common.load_state(tmp)
            self.assertEqual(state["last_failure"]["status"], 403)
            # 失敗後6時間以内は抑止される
            with self.assertRaises(FetchError):
                fetch_mod.fetch_snapshot(
                    fetch_args(tmp), fetcher=fetcher,
                    now=NOW + timedelta(hours=8))

    def test_force_within_sixty_seconds_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.run_fetch(tmp, self.full_responses())
            transport = FakeTransport([])
            fetcher, _s = make_fetcher(transport)
            with self.assertRaises(FetchError):
                fetch_mod.fetch_snapshot(
                    fetch_args(tmp, force=True), fetcher=fetcher,
                    now=NOW + timedelta(seconds=30))
            self.assertEqual(transport.calls, [])

    def test_lock_blocks_concurrent_fetch(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, ".fetch.lock").write_text("")
            transport = FakeTransport([])
            fetcher, _s = make_fetcher(transport)
            with self.assertRaises(FetchError):
                fetch_mod.fetch_snapshot(
                    fetch_args(tmp), fetcher=fetcher, now=NOW)


class ReportTest(unittest.TestCase):
    def test_report_rows_and_notes(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeTransport([
                ok(json_body(PERIODS)), ok(json_body(ARCHETYPES)),
                ok(SITEMAP, "text/xml")])
            fetcher, _s = make_fetcher(transport)
            path, _r = fetch_mod.fetch_snapshot(
                fetch_args(tmp), fetcher=fetcher, now=NOW)
            report = report_mod.build_report(common.load_snapshot(path))
            self.assertEqual(report["total_matches"], 84318)
            first = report["rows"][0]
            self.assertEqual(first["name"], "Azorius Control")
            self.assertAlmostEqual(first["usage_percent"], 99.41, places=2)
            self.assertTrue(report["rows"][1]["reference_only"])
            text = report_mod.render_text(report, top=20, min_games=0)
            self.assertIn("取得できたアーキタイプ内での割合", text)
            self.assertIn("近似区間", text)


if __name__ == "__main__":
    unittest.main()


class ReviewFixTest(unittest.TestCase):
    def test_cooldown_survives_blocked_rerun(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeTransport([
                ok(json_body(PERIODS)), (403, {}, b"")])
            fetcher, _s = make_fetcher(transport)
            with self.assertRaises(FetchError):
                fetch_mod.fetch_snapshot(
                    fetch_args(tmp), fetcher=fetcher, now=NOW)
            for hours in (1, 2, 5):
                with self.assertRaises(FetchError):
                    fetch_mod.fetch_snapshot(
                        fetch_args(tmp), fetcher=fetcher,
                        now=NOW + timedelta(hours=hours))
            state = common.load_state(tmp)
            self.assertEqual(state["last_failure"]["status"], 403)

    def test_nan_and_infinity_rejected(self):
        for body in (b'[{"x": NaN}]', b'[{"x": Infinity}]'):
            with self.assertRaises(FetchError):
                common.parse_json_body(body, {}, "x")

    def test_bool_archetype_id_rejected(self):
        data = [{"primary_tag_group_id": True, "stats": {"all": {
            "avg_seconds": 1, "total_matches": 10, "winrate": 50.0}}}]
        with self.assertRaises(FetchError):
            common.validate_archetypes(data)

    def test_retry_after_non_ascii_digit(self):
        self.assertIsNone(common.parse_retry_after("²", now=NOW))

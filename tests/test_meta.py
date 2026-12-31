import base64
import contextlib
import io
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
import compare as compare_mod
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

    def __call__(self, url, headers, **kwargs):
        self.kwargs = kwargs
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



def fake_proxy_conn(request_error=None):
    """GETへ200応答を返すソケット代用品。"""
    response = (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Content-Length: 2\r\n\r\n[]")

    class FakeSock:
        def __init__(self):
            self.requests = 0
            self.sent = b""
            self._response = response

        def sendall(self, data):
            self.requests += 1
            self.sent += data
            if request_error:
                raise request_error

        def recv(self, _size):
            data, self._response = self._response, b""
            return data

        def settimeout(self, _t):
            pass

        def close(self):
            pass

    return FakeSock()


class ProxyAndDeadlineTest(unittest.TestCase):
    def run_transport(self, proxy, connect_side_effect=None):
        from unittest import mock
        calls = []

        def fake_connect(scheme, proxy_host, proxy_port, target_host,
                         target_port, tunnel_headers, timeout, **kwargs):
            calls.append((scheme, proxy_host, proxy_port,
                          target_host, target_port))
            if connect_side_effect:
                result = connect_side_effect(scheme)
                if isinstance(result, Exception):
                    raise result
                return result
            return fake_proxy_conn()

        with mock.patch.object(common.urllib.request, "getproxies",
                               return_value={"https": proxy}), \
                mock.patch.object(common.urllib.request, "proxy_bypass",
                                  return_value=False), \
                mock.patch.object(common, "_connect_via_proxy",
                                  side_effect=fake_connect):
            status, _h, _b = common.http_transport(
                "https://api.example.invalid/x", {"User-Agent": "test"})
        self.assertEqual(status, 200)
        return calls

    def test_http_proxy_scheme_used_first(self):
        calls = self.run_transport("http://proxy.example:8080")
        self.assertEqual(calls, [("http", "proxy.example", 8080,
                                  "api.example.invalid", 443)])

    def test_https_proxy_scheme_used_first(self):
        calls = self.run_transport("https://proxy.example:8443")
        self.assertEqual(calls[0][0], "https")
        self.assertEqual(calls[0][2], 8443)

    def test_unsupported_proxy_scheme_rejected(self):
        from unittest import mock
        with mock.patch.object(common.urllib.request, "getproxies",
                               return_value={"https": "socks5://proxy:1080"}), \
                mock.patch.object(common.urllib.request, "proxy_bypass",
                                  return_value=False):
            with self.assertRaises(FetchError):
                common.http_transport("https://api.example.invalid/x", {})

    def test_scheme_mismatch_falls_back_once_before_get(self):
        import http.client

        def side_effect(scheme):
            if scheme == "http":
                return common._SchemeMismatchError("closed")
            return fake_proxy_conn()

        calls = self.run_transport("http://proxy.example:8080", side_effect)
        self.assertEqual([c[0] for c in calls], ["http", "https"])

    def test_no_resend_after_get_sent(self):
        import http.client
        from unittest import mock
        calls = []
        conn = fake_proxy_conn(
            request_error=http.client.RemoteDisconnected("closed"))

        def fake_connect(scheme, *args, **kwargs):
            calls.append(scheme)
            return conn

        with mock.patch.object(common.urllib.request, "getproxies",
                               return_value={"https": "http://proxy:8080"}), \
                mock.patch.object(common.urllib.request, "proxy_bypass",
                                  return_value=False), \
                mock.patch.object(common, "_connect_via_proxy",
                                  side_effect=fake_connect):
            with self.assertRaises(FetchError):
                common.http_transport("https://api.example.invalid/x", {})
        self.assertEqual(calls, ["http"])  # 別方式で再送されない
        self.assertEqual(conn.requests, 1)

    def test_auth_failure_does_not_fall_back(self):
        def side_effect(scheme):
            return OSError("Tunnel connection failed: 407")

        from unittest import mock
        calls = []

        def fake_connect(scheme, *args, **kwargs):
            calls.append(scheme)
            raise side_effect(scheme)

        with mock.patch.object(common.urllib.request, "getproxies",
                               return_value={"https": "http://proxy:8080"}), \
                mock.patch.object(common.urllib.request, "proxy_bypass",
                                  return_value=False), \
                mock.patch.object(common, "_connect_via_proxy",
                                  side_effect=fake_connect):
            with self.assertRaises(FetchError):
                common.http_transport("https://api.example.invalid/x", {})
        self.assertEqual(calls, ["http"])

    def test_slow_body_aborted_at_deadline(self):
        from unittest import mock
        clock = [0.0]
        reads = [0]
        header = b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n"

        class SlowSock:
            def __init__(self):
                self._header = header

            def sendall(self, _data):
                pass

            def recv(self, _size):
                reads[0] += 1
                clock[0] += 100  # 読み取り間隔はタイムアウト未満でも進む
                if self._header:
                    data, self._header = self._header, b""
                    return data
                return b"x"

            def settimeout(self, _t):
                pass

            def close(self):
                pass

        with mock.patch.object(common, "_open_socket",
                               return_value=SlowSock()):
            with self.assertRaises(FetchError):
                common.http_transport(
                    "https://api.example.invalid/x", {},
                    deadline=600.0, clock=lambda: clock[0])
        self.assertLessEqual(reads[0], 8)  # 期限到達で読み込みが止まる

    def test_header_slow_drip_aborted_at_deadline(self):
        from unittest import mock
        clock = [0.0]

        class DripSock:
            def sendall(self, _data):
                pass

            def recv(self, _size):
                clock[0] += 100
                return b"X"  # ヘッダーが少量ずつ届き続ける

            def settimeout(self, _t):
                pass

            def close(self):
                pass

        with mock.patch.object(common, "_open_socket",
                               return_value=DripSock()):
            with self.assertRaises(FetchError):
                common.http_transport(
                    "https://api.example.invalid/x", {},
                    deadline=600.0, clock=lambda: clock[0])

    def test_chunked_body_decoded(self):
        from unittest import mock
        response = (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"
                    b"\r\n3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n")

        class ChunkSock:
            def __init__(self):
                self._data = response

            def sendall(self, _data):
                pass

            def recv(self, _size):
                data, self._data = self._data, b""
                return data

            def settimeout(self, _t):
                pass

            def close(self):
                pass

        with mock.patch.object(common, "_open_socket",
                               return_value=ChunkSock()):
            status, _h, body = common.http_transport(
                "https://api.example.invalid/x", {})
        self.assertEqual((status, body), (200, b"abcde"))

    def test_deadline_caps_timeouts_and_stops(self):
        clock = [0.0]

        def slow_transport(url, headers, connect_timeout, read_timeout,
                           **kwargs):
            self.assertLessEqual(connect_timeout, 600)
            self.assertLessEqual(read_timeout, 600)
            self.assertEqual(kwargs["deadline"], 600.0)
            clock[0] += 601  # リクエスト処理で全体上限を超える
            return 200, {}, b"[]"

        fetcher = common.Fetcher(
            transport=slow_transport, sleep=lambda s: None,
            clock=lambda: clock[0], wall=lambda: NOW)
        with self.assertRaises(FetchError):
            fetcher.get("https://example.invalid/x")

    def test_wait_then_deadline_check_before_next_request(self):
        clock = [0.0]
        calls = []

        def transport(url, headers, connect_timeout, read_timeout, **kwargs):
            calls.append(clock[0])
            clock[0] += 500
            return 202, {"retry-after": "90"}, b""

        def sleep(seconds):
            clock[0] += seconds

        fetcher = common.Fetcher(
            transport=transport, sleep=sleep,
            clock=lambda: clock[0], wall=lambda: NOW)
        with self.assertRaises(FetchError):
            fetcher.get("https://example.invalid/x")
        # 1回目(500秒)+待機90秒=590秒、2回目開始時点で残り10秒に制限され、
        # 処理で上限を超えたら止まる。3回目は開始されない。
        self.assertEqual(len(calls), 2)

    def test_cli_rejects_negative_values(self):
        parser = report_mod.build_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(["--top", "-1"])
        with self.assertRaises(SystemExit):
            parser.parse_args(["--min-games", "-5"])


class DeadlineStagesTest(unittest.TestCase):
    def test_deadline_already_exceeded_no_connect(self):
        from unittest import mock
        with mock.patch.object(common.urllib.request, "getproxies",
                               return_value={"https": "http://proxy:8080"}), \
                mock.patch.object(common.urllib.request, "proxy_bypass",
                                  return_value=False), \
                mock.patch.object(common, "_connect_via_proxy") as connect:
            with self.assertRaises(FetchError):
                common.http_transport(
                    "https://api.example.invalid/x", {},
                    deadline=100.0, clock=lambda: 200.0)
        connect.assert_not_called()

    def test_target_tls_failure_does_not_fall_back(self):
        # CONNECT成功後の取得先TLS失敗は _SchemeMismatchError にならず
        # そのまま失敗として伝わる
        from unittest import mock
        calls = []

        def fake_connect(scheme, *args, **kwargs):
            calls.append(scheme)
            raise OSError("target TLS handshake failed")

        with mock.patch.object(common.urllib.request, "getproxies",
                               return_value={"https": "http://proxy:8080"}), \
                mock.patch.object(common.urllib.request, "proxy_bypass",
                                  return_value=False), \
                mock.patch.object(common, "_connect_via_proxy",
                                  side_effect=fake_connect):
            with self.assertRaises(FetchError):
                common.http_transport("https://api.example.invalid/x", {})
        self.assertEqual(calls, ["http"])

    def test_real_response_read1_slow_stream(self):
        # 実際のHTTPResponseで、少量ずつ届く本文をread1で読む形を確認する
        import http.client
        import io
        clock = [0.0]

        class SlowStream(io.RawIOBase):
            def __init__(self):
                self.data = b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n"
                self.pos = 0

            def readable(self):
                return True

            def readinto(self, b):
                clock[0] += 10
                if self.pos < len(self.data):
                    chunk = self.data[self.pos:self.pos + 1]
                    self.pos += 1
                else:
                    chunk = b"x"
                b[:len(chunk)] = chunk
                return len(chunk)

        class FakeSock:
            def makefile(self, mode):
                return io.BufferedReader(SlowStream(), buffer_size=1)

            def settimeout(self, _t):
                pass

        resp = http.client.HTTPResponse(FakeSock())
        # ヘッダー読み込み自体も少量ずつ進むため、期限確認は本文側で行う
        resp.begin()
        reads = 0
        with self.assertRaises(FetchError):
            while True:
                if clock[0] >= 600:
                    raise FetchError("deadline")
                chunk = resp.read1(65536)
                reads += 1
                if not chunk:
                    break
        self.assertGreater(reads, 0)


class FallbackDistinctionTest(unittest.TestCase):
    def run_with_connect_error(self, error):
        from unittest import mock
        calls = []

        def fake_connect(scheme, *args, **kwargs):
            calls.append(scheme)
            raise error

        with mock.patch.object(common.urllib.request, "getproxies",
                               return_value={"https": "http://proxy:8080"}), \
                mock.patch.object(common.urllib.request, "proxy_bypass",
                                  return_value=False), \
                mock.patch.object(common, "_connect_via_proxy",
                                  side_effect=fake_connect):
            with self.assertRaises(FetchError):
                common.http_transport("https://api.example.invalid/x", {})
        return calls

    def test_dns_failure_no_fallback(self):
        import socket
        calls = self.run_with_connect_error(socket.gaierror("dns"))
        self.assertEqual(calls, ["http"])

    def test_connection_refused_no_fallback(self):
        calls = self.run_with_connect_error(ConnectionRefusedError("refused"))
        self.assertEqual(calls, ["http"])

    def test_timeout_no_fallback(self):
        calls = self.run_with_connect_error(TimeoutError("timeout"))
        self.assertEqual(calls, ["http"])


class FallbackDirectionTest(unittest.TestCase):
    def run_https_proxy(self, error):
        import ssl
        from unittest import mock
        calls = []

        def fake_connect(scheme, *args, **kwargs):
            calls.append((scheme, kwargs.get("url"), args))
            raise error

        with mock.patch.object(
                common.urllib.request, "getproxies",
                return_value={"https": "https://user:pass@proxy:8443"}), \
                mock.patch.object(common.urllib.request, "proxy_bypass",
                                  return_value=False), \
                mock.patch.object(common, "_connect_via_proxy",
                                  side_effect=fake_connect):
            with self.assertRaises(FetchError):
                common.http_transport("https://api.example.invalid/x", {})
        return calls

    def test_https_tls_error_no_downgrade(self):
        import ssl
        calls = self.run_https_proxy(ssl.SSLError("handshake failed"))
        self.assertEqual([c[0] for c in calls], ["https"])

    def test_https_cert_error_no_downgrade(self):
        import ssl
        calls = self.run_https_proxy(
            ssl.SSLCertVerificationError("cert verify failed"))
        self.assertEqual([c[0] for c in calls], ["https"])


class ProxyAuthAndLengthTest(unittest.TestCase):
    def test_http_proxy_with_credentials_uses_https_only(self):
        from unittest import mock
        calls = []

        def fake_connect(scheme, *args, **kwargs):
            calls.append(scheme)
            return fake_proxy_conn()

        with mock.patch.object(
                common.urllib.request, "getproxies",
                return_value={"https": "http://user:pass@proxy:8080"}), \
                mock.patch.object(common.urllib.request, "proxy_bypass",
                                  return_value=False), \
                mock.patch.object(common, "_connect_via_proxy",
                                  side_effect=fake_connect):
            status, _h, _b = common.http_transport(
                "https://api.example.invalid/x", {})
        self.assertEqual(status, 200)
        self.assertEqual(calls, ["https"])  # 平文CONNECTを試さない

    def test_plain_connect_sends_no_auth_header(self):
        # 実際の _connect_via_proxy とソケット送信を通す
        from unittest import mock
        sent = []

        class FakeSock:
            def __init__(self):
                self._data = b"HTTP/1.1 200 OK\r\n\r\n"

            def sendall(self, data):
                sent.append(data)

            def recv(self, _size):
                data, self._data = self._data, b""
                return data

            def settimeout(self, _t):
                pass

            def close(self):
                pass

        fake = FakeSock()
        context = mock.Mock()
        context.wrap_socket.return_value = fake
        with mock.patch.object(common.socket, "create_connection",
                               return_value=fake), \
                mock.patch.object(common.ssl, "create_default_context",
                                  return_value=context):
            common._connect_via_proxy(
                "http", "proxy", 8080, "api.example.invalid", 443,
                {}, 10.0)
        self.assertEqual(len(sent), 1)
        self.assertNotIn(b"Proxy-Authorization", sent[0])
        self.assertNotIn(b"pass", sent[0])

    def run_body(self, response):
        from unittest import mock

        class Sock:
            def __init__(self):
                self._data = response

            def sendall(self, _data):
                pass

            def recv(self, _size):
                data, self._data = self._data, b""
                return data

            def settimeout(self, _t):
                pass

            def close(self):
                pass

        with mock.patch.object(common, "_open_socket",
                               return_value=Sock()):
            return common.http_transport("https://api.example.invalid/x", {})

    def test_content_length_short_fails(self):
        with self.assertRaises(FetchError):
            self.run_body(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n"
                          b"\r\nabc")

    def test_content_length_excess_fails(self):
        with self.assertRaises(FetchError):
            self.run_body(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n"
                          b"\r\nabcde")

    def test_content_length_zero_and_exact_ok(self):
        status, _h, body = self.run_body(
            b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
        self.assertEqual((status, body), (200, b""))
        status, _h, body = self.run_body(
            b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\nabc")
        self.assertEqual((status, body), (200, b"abc"))


class PartialConnectResponseTest(unittest.TestCase):
    def connect_with_response(self, response):
        from unittest import mock

        class Sock:
            def __init__(self):
                self._data = response

            def sendall(self, _data):
                pass

            def recv(self, _size):
                data, self._data = self._data, b""
                return data

            def settimeout(self, _t):
                pass

            def close(self):
                pass

        with mock.patch.object(common.socket, "create_connection",
                               return_value=Sock()):
            return common._connect_via_proxy(
                "http", "proxy", 8080, "api.example.invalid", 443,
                {}, 10.0)

    def test_zero_byte_disconnect_is_scheme_mismatch(self):
        with self.assertRaises(common._SchemeMismatchError):
            self.connect_with_response(b"")

    def test_partial_status_line_is_not_scheme_mismatch(self):
        with self.assertRaises(FetchError):
            self.connect_with_response(b"HTTP/1.1 200")

    def test_partial_header_is_not_scheme_mismatch(self):
        with self.assertRaises(FetchError):
            self.connect_with_response(
                b"HTTP/1.1 200 OK\r\nProxy-Agent: x")


class Bo3AndPeriodTest(unittest.TestCase):
    """Bo3集計はプレミアム限定のため無料経路では取得しない。

    既存のBo3スナップショット表示と期間絞り込みは従来どおり使える。
    """

    def save_bo3_snapshot(self, tmp):
        snapshot = {
            "fetched_at": common.iso(NOW),
            "tool_version": common.TOOL_VERSION,
            "query": {"event": "Traditional_Ladder", "period_id": 776,
                      "period_start_ts": "2026-11-10T16:00:00+00:00",
                      "rank": "ALL", "decks": False,
                      "routes": ["archetypes", "meta_periods", "sitemap"]},
            "requests": {},
            "responses": {
                "archetypes": common.make_response_record(
                    200, {"content-type": "application/json"},
                    json_body(ARCHETYPES), "utf-8", True),
                "sitemap": common.make_response_record(
                    200, {"content-type": "text/xml"}, SITEMAP, "utf-8", True),
            },
        }
        return common.save_snapshot(tmp, snapshot)

    def test_bo3_fetch_stops_without_any_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            transport = FakeTransport([])
            fetcher, _s = make_fetcher(transport)
            with self.assertRaises(FetchError) as ctx:
                fetch_mod.fetch_snapshot(
                    fetch_args(data_dir, event="Traditional_Ladder"),
                    fetcher=fetcher, now=NOW)
            self.assertIn("プレミアム限定", str(ctx.exception))
            self.assertEqual(transport.calls, [])
            self.assertFalse(data_dir.exists())

    def test_bo3_fetch_with_period_also_stops_without_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeTransport([])
            fetcher, _s = make_fetcher(transport)
            with self.assertRaises(FetchError):
                fetch_mod.fetch_snapshot(
                    fetch_args(tmp, event="Traditional_Ladder", period=776),
                    fetcher=fetcher, now=NOW)
            self.assertEqual(transport.calls, [])

    def test_existing_bo3_snapshot_still_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            bo3 = self.save_bo3_snapshot(tmp)
            found = common.latest_snapshot(
                tmp, event="Traditional_Ladder", period_id=776)
            self.assertEqual(found, bo3)
            self.assertIsNone(common.latest_snapshot(
                tmp, event="Traditional_Ladder", period_id=775))
            report = report_mod.build_report(common.load_snapshot(bo3))
            self.assertEqual(report["event"], "Traditional_Ladder")
            self.assertEqual(report["period_id"], 776)

    def test_period_event_mismatch_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeTransport([ok(json_body(PERIODS))])
            fetcher, _s = make_fetcher(transport)
            with self.assertRaises(FetchError):
                fetch_mod.fetch_snapshot(
                    fetch_args(tmp, period=776),
                    fetcher=fetcher, now=NOW)
            self.assertEqual(len(transport.calls), 1)

    def test_unknown_period_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeTransport([ok(json_body(PERIODS))])
            fetcher, _s = make_fetcher(transport)
            with self.assertRaises(FetchError):
                fetch_mod.fetch_snapshot(
                    fetch_args(tmp, period=99999), fetcher=fetcher, now=NOW)

    def test_report_rejects_mismatched_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeTransport([
                ok(json_body(PERIODS)), ok(json_body(ARCHETYPES)),
                ok(SITEMAP, "text/xml")])
            fetcher, _s = make_fetcher(transport)
            bo1, _r = fetch_mod.fetch_snapshot(
                fetch_args(tmp), fetcher=fetcher, now=NOW)
            code = report_mod.main(
                ["--snapshot", str(bo1), "--event", "Traditional_Ladder"])
            self.assertEqual(code, 1)
            code = report_mod.main(
                ["--snapshot", str(bo1), "--period", "776"])
            self.assertEqual(code, 1)


class ProgressTest(unittest.TestCase):
    def test_progress_reports_routes_and_202_waits_in_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeTransport([
                ok(json_body(PERIODS)),
                (202, {}, b""), ok(json_body(ARCHETYPES)),
                ok(SITEMAP, "text/xml")])
            fetcher, sleeps = make_fetcher(transport)
            messages = []
            fetch_mod.fetch_snapshot(
                fetch_args(tmp), fetcher=fetcher, now=NOW,
                progress=messages.append)
            self.assertEqual(messages[0], "メタ期間一覧を取得中…")
            self.assertIn("アーキタイプ集計を取得中…", messages)
            wait_msgs = [m for m in messages if "HTTP 202" in m]
            self.assertEqual(len(wait_msgs), 1)
            self.assertIn("15秒", wait_msgs[0])
            self.assertIn("1/5回目", wait_msgs[0])
            self.assertIn("アーキタイプ集計を取得中…（2回目）", messages)
            self.assertEqual(messages[-1], "アーキタイプ名対応を取得中…")
            self.assertIn(15, sleeps)

    def test_progress_reports_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeTransport([
                ok(json_body(PERIODS)), ok(json_body(ARCHETYPES)),
                ok(SITEMAP, "text/xml")])
            fetcher, _s = make_fetcher(transport)
            fetch_mod.fetch_snapshot(fetch_args(tmp), fetcher=fetcher, now=NOW)
            transport2 = FakeTransport([ok(json_body(PERIODS))])
            fetcher2, _s = make_fetcher(transport2)
            messages = []
            _path, reused = fetch_mod.fetch_snapshot(
                fetch_args(tmp), fetcher=fetcher2, now=NOW,
                progress=messages.append)
            self.assertTrue(reused)
            self.assertIn(
                "6時間以内のスナップショットを再利用します", messages)


class ProgressSeparationTest(unittest.TestCase):
    def test_main_progress_goes_to_stderr_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                code = fetch_mod.main(
                    ["--event", "Traditional_Ladder", "--data-dir", tmp])
            self.assertEqual(code, 1)
            self.assertEqual(out.getvalue(), "")
            self.assertIn("プレミアム限定", err.getvalue())

    def test_bo3_stop_leaves_existing_state_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = {"conditions": {}, "last_request_at": None,
                     "last_failure": None}
            common.save_state(tmp, state)
            before = Path(tmp, "state.json").read_bytes()
            transport = FakeTransport([])
            fetcher, _s = make_fetcher(transport)
            with self.assertRaises(FetchError):
                fetch_mod.fetch_snapshot(
                    fetch_args(tmp, event="Traditional_Ladder"),
                    fetcher=fetcher, now=NOW)
            self.assertEqual(Path(tmp, "state.json").read_bytes(), before)
            self.assertFalse(Path(tmp, ".fetch.lock").exists())

    def test_progress_callback_failure_does_not_stop_fetch(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeTransport([
                ok(json_body(PERIODS)), ok(json_body(ARCHETYPES)),
                ok(SITEMAP, "text/xml")])
            fetcher, _s = make_fetcher(transport)

            def broken(_message):
                raise BrokenPipeError("stderr closed")

            path, reused = fetch_mod.fetch_snapshot(
                fetch_args(tmp), fetcher=fetcher, now=NOW, progress=broken)
            self.assertFalse(reused)
            self.assertTrue(Path(path).exists())
            self.assertIsNone(fetcher.progress)


class ReuseProgressGuardTest(unittest.TestCase):
    def test_reuse_progress_failure_does_not_stop_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeTransport([
                ok(json_body(PERIODS)), ok(json_body(ARCHETYPES)),
                ok(SITEMAP, "text/xml")])
            fetcher, _s = make_fetcher(transport)
            path, _r = fetch_mod.fetch_snapshot(
                fetch_args(tmp), fetcher=fetcher, now=NOW)
            for exc in (BrokenPipeError("stderr closed"),
                        ValueError("closed file")):
                transport2 = FakeTransport([ok(json_body(PERIODS))])
                fetcher2, _s = make_fetcher(transport2)

                def broken(_message, exc=exc):
                    raise exc

                path2, reused = fetch_mod.fetch_snapshot(
                    fetch_args(tmp), fetcher=fetcher2, now=NOW,
                    progress=broken)
                self.assertTrue(reused)
                self.assertEqual(path2, path)

    def test_bo3_stop_calls_no_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeTransport([])
            fetcher, _s = make_fetcher(transport)
            messages = []
            with self.assertRaises(FetchError):
                fetch_mod.fetch_snapshot(
                    fetch_args(tmp, event="Traditional_Ladder"),
                    fetcher=fetcher, now=NOW, progress=messages.append)
            self.assertEqual(messages, [])
            self.assertEqual(transport.calls, [])


class ProgressRestoreTest(unittest.TestCase):
    def test_lock_failure_restores_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, ".fetch.lock").write_text("")
            transport = FakeTransport([])
            fetcher, _s = make_fetcher(transport)
            original = lambda _m: None
            fetcher.progress = original
            with self.assertRaises(FetchError):
                fetch_mod.fetch_snapshot(
                    fetch_args(tmp), fetcher=fetcher, now=NOW,
                    progress=lambda _m: None)
            self.assertIs(fetcher.progress, original)
            self.assertEqual(transport.calls, [])

    def test_success_and_failure_restore_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeTransport([
                ok(json_body(PERIODS)), ok(json_body(ARCHETYPES)),
                ok(SITEMAP, "text/xml")])
            fetcher, _s = make_fetcher(transport)
            original = lambda _m: None
            fetcher.progress = original
            fetch_mod.fetch_snapshot(
                fetch_args(tmp), fetcher=fetcher, now=NOW,
                progress=lambda _m: None)
            self.assertIs(fetcher.progress, original)
            transport2 = FakeTransport([(403, {}, b"")])
            fetcher2, _s = make_fetcher(transport2)
            fetcher2.progress = original
            with self.assertRaises(FetchError):
                fetch_mod.fetch_snapshot(
                    fetch_args(tmp, force=True), fetcher=fetcher2,
                    now=NOW + timedelta(hours=7),
                    progress=lambda _m: None)
            self.assertIs(fetcher2.progress, original)


def make_snapshot(tmp, *, period_id=775, event="Ladder", rank="ALL",
                  fetched_at=NOW, archetypes=None,
                  period_start="2026-11-10T16:00:00+00:00"):
    snapshot = {
        "fetched_at": common.iso(fetched_at),
        "tool_version": common.TOOL_VERSION,
        "query": {"event": event, "period_id": period_id,
                  "period_start_ts": period_start, "rank": rank,
                  "decks": False, "routes": ["archetypes", "sitemap"]},
        "requests": {},
        "responses": {
            "archetypes": common.make_response_record(
                200, {"content-type": "application/json"},
                json_body(archetypes if archetypes is not None else ARCHETYPES),
                "utf-8", True),
            "sitemap": common.make_response_record(
                200, {"content-type": "text/xml"}, SITEMAP, "utf-8", True),
        },
    }
    return common.save_snapshot(tmp, snapshot)


def arch(aid, matches, winrate):
    return {"primary_tag_group_id": aid, "stats": {"all": {
        "avg_seconds": 300, "total_matches": matches, "winrate": winrate}}}


class CompareTest(unittest.TestCase):
    def compare(self, tmp, old_kw=None, new_kw=None):
        old_path = make_snapshot(tmp, **(old_kw or {}))
        new_path = make_snapshot(tmp, **(new_kw or {}))
        return compare_mod.build_comparison(
            common.load_snapshot(old_path), common.load_snapshot(new_path))

    def test_deltas_and_meta(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.compare(
                tmp,
                old_kw={"archetypes": [arch(176, 8000, 50.0),
                                       arch(999, 2000, 40.0)]},
                new_kw={"period_id": 800,
                        "period_start": "2026-12-20T16:00:00+00:00",
                        "fetched_at": NOW + timedelta(days=5),
                        "archetypes": [arch(176, 6000, 55.0),
                                       arch(999, 4000, 45.0)]})
            self.assertEqual(result["old"]["total_matches"], 10000)
            self.assertEqual(result["new"]["total_matches"], 10000)
            self.assertAlmostEqual(result["new"]["elapsed_days"], 15.5,
                                   places=1)
            row = result["rows"][0]
            self.assertEqual(row["archetype_id"], 176)
            self.assertEqual(row["status"], "continuing")
            self.assertAlmostEqual(row["usage_delta_points"], -20.0)
            self.assertAlmostEqual(row["winrate_delta_points"], 5.0)
            self.assertIn("取得タイミング", result["caution"])

    def test_new_and_gone_have_no_delta(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.compare(
                tmp,
                old_kw={"archetypes": [arch(176, 9000, 50.0),
                                       arch(555, 1000, 50.0)]},
                new_kw={"archetypes": [arch(176, 9000, 50.0),
                                       arch(777, 1000, 60.0)]})
            by_id = {r["archetype_id"]: r for r in result["rows"]}
            self.assertEqual(by_id[777]["status"], "new")
            self.assertIsNone(by_id[777]["old_usage_percent"])
            self.assertIsNone(by_id[777]["usage_delta_points"])
            self.assertEqual(by_id[555]["status"], "gone")
            self.assertIsNone(by_id[555]["new_winrate_percent"])
            self.assertIsNone(by_id[555]["winrate_delta_points"])
            self.assertEqual(result["rows"][-1]["archetype_id"], 555)

    def test_event_and_rank_mismatch_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FetchError):
                self.compare(tmp, new_kw={"event": "Traditional_Ladder",
                                          "period_id": 776})
            with self.assertRaises(FetchError):
                self.compare(tmp, new_kw={"rank": "DIAMOND"})

    def test_same_period_comparison_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.compare(
                tmp, new_kw={"fetched_at": NOW + timedelta(days=1)})
            self.assertEqual(result["old"]["period_id"],
                             result["new"]["period_id"])
            self.assertTrue(all(
                r["usage_delta_points"] == 0 for r in result["rows"]))

    def test_reference_mark_and_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.compare(tmp)
            text = compare_mod.render_text(result, 20)
            self.assertIn("分母（総試合数）", text)
            self.assertIn("開始から", text)
            self.assertIn("参考", text)  # 999 は500試合

    def test_main_by_period_and_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_snapshot(tmp, period_id=775)
            make_snapshot(tmp, period_id=800,
                          fetched_at=NOW + timedelta(days=1))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = compare_mod.main(
                    ["--data-dir", tmp, "--old-period", "775",
                     "--new-period", "800", "--json"])
            self.assertEqual(code, 0)
            parsed = json.loads(out.getvalue())
            self.assertEqual(parsed["new"]["period_id"], 800)
            code = compare_mod.main(
                ["--data-dir", tmp, "--old-period", "775",
                 "--new-period", "99999"])
            self.assertEqual(code, 1)

    def test_main_requires_two_snapshots(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = make_snapshot(tmp)
            self.assertEqual(compare_mod.main([str(path)]), 1)
            self.assertEqual(compare_mod.main([]), 1)


class CompareGuardTest(unittest.TestCase):
    def test_mixed_file_and_period_args_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = make_snapshot(tmp)
            code = compare_mod.main(
                [str(path), str(path), "--old-period", "775"])
            self.assertEqual(code, 1)

    def test_reversed_fetch_times_warn(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_path = make_snapshot(
                tmp, fetched_at=NOW + timedelta(days=2))
            new_path = make_snapshot(tmp, fetched_at=NOW)
            result = compare_mod.build_comparison(
                common.load_snapshot(old_path),
                common.load_snapshot(new_path))
            self.assertEqual(len(result["warnings"]), 1)
            self.assertIn("警告", compare_mod.render_text(result, 20))

    def test_name_falls_back_to_side_with_slug(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 新側スナップショットのサイトマップに176が無い形を作る
            snapshot = {
                "fetched_at": common.iso(NOW),
                "tool_version": common.TOOL_VERSION,
                "query": {"event": "Ladder", "period_id": 800,
                          "period_start_ts": "2026-12-20T16:00:00+00:00",
                          "rank": "ALL", "decks": False,
                          "routes": ["archetypes", "sitemap"]},
                "requests": {},
                "responses": {
                    "archetypes": common.make_response_record(
                        200, {"content-type": "application/json"},
                        json_body(ARCHETYPES), "utf-8", True),
                    "sitemap": common.make_response_record(
                        200, {"content-type": "text/xml"},
                        SITEMAP.replace(b"176/azorius-control",
                                        b"999/other-deck"),
                        "utf-8", True),
                },
            }
            new_path = common.save_snapshot(tmp, snapshot)
            old_path = make_snapshot(tmp)
            result = compare_mod.build_comparison(
                common.load_snapshot(old_path),
                common.load_snapshot(new_path))
            row = next(r for r in result["rows"]
                       if r["archetype_id"] == 176)
            self.assertEqual(row["name"], "Azorius Control")


class CompareIntervalTest(unittest.TestCase):
    def test_intervals_in_rows_and_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_path = make_snapshot(
                tmp, archetypes=[arch(176, 8000, 50.0),
                                 arch(555, 2000, 40.0)])
            new_path = make_snapshot(
                tmp, archetypes=[arch(176, 8000, 55.0),
                                 arch(777, 2000, 60.0)])
            result = compare_mod.build_comparison(
                common.load_snapshot(old_path),
                common.load_snapshot(new_path))
            by_id = {r["archetype_id"]: r for r in result["rows"]}
            for side in ("old_approx_interval_percent",
                         "new_approx_interval_percent"):
                interval = by_id[176][side]
                self.assertIsNotNone(interval)
                self.assertLess(interval[0], interval[1])
            self.assertIsNone(by_id[777]["old_approx_interval_percent"])
            self.assertIsNotNone(by_id[777]["new_approx_interval_percent"])
            self.assertIsNone(by_id[555]["new_approx_interval_percent"])
            text = compare_mod.render_text(result, 20)
            self.assertIn("旧近似区間", text)
            self.assertIn("新近似区間", text)
            self.assertIn("近似区間である", text)

    def test_duplicate_archetype_id_is_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            dup_path = make_snapshot(
                tmp, archetypes=[arch(176, 8000, 50.0),
                                 arch(176, 2000, 40.0)])
            ok_path = make_snapshot(tmp)
            with self.assertRaises(FetchError) as ctx:
                compare_mod.build_comparison(
                    common.load_snapshot(dup_path),
                    common.load_snapshot(ok_path))
            self.assertIn("重複", str(ctx.exception))
            self.assertIn("176", str(ctx.exception))
            with self.assertRaises(FetchError):
                common.validate_archetypes(
                    [arch(1, 100, 50.0), arch(1, 100, 50.0)])


def encode_deckstring(main, side=None, commanders=(), companions=()):
    """テスト用に V4 デッキ文字列を組み立てる（main/side は {id: 枚数}）。"""
    def varint(n):
        out = bytearray()
        while True:
            byte = n & 0x7F
            n >>= 7
            if n:
                out.append(byte | 0x80)
            else:
                out.append(byte)
                return bytes(out)

    def bucket(cards, qty):
        ids = sorted(i for i, q in cards.items()
                     if (q == qty if qty is not None else q not in (1, 2, 3, 4)))
        out = bytearray(varint(len(ids)))
        cum = 0
        for title_id in ids:
            if qty is None:
                out += varint(cards[title_id])
            out += varint(title_id - cum)
            cum = title_id
        return bytes(out)

    def board(cards):
        return b"".join(bucket(cards, q) for q in (1, 2, 3, 4, None))

    out = bytearray(b"\x00\x04")
    specials = [(i, 1) for i in commanders] + [(i, 2) for i in companions]
    specials.sort()
    out += varint(len(specials))
    cum = 0
    for title_id, mechanism in specials:
        out += varint(title_id - cum)
        out += varint(mechanism)
        cum = title_id
    out += varint(1) + board(main)
    if side:
        out += varint(2) + board(side)
    out += varint(0)
    return base64.urlsafe_b64encode(bytes(out)).decode().rstrip("=")


class DeckstringTest(unittest.TestCase):
    def test_round_trip_buckets_and_side(self):
        ds = encode_deckstring(
            {648: 21, 40935: 4, 810978: 3, 812316: 2, 812347: 1},
            side={1000: 2, 2000: 1})
        decoded = common.decode_deckstring(ds)
        self.assertEqual(decoded["main"],
                         {648: 21, 40935: 4, 810978: 3, 812316: 2,
                          812347: 1})
        self.assertEqual(decoded["side"], {1000: 2, 2000: 1})
        self.assertEqual(decoded["commanders"], [])

    def test_commander_and_companion(self):
        ds = encode_deckstring({648: 10}, commanders=[500],
                               companions=[700])
        decoded = common.decode_deckstring(ds)
        self.assertEqual(decoded["commanders"], [500])
        self.assertEqual(decoded["companions"], [700])

    def test_invalid_inputs_stop(self):
        for bad in ["", "!!!", base64.urlsafe_b64encode(b"\x01\x04\x00").decode()]:
            with self.assertRaises(FetchError):
                common.decode_deckstring(bad)

    def test_validate_decks_rejects_bad_rs(self):
        with self.assertRaises(FetchError):
            common.validate_decks(
                [{"ds": "x", "ptg": 1, "rs": {"p": [10, 11, 300]}}])
        with self.assertRaises(FetchError):
            common.validate_decks([])


class DecksFetchTest(unittest.TestCase):
    def test_fetch_decks_saves_subset_titles(self):
        import decks as decks_mod
        deck = {"ds": encode_deckstring({648: 21, 40935: 4}),
                "ptg": 304, "rs": {"p": [65, 34, 386]}, "ac": [], "cb": 1}
        titles = [{"id": 648, "text": "Plains"},
                  {"id": 40935, "text": "Ethereal Armor"},
                  {"id": 999999, "text": "Unused Card"}]
        transport = FakeTransport([
            ok(json_body(PERIODS)),
            ok(json_body(ARCHETYPES)),
            ok(json_body([deck])),
            ok(json_body(titles)),
            ok(SITEMAP, "text/xml"),
        ])
        fetcher = common.Fetcher(transport=transport,
                                 sleep=lambda _s: None,
                                 clock=lambda: 0.0)
        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(event="Ladder", period=None, rank="ALL",
                                   decks=True, force=False, data_dir=tmp)
            path, reused = fetch_mod.fetch_snapshot(
                args, fetcher=fetcher, now=NOW)
            self.assertFalse(reused)
            self.assertIn("BRONZE_TO_PLATINUM", transport.calls[2])
            snapshot = common.load_snapshot(path)
            self.assertTrue(snapshot["query"]["decks"])
            self.assertEqual(snapshot["query"]["decks_rank"],
                             "BRONZE_TO_PLATINUM")
            saved_titles = json.loads(
                snapshot["responses"]["titles"]["_body"].decode())
            self.assertEqual(saved_titles,
                             {"648": "Plains", "40935": "Ethereal Armor"})
            report = decks_mod.build_adoption(snapshot)
            self.assertEqual(report["deck_count"], 1)
            self.assertEqual(report["total_matches"], 65)
            plains = [c for c in report["cards"]
                      if c["name_en"] == "Plains"][0]
            self.assertEqual(plains["adoption_by_decks_percent"], 100.0)
            self.assertEqual(plains["avg_copies_when_included"], 21.0)


class AdoptionTest(unittest.TestCase):
    def make_decks_snapshot(self, tmp):
        import decks as decks_mod
        entries = [
            {"ds": encode_deckstring({648: 20, 100: 4}), "ptg": 304,
             "rs": {"p": [90, 50, 300]}, "ac": [], "cb": 1},
            {"ds": encode_deckstring({648: 22, 200: 4}), "ptg": 176,
             "rs": {"g": [10, 5, 300]}, "ac": [], "cb": 3},
        ]
        snapshot = {
            "fetched_at": common.iso(NOW),
            "query": {"event": "Ladder", "period_id": 775, "rank": "ALL",
                      "decks": True, "decks_rank": "BRONZE_TO_PLATINUM"},
            "responses": {
                "decks": {"_body": json_body(entries)},
                "titles": {"_body": json_body(
                    {"648": "Plains", "100": "Card A"})},
                "sitemap": {"_body": SITEMAP},
            },
        }
        return decks_mod, snapshot

    def test_weighted_and_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            decks_mod, snapshot = self.make_decks_snapshot(tmp)
            report = decks_mod.build_adoption(snapshot)
            plains = [c for c in report["cards"]
                      if c["name_en"] == "Plains"][0]
            self.assertEqual(plains["adoption_by_decks_percent"], 100.0)
            card_a = [c for c in report["cards"]
                      if c["name_en"] == "Card A"][0]
            self.assertEqual(card_a["adoption_by_decks_percent"], 50.0)
            self.assertEqual(card_a["adoption_by_matches_percent"], 90.0)
            self.assertEqual(report["unknown_title_ids"], [200])

    def test_archetype_filter_by_slug(self):
        with tempfile.TemporaryDirectory() as tmp:
            decks_mod, snapshot = self.make_decks_snapshot(tmp)
            report = decks_mod.build_adoption(snapshot, "azorius-control")
            self.assertEqual(report["deck_count"], 1)
            with self.assertRaises(FetchError):
                decks_mod.build_adoption(snapshot, "no-such-archetype")


class DeckstringTerminatorTest(unittest.TestCase):
    def test_missing_terminator_is_error(self):
        ds = encode_deckstring({648: 21, 40935: 4})
        raw = base64.urlsafe_b64decode(ds + "=" * (-len(ds) % 4))
        self.assertEqual(raw[-1], 0)
        truncated = base64.urlsafe_b64encode(raw[:-1]).decode().rstrip("=")
        with self.assertRaises(FetchError):
            common.decode_deckstring(truncated)

    def test_truncated_mid_board_is_error(self):
        ds = encode_deckstring({648: 21, 40935: 4, 810978: 3})
        raw = base64.urlsafe_b64decode(ds + "=" * (-len(ds) % 4))
        for cut in range(5, len(raw)):
            truncated = base64.urlsafe_b64encode(
                raw[:cut]).decode().rstrip("=")
            with self.assertRaises(FetchError, msg=f"cut={cut}"):
                common.decode_deckstring(truncated)

    def test_real_sample_fixed(self):
        # 2026-12-31に取得した実データ1件（Mono White Auras）。
        # 期待値は情報源のデッキページ表示と突き合わせて確認した。
        ds = "AAQAAQAAAaDqQQnnvwL7_y66Ch8EJ-nrDrGwA90SARWIBQA"
        decoded = common.decode_deckstring(ds)
        self.assertEqual(decoded["commanders"], [])
        self.assertEqual(decoded["companions"], [])
        self.assertEqual(decoded["side"], {})
        self.assertEqual(decoded["main"], {
            648: 21, 40935: 4, 810978: 4, 812316: 4, 812347: 4,
            812351: 4, 812390: 4, 1055567: 4, 1078560: 3,
            1110912: 4, 1113309: 4,
        })


class RankBandTest(unittest.TestCase):
    def test_platinum_only_filter_and_weight(self):
        import decks as decks_mod
        entries = [
            {"ds": encode_deckstring({648: 20, 100: 4}), "ptg": 304,
             "rs": {"p": [80, 40, 300], "g": [20, 15, 300]},
             "ac": [], "cb": 1},
            {"ds": encode_deckstring({648: 22, 200: 4}), "ptg": 304,
             "rs": {"g": [50, 30, 300]}, "ac": [], "cb": 1},
        ]
        snapshot = {
            "fetched_at": common.iso(NOW),
            "query": {"event": "Ladder", "period_id": 775,
                      "decks_rank": "BRONZE_TO_PLATINUM"},
            "responses": {
                "decks": {"_body": json_body(entries)},
                "titles": {"_body": json_body({"648": "Plains"})},
            },
        }
        report = decks_mod.build_adoption(snapshot, rank_band="p")
        self.assertEqual(report["deck_count"], 1)
        self.assertEqual(report["total_matches"], 80)
        self.assertEqual(report["total_wins"], 40)
        self.assertEqual(report["rank_band"], "p")
        with self.assertRaises(FetchError):
            decks_mod.build_adoption(snapshot, rank_band="b")


class RankBandWeightedTest(unittest.TestCase):
    def test_weighted_adoption_uses_only_band_matches(self):
        import decks as decks_mod
        entries = [
            {"ds": encode_deckstring({648: 20, 100: 4}), "ptg": 304,
             "rs": {"p": [80, 40, 300], "g": [1000, 900, 300]},
             "ac": [], "cb": 1},
            {"ds": encode_deckstring({648: 22}), "ptg": 304,
             "rs": {"p": [20, 10, 300], "g": [1000, 100, 300]},
             "ac": [], "cb": 1},
        ]
        snapshot = {
            "fetched_at": common.iso(NOW),
            "query": {"event": "Ladder", "period_id": 775,
                      "decks_rank": "BRONZE_TO_PLATINUM"},
            "responses": {
                "decks": {"_body": json_body(entries)},
                "titles": {"_body": json_body(
                    {"648": "Plains", "100": "Card A"})},
            },
        }
        report = decks_mod.build_adoption(snapshot, rank_band="p")
        card_a = [c for c in report["cards"]
                  if c["name_en"] == "Card A"][0]
        self.assertEqual(card_a["adoption_by_matches_percent"], 80.0)
        self.assertEqual(card_a["adoption_by_decks_percent"], 50.0)
        text = decks_mod.render_text(report, 10, {})
        self.assertIn("ランク帯 Platinum", text)

"""取得・保存・解析の共通部品。

仕様はリポジトリ直下の SPEC.md を正本とする。
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import math
import os
import socket
import ssl
import re
import select
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime
from fractions import Fraction
from pathlib import Path

TOOL_NAME = "mtga-meta-analyzer"
TOOL_VERSION = "0.1.0"
EVENTS = ("Ladder", "Traditional_Ladder")
# 無料経路では集計が返らない（プレミアム限定）イベント
PREMIUM_ONLY_EVENTS = ("Traditional_Ladder",)

META_PERIODS_URL = "https://api.mtga.untapped.gg/api/v1/meta-periods/active"
ARCHETYPES_URL = (
    "https://api.mtga.untapped.gg/api/v1/analytics/query/"
    "archetypes_by_event_scope_and_rank_v2/free"
)
SITEMAP_URL = "https://mtga.untapped.gg/sitemap/constructed-archetypes.xml"
DECKS_URL = (
    "https://api.mtga.untapped.gg/api/v1/analytics/query/"
    "decks_by_event_scope_and_rank_v2/free"
)
TITLES_URL = "https://mtgajson.untapped.gg/v1/latest/loc_en.json"
# デッキリストの無料範囲。ALL では202が返り続け、上位ランク帯は
# プレミアム限定フィルターのため無料経路に指定値が無い（2026-12-31実測）。
DECKS_RANK = "BRONZE_TO_PLATINUM"

REFETCH_INTERVAL = timedelta(hours=6)
FORCE_MIN_INTERVAL = timedelta(seconds=60)
FAILURE_COOLDOWN = timedelta(hours=6)
REQUEST_MIN_INTERVAL = 2.0
CONNECT_TIMEOUT = 10.0
READ_TIMEOUT = 30.0
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
MAX_202_ATTEMPTS = 5
WAITS_202 = (15, 30, 60, 120)
OVERALL_DEADLINE = 600.0


class FetchError(Exception):
    """取得を止めて利用者へ報告すべき失敗。"""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def user_agent():
    ua = f"{TOOL_NAME}/{TOOL_VERSION}"
    contact = os.environ.get("MTGA_META_CONTACT", "").strip()
    if contact:
        ua += f" (+{contact})"
    return ua


def utcnow():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_iso(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


# --- 通信層（差し替え可能） ---

class _SchemeMismatchError(Exception):
    """プロキシのスキーム不一致の根拠がある接続失敗（フォールバック可）。

    根拠になるのは、平文CONNECTへの応答が一切無いままの切断だけである。
    フォールバックは http から https への方向だけを許し、https から
    http への降格はしない（認証情報を平文で送らないため）。
    DNS解決失敗、接続拒否、通常のタイムアウト、TLSハンドシェイク
    失敗などは含めない。
    """


def _remaining(deadline, clock, url):
    if deadline is None:
        return None
    remaining = deadline - clock()
    if remaining <= 0:
        raise FetchError(
            f"全体上限（10分）に達したため通信を中止します: {url}")
    return remaining


def _recv_some(sock, deadline, clock, url, read_timeout, last_data):
    """期限と無通信タイムアウトを確認しながら1回分だけ受信する。"""
    while True:
        remaining = _remaining(deadline, clock, url)
        idle_left = read_timeout - (clock() - last_data[0])
        if idle_left <= 0:
            raise FetchError(f"読み取りタイムアウト: {url}")
        wait = min(idle_left, 1.0)
        if remaining is not None:
            wait = min(wait, remaining)
        # SSLSocketのrecvをタイムアウトで中断すると復号済みデータを
        # 失うことがあるため、待機はselectで行い、recv自体の
        # タイムアウトは残り時間と無通信上限の小さい方にする
        pending = sock.pending() if isinstance(sock, ssl.SSLSocket) else 0
        if not pending:
            try:
                ready, _w, _x = select.select([sock], [], [], wait)
            except (OSError, ValueError, TypeError):
                ready = [sock]
            if not ready:
                continue  # 期限・無通信の確認へ戻る
        recv_timeout = idle_left
        if remaining is not None:
            recv_timeout = min(recv_timeout, remaining)
        sock.settimeout(recv_timeout)
        data = sock.recv(65536)
        if data:
            last_data[0] = clock()
        return data


def _read_headers(sock, deadline, clock, url, read_timeout):
    """応答ヘッダーを期限確認しながら読む。

    戻り値は (ステータス, ヘッダー辞書, ヘッダー直後の余りバイト列)。
    少量ずつデータが届き続けても、絶対期限で中止できる。
    """
    buffer = b""
    last_data = [clock()]
    while b"\r\n\r\n" not in buffer:
        if len(buffer) > 65536:
            raise FetchError(f"応答ヘッダーが大きすぎます: {url}")
        try:
            data = _recv_some(sock, deadline, clock, url, read_timeout,
                              last_data)
        except (ConnectionResetError, BrokenPipeError) as exc:
            if buffer:
                raise FetchError(
                    f"応答ヘッダーを一部受信した後に切断されました: {url}"
                ) from exc
            raise http.client.RemoteDisconnected(
                "応答を一切受け取る前に切断されました") from exc
        if not data:
            if buffer:
                raise FetchError(
                    f"応答ヘッダーを一部受信した後に切断されました: {url}")
            raise http.client.RemoteDisconnected(
                "応答を一切受け取る前に切断されました")
        buffer += data
    head, rest = buffer.split(b"\r\n\r\n", 1)
    lines = head.decode("iso-8859-1").split("\r\n")
    status_parts = lines[0].split(" ", 2)
    if len(status_parts) < 2 or not status_parts[1].isdigit():
        raise FetchError(f"応答ステータス行を解釈できません: {url}")
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            key, value = line.split(":", 1)
            headers[key.strip().lower()] = value.strip()
    return int(status_parts[1]), headers, rest


def _decode_chunked(data, url):
    out = []
    pos = 0
    while True:
        line_end = data.find(b"\r\n", pos)
        if line_end < 0:
            raise FetchError(f"chunked応答が途中で終わっています: {url}")
        size_text = data[pos:line_end].split(b";", 1)[0].strip()
        try:
            size = int(size_text, 16)
        except ValueError:
            raise FetchError(f"chunked応答のサイズを解釈できません: {url}")
        pos = line_end + 2
        if size == 0:
            return b"".join(out)
        out.append(data[pos:pos + size])
        if len(out[-1]) < size:
            raise FetchError(f"chunked応答が途中で終わっています: {url}")
        pos += size + 2  # チャンク本体と末尾CRLF


def _read_body(sock, headers, prefix, deadline, clock, url, read_timeout):
    chunks = [prefix]
    total = len(prefix)
    last_data = [clock()]
    length = headers.get("content-length")
    expected = int(length) if length and length.isdigit() else None
    if expected is not None and expected > MAX_RESPONSE_BYTES:
        raise FetchError(
            f"応答本文が上限 {MAX_RESPONSE_BYTES} バイトを超えました: {url}")
    if expected is not None and total > expected:
        raise FetchError(
            f"応答本文がContent-Length（{expected}バイト）を超えています: {url}")
    while expected is None or total < expected:
        data = _recv_some(sock, deadline, clock, url, read_timeout, last_data)
        if not data:
            break
        chunks.append(data)
        total += len(data)
        if expected is not None and total > expected:
            raise FetchError(
                f"応答本文がContent-Length（{expected}バイト）を"
                f"超えています: {url}")
        if total > MAX_RESPONSE_BYTES:
            raise FetchError(
                f"応答本文が上限 {MAX_RESPONSE_BYTES} バイトを超えました: {url}")
    body = b"".join(chunks)
    if expected is not None and len(body) != expected:
        raise FetchError(
            f"応答本文がContent-Length（{expected}バイト）と"
            f"一致しません（{len(body)}バイト受信）: {url}")
    if "chunked" in headers.get("transfer-encoding", "").lower():
        body = _decode_chunked(body, url)
    return body


def _connect_via_proxy(scheme, proxy_host, proxy_port, target_host,
                       target_port, tunnel_headers, timeout,
                       deadline=None, clock=time.monotonic, url=""):
    """CONNECTトンネルを確立し、取得先とのTLS接続済みソケットを返す。

    scheme はプロキシ自体への接続方式。http なら平文でCONNECTし、
    https ならプロキシとTLSを張ってからCONNECTする。どちらの場合も
    トンネル内では取得先とTLSを張る。GETはまだ送信していない。
    """
    def stage_timeout():
        remaining = _remaining(deadline, clock, url)
        return timeout if remaining is None else min(timeout, remaining)

    # DNS解決失敗・接続拒否・タイムアウトはスキームと無関係なので
    # フォールバック対象にしない（そのまま伝播させる）
    sock = socket.create_connection((proxy_host, proxy_port),
                                    timeout=stage_timeout())
    try:
        context = ssl.create_default_context()
        if scheme == "https":
            sock.settimeout(stage_timeout())
            try:
                sock = context.wrap_socket(sock, server_hostname=proxy_host)
            except ssl.SSLError:
                # TLS失敗を理由に平文へ降格させない
                raise
        lines = [f"CONNECT {target_host}:{target_port} HTTP/1.1",
                 f"Host: {target_host}:{target_port}"]
        lines += [f"{k}: {v}" for k, v in tunnel_headers.items()]
        sock.settimeout(stage_timeout())
        try:
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
            status, _headers, rest = _read_headers(
                sock, deadline, clock, url, timeout)
        except (http.client.RemoteDisconnected, ConnectionResetError,
                BrokenPipeError) as exc:
            # 応答が一切無い切断は、TLSを要求するプロキシへ平文で
            # 話しかけた場合の現れ方であり、不一致の根拠になる
            raise _SchemeMismatchError(str(exc)) from exc
        if status != 200:
            raise OSError(f"Tunnel connection failed: {status}")
        if rest:
            raise FetchError(f"CONNECT応答の後に余分なデータがあります: {url}")
        sock.settimeout(stage_timeout())
        sock = context.wrap_socket(sock, server_hostname=target_host)
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise
    return sock


def _open_socket(url, connect_timeout, deadline, clock):
    """取得先とのTLS接続済みソケットを返す（GET未送信）。"""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https":
        raise FetchError(f"https以外のURLは取得しません: {url}")
    proxy = urllib.request.getproxies().get("https")
    if proxy and not urllib.request.proxy_bypass(parts.hostname):
        proxy_parts = urllib.parse.urlsplit(proxy)
        if proxy_parts.scheme not in ("http", "https") \
                or not proxy_parts.hostname:
            raise FetchError(
                "未対応のプロキシURLです（http/https形式のみ）: "
                + proxy_parts.scheme + "://...")
        default_port = 80 if proxy_parts.scheme == "http" else 443
        tunnel_headers = {}
        if proxy_parts.username:
            credentials = urllib.parse.unquote(proxy_parts.username)
            if proxy_parts.password:
                credentials += ":" + urllib.parse.unquote(proxy_parts.password)
            tunnel_headers["Proxy-Authorization"] = "Basic " + base64.b64encode(
                credentials.encode()).decode("ascii")
        # フォールバックは http -> https の方向だけ。https表記では
        # TLS失敗時に平文へ降格させず、そのまま停止する。
        # 認証情報がある場合は平文CONNECTを一切試さず、https方式
        # だけを使う（http表記で実態がTLSのプロキシの救済にもなる）。
        if proxy_parts.scheme == "https" or tunnel_headers:
            schemes = ["https"]
        else:
            schemes = ["http", "https"]
        last_error = None
        for scheme in schemes:
            remaining = _remaining(deadline, clock, url)
            attempt_timeout = (connect_timeout if remaining is None
                               else min(connect_timeout, remaining))
            try:
                return _connect_via_proxy(
                    scheme, proxy_parts.hostname,
                    proxy_parts.port or default_port,
                    parts.hostname, parts.port or 443,
                    tunnel_headers, attempt_timeout,
                    deadline=deadline, clock=clock, url=url)
            except _SchemeMismatchError as exc:
                last_error = exc
            except FetchError:
                raise
            except (OSError, http.client.HTTPException) as exc:
                raise FetchError(
                    f"通信に失敗しました: {url} ({exc})") from exc
        raise FetchError(f"通信に失敗しました: {url} ({last_error})")
    remaining = _remaining(deadline, clock, url)
    timeout = (connect_timeout if remaining is None
               else min(connect_timeout, remaining))
    try:
        sock = socket.create_connection((parts.hostname, parts.port or 443),
                                        timeout=timeout)
        sock.settimeout(timeout)
        return ssl.create_default_context().wrap_socket(
            sock, server_hostname=parts.hostname)
    except (OSError, http.client.HTTPException) as exc:
        raise FetchError(f"通信に失敗しました: {url} ({exc})") from exc


def http_transport(url, headers, connect_timeout=CONNECT_TIMEOUT,
                   read_timeout=READ_TIMEOUT, deadline=None,
                   clock=time.monotonic):
    """1回のGET。戻り値は (status, headers辞書, bodyバイト列)。

    ヘッダー名は小文字化する。本文は上限を超えたら打ち切って失敗にする。
    プロキシは環境変数に従い、プロキシURLのスキームで接続方式を切り替える。
    deadline（clockと同じ単調時計の絶対期限）があれば、接続・CONNECT・
    応答ヘッダー・本文の各段階で確認し、到達時点で中止する。
    TLSハンドシェイク中だけは処理中に期限を再確認できないため、
    開始前に残り時間以下へタイムアウトを制限し、終了後に再確認する。
    """
    parts = urllib.parse.urlsplit(url)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    sock = _open_socket(url, connect_timeout, deadline, clock)
    try:
        _remaining(deadline, clock, url)
        lines = [f"GET {path} HTTP/1.1", f"Host: {parts.hostname}",
                 "Connection: close"]
        lines += [f"{k}: {v}" for k, v in headers.items()]
        remaining = _remaining(deadline, clock, url)
        sock.settimeout(read_timeout if remaining is None
                        else min(read_timeout, remaining))
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        status, resp_headers, rest = _read_headers(
            sock, deadline, clock, url, read_timeout)
        body = _read_body(sock, resp_headers, rest, deadline, clock, url,
                          read_timeout)
        _remaining(deadline, clock, url)
        return status, resp_headers, body
    except FetchError:
        raise
    except (OSError, http.client.HTTPException) as exc:
        raise FetchError(f"通信に失敗しました: {url} ({exc})") from exc
    finally:
        sock.close()


def parse_retry_after(value, now=None):
    """Retry-After（秒数またはHTTP-date）を待ち秒数へ変換する。"""
    if value is None:
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    now = now or utcnow()
    return max(0.0, (when - now).total_seconds())


class Fetcher:
    """直列・間隔・202再試行・全体上限を守って取得する。"""

    def __init__(self, transport=http_transport, sleep=time.sleep,
                 clock=time.monotonic, wall=utcnow, progress=None):
        self.transport = transport
        self.sleep = sleep
        self.clock = clock
        self.wall = wall
        self.progress = progress
        self.deadline = None
        self.last_request_at = None

    def report_progress(self, message):
        # 進捗表示の失敗（標準エラーの切断など）で取得を止めない
        if self.progress is not None:
            try:
                self.progress(message)
            except (OSError, ValueError):
                pass

    def _wait_interval(self):
        if self.last_request_at is None:
            return
        elapsed = self.clock() - self.last_request_at
        if elapsed < REQUEST_MIN_INTERVAL:
            self.sleep(REQUEST_MIN_INTERVAL - elapsed)

    def get(self, url, label=None):
        """200の応答を (status, headers, body) で返す。

        202は上限付きで再試行し、403・429とその他のエラーは即停止する。
        label があれば進捗表示に使う表示名になる（無ければ表示しない）。
        """
        if self.deadline is None:
            self.deadline = self.clock() + OVERALL_DEADLINE
        headers = {"User-Agent": user_agent(), "Accept": "application/json, text/xml"}
        for attempt in range(1, MAX_202_ATTEMPTS + 1):
            self._wait_interval()
            remaining = self.deadline - self.clock()
            if remaining <= 0:
                raise FetchError(
                    "全体上限（10分）を超えたため止めます: " + url)
            self.last_request_at = self.clock()
            if label:
                suffix = f"（{attempt}回目）" if attempt > 1 else ""
                self.report_progress(f"{label}を取得中…{suffix}")
            status, resp_headers, body = self.transport(
                url, headers,
                connect_timeout=min(CONNECT_TIMEOUT, remaining),
                read_timeout=min(READ_TIMEOUT, remaining),
                deadline=self.deadline,
                clock=self.clock,
            )
            if self.clock() > self.deadline:
                raise FetchError(
                    "リクエスト処理を含めて全体上限（10分）を"
                    "超えたため止めます: " + url)
            if status == 200:
                return status, resp_headers, body
            if status in (403, 429):
                raise FetchError(
                    f"HTTP {status} のため取得を止めます。再試行はしません: {url}",
                    status=status,
                )
            if status != 202:
                raise FetchError(f"HTTP {status} で取得に失敗しました: {url}",
                                 status=status)
            if attempt == MAX_202_ATTEMPTS:
                raise FetchError(
                    f"HTTP 202 が {MAX_202_ATTEMPTS} 回続いたため止めます: {url}",
                    status=202,
                )
            wait = WAITS_202[attempt - 1]
            retry_after = parse_retry_after(resp_headers.get("retry-after"),
                                            now=self.wall())
            if retry_after is not None and retry_after > wait:
                wait = retry_after
            if self.clock() + wait > self.deadline:
                raise FetchError(
                    "待ち時間が全体上限（10分）を超えるため止めます: " + url,
                    status=202,
                )
            if label:
                self.report_progress(
                    f"{label}: HTTP 202 のため{wait:g}秒待って"
                    f"再試行します（{attempt}/{MAX_202_ATTEMPTS}回目）")
            self.sleep(wait)
        raise AssertionError("unreachable")


# --- 応答の検証と解析 ---

def decode_body(body, headers):
    """文字コードを記録しつつ本文を文字列化する。

    戻り値は (文字列, 文字コード, 推定かどうか)。
    """
    content_type = headers.get("content-type", "")
    charset = None
    for part in content_type.split(";")[1:]:
        part = part.strip()
        if part.lower().startswith("charset="):
            charset = part.split("=", 1)[1].strip().strip('"')
    assumed = charset is None
    charset = charset or "utf-8"
    try:
        return body.decode(charset), charset, assumed
    except (UnicodeDecodeError, LookupError) as exc:
        raise FetchError(f"応答を文字コード {charset} で読めませんでした") from exc


def parse_json_body(body, headers, route):
    if not body:
        raise FetchError(f"{route}: 応答本文が空です")
    text, charset, assumed = decode_body(body, headers)
    def reject_constant(name):
        raise FetchError(f"{route}: JSONに不正な定数 {name} が含まれています")
    try:
        return (json.loads(text, parse_float=Decimal,
                           parse_constant=reject_constant),
                charset, assumed)
    except json.JSONDecodeError as exc:
        raise FetchError(f"{route}: JSONとして読めませんでした ({exc})") from exc


def validate_meta_periods(data):
    if not isinstance(data, list) or not data:
        raise FetchError("meta-periods: 期間一覧が空、または配列ではありません")
    for item in data:
        if not isinstance(item, dict):
            raise FetchError("meta-periods: 期間の項目がオブジェクトではありません")
        if not isinstance(item.get("id"), int) or isinstance(item.get("id"), bool):
            raise FetchError("meta-periods: 期間IDが整数ではありません")
        if not isinstance(item.get("event_name"), str):
            raise FetchError("meta-periods: event_name が文字列ではありません")
        if not isinstance(item.get("start_ts"), str):
            raise FetchError("meta-periods: start_ts が文字列ではありません")
    return data


def select_period(periods, event, period_id):
    """期間IDとイベントの整合を確認して期間を1件選ぶ。"""
    if period_id is not None:
        matches = [p for p in periods if p["id"] == period_id]
        if not matches:
            raise FetchError(
                f"期間ID {period_id} が現在のメタ期間一覧に無く、"
                "イベントとの整合を確認できないため止めます"
            )
        period = matches[0]
        if period["event_name"] != event:
            raise FetchError(
                f"期間ID {period_id} は {period['event_name']} の期間であり、"
                f"{event} と一致しないため止めます"
            )
        return period
    current = [p for p in periods
               if p["event_name"] == event and p.get("end_ts") is None]
    if len(current) != 1:
        raise FetchError(
            f"{event} の現在期間を特定できませんでした（候補 {len(current)} 件）。"
            "--period で明示指定してください"
        )
    return current[0]


def validate_archetypes(data):
    if not isinstance(data, list) or not data:
        raise FetchError("archetypes: アーキタイプ一覧が空、または配列ではありません")
    for item in data:
        if not isinstance(item, dict):
            raise FetchError("archetypes: 項目がオブジェクトではありません")
        if not isinstance(item.get("primary_tag_group_id"), int) \
                or isinstance(item.get("primary_tag_group_id"), bool):
            raise FetchError("archetypes: primary_tag_group_id が整数ではありません")
        stats = item.get("stats")
        if not isinstance(stats, dict) or not isinstance(stats.get("all"), dict):
            raise FetchError("archetypes: stats.all がありません")
        all_stats = stats["all"]
        matches = all_stats.get("total_matches")
        if not isinstance(matches, int) or isinstance(matches, bool) or matches < 0:
            raise FetchError("archetypes: total_matches が0以上の整数ではありません")
        winrate = all_stats.get("winrate")
        if not isinstance(winrate, (int, float, Decimal)) or isinstance(winrate, bool):
            raise FetchError("archetypes: winrate が数値ではありません")
        if not (Decimal(0) <= Decimal(str(winrate)) <= Decimal(100)):
            raise FetchError("archetypes: winrate が0〜100の範囲外です")
        avg = all_stats.get("avg_seconds")
        if not isinstance(avg, (int, float, Decimal)) or isinstance(avg, bool) \
                or not math.isfinite(float(avg)) or avg < 0:
            raise FetchError("archetypes: avg_seconds が0以上の数値ではありません")
    ids = [item["primary_tag_group_id"] for item in data]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise FetchError(
            "archetypes: アーキタイプIDが重複しています"
            f"（{', '.join(str(i) for i in duplicates)}）")
    if sum(item["stats"]["all"]["total_matches"] for item in data) == 0:
        raise FetchError("archetypes: 総試合数が0のため部分応答として扱います")
    return data


SITEMAP_LOC = re.compile(
    r"/constructed/standard/archetypes/(\d+)/([a-z0-9][a-z0-9-]*)$"
)


def parse_sitemap(body, headers):
    if not body:
        raise FetchError("sitemap: 応答本文が空です")
    text, charset, assumed = decode_body(body, headers)
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise FetchError(f"sitemap: XMLとして読めませんでした ({exc})") from exc
    names = {}
    for elem in root.iter():
        if elem.tag.endswith("}loc") or elem.tag == "loc":
            match = SITEMAP_LOC.search((elem.text or "").strip())
            if match:
                names.setdefault(int(match.group(1)), match.group(2))
    if not names:
        raise FetchError("sitemap: アーキタイプ名の対応が1件も取れませんでした")
    return names, charset, assumed


# --- デッキリストと V4 デッキ文字列 ---

def validate_decks(data):
    if not isinstance(data, list) or not data:
        raise FetchError("decks: デッキ一覧が空、または配列ではありません")
    for item in data:
        if not isinstance(item, dict):
            raise FetchError("decks: 項目がオブジェクトではありません")
        if not isinstance(item.get("ds"), str) or not item["ds"]:
            raise FetchError("decks: ds が空でない文字列ではありません")
        if not isinstance(item.get("ptg"), int) \
                or isinstance(item.get("ptg"), bool):
            raise FetchError("decks: ptg が整数ではありません")
        rs = item.get("rs")
        if rs is not None:
            if not isinstance(rs, dict):
                raise FetchError("decks: rs がオブジェクトではありません")
            for rank_key, values in rs.items():
                if not isinstance(values, list) or len(values) < 2 or \
                        any(not isinstance(v, int) or isinstance(v, bool)
                            or v < 0 for v in values[:2]):
                    raise FetchError(
                        f"decks: rs[{rank_key}] が試合数・勝数の組ではありません")
                if values[1] > values[0]:
                    raise FetchError(
                        f"decks: rs[{rank_key}] の勝数が試合数を超えています")
    return data


class _VarintReader:
    def __init__(self, buf):
        self.buf = buf
        self.i = 0

    def byte(self):
        if self.i >= len(self.buf):
            raise FetchError("deckstring: 途中で終わっています")
        value = self.buf[self.i]
        self.i += 1
        return value

    def varint(self):
        result = 0
        shift = 0
        while True:
            if shift > 63:
                raise FetchError("deckstring: varint が長すぎます")
            byte = self.byte()
            result |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return result
            shift += 7


def _read_bucket(reader, qty_implicit):
    """枚数バケット1つ分。titleId は累積差分で入っている。"""
    out = {}
    count = reader.varint()
    cum = 0
    for _ in range(count):
        qty = qty_implicit if qty_implicit is not None else reader.varint()
        if qty <= 0 or qty > 250:
            raise FetchError(f"deckstring: 枚数が範囲外です（{qty}）")
        cum += reader.varint()
        if cum <= 0:
            raise FetchError("deckstring: titleId が正ではありません")
        out[cum] = out.get(cum, 0) + qty
    return out


def _read_board(reader):
    out = {}
    for qty in (1, 2, 3, 4, None):
        for title_id, n in _read_bucket(reader, qty).items():
            out[title_id] = out.get(title_id, 0) + n
    return out


def decode_deckstring(ds):
    """V4 デッキ文字列を復号する。

    戻り値は {"commanders": [titleId], "companions": [titleId],
    "main": {titleId: 枚数}, "side": {titleId: 枚数}}。
    形式は2026-12-31に実データ1,277件と既知デッキで突き合わせて確認した。
    """
    if not isinstance(ds, str) or not ds:
        raise FetchError("deckstring: 空文字列です")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", ds):
        raise FetchError("deckstring: base64url の文字集合ではありません")
    try:
        raw = base64.urlsafe_b64decode(ds + "=" * (-len(ds) % 4))
    except Exception as exc:
        raise FetchError("deckstring: base64url として読めません") from exc
    reader = _VarintReader(raw)
    if reader.byte() != 0:
        raise FetchError("deckstring: 先頭バイトが0ではありません")
    version = reader.varint()
    if version != 4:
        raise FetchError(f"deckstring: 未対応の版です（{version}）")
    commanders, companions = [], []
    count = reader.varint()
    cum = 0
    for _ in range(count):
        cum += reader.varint()
        if cum <= 0:
            raise FetchError("deckstring: titleId が正ではありません")
        mechanism = reader.varint()
        if mechanism == 1:
            commanders.append(cum)
        elif mechanism == 2:
            companions.append(cum)
        else:
            raise FetchError(
                f"deckstring: 未知の機構タグです（{mechanism}）")
    sections = {1: {}, 2: {}, 3: {}}
    while True:
        section = reader.varint()  # 終端0を実際に読む。尽きていればエラー
        if section == 0:
            break
        board = _read_board(reader)
        if section in sections:
            if sections[section]:
                raise FetchError(
                    f"deckstring: セクション {section} が重複しています")
            sections[section] = board
        # セクション3（wishboard相当）と未知セクションは読み捨てる。
        # 終端0以降の末尾バイトは将来の追加に備えて無視する。
    return {
        "commanders": commanders,
        "companions": companions,
        "main": sections[1],
        "side": sections[2],
    }


def parse_titles(body, headers, wanted_ids):
    """loc_en.json から必要な titleId の英語名だけを取り出す。"""
    data, charset, assumed = parse_json_body(body, headers, "titles")
    if not isinstance(data, list) or not data:
        raise FetchError("titles: 対応表が空、または配列ではありません")
    titles = {}
    for row in data:
        if isinstance(row, dict) and isinstance(row.get("id"), int) \
                and not isinstance(row.get("id"), bool) \
                and isinstance(row.get("text"), str) and row["text"] \
                and row["id"] in wanted_ids:
            titles[row["id"]] = row["text"]
    return titles, charset, assumed


def deck_matches(entry, band=None):
    """rs（ランク帯別 [試合数, 勝数, 平均秒]）から合計試合数と勝数を返す。

    band 指定時はそのランク帯だけを数える。
    """
    rs = entry.get("rs") or {}
    if band is not None:
        values = rs.get(band)
        return (values[0], values[1]) if values else (0, 0)
    matches = sum(values[0] for values in rs.values())
    wins = sum(values[1] for values in rs.values())
    return matches, wins


# --- 状態とスナップショット ---

def condition_key(event, period_id, rank, decks):
    return f"{event}|{period_id}|{rank}|{'decks' if decks else 'summary'}"


def load_state(data_dir):
    path = Path(data_dir) / "state.json"
    if not path.exists():
        return {"conditions": {}, "last_request_at": None, "last_failure": None}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"conditions": {}, "last_request_at": None, "last_failure": None}
    state.setdefault("conditions", {})
    state.setdefault("last_request_at", None)
    state.setdefault("last_failure", None)
    return state


def save_state(data_dir, state):
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    tmp = data_dir / "state.json.tmp"
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(tmp, data_dir / "state.json")


def record_attempt(state, key, when, status):
    entry = state["conditions"].setdefault(key, {})
    entry["last_attempt_at"] = iso(when)
    entry["last_status"] = status
    if status == 200:
        entry["last_success_at"] = iso(when)
    state["last_request_at"] = iso(when)


def record_failure(state, event, period_id, rank, decks, when, status):
    # 抑止情報は403・429のときだけ更新する。それ以外の失敗で
    # 上書きすると、抑止中の再実行で抑止そのものが消えてしまう。
    if status not in (403, 429):
        return
    state["last_failure"] = {
        "event": event,
        "period_id": period_id,
        "rank": rank,
        "decks": decks,
        "at": iso(when),
        "status": status,
    }


def check_cooldown(state, event, period_id, rank, decks, now):
    """403・429失敗後の抑止期間中なら理由を返す。"""
    failure = state.get("last_failure")
    if not failure or failure.get("status") not in (403, 429):
        return None
    if failure.get("event") != event or failure.get("rank") != rank:
        return None
    if failure.get("decks") != decks:
        return None
    failed_period = failure.get("period_id")
    if period_id is not None and failed_period is not None \
            and failed_period != period_id:
        return None
    failed_at = parse_iso(failure["at"])
    if now - failed_at < FAILURE_COOLDOWN:
        return (
            f"HTTP {failure['status']} で失敗してから6時間以内のため、"
            f"再取得を抑止します（失敗日時 {failure['at']}）"
        )
    return None


def find_recent_snapshot(data_dir, event, period_id, rank, decks, now):
    """同じ条件で6時間以内のスナップショットがあれば最新を返す。"""
    snap_dir = Path(data_dir) / "snapshots"
    if not snap_dir.exists():
        return None
    best = None
    for path in sorted(snap_dir.glob("*.json")):
        try:
            snap = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        query = snap.get("query", {})
        if query.get("event") != event or query.get("period_id") != period_id:
            continue
        if query.get("rank") != rank or bool(query.get("decks")) != decks:
            continue
        fetched_at = parse_iso(snap["fetched_at"])
        if now - fetched_at < REFETCH_INTERVAL:
            if best is None or fetched_at > best[0]:
                best = (fetched_at, path)
    return best[1] if best else None


def make_response_record(status, headers, body, charset, assumed):
    return {
        "status": status,
        "content_type": headers.get("content-type"),
        "charset": charset,
        "charset_assumed": assumed,
        "raw_body_base64": base64.b64encode(body).decode("ascii"),
        "sha256": hashlib.sha256(body).hexdigest(),
    }


def save_snapshot(data_dir, snapshot):
    snap_dir = Path(data_dir) / "snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    fetched = parse_iso(snapshot["fetched_at"])
    query = snapshot["query"]
    base = (
        f"{fetched.strftime('%Y%m%dT%H%M%SZ')}_{query['event']}_"
        f"{query['period_id']}_{query['rank']}_"
        f"{'decks' if query['decks'] else 'summary'}"
    )
    path = snap_dir / f"{base}.json"
    suffix = 2
    while path.exists():
        path = snap_dir / f"{base}-{suffix}.json"
        suffix += 1
    tmp = snap_dir / f".{path.name}.tmp"
    tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(tmp, path)
    return path


def load_snapshot(path):
    snap = json.loads(Path(path).read_text(encoding="utf-8"))
    for route, record in snap.get("responses", {}).items():
        body = base64.b64decode(record["raw_body_base64"])
        if hashlib.sha256(body).hexdigest() != record["sha256"]:
            raise FetchError(f"スナップショットの {route} のハッシュが一致しません")
        record["_body"] = body
    return snap


def latest_snapshot(data_dir, event=None, rank=None, period_id=None,
                    decks=None):
    snap_dir = Path(data_dir) / "snapshots"
    if not snap_dir.exists():
        return None
    best = None
    for path in sorted(snap_dir.glob("*.json")):
        try:
            snap = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        query = snap.get("query", {})
        if event and query.get("event") != event:
            continue
        if rank and query.get("rank") != rank:
            continue
        if period_id is not None and query.get("period_id") != period_id:
            continue
        if decks is not None and bool(query.get("decks")) != decks:
            continue
        fetched_at = parse_iso(snap["fetched_at"])
        if best is None or fetched_at > best[0]:
            best = (fetched_at, path)
    return best[1] if best else None


# --- 指標 ---

Z95 = 1.959963984540054


def wilson_interval(wins, matches):
    if matches <= 0:
        return (0.0, 1.0)
    p = wins / matches
    denom = 1 + Z95 * Z95 / matches
    centre = (p + Z95 * Z95 / (2 * matches)) / denom
    half = Z95 * math.sqrt(p * (1 - p) / matches
                           + Z95 * Z95 / (4 * matches * matches)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def approx_interval_from_rounded(winrate_percent, matches, decimals=2):
    """丸め済み勝率（パーセント表示）から候補全体を覆う近似区間を求める。

    戻り値は (下限, 上限, 勝数候補の件数)。候補が無ければ None。
    """
    if matches <= 0:
        return None
    wr = Fraction(Decimal(str(winrate_percent)))
    half_step = Fraction(1, 2 * 10 ** decimals)
    low_rate = max(Fraction(0), (wr - half_step) / 100)
    high_rate = min(Fraction(1), (wr + half_step) / 100)
    # 四捨五入で表示値になる範囲は [low, high)。上限ちょうどは次へ丸まる。
    first = math.ceil(low_rate * matches)
    last = math.ceil(high_rate * matches) - 1
    if wr >= 100:
        last = matches
    first = max(0, first)
    last = min(matches, last)
    if last < first:
        return None
    lows = [wilson_interval(w, matches)[0] for w in (first, last)]
    highs = [wilson_interval(w, matches)[1] for w in (first, last)]
    return (min(lows), max(highs), last - first + 1)


def format_slug(slug):
    return " ".join(part.capitalize() for part in slug.split("-") if part)

"""明示取得してスナップショットを保存する。

範囲は Bo1（Ladder）／Bo3（Traditional_Ladder）・全ランクの
アーキタイプ集計で、メタ期間は現在期間を既定とし期間ID指定もできる。
"""
from __future__ import annotations

import argparse
import os
import sys
import urllib.parse
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import common
from common import FetchError


def build_parser():
    parser = argparse.ArgumentParser(
        description="環境データを取得してスナップショットへ保存する")
    parser.add_argument("--event", default="Ladder",
                        choices=list(common.EVENTS),
                        help="イベント（Ladder=Bo1、Traditional_Ladder=Bo3）")
    parser.add_argument("--period", type=int, default=None,
                        help="メタ期間ID（省略時は現在期間）")
    parser.add_argument("--rank", default="ALL", choices=["ALL"],
                        help="ランク範囲（現時点では ALL のみ）")
    parser.add_argument("--force", action="store_true",
                        help="6時間間隔を無視して再取得する"
                             "（直前取得から60秒未満は止める）")
    parser.add_argument("--data-dir", default="data",
                        help="保存先ディレクトリ（既定: data）")
    return parser


def fetch_snapshot(args, fetcher=None, now=None):
    """取得して保存し、(保存先パス, 再利用かどうか) を返す。"""
    fetcher = fetcher or common.Fetcher()
    now = now or common.utcnow()
    data_dir = Path(args.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / ".fetch.lock"
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise FetchError(
            "別の取得が実行中のため止めます"
            f"（ロック {lock_path} が残っている場合は中身を確認してください）"
        )
    os.close(fd)
    state = common.load_state(data_dir)
    period_id = args.period
    made_request = False
    try:
        reason = common.check_cooldown(
            state, args.event, period_id, args.rank, False, now)
        if reason:
            raise FetchError(reason)
        if args.force and state.get("last_request_at"):
            last = common.parse_iso(state["last_request_at"])
            if now - last < common.FORCE_MIN_INTERVAL:
                raise FetchError(
                    "直前の取得から60秒未満のため止めます"
                    f"（最終取得 {state['last_request_at']}）"
                )

        requests = {}
        responses = {}

        def get_route(route, url, params):
            nonlocal made_request
            made_request = True
            status, headers, body = fetcher.get(url)
            requests[route] = {
                "endpoint": url.split("?")[0],
                "query_params": params,
                "user_agent": common.user_agent(),
            }
            return status, headers, body

        status, headers, body = get_route("meta_periods",
                                          common.META_PERIODS_URL, {})
        periods_data, charset, assumed = common.parse_json_body(
            body, headers, "meta-periods")
        periods = common.validate_meta_periods(periods_data)
        responses["meta_periods"] = common.make_response_record(
            status, headers, body, charset, assumed)
        period = common.select_period(periods, args.event, args.period)
        period_id = period["id"]

        if not args.force:
            recent = common.find_recent_snapshot(
                data_dir, args.event, period_id, args.rank, False, now)
            if recent is not None:
                state["last_request_at"] = common.iso(now)
                common.save_state(data_dir, state)
                return recent, True

        params = {"MetaPeriodId": str(period_id),
                  "RankingClassScopeFilter": args.rank}
        url = common.ARCHETYPES_URL + "?" + urllib.parse.urlencode(params)
        status, headers, body = get_route("archetypes", url, params)
        arch_data, charset, assumed = common.parse_json_body(
            body, headers, "archetypes")
        common.validate_archetypes(arch_data)
        responses["archetypes"] = common.make_response_record(
            status, headers, body, charset, assumed)

        params = {"format": "standard"}
        url = common.SITEMAP_URL + "?" + urllib.parse.urlencode(params)
        status, headers, body = get_route("sitemap", url, params)
        _names, charset, assumed = common.parse_sitemap(body, headers)
        responses["sitemap"] = common.make_response_record(
            status, headers, body, charset, assumed)

        snapshot = {
            "fetched_at": common.iso(now),
            "tool_version": common.TOOL_VERSION,
            "query": {
                "event": args.event,
                "period_id": period_id,
                "period_start_ts": period["start_ts"],
                "rank": args.rank,
                "decks": False,
                "routes": sorted(responses.keys()),
            },
            "requests": requests,
            "responses": responses,
        }
        path = common.save_snapshot(data_dir, snapshot)
        key = common.condition_key(args.event, period_id, args.rank, False)
        common.record_attempt(state, key, now, 200)
        common.save_state(data_dir, state)
        return path, False
    except FetchError as exc:
        if made_request:
            state["last_request_at"] = common.iso(now)
        if period_id is not None:
            key = common.condition_key(args.event, period_id, args.rank, False)
            common.record_attempt(state, key, now, exc.status)
        common.record_failure(state, args.event, period_id, args.rank,
                              False, now, exc.status)
        common.save_state(data_dir, state)
        raise
    finally:
        lock_path.unlink(missing_ok=True)


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        path, reused = fetch_snapshot(args)
    except FetchError as exc:
        print(f"取得を止めました: {exc}", file=sys.stderr)
        return 1
    if reused:
        print(f"6時間以内のスナップショットがあるため再取得しません: {path}")
    else:
        print(f"保存しました: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

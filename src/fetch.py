"""明示取得してスナップショットを保存する。

無料範囲は Bo1（Ladder）・全ランクのアーキタイプ集計で、
メタ期間は現在期間を既定とし期間ID指定もできる。
Bo3（Traditional_Ladder）の集計は情報源のプレミアム限定のため、
無料経路では取得せず、理由を表示して止める。
"""
from __future__ import annotations

import argparse
import hashlib
import json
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
                        help="イベント（Ladder=Bo1。Traditional_Ladder=Bo3はプレミアム限定のため取得不可）")
    parser.add_argument("--period", type=int, default=None,
                        help="メタ期間ID（省略時は現在期間）")
    parser.add_argument("--rank", default="ALL", choices=["ALL"],
                        help="ランク範囲（現時点では ALL のみ）")
    parser.add_argument("--decks", action="store_true",
                        help="デッキリスト一覧も取る"
                             "（無料範囲は Bronze〜Platinum のみ）")
    parser.add_argument("--force", action="store_true",
                        help="6時間間隔を無視して再取得する"
                             "（直前取得から60秒未満は止める）")
    parser.add_argument("--data-dir", default="data",
                        help="保存先ディレクトリ（既定: data）")
    return parser


ROUTE_LABELS = {
    "meta_periods": "メタ期間一覧",
    "archetypes": "アーキタイプ集計",
    "sitemap": "アーキタイプ名対応",
    "decks": "デッキリスト一覧",
    "titles": "カード名対応表",
}


def fetch_snapshot(args, fetcher=None, now=None, progress=None):
    """取得して保存し、(保存先パス, 再利用かどうか) を返す。

    progress があれば進捗文字列を渡す（表示先は呼び出し側が決める）。
    Bo3集計はプレミアム限定のため、通信も保存先作成もせずに止める。
    """
    if args.event in common.PREMIUM_ONLY_EVENTS:
        raise FetchError(
            "Bo3（Traditional_Ladder）のアーキタイプ集計は"
            "情報源のプレミアム限定のため、無料経路では取得できません。"
            "取得は行っていません。Bo1は --event Ladder で取得できます"
        )
    decks = getattr(args, "decks", False)
    fetcher = fetcher or common.Fetcher()
    previous_progress = fetcher.progress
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
    # 差し替えはロック取得後の本処理直前に行い、復元は finally で
    # 必ず行う。事前処理（保存先作成・ロック取得）で失敗した場合は
    # 差し替え自体が起きないため、元の進捗コールバックが残る。
    if progress is not None:
        fetcher.progress = progress
    try:
        reason = common.check_cooldown(
            state, args.event, period_id, args.rank, decks, now)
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
            status, headers, body = fetcher.get(url, label=ROUTE_LABELS[route])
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
                data_dir, args.event, period_id, args.rank, decks, now)
            if recent is not None:
                fetcher.report_progress(
                    "6時間以内のスナップショットを再利用します")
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

        if decks:
            params = {"MetaPeriodId": str(period_id),
                      "RankingClassScopeFilter": common.DECKS_RANK}
            url = common.DECKS_URL + "?" + urllib.parse.urlencode(params)
            status, headers, body = get_route("decks", url, params)
            decks_data, charset, assumed = common.parse_json_body(
                body, headers, "decks")
            common.validate_decks(decks_data)
            responses["decks"] = common.make_response_record(
                status, headers, body, charset, assumed)

            wanted = set()
            for entry in decks_data:
                decoded = common.decode_deckstring(entry["ds"])
                wanted.update(decoded["main"])
                wanted.update(decoded["side"])
                wanted.update(decoded["commanders"])
                wanted.update(decoded["companions"])
            status, headers, body = get_route("titles", common.TITLES_URL, {})
            titles, _charset, _assumed = common.parse_titles(
                body, headers, wanted)
            # 対応表全体ではなく、このスナップショットに必要な分だけを
            # 保存して再現性を保つ。元応答のハッシュは別途記録する。
            subset = json.dumps(
                {str(k): titles[k] for k in sorted(titles)},
                ensure_ascii=False, sort_keys=True).encode("utf-8")
            record = common.make_response_record(
                status, {"content-type": "application/json"},
                subset, "utf-8", False)
            record["source_sha256"] = hashlib.sha256(body).hexdigest()
            record["source_bytes"] = len(body)
            responses["titles"] = record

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
                "decks": decks,
                "decks_rank": common.DECKS_RANK if decks else None,
                "routes": sorted(responses.keys()),
            },
            "requests": requests,
            "responses": responses,
        }
        path = common.save_snapshot(data_dir, snapshot)
        key = common.condition_key(args.event, period_id, args.rank,
                                   decks)
        common.record_attempt(state, key, now, 200)
        common.save_state(data_dir, state)
        return path, False
    except FetchError as exc:
        if made_request:
            state["last_request_at"] = common.iso(now)
        if period_id is not None:
            key = common.condition_key(args.event, period_id, args.rank,
                                   decks)
            common.record_attempt(state, key, now, exc.status)
        common.record_failure(state, args.event, period_id, args.rank,
                              decks, now, exc.status)
        common.save_state(data_dir, state)
        raise
    finally:
        fetcher.progress = previous_progress
        lock_path.unlink(missing_ok=True)


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        path, reused = fetch_snapshot(
            args, progress=lambda message: print(message, file=sys.stderr))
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

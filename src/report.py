"""スナップショットからアーキタイプ一覧を出す。通信はしない。"""
from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import common
from common import FetchError


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("1以上を指定してください")
    return number


def non_negative_int(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("0以上を指定してください")
    return number


def build_parser():
    parser = argparse.ArgumentParser(
        description="スナップショットからアーキタイプ一覧を出す")
    parser.add_argument("--snapshot", default=None,
                        help="スナップショットファイル（省略時は条件に合う最新）")
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--event", default=None,
                        choices=list(common.EVENTS),
                        help="イベントで絞る（Ladder=Bo1、"
                             "Traditional_Ladder=Bo3）")
    parser.add_argument("--period", type=int, default=None,
                        help="メタ期間IDで絞る")
    parser.add_argument("--rank", default=None)
    parser.add_argument("--top", type=positive_int, default=20)
    parser.add_argument("--min-games", type=non_negative_int, default=0)
    parser.add_argument("--json", action="store_true", dest="as_json")
    return parser


def build_report(snapshot):
    arch_record = snapshot["responses"]["archetypes"]
    arch_data, _c, _a = common.parse_json_body(
        arch_record["_body"],
        {"content-type": arch_record.get("content_type") or ""},
        "archetypes")
    archetypes = common.validate_archetypes(arch_data)
    names = {}
    if "sitemap" in snapshot["responses"]:
        record = snapshot["responses"]["sitemap"]
        names, _c, _a = common.parse_sitemap(
            record["_body"],
            {"content-type": record.get("content_type") or ""})
    total = sum(a["stats"]["all"]["total_matches"] for a in archetypes)
    rows = []
    for arch in archetypes:
        stats = arch["stats"]["all"]
        matches = stats["total_matches"]
        winrate = Decimal(str(stats["winrate"]))
        interval = common.approx_interval_from_rounded(winrate, matches)
        slug = names.get(arch["primary_tag_group_id"])
        rows.append({
            "archetype_id": arch["primary_tag_group_id"],
            "slug": slug,
            "name": common.format_slug(slug) if slug
                    else f"unknown-{arch['primary_tag_group_id']}",
            "matches": matches,
            "usage_percent": (matches / total * 100) if total else 0.0,
            "winrate_percent": float(winrate),
            "approx_interval_percent": (
                [interval[0] * 100, interval[1] * 100] if interval else None),
            "win_candidates": interval[2] if interval else None,
            "avg_seconds": float(stats["avg_seconds"]),
            "reference_only": matches < 1000,
        })
    rows.sort(key=lambda r: r["matches"], reverse=True)
    query = snapshot["query"]
    return {
        "fetched_at": snapshot["fetched_at"],
        "event": query["event"],
        "period_id": query["period_id"],
        "period_start_ts": query.get("period_start_ts"),
        "rank": query["rank"],
        "archetype_count": len(archetypes),
        "total_matches": total,
        "denominator_note": "使用率は取得できたアーキタイプ内での割合",
        "winrate_note": (
            "勝率は小数第2位まで丸められたパーセント表示のみが得られるため、"
            "区間は勝数候補全体を覆う近似区間。引き分けとBo3の試合数単位は未確認"
        ),
        "rows": rows,
    }


def render_text(report, top, min_games):
    lines = [
        f"取得日時: {report['fetched_at']}",
        f"イベント: {report['event']}  期間ID: {report['period_id']}"
        f"（開始 {report['period_start_ts']}）  ランク範囲: {report['rank']}",
        f"アーキタイプ: {report['archetype_count']}件  "
        f"分母（総試合数）: {report['total_matches']:,}",
        report["denominator_note"] + "。" + report["winrate_note"] + "。",
        "",
        f"{'順位':>4}  {'アーキタイプ':<28} {'使用率':>7} {'勝率':>7} "
        f"{'近似区間':>15} {'試合数':>9} {'平均時間':>8}",
    ]
    shown = 0
    for index, row in enumerate(report["rows"], start=1):
        if row["matches"] < min_games or shown >= top:
            continue
        shown += 1
        interval = row["approx_interval_percent"]
        interval_text = (f"{interval[0]:.1f}-{interval[1]:.1f}%"
                         if interval else "算出不可")
        avg = int(row["avg_seconds"])
        mark = " 参考" if row["reference_only"] else ""
        lines.append(
            f"{index:>4}  {row['name']:<28} {row['usage_percent']:>6.2f}% "
            f"{row['winrate_percent']:>6.2f}% {interval_text:>15} "
            f"{row['matches']:>9,} {avg // 60:>3}分{avg % 60:02d}秒{mark}"
        )
    return "\n".join(lines)


def main(argv=None):
    args = build_parser().parse_args(argv)
    path = args.snapshot or common.latest_snapshot(
        args.data_dir, event=args.event, rank=args.rank,
        period_id=args.period)
    if path is None:
        conditions = []
        if args.event:
            conditions.append(f"イベント={args.event}")
        if args.period is not None:
            conditions.append(f"期間ID={args.period}")
        if args.rank:
            conditions.append(f"ランク範囲={args.rank}")
        suffix = f"（{'、'.join(conditions)}）" if conditions else ""
        print(f"条件に合うスナップショットがありません{suffix}。"
              "先に fetch.py で取得してください", file=sys.stderr)
        return 1
    try:
        snapshot = common.load_snapshot(path)
        query = snapshot.get("query", {})
        if args.event and query.get("event") != args.event:
            raise FetchError(
                f"スナップショットのイベント（{query.get('event')}）が"
                f"指定（{args.event}）と一致しません")
        if args.period is not None and query.get("period_id") != args.period:
            raise FetchError(
                f"スナップショットの期間ID（{query.get('period_id')}）が"
                f"指定（{args.period}）と一致しません")
        report = build_report(snapshot)
    except (FetchError, KeyError, OSError) as exc:
        print(f"レポートを作れませんでした: {exc}", file=sys.stderr)
        return 1
    if args.as_json:
        report = dict(report)
        report["rows"] = [r for r in report["rows"]
                          if r["matches"] >= args.min_games][:args.top]
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_text(report, args.top, args.min_games))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

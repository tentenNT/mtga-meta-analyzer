"""2つのスナップショットの使用率と勝率の差を出す。通信はしない。

イベントとランク範囲が同じもの同士だけを比較する。メタ期間の違いは
比較の目的そのものなので許し、同一期間同士も取得時点の違いとして
比較できる。片方にしか無いアーキタイプは「新規」「消滅」として示し、
無い側の数字を0として扱わない（差分は算出しない）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import common
import report as report_mod
from common import FetchError

CAUTION = (
    "注意: 期間途中のスナップショットと終了後のスナップショットでは"
    "母集団や試合数が異なるため、取得タイミングの違いを踏まえて読むこと。"
    "使用率は取得できたアーキタイプ内での割合であり、"
    "勝率は丸め済みパーセント表示同士の差（パーセントポイント）であり、"
    "各期間の区間は勝数候補全体を覆う近似区間である"
    "（勝率差自体の信頼区間ではない）。"
    "試合数1,000未満のアーキタイプは「参考」と表示する"
)


def build_parser():
    parser = argparse.ArgumentParser(
        description="2つのスナップショットの使用率と勝率の差を出す")
    parser.add_argument("snapshots", nargs="*", metavar="SNAPSHOT",
                        help="旧・新のスナップショットファイル2件"
                             "（省略時は --old-period と --new-period で引く）")
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--event", default="Ladder",
                        choices=list(common.EVENTS),
                        help="期間IDで引くときのイベント（既定: Ladder）")
    parser.add_argument("--rank", default="ALL",
                        help="期間IDで引くときのランク範囲（既定: ALL）")
    parser.add_argument("--old-period", type=int, default=None,
                        help="旧側のメタ期間ID（その期間の最新を使う）")
    parser.add_argument("--new-period", type=int, default=None,
                        help="新側のメタ期間ID（その期間の最新を使う）")
    parser.add_argument("--top", type=report_mod.positive_int, default=20)
    parser.add_argument("--json", action="store_true", dest="as_json")
    return parser


def elapsed_days(report):
    """期間開始から取得までの経過日数。開始日時が無ければ None。"""
    start = report.get("period_start_ts")
    if not start:
        return None
    delta = common.parse_iso(report["fetched_at"]) - common.parse_iso(start)
    return delta.total_seconds() / 86400


def side_meta(report):
    return {
        "fetched_at": report["fetched_at"],
        "event": report["event"],
        "period_id": report["period_id"],
        "period_start_ts": report["period_start_ts"],
        "elapsed_days": elapsed_days(report),
        "rank": report["rank"],
        "archetype_count": report["archetype_count"],
        "total_matches": report["total_matches"],
    }


def build_comparison(old_snapshot, new_snapshot):
    old = report_mod.build_report(old_snapshot)
    new = report_mod.build_report(new_snapshot)
    if old["event"] != new["event"]:
        raise FetchError(
            f"イベントが違うため比較しません"
            f"（旧 {old['event']} / 新 {new['event']}）")
    if old["rank"] != new["rank"]:
        raise FetchError(
            f"ランク範囲が違うため比較しません"
            f"（旧 {old['rank']} / 新 {new['rank']}）")
    old_rows = {r["archetype_id"]: r for r in old["rows"]}
    new_rows = {r["archetype_id"]: r for r in new["rows"]}
    rows = []
    for archetype_id in set(old_rows) | set(new_rows):
        before = old_rows.get(archetype_id)
        after = new_rows.get(archetype_id)
        if before is None:
            status = "new"
        elif after is None:
            status = "gone"
        else:
            status = "continuing"
        # 名前は slug を持つ側を優先し、新側、旧側の順に引く
        name_source = next(
            (r for r in (after, before) if r and r["slug"]),
            after or before)
        rows.append({
            "archetype_id": archetype_id,
            "slug": name_source["slug"],
            "name": name_source["name"],
            "status": status,
            "old_matches": before["matches"] if before else None,
            "new_matches": after["matches"] if after else None,
            "old_usage_percent": before["usage_percent"] if before else None,
            "new_usage_percent": after["usage_percent"] if after else None,
            "usage_delta_points": (
                after["usage_percent"] - before["usage_percent"]
                if before and after else None),
            "old_winrate_percent": (
                before["winrate_percent"] if before else None),
            "new_winrate_percent": (
                after["winrate_percent"] if after else None),
            "winrate_delta_points": (
                after["winrate_percent"] - before["winrate_percent"]
                if before and after else None),
            "old_approx_interval_percent": (
                before["approx_interval_percent"] if before else None),
            "new_approx_interval_percent": (
                after["approx_interval_percent"] if after else None),
            "reference_only": bool(
                (before and before["reference_only"])
                or (after and after["reference_only"])),
        })
    # 新側にあるものは新側使用率の降順、消滅は末尾に旧側使用率の降順
    rows.sort(key=lambda r: (
        r["status"] == "gone",
        -(r["new_usage_percent"] if r["new_usage_percent"] is not None
          else r["old_usage_percent"]),
        r["name"],
    ))
    warnings = []
    if common.parse_iso(old["fetched_at"]) > \
            common.parse_iso(new["fetched_at"]):
        warnings.append(
            "旧側の取得日時が新側より新しいため、差の符号は"
            "時間の向きと逆になっている")
    return {
        "old": side_meta(old),
        "new": side_meta(new),
        "caution": CAUTION,
        "warnings": warnings,
        "rows": rows,
    }


def _side_line(label, side):
    elapsed = side["elapsed_days"]
    elapsed_text = f"{elapsed:.1f}日" if elapsed is not None else "不明"
    return (
        f"{label}: 期間ID {side['period_id']}（開始 {side['period_start_ts']}）"
        f"  取得日時 {side['fetched_at']}（開始から{elapsed_text}）"
        f"  アーキタイプ {side['archetype_count']}件"
        f"  分母（総試合数） {side['total_matches']:,}"
    )


def _percent(value):
    return f"{value:.2f}%" if value is not None else "-"


def _delta(value):
    return f"{value:+.2f}" if value is not None else "-"


def _interval(value):
    if value is None:
        return "-"
    return f"{value[0]:.1f}-{value[1]:.1f}%"


def _matches(value):
    return f"{value:,}" if value is not None else "-"


STATUS_LABELS = {"continuing": "", "new": "新規", "gone": "消滅"}


def render_text(comparison, top):
    old, new = comparison["old"], comparison["new"]
    lines = [
        f"イベント: {new['event']}  ランク範囲: {new['rank']}",
        _side_line("旧", old),
        _side_line("新", new),
        comparison["caution"] + "。",
    ]
    lines += [f"警告: {w}。" for w in comparison["warnings"]]
    lines += [
        "",
        f"{'アーキタイプ':<28} {'状態':<4} {'旧使用率':>8} {'新使用率':>8} "
        f"{'差(pt)':>7} {'旧勝率':>8} {'旧近似区間':>15} {'新勝率':>8} "
        f"{'新近似区間':>15} {'差(pt)':>7} "
        f"{'旧試合数':>9} {'新試合数':>9}",
    ]
    for row in comparison["rows"][:top]:
        mark = " 参考" if row["reference_only"] else ""
        lines.append(
            f"{row['name']:<28} {STATUS_LABELS[row['status']]:<4} "
            f"{_percent(row['old_usage_percent']):>8} "
            f"{_percent(row['new_usage_percent']):>8} "
            f"{_delta(row['usage_delta_points']):>7} "
            f"{_percent(row['old_winrate_percent']):>8} "
            f"{_interval(row['old_approx_interval_percent']):>15} "
            f"{_percent(row['new_winrate_percent']):>8} "
            f"{_interval(row['new_approx_interval_percent']):>15} "
            f"{_delta(row['winrate_delta_points']):>7} "
            f"{_matches(row['old_matches']):>9} "
            f"{_matches(row['new_matches']):>9}{mark}"
        )
    return "\n".join(lines)


def resolve_paths(args):
    if args.snapshots and (args.old_period is not None
                           or args.new_period is not None):
        raise FetchError(
            "スナップショットのファイル指定と期間ID指定は"
            "混在させないでください")
    if args.snapshots:
        if len(args.snapshots) != 2:
            raise FetchError(
                "スナップショットは旧・新の2件を指定してください"
                f"（{len(args.snapshots)}件指定されています）")
        return args.snapshots
    if args.old_period is None or args.new_period is None:
        raise FetchError(
            "スナップショット2件か、--old-period と --new-period の"
            "両方を指定してください")
    paths = []
    for label, period in (("旧", args.old_period), ("新", args.new_period)):
        path = common.latest_snapshot(
            args.data_dir, event=args.event, rank=args.rank,
            period_id=period)
        if path is None:
            raise FetchError(
                f"{label}側（イベント={args.event}、期間ID={period}、"
                f"ランク範囲={args.rank}）のスナップショットがありません。"
                "先に fetch.py で取得してください")
        paths.append(path)
    return paths


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        old_path, new_path = resolve_paths(args)
        comparison = build_comparison(
            common.load_snapshot(old_path), common.load_snapshot(new_path))
    except (FetchError, KeyError, OSError) as exc:
        print(f"比較を作れませんでした: {exc}", file=sys.stderr)
        return 1
    if args.as_json:
        comparison = dict(comparison)
        comparison["rows"] = comparison["rows"][:args.top]
        print(json.dumps(comparison, ensure_ascii=False, indent=2))
    else:
        print(render_text(comparison, args.top))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

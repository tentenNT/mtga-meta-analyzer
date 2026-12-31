"""デッキリスト入りスナップショットからカード採用率を出す。通信しない。

採用率は2通り示す。
- 掲載件数ベース: そのカードを含むデッキ件数 ÷ 対象デッキ件数
- 試合数加重: そのカードを含むデッキの試合数合計 ÷ 対象デッキの試合数合計
  （rs のランク帯別試合数の合計。分母は取得できた掲載デッキ内）
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import common
from common import FetchError

RANK_BAND_NAMES = {"b": "Bronze", "s": "Silver", "g": "Gold",
                   "p": "Platinum"}


def build_parser():
    parser = argparse.ArgumentParser(
        description="カード採用率を出す（通信しない）")
    parser.add_argument("--snapshot", default=None,
                        help="スナップショットファイル（省略時は最新のデッキ入り）")
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--archetype", default=None,
                        help="アーキタイプIDまたはslugで絞る")
    parser.add_argument("--board", default="main", choices=["main", "side"],
                        help="対象ボード（既定: main）")
    parser.add_argument("--rank-band", default=None,
                        choices=["b", "s", "g", "p"],
                        help="rs のランク帯で絞る（b=Bronze、s=Silver、g=Gold、"
                             "p=Platinum）。試合数加重もその帯だけで計算する")
    parser.add_argument("--top", type=int, default=30)
    parser.add_argument("--card-db", default=None,
                        help="mtg-card-db のSQLite（日本語名表示用、任意）")
    parser.add_argument("--json", action="store_true")
    return parser


def load_japanese_names(card_db_path, english_names):
    """カードDBから英語名→日本語名を引く。無い名前は含めない。"""
    if not card_db_path:
        return {}
    path = Path(card_db_path)
    if not path.exists():
        raise FetchError(f"カードDBが見つかりません: {path}")
    import urllib.parse
    uri = "file:" + urllib.parse.quote(str(path)) + "?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True)
        try:
            out = {}
            names = sorted(set(english_names))
            for start in range(0, len(names), 500):
                chunk = names[start:start + 500]
                marks = ",".join("?" * len(chunk))
                for name_en, name_ja in con.execute(
                        "SELECT name_en, name_ja FROM cards "
                        f"WHERE name_en IN ({marks}) "
                        "AND name_ja IS NOT NULL AND name_ja != ''", chunk):
                    out.setdefault(name_en, name_ja)
            return out
        finally:
            con.close()
    except sqlite3.Error as exc:
        raise FetchError(f"カードDBを読めませんでした: {exc}") from exc


def build_adoption(snapshot, archetype=None, board="main", rank_band=None):
    responses = snapshot.get("responses", {})
    if "decks" not in responses:
        raise FetchError(
            "このスナップショットにはデッキリストがありません。"
            "fetch.py --decks で取得してください")
    decks_data, _c, _a = common.parse_json_body(
        responses["decks"]["_body"], {}, "decks")
    common.validate_decks(decks_data)
    titles = {}
    if "titles" in responses:
        raw, _c, _a = common.parse_json_body(
            responses["titles"]["_body"], {}, "titles")
        if not isinstance(raw, dict):
            raise FetchError("titles: 保存形式がオブジェクトではありません")
        try:
            titles = {int(k): v for k, v in raw.items()
                      if isinstance(v, str)}
        except ValueError as exc:
            raise FetchError("titles: titleId が整数ではありません") from exc
    names = {}
    if "sitemap" in responses:
        names, _c, _a = common.parse_sitemap(responses["sitemap"]["_body"], {})

    archetype_id = None
    if archetype is not None:
        if archetype.isascii() and archetype.isdigit():
            archetype_id = int(archetype)
        else:
            matches = [i for i, slug in names.items() if slug == archetype]
            if len(matches) != 1:
                raise FetchError(
                    f"アーキタイプ {archetype} を特定できません"
                    f"（候補 {len(matches)} 件）")
            archetype_id = matches[0]

    entries = [e for e in decks_data
               if archetype_id is None or e["ptg"] == archetype_id]
    if rank_band is not None:
        entries = [e for e in entries
                   if common.deck_matches(e, rank_band)[0] > 0]
    if not entries:
        raise FetchError(
            "対象デッキが0件です"
            + (f"（ランク帯 {rank_band}）" if rank_band else ""))

    deck_count = len(entries)
    total_matches = 0
    total_wins = 0
    in_decks = Counter()
    copies = Counter()
    weighted_matches = Counter()
    unknown_ids = set()
    for entry in entries:
        decoded = common.decode_deckstring(entry["ds"])
        matches, wins = common.deck_matches(entry, rank_band)
        total_matches += matches
        total_wins += wins
        for title_id, qty in decoded[board].items():
            in_decks[title_id] += 1
            copies[title_id] += qty
            weighted_matches[title_id] += matches
            if title_id not in titles:
                unknown_ids.add(title_id)

    cards = []
    for title_id, count in in_decks.items():
        cards.append({
            "title_id": title_id,
            "name_en": titles.get(title_id),
            "decks": count,
            "adoption_by_decks_percent": count / deck_count * 100,
            "adoption_by_matches_percent": (
                weighted_matches[title_id] / total_matches * 100
                if total_matches else None),
            "avg_copies_when_included": copies[title_id] / count,
            "matches_of_including_decks": weighted_matches[title_id],
        })
    cards.sort(key=lambda c: (-c["adoption_by_decks_percent"],
                              c["name_en"] or "", c["title_id"]))
    query = snapshot.get("query", {})
    return {
        "fetched_at": snapshot.get("fetched_at"),
        "event": query.get("event"),
        "period_id": query.get("period_id"),
        "decks_rank": query.get("decks_rank"),
        "archetype_id": archetype_id,
        "archetype_slug": (names.get(archetype_id)
                           if archetype_id is not None else None),
        "board": board,
        "rank_band": rank_band,
        "deck_count": deck_count,
        "total_matches": total_matches,
        "total_wins": total_wins,
        "unknown_title_ids": sorted(unknown_ids),
        "note": ("分母は取得できた掲載デッキ内。"
                 "デッキリストの完全性は未確認であり、環境全体の"
                 "採用率とは表現しない。"),
        "cards": cards,
    }


def render_text(report, top, japanese):
    lines = []
    scope = report["archetype_slug"] or (
        f"archetype {report['archetype_id']}"
        if report["archetype_id"] is not None else "全アーキタイプ")
    lines.append(
        f"取得 {report['fetched_at']} / {report['event']} / "
        f"期間 {report['period_id']} / デッキランク帯 {report['decks_rank']} / "
        f"{scope} / {report['board']}"
        + (f" / ランク帯 {RANK_BAND_NAMES[report['rank_band']]}"
           if report.get("rank_band") else ""))
    lines.append(
        f"対象デッキ {report['deck_count']} 件、試合数合計 "
        f"{report['total_matches']:,}（勝数 {report['total_wins']:,}）")
    lines.append(report["note"])
    if report["unknown_title_ids"]:
        lines.append(
            f"名前対応表に無い titleId が {len(report['unknown_title_ids'])} 件"
            "あります（unknown-<id> と表示）")
    lines.append("")
    lines.append("採用率(件数) 採用率(試合数加重) 平均枚数 掲載件数 カード")
    for card in report["cards"][:top]:
        name = card["name_en"] or f"unknown-{card['title_id']}"
        ja = japanese.get(name)
        display = f"{ja}（{name}）" if ja else name
        weighted = card["adoption_by_matches_percent"]
        weighted_text = f"{weighted:6.2f}%" if weighted is not None else "     -"
        lines.append(
            f"{card['adoption_by_decks_percent']:6.2f}%      "
            f"{weighted_text}          "
            f"{card['avg_copies_when_included']:.2f}    "
            f"{card['decks']:5d}   {display}")
    return "\n".join(lines)


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.top < 1:
        print("--top は1以上にしてください", file=sys.stderr)
        return 1
    try:
        if args.snapshot:
            path = Path(args.snapshot)
        else:
            path = common.latest_snapshot(args.data_dir, decks=True)
            if path is None:
                raise FetchError(
                    "デッキ入りスナップショットがありません。"
                    "先に fetch.py --decks で取得してください")
        snapshot = common.load_snapshot(path)
        report = build_adoption(snapshot, args.archetype, args.board,
                                args.rank_band)
        japanese = load_japanese_names(
            args.card_db,
            [c["name_en"] for c in report["cards"] if c["name_en"]])
        for card in report["cards"]:
            card["name_ja"] = japanese.get(card["name_en"])
    except FetchError as exc:
        print(f"止めました: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_text(report, args.top, japanese))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

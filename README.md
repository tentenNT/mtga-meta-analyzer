# mtga-meta-analyzer

MTG Arenaのスタンダード環境（アーキタイプの使用率、勝率、デッキ構成）を
解析する道具。仕様は [SPEC.md](SPEC.md) を参照。

現在の実装範囲は、無料で取得できる範囲、すなわちBo1（Ladder）・全ランクの
アーキタイプ集計の取得、一覧表示、期間比較と、
デッキリスト取得（Bronze〜Platinum）からのカード採用率まで。メタ期間は現在期間を既定とし、
期間IDの指定もできる。Bo3（Traditional_Ladder）のアーキタイプ集計は
情報源のプレミアム限定のため無料経路では取得できず、指定すると
通信せずに理由を表示して止まる。既存のBo3スナップショットがあれば
一覧表示はできる。現時点では実行時依存ライブラリはなし（Python標準ライブラリのみ）で動く（依存は `pyproject.toml` で管理する）。

## 使い方

```bash
# 取得してスナップショットへ保存する（同じ条件では6時間間隔）
python3 src/fetch.py
python3 src/fetch.py --period 775

# 最新スナップショットからアーキタイプ一覧を出す（通信しない）
python3 src/report.py --top 20
python3 src/report.py --event Ladder --period 775
python3 src/report.py --json

# 2つのスナップショットを比較する（通信しない）
python3 src/compare.py --old-period 775 --new-period 800
python3 src/compare.py data/snapshots/OLD.json data/snapshots/NEW.json
# OLD.json / NEW.json は実際のスナップショットファイル名に置き換える
python3 src/compare.py --old-period 775 --new-period 800 --json

# デッキリストも取得してカード採用率を出す
python3 src/fetch.py --decks
python3 src/decks.py --archetype mono-white-auras --top 30
python3 src/decks.py --rank-band p --top 30  # Platinum帯だけ
python3 src/decks.py --card-db /path/to/cards.sqlite3 --json
```

デッキリストの無料範囲はBronze〜Platinumのみで、Diamond・Mythicの
フィルターはプレミアム限定のため無料経路では取得できない。
採用率は掲載件数ベースと試合数加重の2通りを示し、分母は取得できた
掲載デッキ内である（完全性は未確認）。

取得中は進捗（各経路の取得開始、HTTP 202待機、再利用の旨）が
標準エラーへ表示される。取得結果は `data/snapshots/` に、取得条件と応答の元バイト列
（Base64とSHA-256）を含むJSONとして保存される。
連絡先URLをUser-Agentへ付けたい場合は環境変数
`MTGA_META_CONTACT` に設定する。

テストはネットワーク無しで回る。

```bash
python3 -m unittest discover -s tests
```

データ出典: [Untapped.gg](https://mtga.untapped.gg/) の分析API。
公式公開APIではないため、取得経路は予告なく変わる可能性がある。
取得は明示コマンドでのみ行い、結果は手元のスナップショットとして保存する。
取得データそのものはリポジトリに含めない。

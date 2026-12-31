# mtga-meta-analyzer

MTG Arenaのスタンダード環境（アーキタイプの使用率、勝率、デッキ構成）を
解析する道具。仕様は [SPEC.md](SPEC.md) を参照。

現在の実装範囲は、Bo1（Ladder）／Bo3（Traditional_Ladder）・全ランクの
アーキタイプ集計の取得と一覧表示まで。メタ期間は現在期間を既定とし、
期間IDの指定もできる。現時点では実行時依存ライブラリはなし（Python標準ライブラリのみ）で動く（依存は `pyproject.toml` で管理する）。

## 使い方

```bash
# 取得してスナップショットへ保存する（同じ条件では6時間間隔）
python3 src/fetch.py
python3 src/fetch.py --event Traditional_Ladder
python3 src/fetch.py --event Traditional_Ladder --period 776

# 最新スナップショットからアーキタイプ一覧を出す（通信しない）
python3 src/report.py --top 20
python3 src/report.py --event Traditional_Ladder --period 776
python3 src/report.py --json
```

取得結果は `data/snapshots/` に、取得条件と応答の元バイト列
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

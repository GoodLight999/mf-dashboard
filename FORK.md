# FORK.md — GoodLight999/mf-dashboard（フォーク適応）

上流: https://github.com/hiroppy/mf-dashboard （MIT）。**改変は最小・新規ファイル追加優先。**

## 追加した設定（環境変数）

| 変数 | 既定 | 意味 |
|---|---|---|
| `MF_BASE_HOST` | `moneyforward.com` | ME本体の接続先ホスト。`mizuho.x.moneyforward.com` 等に切替可能。実装: `packages/meta/src/urls.ts` |
| `MF_ID_BASE_HOST` | `id.<MF_BASE_HOST>` | MFIDログインのホスト（みずほ版の実際のURL構造は実クロール時に要確認） |
| `MF_ENABLE_WRITES` | 無効 | `1` の時だけカテゴリ反映などの書き込み系を許可。ガード実装: `packages/meta/src/writes.ts`、適用箇所: `apps/crawler/src/category-decision/apply.ts` |

URLは `packages/meta/src/urls.ts` の1ファイルに集約されているため、接続先の改修はそこだけで完結する。

## 運用（このリポジトリ外・/root/ops/moneyforward/）

- `bin/upstream-sync.sh` — 週次cronが `git fetch upstream` → 差分通知（Telegram）→ `--merge`で `merge --no-ff` + push。コンフリクト時は中断して通知。
- 週次cronは登録済み: hermes cronjob `mf-fork-upstream-sync`（id `846bd32fb13a`、毎週月 09:00 JST、no_agent・LLMなし）。2026-10-28 に `--check-only` 実行実測（差分なし・exit 0）。
- `bin/run-mf.sh <label> <cmd...>` — クロール実行ラッパー。**2回連続失敗でTelegram通知**（12時間スロットル）。TSUKUMO側のクロールcronはこれ経由で呼ぶ。
- `bin/mf-notify.sh` — Telegram通知（`hermes -p default send` 経由・トークンは置かない）。

## 静的配信構成（VPSは見せるだけ）

- 静的書き出しは上流内蔵の `build:demo`（`DEMO_MODE=true` → `output:"export"`、APIルート無効）を使用。
- ビルドはTSUKUMO側で実施し、生成物 `apps/web/out/` をSCP（`*.tmp` 経由で `mv` 原子置換）→ VPS nginxで配信。
- 鮮度表示: `scripts/stamp-freshness.mjs`（ビルド後に `out/index.html` へ「最終更新」バナーを差し込み）。
- 資産レポート（`/report`）: ビルド前に `python3 tools/asset_summary_text.py "$DB_PATH" > apps/web/data/asset-report.txt` を実行する（ページはこの1枚を `<pre>` 表示。未生成なら案内文のみ出て上流のビルドは壊れない）。外部資産（Binance/BITPOINT/Zerion/BitLending）は事前に `python3 tools/import_external_assets.py --db "$DB_PATH"` で取り込む。**クロールが新しいスナップショットを作るたびに再実行が必須**（クローラは外部口座を知らないため）。取り消しは `--remove-ext`。取り込みは当日（最新日付）の `asset_history` / `asset_history_categories` にも ext 分を反映する（トップと /bs の総資産・内訳。冪等・過去日は触らない）。
- 既存ソースへの変更（1行）: `apps/web/src/lib/url.ts` の `KNOWN_PATHS` へ `report` を追加 — これが無いと `/report` がグループIDと解釈され `[groupId]` ルーティング・サイドバーのアクティブ判定が壊れるため。
- 公開は Cloudflare Tunnel + Access（本人Googleアカウントのみ許可）。

## 課金ポリシー

LLMは `AI_PROVIDER`/`AI_MODEL`/`AI_API_KEY` で指定。
既存のサブスク互換エンドポイントへ向ければ追加課金0。従量課金の直接利用はしない。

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
- ビルドはTSUKUMO側で実施し、生成物 `apps/web/out/` を `rsync -a --delete` で `VPS:/root/mf-data/site/` へ反映する（ビルド・rsyncが失敗したときは前回サイトがそのまま残る）。
- VPS側の配信は nginx ではなく **cloudflared tunnel → `127.0.0.1:8794` → systemd `mf-report.service`**（`ExecStart=/usr/bin/python3 -m http.server 8794 --bind 127.0.0.1 --directory /root/mf-data/site`・enabled/active・`Restart=always`。ループバックのみのバインドで外部直叩き不可）。再起動時の自動起動もこの systemd ユニットが担う（旧・root crontab の `@reboot` http.server 8794 行は systemd との二重起動になるため 2026-10-29 に削除済み。`crontab -l` に 8794 行は無いことを実測）。
- nginx は inactive（unit は not-found）・`/var/www/mf` は存在しない。`bin/deploy-static.sh`（`/root/ops/moneyforward/bin/`・`/var/www/mf` + `publish` サブコマンド想定）は **参考・未使用** の旧 nginx 経路（削除はしていない）。
- 鮮度表示: `scripts/stamp-freshness.mjs`（ビルド後に `out/index.html` へ「最終更新」バナーを差し込み）。
- 資産レポート（`/report`）: ビルド前に `python3 tools/asset_summary_text.py "$DB_PATH" > apps/web/data/asset-report.txt` を実行する（ページはこの1枚を `<pre>` 表示。未生成なら案内文のみ出て上流のビルドは壊れない）。**`/report` の中身はビルド時にこのファイルを埋め込むため、このファイルを更新しないと前日内容で固定される。** 外部資産（Binance/BITPOINT/Zerion/BitLending）は事前に `python3 tools/import_external_assets.py "$DB_PATH" --snapshot <snapshot.json>` で取り込む（**DBは位置引数・`--db` は不可** — argparse が unrecognized arguments で拒否するのを実測）。**クロールが新しいスナップショットを作るたびに再実行が必須**（クローラは外部口座を知らないため）。取り消しは `--remove-ext`。取り込みは当日（最新日付）の `asset_history` / `asset_history_categories` にも ext 分を反映する（トップと /bs の総資産・内訳。冪等・過去日は触らない）。
- 既存ソースへの変更（1行）: `apps/web/src/lib/url.ts` の `KNOWN_PATHS` へ `report` を追加 — これが無いと `/report` がグループIDと解釈され `[groupId]` ルーティング・サイドバーのアクティブ判定が壊れるため。
- 公開URL: `https://mf-40b2b3.saugdode.net`（ビルド時の `DASHBOARD_URL` と一致）。手前は Cloudflare Tunnel + Access（本人Googleアカウントのみ許可）。実測（2026-10-29）: トップ 200・`/moneyforward.db` は 404（DB露出なし）。
- 毎晩の流れ（TSUKUMO `~/mf-work/bin/mf-daily-sync.sh`、cron 06:30・失敗2回連続でTelegram通知）: crawler（みずほ版ホスト・読み取り専用）→ VPS から `portfolio_snapshot.json` を pull（原子置換）→ 外部資産をDBへ冪等取り込み → `asset-report.txt` 再生成 → DB と平文レポートを VPS `/root/mf-data` へ `.incoming-*` + `mv` で原子的差し替え → `next build`（`DB_PATH=../../data/moneyforward.db DEMO_MODE=true DASHBOARD_URL=https://mf-40b2b3.saugdode.net`）→ `rsync -a --delete out/ → VPS:/root/mf-data/site/`。
- 平文レポート `asset_report.txt` は配信ツリーの外（`/root/mf-data/asset_report.txt`）に置かれ、`rsync --delete` の影響を受けない。`/root/mf-data/public/asset_report.txt` はそこへの symlink。

## 課金ポリシー

LLMは `AI_PROVIDER`/`AI_MODEL`/`AI_API_KEY` で指定。
既存のサブスク互換エンドポイントへ向ければ追加課金0。従量課金の直接利用はしない。

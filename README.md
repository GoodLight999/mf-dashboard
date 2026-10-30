<div align="center">
  <img src="apps/web/public/logo.png" alt="MoneyForward Me Dashboardのロゴ" width="120">
  <h1>MoneyForward Me Dashboard</h1>
  <p>Money Forward MEのデータ取得・更新・可視化を自動化するダッシュボード</p>
</div>

Money Forward MEの家計・資産・投資データを定期的に取得し、Webダッシュボードで確認できる。更新結果の通知、取引カテゴリの自動決定、AIアシスタントからのデータ照会にも対応する。

[デモを見る](https://mf-dashboard-demo.vercel.app/) · [本番環境をセットアップする](docs/setup.md)

## 主な機能

### 金融機関の情報を自動更新

crawlerコンテナ内のsupercronicが、登録金融機関の「一括更新」を定期的に実行して完了を監視する。既定の実行時刻は毎日6:30と15:30。

### 更新結果をSlackやDiscordへ通知

通知先を設定すると、更新結果や前日との差分をSlackまたはDiscordへ投稿できる。

<img src="./.github/assets/slack.png" alt="Slackに投稿された更新結果" width="420" />

### 家計・資産情報を可視化

予算機能を除くダッシュボードの表示を、[公開デモ](https://mf-dashboard-demo.vercel.app/)で確認できる。

| 月次画面                                                                     | ダッシュボード                                                                             |
| ---------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------ |
| <img src="./.github/assets/demo-month.png" alt="月次収支画面" width="600" /> | <img src="./.github/assets/demo-dashboard.png" alt="資産ダッシュボード画面" width="600" /> |

### スクレイピング処理をフックで拡張

スクレイピング中に独自のスクリプトを実行できる。MoneyForward Meでなにか処理を挟み込みたいときに利用する。

### 未分類取引のカテゴリを自動決定

`data/category-rules.json`を用意すると、新規の未分類取引へ固定ルールを適用できる。ルールに一致しない取引には、任意でLLMによる推論も利用できる。決定したカテゴリはMoneyForward MEへ反映し、対象月を再取得してデータベースへ保存する。

[カテゴリ決定機能を設定する](docs/setup.md#未分類取引のカテゴリ決定)

### AIによる財務インサイトと家計データ照会

インサイトページでは、取得した家計データをもとに、貯蓄の健全性、収支バランス、支出パターン、投資パフォーマンス、負債状況を分析する。財務健全性スコアや主要な指標に加えて、AIが生成した要約と各項目へのコメントをまとめて確認できる。

Webアプリ右下の家計AIチャットでは、「先月の食費はいくら？」「資産が前月からどのくらい増えた？」といった質問を自然言語で入力できる。選択中のグループに保存された家計・資産・投資データを参照し、回答に必要な集計や比較を行うため、画面を行き来せずに知りたい情報を調べられる。

ローカルのSQLiteデータは、read-onlyの[MCPサーバー](apps/mcp/README.md)を通じてCodexやClaude DesktopなどのMCPクライアントから直接照会することもできる。

| 財務インサイト                                                                     | 家計AIチャット                                                                  |
| ---------------------------------------------------------------------------------- | ------------------------------------------------------------------------------- |
| <img src="./.github/assets/ai-insight.png" alt="財務インサイト画面" width="600" /> | <img src="./.github/assets/ai-chat.png" alt="家計AIチャット画面" width="600" /> |

### 複利シミュレーション

積立額や取崩額、年金などの条件を設定し、モンテカルロ法で資産推移をシミュレーションできる。[公開サイト](https://asset-melt.party/)でも利用可能。

<img src="./.github/assets/simulator.png" alt="複利シミュレーション画面" />

## システム構成

Docker Composeで次の3サービスを動かす。

- **web**: SQLiteのデータを表示するNext.jsアプリ
- **crawler**: Money Forward MEからデータを取得し、SQLiteへ保存するPlaywrightアプリ
- **cloudflare**: Cloudflare Tunnelへ接続し、認証済みユーザーへWebアプリを公開

```mermaid
flowchart TD
    U[利用者] -->|Cloudflare Accessで認証| T[Cloudflare]
    T --> W[web]
    W -->|手動更新| C[crawler]
    S[supercronic<br/>6:30 / 15:30 JST] --> C
    O[1Password<br/>認証情報とOTP] --> C
    C --> M[Money Forward ME]
    M --> C
    C -->|保存| D[(SQLite)]
    D -->|読み取り| W
    C -->|表示を更新| W
```

SQLiteはwebとcrawlerで共有する。外部アクセスはCloudflare TunnelとAccessで保護し、Googleログインとメールアドレスの許可リストを通過したユーザーだけに限定する。詳しい構築手順は[セットアップガイド](docs/setup.md)を参照。

## zvault スナップショット生成（フォーク追加・t_12ebbaaf）

`tools/export_zvault_snapshot.py` は `data/moneyforward.db` を読み取り専用で開き、旧資産レポートサイト（zvault）用の `portfolio_snapshot.json` を **Zaim と同一スキーマ**で生成する（Zaim API は 2026-12-07 停止のため供給元を MoneyForward へ差し替え。zvault 側の画面コードは無変更）。

```
python3 -B tools/export_zvault_snapshot.py data/moneyforward.db --out data/zvault-portfolio-snapshot.json
```

写像規則（詳細はツール冒頭のdocstringが正。変更時は両方を更新する）:

- **対象**: group 0 の「holding_values を持つ最新 daily_snapshots」1件。金額は `holding_values.amount`（円）のみから計算。
- **securities**: 金融機関カテゴリ「証券」の口座＝1グループ（`zaim_sec_rakuten` / `zaim_sec_sbi` / `*moomoo*` は app.py の表示名対応表に合わせる。未知の証券口座は口座名をキーにする）。「年金」カテゴリと unknown 口座の資産カテゴリ「年金」は `zaim_sec_nrk` に統合。
- **crypto**: 資産カテゴリ「暗号資産」の行（MF 本体内の手動登録。2026-10-30 以降の正本。unknown 口座に落ちるため `provider` は "-"）。旧 `ext:` 口座（金融機関カテゴリ「暗号資産・FX・貴金属」・`tools/import_external_assets.py` は同日廃止）も引き続き受け付ける。`quantity` は MF に数量列が無いため `""`（数量は名称文字列に内包）。
- **cash**: 「銀行」の口座（＋カード/通販/電子マネーの資産行・通常0円）。
- **points**: 資産カテゴリ「ポイント・マイル」の行。
- **liabilities**: `type='liability'` の全行を計上（Zaim 時代の調整用/メモ行は MF に存在しないため `included_in_net` は常に true）。
- **検算内蔵**: 未分類の資産行があれば生成せず落ちる／`net_total` ＝ Σ資産−Σ負債 ＝ net_breakdown 合計／各セクション total ＝ 保有行合計／同日の `asset_history.total_assets` と突合（MF公式履歴値は未丸め内部値のため丸め済み明細合計と MF 自身のページ間でも数円〜十数円ずれる → 許容差 50円・差は meta `asset_history_delta` に記録。構造的エラーは45万円規模で検知）。超過時は stderr 1 行＋exit 1。
- **スキーマ契約検証（キー差分0の自動保証）**: 生成のたびに出力JSONの全スキーマパス（配列は `[]` 正規化・型名の集合込み）を基準 `tools/zvault_snapshot_schema.json`（旧Zaim実物 `/var/lib/zvault/portfolio_snapshot.json.zaim-final-20261029` から `tools/gen_zvault_schema_baseline.py` で生成・2026-10-30時点で201パス・値は含まない）と突合し、欠落/追加/型差が1つでもあれば stderr 1 行＋exit 1 で落ちる。基準を作り直すときだけジェネレータを実物に再実行し、差分をレビューで明示する。

暫定値（provisional）— 旧キー契約を維持するための埋め値。MF の DB に対応データが無い項目。キーは消さず旧と同じ型で埋める（捏造しない。「値なし」を型が合う中立値で表現）:

| キー | 暫定値 | 理由 |
|---|---|---|
| `crypto.holdings[].earn_type` | `"spot"` | MFにearn区分の列が無い。app.py の省略時表示 `h.get('earn_type','spot')` と同一文字列のため画面は従来と1文字も変わらない |
| `crypto.holdings[].apy` | `""` | MFに項目が無い（app.py 未参照） |
| `crypto.holdings[].position_id` | `""` | 同上 |
| `securities.zaim_sec_moomoo.holdings[].amount` | `""` | MFに口数が無い。app.py は `None/""/"1"` を口数非表示扱いのため画面不変 |
| `securities.zaim_sec_nrk.holdings[].amount` | `""` | 同上 |
| `securities.zaim_sec_nrk.holdings[].current_price` | `""` | MFに基準価額が無い。app.py の取得価額推定は実値のときだけ働き `""` は `_f()` で 0.0 ＝ 従来どおり推定対象外 |
| `living_expenses` 内部の全数値 | `0`／`""`／ラベル付きプレースホルダ | Zaim取引明細依存でMFのDBには家計データが無い。全キーを旧構造（12か月分・balance_view・card_reconciliation・definitions 8文字列は旧実物からの原語引用）のまま出す。app.py は `living_expenses` を参照しない（grep 実測）ため画面への影響はゼロ |

上記以外のMFで取得できる値はすべて実値（例: nrk の `acquisition_price` は avg_cost_price から実値を出す）。

日次運用は TSUKUMO の `~/mf-work/bin/mf-daily-sync.sh` step 3.7 が、生成 → VPS `/var/lib/zvault/` へ原子的差し替え（`.incoming-` → `install -o zvault` → `mv`）→ 当日分の `portfolio_history/YYYY-MM-DD.json` 保存までを既存の失敗カウンタ／2回連続通知の仕組みに乗せて実行する。

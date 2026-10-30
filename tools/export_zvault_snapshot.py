#!/usr/bin/env python3
"""moneyforward.db から zvault 用 portfolio_snapshot.json を生成する (Zaim→MF 移行)。

zvault (旧資産レポートサイト) は /var/lib/zvault/portfolio_snapshot.json を
表示するだけで画面コードは Zaim 時代のまま。このツールは MoneyForward(みずほ版)
クローラの SQLite (data/moneyforward.db) を読み、**旧スナップショットと同一の
キー契約**のスナップショットを生成して差し替える (t_12ebbaaf・2026-10-29/30)。

使い方:
    python3 tools/export_zvault_snapshot.py                      # data/moneyforward.db → stdout
    python3 tools/export_zvault_snapshot.py data/moneyforward.db --out data/zvault-portfolio-snapshot.json
    python3 tools/export_zvault_snapshot.py --group 0 --out -

std lib のみ / DB は読み取り専用 (URI mode=ro) / 出力は決定的 (同じ DB なら
generated_at を除き同一バイト)。

======================================================================
スキーマ契約 (キー差分0の自動保証) — 仕様の正
======================================================================
基準: 旧Zaimスナップショット実物 (退避 /var/lib/zvault/
portfolio_snapshot.json.zaim-final-20261029・SHA256 bf84385e…) から
tools/gen_zvault_schema_baseline.py で作った tools/zvault_snapshot_schema.json
(201 スキーマパス・パスと型のみで金額等の値は含まない)。

生成のたびに出力JSONのスキーマ (配列は [] 正規化・dict のみ .key で降下・
型名の集合を比較) を基準と突合し、欠落/追加/型差が 1 つでもあれば
stderr 1 行 + exit 1 で落ちる (出力ファイルは書かない)。
つまりキー契約はツールに内蔵された検証で毎回強制される。
基準を作り直すときだけ gen_zvault_schema_baseline.py を実物に対して
再実行し、差分をレビューで明示すること。

======================================================================
写像規則 (MF → zvault スナップショット) — 値の正
======================================================================
前提: group 0 の「holding_values を持つ最新 daily_snapshots」1 件を対象にする
      (tools/asset_summary_text.py の pick_snapshot と同じ選び方)。
      金額は holding_values.amount (円・int) のみから計算する。

1. securities (証券・確定拠出):
   - 金融機関カテゴリ「証券」の口座 → 1 口座 = 1 グループ。
     グループキーは app.py の表示名対応表に合わせる:
       楽天証券 → zaim_sec_rakuten / SBI証券 → zaim_sec_sbi /
       名前に moomoo を含む口座 → zaim_sec_moomoo / 年金カテゴリ → zaim_sec_nrk
     対応表に無い証券口座は口座名そのものをキーにする (schema 契約違反として
     検証が落ちる。グループ追加は基準を作り直す明示変更が必要)。
   - 金融機関カテゴリ「年金」+ 金融機関カテゴリ無し口座の資産カテゴリ「年金」
     (クローラが mf_id=unknown 口座に落とす確定拠出分) → zaim_sec_nrk に統合。
   - 保有行: symbol=holdings.name / jpy_value=holding_values.amount /
     amount=quantity(口数) / current_price=unit_price / acquisition_price=avg_cost_price
     (Zaim スナップショットと同じく amount・価格系は文字列で出す)。
   - 旧キー契約で必須だが MF に実値が無いものは空文字 "" で出す (下表)。
2. crypto (暗号資産):
   - 資産カテゴリ「暗号資産」の行 (MF 本体内の手動登録。2026-10-30 以降の正本。
     unknown 口座に落ちるため provider は口座名 "-" の小文字) と、金融機関カテゴリ
     「暗号資産・FX・貴金属」(旧 ext: 口座 = Binance/BITPOINT/Zerion/BitLending。
     tools/import_external_assets.py は廃止・t_cfe76fd7) の両方を受け止める
     → provider=口座名小文字 / symbol=holdings.name / jpy_value=amount /
     quantity=quantity (MF手動登録は数量列が無く ""・下記暫定値表)。
   - MF には earn 区分の列が無いため earn_type は全行 "spot" (app.py の
     h.get('earn_type','spot') の省略時表示と同一文字列で、画面は変わらない)、
     apy/position_id は "" (app.py は参照しない)。0 円行も Zaim 時代同様に残す。
3. cash (現金):
   - 金融機関カテゴリ「銀行」の口座 → institution=口座名 / jpy_value=口座内の
     保有合計。資産行が 1 行も無い口座は出さない (Zaim 時代の 0 円行リストは再現しない)。
   - カード/通販/電子マネー・プリペイド カテゴリの「資産」行 (PayPay残高等・通常 0 円)
     も Zaim 時代の cash 扱いに合わせて cash へ入れる (口座名単位)。
4. points (ポイント):
   - 資産カテゴリ「ポイント・マイル」の行 → symbol=holdings.name / jpy_value=amount。
     金融機関カテゴリ「ポイント」の口座行も同様にここへ入れる。
5. liabilities (負債):
   - holdings.type='liability' の全行 (DB は正の値で保管)。name="口座名 保有名" /
     jpy_value=amount / included_in_net=True (MF に Zaim 時代の調整用・メモ行は
     存在しないため常に計上)。
6. どの分類にも属さない資産行が 1 行でもあったら**生成せず落ちる** (黙って
   other へ退けることをしない — 写像漏れを検知するため)。

======================================================================
暫定値 (provisional) — 旧キー契約を維持するための埋め値一覧
======================================================================
MF の DB に対応データが無い項目。キーは消さず、旧と同じ型で埋める。
捏造はしない (「値なし」を型が合う中立値で表現し、ここに列挙する):

  crypto.holdings[].earn_type             "spot"  MFにearn区分の列が無い。
      app.py:1360 h.get('earn_type','spot') の省略時表示と同一文字列なので
      画面表示は従来(キー省略時)と1文字も変わらない。
  crypto.holdings[].apy                   ""      MFに項目が無い (app.py 未参照)。
  crypto.holdings[].position_id           ""      同上。
  crypto.holdings[].quantity              ""      MF手動登録の暗号資産に数量列が無い
      (quantity NULL → amount キー不付・KeyError実測 2026-10-30)。数量は名称文字列
      (例 BTC(BitL)0.00612971) に内包される。実値があれば (旧 ext: 取込値) そちら。
  securities.zaim_sec_moomoo.holdings[].amount      ""  MFに口数が無い。
      app.py:940 は amount が None/""/"1" のとき口数非表示のため画面は不変。
  securities.zaim_sec_nrk.holdings[].amount         ""  同上。
  securities.zaim_sec_nrk.holdings[].current_price  ""  MFに基準価額が無い。
      app.py の取得価額推定は amount/current_price が実値のときだけ働き、
      "" は _f() で 0.0 になるため推定対象外 (従来どおり集計外)。
  living_expenses 内部の全数値            0       Zaim取引明細依存でMFのDBには
      家計データが無い。全キーを旧構造のまま出し、数値は 0・未取得の文字列は
      ""・説明文字列には「暫定値」と明記。app.py は living_expenses を
      参照しない (grep 実測 2026-10-29) ので画面への影響はゼロ。

検算 (不一致時は stderr 1 行 + exit 1・出力ファイルは書かない):
   a. 全資産行が securities/crypto/cash/points に割当て済み (未分類 0)
   b. net_total == Σ資産行 − Σ負債行 == net_breakdown 合計
   c. 各セクション total == その保有行合計
   d. スナップショット日と同じ日付の asset_history.total_assets があれば
      Σ資産行と差が MF_AGG_DELTA_TOLERANCE (50円) 以内であること。MF公式履歴値は
      未丸め内部値のため丸め済み明細合計と MF 自身のページ間でも数円〜十数円違う
      (実測 2026-10-30: 履歴 6,711,791 / 明細合計 6,711,785・差6円)。差は meta の
      asset_history_delta に記録。構造的エラー (欠落・二重計上) は45万円規模で検知。
      無い日は案内のみでスキップ)
   e. スキーマ契約: 出力の全パス/型 == 基準 201 パス (上記)
"""

from __future__ import annotations

import argparse
import calendar
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB = os.path.join(REPO_ROOT, "data", "moneyforward.db")
DEFAULT_GROUP = "0"
RULE_VERSION = "moneyforward-networth-rules-v1"
# MF公式履歴値 (bs/history) と保有明細行合計の許容差 (円)。MFは未丸め内部値で
# 履歴を出すため、丸め済み明細の合計と MF 自身のページ間でも数円〜十数円違う
# (実測 2026-10-30: bs/history 6,711,791 / portfolio資産総額行 6,711,784 / 明細合計
# 6,711,785)。構造的エラー (暗号資産の欠落・二重計上) は45万円規模で検知できる。
MF_AGG_DELTA_TOLERANCE = 50
TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
SCHEMA_BASELINE_PATH = os.path.join(TOOLS_DIR, "zvault_snapshot_schema.json")

# app.py の sec_names 表示対応表に合わせたグループキー (画面コード無変更のため)
SEC_GROUP_BY_ACCOUNT = {"楽天証券": "zaim_sec_rakuten", "SBI証券": "zaim_sec_sbi"}
SEC_GROUP_MOOMOO = "zaim_sec_moomoo"
SEC_GROUP_NRK = "zaim_sec_nrk"
SEC_GROUP_ORDER = [SEC_GROUP_BY_ACCOUNT["楽天証券"], SEC_GROUP_BY_ACCOUNT["SBI証券"],
                   SEC_GROUP_MOOMOO, SEC_GROUP_NRK]

# 保有 1 行の分類結果
SEC = "securities"
CRYPTO = "crypto"
CASH = "cash"
POINTS = "points"
LIAB = "liabilities"

# 旧キー契約で必須だが MF に実値が無い保有行キー → 空文字の暫定値で出す
# (実値が取れるようになったら自動そちらを使う。キー自体は常に存在させる)
GROUP_CONTRACT_KEYS = {
    SEC_GROUP_MOOMOO: ("amount",),
    SEC_GROUP_NRK: ("amount", "current_price"),
}

# crypto の旧キー契約キー (MF に列が無い区分メタ)
CRYPTO_EARN_TYPE_PLACEHOLDER = "spot"  # app.py の省略時表示と同一文字列


class CheckError(Exception):
    """検算不一致。1 行だけ stderr へ出して終了する。"""


def connect_ro(db_path: str) -> sqlite3.Connection:
    if not os.path.exists(db_path):
        raise SystemExit(f"DB が見つかりません: {db_path}")
    uri = "file:" + os.path.abspath(db_path) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def pick_snapshot(conn: sqlite3.Connection, group_id: str) -> sqlite3.Row:
    """holding_values を持つ最新スナップショット (asset_summary_text.py と同一基準)。"""
    row = conn.execute(
        """
        SELECT s.id AS id, s.date AS date, s.group_id AS group_id,
               s.updated_at AS updated_at
        FROM daily_snapshots s
        WHERE s.group_id = ?
          AND EXISTS (SELECT 1 FROM holding_values hv WHERE hv.snapshot_id = s.id)
        ORDER BY s.date DESC, s.id DESC
        LIMIT 1
        """,
        (group_id,),
    ).fetchone()
    if row is None:
        raise SystemExit(f"holding_values を持つスナップショットがありません (group_id={group_id})")
    return row


def load_rows(conn: sqlite3.Connection, snapshot_id: int) -> list[dict]:
    """スナップショット時点の全明細 (資産+負債) を分類用の素の形で返す。"""
    rows = conn.execute(
        """
        SELECT h.id            AS hid,
               COALESCE(a.mf_id, '') AS mf_id,
               a.name          AS account,
               ic.name         AS inst_cat,
               ac.name         AS asset_cat,
               h.name          AS name,
               h.code          AS code,
               h.type          AS type,
               hv.amount       AS amount,
               hv.quantity     AS quantity,
               hv.unit_price   AS unit_price,
               hv.avg_cost_price AS avg_cost_price
        FROM holding_values hv
        JOIN holdings h  ON h.id = hv.holding_id
        JOIN accounts a  ON a.id = h.account_id
        LEFT JOIN institution_categories ic ON ic.id = a.category_id
        LEFT JOIN asset_categories ac ON ac.id = h.category_id
        WHERE hv.snapshot_id = ?
        ORDER BY h.id
        """,
        (snapshot_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def sec_group_key(account: str) -> str:
    if account in SEC_GROUP_BY_ACCOUNT:
        return SEC_GROUP_BY_ACCOUNT[account]
    if "moomoo" in account.lower():
        return SEC_GROUP_MOOMOO
    return account  # 未知の証券口座は口座名をキーにする (スキーマ契約で落ちる)


def classify(r: dict) -> tuple | str | None:
    """資産/負債 1 行の行き先を返す。('liabilities' | 'cash' | 'points' | 'crypto'
    | ('securities', group_key))。未分類は None を返す。"""
    icat, acat = r["inst_cat"], r["asset_cat"]
    if r["type"] == "liability":
        return LIAB
    if icat == "証券":
        return (SEC, sec_group_key(r["account"]))
    if icat == "年金" or (icat is None and acat == "年金"):
        return (SEC, SEC_GROUP_NRK)
    if icat in ("銀行", "カード", "通販", "電子マネー・プリペイド") or (
            icat is None and acat == "預金・現金"):
        return CASH
    if icat == "ポイント" or (icat is None and acat == "ポイント・マイル"):
        return POINTS
    if icat == "暗号資産・FX・貴金属" or (icat is None and acat == "暗号資産"):
        return CRYPTO
    return None


def fmt_num(x) -> str:
    """数値を Zaim スナップショット風の文字列へ (整数は整数表記・実数は最短浮動表記)。"""
    if x is None:
        return ""
    f = float(x)
    if f == int(f):
        return str(int(f))
    return repr(f)


def holding_entry(r: dict) -> dict:
    """securities/crypto 共通の保有 1 行を組立てる。"""
    e: dict = {"symbol": r["name"], "jpy_value": int(r["amount"])}
    if r["quantity"] is not None:
        e["amount"] = fmt_num(r["quantity"])
    if r["unit_price"] is not None:
        e["current_price"] = fmt_num(r["unit_price"])
    if r["avg_cost_price"] is not None:
        e["acquisition_price"] = fmt_num(r["avg_cost_price"])
    return e


# ----------------------------------------------------------------------
# living_expenses の暫定プレースホルダ (旧キー契約を 201 パス契約のまま維持。
# MF の DB は資産のみで Zaim のような取引明細・家計データを持たないため、
# 数値は全て 0・未取得の文字列は ""。app.py はこのセクションを参照しない
# (grep 実測 2026-10-29) ので画面への影響はゼロ。definitions の 8 文字列は
# 旧実物からの原語引用 — 集計定義の文書でありデータではない)。
# ----------------------------------------------------------------------
LE_EXPENSE_CATEGORIES = (
    "-", "その他", "エンタメ", "交通", "交際費", "住まい", "医療・保険",
    "大型出費", "日用雑貨", "未分類", "税金", "美容・衣服", "通信", "食費",
)
LE_INCOME_CATEGORIES = (
    "その他収入 (その他)", "その他収入 (臨時収入)", "利息", "報酬・事業収入", "給与",
)
LE_EXCLUDED_EXPENSES = (
    "カード決済引落 (二重計上防止除外)", "口座間振替 (ことら送金除外)",
    "暗号資産・JPYC等 (投資元本除外)", "現金引出 (振替除外)",
    "証券積立・株式買付等 (投資元本除外)", "証券関連出金 (投資元本除外)",
    "電子マネーチャージ (振替除外)",
)
LE_EXCLUDED_INCOMES = (
    "口座間振替 (ことら送金)", "暗号資産・JPYC資金移動",
    "証券自動スイープ (投資資金移動)", "電子マネー移動 (コインプラス)",
)
LE_DEFINITIONS = {
    "scope": "証券・暗号資産の相場変動や投資元本移動と分離した、暮らしのお金の増減（推定）および実収支",
    "real_income": "口座に入金実績として確認できた給与・事業報酬・利息等（証券自動スイープ・暗号交換・口座間送金は除外。未記録の収入を0と断定しない）",
    "living_expenses": "家計簿・カード利用明細から記録・取得できた日常消費支出（記帳漏れや現金払いの未記録があり得るため『記録分のみ』と明示し確定全額と偽らない）",
    "double_count_prevention": "クレジットカード利用分が個別支出として計上されているため、銀行口座からのカード引落（口座振替）は二重計上防止のため全額除外。引落額と記録利用明細の差（card_reconciliation）は時差と未記録利用を含む",
    "transfers_and_investments": "証券投信積立・株式買付代金・暗号資産取引所入金・JPYC等の投資元本出入金、自口座間ことら送金、ATM現金引出、電子マネーチャージは生活費・実収入から除外",
    "refunds": "返品・取消によるマイナス取引は該当費目に相殺計上し、返金調整額として明記",
    "uncategorized": "家計簿の未分類支出は黙って除外せず、未分類費目として生活費に全額算入",
    "balance_view": "残高履歴（現金・計上負債の合計値スナップショット）からの裏取り。収入入金・投資出金・カード引落・振替が混在し時差や集計外口座があるため、残高差から使った額（生活費）は分離算定できない。実測増減と根拠を別表示する",
}


def living_expenses_placeholder(snap_date: str, generated_at: str) -> dict:
    """旧構造どおりの living_expenses を全項目「暫定値」で組てて返す。

    months は旧実物と同じ 12 か月分 (スナップショット月を当月として過去へ)。
    配列の中身も空にしない: スキーマ基準は配列子 []. のキーを要求するため
    unmatched_records / unrecorded_moves にもラベル付きプレースホルダ 1 件を
    入れる (amount/delta は 0・ラベルで暫定値であることを明示)。
    """
    year, month = int(snap_date[:4]), int(snap_date[5:7])
    months = []
    for i in range(12):
        mm, yy = month - i, year
        while mm <= 0:
            mm += 12
            yy -= 1
        ym = f"{yy:04d}-{mm:02d}"
        months.append({
            "year_month": ym,
            "period_label": f"{yy}年{mm}月 (暫定値: MoneyForward移行により生活費集計は0埋め)",
            "start_date": f"{ym}-01",
            "end_date": f"{ym}-{calendar.monthrange(yy, mm)[1]:02d}",
            "is_current": i == 0,
            "is_partial": True,
            "real_income_total": 0,
            "real_income_breakdown": {k: 0 for k in LE_INCOME_CATEGORIES},
            "expense_total": 0,
            "expense_breakdown": {k: 0 for k in LE_EXPENSE_CATEGORIES},
            "net_cashflow": 0,
            "uncategorized_amount": 0,
            "refund_total": 0,
            "excluded_expense_total": 0,
            "excluded_expenses": {k: 0 for k in LE_EXCLUDED_EXPENSES},
            "excluded_income_total": 0,
            "excluded_incomes": {k: 0 for k in LE_EXCLUDED_INCOMES},
            "card_usage_recorded": 0,
            "card_usage_in_living": 0,
            "card_usage_excluded_elsewhere": 0,
            "card_debit_excluded": 0,
            "card_gap": 0,
            "tx_count": 0,
        })
    return {
        "status": "unavailable",
        "updated_at": generated_at,
        "latest_tx_date": "",
        "total_tx_count": 0,
        "months": months,
        "balance_view": {
            "window_start": "",
            "window_end": "",
            "snapshot_days": 0,
            "cash_start": 0,
            "cash_end": 0,
            "cash_delta": 0,
            "liabilities_start": 0,
            "liabilities_end": 0,
            "liabilities_delta": 0,
            "total_start": 0,
            "total_end": 0,
            "total_delta": 0,
            "recorded_net": 0,
            "recorded_flows": {
                "real_income": 0,
                "excluded_income": 0,
                "living_expense": 0,
                "card_debit": 0,
                "other_excluded": 0,
            },
            "unreconciled_diff": 0,
            "unmatched_records": [
                {"date": "", "amount": 0,
                 "label": "(暫定値) MoneyForward移行により生活費の照合明細は取得不可"},
            ],
            "unrecorded_moves": [
                {"date": "", "delta": 0},
            ],
            "conclusion": "(暫定値) MoneyForward移行に伴い残高からの裏取りは提供停止。全ての数値は0のプレースホルダ",
            "reason": "(暫定値) Zaim取引明細に依存する集計でMoneyForwardのDBには対応データが無い",
        },
        "card_reconciliation": {
            "card_usage_recorded_total": 0,
            "card_usage_in_living_total": 0,
            "card_usage_excluded_elsewhere_total": 0,
            "card_debit_excluded_total": 0,
            "card_gap_total": 0,
            "note": "(暫定値) MoneyForward移行によりカード利用と引落の照合は提供停止。数値は全て0のプレースホルダ",
        },
        "definitions": dict(LE_DEFINITIONS),
    }


# ----------------------------------------------------------------------
# スキーマ契約検証 (配列は [] 正規化) — gen_zvault_schema_baseline.py 参照
# ----------------------------------------------------------------------
def schema_paths(value, path="$", result=None):
    if result is None:
        result = {}
    result.setdefault(path, set()).add(type(value).__name__)
    if isinstance(value, dict):
        for key, child in value.items():
            schema_paths(child, path + "." + key, result)
    elif isinstance(value, list):
        for child in value:
            schema_paths(child, path + "[]", result)
    return result


def check_schema_contract(snapshot: dict) -> int:
    """出力スキーマを基準 (旧実物 201 パス) と突合。差分があれば落とす。"""
    if not os.path.exists(SCHEMA_BASELINE_PATH):
        raise CheckError(f"スキーマ基準ファイルがありません: {SCHEMA_BASELINE_PATH} "
                         f"(tools/gen_zvault_schema_baseline.py で作る)")
    with open(SCHEMA_BASELINE_PATH, encoding="utf-8") as f:
        baseline = {p: set(t) for p, t in json.load(f).items()}
    actual = schema_paths(snapshot)
    removed = sorted(baseline.keys() - actual.keys())
    added = sorted(actual.keys() - baseline.keys())
    type_diff = sorted(p for p in baseline.keys() & actual.keys()
                       if baseline[p] != actual[p])
    if removed or added or type_diff:
        parts = []
        if removed:
            parts.append(f"欠落{len(removed)}個 (例 {removed[0]})")
        if added:
            parts.append(f"追加{len(added)}個 (例 {added[0]})")
        if type_diff:
            parts.append(f"型差{len(type_diff)}個 (例 {type_diff[0]})")
        raise CheckError(
            f"zvaultスキーマ契約違反 (基準{len(baseline)}パス): " + "・".join(parts))
    return len(actual)


def build_snapshot(conn: sqlite3.Connection, group_id: str) -> tuple[dict, dict]:
    snap = pick_snapshot(conn, group_id)
    rows = load_rows(conn, snap["id"])

    sec_groups: dict[str, list[dict]] = {}
    cash_accounts: dict[str, int] = {}
    points_rows: list[dict] = []
    crypto_rows: list[dict] = []
    lia_rows: list[dict] = []
    unclassified: list[dict] = []
    assets_total = 0
    liab_total = 0

    for r in rows:
        dest = classify(r)
        amount = int(r["amount"])
        if dest is None:
            unclassified.append(r)
            continue
        if dest == LIAB:
            liab_total += amount
            lia_rows.append({"name": f'{r["account"]} {r["name"]}'.strip(),
                             "jpy_value": amount, "included_in_net": True})
        elif dest == CASH:
            assets_total += amount
            cash_accounts[r["account"]] = cash_accounts.get(r["account"], 0) + amount
        elif dest == POINTS:
            assets_total += amount
            points_rows.append({"symbol": r["name"], "jpy_value": amount})
        elif dest == CRYPTO:
            assets_total += amount
            e = {"provider": r["account"].lower()}  # 金融機関名=口座名 (Binance 等) の小文字
            e.update(holding_entry(r))
            # crypto のみ quantity キー (Zaim スナップショット/app.py の参照キーに合わせる)。
            # MF 本体内の手動登録暗号資産には数量列が無い (quantity NULL → holding_entry が
            # amount キーを付けない) ため、契約維持の空文字で出す (数量は名称に内包・t_cfe76fd7)。
            e["quantity"] = e.pop("amount", "")
            # 旧キー契約: MF に列が無い区分メタはプレースホルダで必ず出す
            # (earn_type は app.py の省略時表示 'spot' と同一文字列 → 画面不変)
            e["earn_type"] = CRYPTO_EARN_TYPE_PLACEHOLDER
            e["apy"] = ""
            e["position_id"] = ""
            crypto_rows.append(e)
        else:  # (SEC, group)
            _, key = dest
            assets_total += amount
            sec_groups.setdefault(key, []).append(holding_entry(r))

    if unclassified:
        sample = ", ".join(f'{u["account"]}/{u["asset_cat"]}/{u["name"]}' for u in unclassified[:3])
        raise CheckError(
            f"未分類の資産行が {len(unclassified)} 件 (写像規則の追加が必要): {sample}")

    # 各セクション: 金額降順・同点は元行順 (安定ソート) で決定的に並べる
    for key in sec_groups:
        sec_groups[key].sort(key=lambda e: -e["jpy_value"])
    sec_ordered = {k: sec_groups[k] for k in
                   [g for g in SEC_GROUP_ORDER if g in sec_groups]
                   + sorted(k for k in sec_groups if k not in SEC_GROUP_ORDER)}
    # 旧キー契約の数量・価格系: MF に実値が無ければ空文字で必ず出す (実値があればそちら)
    for key, required in GROUP_CONTRACT_KEYS.items():
        for e in sec_ordered.get(key, []):
            for k in required:
                if k not in e:
                    e[k] = ""
    sec_totals = {k: sum(e["jpy_value"] for e in v) for k, v in sec_ordered.items()}
    sec_empty = [k for k, v in sec_ordered.items() if not v]
    if sec_empty:
        raise CheckError(f"保有 0 件の証券グループが出ました: {sec_empty}")

    cash_institutions = sorted(
        ({"institution": a, "jpy_value": v} for a, v in cash_accounts.items()),
        key=lambda i: -i["jpy_value"])
    cash_total = sum(i["jpy_value"] for i in cash_institutions)
    points_rows.sort(key=lambda e: -e["jpy_value"])
    points_total = sum(e["jpy_value"] for e in points_rows)
    crypto_rows.sort(key=lambda e: -e["jpy_value"])
    crypto_total = sum(e["jpy_value"] for e in crypto_rows)
    lia_rows.sort(key=lambda e: -e["jpy_value"])
    lia_net = sum(e["jpy_value"] for e in lia_rows if e["included_in_net"])
    lia_total = sum(e["jpy_value"] for e in lia_rows)

    net_total = assets_total - liab_total
    breakdown = {
        "securities": sum(sec_totals.values()),
        "crypto": crypto_total,
        "cash": cash_total,
        "points": points_total,
        "liabilities": -lia_net,
        "other": 0,
    }

    # --- 検算 ---
    if sum(breakdown.values()) != net_total:
        raise CheckError(
            f"net_breakdown 合計 {sum(breakdown.values())} != net_total {net_total}")
    for k, v in sec_totals.items():
        if k in sec_ordered and v != sum(e["jpy_value"] for e in sec_ordered[k]):
            raise CheckError(f"securities.{k}: total {v} != 保有行合計")
    if crypto_total != sum(e["jpy_value"] for e in crypto_rows):
        raise CheckError("crypto: total != 保有行合計")
    if lia_total != lia_net:
        raise CheckError(f"負債の計上外行が存在 (total {lia_total} != 計上 {lia_net})")

    # MF 側の総資産 (asset_history 同日行) との突合。
    # 公式履歴値は未丸め内部値で、丸め済み保有行の合計とは MF 自身のページ間でも
    # 数円〜十数円ずれる → 許容差内なら OK とし、差を meta に記録する (実測差 6円)。
    hist = conn.execute(
        "SELECT date, total_assets FROM asset_history WHERE group_id=? ORDER BY date DESC LIMIT 3",
        (group_id,)).fetchall()
    same_day = next((h for h in hist if h["date"] == snap["date"]), None)
    asset_history_delta = None
    if same_day is not None:
        asset_history_delta = int(same_day["total_assets"]) - assets_total
        if abs(asset_history_delta) > MF_AGG_DELTA_TOLERANCE:
            raise CheckError(
                f"MF総資産不一致: asset_history[{snap['date']}]={same_day['total_assets']} "
                f"!= holding_values集計 {assets_total} "
                f"(差 {asset_history_delta:+d}円 > 許容 {MF_AGG_DELTA_TOLERANCE}円)")

    gen = f'{snap["updated_at"]}'  # スナップショット鮮度 (MF クローラ UTC ISO)
    now_jst = datetime.now(timezone.utc).astimezone().replace(microsecond=0).isoformat()
    # 現行 Zaim スナップショットと同じフラットキー形式 ("securities.<group>")
    db_gen = {f"securities.{k}": gen for k in sec_ordered}
    db_gen.update({"cash": gen, "points": gen, "liabilities": gen})

    snapshot = {
        "generated_at": now_jst,
        "securities": {k: {"total": sec_totals[k], "holdings": sec_ordered[k]}
                       for k in sec_ordered},
        "crypto": {
            "total": crypto_total,
            "holdings": crypto_rows,
            "earn_note": "MF経由では staking/earn の区分を取得できないため earn_type は "
                         "全行 'spot' (app.py の省略時表示と同一文字列で画面不変)。"
                         "apy/position_id は空文字の暫定値",
            "sync_note": "暗号資産は zaim-sync の portfolio_snapshot.json を "
                         "mf-dashboard tools/import_external_assets.py が ext: 口座へ取込んだ値 "
                         "(取引所API直取得への恒久移行は未着手)",
        },
        "cash": {"total": cash_total, "institutions": cash_institutions},
        "points": {"total": points_total, "rows": points_rows},
        "liabilities": {"total": lia_total, "net_total_rows": lia_net, "rows": lia_rows},
        "net_total": net_total,
        "rule_version": RULE_VERSION,
        "net_breakdown": breakdown,
        "definitions": {
            "net_total": "moneyforward-networth-rules-v1: securities + crypto + cash + points "
                         "- real liabilities (holding_values.amount 円基準)",
            "cash": "MF 銀行/カード/通販/電子マネー・プリペイド カテゴリの資産行 (口座名単位)",
            "crypto": "資産カテゴリ「暗号資産」の保有 (MF 本体内の手動登録・"
                      "2026-10-30 以降の正本。旧 ext: 取込経路は同日廃止)",
            "points": "ポイント・マイル カテゴリの資産行",
            "liabilities": "MF 負債明細 (type=liability) の全行を計上。"
                           "Zaim 時代の調整用/メモ行は存在しないため included_in_net は常に true",
        },
        "db_generation": db_gen,
        # living_expenses: 旧キー契約 (201パス) を維持する暫定プレースホルダ。
        # MF に家計データは無いため数値は全て 0。app.py は参照しない (実測)。
        "living_expenses": living_expenses_placeholder(snap["date"], now_jst),
    }

    # --- スキーマ契約検証 (基準 201 パスと一致しなければ落とす) ---
    schema_path_count = check_schema_contract(snapshot)

    meta = {"snapshot_date": snap["date"], "snapshot_id": snap["id"],
            "assets_total": assets_total, "liab_total": liab_total,
            "asset_history_check": ("ok(delta=%+d)" % asset_history_delta
                                    if asset_history_delta is not None else "no-same-day-row"),
            "asset_history_delta": asset_history_delta,
            "schema_paths": schema_path_count}
    return snapshot, meta


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="moneyforward.db → zvault portfolio_snapshot.json")
    p.add_argument("db", nargs="?", default=None, help="SQLite パス (既定: data/moneyforward.db)")
    p.add_argument("--group", default=os.environ.get("MF_GROUP_ID", DEFAULT_GROUP))
    p.add_argument("--out", default="-", help="出力先 (既定: stdout / '-' で stdout)")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    db_path = args.db or os.environ.get("DB_PATH") or DEFAULT_DB
    conn = connect_ro(db_path)
    try:
        try:
            snapshot, meta = build_snapshot(conn, args.group)
        except CheckError as e:
            print(f"検算NG: {e}", file=sys.stderr)
            return 1
    finally:
        conn.close()

    payload = json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n"
    if args.out == "-":
        sys.stdout.write(payload)
    else:
        tmp = args.out + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp, args.out)
    print(f"OK: snapshot_date={meta['snapshot_date']} net_total={snapshot['net_total']} "
          f"(assets {meta['assets_total']} - liabilities {meta['liab_total']}) "
          f"sections: sec={snapshot['net_breakdown']['securities']} "
          f"crypto={snapshot['net_breakdown']['crypto']} cash={snapshot['net_breakdown']['cash']} "
          f"points={snapshot['net_breakdown']['points']} lia={snapshot['net_breakdown']['liabilities']} "
          f"asset_history={meta['asset_history_check']} "
          f"schema_paths={meta['schema_paths']}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

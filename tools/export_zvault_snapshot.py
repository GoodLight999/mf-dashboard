#!/usr/bin/env python3
"""moneyforward.db から zvault 用 portfolio_snapshot.json を生成する (Zaim→MF 移行)。

zvault (旧資産レポートサイト) は /var/lib/zvault/portfolio_snapshot.json を
表示するだけで画面コードは Zaim 時代のまま。このツールは MoneyForward(みずほ版)
クローラの SQLite (data/moneyforward.db) を読み、**同一スキーマ**のスナップショットを
生成して差し替える (t_12ebbaaf・2026-10-29)。

使い方:
    python3 tools/export_zvault_snapshot.py                      # data/moneyforward.db → stdout
    python3 tools/export_zvault_snapshot.py data/moneyforward.db --out data/zvault-portfolio-snapshot.json
    python3 tools/export_zvault_snapshot.py --group 0 --out -

std lib のみ / DB は読み取り専用 (URI mode=ro) / 出力は決定的 (同じ DB なら同一バイト)。

======================================================================
写像規則 (MF → zvault スナップショット) — 仕様の正。変更時は README も更新。
======================================================================
前提: group 0 の「holding_values を持つ最新 daily_snapshots」1 件を対象にする
      (tools/asset_summary_text.py の pick_snapshot と同じ選び方)。
      金額は holding_values.amount (円・int) のみから計算する。

1. securities (証券・確定拠出):
   - 金融機関カテゴリ「証券」の口座 → 1 口座 = 1 グループ。
     グループキーは app.py の表示名対応表に合わせる:
       楽天証券 → zaim_sec_rakuten / SBI証券 → zaim_sec_sbi /
       名前に moomoo を含む口座 → zaim_sec_moomoo / 年金カテゴリ → zaim_sec_nrk
     対応表に無い証券口座は口座名そのものをキーにする (app.py は未知キーを
     生表示するフォールバックを持つため画面は壊れない)。
   - 金融機関カテゴリ「年金」+ 金融機関カテゴリ無し口座の資産カテゴリ「年金」
     (クローラが mf_id=unknown 口座に落とす確定拠出分) → zaim_sec_nrk に統合。
   - 保有行: symbol=holdings.name / jpy_value=holding_values.amount /
     amount=quantity(口数) / current_price=unit_price / acquisition_price=avg_cost_price
     (Zaim スナップショットと同じく amount・価格系は文字列で出す。無い項目は省略)。
2. crypto (暗号資産):
   - 金融機関カテゴリ「暗号資産・FX・貴金属」(ext: 口座 = Binance/BITPOINT/Zerion/
     BitLending。tools/import_external_assets.py が zaim-sync スナップショットから
     取込んだ値) → provider=口座の金融機関名小文字 / symbol=holdings.name /
     jpy_value=amount / quantity=quantity。
   - MF には earn_type/position_id/apy が無いので付与しない (app.py は省略時
     'spot' 表示)。0 円行も Zaim 時代同様に残す。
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

検算 (不一致時は stderr 1 行 + exit 1・出力ファイルは書かない):
   a. 全資産行が securities/crypto/cash/points に割当て済み (未分類 0)
   b. net_total == Σ資産行 − Σ負債行 == net_breakdown 合計
   c. 各セクション total == その保有行合計
   d. スナップショット日と同じ日付の asset_history.total_assets があれば
      Σ資産行と一致すること (import_external_assets.py が当日行を hv 集計で
      上書き同期するため同日なら一致する。無い日は案内のみでスキップ)

既知の非互換 (仕様):
   - living_expenses は Zaim 取引明細依存のため MF からは生成できない。
     app.py はこのキーを参照しない (grep 実測 2026-10-29) ので、status=unavailable
     のプレースホルダを出す。生活費分析は MF 側の /report 系に委ねる。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB = os.path.join(REPO_ROOT, "data", "moneyforward.db")
DEFAULT_GROUP = "0"
RULE_VERSION = "moneyforward-networth-rules-v1"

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
    return account  # 未知の証券口座は口座名をキーにする (app.py が生表示)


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
            # crypto のみ quantity キー (Zaim スナップショット/app.py の参照キーに合わせる)
            e["quantity"] = e.pop("amount")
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

    # MF 側の総資産 (asset_history 同日行) との突合
    hist = conn.execute(
        "SELECT date, total_assets FROM asset_history WHERE group_id=? ORDER BY date DESC LIMIT 3",
        (group_id,)).fetchall()
    same_day = next((h for h in hist if h["date"] == snap["date"]), None)
    if same_day is not None and int(same_day["total_assets"]) != assets_total:
        raise CheckError(
            f"MF総資産不一致: asset_history[{snap['date']}]={same_day['total_assets']} "
            f"!= holding_values集計 {assets_total}")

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
            "earn_note": "MF経由では staking/earn の区分を取得できないため全行が spot 表記 "
                         "(earn_type/position_id/apy は付与しない)",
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
            "crypto": "ext: 口座 (Binance/BITPOINT/Zerion/BitLending) の保有 "
                      "(import_external_assets.py 取込値)",
            "points": "ポイント・マイル カテゴリの資産行",
            "liabilities": "MF 負債明細 (type=liability) の全行を計上。"
                           "Zaim 時代の調整用/メモ行は存在しないため included_in_net は常に true",
        },
        "db_generation": db_gen,
        "living_expenses": {
            "status": "unavailable",
            "note": "Zaim 取引明細に依存する生活費集計は MoneyForward 移行に伴い提供停止。"
                    "zvault app.py はこのキーを参照しない (実測 2026-10-29)。",
            "migration": "t_12ebbaaf (mf-daily-sync.sh 経由で生成)",
        },
    }
    meta = {"snapshot_date": snap["date"], "snapshot_id": snap["id"],
            "assets_total": assets_total, "liab_total": liab_total,
            "asset_history_check": ("ok" if same_day is not None else "no-same-day-row")}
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
          f"asset_history={meta['asset_history_check']}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

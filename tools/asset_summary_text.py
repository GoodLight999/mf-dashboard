#!/usr/bin/env python3
"""mf-dashboard の DB から資産報告(平文)を決定的に生成する。

mf-dashboard が保管する SQLite (data/demo.db など) を読み取り、
zvault と同じ体裁の「ChatGPT 等へ貼り付ける用の平文レポート」を出力する。
上流のコードには触れず、この 1 ファイルだけで完結する (stdlib のみ)。

使い方:
    python3 tools/asset_summary_text.py                       # data/demo.db / group 0
    python3 tools/asset_summary_text.py path/to/db.sqlite     # DB を明示
    python3 tools/asset_summary_text.py --group demo_group_001
    python3 tools/asset_summary_text.py --threshold 10000     # 詳細行の集約閾値(円)

決定性 (同じ DB なら常に同じ出力):
    - 出力に実行時刻を含まない。基準日は DB 内の最新スナップショット日付。
    - 並び順はすべて DB の値から決まる (表示順 / 名前 / id)。
    - 金額は holding_values.amount (円) のみから計算する。

検算 (不一致時は stderr に案内を出して exit 1):
    1. 内訳(資産)合計 == 総資産
    2. 総資産 - 負債合計 == 純資産合計
    3. 内訳(資産+負債)合計 == 純資産合計
    4. (参考) account_statuses.total_assets 合計との突合 (不一致でも exit 1 にはしない)
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from dataclasses import dataclass

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB = os.path.join(REPO_ROOT, "data", "demo.db")
DEFAULT_GROUP = "0"
DEFAULT_THRESHOLD = 1000

# snapshot を持たない/値を持たないグループを選んだ場合の案内文
_NO_SNAPSHOT = "指定グループに holding_values を持つスナップショットがありません"


# ---------------------------------------------------------------------------
# DB 読み取り
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Snapshot:
    """holding_values を持つスナップショット 1 件。"""

    snapshot_id: int
    date: str
    group_id: str


@dataclass(frozen=True)
class HoldingRow:
    """レポートの 1 明細 (銘柄/口座/カテゴリ + 評価額)。"""

    holding_id: int
    inst_cat: str  # 金融機関カテゴリ (銀行/証券/カード/... null は「その他」)
    inst_cat_order: int
    account: str
    name: str
    code: str | None
    type: str  # "asset" | "liability"
    liability_category: str | None
    amount: int
    quantity: float | None


def connect_ro(db_path: str) -> sqlite3.Connection:
    """読み取り専用で SQLite へ接続する (誤って書き換えないため URI mode=ro)。"""
    if not os.path.exists(db_path):
        raise SystemExit(f"DB が見つかりません: {db_path}")
    uri = "file:" + os.path.abspath(db_path) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def pick_snapshot(conn: sqlite3.Connection, group_id: str) -> Snapshot:
    """グループ内で holding_values を持つ最新のスナップショットを返す。

    asset-history 由来の「履歴用スナップショット」(holding_values なし) が
    同じグループに混在するため、EXISTS で値を持つものだけに限定する。
    """
    row = conn.execute(
        """
        SELECT s.id AS id, s.date AS date, s.group_id AS group_id
        FROM daily_snapshots s
        WHERE s.group_id = ?
          AND EXISTS (SELECT 1 FROM holding_values hv WHERE hv.snapshot_id = s.id)
        ORDER BY s.date DESC, s.id DESC
        LIMIT 1
        """,
        (group_id,),
    ).fetchone()
    if row is None:
        raise SystemExit(_NO_SNAPSHOT + f" (group_id={group_id})")
    return Snapshot(int(row["id"]), str(row["date"]), str(row["group_id"]))


def load_holdings(conn: sqlite3.Connection, snapshot_id: int) -> list[HoldingRow]:
    """スナップショット時点の全明細を、表示順安定ソート付きで返す。"""
    rows = conn.execute(
        """
        SELECT h.id            AS holding_id,
               ic.name         AS inst_cat,
               COALESCE(ic.display_order, 999) AS inst_cat_order,
               a.name          AS account,
               h.name          AS name,
               h.code          AS code,
               h.type          AS type,
               h.liability_category AS liability_category,
               hv.amount       AS amount,
               hv.quantity     AS quantity
        FROM holding_values hv
        JOIN holdings h  ON h.id = hv.holding_id
        JOIN accounts a  ON a.id = h.account_id
        LEFT JOIN institution_categories ic ON ic.id = a.category_id
        WHERE hv.snapshot_id = ?
        ORDER BY inst_cat_order, inst_cat, a.name, h.id
        """,
        (snapshot_id,),
    ).fetchall()
    return [
        HoldingRow(
            holding_id=int(r["holding_id"]),
            inst_cat=r["inst_cat"] or "その他",
            inst_cat_order=int(r["inst_cat_order"]),
            account=r["account"],
            name=r["name"],
            code=r["code"],
            type=r["type"],
            liability_category=r["liability_category"],
            amount=int(r["amount"]),
            quantity=(None if r["quantity"] is None else float(r["quantity"])),
        )
        for r in rows
    ]


def sum_status_assets(conn: sqlite3.Connection) -> int:
    """account_statuses.total_assets の合計 (検算 4 の参考値)。"""
    (total,) = conn.execute(
        "SELECT COALESCE(SUM(total_assets), 0) FROM account_statuses"
    ).fetchone()
    return int(total or 0)


# ---------------------------------------------------------------------------
# 集計
# ---------------------------------------------------------------------------


@dataclass
class AccountBlock:
    """セクション内の 1 口座分 (明細行 + その他集約 + 口座小計)。"""

    name: str
    lines: list[str]
    subtotal: int

    @classmethod
    def build(cls, account: str, rows: list[HoldingRow], threshold: int) -> "AccountBlock":
        lines: list[str] = []
        subtotal = 0
        other = 0
        for r in rows:
            subtotal += r.amount
            if abs(r.amount) < threshold:
                other += r.amount
                continue
            lines.append(f"    {holding_label(r)}: {yen(r.amount)}")
        if other != 0:
            lines.append(f"    その他(閾値{yen(threshold)}未満): {yen(other)}")
        return cls(name=account, lines=lines, subtotal=subtotal)


def holding_label(r: HoldingRow) -> str:
    """明細行の左辺ラベル。銘柄コードと数量があれば付ける。"""
    label = r.name
    if r.code:
        label += f"({r.code})"
    if r.quantity is not None and r.quantity != 1:
        label += f" x{fmt_qty(r.quantity)}"
    return label


def fmt_qty(q: float) -> str:
    """数量を末尾の 0 を落として整形する (52.3491 / 0.5 / 3)。"""
    text = f"{q:.4f}".rstrip("0").rstrip(".")
    return text or "0"


def yen(v: int) -> str:
    """金額を ¥1,234,567 形式にする (負数は ¥-1,234)。"""
    return f"¥{v:,}"


def group_assets_by_cat(rows: list[HoldingRow]) -> list[tuple[str, int]]:
    """資産を金融機関カテゴリ別に集計する (表示順 → 名前順で固定)。"""
    totals: dict[str, int] = {}
    for r in rows:
        if r.type == "asset":
            totals[r.inst_cat] = totals.get(r.inst_cat, 0) + r.amount
    order = {r.inst_cat: r.inst_cat_order for r in rows}
    return sorted(totals.items(), key=lambda kv: (order[kv[0]], kv[0]))


def build_sections(rows: list[HoldingRow], threshold: int) -> list[tuple[str, int, list[AccountBlock]]]:
    """資産を金融機関カテゴリ別セクションに組立てる。"""
    grouped: dict[str, dict[str, list[HoldingRow]]] = {}
    for r in rows:
        if r.type != "asset":
            continue
        grouped.setdefault(r.inst_cat, {}).setdefault(r.account, []).append(r)
    order = {r.inst_cat: r.inst_cat_order for r in rows}
    sections = []
    for cat in sorted(grouped, key=lambda c: (order[c], c)):
        blocks = [
            AccountBlock.build(account, holdings, threshold)
            for account, holdings in sorted(grouped[cat].items())
        ]
        total = sum(b.subtotal for b in blocks)
        sections.append((cat, total, blocks))
    return sections


def build_liability_blocks(rows: list[HoldingRow], threshold: int) -> list[AccountBlock]:
    """負債を口座別ブロックに組立てる (金額は負数のまま表記)。"""
    grouped: dict[str, list[HoldingRow]] = {}
    for r in rows:
        if r.type == "liability":
            grouped.setdefault(r.account, []).append(r)
    return [
        AccountBlock.build(account, holdings, threshold)
        for account, holdings in sorted(grouped.items())
    ]


def build_top10(rows: list[HoldingRow], base: int) -> list[str]:
    """資産の上位 10 明細 (構成比と累計構成比付き)。zvault と同じ体裁。"""
    assets = [r for r in rows if r.type == "asset"]
    ranked = sorted(assets, key=lambda r: (-r.amount, r.inst_cat, r.account, r.name))[:10]
    lines = [f"上位10資産(ベース 総資産 {yen(base)}):"]
    cum = 0.0
    for i, r in enumerate(ranked, 1):
        pct = r.amount / base * 100 if base else 0.0
        cum += pct
        lines.append(
            f"  {i}. {r.inst_cat}/{r.account} {holding_label(r)}: "
            f"{yen(r.amount)} ({pct:.1f}%, 累計 {cum:.1f}%)"
        )
    if ranked:
        top_total = sum(r.amount for r in ranked)
        top_pct = top_total / base * 100 if base else 0.0
        lines.append(f"  TOP10合計: {yen(top_total)} ({top_pct:.1f}%)")
    return lines


# ---------------------------------------------------------------------------
# レポート生成
# ---------------------------------------------------------------------------


def build_report(
    db_label: str,
    snapshot: Snapshot,
    rows: list[HoldingRow],
    status_total: int,
    threshold: int,
) -> tuple[str, bool]:
    """平文レポート本文と「検算全一致か」を返す。"""
    total_assets = sum(r.amount for r in rows if r.type == "asset")
    total_liab = sum(r.amount for r in rows if r.type == "liability")  # DBは正の値で保管
    net = total_assets - total_liab
    breakdown = group_assets_by_cat(rows)
    breakdown_sum = sum(v for _, v in breakdown)

    all_rows_sum = sum(r.amount for r in rows if r.type == "asset") - sum(
        r.amount for r in rows if r.type == "liability"
    )

    checks = [
        ("内訳(資産)合計", breakdown_sum, total_assets, breakdown_sum == total_assets),
        (
            "総資産-負債(=全明細合計)",
            all_rows_sum,
            net,
            all_rows_sum == net and total_assets - total_liab == net,
        ),
        ("内訳(資産+負債)合計", breakdown_sum - total_liab, net, breakdown_sum - total_liab == net),
    ]
    all_ok = all(ok for _, _, _, ok in checks)

    lines = [
        f"【資産報告】基準日: {snapshot.date} 時点 (db: {db_label}, group: {snapshot.group_id})",
        f"総資産: {yen(total_assets)}",
        f"負債合計: {yen(total_liab)}",
        f"純資産合計: {yen(net)}",
        "",
        "内訳:",
    ]
    for cat, value in breakdown:
        lines.append(f"  {cat}: {yen(value)}")
    lines.append(f"  負債: {yen(-total_liab)}")
    lines.append("")
    for label, got, want, ok in checks:
        mark = "一致" if ok else f"不一致 (計算 {yen(got)} != 想定 {yen(want)})"
        lines.append(f"検算: {label} {mark}")
    diff = total_assets - status_total
    lines.append(
        f"(参考) account_statuses.total_assets 合計: {yen(status_total)} (差額 {yen(diff)})"
    )
    lines.append("")

    sections = build_sections(rows, threshold)
    for cat, total, blocks in sections:
        lines.append(f"{cat}:")
        for block in blocks:
            lines.append(f"  {block.name} (計{yen(block.subtotal)}):")
            lines.extend(block.lines)
        lines.append("")

    liab_blocks = build_liability_blocks(rows, threshold)
    if liab_blocks:
        lines.append("負債:")
        for block in liab_blocks:
            lines.append(f"  {block.name} (計{yen(block.subtotal)}):")
            lines.extend(block.lines)
        lines.append("")

    lines.extend(build_top10(rows, total_assets))
    return "\n".join(lines) + "\n", all_ok


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="mf-dashboard の DB から資産報告(平文)を決定的に生成する",
    )
    parser.add_argument("db", nargs="?", default=None, help="SQLite のパス (既定: data/demo.db)")
    parser.add_argument(
        "--group",
        default=os.environ.get("MF_GROUP_ID", DEFAULT_GROUP),
        help="グループID (既定: 0 = 全アカウント)",
    )
    parser.add_argument(
        "--threshold",
        type=int,
        default=DEFAULT_THRESHOLD,
        help="詳細行を「その他」へ集約する閾値(円) (既定: 1000)",
    )
    parser.add_argument(
        "--fail-on-status-diff",
        action="store_true",
        help="account_statuses との突合で差額が出たら exit 1 (通常は参考表示のみ)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    db_path = args.db or os.environ.get("DB_PATH") or DEFAULT_DB
    conn = connect_ro(db_path)
    try:
        snapshot = pick_snapshot(conn, args.group)
        rows = load_holdings(conn, snapshot.snapshot_id)
        status_total = sum_status_assets(conn)
    finally:
        conn.close()

    db_label = os.path.relpath(db_path, REPO_ROOT)
    report, checks_ok = build_report(db_label, snapshot, rows, status_total, args.threshold)
    sys.stdout.write(report)

    if not checks_ok:
        print("検算不一致: DB または集計の確認が必要です", file=sys.stderr)
        return 1
    if args.fail_on_status_diff:
        total_assets = sum(r.amount for r in rows if r.type == "asset")
        if total_assets != status_total:
            print("account_statuses との差額あり (--fail-on-status-diff)", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""zaim-sync の portfolio_snapshot.json (crypto) を mf-dashboard の DB へ取り込む。

上流コードには触れず、この 1 ファイルだけで完結する (stdlib のみ)。
Zaim 側台帳の暗号資産 (Binance / BITPOINT / Zerion=DeFi / BitLending=レンディング) を
mf-dashboard 側に「口座 + 保有」として反映し、総資産・内訳・平文レポートに乗せる。

取り込み方針:
    - 口座: 1 プロバイダ = 1 口座。accounts.mf_id = "ext:<provider>" (上流と衝突しない印)
      金融機関カテゴリは上流と同じ「暗号資産・FX・貴金属」(save-scraped-data.ts の定数と同名)。
    - 保有: 1 明細 = 1 holding。holdings.mf_id = "ext:<provider>:<symbol>:<数量>"。
      mf_id で冪等になる (再実行は更新のみ・重複を作らない)。上流の保有は mf_id NULL。
    - 評価額: group 0 の「holding_values を持つ最新スナップショット」へ upsert
      (tools/asset_summary_text.py の pick_snapshot と同じ選び方)。
      クロールが新しいスナップショットを作った後は **本ツールの再実行が必要**
      (クローラは外部口座を知らないため)。
    - 二重計上チェック: MF 側 (mf_id が ext: 以外) の口座名・金融機関名に
      プロバイダ名が含まれる場合、および同名の保有銘柄がある場合は 1 行で警告する。
    - 取り込まないもの: securities / cash / points / liabilities
      (MF 側に同じ資産が既にあるため二重計上になる)。

使い方:
    python3 tools/import_external_assets.py --dry-run          # 取り込み計画だけ表示
    python3 tools/import_external_assets.py                    # data/moneyforward.db へ反映
    python3 tools/import_external_assets.py path/to/db.sqlite  # DB を明示
    python3 tools/import_external_assets.py --remove-ext       # ext: 取込み分を取り消す

決定性: 並び順・mf_id は入力 JSON の値からのみ決まる。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB = os.path.join(REPO_ROOT, "data", "moneyforward.db")
DEFAULT_SNAPSHOT = os.path.join(REPO_ROOT, "data", "zaim-portfolio-snapshot.json")
DEFAULT_GROUP = "0"

EXT_PREFIX = "ext:"
INSTITUTION_CATEGORY = "暗号資産・FX・貴金属"  # 上流 save-scraped-data.ts と同名
ASSET_CATEGORY = "暗号資産"  # 同上 (CRYPTO_ASSET_CATEGORY)
INSTITUTION_CATEGORY_ORDER = 1000  # 既存カテゴリ(order NULL→999)の後ろに並べる

# provider ラベルと資産クラス表示 (zerion=DeFi / bitlending=レンディング)
PROVIDER_LABELS = {
    "binance": "Binance",
    "bitpoint": "BITPOINT",
    "zerion": "Zerion",
    "bitlending": "BitLending",
}
PROVIDER_CLASS = {"zerion": "defi", "bitlending": "lending"}


@dataclass(frozen=True)
class RawRow:
    """crypto.holdings の 1 行 (正規化後)。"""

    provider: str
    symbol: str
    amount: int
    quantity: float | None


@dataclass(frozen=True)
class ExtHolding:
    """取り込み対象の 1 明細 (ソート済みの並びで mf_id が確定する)。"""

    mf_id: str
    provider: str
    label: str
    symbol: str
    amount: int
    quantity: float | None


@dataclass
class ImportPlan:
    accounts: dict[str, int] = field(default_factory=dict)  # provider -> 明細数
    total: int = 0
    rows: list[ExtHolding] = field(default_factory=list)


def now_iso() -> str:
    """DB の created_at と同じ体裁 (UTC・ミリ秒・Z 付き)。"""
    t = datetime.now(timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def yen(v: int) -> str:
    return f"¥{v:,}"


def fmt_qty(q: float) -> str:
    """mf_id 用の数量表現 (15桁有効数字・末尾の 0 を落とす)。"""
    return f"{q:.15g}"


def load_crypto(snapshot_path: str) -> tuple[dict, dict]:
    """スナップショット JSON から crypto セクションを読む。"""
    with open(snapshot_path, encoding="utf-8") as fh:
        data = json.load(fh)
    crypto = data.get("crypto")
    if not isinstance(crypto, dict) or not isinstance(crypto.get("holdings"), list):
        raise SystemExit(f"スナップショットに crypto.holdings がありません: {snapshot_path}")
    return data, crypto


def build_plan(crypto: dict) -> ImportPlan:
    """crypto.holdings を安定ソートし、mf_id を確定させる。"""
    rows: list[RawRow] = []
    for item in crypto["holdings"]:
        quantity = item.get("quantity")
        rows.append(
            RawRow(
                provider=str(item.get("provider") or "unknown").strip().lower(),
                symbol=str(item.get("symbol") or "?").strip(),
                amount=int(item.get("jpy_value") or 0),
                quantity=None if quantity in (None, "") else float(quantity),
            )
        )
    # (provider, symbol, 金額降順, 数量) の安定ソート → 同一銘柄内の並びも入力値で決まる
    rows.sort(key=lambda r: (r.provider, r.symbol, -r.amount, r.quantity or 0.0))

    plan = ImportPlan()
    seen: dict[str, int] = {}
    for r in rows:
        qty_part = "na" if r.quantity is None else fmt_qty(r.quantity)
        key = f"{EXT_PREFIX}{r.provider}:{r.symbol}:{qty_part}"
        n = seen.get(key, 0)
        seen[key] = n + 1
        if n:  # 同一キーは番号を付けて分離 (実測では発生しない)
            key = f"{key}#{n + 1}"
        label = PROVIDER_LABELS.get(r.provider, r.provider.title())
        plan.rows.append(
            ExtHolding(
                mf_id=key,
                provider=r.provider,
                label=label,
                symbol=r.symbol,
                amount=r.amount,
                quantity=r.quantity,
            )
        )
        plan.accounts[r.provider] = plan.accounts.get(r.provider, 0) + 1
        plan.total += r.amount
    return plan


def double_count_warnings(conn: sqlite3.Connection, plan: ImportPlan) -> list[str]:
    """MF 側 (ext: 以外) との重複候補を検出する。"""
    hits: list[str] = []
    for label in sorted({r.label for r in plan.rows}):
        like = f"%{label}%"
        for name, _inst in conn.execute(
            """
            SELECT name, institution FROM accounts
            WHERE mf_id NOT LIKE ?
              AND (name LIKE ? OR COALESCE(institution, '') LIKE ?)
            """,
            (EXT_PREFIX + "%", like, like),
        ).fetchall():
            hits.append(f"口座「{name}」がプロバイダ名 {label} に一致")
    for symbol in sorted({r.symbol for r in plan.rows}):
        (cnt,) = conn.execute(
            """
            SELECT COUNT(*) FROM holdings h
            JOIN accounts a ON a.id = h.account_id
            WHERE a.mf_id NOT LIKE ? AND h.name = ? COLLATE NOCASE
            """,
            (EXT_PREFIX + "%", symbol),
        ).fetchone()
        if cnt:
            hits.append(f"MF側に同名保有「{symbol}」が{cnt}件")
    return hits


def pick_snapshot(conn: sqlite3.Connection, group_id: str) -> tuple[int, str]:
    """holding_values を持つ最新スナップショット (asset_summary_text.py と同じ選択)。"""
    row = conn.execute(
        """
        SELECT s.id, s.date FROM daily_snapshots s
        WHERE s.group_id = ?
          AND EXISTS (SELECT 1 FROM holding_values hv WHERE hv.snapshot_id = s.id)
        ORDER BY s.date DESC, s.id DESC LIMIT 1
        """,
        (group_id,),
    ).fetchone()
    if row is None:
        raise SystemExit(f"group_id={group_id} に holding_values を持つスナップショットがありません")
    return int(row[0]), str(row[1])


def totals_in_snapshot(conn: sqlite3.Connection, snapshot_id: int) -> tuple[int, int]:
    (assets, liab) = conn.execute(
        """
        SELECT COALESCE(SUM(CASE WHEN h.type='asset' THEN hv.amount ELSE 0 END), 0),
               COALESCE(SUM(CASE WHEN h.type='liability' THEN hv.amount ELSE 0 END), 0)
        FROM holding_values hv JOIN holdings h ON h.id = hv.holding_id
        WHERE hv.snapshot_id = ?
        """,
        (snapshot_id,),
    ).fetchone()
    return int(assets), int(liab)


def ensure_institution_category(conn: sqlite3.Connection, ts: str) -> int:
    """金融機関カテゴリ「暗号資産・FX・貴金属」を冪等に確保して id を返す。"""
    conn.execute(
        "INSERT OR IGNORE INTO institution_categories (name, display_order, created_at, updated_at)"
        " VALUES (?, ?, ?, ?)",
        (INSTITUTION_CATEGORY, INSTITUTION_CATEGORY_ORDER, ts, ts),
    )
    (cat_id,) = conn.execute(
        "SELECT id FROM institution_categories WHERE name = ?", (INSTITUTION_CATEGORY,)
    ).fetchone()
    return int(cat_id)


def ensure_asset_category(conn: sqlite3.Connection, ts: str) -> int:
    """資産カテゴリ「暗号資産」を冪等に確保して id を返す。"""
    conn.execute(
        "INSERT OR IGNORE INTO asset_categories (name, created_at, updated_at) VALUES (?, ?, ?)",
        (ASSET_CATEGORY, ts, ts),
    )
    (cat_id,) = conn.execute(
        "SELECT id FROM asset_categories WHERE name = ?", (ASSET_CATEGORY,)
    ).fetchone()
    return int(cat_id)


def upsert_all(
    conn: sqlite3.Connection,
    plan: ImportPlan,
    snapshot_id: int,
    group_id: str,
) -> tuple[int, int, int]:
    """口座/保有/評価額/グループリンク/ステータスを反映する (呼出し側で BEGIN 済み)。

    戻り値: (新規口座, 新規保有, 更新保有)
    """
    ts = now_iso()
    created_accounts = created_holdings = updated_holdings = 0
    inst_cat_id = ensure_institution_category(conn, ts)
    asset_cat_id = ensure_asset_category(conn, ts)

    (group_exists,) = conn.execute(
        "SELECT COUNT(*) FROM groups WHERE id = ?", (group_id,)
    ).fetchone()
    if not group_exists:
        raise SystemExit(f"group_id={group_id} が groups にありません")

    by_provider: dict[str, list[ExtHolding]] = {}
    for r in plan.rows:
        by_provider.setdefault(r.provider, []).append(r)

    for provider in sorted(by_provider):
        label = PROVIDER_LABELS.get(provider, provider.title())
        mf_id = f"{EXT_PREFIX}{provider}"
        existing = conn.execute(
            "SELECT id FROM accounts WHERE mf_id = ?", (mf_id,)
        ).fetchone()
        if existing is None:
            conn.execute(
                """
                INSERT INTO accounts (mf_id, name, type, institution, category_id,
                                      created_at, updated_at, is_active)
                VALUES (?, ?, '手動', ?, ?, ?, ?, 1)
                """,
                (mf_id, label, label, inst_cat_id, ts, ts),
            )
            created_accounts += 1
        else:
            conn.execute(
                """
                UPDATE accounts SET name = ?, institution = ?, category_id = ?,
                                    updated_at = ?, is_active = 1 WHERE id = ?
                """,
                (label, label, inst_cat_id, ts, int(existing[0])),
            )
        (account_id,) = conn.execute(
            "SELECT id FROM accounts WHERE mf_id = ?", (mf_id,)
        ).fetchone()
        account_id = int(account_id)
        conn.execute(
            """
            INSERT INTO group_accounts (group_id, account_id, created_at, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(group_id, account_id) DO NOTHING
            """,
            (group_id, account_id, ts, ts),
        )

        for r in by_provider[provider]:
            holding = conn.execute(
                "SELECT id FROM holdings WHERE mf_id = ?", (r.mf_id,)
            ).fetchone()
            if holding is None:
                conn.execute(
                    """
                    INSERT INTO holdings (mf_id, account_id, category_id, name, code,
                                          type, created_at, updated_at, is_active)
                    VALUES (?, ?, ?, ?, NULL, 'asset', ?, ?, 1)
                    """,
                    (r.mf_id, account_id, asset_cat_id, r.symbol, ts, ts),
                )
                created_holdings += 1
            else:
                conn.execute(
                    """
                    UPDATE holdings SET account_id = ?, category_id = ?, name = ?,
                                        updated_at = ?, is_active = 1 WHERE id = ?
                    """,
                    (account_id, asset_cat_id, r.symbol, ts, int(holding[0])),
                )
                updated_holdings += 1
            (holding_id,) = conn.execute(
                "SELECT id FROM holdings WHERE mf_id = ?", (r.mf_id,)
            ).fetchone()
            conn.execute(
                """
                INSERT INTO holding_values (holding_id, snapshot_id, amount, quantity,
                                            created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(holding_id, snapshot_id) DO UPDATE SET
                  amount = excluded.amount, quantity = excluded.quantity,
                  updated_at = excluded.updated_at
                """,
                (int(holding_id), snapshot_id, r.amount, r.quantity, ts, ts),
            )

        provider_total = sum(r.amount for r in by_provider[provider])
        conn.execute(
            """
            INSERT INTO account_statuses (account_id, status, last_updated, total_assets,
                                          created_at, updated_at)
            VALUES (?, 'ok', ?, ?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
              status = 'ok', last_updated = excluded.last_updated,
              total_assets = excluded.total_assets, updated_at = excluded.updated_at
            """,
            (account_id, ts, provider_total, ts, ts),
        )
    return created_accounts, created_holdings, updated_holdings


def count_existing(conn: sqlite3.Connection) -> tuple[int, int]:
    """既存の ext: 口座・保有の数。"""
    (a,) = conn.execute(
        "SELECT COUNT(*) FROM accounts WHERE mf_id LIKE ?", (EXT_PREFIX + "%",)
    ).fetchone()
    (h,) = conn.execute(
        "SELECT COUNT(*) FROM holdings WHERE mf_id LIKE ?", (EXT_PREFIX + "%",)
    ).fetchone()
    return int(a), int(h)


def remove_ext(conn: sqlite3.Connection) -> None:
    """ext: 取込み分を削除する (--remove-ext)。"""
    conn.execute("BEGIN")
    cur = conn.execute(
        """
        DELETE FROM holding_values WHERE holding_id IN
          (SELECT id FROM holdings WHERE mf_id LIKE ?)
        """,
        (EXT_PREFIX + "%",),
    )
    hv = cur.rowcount
    cur = conn.execute("DELETE FROM holdings WHERE mf_id LIKE ?", (EXT_PREFIX + "%",))
    h = cur.rowcount
    cur = conn.execute(
        """
        DELETE FROM account_statuses WHERE account_id IN
          (SELECT id FROM accounts WHERE mf_id LIKE ?)
        """,
        (EXT_PREFIX + "%",),
    )
    st = cur.rowcount
    cur = conn.execute(
        """
        DELETE FROM group_accounts WHERE account_id IN
          (SELECT id FROM accounts WHERE mf_id LIKE ?)
        """,
        (EXT_PREFIX + "%",),
    )
    ga = cur.rowcount
    cur = conn.execute("DELETE FROM accounts WHERE mf_id LIKE ?", (EXT_PREFIX + "%",))
    a = cur.rowcount
    conn.commit()
    print(
        f"削除: holding_values {hv}件 / holdings {h}件 / statuses {st}件 / "
        f"group_links {ga}件 / accounts {a}件"
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="zaim-sync の crypto を mf-dashboard の DB へ取り込む (冪等)",
    )
    parser.add_argument(
        "db", nargs="?", default=None, help="SQLite のパス (既定: data/moneyforward.db)"
    )
    parser.add_argument("--snapshot", default=os.environ.get("ZAIM_SNAPSHOT", DEFAULT_SNAPSHOT))
    parser.add_argument("--group", default=os.environ.get("MF_GROUP_ID", DEFAULT_GROUP))
    parser.add_argument("--dry-run", action="store_true", help="書き込まず計画だけ表示")
    parser.add_argument("--remove-ext", action="store_true", help="ext: 取込み分を削除する")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    db_path = args.db or os.environ.get("DB_PATH") or DEFAULT_DB

    if args.remove_ext:
        conn = sqlite3.connect(db_path)
        try:
            remove_ext(conn)
        finally:
            conn.close()
        return 0

    data, crypto = load_crypto(args.snapshot)
    plan = build_plan(crypto)
    class_counts: dict[str, int] = {}
    for r in plan.rows:
        cls = PROVIDER_CLASS.get(r.provider, "crypto")
        class_counts[cls] = class_counts.get(cls, 0) + 1
    class_text = " / ".join(f"{k}{v}件" for k, v in sorted(class_counts.items()))

    conn = sqlite3.connect(db_path)
    try:
        snapshot_id, snapshot_date = pick_snapshot(conn, args.group)
        before_assets, _before_liab = totals_in_snapshot(conn, snapshot_id)
        existing_accounts, existing_holdings = count_existing(conn)
        warnings = double_count_warnings(conn, plan)
        new_accounts = max(len(plan.accounts) - existing_accounts, 0)
        new_holdings = max(len(plan.rows) - existing_holdings, 0)

        print(
            f"ソース: {os.path.relpath(args.snapshot, REPO_ROOT)}"
            f" (generated_at: {data.get('generated_at')})"
        )
        print(
            f"対象: crypto {len(plan.rows)}件 ({class_text})"
            f" / プロバイダ {len(plan.accounts)}種 / 合計 {yen(plan.total)}"
        )
        if warnings:
            print("警告(二重計上の可能性): " + "; ".join(warnings))
        else:
            print("二重計上チェック: 重複なし (MF側の口座名・金融機関名・保有銘柄名を照合 / mf_id ext: 以外)")
        print(
            f"計画: 口座 新規{new_accounts}/既存{existing_accounts}・"
            f"保有 新規{new_holdings}/既存{existing_holdings} → snapshot {snapshot_id} ({snapshot_date})"
        )
        print(
            f"取込後 総資産: {yen(before_assets + plan.total)}"
            f" (現在 {yen(before_assets)} + 取込 {yen(plan.total)})"
        )
        for provider in sorted(plan.accounts):
            label = PROVIDER_LABELS.get(provider, provider.title())
            sub = sum(r.amount for r in plan.rows if r.provider == provider)
            print(f"  - {label}: {plan.accounts[provider]}件 {yen(sub)}")
        if args.dry_run:
            print("dry-run: 書き込んでいません")
            return 0

        conn.execute("BEGIN")
        try:
            created_accounts, created_holdings, updated_holdings = upsert_all(
                conn, plan, snapshot_id, args.group
            )
            after_assets, _ = totals_in_snapshot(conn, snapshot_id)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        print(
            f"反映: 口座 新規{created_accounts} / 保有 新規{created_holdings}・更新{updated_holdings}"
            f" / snapshot {snapshot_id} の総資産 {yen(after_assets)}"
        )
        print(
            "次: python3 tools/asset_summary_text.py <db> で平文レポートを再生成"
            " (UIビルド前に data/asset-report.txt へ)"
        )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())

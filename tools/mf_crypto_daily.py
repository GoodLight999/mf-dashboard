#!/usr/bin/env python3
"""MF 手入力暗号資産 25行の日次価格追随 — 価格取得・フィルタ・検証（書込なし）.

正本の設計: kanban t_d4015227 添付 `design_daily_crypto_update.md`
            調査報告: `report_t_d4015227.md`
実装カード: t_ea55848f（本モジュール）→ t_af6c2517（1行ドライラン）→ t_7cfdcb35（全行）→ t_e7314f73（cron）

このモジュールは **MF へ一切接続しない**（GETすらしない）.
HTTP は許可ホスト制限つきで、`api.coingecko.com` / `api.binance.com` 以外は
リクエストを発行する前に `HostNotAllowed` で落ちる。MF への書込は構造的に不可能。

出力は「書くならこうなる」計画JSON（ドライラン）. 実行カードはこの計画を消費して
`POST /bs/portfolio/edit` + `_method=put` を送る（本モジュールには送信コードが無い）.

使い方::

    # 実測 fixture で再現（ネットワーク不要・決定的）
    python3 -B tools/mf_crypto_daily.py \
        --rows-json tools/tests/fixtures/portfolio_rows_20261030_1139.json \
        --prices-json tools/tests/fixtures/cg_prices_20261030_1139.json \
        --binance-json tools/tests/fixtures/binance_jpy_prices_20261030_1139.json \
        --out /tmp/plan.json

    # 実勢価格でドライラン（CoinGecko 1コール + Binance 6コール）
    python3 -B tools/mf_crypto_daily.py \
        --rows-json tools/tests/fixtures/portfolio_rows_20261030_1139.json \
        --out /tmp/plan-live.json

標準ライブラリのみ（repo の他 tools/ と同じ方針）.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone

VERSION = "1.0.0"

# ---------------------------------------------------------------------------
# 定数（設計書の表をそのまま写したもの）
# ---------------------------------------------------------------------------

#: 行の通貨略称 → CoinGecko id。`EURC` は `euro-coin`（`eurc` では取れない・実測）
COINGECKO_IDS: dict[str, str] = {
    "BTC": "bitcoin",
    "ETH": "ethereum",
    "BNB": "binancecoin",
    "SOL": "solana",
    "POL": "polygon-ecosystem-token",
    "AVAX": "avalanche-2",
    "XRP": "ripple",
    "USDC": "usd-coin",
    "MORPHO": "morpho",
    "USDS": "usds",
    "SYRUPUSDC": "syrupusdc",
    "SUSDS": "susds",
    "EURC": "euro-coin",
}

#: 交差検証に使える Binance JPY 直建ペア（実測で存在する6つだけ）
BINANCE_JPY_SYMBOLS: tuple[str, ...] = ("BTC", "ETH", "BNB", "SOL", "XRP", "POL")

#: 価格取得で叩いてよいホスト（これ以外は送信前に例外）
ALLOWED_HOSTS: frozenset[str] = frozenset({"api.coingecko.com", "api.binance.com"})

#: 明示的に禁止するホスト（許可制の二重の担保・テストで使用）
FORBIDDEN_HOSTS: frozenset[str] = frozenset(
    {"moneyforward.com", "mizuho.x.moneyforward.com", "x.moneyforward.com"}
)

DUST_THRESHOLD_JPY = 100        # max(旧,新) < これ は書かない
MAX_CHANGE_RATIO = 0.20         # ±20% 超は書かず通知
CROSS_CHECK_TOLERANCE = 0.05    # CoinGecko vs Binance の ±5% 超は価格欠落扱い
TOTAL_TOLERANCE_JPY = 10        # ページ総額増分の許容丸め差（実績値）
GUARD_PCT = int(round(MAX_CHANGE_RATIO * 100))

JST = timezone(timedelta(hours=9))
USER_AGENT = f"mf-dashboard-mf-crypto-daily/{VERSION} (read-only price pipeline)"

#: 行名称の書式 `BTC(BitL)0.00612971`（20文字JS制約のため数量は名称に埋め込み）
NAME_RE = re.compile(
    r"^(?P<symbol>[A-Z0-9]+)\((?P<exchange>[A-Za-z]*)\)(?P<qty>[0-9]+(?:\.[0-9]+)?)$"
)

#: 出力に混じってはいけないもの（token/CSRF/資格情報の漏れ検知）
#: キーワード検知 + 「60文字以上の不透明トークン」検知。トークン判定はファイル
#: パスを誤検知しないよう `/` を語境界として扱う（実測: Rails の
#: authenticity_token は86文字・キーワード側で確実に捕まる）.
SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"authenticity_token", re.IGNORECASE),
    re.compile(r"csrf", re.IGNORECASE),
    re.compile(r"password|passwd|secret", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9+=_-])[A-Za-z0-9+=_-]{60,}(?![A-Za-z0-9+=_-])"),
)


class HostNotAllowed(RuntimeError):
    """許可ホスト以外（=MF を含む）へ HTTP を出そうとした."""


class SecretLeakError(RuntimeError):
    """出力に token/CSRF らしき文字列が混じった."""


class PriceFetchError(RuntimeError):
    """価格ソースが全滅した."""


# ---------------------------------------------------------------------------
# HTTP（許可ホスト制限つき・全リクエスト記録）
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(JST).isoformat(timespec="seconds")


def _host_of(url: str) -> str:
    return (urllib.parse.urlsplit(url).hostname or "").lower()


def http_get(
    url: str,
    *,
    timeout: float = 20.0,
    attempts: int = 3,
    backoff: float = 2.0,
    log: list[dict] | None = None,
    sleep=time.sleep,
) -> tuple[object, int]:
    """GET + JSON パース. 429/5xx は指数バックオフで再試行.

    許可ホスト以外は **送信前に** `HostNotAllowed`。全リクエストを `log` に残す
    （method / host / path / query / status / attempt）→ 後段で「MF宛て非GET=0」を
    機械証明する。試行ごとに別エントリを積む（再試行の 429 も証跡として残す）.
    """
    host = _host_of(url)
    if host in FORBIDDEN_HOSTS:
        raise HostNotAllowed(f"forbidden host: {host}")
    if host not in ALLOWED_HOSTS:
        raise HostNotAllowed(f"host not in allowlist: {host}")

    parts = urllib.parse.urlsplit(url)
    last_exc: Exception | None = None

    for attempt in range(1, attempts + 1):
        entry = {"ts": _now_iso(), "method": "GET", "host": host,
                 "path": parts.path, "query": parts.query, "status": None,
                 "attempt": attempt}
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                                  "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                entry["status"] = resp.status
                if log is not None:
                    log.append(entry)
                return json.loads(body.decode("utf-8")), resp.status
        except urllib.error.HTTPError as exc:
            entry["status"] = exc.code
            last_exc = exc
            if log is not None:
                log.append(entry)
            if exc.code not in (429, 500, 502, 503, 504) or attempt == attempts:
                raise
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            last_exc = exc
            if log is not None:
                log.append(entry)
            if attempt == attempts:
                raise
        sleep(backoff ** (attempt - 1))

    raise PriceFetchError(f"GET failed: {url}: {last_exc!r}")


def fetch_coingecko_prices(
    http=http_get, log: list[dict] | None = None
) -> tuple[dict[str, float], dict]:
    """13銘柄を **1コール** で JPY 建て取得する（設計書ステップ1）."""
    ids = list(dict.fromkeys(COINGECKO_IDS.values()))
    url = (
        "https://api.coingecko.com/api/v3/simple/price?ids="
        + ",".join(ids)
        + "&vs_currencies=jpy"
    )
    payload, _status = http(url, log=log)
    if not isinstance(payload, dict):
        raise PriceFetchError("coingecko: unexpected payload")

    prices: dict[str, float] = {}
    for symbol, cg_id in COINGECKO_IDS.items():
        node = payload.get(cg_id)
        if not isinstance(node, dict):
            continue
        value = node.get("jpy")
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            prices[symbol] = float(value)
    if not prices:
        raise PriceFetchError("coingecko: no usable jpy price")
    return prices, payload


def fetch_binance_prices(
    symbols: tuple[str, ...] = BINANCE_JPY_SYMBOLS,
    http=http_get,
    log: list[dict] | None = None,
) -> dict[str, float]:
    """Binance JPY 直建の価格（交差検証用）. 取れない銘柄は単に欠落させる."""
    out: dict[str, float] = {}
    for symbol in symbols:
        url = f"https://api.binance.com/api/v3/ticker/price?symbol={symbol}JPY"
        try:
            payload, _status = http(url, log=log)
        except (urllib.error.HTTPError, PriceFetchError, HostNotAllowed):
            continue
        price = payload.get("price") if isinstance(payload, dict) else None
        if not isinstance(price, str):
            continue
        try:
            value = float(price)
        except ValueError:
            continue
        if value > 0:
            out[symbol] = value
    return out


# ---------------------------------------------------------------------------
# 交差検証・全体 sanity
# ---------------------------------------------------------------------------


def cross_check(
    prices: dict[str, float],
    binance_prices: dict[str, float],
    tolerance: float = CROSS_CHECK_TOLERANCE,
) -> dict[str, dict]:
    """銘柄ごとの CoinGecko vs Binance 乖離. ±tolerance 超は `ok=False`（欠落扱い）."""
    result: dict[str, dict] = {}
    for symbol, cg_price in prices.items():
        bn_price = binance_prices.get(symbol)
        if bn_price is None:
            result[symbol] = {"symbol": symbol, "coingecko_jpy": cg_price,
                              "binance_jpy": None, "deviation_pct": None,
                              "checked": False, "ok": True}
            continue
        deviation = (cg_price - bn_price) / bn_price
        result[symbol] = {
            "symbol": symbol,
            "coingecko_jpy": cg_price,
            "binance_jpy": bn_price,
            "deviation_pct": round(deviation * 100, 4),
            "checked": True,
            "ok": abs(deviation) <= tolerance,
        }
    return result


def global_sanity(
    prices: dict[str, float],
    binance_prices: dict[str, float],
    tolerance: float = CROSS_CHECK_TOLERANCE,
) -> dict:
    """設計書ステップ2: BTC の CG/Binance 乖離が ±tolerance 超なら当日は全更新中止."""
    cg_btc = prices.get("BTC")
    bn_btc = binance_prices.get("BTC")
    if cg_btc is None:
        return {"ok": False, "reason": "btc_price_missing", "btc_deviation_pct": None}
    if bn_btc is None:
        # 交差検証ができない時は中止しない（設計は BTC 乖離を中止条件にしている）
        return {"ok": True, "reason": "btc_cross_check_unavailable",
                "btc_deviation_pct": None}
    deviation = (cg_btc - bn_btc) / bn_btc
    ok = abs(deviation) <= tolerance
    return {
        "ok": ok,
        "reason": None if ok else "btc_deviation_over_tolerance",
        "btc_deviation_pct": round(deviation * 100, 4),
        "tolerance_pct": tolerance * 100,
    }


# ---------------------------------------------------------------------------
# 計画生成（行ごとのフィルタ）
# ---------------------------------------------------------------------------


def parse_name(name: str) -> dict | None:
    """`BTC(BitL)0.00612971` → {symbol, exchange, quantity}. 解釈不能は None."""
    match = NAME_RE.match((name or "").strip())
    if not match:
        return None
    try:
        quantity = float(match.group("qty"))
    except ValueError:  # pragma: no cover - regex で担保
        return None
    return {"symbol": match.group("symbol"),
            "exchange": match.group("exchange"),
            "quantity": quantity}


def build_plan(
    rows: list[dict],
    prices: dict[str, float],
    cross: dict[str, dict] | None = None,
    *,
    generated_at: str | None = None,
    dust_threshold: int = DUST_THRESHOLD_JPY,
    max_change: float = MAX_CHANGE_RATIO,
    sanity: dict | None = None,
) -> dict:
    """25行それぞれの 旧値/新値/差分/採用可否/スキップ理由 を決める.

    フィルタ順序（設計書ステップ4の固定順）:
      1. 価格ソースに銘柄が無い / 交差検証で ±5% 超 → 欠落扱い・前回値維持
      2. ``max(旧, 新) < ¥100``（ダスト） → 書かない
      3. ``|新-旧|/旧 > 20%`` → その行だけ書かず通知
      4. 新値 == 旧値 → 書かない
    """
    cross = cross or {}
    guard_name = f"change_gt_{GUARD_PCT}pct"
    abort_all = bool(sanity and not sanity.get("ok", True))
    plan_rows: list[dict] = []

    for row in rows:
        name = str(row.get("name", ""))
        old_value = int(row.get("value", 0))
        parsed = parse_name(name)
        item = {
            "asset_id": str(row.get("asset_id", "")),
            "name": name,
            "symbol": None,
            "exchange": None,
            "quantity": None,
            "price_jpy": None,
            "cross_check": None,
            "old_value": old_value,
            "new_value": None,
            "delta": None,
            "delta_pct": None,
            "adopted": False,
            "skip_reason": None,
            "notify": False,
        }

        if parsed is None:
            item["skip_reason"] = "name_unparsable"
            plan_rows.append(item)
            continue

        item["symbol"] = parsed["symbol"]
        item["exchange"] = parsed["exchange"]
        item["quantity"] = parsed["quantity"]

        symbol = parsed["symbol"]
        price = prices.get(symbol)
        item["price_jpy"] = price
        check = cross.get(symbol)
        item["cross_check"] = check

        # --- 1a. 数量が読めない（名称の書式異常）
        if parsed["quantity"] <= 0:
            item["skip_reason"] = "quote_quantity_zero"
            plan_rows.append(item)
            continue

        # --- 1b. 価格ソースにその銘柄が無い → 前回値維持
        if price is None:
            item["skip_reason"] = "price_missing"
            plan_rows.append(item)
            continue

        new_value = round(parsed["quantity"] * price)
        item["new_value"] = new_value
        item["delta"] = new_value - old_value
        item["delta_pct"] = (
            round((new_value - old_value) / old_value * 100, 4) if old_value else None
        )

        # --- 全体 sanity 不成立（BTC の CG/Binance 乖離 > ±5%）→ 当日は全行不採用.
        #     診断用に計算結果は残すが、理由は全行そろえて global_sanity_aborted にする.
        if abort_all:
            item["skip_reason"] = "global_sanity_aborted"
            plan_rows.append(item)
            continue

        # --- 1c. 交差検証で ±5% 超 → その価格は欠落扱い（前回値維持）
        if check is not None and check.get("checked") and not check.get("ok"):
            dev = check.get("deviation_pct")
            item["skip_reason"] = (
                f"cross_check_failed:{dev:+.2f}%" if isinstance(dev, float)
                else "cross_check_failed"
            )
            plan_rows.append(item)
            continue

        # --- 2. ダスト（±20% より先に適用する。¥4→¥5 の +25% をここで無害化）
        if max(old_value, new_value) < dust_threshold:
            item["skip_reason"] = f"dust_lt_{dust_threshold}"
            plan_rows.append(item)
            continue

        # --- 旧値0 の防御（比率が定義できない・ダストを通り抜けた場合のみ）
        if old_value <= 0:
            item["skip_reason"] = "old_zero_guard"
            item["notify"] = True
            plan_rows.append(item)
            continue

        # --- 3. ±20% ガード（その行だけ書かず通知）
        ratio = (new_value - old_value) / old_value
        if abs(ratio) > max_change:
            item["skip_reason"] = guard_name
            item["notify"] = True
            plan_rows.append(item)
            continue

        # --- 4. 無変化
        if new_value == old_value:
            item["skip_reason"] = "unchanged"
            plan_rows.append(item)
            continue

        item["adopted"] = True
        plan_rows.append(item)

    return {
        "generated_at": generated_at or _now_iso(),
        "mode": "dry_run",
        "writes_performed": 0,
        "module_version": VERSION,
        "thresholds": {
            "dust_jpy": dust_threshold,
            "max_change_pct": round(max_change * 100, 4),
            "cross_check_tolerance_pct": CROSS_CHECK_TOLERANCE * 100,
            "total_delta_tolerance_jpy": TOTAL_TOLERANCE_JPY,
        },
        "global_sanity": sanity,
        "cross_check": [cross[s] for s in sorted(cross)],
        "rows": plan_rows,
        "summary": summarise(plan_rows, guard_name),
        "expected": expected_effects(plan_rows),
        # 本モジュールは MF へ接続しない: 実測の http ログを main() が差し込むまで 0
        "http_requests": [],
        "http_request_count": 0,
        "mf_request_count": 0,
        "mf_non_get_count": 0,
        "notifications": [
            {"name": r["name"], "reason": r["skip_reason"],
             "old_value": r["old_value"], "new_value": r["new_value"],
             "delta_pct": r["delta_pct"]}
            for r in plan_rows if r["notify"]
        ],
    }


def summarise(plan_rows: list[dict], guard_name: str) -> dict:
    adopted = [r for r in plan_rows if r["adopted"]]
    old_adopted = sum(r["old_value"] for r in adopted)
    new_adopted = sum(int(r["new_value"]) for r in adopted)
    delta = new_adopted - old_adopted
    changes = [abs((r["new_value"] - r["old_value"]) / r["old_value"]) for r in adopted]
    reasons = Counter(r["skip_reason"] for r in plan_rows if not r["adopted"])

    return {
        "rows_total": len(plan_rows),
        "adopted_rows": len(adopted),
        "skipped_rows": len(plan_rows) - len(adopted),
        "old_total_all": sum(r["old_value"] for r in plan_rows),
        "old_total_adopted": old_adopted,
        "new_total_adopted": new_adopted,
        "delta_adopted": delta,
        "delta_pct_adopted": round(delta / old_adopted * 100, 3) if old_adopted else None,
        "max_change_pct_adopted": round(max(changes) * 100, 3) if changes else None,
        "guard_triggered_rows": sum(1 for r in plan_rows if r["skip_reason"] == guard_name),
        "notification_rows": sum(1 for r in plan_rows if r["notify"]),
        "skip_reasons": dict(sorted(reasons.items())),
        "projected_total_all_after": sum(r["old_value"] for r in plan_rows) + delta,
    }


def expected_effects(plan_rows: list[dict]) -> dict:
    """実行カードが照合すべき期待値（3段検証の期待側）. ここでは何も送らない."""
    adopted = [r for r in plan_rows if r["adopted"]]
    return {
        "rows_to_write": [r["name"] for r in adopted],
        "post_requests_expected": len(adopted),
        "expected_post_status": 302,
        "sum_delta_jpy": sum(r["delta"] for r in adopted),
        "total_delta_tolerance_jpy": TOTAL_TOLERANCE_JPY,
        "values_after": {r["name"]: r["new_value"] for r in adopted},
        "unchanged_rows": [r["name"] for r in plan_rows
                           if not r["adopted"] and r["new_value"] is not None],
    }


# ---------------------------------------------------------------------------
# 検証ロジック（書込後の3段検証 — 純関数. 実行カードが使う）
# ---------------------------------------------------------------------------


def verify_post_statuses(statuses: list[int], expected_posts: int) -> dict:
    """段1: 各 POST が 302 で、本数が計画と一致するか."""
    problems: list[str] = []
    bad = [(i, s) for i, s in enumerate(statuses) if s != 302]
    if bad:
        problems.append(f"non_302: {bad}")
    if len(statuses) != expected_posts:
        problems.append(f"post_count {len(statuses)} != expected {expected_posts}")
    return {"ok": not problems, "checked": len(statuses),
            "expected_posts": expected_posts, "problems": problems}


def verify_row_values(before: list[dict], after: list[dict], plan: dict) -> dict:
    """段2: 再GETした25行が意図通り（書いた行=新値・他=旧値・名称/件数不変）."""
    problems: list[str] = []
    after_map = {str(r.get("name")): int(r.get("value", -1)) for r in after}
    if len(before) != len(after):
        problems.append(f"row_count {len(before)} -> {len(after)}")

    written = {r["name"]: r["new_value"] for r in plan["rows"] if r["adopted"]}
    for row in plan["rows"]:
        name = row["name"]
        if name not in after_map:
            problems.append(f"missing_row: {name}")
            continue
        expected = written[name] if row["adopted"] else row["old_value"]
        if after_map[name] != expected:
            problems.append(f"value_mismatch: {name} {after_map[name]} != {expected}")

    extra = set(after_map) - {r["name"] for r in plan["rows"]}
    if extra:
        problems.append(f"unexpected_rows: {sorted(extra)}")
    return {"ok": not problems, "problems": problems, "rows_compared": len(plan["rows"])}


def verify_total_delta(
    page_total_before: int, page_total_after: int, plan: dict,
    tolerance: int = TOTAL_TOLERANCE_JPY,
) -> dict:
    """段3a: ページの資産総額の増分 == Σ(新−旧)（丸め差 ±tolerance 許容）."""
    expected = sum(r["delta"] for r in plan["rows"] if r["adopted"])
    actual = int(page_total_after) - int(page_total_before)
    diff = actual - expected
    return {
        "ok": abs(diff) <= tolerance,
        "page_delta": actual,
        "sum_row_delta": expected,
        "diff": diff,
        "tolerance_jpy": tolerance,
        "problems": [] if abs(diff) <= tolerance else [f"delta_diff {diff}"],
    }


def verify_write_count(http_log: list[dict], plan: dict) -> dict:
    """段3b: MF宛て非GET数 == 書いた行数（余計な書込ゼロの証明）."""
    mf_non_get = [
        e for e in http_log
        if "moneyforward" in str(e.get("host", "")).lower()
        and str(e.get("method", "")).upper() != "GET"
    ]
    expected = sum(1 for r in plan["rows"] if r["adopted"])
    return {
        "ok": len(mf_non_get) == expected,
        "mf_non_get": len(mf_non_get),
        "expected": expected,
        "problems": [] if len(mf_non_get) == expected else ["write_count_mismatch"],
    }


def verify_all(
    *, statuses: list[int], before: list[dict], after: list[dict],
    page_total_before: int, page_total_after: int, http_log: list[dict], plan: dict,
    tolerance: int = TOTAL_TOLERANCE_JPY,
) -> dict:
    """3段検証を一括. どれか1つでも False なら呼び出し側は即以後中止する."""
    checks = {
        "post_statuses": verify_post_statuses(
            statuses, sum(1 for r in plan["rows"] if r["adopted"])
        ),
        "row_values": verify_row_values(before, after, plan),
        "total_delta": verify_total_delta(
            page_total_before, page_total_after, plan, tolerance
        ),
        "write_count": verify_write_count(http_log, plan),
    }
    return {"ok": all(c["ok"] for c in checks.values()), "checks": checks}


# ---------------------------------------------------------------------------
# 入出力
# ---------------------------------------------------------------------------


def load_rows(path: str | pathlib.Path) -> list[dict]:
    """行データを読む. 次の3形式を受ける.

    * ``[{asset_id, name, value}, ...]``
    * ``{"rows": [...]}``（本リポジトリの fixture 形式）
    * t_d4015227 の ``phaseA_result.json``（``portfolio_forms`` から
      ``action=/bs/portfolio/edit`` の25件を抽出）
    """
    payload = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))

    if isinstance(payload, dict) and "portfolio_forms" in payload:
        rows = []
        for form in payload["portfolio_forms"]:
            if form.get("action") != "/bs/portfolio/edit":
                continue
            values = {i.get("name"): i.get("value") for i in form.get("inputs", [])}
            rows.append({
                "asset_id": values.get("user_asset_det[id]"),
                "name": values.get("user_asset_det[name]"),
                "value": int(values.get("user_asset_det[value]") or 0),
            })
        if not rows:
            raise ValueError(f"{path}: no /bs/portfolio/edit forms")
        return rows

    if isinstance(payload, dict):
        payload = payload.get("rows")
    if not isinstance(payload, list):
        raise ValueError(f"{path}: unsupported rows format")

    rows = []
    for item in payload:
        rows.append({
            "asset_id": str(item.get("asset_id", "")),
            "name": str(item["name"]),
            "value": int(item["value"]),
        })
    return rows


def load_binance_prices(path: str | pathlib.Path) -> dict[str, float]:
    """Binance 価格 fixture を読む. キーは ``BTC`` / ``BTCJPY`` のどちらでも受ける.

    正規化しないと ``cross_check`` が静かに全銘柄 unchecked になる（実測で踏んだ罠）.
    """
    payload = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    raw = payload.get("prices", payload) if isinstance(payload, dict) else {}
    out: dict[str, float] = {}
    for key, value in raw.items():
        if isinstance(value, dict):
            value = value.get("price")
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            continue
        try:
            price = float(value)
        except ValueError:
            continue
        if price <= 0:
            continue
        symbol = str(key).upper()
        if symbol.endswith("JPY"):
            symbol = symbol[:-3]
        out[symbol] = price
    return out


def load_prices(paths: list[str]) -> dict[str, float]:
    """価格 fixture を読む（複数ファイルのマージ可・CG id キー）."""
    prices: dict[str, float] = {}
    for path in paths:
        payload = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
        src = payload.get("prices", payload) if isinstance(payload, dict) else {}
        for cg_id, value in src.items():
            if isinstance(value, dict):
                value = value.get("jpy")
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                prices[cg_id] = float(value)
    return prices


def cg_ids_to_symbols(cg_prices: dict[str, float]) -> dict[str, float]:
    """CG id キーの価格を 通貨略称キーへ写像（未知 id は捨てる）."""
    by_id = {cg_id: symbol for symbol, cg_id in COINGECKO_IDS.items()}
    out: dict[str, float] = {}
    for cg_id, price in cg_prices.items():
        symbol = by_id.get(cg_id)
        if symbol:
            out[symbol] = price
    return out


def scan_for_secrets(text: str) -> list[str]:
    """token/CSRF/資格情報らしき文字列を検出する（出力直前の門）."""
    hits: list[str] = []
    for pattern in SECRET_PATTERNS:
        for match in pattern.finditer(text):
            snippet = match.group(0)
            # 長い不透明トークンはパターン名だけ残し、値は出さない
            hits.append(
                f"pattern={pattern.pattern[:24]}... len={len(snippet)}"
                if len(snippet) >= 40 else snippet
            )
    return hits


def write_json(path: str | pathlib.Path, payload: dict) -> pathlib.Path:
    """JSON を書く. token/CSRF を検出したら書かずに落ちる."""
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    hits = scan_for_secrets(text)
    if hits:
        raise SecretLeakError(f"refusing to write {path}: {hits[:5]}")
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="MF手入力暗号資産25行の価格追随計画（ドライラン・MFへ書込しない）"
    )
    parser.add_argument("--rows-json", required=True,
                        help="25行の元データ（fixture / phaseA_result.json）")
    parser.add_argument("--out", required=True, help="計画JSONの出力先")
    parser.add_argument("--prices-json", action="append", default=None, metavar="PATH",
                        help="価格 fixture（CG id キー）を実取得の代わりに使う. 複数可")
    parser.add_argument("--binance-json", default=None,
                        help="Binance JPY 価格 fixture（通貨略称キー）")
    parser.add_argument("--no-cross-check", action="store_true",
                        help="交差検証をスキップ（fixture 無しのオフライン時）")
    parser.add_argument("--http-log", default=None,
                        help="HTTPリクエスト記録の出力先（既定: <out>.http.json）")
    parser.add_argument("--now", default=None,
                        help="generated_at を固定する（テスト用・ISO8601）")
    parser.add_argument("--quiet", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    http_log: list[dict] = []
    source: dict = {}
    available_ids: set[str]

    if args.prices_json:
        cg_prices = load_prices(args.prices_json)          # CG id キー
        prices = cg_ids_to_symbols(cg_prices)             # 通貨略称キーへ写像
        available_ids = set(cg_prices)
        source["coingecko"] = {"mode": "fixture", "files": args.prices_json}
    else:
        try:
            prices, raw = fetch_coingecko_prices(log=http_log)   # 既に通貨略称キー
        except Exception as exc:  # noqa: BLE001 - CLI は失敗を1行で返す
            print(f"価格取得に失敗: {exc!r}", file=sys.stderr)
            return 2
        available_ids = {k for k in raw} if isinstance(raw, dict) else set()
        source["coingecko"] = {"mode": "live", "calls": 1}

    missing_ids = [i for i in COINGECKO_IDS.values() if i not in available_ids]

    if args.no_cross_check:
        binance_prices: dict[str, float] = {}
        source["binance"] = {"mode": "disabled"}
    elif args.binance_json:
        binance_prices = load_binance_prices(args.binance_json)
        source["binance"] = {"mode": "fixture", "file": args.binance_json}
    else:
        binance_prices = fetch_binance_prices(log=http_log)
        source["binance"] = {"mode": "live",
                             "symbols": list(binance_prices), "calls": len(http_log)}

    cross = cross_check(prices, binance_prices)
    sanity = global_sanity(prices, binance_prices)
    rows = load_rows(args.rows_json)
    plan = build_plan(rows, prices, cross, generated_at=args.now, sanity=sanity)

    plan["price_source"] = source
    plan["prices_jpy"] = dict(sorted(prices.items()))
    plan["coingecko_missing_ids"] = missing_ids
    plan["binance_jpy"] = dict(sorted(binance_prices.items()))
    plan["cross_check"] = [cross[s] for s in sorted(cross)]
    plan["http_requests"] = http_log
    plan["http_request_count"] = len(http_log)
    plan["mf_request_count"] = sum(
        1 for e in http_log if "moneyforward" in str(e.get("host", "")).lower()
    )
    plan["mf_non_get_count"] = sum(
        1 for e in http_log
        if "moneyforward" in str(e.get("host", "")).lower()
        and str(e.get("method", "")).upper() != "GET"
    )

    out = write_json(args.out, plan)
    log_path = args.http_log or (str(out) + ".http.json")
    write_json(log_path, {"requests": http_log,
                          "mf_request_count": plan["mf_request_count"],
                          "mf_non_get_count": plan["mf_non_get_count"]})

    summary = plan["summary"]
    if not args.quiet:
        print(f"計画: {out}")
        print(
            f"  行 {summary['rows_total']} / 採用 {summary['adopted_rows']} / "
            f"スキップ {summary['skipped_rows']} "
            f"(ガード発動 {summary['guard_triggered_rows']}・通知 {summary['notification_rows']})"
        )
        print(
            f"  採用行 旧 ¥{summary['old_total_adopted']:,} → 新 ¥{summary['new_total_adopted']:,}"
            f" ({summary['delta_adopted']:+,} / {summary['delta_pct_adopted']}%)"
            f"・最大変化 {summary['max_change_pct_adopted']}%"
        )
        print(f"  スキップ内訳: {summary['skip_reasons']}")
        print(f"  MF宛てリクエスト: {plan['mf_request_count']}（非GET {plan['mf_non_get_count']}）")
    return 0 if sanity.get("ok") else 3


if __name__ == "__main__":
    raise SystemExit(main())

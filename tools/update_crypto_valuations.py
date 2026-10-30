#!/usr/bin/env python3
"""MF 手入力暗号資産 25行の評価額を毎朝 CoinGecko JPY 価格に追随させる（実行器）.

計画生成は姉妹モジュール `mf_crypto_daily`（価格取得・フィルタ・±20%ガード・検証の
純関数群・MF へ接続しない）を使い、本モジュールはその前後を担う:

  1. GET /bs/portfolio（auth-state クッキー・ログイン操作なし）→ 編集フォーム25個を解析
  2. 計画生成（mf_crypto_daily.build_plan — 価格欠落/ダスト/±20%/無変化のフィルタ済み）
  3. ドライラン（既定）: 差分表示のみ・MF への非 GET は 0
  4. --execute: 採用行だけ `POST /bs/portfolio/edit` + hidden `_method=put` で 1件ずつ更新
     - 各件の直後に /bs/portfolio を再取得し、その行の金額が新評価額と一致することを確認
     - 全件後に 3段検証（POST 302 / 25行の値 / 資産総額の増分 / 非GET数==書込数）
  5. ガード: ±20% 超の行は書かず Telegram 通知。価格欠落行は前回値のまま維持。
     更新 0件かつ通知行 0 の日は何も送らない。

設計: kanban t_d4015227 添付 `design_daily_crypto_update.md`（実装カード t_f268c97c）。
標準ライブラリのみ。`--guard-test` は MF に一切接続しないオフライン試験モード。
authenticity_token はメモリ内で使うだけで、ログ/JSON には決して書かない。

使い方::

    # ドライラン（既定・送信なし・差分だけ表示）
    python3 -B tools/update_crypto_valuations.py

    # 実更新（要: 事前承認。cron では flag ファイル存在時のみ --execute になる）
    python3 -B tools/update_crypto_valuations.py --execute

    # ガード試験（オフライン・BTC価格を2.5倍に潰して ±20% ガードを発火させる）
    python3 -B tools/update_crypto_valuations.py --guard-test --send-notify
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

TOOLS_DIR = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS_DIR))

import mf_crypto_daily as daily  # noqa: E402

VERSION = "1.0.0"
JST = timezone(timedelta(hours=9))

DEFAULT_MF_URL = "https://mizuho.x.moneyforward.com/bs/portfolio"
DEFAULT_AUTH_STATE = pathlib.Path.home() / "mf-work/mf-dashboard/data/auth-state.json"
DEFAULT_NOTIFY_CMD = "ssh root@100.110.37.47 python3 /root/mf-notify-telegram.py"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) mf-dashboard-update-crypto-valuations/"
    f"{VERSION}"
)
PAGE_TOTAL_RE = re.compile(r"資産総額：\s*([0-9,]+)\s*円")


class MFPageError(RuntimeError):
    """/bs/portfolio の解析に失敗（編集フォームが無い等）."""


class MFRequestError(RuntimeError):
    """MF へのリクエストが期待した応答にならない."""


# ---------------------------------------------------------------------------
# /bs/portfolio の解析（編集フォーム25個・資産総額）
# ---------------------------------------------------------------------------


class _FormCollector(HTMLParser):
    """form 要素ごとに input の name→value を集める（属性順序は不問）."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[dict] = []
        self._current: dict | None = None

    @staticmethod
    def _attrs(attrs) -> dict:
        return {key: (value if value is not None else "") for key, value in attrs}

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag == "form":
            meta = self._attrs(attrs)
            self._current = {"action": meta.get("action", ""), "fields": {}}
        elif tag == "input" and self._current is not None:
            meta = self._attrs(attrs)
            name = meta.get("name")
            if name:
                self._current["fields"][name] = meta.get("value", "")

    handle_startendtag = handle_starttag  # <input ... /> も同一経路

    def handle_endtag(self, tag: str) -> None:
        if tag == "form" and self._current is not None:
            self.forms.append(self._current)
            self._current = None


def parse_portfolio(html: str) -> dict:
    """/bs/portfolio HTML → {rows, forms_by_id, page_total, form_count}.

    rows は plan 用の最小項目 {asset_id, name, value}。forms_by_id は実更新用の
    全フィールド（authenticity_token を含む・**JSON に書かずメモリで消費**）。
    `user_asset_det[id]` が空のフォーム＝新規登録用（同ID重複在住・実測）は除外。
    """
    collector = _FormCollector()
    collector.feed(html)
    rows: list[dict] = []
    forms_by_id: dict[str, dict] = {}
    form_count = 0
    for form in collector.forms:
        if form["action"] != "/bs/portfolio/edit":
            continue
        form_count += 1
        asset_id = form["fields"].get("user_asset_det[id]", "")
        if not asset_id:
            continue
        rows.append({
            "asset_id": asset_id,
            "name": form["fields"].get("user_asset_det[name]", ""),
            "value": int(form["fields"].get("user_asset_det[value]") or 0),
        })
        forms_by_id[asset_id] = form["fields"]
    if not rows:
        raise MFPageError("no /bs/portfolio/edit forms with asset id")
    match = PAGE_TOTAL_RE.search(html)
    page_total = int(match.group(1).replace(",", "")) if match else None
    return {"rows": rows, "forms_by_id": forms_by_id,
            "page_total": page_total, "form_count": form_count}


# ---------------------------------------------------------------------------
# MF クライアント（クッキーは auth-state.json から・値は決して出力しない）
# ---------------------------------------------------------------------------


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """302 を追わず HTTPError(302) として返す（成功の証跡を残すため）."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


class MFClient:
    """auth-state.json（playwright storageState）のクッキーで /bs/portfolio を叩く."""

    def __init__(self, auth_state_path: pathlib.Path, base_url: str,
                 log: list[dict] | None = None) -> None:
        state = json.loads(pathlib.Path(auth_state_path).read_text(encoding="utf-8"))
        pairs = [
            f"{c['name']}={c['value']}"
            for c in state.get("cookies", [])
            if "moneyforward" in str(c.get("domain", ""))
        ]
        if not pairs:
            raise MFRequestError(f"no moneyforward cookies in {auth_state_path}")
        self._cookie_header = "; ".join(pairs)
        self._portfolio_url = base_url
        self._edit_url = base_url.rstrip("/") + "/edit"
        self._host = urllib.parse.urlsplit(base_url).hostname or ""
        self.log = log if log is not None else []

    def _record(self, method: str, url: str, status: int | None) -> None:
        parts = urllib.parse.urlsplit(url)
        self.log.append({
            "ts": datetime.now(JST).isoformat(timespec="seconds"),
            "method": method, "host": self._host, "path": parts.path,
            "query": parts.query, "status": status,
        })

    def get_html(self) -> str:
        req = urllib.request.Request(self._portfolio_url, headers={
            "User-Agent": USER_AGENT,
            "Cookie": self._cookie_header,
            "Accept": "text/html,application/xhtml+xml",
            "Referer": self._portfolio_url,
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read().decode("utf-8", "replace")
                self._record("GET", self._portfolio_url, resp.status)
                return body
        except urllib.error.HTTPError as exc:
            self._record("GET", self._portfolio_url, exc.code)
            raise MFRequestError(f"GET /bs/portfolio -> HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            self._record("GET", self._portfolio_url, None)
            raise MFRequestError(f"GET /bs/portfolio failed: {exc!r}") from exc

    def get_portfolio(self) -> dict:
        return parse_portfolio(self.get_html())

    def put_asset_value(self, fields: dict, new_value: int) -> int:
        """編集フォームを serialize し `user_asset_det[value]` だけ差し替えて POST.

        項目順・名称・entried_price/entried_at は原形維持（数量は名称文字列に
        埋め込みなので触らない）。期待応答は 302。
        """
        payload_pairs = [
            (name, str(new_value) if name == "user_asset_det[value]" else value)
            for name, value in fields.items()
        ]
        data = urllib.parse.urlencode(payload_pairs).encode("utf-8")
        req = urllib.request.Request(self._edit_url, data=data, headers={
            "User-Agent": USER_AGENT,
            "Cookie": self._cookie_header,
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": self._portfolio_url,
        })
        opener = urllib.request.build_opener(NoRedirectHandler())
        try:
            resp = opener.open(req, timeout=30)
            status = resp.status
            resp.read()
        except urllib.error.HTTPError as exc:
            status = exc.code
            exc.read()
        except (urllib.error.URLError, TimeoutError) as exc:
            self._record("POST", self._edit_url, None)
            raise MFRequestError(f"POST /bs/portfolio/edit failed: {exc!r}") from exc
        self._record("POST", self._edit_url, status)
        return status


# ---------------------------------------------------------------------------
# 通知（既存の Telegram リレーに合流・失敗しても本処理は落とさない）
# ---------------------------------------------------------------------------


def guard_message(row: dict) -> str:
    pct = row.get("delta_pct")
    pct_text = f"{pct:+.1f}%" if isinstance(pct, (int, float)) else "?"
    return (
        f"[MF暗号資産] ±20%ガード発動・更新スキップ: {row['name']} "
        f"{row['old_value']:,}→{row['new_value']:,}円 ({pct_text})"
    )


def summary_message(summary: dict, mode: str) -> str:
    return (
        f"[MF暗号資産] 評価額更新完了({mode}): {summary['adopted_rows']}件 "
        f"Δ{summary['delta_adopted']:+,}円 "
        f"({summary['old_total_adopted']:,}→{summary['new_total_adopted']:,}円) 検証OK"
    )


def send_notification(notify_cmd: str, message: str, enabled: bool) -> str:
    """enabled=False なら送らず標準出力へ（ドライランは常に送らない）.

    実装メモ（2026-10-30 実測・rc=2 で2度失敗した経緯）: ssh は引数を空白連結して
    **リモートシェル**に渡す。よって (a) ローカルで shlex.quote してもローカルシェルに
    剥がれ、(b) 生文字列は `(+13.8%)` 等の括弧でリモートの構文エラーになる。
    正解は「ローカルシェルを使わない引数リスト形式 + 最終引数を shlex.quote 済みに
    する」——quote がリモートシェルで解釈され、スクリプトには 1 引数として届く
    （mf-daily-sync.sh の `printf %q` と同じ型）。
    """
    if not enabled:
        print(f"[notify:skipped-dry] {message}")
        return "skipped"
    argv = shlex.split(notify_cmd) + [shlex.quote(message)]
    try:
        proc = subprocess.run(argv, check=False, timeout=60,
                              capture_output=True, text=True)
        if proc.returncode != 0:
            err = (proc.stderr or "").strip().splitlines()[-1:]
            print(f"[notify:failed rc={proc.returncode} {err}] {message}",
                  file=sys.stderr)
            return "failed"
        print(f"[notify:sent] {message}")
        return "sent"
    except (subprocess.SubprocessError, OSError) as exc:
        print(f"[notify:error {exc!r}] {message}", file=sys.stderr)
        return "failed"


# ---------------------------------------------------------------------------
# ガード試験（オフライン・MF に接続しない）
# ---------------------------------------------------------------------------


def run_guard_test(poison_symbol: str, poison_factor: float,
                   fixtures_dir: pathlib.Path | None = None) -> dict:
    """1銘柄の価格を意図的に壊し、±20%ガードと価格欠落スキップを発火させる."""
    fix = fixtures_dir or (TOOLS_DIR / "tests" / "fixtures")
    rows = daily.load_rows(fix / "portfolio_rows_20261030_1139.json")
    cg_fixture = str(fix / "cg_prices_20261030_1139.json")
    binance_fixture = str(fix / "binance_jpy_prices_20261030_1139.json")
    prices = daily.cg_ids_to_symbols(daily.load_prices([cg_fixture]))
    binance = daily.load_binance_prices(binance_fixture)
    if poison_symbol not in prices:
        raise SystemExit(f"--poison-symbol {poison_symbol} が価格fixtureに無い")
    prices[poison_symbol] = prices[poison_symbol] * poison_factor
    binance.pop(poison_symbol, None)  # 交差検証に誤って欠落扱いされないよう外す
    dropped = next(s for s in ("SUSDS", "USDS", "AVAX") if s in prices)
    del prices[dropped]  # 価格欠落→前回値維持 の実測用に 1 銘柄を落とす
    # （SUSDS は更新候補行 SUSDS(Zn)542.889824 が実在するので、
    #   「取得できれば更新される行が欠落で hold される」デモになる）
    cross = daily.cross_check(prices, binance)
    sanity = daily.global_sanity(prices, binance)
    plan = daily.build_plan(rows, prices, cross, sanity=sanity)
    plan["poison_note"] = f"{poison_symbol} price x{poison_factor}"
    plan["prices_jpy"] = dict(sorted(prices.items()))
    guard_rows = [r for r in plan["rows"] if r["skip_reason"] == "change_gt_20pct"]
    if not guard_rows:
        raise SystemExit("guard test failed: ±20% row did not trip")
    return {
        "mode": "guard_test",
        "poison_symbol": poison_symbol,
        "poison_factor": poison_factor,
        "dropped_symbol_for_price_missing": dropped,
        "guard_rows": guard_rows,
        "price_missing_rows": [r["name"] for r in plan["rows"]
                               if r["skip_reason"] == "price_missing"],
        "notifications": plan["notifications"],
        "summary": plan["summary"],
        "plan": plan,
    }


# ---------------------------------------------------------------------------
# メイン
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="MF暗号資産25行の評価額追随（既定はドライラン・--executeで実更新）"
    )
    parser.add_argument("--auth-state", default=str(DEFAULT_AUTH_STATE),
                        help="playwright storageState（クッキー取得元・値は出力しない）")
    parser.add_argument("--mf-url", default=DEFAULT_MF_URL)
    parser.add_argument("--out", default=None,
                        help="計画JSONの出力先（既定: <repo>/data/crypto-update/）")
    parser.add_argument("--rows-json", default=None,
                        help="行データをこの JSON から読む（MF GET をしない・--execute と併用不可）")
    parser.add_argument("--prices-json", action="append", default=None, metavar="PATH",
                        help="価格 fixture（CG id キー）を使う（オフライン/試験）")
    parser.add_argument("--binance-json", default=None,
                        help="Binance 価格 fixture（オフライン/試験）")
    parser.add_argument("--no-cross-check", action="store_true")
    parser.add_argument("--execute", action="store_true",
                        help="採用行を実更新する（未指定はドライラン・送信なし）")
    parser.add_argument("--limit", type=int, default=None, metavar="N",
                        help="--execute 時に採用行の先頭 N 件だけ更新する（実行順『1件→全件』用）")
    parser.add_argument("--notify-cmd", default=DEFAULT_NOTIFY_CMD,
                        help="Telegram 通知コマンド（メッセージを最終引数に付けて実行）")
    parser.add_argument("--send-notify", action="store_true",
                        help="ドライラン/試験モードでも通知を実際に送る（execute では常に送る）")
    parser.add_argument("--guard-test", action="store_true",
                        help="オフラインのガード発火試験（MF 接続なし）")
    parser.add_argument("--poison-symbol", default="BTC")
    parser.add_argument("--poison-factor", type=float, default=2.5)
    parser.add_argument("--min-post-interval", type=float, default=1.5)
    parser.add_argument("--fixtures-dir", default=None)
    parser.add_argument("--quiet", action="store_true")
    return parser


def print_plan_table(plan: dict) -> None:
    print(f"{'行':<28} {'旧値':>10} {'新値':>10} {'Δ%':>8}  判定")
    for r in plan["rows"]:
        new = "-" if r["new_value"] is None else f"{r['new_value']:,}"
        pct = "-" if r["delta_pct"] is None else f"{r['delta_pct']:+.2f}%"
        verdict = "更新" if r["adopted"] else (r["skip_reason"] or "skip")
        print(f"{r['name']:<28} {r['old_value']:>10,} {new:>10} {pct:>8}  {verdict}")
    s = plan["summary"]
    print(
        f"採用 {s['adopted_rows']}/{s['rows_total']} 行・"
        f"Δ{s['delta_adopted']:+,}円・ガード発動 {s['guard_triggered_rows']} 行・"
        f"スキップ内訳 {s['skip_reasons']}"
    )


def load_price_inputs(args, http_log: list[dict]) -> tuple[dict, dict, dict, list[str]]:
    """価格（CG/Binance）の取得（live または fixture）. 欠落 CG id 一覧も返す."""
    if args.prices_json:
        cg_prices = daily.load_prices(args.prices_json)  # CG id キー
        prices = daily.cg_ids_to_symbols(cg_prices)
        available = set(cg_prices)
        source = {"coingecko": {"mode": "fixture", "files": args.prices_json}}
    else:
        prices, raw = daily.fetch_coingecko_prices(log=http_log)
        available = set(raw) if isinstance(raw, dict) else set()
        source = {"coingecko": {"mode": "live", "calls": 1}}
    if args.no_cross_check:
        binance: dict[str, float] = {}
        source["binance"] = {"mode": "disabled"}
    elif args.binance_json:
        binance = daily.load_binance_prices(args.binance_json)
        source["binance"] = {"mode": "fixture", "file": args.binance_json}
    else:
        binance = daily.fetch_binance_prices(log=http_log)
        source["binance"] = {"mode": "live", "symbols": sorted(binance)}
    missing_ids = sorted(set(daily.COINGECKO_IDS.values()) - available)
    return prices, binance, source, missing_ids


def execute_plan(args, plan: dict, client: MFClient, forms_by_id: dict[str, dict],
                 before_rows: list[dict], page_total_before: int | None,
                 http_log: list[dict]) -> dict:
    """採用行を実更新し、 各件確認 + 3段検証まで行う（ガード行・欠落行には触らない）.

    ``args.limit`` が指定された場合は採用行の先頭 N 件だけを対象にする
    （カード実行順『ドライラン → 確認 → 実更新1件 → 全件』の1件目用）。
    """
    adopted = [r for r in plan["rows"] if r["adopted"]]
    limit = getattr(args, "limit", None)
    if limit is not None:
        adopted = adopted[:max(0, int(limit))]
        # 検証・要約は「実行した行だけ」にスコープする（未実行の採用行は旧値のまま
        # なので、フルプランのまま突合すると誤検知になる）
        plan = {**plan, "rows": adopted,
                "summary": daily.summarise(adopted, "change_gt_20pct")}
    statuses: list[int] = []
    per_row_checks: list[dict] = []
    aborted: str | None = None

    for row in adopted:
        fields = forms_by_id.get(str(row["asset_id"]))
        if fields is None:
            aborted = f"form_not_found: {row['name']}"
            break
        status = client.put_asset_value(fields, int(row["new_value"]))
        statuses.append(status)
        if status != 302:
            aborted = f"non_302 {status}: {row['name']}"
            break
        time.sleep(args.min_post_interval)
        page = client.get_portfolio()
        after_map = {r["asset_id"]: int(r["value"]) for r in page["rows"]}
        actual = after_map.get(str(row["asset_id"]))
        ok = actual == int(row["new_value"])
        per_row_checks.append({"name": row["name"], "expected": row["new_value"],
                               "actual": actual, "ok": ok})
        if not ok:
            aborted = (f"row_value_mismatch: {row['name']} "
                       f"{actual}!={row['new_value']}")
            break

    after = client.get_portfolio()
    verification = daily.verify_all(
        statuses=statuses, before=before_rows, after=after["rows"], plan=plan,
        page_total_before=page_total_before or 0,
        page_total_after=after["page_total"] or 0, http_log=http_log,
    )
    if limit is not None:
        # --limit 時はページに残りの行が正しく残るため unexpected_rows は正常
        rv = verification["checks"]["row_values"]
        rv["problems"] = [p for p in rv["problems"]
                          if not p.startswith("unexpected_rows")]
        rv["ok"] = not rv["problems"]
        verification["ok"] = all(c["ok"] for c in verification["checks"].values())
    if aborted:
        verification = {"ok": False, "checks": verification["checks"],
                        "aborted": aborted}
    return {
        "mode": "execute",
        "posts": statuses,
        "aborted": aborted,
        "per_row_checks": per_row_checks,
        "verification": verification,
        "executed_summary": plan["summary"],
        "page_total_before": page_total_before,
        "page_total_after": after["page_total"],
    }


def guard_test_messages(result: dict) -> list[str]:
    return [guard_message(row) for row in result["guard_rows"]]


def default_out_path(out: str | None, tag: str = "plan") -> pathlib.Path:
    if out:
        return pathlib.Path(out)
    stamp = datetime.now(JST).strftime("%Y%m%d-%H%M%S")
    base = TOOLS_DIR.parent / "data" / "crypto-update"
    base.mkdir(parents=True, exist_ok=True)
    return base / f"{tag}-{stamp}.json"


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    http_log: list[dict] = []

    # ---- ガード試験（オフライン・MF 接続なし）----
    if args.guard_test:
        if args.execute:
            print("--guard-test と --execute は併用不可", file=sys.stderr)
            return 2
        result = run_guard_test(args.poison_symbol, args.poison_factor,
                                pathlib.Path(args.fixtures_dir)
                                if args.fixtures_dir else None)
        print(f"ガード試験: {result['poison_symbol']} 価格×{result['poison_factor']} → "
              f"ガード発動 {len(result['guard_rows'])} 行・"
              f"価格欠落スキップ {len(result['price_missing_rows'])} 行")
        for msg in guard_test_messages(result):
            print("  " + msg)
            send_notification(args.notify_cmd, msg, enabled=args.send_notify)
        print(f"価格欠落で前回値維持: {result['price_missing_rows']}")
        out = default_out_path(args.out, "guardtest")
        daily.write_json(out, result["plan"])
        print(f"計画JSON: {out}")
        return 0

    # ---- 行データ（live GET または fixture）----
    if args.execute and args.rows_json:
        print("--execute は古い行データと併用不可（必ず live GET する）", file=sys.stderr)
        return 2
    client: MFClient | None = None
    try:
        if args.rows_json:
            rows = daily.load_rows(args.rows_json)
            page = {"page_total": None, "forms_by_id": {},
                    "source": str(args.rows_json)}
        else:
            client = MFClient(pathlib.Path(args.auth_state), args.mf_url,
                              log=http_log)
            page = client.get_portfolio()
            page["source"] = "live:/bs/portfolio"
            rows = page["rows"]
    except (MFRequestError, MFPageError) as exc:
        print(f"MF行データの取得に失敗: {exc!r}", file=sys.stderr)
        return 2

    # ---- 価格と計画 ----
    try:
        prices, binance, source, missing_ids = load_price_inputs(args, http_log)
    except Exception as exc:  # noqa: BLE001
        print(f"価格取得に失敗: {exc!r}", file=sys.stderr)
        return 2
    cross = daily.cross_check(prices, binance)
    sanity = daily.global_sanity(prices, binance)
    plan = daily.build_plan(rows, prices, cross, sanity=sanity)
    plan["price_source"] = source
    plan["coingecko_missing_ids"] = missing_ids
    plan["rows_source"] = page["source"]
    plan["prices_jpy"] = dict(sorted(prices.items()))
    plan["binance_jpy"] = dict(sorted(binance.items()))
    plan["http_requests"] = http_log
    plan["http_request_count"] = len(http_log)
    plan["mf_request_count"] = sum(
        1 for e in http_log if "moneyforward" in str(e.get("host", "")))
    plan["mf_non_get_count"] = sum(
        1 for e in http_log if "moneyforward" in str(e.get("host", ""))
        and str(e.get("method", "")).upper() != "GET")

    if not args.quiet:
        print(f"モード: {'execute' if args.execute else 'dry-run'}・"
              f"行ソース: {page['source']}")
        print_plan_table(plan)

    out = default_out_path(args.out)
    daily.write_json(out, plan)

    # ---- 全体 sanity（BTC 乖離 > ±5%）→ 当日は全更新中止＋通知 ----
    if not sanity.get("ok", True):
        msg = (f"[MF暗号資産] 当日の全更新を中止: "
               f"BTC CG/Binance 乖離 {sanity.get('btc_deviation_pct')}% "
               f"(許容 {sanity.get('tolerance_pct')}%)")
        send_notification(args.notify_cmd, msg,
                          enabled=args.execute or args.send_notify)
        print(msg, file=sys.stderr)
        return 3

    # ---- ±20% ガード行: 書かず通知 ----
    for row in [r for r in plan["rows"] if r["notify"]]:
        send_notification(args.notify_cmd, guard_message(row),
                          enabled=args.execute or args.send_notify)

    if not args.execute:
        s = plan["summary"]
        print(f"ドライラン完了（送信なし・MF非GET={plan['mf_non_get_count']}）: "
              f"採用 {s['adopted_rows']} 行・Δ{s['delta_adopted']:+,}円・計画JSON {out}")
        return 0

    # ---- 実更新（--execute・client は live GET 済みであることを保証済み）----
    assert client is not None
    result = execute_plan(args, plan, client, page["forms_by_id"], rows,
                          page.get("page_total"), http_log)
    plan["execution"] = result
    daily.write_json(out, plan)

    if result["aborted"] or not result["verification"]["ok"]:
        msg = (f"[MF暗号資産] 更新を中止: {result['aborted'] or '検証不一致'} "
               f"({len(result['posts'])}件POST後・以後の行は前回値維持)")
        send_notification(args.notify_cmd, msg, enabled=True)
        print(msg, file=sys.stderr)
        return 4

    executed = result["executed_summary"]
    if executed["adopted_rows"] > 0:
        send_notification(args.notify_cmd,
                          summary_message(executed, "execute"),
                          enabled=True)
    else:
        # 実行した行が 0 件の日（--limit 0 を含む）は何も送らない
        print("更新 0 件・通知行 0 → 何も送らない（仕様通り）")
    if not args.quiet:
        checks = result["verification"]["checks"]
        print(f"検証: post={checks['post_statuses']['ok']} "
              f"rows={checks['row_values']['ok']} "
              f"total={checks['total_delta']['ok']} "
              f"write_count={checks['write_count']['ok']}・計画JSON {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

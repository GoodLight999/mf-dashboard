#!/usr/bin/env python3
"""`tools/mf_crypto_daily.py` の単体テスト.

中心の受入: 2026-10-30 11:39 の実測（t_d4015227）で
`14行更新・¥453,953→¥441,573・−2.7%・最大変化6.0%・ガード0行` を再現する.

実測 fixture は `fixtures/` に固定（phaseA_result.json / cg_batch.json / cg_eurc.json /
binance_all.json から機械生成・生成器は gen_fixtures.py）.
ネットワークは一切使わない（fake urlopen に差し替える）.
"""

from __future__ import annotations

import io
import json
import pathlib
import sys
import urllib.error
import urllib.request

import pytest

TOOLS_DIR = pathlib.Path(__file__).resolve().parents[1]
FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"
sys.path.insert(0, str(TOOLS_DIR))

import mf_crypto_daily as m  # noqa: E402


# ---------------------------------------------------------------------------
# fixture 読み込み
# ---------------------------------------------------------------------------


def load_fixtures():
    rows = m.load_rows(FIXTURES / "portfolio_rows_20261030_1139.json")
    cg = m.cg_ids_to_symbols(m.load_prices([FIXTURES / "cg_prices_20261030_1139.json"]))
    binance = m.load_binance_prices(FIXTURES / "binance_jpy_prices_20261030_1139.json")
    return rows, cg, binance


def fixture_plan(**kwargs):
    rows, cg, binance = load_fixtures()
    cross = m.cross_check(cg, binance)
    sanity = m.global_sanity(cg, binance)
    return m.build_plan(rows, cg, cross, generated_at="2026-10-30T11:39:00+09:00",
                        sanity=sanity, **kwargs)


def row_by_name(plan, name):
    matches = [r for r in plan["rows"] if r["name"] == name]
    assert len(matches) == 1, (name, len(matches))
    return matches[0]


# 報告書（report_t_d4015227.md）の表と一致すべき「書く14行」
REPORT_ADOPTED = {
    "BTC(BitL)0.00612971": 74615,
    "BNB(Bn)0.84181057": 94667,
    "ETH(BitP)0.26851939": 93574,
    "SUSDS(Zn)542.889824": 95174,
    "SYRUPUSDC(Zn)184.91": 34560,
    "USDC(Zn)174.507647": 27447,
    "EURC(Zn)103.897185": 18297,
    "BTC(BitP)0.00012516": 1524,
    "ETH(Zn)0.0016724879": 583,
    "POL(Zn)27.917400291": 376,
    "BNB(Bn)0.00208146": 234,
    "SOL(Zn)0.014247754": 213,
    "AVAX(Zn)0.131346498": 172,
    "ETH(Zn)0.0003917191": 137,
}


# ---------------------------------------------------------------------------
# 受入: 実測値の再現
# ---------------------------------------------------------------------------


def test_reproduces_measured_summary():
    plan = fixture_plan()
    s = plan["summary"]

    assert s["rows_total"] == 25
    assert s["adopted_rows"] == 14, "実測は14行更新"
    assert s["skipped_rows"] == 11
    assert s["old_total_adopted"] == 453953, "実測の旧合計 ¥453,953"
    assert s["new_total_adopted"] == 441573, "実測の新合計 ¥441,573"
    assert s["delta_adopted"] == -12380
    assert round(s["delta_pct_adopted"], 1) == -2.7, "実測は −2.7%"
    assert round(s["max_change_pct_adopted"], 1) == 6.0, "実測の最大変化は 6.0%（ETH(BitP)）"
    assert s["guard_triggered_rows"] == 0, "実測はガード発動0行"
    assert s["notification_rows"] == 0
    assert plan["writes_performed"] == 0


def test_reproduces_every_adopted_row_value():
    plan = fixture_plan()
    adopted = {r["name"]: r["new_value"] for r in plan["rows"] if r["adopted"]}
    assert adopted == REPORT_ADOPTED


def test_reproduces_skip_reasons():
    plan = fixture_plan()
    s = plan["summary"]
    assert s["skip_reasons"] == {"dust_lt_100": 6, "price_missing": 5}

    # 価格ソースに無い5行（前回値維持）
    for name in ("JPY(Bn)0.70849", "GDOR(Zn)25", "RISE(Zn)1000",
                 "SHARKDOG(Zn)1", "WESTERNG(Zn)250000"):
        row = row_by_name(plan, name)
        assert row["skip_reason"] == "price_missing"
        assert row["new_value"] is None
        assert row["adopted"] is False
        assert row["old_value"] == 0

    # ダスト6行（¥4→¥5 の +25% もここで無害化される）
    dust = [r["name"] for r in plan["rows"] if r["skip_reason"] == "dust_lt_100"]
    assert len(dust) == 6
    assert "ETH(Zn)0.0000136788" in dust


def test_dust_is_applied_before_guard():
    """¥4→¥5 は +25% だが、ダスト判定が先なのでガード発動しない（設計の順序）."""
    plan = fixture_plan()
    row = row_by_name(plan, "ETH(Zn)0.0000136788")
    assert (row["old_value"], row["new_value"]) == (4, 5)
    assert row["delta_pct"] == 25.0
    assert row["skip_reason"] == "dust_lt_100"
    assert row["notify"] is False
    assert plan["summary"]["guard_triggered_rows"] == 0


def test_projection_keeps_unwritten_rows():
    plan = fixture_plan()
    s = plan["summary"]
    assert s["old_total_all"] == 453994
    assert s["projected_total_all_after"] == 441614  # 441573 + 未書込21円
    assert plan["expected"]["post_requests_expected"] == 14
    assert set(plan["expected"]["values_after"]) == set(REPORT_ADOPTED)


# ---------------------------------------------------------------------------
# 行フィルタの各分岐（順序込み）
# ---------------------------------------------------------------------------


def make_row(name, value, asset_id="1"):
    return {"asset_id": asset_id, "name": name, "value": value}


def test_guard_20pct_skips_and_notifies():
    rows = [make_row("BTC(BitL)1", 1000)]
    plan = m.build_plan(rows, {"BTC": 1300.0}, generated_at="x")
    row = plan["rows"][0]
    assert row["adopted"] is False
    assert row["skip_reason"] == "change_gt_20pct"
    assert row["notify"] is True
    assert row["delta"] == 300
    assert plan["summary"]["guard_triggered_rows"] == 1
    assert plan["notifications"][0]["name"] == "BTC(BitL)1"


def test_guard_boundary_exactly_20pct_is_allowed():
    rows = [make_row("BTC(BitL)1", 1000)]
    plan = m.build_plan(rows, {"BTC": 1200.0}, generated_at="x")
    row = plan["rows"][0]
    assert row["skip_reason"] is None and row["adopted"] is True


def test_guard_negative_direction():
    rows = [make_row("BTC(BitL)1", 1000)]
    plan = m.build_plan(rows, {"BTC": 700.0}, generated_at="x")
    assert plan["rows"][0]["skip_reason"] == "change_gt_20pct"
    assert plan["rows"][0]["delta_pct"] == -30.0


def test_unchanged_skip():
    rows = [make_row("BTC(BitL)0.5", 600)]
    plan = m.build_plan(rows, {"BTC": 1200.0}, generated_at="x")
    assert plan["rows"][0]["skip_reason"] == "unchanged"
    assert plan["rows"][0]["adopted"] is False


def test_price_missing_skips():
    rows = [make_row("GDOR(Zn)25", 0)]
    plan = m.build_plan(rows, {}, generated_at="x")
    assert plan["rows"][0]["skip_reason"] == "price_missing"
    assert plan["rows"][0]["new_value"] is None


def test_dust_boundary_is_strictly_less_than_100():
    # max(旧,新)=99 → ダスト / =100 → 通常判定に進む（変化率も小さい例で通す）
    plan99 = m.build_plan([make_row("BTC(BitL)0.00001", 98)], {"BTC": 9_900_000.0})
    assert plan99["rows"][0]["new_value"] == 99
    assert plan99["rows"][0]["skip_reason"] == "dust_lt_100"

    plan100 = m.build_plan([make_row("BTC(BitL)0.00001", 98)], {"BTC": 10_000_000.0})
    assert plan100["rows"][0]["new_value"] == 100
    assert plan100["rows"][0]["adopted"] is True


def test_unparsable_name_is_reported_not_crashed():
    plan = m.build_plan([make_row("変な名前", 500)], {"BTC": 1000.0})
    assert plan["rows"][0]["skip_reason"] == "name_unparsable"
    assert plan["summary"]["adopted_rows"] == 0


def test_global_sanity_aborts_whole_day():
    rows = [make_row("BTC(BitL)0.00612971", 78343),
            make_row("ETH(Zn)0.0016724879", 607)]
    prices = {"BTC": 12172759.0 * 1.20, "ETH": 348481.0}
    binance = {"BTC": 12172759.0, "ETH": 348612.0}
    sanity = m.global_sanity(prices, binance)
    assert sanity["ok"] is False and sanity["reason"] == "btc_deviation_over_tolerance"

    # 実運用同様、cross_check も渡した状態で「全行そろって中止」になること
    plan = m.build_plan(rows, prices, m.cross_check(prices, binance), sanity=sanity)
    assert plan["summary"]["adopted_rows"] == 0
    assert all(r["skip_reason"] == "global_sanity_aborted" for r in plan["rows"])
    # 計算結果自体は情報として残す（翌日の比較・原因調査用）
    assert all(r["new_value"] is not None for r in plan["rows"])
    assert plan["summary"]["guard_triggered_rows"] == 0


def test_cross_check_over_5pct_is_treated_as_missing():
    rows = [make_row("SOL(Zn)1", 15000)]
    prices = {"SOL": 16000.0}
    binance = {"SOL": 15000.0}  # +6.7% 乖離
    cross = m.cross_check(prices, binance)
    assert cross["SOL"]["ok"] is False

    plan = m.build_plan(rows, prices, cross)
    row = plan["rows"][0]
    assert row["adopted"] is False
    assert row["skip_reason"].startswith("cross_check_failed")
    assert row["new_value"] == 16000, "計算値は診断用に残すが採用しない"
    assert plan["summary"]["adopted_rows"] == 0


def test_cross_check_within_tolerance_is_accepted():
    prices = {"BTC": 12172759.0}
    binance = {"BTC": 12188355.0}  # -0.13%
    cross = m.cross_check(prices, binance)
    assert cross["BTC"]["ok"] is True
    assert cross["BTC"]["deviation_pct"] == pytest.approx(-0.1279, abs=1e-3)


def test_fixture_cross_check_all_pass():
    plan = fixture_plan()
    checked = [c for c in plan["cross_check"] if c["checked"]]
    assert {c["symbol"] for c in checked} == {"BTC", "ETH", "BNB", "SOL", "XRP", "POL"}
    assert all(c["ok"] for c in checked)
    # 交差検証が無い銘柄は checked=False（欠落扱いにしない）
    unchecked = {c["symbol"] for c in plan["cross_check"] if not c["checked"]}
    assert unchecked == {"USDC", "MORPHO", "USDS", "SYRUPUSDC", "SUSDS", "AVAX", "EURC"}


# ---------------------------------------------------------------------------
# CoinGecko id / 価格取得
# ---------------------------------------------------------------------------


def test_eurc_uses_euro_coin_id():
    assert m.COINGECKO_IDS["EURC"] == "euro-coin"
    assert "eurc" not in m.COINGECKO_IDS.values()


def test_eurc_price_only_resolves_through_euro_coin():
    ok = m.cg_ids_to_symbols({"euro-coin": 176.11})
    assert ok == {"EURC": 176.11}
    wrong = m.cg_ids_to_symbols({"eurc": 176.11})
    assert wrong == {}, "id を間違えると EURC の価格が付かない（欠落扱い）"


def test_coingecko_request_is_single_call_with_13_ids():
    calls = []

    def fake_http(url, log=None, **_kw):
        calls.append(url)
        payload = {cg_id: {"jpy": float(i + 1)} for i, cg_id in
                   enumerate(m.COINGECKO_IDS.values())}
        if log is not None:
            log.append({"host": "api.coingecko.com", "method": "GET", "status": 200})
        return payload, 200

    prices, _raw = m.fetch_coingecko_prices(http=fake_http)
    assert len(calls) == 1, "1コールで13銘柄"
    assert "vs_currencies=jpy" in calls[0]
    for cg_id in m.COINGECKO_IDS.values():
        assert cg_id in calls[0].split("ids=")[1].split("&")[0].split(",")
    assert len(prices) == 13
    assert "EURC" in prices


# ---------------------------------------------------------------------------
# HTTP ガード（MFへ出ないことの構造的証明）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("url", [
    "https://mizuho.x.moneyforward.com/bs/portfolio",
    "https://moneyforward.com/bs/portfolio/edit",
    "https://example.com/api",
])
def test_http_get_refuses_non_allowlisted_hosts(url):
    with pytest.raises(m.HostNotAllowed):
        m.http_get(url)


def test_forbidden_hosts_include_moneyforward():
    assert "moneyforward.com" in m.FORBIDDEN_HOSTS
    assert not (m.FORBIDDEN_HOSTS & m.ALLOWED_HOSTS)


class _FakeResponse(io.BytesIO):
    def __init__(self, body: bytes, status: int = 200):
        super().__init__(body)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_pipeline_only_issues_get_to_allowed_hosts(monkeypatch):
    """CG 1 + Binance 6 の実経路を通し、全リクエストが GET かつ許可ホストなことを証明."""
    seen: list[tuple[str, str]] = []

    def fake_urlopen(req, timeout=None):
        url = req.full_url
        seen.append((req.get_method(), url))
        assert req.get_method() == "GET", "GET 以外を出してはならない"
        if "coingecko" in url:
            body = {cg_id: {"jpy": 100.0} for cg_id in m.COINGECKO_IDS.values()}
            return _FakeResponse(json.dumps(body).encode())
        symbol = url.rsplit("=", 1)[-1]
        return _FakeResponse(json.dumps({"symbol": symbol, "price": "100.0"}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    log: list[dict] = []
    prices, _ = m.fetch_coingecko_prices(log=log)
    binance = m.fetch_binance_prices(log=log)

    assert len(prices) == 13 and len(binance) == 6
    assert len(seen) == 7
    assert all(method == "GET" for method, _ in seen)
    assert all(m._host_of(url) in m.ALLOWED_HOSTS for _, url in seen)
    assert not any("moneyforward" in url for _, url in seen)
    assert sum(1 for e in log if "moneyforward" in e["host"]) == 0


def test_retries_then_succeeds_on_429(monkeypatch):
    attempts = {"n": 0}

    def fake_urlopen(req, timeout=None):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)
        return _FakeResponse(b'{"bitcoin":{"jpy":1}}')

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    log: list[dict] = []
    payload, status = m.http_get(
        "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=jpy",
        log=log, sleep=lambda _s: None,
    )
    assert status == 200 and payload["bitcoin"]["jpy"] == 1
    assert attempts["n"] == 2
    assert log[0]["status"] == 429 and log[-1]["status"] == 200


def test_no_post_capable_call_exists_in_module_source():
    """モジュール内に『データ付き送信（POST）』の口が無いことを静的に確認."""
    import ast

    source = (TOOLS_DIR / "mf_crypto_daily.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    assert "urlencode" not in source, "フォーム送信用の urlencode を持たない"

    # urlopen / Request に data= を渡す箇所が無い（= GET しか作れない）
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            keywords = {kw.arg for kw in node.keywords}
            assert "data" not in keywords, f"data= を渡す呼び出しがある: {ast.dump(node)[:80]}"

    # "moneyforward" を含む文字列リテラルは禁止ホスト定義（と部分一致判定用の語）だけ
    literals = [n.value for n in ast.walk(tree)
                if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    mf_literals = {s for s in literals if "moneyforward" in s.lower()}
    assert mf_literals, "禁止ホスト定義が消えている"
    assert mf_literals <= (set(m.FORBIDDEN_HOSTS) | {"moneyforward"}), mf_literals


# ---------------------------------------------------------------------------
# 検証ロジック（書込後の3段検証）
# ---------------------------------------------------------------------------


def test_verify_post_statuses():
    plan = fixture_plan()
    ok = m.verify_post_statuses([302] * 14, 14)
    assert ok["ok"] is True

    bad = m.verify_post_statuses([302] * 13 + [200], 14)
    assert bad["ok"] is False and "non_302" in bad["problems"][0]

    short = m.verify_post_statuses([302] * 13, 14)
    assert short["ok"] is False and "post_count" in short["problems"][0]


def test_verify_row_values_detects_drift():
    plan = fixture_plan()
    before = [{"name": r["name"], "value": r["old_value"]} for r in plan["rows"]]
    after = [{"name": r["name"],
              "value": r["new_value"] if r["adopted"] else r["old_value"]}
             for r in plan["rows"]]
    assert m.verify_row_values(before, after, plan)["ok"] is True

    drifted = [dict(r) for r in after]
    drifted[0]["value"] += 1
    result = m.verify_row_values(before, drifted, plan)
    assert result["ok"] is False
    assert any("value_mismatch" in p for p in result["problems"])

    missing = after[:-1]
    assert m.verify_row_values(before, missing, plan)["ok"] is False


def test_verify_total_delta_tolerance():
    plan = fixture_plan()
    before, after = 6711784, 6711784 - 12380
    assert m.verify_total_delta(before, after, plan)["ok"] is True
    # 集計行の丸め差 ±¥10 は許容・±¥11 は不一致
    assert m.verify_total_delta(before, after + 10, plan)["ok"] is True
    assert m.verify_total_delta(before, after + 11, plan)["ok"] is False


def test_verify_write_count_counts_only_mf_non_get():
    plan = fixture_plan()
    log = [
        {"host": "api.coingecko.com", "method": "GET"},
        {"host": "api.binance.com", "method": "GET"},
        {"host": "mizuho.x.moneyforward.com", "method": "GET"},
    ] + [{"host": "mizuho.x.moneyforward.com", "method": "POST"}] * 14
    assert m.verify_write_count(log, plan)["ok"] is True

    too_many = log + [{"host": "mizuho.x.moneyforward.com", "method": "POST"}]
    assert m.verify_write_count(too_many, plan)["ok"] is False

    no_writes = m.verify_write_count(log[:-14], plan)
    assert no_writes["ok"] is False and no_writes["mf_non_get"] == 0


def test_verify_all_is_conjunctive():
    plan = fixture_plan()
    before = [{"name": r["name"], "value": r["old_value"]} for r in plan["rows"]]
    after = [{"name": r["name"],
              "value": r["new_value"] if r["adopted"] else r["old_value"]}
             for r in plan["rows"]]
    log = [{"host": "mizuho.x.moneyforward.com", "method": "POST"}] * 14
    good = m.verify_all(statuses=[302] * 14, before=before, after=after,
                        page_total_before=0, page_total_after=-12380,
                        http_log=log, plan=plan)
    assert good["ok"] is True
    assert set(good["checks"]) == {"post_statuses", "row_values", "total_delta", "write_count"}

    bad = m.verify_all(statuses=[302] * 14, before=before, after=after,
                       page_total_before=0, page_total_after=-12380,
                       http_log=log[:13], plan=plan)
    assert bad["ok"] is False
    assert bad["checks"]["write_count"]["ok"] is False


# ---------------------------------------------------------------------------
# token/CSRF を出さない門
# ---------------------------------------------------------------------------


def test_scan_for_secrets_catches_csrf_token():
    token = "A" * 43 + "+/abcdEFGH1234567890abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG=="
    assert m.scan_for_secrets(f'"authenticity_token": "{token}"')
    assert m.scan_for_secrets(token)


def test_scan_for_secrets_ignores_real_paths_and_plan():
    plan = fixture_plan()
    text = json.dumps(plan, ensure_ascii=False, indent=2)
    assert m.scan_for_secrets(text) == []
    assert m.scan_for_secrets("/root/ops/moneyforward/mf-dashboard/tools/tests/fixtures/x.json") == []


def test_write_json_refuses_secret_payload(tmp_path):
    with pytest.raises(m.SecretLeakError):
        m.write_json(tmp_path / "leak.json", {"authenticity_token": "abc"})
    assert not (tmp_path / "leak.json").exists()


def test_written_artifacts_contain_no_token(tmp_path):
    plan = fixture_plan()
    out = m.write_json(tmp_path / "plan.json", plan)
    text = out.read_text(encoding="utf-8")
    assert m.scan_for_secrets(text) == []
    assert "authenticity_token" not in text
    assert plan["mf_request_count"] == 0 and plan["mf_non_get_count"] == 0


# ---------------------------------------------------------------------------
# CLI 通し（fixture モード・ネットワーク無し）
# ---------------------------------------------------------------------------


def test_cli_live_path_end_to_end(monkeypatch, tmp_path):
    """実取得経路（CG 1コール + Binance 6コール）で同じ14行が再現すること.

    実測 fixture の価格を fake urlopen で返すので決定的. `fetch_coingecko_prices` が
    通貨略称キーを返す一方 fixture は CG id キー、という取り違えを検出するための回帰.
    """
    cg_fixture = json.loads((FIXTURES / "cg_prices_20261030_1139.json").read_text())["prices"]
    bn_fixture = m.load_binance_prices(FIXTURES / "binance_jpy_prices_20261030_1139.json")

    def fake_urlopen(req, timeout=None):
        url = req.full_url
        assert "moneyforward" not in url
        if "coingecko" in url:
            body = {cg_id: {"jpy": price} for cg_id, price in cg_fixture.items()}
            return _FakeResponse(json.dumps(body).encode())
        symbol = url.rsplit("=", 1)[-1]
        assert symbol.endswith("JPY")
        return _FakeResponse(
            json.dumps({"symbol": symbol, "price": str(bn_fixture[symbol[:-3]])}).encode()
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    out = tmp_path / "live.json"
    rc = m.main([
        "--rows-json", str(FIXTURES / "portfolio_rows_20261030_1139.json"),
        "--out", str(out), "--quiet",
    ])
    assert rc == 0
    plan = json.loads(out.read_text(encoding="utf-8"))
    s = plan["summary"]
    assert s["adopted_rows"] == 14
    assert (s["old_total_adopted"], s["new_total_adopted"]) == (453953, 441573)
    assert plan["price_source"]["coingecko"]["mode"] == "live"
    assert plan["price_source"]["binance"]["mode"] == "live"
    assert plan["coingecko_missing_ids"] == []
    assert len(plan["http_requests"]) == 7
    assert plan["mf_request_count"] == 0 and plan["mf_non_get_count"] == 0
    assert all(e["method"] == "GET" for e in plan["http_requests"])
    assert {c["symbol"] for c in plan["cross_check"] if c["checked"]} == {
        "BTC", "ETH", "BNB", "SOL", "XRP", "POL"
    }


def test_cli_writes_dryrun_json(tmp_path, capsys):
    out = tmp_path / "plan.json"
    rc = m.main([
        "--rows-json", str(FIXTURES / "portfolio_rows_20261030_1139.json"),
        "--prices-json", str(FIXTURES / "cg_prices_20261030_1139.json"),
        "--binance-json", str(FIXTURES / "binance_jpy_prices_20261030_1139.json"),
        "--now", "2026-10-30T11:39:00+09:00",
        "--out", str(out),
    ])
    assert rc == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["mode"] == "dry_run"
    assert payload["writes_performed"] == 0
    assert payload["summary"]["adopted_rows"] == 14
    assert payload["mf_request_count"] == 0 and payload["mf_non_get_count"] == 0
    assert payload["http_requests"] == []
    assert (tmp_path / "plan.json.http.json").exists()

    # 行ごとに必要な情報が揃っている（旧値/新値/差分/採用可否/スキップ理由）
    for row in payload["rows"]:
        for key in ("old_value", "new_value", "delta", "adopted", "skip_reason"):
            assert key in row, (row["name"], key)
    assert len(payload["rows"]) == 25

    printed = capsys.readouterr().out
    assert "採用 14" in printed
    assert "authenticity_token" not in printed


def test_cli_rejects_unreadable_rows(tmp_path):
    good = tmp_path / "unsupported.json"
    good.write_text('{"foo": 1}', encoding="utf-8")
    with pytest.raises(ValueError):
        m.load_rows(good)
    with pytest.raises(FileNotFoundError):
        m.load_rows(tmp_path / "nope.json")

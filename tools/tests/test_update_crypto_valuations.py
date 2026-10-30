#!/usr/bin/env python3
"""`tools/update_crypto_valuations.py`（実行器）の単体テスト.

計画の純関数（`mf_crypto_daily`）は `test_mf_crypto_daily.py` が受け持つ。本ファイルは
**実行器自身** のコードを対象にする（本体のコピーではない）:

  * `/bs/portfolio` HTML 解析（編集フォーム・新規登録フォーム除外・資産総額）
  * POST payload が `_method=put` + `user_asset_det[value]` だけ差し替え（数量は名称内で不変）
  * 送信は `POST /bs/portfolio/edit` のみ（GET 以外の宛先が他に 0 件）
  * 各件 POST 後の再GET突合・不一致で即中止・`--limit 1`/`--limit 0`
  * ±20% 境界（19.9% 更新 / 20.0% 更新 / 20.1% 停止＋通知）
  * 価格欠落は前回値維持・更新 0 件の日は通知しない
  * `--execute` と `--rows-json`（古い行データ）の併用拒否

ネットワークは一切使わない（`urlopen` / `build_opener` を偽 MF に差し替える）.
"""

from __future__ import annotations

import argparse
import html as html_mod
import io
import json
import pathlib
import shlex
import sys
import urllib.error
import urllib.parse

import pytest

TOOLS_DIR = pathlib.Path(__file__).resolve().parents[1]
FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"
sys.path.insert(0, str(TOOLS_DIR))

import mf_crypto_daily as daily  # noqa: E402
import update_crypto_valuations as u  # noqa: E402

MF_BASE = "https://mizuho.x.moneyforward.com/bs/portfolio"
EDIT_URL = MF_BASE + "/edit"

#: 通知関数の実体（autouse フィクスチャが差し替える前の本物・通知の単体テスト専用）
REAL_SEND_NOTIFICATION = u.send_notification

ROWS_FIXTURE = FIXTURES / "portfolio_rows_20261030_1139.json"
CG_FIXTURE = FIXTURES / "cg_prices_20261030_1139.json"
BN_FIXTURE = FIXTURES / "binance_jpy_prices_20261030_1139.json"


# ---------------------------------------------------------------------------
# 実測 fixture（ネットワーク不要・決定的）
# ---------------------------------------------------------------------------


def fixture_rows() -> list[dict]:
    return daily.load_rows(ROWS_FIXTURE)


def fixture_prices() -> dict[str, float]:
    return daily.cg_ids_to_symbols(daily.load_prices([CG_FIXTURE]))


def fixture_plan(rows: list[dict] | None = None,
                 prices: dict[str, float] | None = None) -> dict:
    rows = fixture_rows() if rows is None else rows
    prices = fixture_prices() if prices is None else prices
    binance = daily.load_binance_prices(BN_FIXTURE)
    return daily.build_plan(
        rows, prices, daily.cross_check(prices, binance),
        generated_at="2026-10-30T11:39:00+09:00",
        sanity=daily.global_sanity(prices, binance),
    )


def adopted_rows(plan: dict) -> list[dict]:
    return [r for r in plan["rows"] if r["adopted"]]


# ---------------------------------------------------------------------------
# 偽 MF（GET=HTML / POST=302 で値を書き換える・全リクエスト記録）
# ---------------------------------------------------------------------------


def form_html(row: dict, idx: int) -> str:
    esc = html_mod.escape
    fields = {
        "_method": "put",
        "authenticity_token": f"tok{idx}",
        "user_asset_det[id]": str(row["asset_id"]),
        "user_asset_det[name]": str(row["name"]),
        "user_asset_det[value]": str(row["value"]),
        "user_asset_det[asset_subclass_id]": "66",
        "user_asset_det[sub_account_id_hash]": "0",
        "user_asset_det[entried_at]": "2023-04-01",
    }
    inputs = "".join(
        f'<input type="hidden" name="{esc(k)}" value="{esc(v)}">'
        for k, v in fields.items()
    )
    return f'<form action="/bs/portfolio/edit" method="post" id="edit-{idx}">{inputs}</form>'


class _Resp:
    def __init__(self, body: bytes, status: int) -> None:
        self._body = body
        self.status = status

    def read(self, *_args) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> bool:
        return False


class _FakeOpener:
    """`MFClient.put_asset_value` が使う build_opener の代役（POST を記録し 302 を返す）."""

    def __init__(self, mf: "FakeMF") -> None:
        self.mf = mf

    def open(self, req, timeout=None):  # noqa: ARG002 - urlopen 互換
        url = req.full_url
        raw = (req.data or b"").decode("utf-8")
        pairs = urllib.parse.parse_qsl(raw, keep_blank_values=True)
        fields = dict(pairs)
        record = {
            "method": req.get_method(),
            "url": url,
            "pairs": pairs,
            "fields": fields,
            "asset_id": fields.get("user_asset_det[id]"),
            "name": fields.get("user_asset_det[name]"),
            "value": int(fields.get("user_asset_det[value]") or 0),
        }
        self.mf.posts.append(record)
        self.mf.requests.append({"method": record["method"], "url": url})
        self.mf.events.append(("POST", record["asset_id"]))
        if self.mf.post_status != 302:
            raise urllib.error.HTTPError(url, self.mf.post_status, "err", None,
                                         io.BytesIO(b""))
        for row in self.mf.rows:
            if row["asset_id"] == record["asset_id"]:
                drift = (self.mf.drift_amount
                         if self.mf.drift_asset == record["asset_id"] else 0)
                row["value"] = record["value"] + drift
        return _Resp(b"", 302)


class FakeMF:
    """GET は canned HTML、POST は値を書き換えて 302 を返す偽 MF."""

    def __init__(self, rows: list[dict], *, page_total_extra: int = 0,
                 post_status: int = 302) -> None:
        self.rows = [dict(r) for r in rows]
        self.page_total_extra = page_total_extra
        self.post_status = post_status
        self.posts: list[dict] = []
        self.gets: list[str] = []
        self.requests: list[dict] = []
        self.events: list[tuple[str, str | None]] = []
        self.drift_asset: str | None = None
        self.drift_amount = 0
        self.auth_path: pathlib.Path | None = None
        self.tmp: pathlib.Path | None = None
        self.http_log: list[dict] = []

    # --- HTML ---
    def html(self) -> str:
        forms = [form_html(r, i) for i, r in enumerate(self.rows)]
        # 実測どおり「id が空の新規登録フォーム」と「別 action のフォーム」を混ぜる
        new_form = ('<form action="/bs/portfolio/edit" method="post">'
                    '<input type="hidden" name="_method" value="put">'
                    '<input type="hidden" name="user_asset_det[id]" value=""></form>')
        other = ('<form action="/bs/portfolio/new" method="post">'
                 '<input type="hidden" name="user_asset_det[id]" value="x"></form>')
        total = sum(int(r["value"]) for r in self.rows) + self.page_total_extra
        return ("<html><body>" + "".join(forms) + new_form + other
                + f"<p>資産総額： {total:,} 円</p></body></html>")

    # --- transport ---
    def urlopen(self, req, timeout=None):  # noqa: ARG002
        assert req.get_method() == "GET", f"GET 以外が urlopen に来た: {req.get_method()}"
        self.gets.append(req.full_url)
        self.requests.append({"method": "GET", "url": req.full_url})
        self.events.append(("GET", None))
        return _Resp(self.html().encode("utf-8"), 200)

    def build_opener(self, *_handlers):
        return _FakeOpener(self)

    def row_map(self) -> dict[str, int]:
        return {r["asset_id"]: int(r["value"]) for r in self.rows}


def make_fake(monkeypatch, tmp_path, rows: list[dict], **kwargs) -> FakeMF:
    state = FakeMF(rows, **kwargs)
    monkeypatch.setattr(u.urllib.request, "urlopen", state.urlopen)
    monkeypatch.setattr(u.urllib.request, "build_opener", state.build_opener)
    auth = tmp_path / "auth-state.json"
    auth.write_text(json.dumps({"cookies": [
        {"name": "_mf_session", "value": "dummy", "domain": ".moneyforward.com"}
    ]}), encoding="utf-8")
    state.auth_path = auth
    state.tmp = tmp_path
    state.client = u.MFClient(auth, MF_BASE, log=state.http_log)
    return state


@pytest.fixture
def fake(monkeypatch, tmp_path) -> FakeMF:
    return make_fake(monkeypatch, tmp_path, fixture_rows())


@pytest.fixture(autouse=True)
def _isolate_telegram(monkeypatch) -> list[dict]:
    """全テストで Telegram 実送信を殺す（既定 --notify-cmd は本番リレーを叩くため）.

    送信内容を検証したいテストは `notifications` フィクスチャを使う（後勝ちで上書き）.
    """
    blocked: list[dict] = []

    def block(notify_cmd, message, enabled):  # noqa: ARG001
        blocked.append({"message": message, "enabled": enabled})
        return "blocked-in-test"

    monkeypatch.setattr(u, "send_notification", block)
    return blocked


@pytest.fixture
def notifications(monkeypatch) -> list[dict]:
    """`send_notification` を差し替えて送信内容を記録する（実送信しない）."""
    sent: list[dict] = []

    def record(notify_cmd, message, enabled):  # noqa: ARG001
        sent.append({"message": message, "enabled": enabled})
        return "sent" if enabled else "skipped"

    monkeypatch.setattr(u, "send_notification", record)
    return sent


def run_main(fake: FakeMF, extra=(), *, prices=None, binance=BN_FIXTURE) -> int:
    argv = ["--mf-url", MF_BASE, "--auth-state", str(fake.auth_path),
            "--prices-json", str(prices or CG_FIXTURE)]
    if binance is not None:
        argv += ["--binance-json", str(binance)]
    else:
        argv += ["--no-cross-check"]
    argv += ["--out", str(fake.tmp / "plan.json"), "--min-post-interval", "0"]
    return u.main(argv + list(extra))


def write_prices(tmp_path, mapping: dict[str, float]) -> pathlib.Path:
    path = tmp_path / "prices.json"
    path.write_text(json.dumps({"prices": mapping}), encoding="utf-8")
    return path


def read_plan(fake: FakeMF) -> dict:
    return json.loads((fake.tmp / "plan.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. /bs/portfolio HTML 解析
# ---------------------------------------------------------------------------


def test_parse_portfolio_reads_all_edit_forms_and_page_total():
    rows = fixture_rows()
    page = u.parse_portfolio(FakeMF(rows).html())
    assert [r["asset_id"] for r in page["rows"]] == [r["asset_id"] for r in rows]
    assert page["page_total"] == sum(r["value"] for r in rows)
    # +1 は id が空の新規登録フォーム（行としては採用しない）／別 action は数えない
    assert page["form_count"] == len(rows) + 1


def test_parse_portfolio_excludes_new_registration_form():
    page = u.parse_portfolio(FakeMF(fixture_rows()).html())
    assert all(r["asset_id"] for r in page["rows"])
    assert "" not in page["forms_by_id"]
    assert len(page["rows"]) == len(fixture_rows())


def test_parse_portfolio_keeps_token_out_of_rows_but_in_forms():
    rows = fixture_rows()
    page = u.parse_portfolio(FakeMF(rows).html())
    assert set(page["rows"][0]) == {"asset_id", "name", "value"}
    fields = page["forms_by_id"][rows[0]["asset_id"]]
    assert fields["_method"] == "put"
    assert fields["authenticity_token"].startswith("tok")


def test_parse_portfolio_raises_without_edit_forms():
    with pytest.raises(u.MFPageError):
        u.parse_portfolio('<html><body><form action="/bs/new">'
                          '<input name="user_asset_det[id]" value="1"></form></body></html>')


# ---------------------------------------------------------------------------
# 2. POST payload: `_method=put` + 金額だけ差し替え（数量は不変）
# ---------------------------------------------------------------------------


def test_put_asset_value_posts_to_portfolio_edit_with_method_put(fake):
    page = fake.client.get_portfolio()
    fields = page["forms_by_id"][fake.rows[0]["asset_id"]]
    assert fake.client.put_asset_value(fields, 12345) == 302

    assert len(fake.posts) == 1
    post = fake.posts[0]
    assert post["method"] == "POST"
    assert post["url"] == EDIT_URL
    assert post["fields"]["_method"] == "put"


def test_put_asset_value_changes_only_the_value_field(fake):
    page = fake.client.get_portfolio()
    asset_id = fake.rows[3]["asset_id"]
    before = dict(page["forms_by_id"][asset_id])
    fake.client.put_asset_value(before, 95152)
    posted = fake.posts[0]["fields"]

    diff = {k: (before.get(k), posted.get(k))
            for k in set(before) | set(posted)
            if before.get(k) != posted.get(k)}
    assert diff == {"user_asset_det[value]": (before["user_asset_det[value]"], "95152")}
    # 数量は名称文字列に埋め込まれている＝名称が変わらない限り数量は不変
    assert posted["user_asset_det[name]"] == before["user_asset_det[name]"]
    assert posted["user_asset_det[id]"] == before["user_asset_det[id]"]
    assert posted["_method"] == "put"


def test_put_asset_value_is_recorded_as_single_post(fake):
    page = fake.client.get_portfolio()
    fake.client.put_asset_value(page["forms_by_id"][fake.rows[0]["asset_id"]], 1)
    methods = [(e["method"], e["path"]) for e in fake.http_log]
    assert methods == [("GET", "/bs/portfolio"), ("POST", "/bs/portfolio/edit")]
    for entry in fake.http_log:
        assert "cookie" not in json.dumps(entry).lower()


def test_put_asset_value_returns_non_302_without_raising(fake):
    fake.post_status = 500
    page = fake.client.get_portfolio()
    assert fake.client.put_asset_value(page["forms_by_id"][fake.rows[0]["asset_id"]], 100) == 500
    assert fake.http_log[-1]["method"] == "POST"


# ---------------------------------------------------------------------------
# 3. ドライラン（送信 0）
# ---------------------------------------------------------------------------


def test_dry_run_makes_no_write_and_never_shells_out(monkeypatch, tmp_path):
    def boom(*_args, **_kwargs):
        raise AssertionError("ドライランで通知コマンド（subprocess.run）が実行された")

    monkeypatch.setattr(u.subprocess, "run", boom)
    fake = make_fake(monkeypatch, tmp_path, fixture_rows())

    argv = ["--rows-json", str(ROWS_FIXTURE), "--prices-json", str(CG_FIXTURE),
            "--binance-json", str(BN_FIXTURE),
            "--out", str(tmp_path / "plan.json"), "--quiet"]
    assert u.main(argv) == 0

    plan = read_plan(fake)
    assert plan["writes_performed"] == 0
    assert plan["mf_non_get_count"] == 0
    assert plan["mode"] == "dry_run"
    assert sum(1 for r in plan["rows"] if r["adopted"]) == 14


# ---------------------------------------------------------------------------
# 4. 実更新フロー（各件再GET・宛先は edit のみ）
# ---------------------------------------------------------------------------


def test_execute_updates_all_adopted_rows_and_posts_only_to_edit(fake):
    assert run_main(fake, ["--execute", "--quiet"]) == 0

    plan = read_plan(fake)
    n = len([r for r in plan["rows"] if r["adopted"]])
    assert n == 14
    assert len(fake.posts) == n
    assert {p["url"] for p in fake.posts} == {EDIT_URL}
    assert {p["method"] for p in fake.posts} == {"POST"}
    assert all(p["fields"]["_method"] == "put" for p in fake.posts)

    # トランスポート層で見ても GET 以外の宛先は /bs/portfolio/edit だけ（他に 0 件）
    non_get = [r for r in fake.requests if r["method"] != "GET"]
    assert [(r["method"], r["url"]) for r in non_get] == [("POST", EDIT_URL)] * n

    execution = plan["execution"]
    assert execution["aborted"] is None
    assert execution["verification"]["ok"] is True
    assert execution["verification"]["checks"]["write_count"]["mf_non_get"] == n


def test_execute_re_reads_portfolio_after_each_row(fake):
    assert run_main(fake, ["--execute", "--quiet"]) == 0
    kinds = [k for k, _ in fake.events]
    assert kinds[0] == "GET"                       # 行データ取得
    body = kinds[1:]
    n = len(fake.posts)
    assert body.count("POST") == n
    for i in range(0, 2 * n, 2):
        assert body[i] == "POST", f"POST→GET 交互でない: {body[:6]}"
        assert body[i + 1] == "GET", f"POST 直後の再GETが無い: {body[:6]}"
    assert body[-1] == "GET"                       # 全件後の再GET


def test_execute_leaves_quantity_embedded_in_name_unchanged(fake):
    before = {r["asset_id"]: r["name"] for r in fake.rows}
    before_qty = {}
    for r in fake.rows:
        parsed = daily.parse_name(r["name"])
        before_qty[r["asset_id"]] = parsed["quantity"] if parsed else None

    assert run_main(fake, ["--execute", "--quiet"]) == 0

    after = {r["asset_id"]: r["name"] for r in fake.rows}
    assert after == before
    for r in fake.rows:
        parsed = daily.parse_name(r["name"])
        assert (parsed["quantity"] if parsed else None) == before_qty[r["asset_id"]]
    assert all(p["fields"]["user_asset_det[name]"] == before[p["asset_id"]]
               for p in fake.posts)


def test_execute_sends_exactly_one_summary_notification(fake, notifications):
    assert run_main(fake, ["--execute", "--quiet"]) == 0
    assert len(notifications) == 1
    assert "評価額更新完了" in notifications[0]["message"]
    assert notifications[0]["enabled"] is True


def test_execute_stops_at_row_value_mismatch(fake, notifications):
    targets = adopted_rows(fixture_plan())
    fake.drift_asset = targets[1]["asset_id"]
    fake.drift_amount = 1                          # 2件目だけ 1 円ズレさせる

    assert run_main(fake, ["--execute", "--quiet"]) == 4

    assert len(fake.posts) == 2                    # 不一致の行まで POST し、以後は止まる
    execution = read_plan(fake)["execution"]
    assert execution["aborted"].startswith("row_value_mismatch")
    assert execution["verification"]["ok"] is False
    assert len(execution["per_row_checks"]) == 2
    assert execution["per_row_checks"][0]["ok"] is True
    assert execution["per_row_checks"][1]["ok"] is False
    assert notifications and "更新を中止" in notifications[0]["message"]


def test_execute_plan_stops_when_edit_form_missing(fake):
    page = fake.client.get_portfolio()
    forms = dict(page["forms_by_id"])
    first = adopted_rows(fixture_plan())[0]
    del forms[first["asset_id"]]

    args = argparse.Namespace(limit=None, min_post_interval=0.0)
    result = u.execute_plan(args, fixture_plan(), fake.client, forms,
                            page["rows"], page["page_total"], fake.http_log)
    assert result["aborted"].startswith("form_not_found")
    assert fake.posts == []


def test_execute_limit_one_posts_a_single_row_and_verifies_scope(fake):
    before = fake.row_map()
    targets = adopted_rows(fixture_plan())

    assert run_main(fake, ["--execute", "--limit", "1", "--quiet"]) == 0

    assert len(fake.posts) == 1
    assert fake.posts[0]["asset_id"] == targets[0]["asset_id"]
    assert fake.posts[0]["value"] == targets[0]["new_value"]

    execution = read_plan(fake)["execution"]
    assert execution["verification"]["ok"] is True
    checks = execution["verification"]["checks"]
    assert checks["post_statuses"]["checked"] == 1
    assert checks["post_statuses"]["expected_posts"] == 1
    assert (execution["page_total_after"] - execution["page_total_before"]
            == checks["total_delta"]["sum_row_delta"])

    after = fake.row_map()
    for row in targets[1:]:                        # 未実行の採用行は旧値のまま
        assert after[row["asset_id"]] == before[row["asset_id"]]


def test_execute_limit_zero_posts_nothing_and_notifies_nothing(fake, notifications):
    assert run_main(fake, ["--execute", "--limit", "0", "--quiet"]) == 0
    assert fake.posts == []
    assert notifications == []


def test_execute_keeps_previous_value_when_price_missing(fake, tmp_path):
    prices = fixture_prices()
    del prices["SOL"]
    price_path = write_prices(tmp_path, {daily.COINGECKO_IDS[s]: v
                                         for s, v in prices.items()})

    assert run_main(fake, ["--execute", "--quiet"], prices=price_path) == 0

    plan = read_plan(fake)
    sol = [r for r in plan["rows"] if r["name"].startswith("SOL(")][0]
    assert sol["skip_reason"] == "price_missing"
    assert sol["new_value"] is None
    assert not any(p["asset_id"] == sol["asset_id"] for p in fake.posts)
    assert fake.row_map()[sol["asset_id"]] == sol["old_value"]


# ---------------------------------------------------------------------------
# 5. ±20% 判定の境界（19.9% 更新 / 20.0% 更新 / 20.1% 停止＋通知）
# ---------------------------------------------------------------------------


def _one_row_fake(monkeypatch, tmp_path):
    return make_fake(monkeypatch, tmp_path,
                     [{"asset_id": "9001", "name": "BTC(Zn)1", "value": 100000}])


def test_guard_boundary_19_9pct_updates(monkeypatch, tmp_path, notifications):
    fake = _one_row_fake(monkeypatch, tmp_path)
    price_path = write_prices(tmp_path, {"bitcoin": 119900})   # +19.9%
    assert run_main(fake, ["--execute", "--quiet"], prices=price_path,
                    binance=None) == 0
    assert len(fake.posts) == 1
    assert fake.posts[0]["value"] == 119900
    assert "評価額更新完了" in notifications[0]["message"]


def test_guard_boundary_exactly_20pct_still_updates(monkeypatch, tmp_path, notifications):
    fake = _one_row_fake(monkeypatch, tmp_path)
    price_path = write_prices(tmp_path, {"bitcoin": 120000})   # ちょうど +20.0%
    assert run_main(fake, ["--execute", "--quiet"], prices=price_path,
                    binance=None) == 0
    assert len(fake.posts) == 1                                # 「±20%を超える」ではない
    assert fake.posts[0]["value"] == 120000
    assert all("ガード" not in n["message"] for n in notifications)


def test_guard_boundary_20_1pct_blocks_and_notifies(monkeypatch, tmp_path, notifications):
    fake = _one_row_fake(monkeypatch, tmp_path)
    price_path = write_prices(tmp_path, {"bitcoin": 120100})   # +20.1%
    assert run_main(fake, ["--execute", "--quiet"], prices=price_path,
                    binance=None) == 0
    assert fake.posts == []
    assert fake.row_map()["9001"] == 100000                    # 前回値のまま
    assert len(notifications) == 1
    message = notifications[0]["message"]
    assert "±20%ガード発動" in message
    assert "BTC(Zn)1" in message
    assert "100,000→120,100円" in message
    assert "+20.1%" in message
    assert notifications[0]["enabled"] is True


def test_guard_message_formats_amounts_and_pct():
    row = {"name": "SOL(Zn)0.014247754", "old_value": 224, "new_value": 534,
           "delta_pct": 138.3929}
    message = u.guard_message(row)
    assert "SOL(Zn)0.014247754" in message
    assert "224→534円" in message
    assert "(+138.4%)" in message


def test_guard_test_mode_fires_guard_and_holds_missing_price(monkeypatch, tmp_path):
    def boom(*_args, **_kwargs):
        raise AssertionError("--guard-test（--send-notify 無し）で通知が飛んだ")

    monkeypatch.setattr(u.subprocess, "run", boom)
    out = tmp_path / "guard.json"
    assert u.main(["--guard-test", "--poison-symbol", "SOL", "--poison-factor", "2.5",
                   "--out", str(out)]) == 0

    plan = json.loads(out.read_text(encoding="utf-8"))
    guard = [r for r in plan["rows"] if r["skip_reason"] == "change_gt_20pct"]
    assert guard and any(r["name"].startswith("SOL(") for r in guard)
    assert plan["notifications"]
    missing = [r["name"] for r in plan["rows"] if r["skip_reason"] == "price_missing"]
    assert missing                                  # 価格欠落 → 前回値維持
    assert all(r["adopted"] is False for r in plan["rows"] if r["skip_reason"] == "price_missing")


# ---------------------------------------------------------------------------
# 6. 通知（オフライン・シェルに括弧を壊されない）
# ---------------------------------------------------------------------------


def test_send_notification_disabled_does_not_shell_out(monkeypatch, capsys):
    def boom(*_args, **_kwargs):
        raise AssertionError("enabled=False で subprocess.run が呼ばれた")

    monkeypatch.setattr(u.subprocess, "run", boom)
    assert REAL_SEND_NOTIFICATION("ssh host script", "msg (+20.1%)", enabled=False) == "skipped"
    assert "[notify:skipped-dry]" in capsys.readouterr().out


def test_send_notification_passes_message_as_single_quoted_arg(monkeypatch):
    captured = {}

    class Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(argv, **_kwargs):
        captured["argv"] = argv
        return Proc()

    monkeypatch.setattr(u.subprocess, "run", fake_run)
    message = "[MF暗号資産] ±20%ガード発動・更新スキップ: SOL(Zn)0.014247754 224→534円 (+138.4%)"
    assert REAL_SEND_NOTIFICATION("ssh root@100.110.37.47 python3 /root/mf-notify-telegram.py",
                                  message, enabled=True) == "sent"
    argv = captured["argv"]
    assert argv[:4] == ["ssh", "root@100.110.37.47", "python3", "/root/mf-notify-telegram.py"]
    assert argv[-1] == shlex.quote(message)
    # リモートシェルが解釈しても 1 引数・括弧が壊れない
    assert shlex.split(argv[-1]) == [message]


def test_send_notification_failure_is_not_fatal(monkeypatch):
    class Proc:
        returncode = 1
        stdout = ""
        stderr = "boom\n"

    monkeypatch.setattr(u.subprocess, "run", lambda *_a, **_k: Proc())
    assert REAL_SEND_NOTIFICATION("ssh host script", "m", enabled=True) == "failed"


# ---------------------------------------------------------------------------
# 7. 更新 0 件の日 / 引数の拒否
# ---------------------------------------------------------------------------


def test_zero_update_day_sends_nothing(fake, notifications, capsys):
    assert run_main(fake, ["--execute", "--quiet"]) == 0
    assert notifications and fake.posts                   # 1回目は更新あり

    notifications.clear()
    fake.posts.clear()

    assert run_main(fake, ["--execute"]) == 0             # 2回目: 既に新値 → 採用0件
    out = capsys.readouterr().out
    assert fake.posts == []
    assert notifications == []
    assert "何も送らない" in out


def test_execute_rejects_stale_rows_json():
    assert u.main(["--execute", "--rows-json", str(ROWS_FIXTURE)]) == 2


def test_guard_test_rejects_execute():
    assert u.main(["--guard-test", "--execute"]) == 2

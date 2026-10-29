import type { Metadata } from "next";
import Link from "next/link";
import { PageLayout } from "../../components/layout/page-layout";
import {
  buildRefRows,
  calcMonthlyPnl,
  diffStr,
  formatJstStamp,
  loadHistory,
  loadSnapshot,
  referenceDate,
  signedYen,
  yen,
  type MonthlyPnl,
  type ZvaultHistoryEntry,
  type ZvaultSnapshot,
} from "./data";
import { HistoryChart, type ChartPoint } from "./history-chart.client";

export const metadata: Metadata = {
  title: "資産レポート(推移)",
};

// [fork] 旧 zvault 資産レポートサイト (https://zv-k7x2q9.saugdode.net) の移植ページ。
// 純資産推移グラフ・前回比・月次損益・内訳・比較履歴を /report と同じ供給経路
// (tools/export_zvault_snapshot.py → repo data/ の JSON → ビルド時読込) で描く。
// 表示自体はビルド時に確定する (静的書き出し・毎朝の同期で再生成)。

const GAIN = "text-emerald-600 dark:text-emerald-400";
const LOSS = "text-red-600 dark:text-red-400";

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section className="rounded-lg border bg-card p-4">
      <h2 className="mb-3 text-lg font-semibold">{title}</h2>
      {children}
    </section>
  );
}

function NumCell({ value, className }: { value: React.ReactNode; className?: string }) {
  return <td className={`text-right tabular-nums ${className ?? ""}`}>{value}</td>;
}

function BreakdownTable({ snapshot }: { snapshot: ZvaultSnapshot }) {
  const nb = snapshot.netBreakdown;
  const rows: { label: string; value: number; bold?: boolean }[] = [
    { label: "証券", value: nb.securities },
    { label: "暗号", value: nb.crypto },
    { label: "現金", value: nb.cash },
    { label: "ポイント", value: nb.points },
    { label: "負債", value: nb.liabilities },
  ];
  return (
    <div className="space-y-4">
      <table className="w-full max-w-md text-sm">
        <thead>
          <tr className="border-b text-left text-muted-foreground">
            <th className="py-1.5 font-medium">セクション</th>
            <th className="py-1.5 text-right font-medium">金額</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.label} className={`border-b border-border/50 ${r.value < 0 ? LOSS : ""}`}>
              <td className="py-1.5">{r.label}</td>
              <NumCell value={yen(r.value)} />
            </tr>
          ))}
          <tr className="font-bold">
            <td className="py-1.5">純資産</td>
            <NumCell value={yen(snapshot.netTotal)} />
          </tr>
        </tbody>
      </table>

      {snapshot.liabilityRows.length > 0 && (
        <div>
          <h3 className="mb-2 text-sm font-semibold text-muted-foreground">
            負債明細 (純資産計上: {signedYen(-nb.liabilities)})
          </h3>
          <table className="w-full max-w-md text-sm">
            <tbody>
              {snapshot.liabilityRows.map((r) => (
                <tr key={r.name} className="border-b border-border/50">
                  <td className="py-1.5">{r.name}</td>
                  <NumCell value={yen(r.jpyValue)} />
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function RefsTable({
  netTotal,
  rows,
}: {
  netTotal: number;
  rows: ReturnType<typeof buildRefRows>;
}) {
  if (!rows.length) {
    return (
      <p className="text-sm text-muted-foreground">
        比較履歴なし — 毎朝の同期が履歴を保存すると表示されます
      </p>
    );
  }
  return (
    <table className="w-full max-w-xl text-sm">
      <thead>
        <tr className="border-b text-left text-muted-foreground">
          <th className="py-1.5 font-medium">比較先</th>
          <th className="py-1.5 text-right font-medium">金額</th>
          <th className="py-1.5 text-right font-medium">差額(増減率)</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r) => (
          <tr key={r.label} className={`border-b border-border/50 ${r.diff >= 0 ? GAIN : LOSS}`}>
            <td className="py-1.5">{r.label}</td>
            <NumCell value={yen(r.value)} />
            <NumCell value={diffStr(r.value, netTotal)} />
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function MonthlyPnlTable({ monthly }: { monthly: MonthlyPnl }) {
  if (monthly.insufficient) {
    return (
      <p className="text-sm text-muted-foreground">
        データ不足 — 先月末(またはそれ以前)の履歴がまだありません。履歴は毎朝の同期で保存され、月初をまたぐと自動的に表示されます
      </p>
    );
  }
  const gain = monthly.diff >= 0;
  const subRows: { label: string; value: number }[] = [
    { label: "証券", value: monthly.securitiesDiff },
    { label: "暗号", value: monthly.cryptoDiff },
    { label: "現金", value: monthly.cashDiff },
    { label: "ポイント", value: monthly.pointsDiff },
  ];
  const pctText = `${monthly.pct >= 0 ? "+" : ""}${monthly.pct.toFixed(2)}%`;
  return (
    <table className="w-full max-w-md text-sm">
      <thead>
        <tr className="border-b text-left text-muted-foreground">
          <th className="py-1.5 font-medium">項目</th>
          <th className="py-1.5 text-right font-medium">金額</th>
        </tr>
      </thead>
      <tbody>
        <tr className={`border-b border-border/50 ${gain ? GAIN : LOSS}`}>
          <td className="py-1.5">純資産の増減額</td>
          <NumCell value={`${signedYen(monthly.diff)} (${pctText})`} />
        </tr>
        <tr className="border-b border-border/50 text-muted-foreground">
          <td className="py-1.5">　└ 先月末の純資産</td>
          <NumCell value={yen(monthly.baseNet)} />
        </tr>
        {subRows.map((r) => (
          <tr key={r.label} className={`border-b border-border/50 ${r.value >= 0 ? GAIN : LOSS}`}>
            <td className="py-1.5">{r.label}</td>
            <NumCell value={signedYen(r.value)} />
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function HistoryMiniTable({ history }: { history: ZvaultHistoryEntry[] }) {
  if (!history.length) {
    return (
      <p className="text-sm text-muted-foreground">履歴がまだありません — 毎朝の同期で1日1件ずつ貯まります</p>
    );
  }
  const series = history.slice(-14);
  const rows: { date: string; net: number; diff: number | null }[] = [];
  let prev: number | null = null;
  for (const e of series) {
    rows.push({ date: e.date, net: e.net, diff: prev === null ? null : e.net - prev });
    prev = e.net;
  }
  return (
    <table className="w-full max-w-md text-sm">
      <thead>
        <tr className="border-b text-left text-muted-foreground">
          <th className="py-1.5 font-medium">日付</th>
          <th className="py-1.5 text-right font-medium">純資産</th>
          <th className="py-1.5 text-right font-medium">前回差</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r) => (
          <tr key={r.date} className="border-b border-border/50">
            <td className="py-1.5">{r.date}</td>
            <NumCell value={yen(r.net)} />
            <NumCell
              value={r.diff === null ? "" : signedYen(r.diff)}
              className={r.diff === null ? "" : r.diff >= 0 ? GAIN : LOSS}
            />
          </tr>
        ))}
      </tbody>
    </table>
  );
}

export async function ZvaultContent() {
  const snapshot = await loadSnapshot();
  const history = await loadHistory();

  if (!snapshot) {
    return (
      <PageLayout title="資産レポート(推移)">
        <p className="text-sm text-muted-foreground">
          スナップショットが生成されていません。次を実行してからビルドしてください (FORK.md 参照):
          <br />
          <code className="rounded bg-muted px-1.5 py-0.5">
            python3 -B tools/export_zvault_snapshot.py &quot;$DB_PATH&quot; --out
            data/zvault-portfolio-snapshot.json
          </code>
          <br />
          履歴は VPS の /var/lib/zvault/portfolio_history/ を data/zvault-history/ へ同期してから
          ビルドします (mf-daily-sync.sh が毎朝実行)。
        </p>
      </PageLayout>
    );
  }

  const refDate = referenceDate(snapshot, history);
  const monthly = calcMonthlyPnl(snapshot, refDate, history);
  const refs = buildRefRows(snapshot.netTotal, refDate, history);
  const chartSeries: ChartPoint[] = history.map((h) => [h.date, h.net]);

  return (
    <PageLayout title="資産レポート(推移)">
      <p className="text-sm text-muted-foreground">
        基準時刻: {formatJstStamp(snapshot.generatedAt)} ｜ 純資産ルール:{" "}
        {snapshot.ruleVersion ?? "不明"}
        {" ／ 出典: tools/export_zvault_snapshot.py ／ 履歴 "}
        {history.length}
        日分
      </p>
      <p className="text-4xl font-bold tabular-nums">{yen(snapshot.netTotal)}</p>

      <Section title="内訳">
        <BreakdownTable snapshot={snapshot} />
      </Section>

      <Section title="前回比">
        <RefsTable netTotal={snapshot.netTotal} rows={refs} />
      </Section>

      <Section
        title={
          monthly.insufficient ? "月間損益サマリ" : `月間損益サマリ (基準: 先月末 ${monthly.baseDate})`
        }
      >
        <MonthlyPnlTable monthly={monthly} />
      </Section>

      <Section title={`純資産推移グラフ (履歴 ${history.length} 日分)`}>
        <HistoryChart series={chartSeries} />
      </Section>

      <Section title={`純資産履歴 (最新${Math.min(14, history.length)}件 / 保存${history.length}日分)`}>
        <HistoryMiniTable history={history} />
      </Section>

      <Section title="📋 貼り付け用の平文レポート">
        <p className="text-sm text-muted-foreground">
          ChatGPT 貼り付け用の平文レポートは{" "}
          <Link href="/report" className="font-medium text-primary underline underline-offset-4">
            資産レポート (/report)
          </Link>{" "}
          ページでコピーできます (体裁は /report を正とする)。
        </p>
      </Section>
    </PageLayout>
  );
}

export default function ZvaultPage() {
  return <ZvaultContent />;
}

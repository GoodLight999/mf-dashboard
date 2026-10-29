import { readFile, readdir } from "node:fs/promises";
import path from "node:path";

// [fork] 旧 zvault 資産レポートサイトの移植ページ用データ読込。
// 正本データは tools/export_zvault_snapshot.py が生成するリポジトリルート data/ の JSON
// (mf-daily-sync.sh が毎朝 next build より前に再生成し、VPS /var/lib/zvault へも同一物を
// 原子差し替えする = zvault 実サイトと同じ数字になる)。履歴は同スクリプトが毎日1日1件
// 追記する /var/lib/zvault/portfolio_history/YYYY-MM-DD.json を同期時に data/zvault-history/
// へミラーした物を読む。ファイルが無い環境 (上流のCI・開発環境) でもビルドが壊れないよう
// null / 空配列へフォールバックする。
const REPO_DATA_DIR = path.join(process.cwd(), "..", "..", "data");
const SNAPSHOT_PATH = path.join(REPO_DATA_DIR, "zvault-portfolio-snapshot.json");
const HISTORY_DIR = path.join(REPO_DATA_DIR, "zvault-history");

export interface ZvaultSnapshot {
  /** ISO 8601 (例: 2026-10-30T00:45:15+09:00)。無ければ null */
  generatedAt: string | null;
  ruleVersion: string | null;
  netTotal: number;
  netBreakdown: {
    securities: number;
    crypto: number;
    cash: number;
    points: number;
    /** 純資産計上の負値 (例: -163655) */
    liabilities: number;
    other: number;
  };
  /** 負債明細 (snapshot の liabilities.rows) */
  liabilityRows: { name: string; jpyValue: number; includedInNet: boolean }[];
}

export interface ZvaultHistoryEntry {
  /** YYYY-MM-DD (portfolio_history のファイル名) */
  date: string;
  net: number;
  securities: number;
  crypto: number;
  cash: number;
  points: number;
}

function toNum(value: unknown): number {
  const n = typeof value === "number" ? value : Number(value);
  return Number.isFinite(n) ? n : 0;
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

export async function loadSnapshot(): Promise<ZvaultSnapshot | null> {
  let raw: Record<string, unknown>;
  try {
    raw = asRecord(JSON.parse(await readFile(SNAPSHOT_PATH, "utf8")));
  } catch {
    return null;
  }
  if (!raw.net_total) return null;
  const nb = asRecord(raw.net_breakdown);
  const liab = asRecord(raw.liabilities);
  const rows = Array.isArray(liab.rows) ? liab.rows : [];
  return {
    generatedAt: typeof raw.generated_at === "string" ? raw.generated_at : null,
    ruleVersion: typeof raw.rule_version === "string" ? raw.rule_version : null,
    netTotal: toNum(raw.net_total),
    netBreakdown: {
      securities: toNum(nb.securities),
      crypto: toNum(nb.crypto),
      cash: toNum(nb.cash),
      points: toNum(nb.points),
      liabilities: toNum(nb.liabilities),
      other: toNum(nb.other),
    },
    liabilityRows: rows
      .map((r) => {
        const row = asRecord(r);
        return {
          name: typeof row.name === "string" ? row.name : "",
          jpyValue: toNum(row.jpy_value),
          includedInNet: row.included_in_net === true,
        };
      })
      .filter((r) => r.name !== ""),
  };
}

export async function loadHistory(): Promise<ZvaultHistoryEntry[]> {
  let files: string[] = [];
  try {
    files = await readdir(HISTORY_DIR);
  } catch {
    return [];
  }
  const out: ZvaultHistoryEntry[] = [];
  for (const file of files) {
    if (!file.endsWith(".json")) continue;
    try {
      const raw = asRecord(JSON.parse(await readFile(path.join(HISTORY_DIR, file), "utf8")));
      const net = toNum(raw.net_total);
      if (!net) continue;
      const nb = asRecord(raw.net_breakdown);
      out.push({
        date: file.replace(/\.json$/, ""),
        net,
        securities: toNum(nb.securities),
        crypto: toNum(nb.crypto),
        cash: toNum(nb.cash),
        points: toNum(nb.points),
      });
    } catch {
      continue;
    }
  }
  out.sort((a, b) => a.date.localeCompare(b.date));
  return out;
}

// ---------------------------------------------------------------------------
// 日付ユーティリティ (YYYY-MM-DD 文字列で完結させタイムゾーン落とし穴を避ける)
// ---------------------------------------------------------------------------

function addDaysIso(iso: string, days: number): string {
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(Date.UTC(y, (m ?? 1) - 1, d ?? 1) + days * 86_400_000).toISOString().slice(0, 10);
}

/** 先月末の YYYY-MM-DD (例: 10月なら 2026-09-30)。zvault app.py _month_end_key と同一規則 */
function endOfPreviousMonthIso(iso: string): string {
  const [y, m] = iso.split("-").map(Number);
  return new Date(Date.UTC(y, (m ?? 1) - 1, 0)).toISOString().slice(0, 10);
}

/** snapshot の generated_at から比較基準日 (YYYY-MM-DD)。解析不能なら履歴の最終日 */
export function referenceDate(
  snapshot: ZvaultSnapshot,
  history: ZvaultHistoryEntry[],
): string {
  const fromSnapshot = snapshot.generatedAt?.slice(0, 10);
  if (fromSnapshot && /^\d{4}-\d{2}-\d{2}$/.test(fromSnapshot)) return fromSnapshot;
  return history.length ? history[history.length - 1].date : addDaysIso("2000-01-01", 0);
}

// ---------------------------------------------------------------------------
// 集計 (zvault app.py の _analyze / _monthly_pnl と同じ規則の移植)
// ---------------------------------------------------------------------------

export interface RefRow {
  label: string;
  value: number;
  /** 現在値 - 比較先値 */
  diff: number;
  /** 増減率 (%)。分母は比較先値 (zvault _diff_str と同一) */
  pct: number;
}

/** 前回比の行: 前回履歴 / 7日比 / 30日比 / 365日比 / 先月末比 */
export function buildRefRows(
  netTotal: number,
  refDate: string,
  history: ZvaultHistoryEntry[],
): RefRow[] {
  const refs: { label: string; value: number }[] = [];
  const prevs = history.filter((h) => h.date < refDate);
  if (prevs.length) {
    refs.push({ label: `前回履歴(${prevs[prevs.length - 1].date})`, value: prevs[prevs.length - 1].net });
  }
  for (const days of [7, 30, 365]) {
    const target = addDaysIso(refDate, -days);
    const cands = history.filter((h) => h.date <= target);
    if (cands.length) {
      refs.push({ label: `${days}日比(${cands[cands.length - 1].date})`, value: cands[cands.length - 1].net });
    }
  }
  const monthEnd = endOfPreviousMonthIso(refDate);
  const meCands = history.filter((h) => h.date <= monthEnd);
  if (meCands.length) {
    refs.push({ label: `先月末比(${meCands[meCands.length - 1].date})`, value: meCands[meCands.length - 1].net });
  }
  return refs.map((r) => {
    const diff = netTotal - r.value;
    const pct = r.value ? (diff / r.value) * 100 : 0;
    return { label: r.label, value: r.value, diff, pct };
  });
}

export interface MonthlyPnl {
  insufficient: boolean;
  baseDate: string;
  baseNet: number;
  diff: number;
  pct: number;
  securitiesDiff: number;
  cryptoDiff: number;
  cashDiff: number;
  pointsDiff: number;
}

/** 月間損益: 先月末 (または先月末以前で最新の履歴) 比。zvault _monthly_pnl と同一規則 */
export function calcMonthlyPnl(
  snapshot: ZvaultSnapshot,
  refDate: string,
  history: ZvaultHistoryEntry[],
): MonthlyPnl {
  const insufficient: MonthlyPnl = {
    insufficient: true,
    baseDate: "",
    baseNet: 0,
    diff: 0,
    pct: 0,
    securitiesDiff: 0,
    cryptoDiff: 0,
    cashDiff: 0,
    pointsDiff: 0,
  };
  const monthEnd = endOfPreviousMonthIso(refDate);
  let base: ZvaultHistoryEntry | null = null;
  for (let i = history.length - 1; i >= 0; i--) {
    if (history[i].date <= monthEnd) {
      base = history[i];
      break;
    }
  }
  if (!base || !base.net) return insufficient;
  const diff = snapshot.netTotal - base.net;
  const nb = snapshot.netBreakdown;
  return {
    insufficient: false,
    baseDate: base.date,
    baseNet: base.net,
    diff,
    pct: (diff / base.net) * 100,
    securitiesDiff: nb.securities - base.securities,
    cryptoDiff: nb.crypto - base.crypto,
    cashDiff: nb.cash - base.cash,
    pointsDiff: nb.points - base.points,
  };
}

// ---------------------------------------------------------------------------
// 書式 (zvault app.py の _yen / _diff_str と同じ体裁)
// ---------------------------------------------------------------------------

export function yen(v: number): string {
  return `¥${Math.round(v).toLocaleString("ja-JP")}`;
}

/** 差額(増減率) の文字列。base は比較先の値。例: +¥300,441 (+4.62%) */
export function diffStr(base: number, cur: number): string {
  const diff = cur - base;
  const pct = base ? (diff / base) * 100 : 0;
  const sign = diff >= 0 ? "+" : "-";
  return `${sign}${yen(Math.abs(diff))} (${pct >= 0 ? "+" : ""}${pct.toFixed(2)}%)`;
}

/** signed 金額。例: +¥455,637 / -¥259,875 */
export function signedYen(v: number): string {
  return `${v >= 0 ? "+" : "-"}${yen(Math.abs(v))}`;
}

/** generated_at (ISO) を 2026-10-30 00:45 JST 形式へ。解析不能なら原文 */
export function formatJstStamp(iso: string | null): string {
  if (!iso) return "不明";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const f = new Intl.DateTimeFormat("ja-JP", {
    timeZone: "Asia/Tokyo",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
  return `${f.format(d)} JST`;
}

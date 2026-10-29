import { readFile, stat } from "node:fs/promises";
import path from "node:path";
import type { Metadata } from "next";
import { PageLayout } from "../../components/layout/page-layout";
import { ReportCopyButton } from "./copy-button.client";

export const metadata: Metadata = {
  title: "資産レポート",
};

// tools/asset_summary_text.py の生成物 (ビルドパイプラインで data/ へ出力する。FORK.md 参照)。
// ファイルが無い環境 (上流のCI・開発環境) でもビルドが壊れないよう、案内文へフォールバックする。
const REPORT_PATH = path.join(process.cwd(), "data", "asset-report.txt");

async function loadReport(): Promise<{ text: string; generatedAt: Date | null }> {
  try {
    const [text, file] = await Promise.all([readFile(REPORT_PATH, "utf8"), stat(REPORT_PATH)]);
    return { text, generatedAt: file.mtime };
  } catch {
    return { text: "", generatedAt: null };
  }
}

function asOfDate(text: string): string | null {
  // 1行目: 【資産報告】基準日: YYYY-MM-DD 時点 (...)
  return /基準日: (\S+) 時点/.exec(text)?.[1] ?? null;
}

function formatJst(date: Date): string {
  const text = new Intl.DateTimeFormat("ja-JP", {
    timeZone: "Asia/Tokyo",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(date);
  return `${text} JST`;
}

export async function ReportContent() {
  const { text, generatedAt } = await loadReport();
  const asOf = asOfDate(text);

  return (
    <PageLayout
      title="資産レポート"
      options={<ReportCopyButton text={text} />}
    >
      <p className="text-sm text-muted-foreground">
        {asOf ? `基準日: ${asOf} 時点` : "基準日: 不明"}
        {generatedAt && ` ／ 生成: ${formatJst(generatedAt)}`}
        {" ／ 出典: tools/asset_summary_text.py"}
      </p>
      {text ? (
        <pre className="overflow-x-auto rounded-lg border bg-card p-4 text-xs leading-relaxed whitespace-pre text-foreground">
          {text}
        </pre>
      ) : (
        <p className="text-sm text-muted-foreground">
          レポートが生成されていません。次を実行してからビルドしてください (FORK.md 参照):
          <br />
          <code className="rounded bg-muted px-1.5 py-0.5">
            python3 tools/asset_summary_text.py &quot;$DB_PATH&quot; &gt; apps/web/data/asset-report.txt
          </code>
        </p>
      )}
    </PageLayout>
  );
}

export default function ReportPage() {
  return <ReportContent />;
}

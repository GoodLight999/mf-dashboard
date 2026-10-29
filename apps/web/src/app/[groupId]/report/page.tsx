import type { Metadata } from "next";
import { ReportContent } from "../../report/page";

export const metadata: Metadata = {
  title: "資産レポート",
};

export default function GroupReportPage() {
  // レポートはグループ0 (全アカウント) の1枚を表示する ([groupId] 付きURLでも同一内容)。
  return <ReportContent />;
}

import type { Metadata } from "next";
import { ZvaultContent } from "../../zvault/page";

export const metadata: Metadata = {
  title: "資産レポート(推移)",
};

export default function GroupZvaultPage() {
  // レポートはグループ0 (全アカウント) の1枚を表示する ([groupId] 付きURLでも同一内容)。
  // /report の [groupId] wrapper (apps/web/src/app/[groupId]/report/page.tsx) と同じパターン。
  return <ZvaultContent />;
}

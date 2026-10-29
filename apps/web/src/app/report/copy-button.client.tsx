"use client";

import { Check, Copy } from "lucide-react";
import { useState } from "react";
import { Button } from "../../components/ui/button";

export function ReportCopyButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false);

  async function onCopy() {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      // クリップボードが使えない環境では何もしない
    }
  }

  return (
    <Button variant="outline" size="sm" onClick={onCopy} disabled={!text}>
      {copied ? <Check className="h-4 w-4" /> : <Copy className="h-4 w-4" />}
      {copied ? "コピーしました" : "コピー"}
    </Button>
  );
}

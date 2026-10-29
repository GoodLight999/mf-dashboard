"use client";

// [fork] 純資産推移グラフ (旧 zvault app.py _history_chart_html の移植)。
// 外部ライブラリ追加は上流追従を難しくするため不可 → SVG を自前で描く。
// 30日/90日/全期間切替・マウス移動/タップ/←→キーで各日にスナップし、
// 縦横の十字線 + 選択点 + 日付 + 純資産額を表示する。欠測日は系列に存在しないため
// 架空の日次金額を作らない (x は実在日の等間隔配置)。
// SSR 固有の落とし穴: 期間の切り詰めは new Date() でなく系列の最終日を基準に計算する
// (ビルド時HTMLとブラウザの再計算が同じ結果になり hydration が壊れない)。

import { useEffect, useMemo, useRef, useState } from "react";

export type ChartPoint = [string, number];

const W = 720;
const H = 180;
const PL = 62;
const PR = 14;
const PT = 12;
const PB = 22;

/** 軸ラベル用 (zvault _sparkline_svg _lbl と同一規則): 1234567 → 123万 */
function yenAxisLabel(v: number): string {
  return Math.abs(v) >= 10000
    ? `${Math.round(v / 10000).toLocaleString("ja-JP")}万`
    : Math.round(v).toLocaleString("ja-JP");
}

function yenFull(v: number): string {
  return `${Math.round(v).toLocaleString("ja-JP")}円`;
}

function addDaysIso(iso: string, days: number): string {
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(Date.UTC(y, (m ?? 1) - 1, d ?? 1) + days * 86_400_000).toISOString().slice(0, 10);
}

const PERIODS: { label: string; days: number }[] = [
  { label: "30日", days: 30 },
  { label: "90日", days: 90 },
  { label: "全期間", days: 0 },
];

export function HistoryChart({ series }: { series: ChartPoint[] }) {
  const [days, setDays] = useState(30);
  const [selIdx, setSelIdx] = useState<number | null>(null);
  const [tipPos, setTipPos] = useState<{ left: number; top: number } | null>(null);
  const svgRef = useRef<SVGSVGElement | null>(null);
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const tipRef = useRef<HTMLDivElement | null>(null);

  const pts = useMemo<ChartPoint[]>(() => {
    if (days > 0 && series.length) {
      const cutoff = addDaysIso(series[series.length - 1][0], -days);
      return series.filter((p) => p[0] >= cutoff);
    }
    return series;
  }, [series, days]);
  const label = days > 0 ? `直近${days}日` : "全期間";

  const geo = useMemo(() => {
    if (pts.length < 2) return null;
    const vals = pts.map((p) => p[1]);
    let vmin = Math.min(...vals);
    let vmax = Math.max(...vals);
    if (vmax - vmin < 1) vmax = vmin + 1;
    const span = vmax - vmin;
    vmin -= span * 0.08;
    vmax += span * 0.08;
    const w = W - PL - PR;
    const h = H - PT - PB;
    const xy = pts.map(
      (p, i) =>
        [
          PL + (w * i) / (pts.length - 1),
          PT + h - (h * (p[1] - vmin)) / (vmax - vmin),
        ] as const,
    );
    const line = xy
      .map((c, i) => `${i ? "L" : "M"}${c[0].toFixed(1)},${c[1].toFixed(1)}`)
      .join(" ");
    const area =
      `M${xy[0][0].toFixed(1)},${PT + h} ` +
      xy.map((c) => `L${c[0].toFixed(1)},${c[1].toFixed(1)}`).join(" ") +
      ` L${xy[xy.length - 1][0].toFixed(1)},${PT + h} Z`;
    const up = pts[pts.length - 1][1] >= pts[0][1];
    const color = up ? "#7fd17f" : "#ff7b7b";
    const mid = (pts.length - 1) >> 1;
    const grid = [0, 1, 2, 3, 4].map((k) => ({
      y: PT + (h * k) / 4,
      v: vmax - ((vmax - vmin) * k) / 4,
    }));
    return { w, h, xy, line, area, up, color, mid, grid };
  }, [pts]);

  // 初期表示・期間切替後は最新日を選択 (zvault draw() 末尾の sel(pts.length-1) と同一)
  useEffect(() => {
    if (pts.length >= 2) setSelIdx(pts.length - 1);
    else setSelIdx(null);
  }, [pts]);

  // 選択変更後にツールチップ位置を実測サイズで計算 (zvault sel() 内の位置決めと同一)
  useEffect(() => {
    if (selIdx === null || !geo || !svgRef.current || !wrapRef.current || !tipRef.current) {
      setTipPos(null);
      return;
    }
    const [x, y] = geo.xy[Math.min(selIdx, geo.xy.length - 1)];
    const r = svgRef.current.getBoundingClientRect();
    const tip = tipRef.current;
    const wrap = wrapRef.current;
    if (!r.width || !tip.offsetWidth) return;
    const px = (x * r.width) / W;
    const py = (y * r.height) / H;
    let left = Math.max(2, Math.min(px - tip.offsetWidth / 2, wrap.clientWidth - tip.offsetWidth - 2));
    let top = py - tip.offsetHeight - 12;
    if (top < 0) top = py + 14;
    setTipPos({ left, top });
  }, [selIdx, geo]);

  function evToIndex(clientX: number): number {
    const svg = svgRef.current;
    if (!svg || pts.length < 2 || !geo) return 0;
    const r = svg.getBoundingClientRect();
    if (!r.width) return 0;
    const xv = ((clientX - r.left) * W) / r.width;
    return Math.round((xv - PL) / ((W - PL - PR) / (pts.length - 1)));
  }

  function clamp(i: number): number {
    return Math.max(0, Math.min(pts.length - 1, i));
  }

  const selected = selIdx !== null && selIdx >= 0 && selIdx < pts.length ? pts[selIdx] : null;

  if (pts.length < 2 || !geo) {
    const msg =
      `データ不足 — 履歴は毎朝の同期で1日1件ずつ貯まります (現在 ${series.length} 日分)。` +
      "グラフは数日後に自動的に表示されます";
    return (
      <div className="space-y-1">
        <svg className="w-full" viewBox={`0 0 ${W} ${H}`} role="img" aria-label={msg}>
          <text x={W / 2} y={H / 2} textAnchor="middle" className="fill-muted-foreground text-[13px]">
            {msg}
          </text>
        </svg>
      </div>
    );
  }

  // 以降で geo は非null (上の早期リターンで保証)。クロージャ内でも絞り込みを壊さないよう
  // 非nullローカルへ束縛して使う (grid map のコールバック引数 g と衝突しない名前にする)。
  const ge = geo;
  const last = ge.xy[ge.xy.length - 1];

  return (
    <div className="space-y-1">
      <div className="flex items-center gap-1">
        {PERIODS.map((p) => (
          <button
            key={p.days}
            type="button"
            onClick={() => {
              setDays(p.days);
              setSelIdx(null);
              setTipPos(null);
            }}
            className={
              days === p.days
                ? "rounded-md bg-primary px-3 py-1 text-xs font-medium text-primary-foreground"
                : "rounded-md bg-muted px-3 py-1 text-xs font-medium text-muted-foreground transition-colors hover:text-foreground"
            }
          >
            {p.label}
          </button>
        ))}
        <span className="ml-2 text-xs text-muted-foreground">
          表示: {label}（{pts.length}日分 / 全体{series.length}日分）
        </span>
      </div>
      <div ref={wrapRef} className="relative max-w-[720px]">
        <svg
          ref={svgRef}
          tabIndex={0}
          className="w-full rounded-md outline-none focus-visible:ring-1 focus-visible:ring-ring"
          style={{ touchAction: "none" }}
          viewBox={`0 0 ${W} ${H}`}
          role="img"
          aria-label={`純資産推移 ${label}。左右キーで日を選択すると金額を表示します`}
          onMouseMove={(e) => setSelIdx(clamp(evToIndex(e.clientX)))}
          onTouchStart={(e) => {
            const t = e.touches[0];
            if (t) setSelIdx(clamp(evToIndex(t.clientX)));
          }}
          onTouchMove={(e) => {
            const t = e.touches[0];
            if (t) setSelIdx(clamp(evToIndex(t.clientX)));
          }}
          onKeyDown={(e) => {
            let to: number | null = null;
            if (e.key === "ArrowLeft") to = clamp((selIdx ?? pts.length) - 1);
            else if (e.key === "ArrowRight") to = clamp((selIdx ?? -1) + 1);
            else if (e.key === "Home") to = 0;
            else if (e.key === "End") to = pts.length - 1;
            if (to !== null) {
              e.preventDefault();
              setSelIdx(to);
            }
          }}
        >
          {ge.grid.map((g, i) => (
            <g key={`grid-${i}`}>
              <line x1={PL} x2={W - PR} y1={g.y.toFixed(1)} y2={g.y.toFixed(1)} className="stroke-border" strokeWidth={1} />
              <text x={4} y={(g.y + 4).toFixed(1)} className="fill-muted-foreground text-[11px]">
                {yenAxisLabel(g.v)}
              </text>
            </g>
          ))}
          <path d={ge.area} fill={ge.color} opacity={0.13} />
          <path d={ge.line} fill="none" stroke={ge.color} strokeWidth={2} />
          <circle cx={last[0].toFixed(1)} cy={last[1].toFixed(1)} r={3.5} fill={ge.color} />
          <text x={PL} y={H - 6} className="fill-muted-foreground text-[11px]">
            {pts[0][0]}
          </text>
          <text x={(PL + ge.w / 2).toFixed(1)} y={H - 6} textAnchor="middle" className="fill-muted-foreground text-[11px]">
            {pts[ge.mid][0]}
          </text>
          <text x={W - PR} y={H - 6} textAnchor="end" className="fill-muted-foreground text-[11px]">
            {pts[pts.length - 1][0]}
          </text>
          {selected && selIdx !== null && (
            <g>
              <line
                x1={ge.xy[selIdx][0].toFixed(1)}
                x2={ge.xy[selIdx][0].toFixed(1)}
                y1={PT}
                y2={(PT + ge.h).toFixed(1)}
                className="stroke-muted-foreground"
                strokeDasharray="3 3"
              />
              <line
                x1={PL}
                x2={W - PR}
                y1={ge.xy[selIdx][1].toFixed(1)}
                y2={ge.xy[selIdx][1].toFixed(1)}
                className="stroke-muted-foreground"
                strokeDasharray="3 3"
              />
              <circle
                cx={ge.xy[selIdx][0].toFixed(1)}
                cy={ge.xy[selIdx][1].toFixed(1)}
                r={4.5}
                className="fill-background stroke-foreground"
                strokeWidth={1.5}
              />
            </g>
          )}
        </svg>
        {selected && (
          <div
            ref={tipRef}
            className="pointer-events-none absolute z-10 whitespace-nowrap rounded-md border bg-popover px-2 py-1 text-xs leading-snug text-popover-foreground shadow-md"
            style={{
              left: tipPos ? `${tipPos.left}px` : "-9999px",
              top: tipPos ? `${tipPos.top}px` : "-9999px",
              visibility: tipPos ? "visible" : "hidden",
            }}
          >
            <div className="text-[11px] text-muted-foreground">{selected[0]}</div>
            <div>純資産 {yenFull(selected[1])}</div>
          </div>
        )}
      </div>
      <p className="text-xs text-muted-foreground">
        縦軸: 純資産(円)・横軸: 日付。グラフ上でマウス移動・タップ/タッチ移動、またはグラフにフォーカスして←→キーで各日の金額を表示します
      </p>
      <div className="sr-only" aria-live="polite">
        {selected ? `${selected[0]} 純資産 ${yenFull(selected[1])}` : ""}
      </div>
    </div>
  );
}

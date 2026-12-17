"use client";

import clsx from "clsx";
import type { ReactNode } from "react";

export function Card({ className, children }: { className?: string; children: ReactNode }) {
  return (
    <div className={clsx("rounded-2xl bg-white border border-line shadow-[0_1px_2px_rgba(16,24,40,.05)]", className)}>
      {children}
    </div>
  );
}

const TONES = {
  brand: "bg-brand-soft text-brand border-brand/20",
  sky: "bg-sky-soft text-sky border-sky/20",
  good: "bg-good-soft text-good border-good/20",
  warn: "bg-warn-soft text-warn border-warn/25",
  slate: "bg-slate-50 text-slate-600 border-slate-200",
} as const;

export type Tone = keyof typeof TONES;

export function Badge({ tone = "slate", children, className }: { tone?: Tone; children: ReactNode; className?: string }) {
  return (
    <span className={clsx("inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[12px] font-medium leading-5", TONES[tone], className)}>
      {children}
    </span>
  );
}

export function Chip({ active, onClick, children, className }: { active?: boolean; onClick?: () => void; children: ReactNode; className?: string }) {
  return (
    <button type="button" onClick={onClick}
      className={clsx("rounded-full border px-3 py-1 text-xs transition-colors",
        active ? "border-sky bg-sky-soft text-sky font-semibold" : "border-line bg-white text-slate-600 hover:border-slate-300",
        className)}>
      {children}
    </button>
  );
}

export function Progress({ value, tone = "sky" }: { value: number; tone?: "sky" | "brand" | "good" | "warn" }) {
  const pct = Math.max(0, Math.min(1, value)) * 100;
  const color = { sky: "bg-sky", brand: "bg-brand", good: "bg-good", warn: "bg-warn" }[tone];
  return (
    <div className="h-1.5 w-full rounded-full bg-slate-100 overflow-hidden">
      <div className={clsx("h-full rounded-full transition-[width] duration-500", color)} style={{ width: `${pct}%` }} />
    </div>
  );
}

export function Spinner({ label }: { label?: string }) {
  return (
    <span className="inline-flex items-center gap-2 text-sm text-slate-600">
      <span className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-slate-300 border-t-slate-600" />
      {label}
    </span>
  );
}

export function SectionTitle({ title, hint, right }: { title: ReactNode; hint?: ReactNode; right?: ReactNode }) {
  return (
    <div className="mb-3 flex items-end justify-between gap-4">
      <div>
        <h2 className="text-[17px] text-ink">{title}</h2>
        {hint && <p className="mt-0.5 text-xs text-mute">{hint}</p>}
      </div>
      {right}
    </div>
  );
}

export function Empty({ title, hint }: { title: string; hint?: string }) {
  return (
    <div className="rounded-2xl border border-dashed border-line bg-white/60 px-6 py-10 text-center">
      <p className="text-sm font-medium text-slate-700">{title}</p>
      {hint && <p className="mt-1 text-xs text-mute">{hint}</p>}
    </div>
  );
}

export function Stat({ label, value, hint, tone }: { label: string; value: ReactNode; hint?: ReactNode; tone?: "good" | "warn" | "brand" }) {
  return (
    <div className="rounded-xl border border-line bg-white px-3.5 py-3">
      <div className="text-[12px] text-mute">{label}</div>
      <div className={clsx("mt-1 text-xl font-semibold tabular-nums",
        tone === "good" ? "text-good" : tone === "warn" ? "text-warn" : tone === "brand" ? "text-brand" : "text-ink")}>{value}</div>
      {hint && <div className="mt-0.5 text-[12px] text-mute">{hint}</div>}
    </div>
  );
}

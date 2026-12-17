"use client";

import { createContext, useContext } from "react";
import type { TripState } from "@/lib/types";

export type Tone = "good" | "warn" | "sky";

export interface AppCtxValue {
  state: TripState;
  busy: string | null;
  today: string;
  setToday: (d: string) => void;
  goto: (step: 0 | 1 | 2) => void;
  /** 调接口：自动设置 busy 文案、成功时整体替换状态、失败时弹提示。 */
  act: <T extends { state?: TripState }>(label: string, fn: () => Promise<T>) => Promise<T | null>;
  reload: () => Promise<void>;
  notify: (text: string, tone?: Tone) => void;
}

export const AppCtx = createContext<AppCtxValue | null>(null);

export function useApp(): AppCtxValue {
  const c = useContext(AppCtx);
  if (!c) throw new Error("useApp() 只能在 App 内部使用");
  return c;
}

export const CAT_ORDER = ["attraction", "restaurant", "hotel", "transport", "other"] as const;
export const CAT_CN: Record<string, string> = {
  attraction: "景点", restaurant: "餐厅", hotel: "住宿", transport: "交通", other: "其他",
};
export const CAT_ICON: Record<string, string> = {
  attraction: "🏛️", restaurant: "🍜", hotel: "🏨", transport: "🚄", other: "📍",
};
export const MATCH_CN: Record<string, string> = {
  matched: "已匹配", ambiguous: "多个分店", unmatched: "没找到位置", user_selected: "已选分店", not_tried: "未匹配",
};

export function errText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

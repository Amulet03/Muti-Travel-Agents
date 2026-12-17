"use client";

import dynamic from "next/dynamic";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle, BedDouble, Check, ChevronRight, CircleDollarSign, Clock, Loader2, MapPin,
  Route, Send, Shirt, Sparkles, X,
} from "lucide-react";
import { api } from "@/lib/api";
import type { ItItem, Itinerary } from "@/lib/types";
import { Badge, Card, Empty, Progress, Spinner } from "./ui";
import { errText, useApp } from "./ctx";

const MapView = dynamic(() => import("./MapView"), {
  ssr: false,
  loading: () => <div className="grid h-full place-items-center text-xs text-mute">地图加载中…</div>,
});

const KIND_ICON: Record<string, string> = {
  arrive: "🚉", visit: "🏛️", meal: "🍜", hotel: "🏨", depart: "🚄", rest: "😴", move: "🚶",
};
const KIND_CN: Record<string, string> = {
  arrive: "到达", visit: "景点", meal: "吃饭", hotel: "住宿", depart: "返程", rest: "休息", move: "移动",
};
const MODE_CN: Record<string, string> = { walk: "步行", transit: "公交/地铁", taxi: "打车", none: "—" };
const PRICE_CN: Record<string, string> = {
  confirmed: "实价", unverified: "参考价", demo: "演示价", unknown: "待询价", partial: "部分日期有价",
  historical_hint: "笔记里提到的价格", estimated: "估算", seasonal: "季节价", invalid: "已失效",
};

function money(n: number) {
  return `¥${Math.round(n).toLocaleString("zh-CN")}`;
}

function ItemRow({ it, active, onClick, innerRef }: {
  it: ItItem; active: boolean; onClick: () => void; innerRef?: (el: HTMLDivElement | null) => void;
}) {
  const t = it.transit_from_prev;
  const costPending = it.cost > 0 && it.cost_status !== "confirmed";
  return (
    <div ref={innerRef} onClick={onClick}
      className={`cursor-pointer border-l-2 py-3 pl-3 pr-2 transition-colors ${
        active ? "border-sky bg-sky-soft/60" : "border-transparent hover:bg-slate-50"}`}>
      {t && t.minutes > 0 && (
        <div className="mb-1.5 flex items-center gap-1.5 pl-1 text-[12.5px] text-mute">
          <Route className="h-3.5 w-3.5" />
          {MODE_CN[t.mode] ?? t.mode} {t.minutes} 分钟
          {t.basis === "estimated" && <span className="text-slate-400">（直线估算）</span>}
        </div>
      )}
      <div className="flex items-start gap-3">
        <div className="w-[56px] shrink-0 text-right font-mono text-[13px] leading-6 text-slate-500">
          {it.start}<br />{it.end}
        </div>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <span className="text-[16px]">{KIND_ICON[it.kind] ?? "📍"}</span>
            <span className="truncate text-[15px] font-medium text-ink">{it.name}</span>
            {it.booking?.required && (
              <Badge tone={it.booking.status === "booked" ? "good" : "warn"}>
                {it.booking.status === "booked" ? "已预约" : "需预约"}
              </Badge>
            )}
            {it.lat == null && (
              <span className="rounded-full bg-slate-100 px-2 py-0.5 text-[11.5px] text-slate-500">
                就地安排 · 地图不标点
              </span>
            )}
            {it.completed && <Check className="h-4 w-4 text-good" />}
            {it.locked && <span className="text-[12px] text-mute">🔒</span>}
          </div>
          {it.cost > 0 && (
            <div className={`mt-1 text-[13px] tabular-nums ${costPending ? "text-warn" : "text-slate-600"}`}>
              {money(it.cost)}
              <span className="ml-1 text-[11.5px] text-mute">{costPending ? PRICE_CN[it.cost_status] ?? "" : ""}</span>
            </div>
          )}
          {active && (
            <div className="mt-1 space-y-0.5 text-[12.5px] leading-5 text-slate-500">
              {it.open_time && it.close_time && (
                <div><Clock className="mr-1 inline h-3.5 w-3.5" />营业 {it.open_time}–{it.close_time}</div>
              )}
              {it.booking?.note && <div>预约：{it.booking.note}</div>}
              {it.notes?.slice(0, 2).map((n, i) => <div key={i}>· {n}</div>)}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

type Cand = {
  place_id: string;
  name: string;
  rating?: number | null;
  nightly_price?: number | null;
  price_status: string;
};

function HotelCard({ itin }: { itin: Itinerary }) {
  const { state, act, notify, busy, today } = useApp();
  const h = itin.hotel;
  const [date, setDate] = useState(itin.start_date);
  const [price, setPrice] = useState("");
  const [openQuote, setOpenQuote] = useState(false);
  const [cands, setCands] = useState<Cand[]>([]);
  const [alts, setAlts] = useState(false);
  const [checking, setChecking] = useState(false);
  const asked = useRef("");
  const [auto, setAuto] = useState<{
    ok: boolean; price?: number | null; source?: string; error?: string; note?: string;
    imported?: { name: string; price?: number | null }[];
    hotels?: { name: string; price?: number | null; distance?: string; url?: string }[];
    needs_replan?: boolean;
  } | null>(null);

  useEffect(() => { setDate(itin.start_date); }, [itin.start_date]);

  // 候选酒店（含已登记的报价），展开“换一家”时用
  useEffect(() => {
    let alive = true;
    api.hotels(state.trip.trip_id)
      .then((r) => { if (alive) setCands(r.hotels as Cand[]); })
      .catch(() => { /* 拿不到候选不影响主卡片 */ });
    return () => { alive = false; };
  }, [state.trip.trip_id, state.version]);

  // 没有价格时自动查一次（每个行程版本只查一次），不需要用户点“查询”
  useEffect(() => {
    if (!h || h.price_status === "confirmed" || h.nightly_price != null) return;   // 已有报价就不再重复查
    const key = `${state.trip.trip_id}:${itin.version}:${h.place_id}`;
    if (asked.current === key) return;
    asked.current = key;
    setChecking(true);
    api.hotelAuto(state.trip.trip_id)
      .then((r) => setAuto(r))
      .catch((e) => setAuto({ ok: false, error: errText(e) }))
      .finally(() => setChecking(false));
  }, [h, itin.version, state.trip.trip_id]);

  if (!h) return null;

  const nights = Math.max(1, itin.days.length - 1);
  const autoPrice = auto?.ok && auto.price ? Number(auto.price) : null;
  const shown = h.nightly_price ?? autoPrice;
  const waiting = h.nightly_price == null && autoPrice != null;
  const others = cands
    .filter((c) => c.place_id !== h.place_id)
    .sort((a, b) => (a.nightly_price ?? 1e9) - (b.nightly_price ?? 1e9) || (b.rating ?? 0) - (a.rating ?? 0))
    .slice(0, 5);

  async function saveQuote() {
    const v = Number(price);
    if (!v || v <= 0) return notify("填一个有效房价", "warn");
    const r = await act("正在登记房价并重新排程…", () => api.quote(state.trip.trip_id, h!.place_id, date, v));
    if (r) { setPrice(""); setOpenQuote(false); notify("房价已登记，已按新价格重新排程", "good"); }
  }

  async function applyPrice() {
    const r = await act("正在按报价更新住宿与总价…", () => api.feedback(state.trip.trip_id, "", today));
    if (r) notify("已按报价重算，生成的新草案在下方，确认后生效", "good");
  }

  async function switchTo(id: string, name: string) {
    const r = await act(`正在换成「${name}」并重排…`, () => api.chooseHotel(state.trip.trip_id, id, today));
    if (r) {
      if (r.state?.draft) notify(`已生成以「${name}」为住宿的新草案，确认后生效`, "good");
      else notify(r.outcome?.message || "没能换成这家酒店", "warn");
    }
  }

  return (
    <Card className="p-4">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <BedDouble className="h-4 w-4 text-slate-500" />
            <h3 className="text-[16px] font-semibold text-ink">住宿</h3>
            <Badge tone="brand">推荐</Badge>
            <Badge tone={h.price_status === "confirmed" || h.price_status === "demo" ? "good" : "slate"}>
              {PRICE_CN[h.price_status] ?? h.price_status}
            </Badge>
          </div>
          <div className="mt-1 text-[15px] font-semibold text-slate-900">{h.name}</div>
          <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-[13px]">
            {h.rating != null && <span className="text-slate-600">评分 {h.rating}</span>}
            {shown != null ? (
              <>
                <span className="font-semibold tabular-nums text-ink">{money(shown)}/晚</span>
                <span className="text-mute">{nights} 晚约 {money(shown * nights)}</span>
              </>
            ) : (
              <span className="text-warn">房价还没拿到</span>
            )}
            <span className="text-mute">{h.laundry_note || (h.laundry ? h.laundry : "洗烘条件未知")}</span>
          </div>
          {h.reason && <p className="mt-1.5 text-[12.5px] leading-5 text-slate-500">为什么是它：{h.reason}</p>}
        </div>
        <div className="shrink-0 text-right">
          {waiting && (
            <button type="button" onClick={applyPrice} disabled={!!busy}
              className="rounded-lg bg-ink px-3 py-1.5 text-[12px] font-semibold text-white disabled:opacity-50">
              按此价更新总价
            </button>
          )}
        </div>
      </div>

      <div className="mt-2 rounded-xl bg-slate-50 px-3 py-2 text-[12.5px]">
        {checking && <span className="inline-flex items-center gap-1.5 text-slate-600">
          <Loader2 className="h-3 w-3 animate-spin" />正在向携程查这家酒店的最低价…
        </span>}
        {!checking && auto?.ok && auto.price == null && (
          <span className="text-slate-600">
            当前这家没有查到价格<span className="text-mute"> · 下面按价格排了几家有报价的候选，可以换一家</span>
            {auto.note ? <span className="text-mute"> · {auto.note}</span> : null}
          </span>
        )}
        {!checking && auto?.ok && auto.price != null && (
          <span className="text-slate-600">
            携程最低价 <span className="font-semibold text-ink">{money(Number(auto.price))}/晚</span>
            <span className="text-mute"> · {auto.source || "携程问道"} · 最低价/起步价，下单前需在携程确认房型</span>
            {waiting && <span className="text-warn"> · 点右上角按钮把报价写进行程</span>}
          </span>
        )}
        {!checking && auto && !auto.ok && shown == null && (
          <span className="text-slate-600">
            没查到价格：<span className="text-warn">{auto.error}</span>
            <span className="text-mute"> · 可以手动登记你看到的房价，或下面换一家有报价的。</span>
          </span>
        )}
        {!checking && auto?.note && <span className="ml-1 text-slate-600">{auto.note}</span>}
      </div>

      {others.length > 0 && (
        <div className="mt-2">
          <button type="button" onClick={() => setAlts((v) => !v)} className="text-[12.5px] font-medium text-sky hover:underline">
            {alts ? "收起其它候选" : `看看其它候选（${others.length} 家）`}
          </button>
          {alts && (
            <div className="mt-1.5 space-y-1">
              {others.map((c) => (
                <div key={c.place_id} className="flex items-center gap-2 rounded-lg border border-line px-2.5 py-1.5">
                  <span className="min-w-0 flex-1 truncate text-[13px] text-slate-700">{c.name}</span>
                  {c.rating != null && <span className="shrink-0 text-[12px] text-mute">评分 {c.rating}</span>}
                  <span className={`shrink-0 text-[12.5px] tabular-nums ${c.nightly_price != null ? "text-ink" : "text-mute"}`}>
                    {c.nightly_price != null ? `${money(c.nightly_price)}/晚` : "待询价"}
                  </span>
                  <button type="button" onClick={() => switchTo(c.place_id, c.name)} disabled={!!busy}
                    className="shrink-0 rounded-md border border-line px-2 py-0.5 text-[12px] text-slate-600 hover:border-sky hover:text-sky disabled:opacity-50">
                    换成这家
                  </button>
                </div>
              ))}
              <p className="text-[11.5px] text-mute">换酒店会重新排一次行程，先出草案，确认后才生效。</p>
            </div>
          )}
        </div>
      )}

      <div className="mt-2">
        <button type="button" onClick={() => setOpenQuote((v) => !v)} className="text-[12.5px] text-slate-500 hover:text-sky">
          {openQuote ? "收起" : "我手上有更准的报价（可选）"}
        </button>
        {openQuote && (
          <div className="mt-2 flex flex-wrap items-end gap-2 rounded-xl bg-slate-50 p-2.5">
            <label className="text-[12px] text-slate-600">日期
              <input type="date" value={date} onChange={(e) => setDate(e.target.value)}
                className="mt-0.5 block rounded-lg border border-line px-2 py-1 text-xs outline-none" />
            </label>
            <label className="text-[12px] text-slate-600">房价（元/晚）
              <input value={price} onChange={(e) => setPrice(e.target.value)} inputMode="numeric" placeholder="如 320"
                className="mt-0.5 block w-24 rounded-lg border border-line px-2 py-1 text-xs outline-none" />
            </label>
            <button type="button" onClick={saveQuote} disabled={!!busy}
              className="rounded-lg bg-ink px-3 py-1.5 text-xs font-medium text-white disabled:opacity-50">保存</button>
            <span className="text-[12px] text-mute">只登记你确认过的真实报价。</span>
          </div>
        )}
      </div>
    </Card>
  );
}

function CostCard({ itin }: { itin: Itinerary }) {
  const c = itin.cost;
  // 住宿还没确认价格时，这里给一个“约多少”的提示，避免和下面的住宿卡片对不上
  const nights = Math.max(1, itin.days.length - 1);
  const hotelEst = !c.hotel && itin.hotel?.nightly_price
    ? Math.round(itin.hotel.nightly_price * nights) : null;
  // 城际交通未知时后端记 0，别显示成“免费”
  const intercityUnknown = c.intercity === 0 && (c.notes || []).some((n) => n.includes("城际交通") && n.includes("未知"));
  const rows: [string, number, number | null][] = [
    ["城际交通", c.intercity, null], ["住宿", c.hotel, hotelEst], ["门票", c.tickets, null],
    ["餐饮", c.meals, null], ["市内交通", c.local_transport, null],
  ];
  return (
    <Card className="p-4">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-2">
          <CircleDollarSign className="h-4 w-4 text-slate-500" />
          <h3 className="text-[16px] font-semibold text-ink">花费</h3>
        </div>
        <div className="text-right">
          <div className="text-[19px] font-semibold tabular-nums text-ink">{money(c.total)}</div>
          {hotelEst != null && (
            <div className="text-[11.5px] text-mute">含住宿约 {money(c.total + hotelEst)}</div>
          )}
        </div>
      </div>
      <div className="mt-2 space-y-1">
        {rows.map(([k, v, est]) => (
          <div key={k} className="flex items-center justify-between text-[13px]">
            <span className="text-mute">{k}</span>
            <span className="tabular-nums text-slate-700">
              {k === "城际交通" && intercityUnknown ? <span className="text-mute">未知</span> : money(v)}
              {est != null && (
                <span className="ml-1.5 text-[12px] text-warn">约 {money(est)} 未含</span>
              )}
            </span>
          </div>
        ))}
      </div>
      <div className="mt-2 flex items-center justify-between border-t border-line pt-2 text-[12px] text-mute">
        <span>{c.people} 人合计</span>
        <span>{c.notes?.[0] ?? ""}</span>
      </div>
    </Card>
  );
}

function DraftPanel() {
  const { state, act, notify } = useApp();
  const d = state.draft;
  if (!d) return null;
  const ch = d.changes;
  const hard = (d.itinerary?.violations ?? []).filter((v) => v.severity === "hard");

  async function adopt() {
    if (hard.length > 0) {
      const lines = hard.slice(0, 4).map((v) => `· ${v.message}`).join("\n");
      const more = hard.length > 4 ? `\n… 另有 ${hard.length - 4} 项` : "";
      if (!window.confirm(`这份草案还有 ${hard.length} 项没满足的要求：\n${lines}${more}\n\n仍要采用吗？采用后这些地点这次不会出现在行程里，系统会记住你的取舍，之后不再反复报同一冲突。`)) return;
    }
    const r = await act("正在采用这份草案…", () => api.confirm(state.trip.trip_id, hard.length > 0));
    if (!r) return;
    const saved = r.outcome?.status === "saved";
    notify(r.outcome?.message || (saved ? "已采用，写成新版本" : "采用没有完成，请看一下原因"), saved ? "good" : "warn");
  }

  async function drop() {
    const r = await act("正在放弃这次修改…", () => api.reject(state.trip.trip_id));
    if (r) notify(r.outcome?.message || "已放弃这次草案，正式行程保持不变", "good");
  }

  return (
    <Card className="border-brand/30 bg-brand-soft/40 p-4">
      <div className="flex items-center gap-2">
        <Sparkles className="h-4 w-4 text-brand" />
        <h3 className="text-[16px] font-semibold text-ink">{d.base_version === 0 ? "行程草案" : "修改草案"}</h3>
        <Badge tone="brand">还没生效</Badge>
      </div>
      <p className="mt-1 text-[13px] text-slate-600">原因：{d.reason || "按你的要求调整"}</p>
      {state.agent?.mode && (
        <p className="mt-1 text-[12px] text-mute">
          评审：{state.agent.mode === "real" ? "真实双智能体" : state.agent.mode === "test-double" ? "双智能体（测试替身）"
            : "规则模式"}
          {state.agent.verdict ? `｜${state.agent.verdict}` : ""}
        </p>
      )}
      {d.req_changes && d.req_changes.length > 0 && (
        <div className="mt-2 rounded-xl border border-brand/20 bg-white/70 p-2.5">
          <p className="text-[12px] font-medium text-slate-600">要求变更（采用后生效）</p>
          <div className="mt-1 space-y-1">
            {d.req_changes.map((x, i) => (
              <div key={i} className="flex items-start gap-1.5 text-[13px]">
                <span className="mt-0.5 shrink-0 rounded-md bg-brand-soft px-1.5 py-0.5 text-[11px] font-medium text-brand">
                  {x.verb}
                </span>
                <span className="text-slate-700">
                  <span className="text-mute">[{x.scope_label}｜{x.kind_label}｜{x.strength}]</span> {x.content}
                </span>
              </div>
            ))}
          </div>
        </div>
      )}
      {ch && ch.changes.length > 0 && (
        <div className="mt-2 space-y-1">
          {ch.changes.slice(0, 8).map((x, i) => (
            <div key={i} className="flex items-start gap-1.5 text-[13px]">
              <ChevronRight className="mt-0.5 h-3 w-3 shrink-0 text-brand" />
              <span className="text-slate-700">
                {x.name}：<span className="text-mute">{x.before}</span> → <span className="text-ink">{x.after}</span>
                {x.reason ? <span className="text-mute">（{x.reason}）</span> : null}
              </span>
            </div>
          ))}
        </div>
      )}
      {ch && (
        <div className="mt-2 flex gap-3 text-[12px] text-mute">
          <span>改了 {ch.changes.length} 项</span>
          <span>保留 {ch.kept_count} 项</span>
          <span>{money(ch.cost_before)} → {money(ch.cost_after)}</span>
        </div>
      )}
      {hard.length > 0 && (
        <div className="mt-2 rounded-xl border border-warn/30 bg-amber-50/70 p-2.5">
          <p className="text-[12.5px] font-medium text-warn">
            还有 {hard.length} 项要求没满足（多半是名额不够：比如必去餐厅比正餐时段多）
          </p>
          <div className="mt-1 space-y-1">
            {hard.slice(0, 4).map((v, i) => (
              <p key={i} className="text-[12.5px] leading-5 text-slate-700">· {v.message}</p>
            ))}
            {hard.length > 4 && <p className="text-[12px] text-mute">… 另有 {hard.length - 4} 项</p>}
          </div>
          <p className="mt-1.5 text-[12px] text-mute">
            「仍要采用」会把这次取舍记下来：这些地点这次不排入，之后的重排不再反复报同一冲突。也可以返回「确认地点」把其中几个改成可选，或增加一天再排。
          </p>
        </div>
      )}
      <div className="mt-3 flex gap-2">
        <button type="button" onClick={adopt}
          className={`inline-flex items-center gap-1.5 rounded-xl px-3.5 py-2 text-sm font-semibold text-white ${hard.length > 0 ? "bg-warn" : "bg-good"}`}>
          <Check className="h-4 w-4" />{hard.length > 0 ? `仍要采用（${hard.length} 项冲突）` : "采用"}
        </button>
        <button type="button" onClick={drop}
          className="inline-flex items-center gap-1.5 rounded-xl border border-line bg-white px-3.5 py-2 text-sm text-slate-600">
          <X className="h-4 w-4" />放弃
        </button>
      </div>
      <p className="mt-2 text-[12px] text-mute">当前生效版本 v{state.version}；采用后才写成新版本，原版本仍可回溯。</p>
    </Card>
  );
}

export default function StepItinerary() {
  const { state, act, busy, goto, notify, today } = useApp();
  const itin = state.draft?.itinerary ?? state.itinerary;
  const [dayIdx, setDayIdx] = useState(0);
  const [activeId, setActiveId] = useState<string | null>(null);
  const [msg, setMsg] = useState("");
  const [packed, setPacked] = useState<Record<string, boolean>>({});
  const lastCity = useRef<string>("");
  const listRef = useRef<HTMLDivElement>(null);
  const itemRefs = useRef<Record<string, HTMLDivElement | null>>({});

  useEffect(() => { listRef.current?.scrollTo({ top: 0, behavior: "smooth" }); }, [dayIdx]);
  useEffect(() => {
    if (!activeId) return;
    itemRefs.current[activeId]?.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }, [activeId]);

  // 采用新版本后停在你正在看的那一天，别把视图弹回第一天；只有换了城市才回到第一天。
  useEffect(() => {
    const n = Math.max(1, itin?.days.length ?? 1);
    setDayIdx((i) => (itin?.city !== lastCity.current ? 0 : Math.min(i, n - 1)));
    lastCity.current = itin?.city ?? "";
    setActiveId((id) => (id && itin?.days.some((d) => d.items.some((x) => x.item_id === id)) ? id : null));
  }, [itin?.version, itin?.city, itin?.days]);

  const day = useMemo(() => itin?.days[dayIdx] ?? null, [itin, dayIdx]);

  if (!itin) {
    return (
      <div className="space-y-3">
        {state.pending?.kind === "select_city" && (
          <Card className="flex items-center justify-between p-4">
            <span className="text-sm text-slate-700">还在等你在第二步选城市。</span>
            <button type="button" onClick={() => goto(1)} className="rounded-xl bg-ink px-3.5 py-2 text-sm font-semibold text-white">去选城市</button>
          </Card>
        )}
        <Empty title="还没有行程" hint="先导入笔记、标必去地点，再在第二步选一个城市生成草案。" />
      </div>
    );
  }

  // 只数这次要去的城市：别的城市的收藏不会排进这份行程，拿来提醒只会让人困惑
  const unsetHere = state.places
    ? state.places.filter((p) => p.priority === "unset" && p.category !== "hotel" &&
        (!state.trip.city || (p.city || "").replace(/市$/, "") === state.trip.city.replace(/市$/, ""))).length
    : state.counts.unset;

  async function fillUnset() {
    const n = unsetHere;
    const r = await act(`正在把 ${n} 个地点按「可选」排上并重排（保留当前住宿）…`, () =>
      api.fillUnset(state.trip.trip_id, today));
    if (r) notify(r.outcome?.message || `已把 ${r.filled ?? n} 个地点按可选排上，草案已生成`, "good");
  }

  async function sendFeedback() {
    if (!msg.trim()) return;
    const r = await act("正在按这句话调整行程（不动已确认的部分）…", () => api.feedback(state.trip.trip_id, msg, today));
    if (r) { setMsg(""); notify(r.outcome?.message || "改好了，先给你看草案", "good"); }
  }

  const pendingConfirm = state.pending?.kind === "confirm_plan" && !state.draft;

  async function confirmFirst() {
    const r = await act("正在确认行程…", () => api.confirm(state.trip.trip_id));
    if (!r) return;
    const saved = r.outcome?.status === "saved";
    notify(r.outcome?.message || (saved ? "已确认，写成正式行程" : "确认没有完成，请看一下原因"), saved ? "good" : "warn");
  }

  async function rejectFirst() {
    const r = await act("正在重新生成…", () => api.reject(state.trip.trip_id));
    if (r) notify(r.outcome?.message || "已放弃这份草案", "good");
  }

  return (
    <div className="space-y-4">
      {pendingConfirm && (
        <Card className="flex items-center justify-between gap-3 border-sky/30 bg-sky-soft p-3.5">
          <span className="text-[14px] text-slate-700">这是第一次生成的草案，确认后才会写成 v1。</span>
          <div className="flex gap-2">
            <button type="button" onClick={confirmFirst}
              className="rounded-lg bg-good px-3 py-1.5 text-sm font-semibold text-white">确认这份</button>
            <button type="button" onClick={rejectFirst}
              className="rounded-lg border border-line bg-white px-3 py-1.5 text-sm text-slate-600">换一个</button>
          </div>
        </Card>
      )}

      {unsetHere > 0 && (
        <Card className="flex flex-wrap items-center justify-between gap-3 border-warn/30 bg-amber-50/60 p-3.5">
          <span className="text-[13.5px] text-slate-700">
            还有 <b className="text-ink">{unsetHere}</b> 个地点没标意愿（必去 / 可选），他们现在不会排进行程。
            按「可选」排上后，系统会在不超预算、不走回头路的前提下尽量加进去。
          </span>
          <div className="flex shrink-0 gap-2">
            <button type="button" onClick={fillUnset}
              className="rounded-lg bg-ink px-3 py-1.5 text-[13px] font-semibold text-white">
              按可选排上
            </button>
            <button type="button" onClick={() => goto(0)}
              className="rounded-lg border border-line bg-white px-3 py-1.5 text-[13px] text-slate-600">
              去逐个标
            </button>
          </div>
        </Card>
      )}

      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-[19px] text-ink">{itin.city} · {itin.days.length} 天行程</h2>
          <p className="mt-0.5 text-xs text-mute">
            v{itin.version} · {itin.start_date} → {itin.end_date} · 硬冲突 {itin.violations.filter((v) => v.severity === "hard").length} 条
            {" · "}移动 {Math.round(itin.days.reduce((s, d) => s + d.travel_min, 0))} 分钟
          </p>
        </div>
        <div className="flex gap-1.5">
          {itin.days.map((d, i) => (
            <button key={d.date} type="button" onClick={() => { setDayIdx(i); setActiveId(null); }}
              className={`rounded-xl border px-3 py-1.5 text-xs ${i === dayIdx ? "border-ink bg-ink text-white" : "border-line bg-white text-slate-600"}`}>
              第{i + 1}天<span className="ml-1 opacity-70">{d.date.slice(5)}</span>
            </button>
          ))}
        </div>
      </div>

      <div className="grid gap-4 lg:grid-cols-[minmax(0,1.1fr)_minmax(0,1fr)]">
        <div className="space-y-4">
          <Card className="h-[420px] overflow-hidden p-0">
            <MapView day={day} hotel={itin.hotel} activeId={activeId} onPick={setActiveId} />
          </Card>
          <CostCard itin={itin} />
          <HotelCard itin={itin} />
        </div>

        <div className="space-y-4">
          <Card className="p-3.5">
            <div className="mb-2 flex items-center gap-2">
              <Send className="h-3.5 w-3.5 text-slate-500" />
              <span className="text-[14px] font-semibold text-slate-700">一句话改行程</span>
            </div>
            <div className="flex gap-2">
              <input value={msg} onChange={(e) => setMsg(e.target.value)}
                onKeyDown={(e) => { if (e.key === "Enter") sendFeedback(); }}
                placeholder="比如：第二天别太赶 / 把博物馆换掉 / 加一个夜市"
                className="flex-1 rounded-xl border border-line px-3 py-2 text-sm outline-none focus:border-sky" />
              <button type="button" onClick={sendFeedback} disabled={!!busy || !msg.trim()}
                className="rounded-xl bg-brand px-3.5 py-2 text-sm font-semibold text-white disabled:opacity-40">
                {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : "改"}
              </button>
            </div>
            <p className="mt-1.5 text-[12px] text-mute">只改动相关的那几项，其余安排和已确认的要求保持不变；改完先给你看草案。</p>
          </Card>

          <Card className="overflow-hidden">
            <div className="flex items-center justify-between border-b border-line bg-slate-50/60 px-4 py-2.5">
              <span className="text-[14px] font-semibold text-slate-700">
                第 {dayIdx + 1} 天 · {day?.date}
                {day?.weather && typeof day.weather.summary === "string" ? ` · ${day.weather.summary}` : ""}
              </span>
              {day && <span className="text-[12px] text-mute">移动占比 {Math.round(day.travel_share * 100)}%</span>}
            </div>
            {day && day.travel_share > 0 && <Progress value={day.travel_share} tone={day.travel_share > 0.35 ? "warn" : "sky"} />}
            <div ref={listRef} className="max-h-[420px] overflow-y-auto py-1">
              <div key={day?.date ?? "none"} className="rise">
                {day?.items.map((it) => (
                  <ItemRow key={it.item_id} it={it} active={it.item_id === activeId}
                    onClick={() => setActiveId((v) => (v === it.item_id ? null : it.item_id))}
                    innerRef={(el) => { itemRefs.current[it.item_id] = el; }} />
                ))}
                {!day?.items.length && <p className="px-4 py-6 text-center text-xs text-mute">这一天还没有安排。</p>}
              </div>
            </div>
          </Card>

          {(day?.clothing.length || day?.tips.length) ? (
            <Card className="p-3.5">
              {day?.clothing.length ? (
                <div className="flex items-start gap-2 text-[13px]">
                  <Shirt className="mt-0.5 h-3.5 w-3.5 shrink-0 text-slate-500" />
                  <span className="text-slate-600">穿衣：{day.clothing.join("；")}</span>
                </div>
              ) : null}
              {day?.tips.map((t, i) => <p key={i} className="mt-1 text-[13px] text-slate-600">· {t}</p>)}
            </Card>
          ) : null}

          {itin.violations.length > 0 && (
            <Card className="px-3.5 py-2.5">
              <details>
                <summary className="flex cursor-pointer select-none items-center gap-2 text-[14px] font-semibold text-slate-700">
                  <AlertTriangle className="h-4 w-4 text-warn" />
                  校验结果
                  <Badge tone={itin.violations.some((v) => v.severity === "hard") ? "warn" : "slate"}>
                    硬冲突 {itin.violations.filter((v) => v.severity === "hard").length} · 待确认 {itin.violations.filter((v) => v.severity !== "hard").length}
                  </Badge>
                  <span className="ml-auto text-[12px] font-normal text-sky">展开</span>
                </summary>
                <div className="mt-2 space-y-1">
                  {itin.violations.slice(0, 8).map((v, i) => (
                    <div key={i} className="flex items-start gap-2 text-[13px]">
                      <Badge tone={v.severity === "hard" ? "warn" : "slate"}>{v.severity === "hard" ? "硬" : v.severity === "soft" ? "软" : "未知"}</Badge>
                      <span className="text-slate-600">{v.message}{v.date ? `（${v.date}）` : ""}</span>
                    </div>
                  ))}
                </div>
              </details>
            </Card>
          )}

          {itin.unscheduled.length > 0 && (
            <Card className="px-3.5 py-2.5">
              <details>
                <summary className="flex cursor-pointer select-none items-center gap-2 text-[14px] font-semibold text-slate-700">
                  没能排进去的地点
                  <Badge tone="slate">{itin.unscheduled.length}</Badge>
                  <span className="ml-auto text-[12px] font-normal text-sky">展开</span>
                </summary>
                <div className="mt-2 space-y-1">
                  {itin.unscheduled.slice(0, 8).map((u, i) => (
                    <p key={i} className="text-[13px] leading-5 text-slate-600">· {u.name}：{u.reason}</p>
                  ))}
                </div>
              </details>
            </Card>
          )}

          {itin.packing.length > 0 && (
            <Card className="p-3.5">
              <div className="mb-2 flex items-center gap-2">
                <Shirt className="h-4 w-4 text-slate-500" />
                <span className="text-[14px] font-semibold text-slate-700">行前清单</span>
              </div>
              <div className="grid grid-cols-2 gap-1">
                {itin.packing.map((p) => (
                  <label key={p} className="flex cursor-pointer items-center gap-1.5 text-[13px] text-slate-600">
                    <input type="checkbox" checked={!!packed[p]} onChange={(e) => setPacked({ ...packed, [p]: e.target.checked })}
                      className="accent-sky" />
                    <span className={packed[p] ? "text-slate-400 line-through" : ""}>{p}</span>
                  </label>
                ))}
              </div>
              <button type="button" onClick={async () => {
                try { await api.packed(state.trip.trip_id, Object.keys(packed).filter((k) => packed[k])); notify("已记下带走的物品", "good"); }
                catch (e) { notify(e instanceof Error ? e.message : String(e), "warn"); }
              }} className="mt-2 text-[12px] text-sky hover:underline">保存勾选</button>
            </Card>
          )}
        </div>
      </div>

      {state.draft && <DraftPanel />}

      {state.versions.length > 1 && (
        <Card className="p-3.5">
          <div className="mb-1.5 text-[14px] font-semibold text-slate-700">版本记录</div>
          <div className="space-y-1">
            {state.versions.slice().reverse().map((v) => (
              <div key={v.version} className="flex items-center gap-2 text-[12.5px] text-mute">
                <Badge tone="slate">v{v.version}</Badge>
                <span className="truncate">{v.change_reason || "生成行程"}</span>
                <span className="ml-auto shrink-0">{v.created_at?.slice(0, 16).replace("T", " ")}</span>
              </div>
            ))}
          </div>
        </Card>
      )}

      {busy && <div className="flex items-center gap-2 text-xs text-mute"><Spinner label={busy} /></div>}
    </div>
  );
}

"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle, CalendarClock, Check, FlaskConical, Pencil, Plus, RotateCcw, Trash2, X, Zap,
} from "lucide-react";
import { api } from "@/lib/api";
import type { StatusPayload, TripBrief, TripState } from "@/lib/types";
import { AppCtx, errText, useApp, type AppCtxValue, type Tone } from "./ctx";
import { Badge, Card, Spinner } from "./ui";
import StepImport from "./StepImport";
import StepConstraints from "./StepConstraints";
import StepItinerary from "./StepItinerary";

const STEPS = [
  { n: "①", title: "导入收藏", hint: "笔记 → 地点" },
  { n: "②", title: "出行条件", hint: "时间 · 预算 · 选城" },
  { n: "③", title: "行程与调整", hint: "地图 · 时间轴 · 一句话改" },
] as const;

const LS_KEY = "mt_trip_id";

/** 演示默认把“今天”设在出发前一天：这样 21:00 复核、第二天之类的要求才对得上。 */
function dayBefore(d?: string | null): string | null {
  if (!d) return null;
  const t = new Date(`${d}T12:00:00`);
  if (Number.isNaN(t.getTime())) return null;
  t.setDate(t.getDate() - 1);
  return `${t.getFullYear()}-${String(t.getMonth() + 1).padStart(2, "0")}-${String(t.getDate()).padStart(2, "0")}`;
}

type Toast = { text: string; tone: Tone; id: number };

function ToastBar({ toast }: { toast: Toast | null }) {
  if (!toast) return null;
  const tone = toast.tone === "good" ? "bg-good" : toast.tone === "warn" ? "bg-warn" : "bg-sky";
  return (
    <div className="pointer-events-none fixed bottom-6 left-1/2 z-[1000] -translate-x-1/2">
      <div className={`rise max-w-[90vw] rounded-xl ${tone} px-4 py-2.5 text-sm text-white shadow-lg`}>{toast.text}</div>
    </div>
  );
}

function DemoDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { state, today, setToday, notify, reload } = useApp();
  const [event, setEvent] = useState("rain_morning");
  const [placeId, setPlaceId] = useState("");
  const [running, setRunning] = useState(false);
  const [res, setRes] = useState<Awaited<ReturnType<typeof api.nightly>> | null>(null);

  const places = useMemo(
    () => (state.itinerary?.days ?? []).flatMap((d) => d.items).filter((i) => i.place_id && i.kind === "visit"),
    [state.itinerary],
  );

  if (!open) return null;

  async function run() {
    setRunning(true);
    try {
      const r = await api.nightly(state.trip.trip_id, today, event, placeId || undefined);
      setRes(r);
      const st = r.result.status;
      const msg = st === "done_draft" ? "复核发现变化，已生成新草案"
        : st === "done_conflict" ? "复核发现冲突，需要你决定：行程暂未改动"
        : st === "done_no_change" ? "复核完成，行程无需改动"
        : (r.result.message || "复核完成");
      notify(msg, st === "done_draft" || st === "done_conflict" ? "sky" : st === "done_no_change" ? "good" : "warn");
      await reload();
    } catch (e) { notify(errText(e), "warn"); }
    finally { setRunning(false); }
  }

  return (
    <div className="fixed inset-0 z-[900] grid place-items-center bg-ink/40 p-4" onClick={onClose}>
      <Card className="max-h-[90vh] w-full max-w-xl overflow-y-auto p-5">
        <div onClick={(e) => e.stopPropagation()}>
          <div className="flex items-center gap-2">
            <FlaskConical className="h-4 w-4 text-brand" />
            <h3 className="text-[16px] text-ink">事件模拟</h3>
            <button type="button" onClick={onClose} className="ml-auto text-slate-400 hover:text-ink"><X className="h-4 w-4" /></button>
          </div>
          <p className="mt-1 text-[13px] leading-5 text-mute">
            这些按钮模拟真实运行时由调度进程触发的事件。界面上会写清“模拟触发”，不会假装成实时数据。
          </p>

          <div className="mt-4 rounded-xl border border-line p-3">
            <div className="flex items-center gap-2 text-[14px] font-semibold text-slate-700">
              <CalendarClock className="h-4 w-4" /> 演示“今天”
            </div>
            <div className="mt-1.5 flex items-center gap-2">
              <input type="date" value={today} onChange={(e) => setToday(e.target.value)}
                className="rounded-lg border border-line px-2.5 py-1.5 text-sm outline-none focus:border-sky" />
              <span className="text-[12px] text-mute">“明早 21:00 复核”按这个日期推算。</span>
            </div>
            {dayBefore(state.params.start_date) && dayBefore(state.params.start_date) !== today && (
              <button type="button" onClick={() => setToday(dayBefore(state.params.start_date)!)}
                className="mt-1.5 text-[12px] font-medium text-sky hover:underline">
                设为行程前一天（{dayBefore(state.params.start_date)}）
              </button>
            )}
          </div>

          <div className="mt-3 rounded-xl border border-line p-3">
            <div className="flex items-center gap-2 text-[14px] font-semibold text-slate-700">
              <Zap className="h-4 w-4 text-brand" /> 21:00 行前复核
            </div>
            <div className="mt-1.5 flex flex-wrap items-center gap-2">
              <select value={event} onChange={(e) => setEvent(e.target.value)}
                className="rounded-lg border border-line px-2 py-1.5 text-xs outline-none">
                <option value="none">不注入事件（只重新校验）</option>
                <option value="rain_morning">明早下雨</option>
                <option value="venue_closed">场馆临时关闭</option>
                <option value="booking_cancelled">预约被取消</option>
              </select>
              {(event === "venue_closed" || event === "booking_cancelled") && (
                <select value={placeId} onChange={(e) => setPlaceId(e.target.value)}
                  className="max-w-[220px] rounded-lg border border-line px-2 py-1.5 text-xs outline-none">
                  <option value="">选一个地点</option>
                  {places.map((p) => <option key={p.item_id} value={p.place_id!}>{p.name}</option>)}
                </select>
              )}
              <button type="button" onClick={run} disabled={running || !state.itinerary}
                className="ml-auto rounded-lg bg-ink px-3 py-1.5 text-xs font-semibold text-white disabled:opacity-40">
                {running ? "复核中…" : "模拟触发"}
              </button>
            </div>
            {!state.itinerary && <p className="mt-1.5 text-[12px] text-warn">先生成并确认一份行程，复核才有对象。</p>}
            {res && (
              <div className="mt-2.5 space-y-1">
                <div className="text-[13px] text-slate-700">
                  复核 {res.target_date}：<span className="font-medium">{res.result.message || res.result.status}</span>
                </div>
                {res.checks.slice(0, 8).map((c, i) => (
                  <div key={i} className="flex items-start gap-1.5 text-[12.5px]">
                    <Badge tone={c.changed ? "warn" : "good"}>{c.changed ? "已调整" : "不变"}</Badge>
                    <span className="text-slate-600">{c.item}：{c.result}</span>
                  </div>
                ))}
                {res.checks.length === 0 && <div className="text-[12px] text-mute">没有需要处理的项。</div>}
              </div>
            )}
          </div>

          <div className="mt-3 rounded-xl bg-slate-50 px-3 py-2 text-[12px] text-mute">
            当前旅行：{state.trip.trip_id}
          </div>
        </div>
      </Card>
    </div>
  );
}

export default function App() {
  const [status, setStatus] = useState<StatusPayload | null>(null);
  const [trips, setTrips] = useState<TripBrief[]>([]);
  const [state, setState] = useState<TripState | null>(null);
  const [step, setStep] = useState<0 | 1 | 2>(0);
  const [busy, setBusy] = useState<string | null>(null);
  const [toast, setToast] = useState<Toast | null>(null);
  const [today, setToday] = useState("");
  const [boot, setBoot] = useState("正在连接后端…");
  const [demo, setDemo] = useState(false);
  const [renaming, setRenaming] = useState<{ id: string; value: string } | null>(null);
  const skipBlur = useRef(false);

  const notify = useCallback((text: string, tone: Tone = "sky") => {
    const flat = text.replace(/\s+/g, " ").trim();
    setToast({ text: flat.length > 110 ? `${flat.slice(0, 108)}…` : flat, tone, id: Date.now() });
  }, []);

  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 3800);
    return () => clearTimeout(t);
  }, [toast]);

  const loadTrips = useCallback(async () => {
    const tl = await api.trips("demo_user");
    setTrips(tl.trips);
    return tl.trips;
  }, []);

  useEffect(() => {
    let alive = true;
    (async () => {
      try {
        const st = await api.status();
        if (!alive) return;
        setStatus(st);
        setToday((v) => v || st.today);
        const list = await loadTrips();
        const saved = window.localStorage.getItem(LS_KEY);
        const pick = list.find((t) => t.trip_id === saved)?.trip_id ?? list[0]?.trip_id;
        if (pick) {
          const s = await api.state(pick);
          if (!alive) return;
          setState(s);
          setStep(s.itinerary || s.draft ? 2 : s.pending?.kind === "select_city" ? 1 : 0);
          setToday(dayBefore(s.params.start_date) ?? st.today);
          window.localStorage.setItem(LS_KEY, pick);
        } else {
          const created = await api.createTrip("demo_user");
          if (!alive) return;
          setState(created.state);
          window.localStorage.setItem(LS_KEY, created.trip_id);
          await loadTrips();
        }
        setBoot("");
      } catch (e) {
        setBoot(`连不上后端：${errText(e)}`);
      }
    })();
    return () => { alive = false; };
  }, [loadTrips]);

  const reload = useCallback(async () => {
    if (!state) return;
    const s = await api.state(state.trip.trip_id);
    setState(s);
    await loadTrips();
  }, [state, loadTrips]);

  const act = useCallback(async <T extends { state?: TripState }>(label: string, fn: () => Promise<T>): Promise<T | null> => {
    setBusy(label);
    try {
      const res = await fn();
      if (res && (res as { state?: TripState }).state) setState((res as { state: TripState }).state);
      void loadTrips();
      return res;
    } catch (e) {
      notify(errText(e), "warn");
      return null;
    } finally {
      setBusy(null);
    }
  }, [loadTrips, notify]);

  const goto = useCallback((s: 0 | 1 | 2) => {
    setStep(s);
    window.scrollTo({ top: 0, behavior: "smooth" });
  }, []);

  async function newTrip() {
    setBusy("正在新建一条旅行…");
    try {
      const created = await api.createTrip("demo_user");
      setState(created.state);
      window.localStorage.setItem(LS_KEY, created.trip_id);
      await loadTrips();
      setStep(0);
      notify("新旅行已创建", "good");
    } catch (e) { notify(errText(e), "warn"); }
    finally { setBusy(null); }
  }

  async function openTrip(id: string) {
    setBusy("正在读取这条旅行…");
    try {
      const s = await api.state(id);
      setState(s);
      setToday(dayBefore(s.params.start_date) ?? status?.today ?? "");
      window.localStorage.setItem(LS_KEY, id);
      setStep(s.itinerary || s.draft ? 2 : s.pending?.kind === "select_city" ? 1 : 0);
    } catch (e) { notify(errText(e), "warn"); }
    finally { setBusy(null); }
  }

  async function removeTrip(t: TripBrief) {
    const warn = t.has_content
      ? `删除「${t.label}」？这条旅行里的地点、行程和已确认的要求会一起删掉，不能撤销。`
      : `删除空白旅行「${t.label}」？`;
    if (!window.confirm(warn)) return;
    setBusy(`正在删除「${t.label}」…`);
    try {
      await api.deleteTrip(t.trip_id, !!t.has_content);
      const list = await loadTrips();
      if (state?.trip.trip_id === t.trip_id) {
        const next = list[0];
        if (next) {
          const s = await api.state(next.trip_id);
          setState(s);
          window.localStorage.setItem(LS_KEY, next.trip_id);
        } else {
          const c = await api.createTrip("demo_user");
          setState(c.state);
          window.localStorage.setItem(LS_KEY, c.trip_id);
          await loadTrips();
        }
      }
      notify(`已删除「${t.label}」`, "good");
    } catch (e) { notify(errText(e), "warn"); }
    finally { setBusy(null); }
  }

  async function renameTrip(id: string, value: string) {
    setBusy("正在改名…");
    try {
      const r = await api.renameTrip(id, value.trim());
      await loadTrips();
      notify(`已改名为「${r.label}」`, "good");
    } catch (e) { notify(errText(e), "warn"); }
    finally { setBusy(null); }
  }

  const ctx: AppCtxValue | null = state ? {
    state, busy, today: today || status?.today || "", setToday, goto, act, reload, notify,
  } : null;

  if (!ctx) {
    return (
      <div className="grid min-h-screen place-items-center">
        <div className="text-center">
          <Spinner label={boot} />
          {boot.includes("连不上") && (
            <p className="mt-3 max-w-sm text-xs text-mute">
              先运行 <code className="rounded bg-slate-100 px-1">./scripts/dev.sh</code>，它会在 8000 端口起后端、3000 端口起本页。
            </p>
          )}
        </div>
      </div>
    );
  }

  const st = state!;

  return (
    <AppCtx.Provider value={ctx}>
      <div className="min-h-screen lg:flex">
        <aside className="hidden w-[248px] shrink-0 border-r border-line bg-white lg:block">
          <div className="sticky top-0 flex h-screen flex-col">
            <div className="border-b border-line px-4 py-4">
              <div className="flex items-center gap-2">
                <span className="grid h-8 w-8 place-items-center rounded-lg bg-brand text-[16px] font-bold text-white">行</span>
                <div>
                  <div className="text-[15px] font-semibold text-ink">收藏变行程</div>
                  <div className="text-[11px] text-mute">MultiTravel</div>
                </div>
              </div>
            </div>

            <div className="px-3 py-3">
              <button type="button" onClick={newTrip}
                className="flex w-full items-center justify-center gap-1.5 rounded-xl border border-dashed border-slate-300 py-2 text-[13px] text-slate-600 hover:border-brand hover:text-brand">
                <Plus className="h-3.5 w-3.5" />新建一条旅行
              </button>
            </div>

            <div className="flex-1 overflow-y-auto px-2 pb-3">
              <div className="px-2 pb-1 text-[11px] font-medium uppercase tracking-wide text-slate-400">我的旅行</div>
              {trips.filter((t) => t.trip_id === st.trip.trip_id || (t.has_content !== false && (!!t.city || t.has_itinerary))).map((t) => (
                <div key={t.trip_id}
                  className={`group flex items-center gap-1 rounded-lg px-2 py-1.5 text-[13.5px] ${
                    st.trip.trip_id === t.trip_id ? "bg-sky-soft text-sky" : "text-slate-600 hover:bg-slate-50"}`}>
                  {renaming?.id === t.trip_id ? (
                    <input
                      autoFocus
                      value={renaming.value}
                      onChange={(e) => setRenaming({ id: t.trip_id, value: e.target.value })}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") { const v = renaming.value; skipBlur.current = true; setRenaming(null); void renameTrip(t.trip_id, v); }
                        if (e.key === "Escape") { skipBlur.current = true; setRenaming(null); }
                      }}
                      onBlur={() => {
                        if (skipBlur.current) { skipBlur.current = false; return; }
                        const v = renaming.value;
                        setRenaming(null);
                        if (v.trim() !== (t.title || "").trim()) void renameTrip(t.trip_id, v);
                      }}
                      placeholder="留空恢复默认名称"
                      className="min-w-0 flex-1 rounded border border-brand/40 bg-white px-1.5 py-0.5 text-[13px] text-ink outline-none"
                    />
                  ) : (
                    <button type="button" onClick={() => openTrip(t.trip_id)} onDoubleClick={() => setRenaming({ id: t.trip_id, value: t.title || "" })}
                      title="单击打开，双击改名" className="min-w-0 flex-1 truncate text-left">
                      {t.label}
                      {t.has_itinerary && <span className="ml-1 text-[11px] opacity-60">已规划</span>}
                    </button>
                  )}
                  <button type="button" title="改名" onClick={() => setRenaming({ id: t.trip_id, value: t.title || "" })}
                    className="hidden text-slate-300 hover:text-brand group-hover:block">
                    <Pencil className="h-3.5 w-3.5" />
                  </button>
                  <button type="button" title="删除这条旅行" onClick={() => removeTrip(t)}
                    className="hidden text-slate-300 hover:text-warn group-hover:block">
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              ))}
            </div>

            <details className="border-t border-line px-3 py-2.5 text-[12px] text-mute">
              <summary className="cursor-pointer select-none text-slate-500">数据源（{status?.real_count}/{status?.total} 项真实）</summary>
              <div className="mt-1.5 space-y-0.5">
                {status?.engines.map((e) => (
                  <div key={e.key} className="flex items-center justify-between gap-2">
                    <span className="truncate">{e.label}</span>
                    <span className={e.real ? "text-good" : "text-slate-400"}>{e.value}</span>
                  </div>
                ))}
              </div>
              <p className="mt-2 leading-4">没配置的数据源会明确写“演示”，不会假装是真实数据。</p>
            </details>
          </div>
        </aside>

        <main className="min-w-0 flex-1">
          <header className="sticky top-0 z-30 border-b border-line bg-white/85 backdrop-blur">
            <div className="mx-auto flex max-w-[1280px] flex-wrap items-center gap-2 px-4 py-2.5">
              <div className="flex items-center gap-1.5 lg:hidden">
                <span className="grid h-7 w-7 place-items-center rounded-lg bg-brand text-[14px] font-bold text-white">行</span>
              </div>
              <nav className="flex items-center gap-1">
                {STEPS.map((s, i) => {
                  const active = step === i;
                  const done = i === 0 ? st.counts.places > 0 : i === 1 ? !!st.itinerary : false;
                  return (
                    <button key={s.n} type="button" onClick={() => goto(i as 0 | 1 | 2)}
                      className={`flex items-center gap-1.5 rounded-xl px-2.5 py-1.5 text-[13.5px] transition-colors ${
                        active ? "bg-ink text-white" : "text-slate-600 hover:bg-slate-100"}`}>
                      <span className={active ? "text-white" : done ? "text-good" : "text-slate-400"}>{s.n}</span>
                      <span className="font-medium">{s.title}</span>
                      <span className={`hidden text-[11px] sm:inline ${active ? "text-white/60" : "text-slate-400"}`}>{s.hint}</span>
                    </button>
                  );
                })}
              </nav>

              <div className="ml-auto flex items-center gap-2">
                <label className="hidden items-center gap-1 rounded-lg border border-line bg-white px-2 py-1 text-[12px] text-mute md:flex">
                  模拟今天
                  <input type="date" value={today} onChange={(e) => setToday(e.target.value)}
                    className="bg-transparent text-[12px] text-slate-700 outline-none" />
                </label>
                <button type="button" onClick={() => setDemo(true)}
                  className="inline-flex items-center gap-1 rounded-lg border border-line bg-white px-2.5 py-1.5 text-[12.5px] text-slate-600 hover:border-brand hover:text-brand">
                  <FlaskConical className="h-3.5 w-3.5" />事件模拟
                </button>
              </div>
            </div>
            {busy && (
              <div className="border-t border-line/70 bg-sky-soft/60 px-4 py-1 text-center text-[12.5px] text-sky">
                <Spinner label={busy} />
              </div>
            )}
          </header>

          <div className="mx-auto max-w-[1280px] px-4 py-5">
            <div key={step} className="rise">
              {step === 0 && <StepImport />}
              {step === 1 && <StepConstraints />}
              {step === 2 && <StepItinerary />}
            </div>

            <div className="mt-8 flex flex-wrap items-center justify-between gap-2 border-t border-line pt-3 text-[12px] text-mute">
              <span>
                {st.itinerary
                  ? `当前版本 v${st.version} · 城市 ${st.itinerary.city} · ${st.counts.must} 个必去`
                  : `已识别 ${st.counts.places} 个地点 · ${st.counts.notes} 篇笔记`}
              </span>
              <span className="flex items-center gap-3">
                <span className="flex items-center gap-1"><AlertTriangle className="h-3 w-3" />未知不等于已确认</span>
                <button type="button" onClick={reload} className="inline-flex items-center gap-1 hover:text-ink">
                  <RotateCcw className="h-3 w-3" />刷新
                </button>
              </span>
            </div>
          </div>
        </main>
      </div>

      <DemoDialog open={demo} onClose={() => setDemo(false)} />
      <ToastBar toast={toast} />
    </AppCtx.Provider>
  );
}

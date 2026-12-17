"use client";

import { useEffect, useMemo, useState } from "react";
import { CalendarRange, Loader2, MapPinned, Sparkles, Trash2, Users } from "lucide-react";
import { api } from "@/lib/api";
import type { CityOption, Params } from "@/lib/types";
import { Badge, Card, Empty, Spinner, Stat } from "./ui";
import { useApp } from "./ctx";

function Field({ label, hint, children }: { label: string; hint?: string; children: React.ReactNode }) {
  return (
    <label className="block">
      <span className="text-[12px] font-medium text-slate-600">{label}</span>
      {children}
      {hint && <span className="mt-0.5 block text-[12px] text-mute">{hint}</span>}
    </label>
  );
}

const inputCls = "mt-1 w-full rounded-xl border border-line px-3 py-2 text-sm outline-none focus:border-sky";

export default function StepConstraints() {
  const { state, act, busy, goto, notify, today } = useApp();
  const { params } = state;
  const [form, setForm] = useState({
    origin: params.origin ?? "",
    start_date: params.start_date ?? "",
    end_date: params.end_date ?? "",
    people: String(params.people ?? 1),
    budget_total: params.budget_total != null ? String(params.budget_total) : "",
    arrive_time: params.arrive_time ?? "",
    return_time: params.return_time ?? "",
  });
  const [req, setReq] = useState("");
  const [options, setOptions] = useState<CityOption[] | null>(
    state.city_options && state.city_options.length > 0 ? state.city_options : null,
  );
  const [checked, setChecked] = useState(!!(state.city_options && state.city_options.length));
  const [summary, setSummary] = useState<string | null>(null);
  const [showSummary, setShowSummary] = useState(false);

  useEffect(() => {
    setForm({
      origin: params.origin ?? "",
      start_date: params.start_date ?? "",
      end_date: params.end_date ?? "",
      people: String(params.people ?? 1),
      budget_total: params.budget_total != null ? String(params.budget_total) : "",
      arrive_time: params.arrive_time ?? "",
      return_time: params.return_time ?? "",
    });
  }, [params]);

  const days = useMemo(() => params.dates?.length ?? 0, [params.dates]);

  async function save() {
    const body: Partial<Params> = {
      origin: form.origin,
      start_date: form.start_date || null,
      end_date: form.end_date || null,
      people: Number(form.people) || 1,
      budget_total: form.budget_total ? Number(form.budget_total) : null,
      arrive_time: form.arrive_time || null,
      return_time: form.return_time || null,
    };
    const r = await act("正在保存出行条件…", () => api.saveParams(state.trip.trip_id, body));
    if (r) notify("出行条件已保存", "good");
  }

  async function saveAndRecommend() {
    const saved = await act("正在保存条件…", () => api.saveParams(state.trip.trip_id, {
      origin: form.origin,
      start_date: form.start_date || null,
      end_date: form.end_date || null,
      people: Number(form.people) || 1,
      budget_total: form.budget_total ? Number(form.budget_total) : null,
      arrive_time: form.arrive_time || null,
      return_time: form.return_time || null,
    }));
    if (!saved) return;
    const r = await act("正在按必去地点和预算评估候选城市…", () => api.recommend(state.trip.trip_id, today));
    if (r) {
      setOptions(r.city_options ?? []);
      setChecked(true);
      setSummary(r.outcome?.message ?? null);
    }
  }

  async function addRequirement() {
    if (!req.trim()) return;
    const r = await act("正在理解这句话并写进要求台账…", () => api.addRequirement(state.trip.trip_id, req, today));
    if (r) {
      setReq("");
      const m = r.outcome?.message;
      notify(m || "已记下这条要求", "good");
    }
  }

  async function choose(city: string) {
    const r = await act(`正在查酒店价格、规划「${city}」并生成草案（首次要十几秒）…`, () => api.plan(state.trip.trip_id, city, today));
    if (!r) return;
    if (r.state?.draft || r.state?.itinerary) {
      notify(`已生成 ${city} 的行程草案，等你在下一步确认`, "good");
      goto(2);
    } else {
      notify(r.outcome?.message || "没能生成行程：检查一下出行日期和必去地点", "warn");
    }
  }

  const hardOrSoft = (s: string) => (s === "hard" ? "warn" : "slate");

  return (
    <div className="grid gap-5 lg:grid-cols-[minmax(0,1fr)_minmax(0,1.15fr)]">
      <div className="space-y-5">
        <Card className="p-4">
          <div className="mb-3 flex items-center gap-2">
            <CalendarRange className="h-4 w-4 text-slate-500" />
            <h2 className="text-[16px] text-ink">③ 出行条件</h2>
            <span className="ml-auto text-[12px] text-mute">
              {days ? `${days} 天` : "还没选日期"} · 每天最多 21:00 结束
            </span>
          </div>
          <div className="grid grid-cols-2 gap-3">
            <Field label="出发城市">
              <input className={inputCls} value={form.origin} onChange={(e) => setForm({ ...form, origin: e.target.value })} placeholder="如：上海" />
            </Field>
            <Field label="人数">
              <input className={inputCls} type="number" min={1} value={form.people}
                onChange={(e) => setForm({ ...form, people: e.target.value })} />
            </Field>
            <Field label="出发日期">
              <input className={inputCls} type="date" value={form.start_date}
                onChange={(e) => setForm({ ...form, start_date: e.target.value })} />
            </Field>
            <Field label="返程日期">
              <input className={inputCls} type="date" value={form.end_date}
                onChange={(e) => setForm({ ...form, end_date: e.target.value })} />
            </Field>
            <Field label="总预算（元）" hint="留空 = 不限">
              <input className={inputCls} type="number" min={0} value={form.budget_total}
                onChange={(e) => setForm({ ...form, budget_total: e.target.value })} placeholder="如：3000" />
            </Field>
            <div className="grid grid-cols-2 gap-2">
              <Field label="到达时间" hint="10、9:30、上午十点都行">
                <input className={inputCls} value={form.arrive_time}
                  onChange={(e) => setForm({ ...form, arrive_time: e.target.value })} placeholder="10:06" />
              </Field>
              <Field label="返程时间">
                <input className={inputCls} value={form.return_time}
                  onChange={(e) => setForm({ ...form, return_time: e.target.value })} placeholder="18:00" />
                {!form.return_time.trim() && (
                  <span className="mt-1 block text-[11.5px] text-warn">
                    没填 → 最后一天不会安排去车站，也不会检查赶不赶得上返程
                  </span>
                )}
              </Field>
            </div>
          </div>
          <div className="mt-3 flex items-center gap-2">
            <button type="button" onClick={save} disabled={!!busy}
              className="rounded-xl border border-line bg-white px-3.5 py-2 text-sm font-medium text-slate-700 hover:border-slate-300 disabled:opacity-50">
              保存条件
            </button>
            <button type="button" onClick={saveAndRecommend} disabled={!!busy}
              className="ml-auto inline-flex items-center gap-2 rounded-xl bg-brand px-4 py-2 text-sm font-semibold text-white shadow-sm hover:bg-brand/90 disabled:opacity-60">
              {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <MapPinned className="h-4 w-4" />}
              推荐城市
            </button>
          </div>
        </Card>

        <Card className="p-4">
          <div className="mb-2 flex items-center gap-2">
            <Sparkles className="h-4 w-4 text-slate-500" />
            <h2 className="text-[16px] text-ink">④ 一句话加要求</h2>
            <span className="ml-auto text-[12px] text-mute">不写也行</span>
          </div>
          <div className="flex gap-2">
            <input value={req} onChange={(e) => setReq(e.target.value)}
              onKeyDown={(e) => { if (e.key === "Enter") addRequirement(); }}
              placeholder="比如：第二天想看日落 / 不吃辣 / 住得离地铁近一点"
              className="flex-1 rounded-xl border border-line px-3 py-2 text-sm outline-none focus:border-sky" />
            <button type="button" onClick={addRequirement} disabled={!!busy || !req.trim()}
              className="rounded-xl bg-ink px-3.5 py-2 text-sm font-semibold text-white disabled:opacity-40">记下</button>
          </div>

          {state.pending_requirements.length > 0 && (
            <div className="mt-3 space-y-2">
              <div className="text-[12px] font-medium text-warn">不确定是否记对，等你确认：</div>
              {state.pending_requirements.map((r) => (
                <div key={r.req_id} className="rounded-xl border border-warn/25 bg-warn-soft p-2.5">
                  <div className="text-[14px] text-slate-700">「{r.content}」</div>
                  <div className="mt-0.5 text-[12px] text-mute">{r.kind_label} · {r.strength === "hard" ? "硬性" : "偏好"}</div>
                  <div className="mt-1.5 flex gap-2">
                    <button type="button" onClick={() => act("正在确认这条要求…", () =>
                      api.confirmRequirement(state.trip.trip_id, r.req_id, true))}
                      className="rounded-md bg-good px-2.5 py-1 text-[12px] font-medium text-white">是，记下</button>
                    <button type="button" onClick={() => act("正在忽略…", () =>
                      api.confirmRequirement(state.trip.trip_id, r.req_id, false))}
                      className="rounded-md border border-line bg-white px-2.5 py-1 text-[12px] text-slate-600">不是这个意思</button>
                  </div>
                </div>
              ))}
            </div>
          )}

          <div className="mt-3 space-y-1.5">
            {state.requirements.length === 0 && <p className="text-xs text-mute">还没有记下任何要求。系统默认按「必去地点尽量都排上、预算内、不赶路」来规划。</p>}
            {state.requirements.map((r) => (
              <div key={r.req_id} className="group flex items-center gap-2 rounded-lg border border-line bg-white px-2.5 py-1.5">
                <Badge tone={hardOrSoft(r.strength) as "warn" | "slate"}>{r.strength === "hard" ? "硬性" : "偏好"}</Badge>
                <span className="min-w-0 flex-1 truncate text-[13.5px] text-slate-700">{r.content}</span>
                <span className="shrink-0 text-[12px] text-mute">{r.scope_label}</span>
                <button type="button" title="撤销这条要求"
                  onClick={() => act("正在撤销…", () => api.revokeRequirement(state.trip.trip_id, r.req_id))}
                  className="shrink-0 text-slate-300 hover:text-brand">
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            ))}
          </div>
        </Card>
      </div>

      <div className="space-y-4">
        <div className="flex items-end justify-between">
          <div>
            <h2 className="text-[17px] text-ink">⑤ 候选城市</h2>
            <p className="mt-0.5 text-xs text-mute">先推荐、再让你选：每个城市都会说明为什么行、为什么不行。</p>
          </div>
          {options && options.length > 0 && <span className="text-[12px] text-mute">共 {options.length} 个候选</span>}
        </div>

        {summary && (
          <div className="rounded-xl border border-line bg-white px-3 py-2">
            <button type="button" onClick={() => setShowSummary((v) => !v)}
              className="flex w-full items-center gap-1 text-left text-[13px] font-medium text-slate-700">
              <span className="text-sky">评估说明</span>
              <span className="text-mute">（每家城市的完整理由）</span>
              <span className="ml-auto text-[12px] text-sky">{showSummary ? "收起" : "展开"}</span>
            </button>
            {showSummary && (
              <p className="mt-1.5 whitespace-pre-wrap text-[12.5px] leading-5 text-slate-600">{summary}</p>
            )}
          </div>
        )}

        {!checked && !options && (
          <Empty title="还没评估城市" hint="填好出发地、日期，点「推荐城市」。系统会按必去地点能不能排下、预算、往返时间一起排序。" />
        )}
        {checked && options && options.length === 0 && (
          <Empty title="这次没有可行城市" hint="可能是日期太短或必去地点太分散。放宽日期或减少必去地点再试。" />
        )}

        {options?.map((o) => (
          <Card key={o.city} className={`p-4 ${o.feasible || o.best ? "" : "opacity-80"}`}>
            <div className="flex items-start justify-between gap-3">
              <div>
                <div className="flex items-center gap-2">
                  <span className="shrink-0 text-[12px] font-medium text-mute">第 {o.rank} 位</span>
                  <span className="text-[17px] font-semibold text-ink">{o.city}</span>
                  {(() => {
                    // 旧数据可能没有 recommendation：按名次补一个，第一永远是“推荐”
                    const label = o.recommendation
                      || (o.rank === 1 ? "推荐" : o.rank === 2 || o.feasible ? "相对推荐" : "不推荐");
                    return <Badge tone={label === "推荐" ? "good" : label === "相对推荐" ? "brand" : "warn"}>{label}</Badge>;
                  })()}
                </div>
                <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1 text-[12px] text-mute">
                  <span>必去 {o.must_scheduled}/{o.must_total}</span>
                  <span>收藏 {o.favorites_scheduled}/{o.favorites_total}</span>
                  {o.roundtrip_hours != null && <span><Users className="mr-0.5 inline h-3 w-3" />往返 {o.roundtrip_hours.toFixed(1)} 小时</span>}
                  {o.est_total_cost != null && <span>预估 {Math.round(o.est_total_cost)} 元</span>}
                  {o.weather_summary && <span>☁️ {o.weather_summary}</span>}
                </div>
              </div>
              <button type="button" onClick={() => choose(o.city)} disabled={!!busy}
                className="shrink-0 rounded-xl bg-ink px-3.5 py-2 text-sm font-semibold text-white hover:bg-slate-700 disabled:opacity-50">
                去 {o.city}
              </button>
            </div>
            {o.reasons.length > 0 && (
              <ul className="mt-2 space-y-1">
                {o.reasons.slice(0, 3).map((r, i) => (
                  <li key={i} className="text-[13.5px] leading-5 text-slate-600">· {r}</li>
                ))}
              </ul>
            )}
            {(o.risks.length > 0 || o.unknowns.length > 0 || o.dropped.length > 0) && (
              <div className="mt-2 flex flex-wrap gap-1.5">
                {o.dropped.slice(0, 2).map((d, i) => <Badge key={`d${i}`} tone="warn">排不下 · {d.name}</Badge>)}
                {o.risks.slice(0, 2).map((r, i) => <Badge key={`r${i}`} tone="warn">{r}</Badge>)}
                {o.unknowns.slice(0, 2).map((u, i) => <Badge key={`u${i}`} tone="slate">{u}</Badge>)}
              </div>
            )}
          </Card>
        ))}

        {state.places.filter((p) => p.priority === "must").length === 0 && (
          <div className="rounded-xl border border-warn/25 bg-warn-soft px-3 py-2 text-xs text-warn">
            还没有必去地点。回上一步至少标一个「必去」，城市推荐才有依据。
          </div>
        )}
        {busy && <div className="flex items-center gap-2 text-xs text-mute"><Spinner label={busy} /></div>}
      </div>
    </div>
  );
}

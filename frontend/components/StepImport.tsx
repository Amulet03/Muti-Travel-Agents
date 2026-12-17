"use client";

import { useRef, useState } from "react";
import { Link2, Loader2, Plus, Sparkles, Upload } from "lucide-react";
import { api, mediaUrl } from "@/lib/api";
import type { Place, Priority } from "@/lib/types";
import { Badge, Card, Chip, Empty, SectionTitle, Stat } from "./ui";
import { CAT_ICON, CAT_CN, CAT_ORDER, MATCH_CN, errText, useApp } from "./ctx";

const PRIO: { value: Priority; label: string; cls: string }[] = [
  { value: "must", label: "必去", cls: "bg-brand text-white border-brand" },
  { value: "optional", label: "可选", cls: "bg-sky text-white border-sky" },
  { value: "skip", label: "不去", cls: "bg-slate-500 text-white border-slate-500" },
];

function PriorityButtons({ p }: { p: Place }) {
  const { state, act } = useApp();
  return (
    <div className="flex shrink-0 gap-1">
      {PRIO.map((b) => (
        <button key={b.value} type="button"
          onClick={() => act(`正在把「${p.name}」标成${b.label}…`, () =>
            api.priority(state.trip.trip_id, { priority: b.value, place_ids: [p.place_id] }))}
          className={`rounded-lg border px-2.5 py-1 text-xs transition-colors ${
            p.priority === b.value ? b.cls : "border-line bg-white text-slate-500 hover:border-slate-300"}`}>
          {b.label}
        </button>
      ))}
    </div>
  );
}

function PlaceRow({ p }: { p: Place }) {
  const { state, act } = useApp();
  const ambiguous = p.match_status === "ambiguous" || (p.poi_candidates.length > 0 && !p.poi);
  return (
    <div className="border-t border-line/70 px-4 py-3 first:border-t-0">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <span className="text-[14.5px] font-semibold text-ink">{p.name}</span>
            {p.branch && <span className="text-xs text-mute">{p.branch}</span>}
            {p.not_recommended && <Badge tone="warn">笔记作者不推荐</Badge>}
            {p.priority === "unset" && <Badge tone="slate">未标意愿</Badge>}
          </div>
          <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-[12px] text-mute">
            <span className={p.poi ? "text-good" : ambiguous ? "text-warn" : "text-slate-400"}>
              {p.poi ? `已定位 · ${p.poi.district || p.poi.name}` : MATCH_CN[p.match_status] ?? p.match_status}
            </span>
            {p.dishes.length > 0 && <span>🍽 {p.dishes.map((d) => d.name).slice(0, 3).join("、")}</span>}
            {p.price_hints.length > 0 && <span>💰 {p.price_hints.slice(0, 2).join(" / ")}</span>}
            {p.conditions.length > 0 && <span>⚠️ {p.conditions[0]}</span>}
          </div>
          {ambiguous && p.poi_candidates.length > 0 && (
            <div className="mt-2 flex flex-wrap items-center gap-1.5">
              <span className="text-[12px] text-mute">选分店：</span>
              {p.poi_candidates.slice(0, 5).map((c) => (
                <button key={c.poi_id} type="button"
                  onClick={() => act(`正在选定「${c.name}」…`, () => api.branch(state.trip.trip_id, p.place_id, c.poi_id))}
                  className="rounded-full border border-dashed border-slate-300 px-2 py-0.5 text-[12px] text-slate-600 hover:border-sky hover:text-sky">
                  {c.name.replace(p.name, "").trim() || c.name}
                  {c.district ? ` · ${c.district}` : ""}
                </button>
              ))}
            </div>
          )}
        </div>
        <PriorityButtons p={p} />
      </div>
    </div>
  );
}

function CityBlock({ city, places }: { city: string; places: Place[] }) {
  const { state, act } = useApp();
  const [open, setOpen] = useState<Record<string, boolean>>({});
  return (
    <div className="mb-5">
      <div className="mb-2 flex items-baseline justify-between">
        <h3 className="text-[16px] font-semibold text-ink">📍 {city}</h3>
        <span className="text-xs text-mute">{places.length} 个地点</span>
      </div>
      <div className="space-y-3">
        {CAT_ORDER.map((cat) => {
          const group = places.filter((p) => p.category === cat);
          if (!group.length) return null;
          const shrink = open[cat] === false;
          return (
            <Card key={cat} className="overflow-hidden">
              <div className="flex items-center justify-between gap-2 bg-slate-50/60 px-4 py-2">
                <div className="flex items-center gap-2 text-[14px] font-semibold text-slate-700">
                  <span>{CAT_ICON[cat]} {CAT_CN[cat]}</span>
                  <span className="text-[12px] font-normal text-mute">{group.length} 个</span>
                  <button type="button" onClick={() => setOpen((o) => ({ ...o, [cat]: shrink }))}
                    className="text-[12px] font-normal text-sky hover:underline">
                    {shrink ? "展开" : "收起"}
                  </button>
                </div>
                <div className="flex gap-1.5">
                  {([["must", "全部必去"], ["optional", "全部可选"], ["skip", "全部不去"]] as const).map(([v, label]) => (
                    <button key={v} type="button"
                      onClick={() => act(`正在批量标记 ${CAT_CN[cat]}…`, () =>
                        api.priority(state.trip.trip_id, { priority: v, city, category: cat, only_unset: true }))}
                      className="rounded-md border border-line bg-white px-2 py-0.5 text-[12px] text-slate-600 hover:border-slate-300">
                      {label}
                    </button>
                  ))}
                </div>
              </div>
              {!shrink && group.map((p) => <PlaceRow key={p.place_id} p={p} />)}
            </Card>
          );
        })}
      </div>
    </div>
  );
}

function NoteCard({ note }: { note: ReturnType<typeof useApp>["state"]["notes"][number] }) {
  const { state, act, notify } = useApp();
  const [open, setOpen] = useState(false);
  const [text, setText] = useState("");
  const fileRef = useRef<HTMLInputElement>(null);
  const tone = note.status === "ok" ? "good" : note.status === "failed" ? "warn" : "slate";
  return (
    <div className="px-4 py-3">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="truncate text-[14px] font-semibold text-ink">{note.title || note.note_key}</div>
          <div className="mt-0.5 text-[12px] text-mute">
            {note.body_chars} 字 · {note.images_total} 张图{note.ocr_ok ? ` · OCR ${note.ocr_ok} 张` : ""}
            {note.reason ? ` · ${note.reason}` : ""}
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-1.5">
          {note.is_demo && <Badge tone="warn">演示样本·自编</Badge>}
          <Badge tone={tone as "good" | "warn" | "slate"}>{note.status_text}</Badge>
        </div>
      </div>
      {note.images.length > 0 && (
        <div className="mt-2 flex gap-1.5 overflow-x-auto pb-1">
          {note.images.filter((img) => img.url).slice(0, 6).map((img) => (
            // eslint-disable-next-line @next/next/no-img-element
            <img key={img.index} src={mediaUrl(img.url)} alt={`图 ${img.index + 1}`}
              className="h-14 w-14 shrink-0 rounded-lg border border-line object-cover" />
          ))}
        </div>
      )}
      <div className="mt-1.5 flex items-center gap-3 text-[12px]">
        <button type="button" onClick={() => setOpen((v) => !v)} className="text-sky hover:underline">
          {open ? "收起正文" : "看正文 / OCR"}
        </button>
        {note.status !== "ok" && (
          <button type="button" onClick={() => setOpen(true)} className="text-brand hover:underline">补充信息</button>
        )}
      </div>
      {open && (
        <div className="mt-2 space-y-2">
          {note.body && <p className="max-h-40 overflow-y-auto whitespace-pre-wrap rounded-lg bg-slate-50 p-2.5 text-[13px] leading-5 text-slate-600">{note.body}</p>}
          {note.ocr_text && <p className="max-h-32 overflow-y-auto whitespace-pre-wrap rounded-lg bg-amber-50/60 p-2.5 text-[12px] leading-5 text-amber-900">{note.ocr_text}</p>}
          <div className="rounded-lg border border-dashed border-line p-2">
            <textarea value={text} onChange={(e) => setText(e.target.value)} rows={2}
              placeholder="粘贴这篇笔记的正文，或补充图片里看到的信息…"
              className="w-full resize-none bg-transparent text-[13px] outline-none placeholder:text-slate-400" />
            <div className="flex items-center justify-between">
              <input ref={fileRef} type="file" accept="image/*" multiple className="hidden" />
              <button type="button" onClick={() => fileRef.current?.click()} className="text-[12px] text-slate-500 hover:text-sky">
                <Upload className="mr-1 inline h-3 w-3" />加图片
              </button>
              <button type="button"
                onClick={async () => {
                  const files = Array.from(fileRef.current?.files ?? []);
                  if (!text.trim() && !files.length) return notify("正文和图片至少填一样", "warn");
                  const r = await act("正在重新解析这篇笔记…", () => api.supplement(state.trip.trip_id, note.note_key, text, files));
                  if (r) { notify("已重新解析", "good"); setText(""); }
                }}
                className="rounded-md bg-ink px-2.5 py-1 text-[12px] font-medium text-white hover:bg-slate-700">
                重新解析
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

const MODES = [
  { key: "demo", label: "演示笔记", hint: "6 篇预置小红书笔记，离线也能跑" },
  { key: "link", label: "粘贴链接", hint: "一篇一个链接，可一次粘多条" },
  { key: "manual", label: "手动录入", hint: "直接贴正文 + 图片，走 OCR" },
] as const;

export default function StepImport() {
  const { state, act, busy, goto, notify } = useApp();
  // 默认“粘贴链接”：演示笔记只在用户明确点选时才导入，避免和真实导入混在一起
  const [mode, setMode] = useState<(typeof MODES)[number]["key"]>("link");
  const [links, setLinks] = useState("");
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const fileRef = useRef<HTMLInputElement>(null);
  const [adding, setAdding] = useState(false);
  const [newPlace, setNewPlace] = useState({ name: "", city: "", category: "attraction" });

  const { places, notes, counts } = state;
  const cities = Array.from(new Set(places.map((p) => p.city || "未识别城市")));
  const unsetMatched = places.filter((p) => p.priority === "unset" && p.poi).length;

  async function importDemo() {
    const r = await act("正在导入 6 篇演示笔记并识别地点…", () => api.importDemo(state.trip.trip_id));
    if (r) notify(`导入了 ${r.items.length} 篇笔记，识别出 ${r.state.places.length} 个地点`, "good");
  }
  async function importLinks() {
    if (!links.trim()) return notify("先把小红书链接贴进来", "warn");
    const r = await act("正在抓取并解析链接…", () => api.importText(state.trip.trip_id, links));
    if (r) notify(`处理了 ${r.items.length} 篇笔记`, "good");
  }
  async function importManual() {
    const files = Array.from(fileRef.current?.files ?? []);
    if (!body.trim() && !files.length) return notify("正文和图片至少填一样", "warn");
    const r = await act("正在 OCR 并抽取地点…", () => api.importManual(state.trip.trip_id, body, title, files));
    if (r) { notify("笔记已保存", "good"); setBody(""); setTitle(""); if (fileRef.current) fileRef.current.value = ""; }
  }
  async function addPlace() {
    if (!newPlace.name.trim() || !newPlace.city.trim()) return notify("填一下名称和城市", "warn");
    const r = await act("正在查询高德地图定位…", () => api.addPlace(state.trip.trip_id, newPlace));
    if (r) { setNewPlace({ name: "", city: "", category: "attraction" }); setAdding(false); }
  }

  return (
    <div className="space-y-5">
      <div className="grid gap-3 sm:grid-cols-4">
        <Stat label="识别到地点" value={counts.places} hint={`来自 ${counts.notes} 篇笔记`} />
        <Stat label="必去" value={counts.must} tone="brand" hint="会优先排进行程" />
        <Stat label="还没标意愿" value={counts.unset} tone="warn" hint="不会自动排入" />
        <Stat label="待选分店" value={counts.ambiguous} hint="同名店铺需要指定" />
      </div>

      <Card className="p-4">
        <SectionTitle title="① 导入收藏" hint="小红书笔记是唯一信息源；地点、菜品、价格都带原文出处。" />
        <div className="flex flex-wrap gap-2">
          {MODES.map((m) => (
            <Chip key={m.key} active={mode === m.key} onClick={() => setMode(m.key)}>{m.label}</Chip>
          ))}
          <span className="self-center text-[12px] text-mute">{MODES.find((m) => m.key === mode)?.hint}</span>
        </div>

        <div className="mt-3">
          {mode === "demo" && (
            <div className="flex flex-wrap items-center gap-3">
              <button type="button" onClick={importDemo} disabled={!!busy}
                className="inline-flex items-center gap-2 rounded-xl bg-brand px-4 py-2 text-sm font-semibold text-white shadow-sm hover:bg-brand/90 disabled:opacity-60">
                {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <Sparkles className="h-4 w-4" />}
                导入演示笔记
              </button>
              <span className="text-xs text-mute">离线可用，不需要网络和 API Key。</span>
            </div>
          )}
          {mode === "link" && (
            <div className="space-y-2">
              <textarea value={links} onChange={(e) => setLinks(e.target.value)} rows={3}
                placeholder="https://www.xiaohongshu.com/explore/…&#10;https://www.xiaohongshu.com/explore/…"
                className="w-full rounded-xl border border-line p-3 text-sm outline-none focus:border-sky" />
              <button type="button" onClick={importLinks} disabled={!!busy}
                className="inline-flex items-center gap-2 rounded-xl bg-ink px-4 py-2 text-sm font-semibold text-white disabled:opacity-60">
                {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <Link2 className="h-4 w-4" />}解析链接
              </button>
            </div>
          )}
          {mode === "manual" && (
            <div className="space-y-2">
              <input value={title} onChange={(e) => setTitle(e.target.value)} placeholder="笔记标题（可选）"
                className="w-full rounded-xl border border-line px-3 py-2 text-sm outline-none focus:border-sky" />
              <textarea value={body} onChange={(e) => setBody(e.target.value)} rows={4}
                placeholder="把笔记正文贴进来。正文里没有的信息，系统不会猜。"
                className="w-full rounded-xl border border-line p-3 text-sm outline-none focus:border-sky" />
              <div className="flex items-center gap-3">
                <input ref={fileRef} type="file" accept="image/*" multiple className="text-xs text-slate-600" />
                <button type="button" onClick={importManual} disabled={!!busy}
                  className="ml-auto inline-flex items-center gap-2 rounded-xl bg-ink px-4 py-2 text-sm font-semibold text-white disabled:opacity-60">
                  {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <Upload className="h-4 w-4" />}保存并 OCR
                </button>
              </div>
            </div>
          )}
        </div>
      </Card>

      {notes.length > 0 && (
        <Card className="overflow-hidden">
          <div className="border-b border-line bg-slate-50/60 px-4 py-2.5 text-[14px] font-semibold text-slate-700">
            已导入的笔记 · {notes.length} 篇
          </div>
          <div className="divide-y divide-line/70">
            {notes.map((n) => <NoteCard key={n.note_key} note={n} />)}
          </div>
        </Card>
      )}

      {places.length === 0 && <Empty title="还没有地点" hint="先导入笔记，系统会从中抽取景点、餐厅和住宿候选。" />}

      <div>
        <SectionTitle title="② 标意愿" hint="必去 = 一定要排进行程；可选 = 有空才排；不去 = 直接排除。"
          right={
            <div className="flex items-center gap-2">
              <button type="button" onClick={() => setAdding((v) => !v)}
                className="inline-flex items-center gap-1 rounded-lg border border-line bg-white px-2.5 py-1 text-xs text-slate-600 hover:border-slate-300">
                <Plus className="h-3.5 w-3.5" />手动加地点
              </button>
              <button type="button" onClick={() => goto(1)} disabled={counts.places === 0}
                className="rounded-xl bg-ink px-4 py-2 text-sm font-semibold text-white disabled:opacity-40">
                下一步：出行条件 →
              </button>
            </div>
          } />
        {adding && (
          <Card className="mb-3 flex flex-wrap items-center gap-2 p-3">
            <input value={newPlace.name} onChange={(e) => setNewPlace({ ...newPlace, name: e.target.value })} placeholder="地点名称"
              className="w-40 rounded-lg border border-line px-2.5 py-1.5 text-sm outline-none focus:border-sky" />
            <input value={newPlace.city} onChange={(e) => setNewPlace({ ...newPlace, city: e.target.value })} placeholder="城市"
              className="w-28 rounded-lg border border-line px-2.5 py-1.5 text-sm outline-none focus:border-sky" />
            <select value={newPlace.category} onChange={(e) => setNewPlace({ ...newPlace, category: e.target.value })}
              className="rounded-lg border border-line px-2 py-1.5 text-sm outline-none">
              {CAT_ORDER.map((c) => <option key={c} value={c}>{CAT_CN[c]}</option>)}
            </select>
            <button type="button" onClick={addPlace} disabled={!!busy}
              className="rounded-lg bg-sky px-3 py-1.5 text-sm font-medium text-white disabled:opacity-60">查询并添加</button>
          </Card>
        )}
        {unsetMatched > 0 && (
          <div className="mb-3 rounded-xl border border-sky/20 bg-sky-soft px-3 py-2 text-xs text-sky">
            还有 {unsetMatched} 个已定位的地点没标意愿，它们不会自动排进行程。可以按分类一键全标，或逐个点「必去」。
          </div>
        )}
        {cities.map((city) => (
          <CityBlock key={city} city={city} places={places.filter((p) => (p.city || "未识别城市") === city)} />
        ))}
      </div>

      {busy && <div className="text-xs text-mute">{errText(busy)}</div>}
    </div>
  );
}

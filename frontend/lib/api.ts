import type { CityOption, Itinerary, NoteItem, Params, Priority, Requirement, StatusPayload, TripBrief, TripState } from "./types";

/** 浏览器里用当前页面同一台主机访问后端，手机/局域网打开也能连上；SSR 时退回 localhost。 */
const HOST = typeof window === "undefined" ? "localhost" : window.location.hostname;
const BASE = process.env.NEXT_PUBLIC_API_BASE ?? `http://${HOST}:8000`;

/** 后端返回的图片路径是 /media/...，在浏览器里要补上后端地址。 */
export function mediaUrl(u?: string | null): string {
  if (!u) return "";
  return /^https?:\/\//.test(u) ? u : `${BASE}${u}`;
}

export { BASE as API_BASE };

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  let r: Response;
  try {
    r = await fetch(`${BASE}${path}`, {
      ...init,
      headers: init?.body instanceof FormData ? init?.headers : { "Content-Type": "application/json", ...(init?.headers || {}) },
      cache: "no-store",
    });
  } catch {
    throw new Error("连不上后端（8000 端口）。看看 scripts/dev.sh 的第二个进程是否还在跑。");
  }
  if (!r.ok) {
    let msg = `请求失败（${r.status}）`;
    try {
      const j = await r.json();
      msg = typeof j.detail === "string" ? j.detail : Array.isArray(j.detail) ? j.detail.map((d: { msg?: string }) => d.msg).join("；") : msg;
    } catch { /* 保留默认文案 */ }
    throw new Error(msg);
  }
  return r.json() as Promise<T>;
}

const j = (body: unknown) => ({ method: "POST", body: JSON.stringify(body) });

export const api = {
  status: () => req<StatusPayload>("/api/status"),

  trips: (user = "demo_user") => req<{ trips: TripBrief[] }>(`/api/trips?user_id=${encodeURIComponent(user)}`),
  createTrip: (user: string, params?: Partial<Params>) =>
    req<{ trip_id: string; state: TripState }>(`/api/trips?user_id=${encodeURIComponent(user)}`, j(params ?? {})),
  deleteTrip: (tripId: string, force = false) =>
    req<{ deleted: boolean }>(`/api/trips/${tripId}${force ? "?force=true" : ""}`, { method: "DELETE" }),
  renameTrip: (tripId: string, title: string) =>
    req<{ trip_id: string; title: string; label: string }>(`/api/trips/${tripId}`, { method: "PATCH", body: JSON.stringify({ title }) }),
  state: (tripId: string) => req<TripState>(`/api/trips/${tripId}`),

  importText: (tripId: string, text: string) => req<{ items: NoteItem[]; state: TripState }>(`/api/trips/${tripId}/import`, j({ text })),
  importDemo: (tripId: string) => req<{ items: NoteItem[]; state: TripState }>(`/api/trips/${tripId}/demo`, { method: "POST" }),
  importManual: (tripId: string, text: string, title: string, files: File[]) => {
    const fd = new FormData();
    fd.append("text", text);
    fd.append("title", title);
    files.forEach((f) => fd.append("files", f));
    return req<{ items: NoteItem[]; state: TripState }>(`/api/trips/${tripId}/manual`, { method: "POST", body: fd });
  },
  supplement: (tripId: string, noteKey: string, text: string, files: File[]) => {
    const fd = new FormData();
    fd.append("text", text);
    files.forEach((f) => fd.append("files", f));
    return req<{ items: NoteItem[]; state: TripState }>(`/api/trips/${tripId}/notes/${noteKey}/supplement`, { method: "POST", body: fd });
  },

  priority: (tripId: string, body: { priority: Priority; place_ids?: string[]; city?: string; category?: string; only_unset?: boolean }) =>
    req<{ changed: number; state: TripState }>(`/api/trips/${tripId}/priority`, j(body)),
  branch: (tripId: string, placeId: string, poiId: string) =>
    req<{ state: TripState }>(`/api/trips/${tripId}/places/${placeId}/branch`, j({ poi_id: poiId })),
  addPlace: (tripId: string, body: { name: string; city: string; category: string }) =>
    req<{ state: TripState }>(`/api/trips/${tripId}/places`, j(body)),

  saveParams: (tripId: string, body: Partial<Params>) =>
    req<{ state: TripState }>(`/api/trips/${tripId}/params`, { method: "PUT", body: JSON.stringify(body) }),
  addRequirement: (tripId: string, text: string, today?: string) =>
    req<{ outcome?: { status?: string; message?: string }; state: TripState }>(`/api/trips/${tripId}/requirements`, j({ text, today })),
  revokeRequirement: (tripId: string, reqId: string) =>
    req<{ state: TripState }>(`/api/trips/${tripId}/requirements/${reqId}`, { method: "DELETE" }),
  confirmRequirement: (tripId: string, reqId: string, accept: boolean) =>
    req<{ message: string; state: TripState }>(`/api/trips/${tripId}/requirements/${reqId}/confirm`, j({ accept })),

  recommend: (tripId: string, today?: string) =>
    req<{ outcome?: { message?: string }; city_options?: CityOption[]; state: TripState }>(`/api/trips/${tripId}/recommend`, j({ today })),
  plan: (tripId: string, city: string, today?: string) =>
    req<{ outcome?: { message?: string }; state: TripState }>(`/api/trips/${tripId}/plan`, j({ city, today })),
  fillUnset: (tripId: string, today?: string) =>
    req<{ outcome?: { message?: string }; filled?: number; state: TripState }>(`/api/trips/${tripId}/fill_unset`, j({ today })),
  choose: (tripId: string, city: string) =>
    req<{ outcome?: { message?: string }; state: TripState }>(`/api/trips/${tripId}/choose`, j({ city })),
  confirm: (tripId: string, ack = false) =>
    req<{ outcome?: { status?: string; message?: string }; state: TripState }>(`/api/trips/${tripId}/confirm`,
      { method: "POST", body: JSON.stringify({ ack }) }),
  reject: (tripId: string) => req<{ outcome?: { status?: string; message?: string }; state: TripState }>(`/api/trips/${tripId}/reject`, { method: "POST" }),
  feedback: (tripId: string, text: string, today?: string) =>
    req<{ outcome?: { status?: string; message?: string }; state: TripState }>(`/api/trips/${tripId}/feedback`, j({ text, today })),

  hotels: (tripId: string) => req<{ hotels: { place_id: string; name: string; rating?: number | null; nightly_price?: number | null; price_status: string }[] }>(`/api/trips/${tripId}/hotels`),
  quote: (tripId: string, poiId: string, date: string, price: number) =>
    req<{ state: TripState }>(`/api/trips/${tripId}/hotels/quote`, j({ poi_id: poiId, date, price })),
  wendao: (tripId: string, area: string, budget?: number | null) =>
    req<{ ok: boolean; error?: string; hotels?: { name: string; price?: number | null; distance?: string; url?: string }[]; checkin?: string; markdown?: string }>(`/api/trips/${tripId}/hotels/wendao`, j({ area, budget })),
  wendaoImport: (tripId: string, hotels: unknown[]) =>
    req<{ imported: { name: string; price?: number | null }[]; unmatched: string[]; state: TripState }>(`/api/trips/${tripId}/hotels/import`, j({ hotels })),
  hotelAuto: (tripId: string, body: { area?: string; budget?: number | null } = {}) =>
    req<{
      ok: boolean; price?: number | null; source?: string; error?: string; note?: string; nights?: string[];
      imported: { name: string; price?: number | null; nights?: string[]; url?: string }[];
      unmatched: string[]; hotels: { name: string; price?: number | null; distance?: string; url?: string }[];
      needs_replan: boolean; checkin?: string; checkout?: string; state: TripState;
    }>(`/api/trips/${tripId}/hotels/auto`, j(body)),
  chooseHotel: (tripId: string, poiId: string, today?: string) =>
    req<{ outcome?: { message?: string }; state: TripState }>(`/api/trips/${tripId}/hotels/choose`, j({ poi_id: poiId, today })),
  quoteText: (tripId: string, text: string) =>
    req<{ done: { name: string; date: string; price: number }[]; bad: string[]; state: TripState }>(`/api/trips/${tripId}/hotels/quote-text`, j({ text })),

  packed: (tripId: string, items: string[]) => req<{ saved: boolean }>(`/api/trips/${tripId}/packed`, j({ items })),
  nightly: (tripId: string, today: string, event = "none", placeId?: string) =>
    req<{ result: { status: string; message?: string }; checks: { item: string; result: string; status: string; source: string; changed: boolean }[]; target_date: string; simulated: boolean }>(
      `/api/trips/${tripId}/nightly`, j({ today, event, place_id: placeId })),
};

export type { Requirement, Itinerary };

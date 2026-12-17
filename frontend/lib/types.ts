// 与 FastAPI 返回结构一一对应（后端已把坐标转成 WGS-84，地图可直接用）

export type Priority = "unset" | "must" | "optional" | "skip";

export interface TripBrief {
  trip_id: string;
  city?: string | null;
  start_date?: string | null;
  end_date?: string | null;
  people: number;
  budget?: number | null;
  title?: string;
  label: string;
  has_itinerary: boolean;
  has_content?: boolean;
}

export interface Params {
  origin: string;
  start_date?: string | null;
  end_date?: string | null;
  people: number;
  budget_total?: number | null;
  arrive_time?: string | null;
  return_time?: string | null;
  dates: string[];
}

export interface Evidence { source: string; quote: string; verified: boolean; image_index?: number }
export interface PlaceSource { note_key: string; note_title?: string | null; evidence: Evidence[] }
export interface Dish { name: string; price_hint?: string | null }
export interface PoiCandidate { poi_id: string; name: string; district?: string; address?: string }
export interface Poi { poi_id: string; name: string; provider?: string; address?: string; district?: string; lat?: number; lng?: number }

export interface Place {
  place_id: string;
  name: string;
  branch?: string | null;
  city?: string | null;
  category: string;
  priority: Priority;
  match_status: string;         // matched | ambiguous | unmatched | user_selected | not_tried
  match_note?: string;
  poi?: Poi | null;
  poi_candidates: PoiCandidate[];
  dishes: Dish[];
  price_hints: string[];
  conditions: string[];
  uncertain: string[];
  not_recommended: boolean;
  sources: PlaceSource[];
}

export interface NoteItem {
  note_key: string;
  title: string;
  source_url: string;
  status: string;
  status_text: string;
  reason: string;
  body: string;
  body_chars: number;
  published_at?: string | null;
  images: { index: number; url: string; status: string }[];
  images_total: number;
  ocr_ok: number;
  ocr_text: string;
  /** 演示样本（自编合成笔记）：前端必须标出来，不能当成真实导入 */
  is_demo?: boolean;
}

export interface Transit {
  minutes: number;
  distance_m: number;
  mode: "walk" | "transit" | "taxi" | "none";
  basis: string;
  source: string;
  path: number[][];             // [[lat,lng], ...] WGS-84；空 = 只有直线估算
}

export interface Booking { required?: boolean | null; status: string; slot_start?: string | null; slot_end?: string | null; note?: string }

export interface ItItem {
  item_id: string;
  kind: string;                 // arrive | visit | meal | hotel | depart | rest | move ...
  place_id?: string | null;
  name: string;
  category?: string | null;
  start: string;
  end: string;
  lat?: number | null;
  lng?: number | null;
  indoor?: boolean | null;
  cost: number;
  cost_status: string;
  transit_from_prev: Transit;
  booking: Booking;
  open_time?: string | null;
  close_time?: string | null;
  hours_status: string;
  notes: string[];
  locked: boolean;
  completed: boolean;
}

export interface Day {
  date: string;
  items: ItItem[];
  weather?: Record<string, unknown> | null;
  clothing: string[];
  tips: string[];
  travel_min: number;
  travel_share: number;
}

export interface HotelChoice {
  place_id: string;
  name: string;
  lat: number;
  lng: number;
  rating?: number | null;
  nightly_price?: number | null;
  price_status: string;
  price_by_date?: Record<string, number>;
  quote_note?: string;
  reason?: string;
  laundry?: string;
  laundry_note?: string;
  source?: string;
}

export interface Cost {
  intercity: number; hotel: number; tickets: number; meals: number; local_transport: number; total: number;
  people: number; notes: string[];
}

export interface Violation { code: string; severity: "hard" | "soft" | "unknown"; message: string; date?: string | null }
export interface Unscheduled { place_id?: string | null; name: string; priority?: string; reason: string }

export interface Itinerary {
  version: number;
  city: string;
  start_date: string;
  end_date: string;
  days: Day[];
  hotel?: HotelChoice | null;
  cost: Cost;
  violations: Violation[];
  unscheduled: Unscheduled[];
  packing: string[];
  clothing_notes: string[];
  metrics?: Record<string, number>;
  change_reason?: string;
}

export interface Requirement {
  req_id: string;
  kind: string;
  kind_label: string;
  content: string;
  scope: string;
  scope_label: string;
  strength: "hard" | "soft";
  source: string;
  confirm_status: string;
  created_at: string;
}

export interface CityOption {
  city: string;
  rank: number;
  best?: boolean;
  recommendation?: string;
  feasible: boolean;
  score?: number;
  must_scheduled: number;
  must_total: number;
  favorites_scheduled: number;
  favorites_total: number;
  roundtrip_hours?: number | null;
  est_total_cost?: number | null;
  reasons: string[];
  weather_summary?: string;
  weather_status?: string;
  dropped: { name: string; reason: string }[];
  booking_alerts: string[];
  risks: string[];
  unknowns: string[];
}

export interface Pending {
  kind: "select_city" | "confirm_plan" | string;
  draft_id?: string;
  message?: string;
  options?: CityOption[];
}

export interface Changes {
  changes: { change: string; name: string; before?: string; after?: string; reason?: string }[];
  summary: string;
  kept_count: number;
  cost_before: number;
  cost_after: number;
}

export interface ReqChange {
  op: string;
  verb: string;
  kind: string;
  kind_label: string;
  scope_label: string;
  strength: string;
  content: string;
}

export interface Draft {
  draft_id: string;
  base_version: number;
  reason: string;
  origin: string;
  itinerary: Itinerary;
  changes?: Changes | null;
  req_changes?: ReqChange[];
}

export interface TripState {
  trip: { trip_id: string; user_id: string; city?: string | null; created_at?: string };
  params: Params;
  places: Place[];
  notes: NoteItem[];
  pending: Pending | null;
  city_options?: CityOption[];
  draft: Draft | null;
  itinerary: Itinerary | null;
  version: number;
  versions: { version: number; created_at: string; change_reason: string }[];
  requirements: Requirement[];
  pending_requirements: Requirement[];
  agent?: { mode?: string; verdict?: string; rounds?: number; real_model?: boolean; notes?: string[] } | null;
  scheduled_events: { event_key: string; check_date: string; target_date: string; trigger: string; status: string }[];
  counts: { places: number; notes: number; must: number; unset: number; ambiguous: number };
}

export interface Engine { key: string; label: string; value: string; real: boolean }
export interface StatusPayload { engines: Engine[]; real_count: number; total: number; wendao: boolean; today: string }

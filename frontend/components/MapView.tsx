"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import L from "leaflet";
import { MapContainer, Marker, Polyline, Popup, TileLayer, useMap } from "react-leaflet";
import type { Day, HotelChoice, ItItem } from "@/lib/types";

type Point = { id: string; lat: number; lng: number; label: string; kind: string; time: string };

const KIND_CLASS: Record<string, string> = { visit: "visit", meal: "meal", hotel: "hotel", transport: "transport" };

function pinIcon(n: number, kind: string, active: boolean) {
  return L.divIcon({
    className: "",
    html: `<div class="pin ${KIND_CLASS[kind] ?? "visit"} ${active ? "active" : ""}">${n}</div>`,
    iconSize: [30, 30],
    iconAnchor: [15, 15],
    popupAnchor: [0, -16],
  });
}

type LatLng = [number, number];

function Fit({ points, activeId, focus }: { points: Point[]; activeId?: string | null; focus?: LatLng[] | null }) {
  const map = useMap();
  const last = useRef("");
  const first = useRef(true);
  useEffect(() => {
    const key = points.map((p) => p.id).join(",") + (activeId ?? "") + (focus?.length ?? 0);
    if (!points.length || key === last.current) return;
    last.current = key;

    // 有“从上一个点走到这个点”的路段时，把整段框进视野，动画才看得见起终点
    if (focus && focus.length > 1) {
      const b = L.latLngBounds(focus as [number, number][]);
      map.flyToBounds(b, { padding: [56, 56], maxZoom: 15, duration: 0.5 });
      return;
    }
    const target = activeId ? points.find((p) => p.id === activeId) : null;
    if (target) {
      map.flyTo([target.lat, target.lng], Math.max(map.getZoom(), 14), { duration: 0.6 });
      return;
    }
    const bounds = L.latLngBounds(points.map((p) => [p.lat, p.lng] as [number, number]));
    if (first.current) {
      first.current = false;
      map.fitBounds(bounds, { padding: [42, 42], maxZoom: 14, animate: false });
      return;
    }
    // 换天 / 换地点时平滑过去，而不是“啪”一下跳过去
    map.flyToBounds(bounds, { padding: [42, 42], maxZoom: 14, duration: 0.7 });
  }, [map, points, activeId, focus]);
  return null;
}

export default function MapView({ day, hotel, activeId, onPick }: {
  day: Day | null;
  hotel?: HotelChoice | null;
  activeId?: string | null;
  onPick?: (id: string) => void;
}) {
  const items: ItItem[] = day?.items ?? [];

  const points = useMemo<Point[]>(() => {
    const out: Point[] = [];
    items.forEach((it, i) => {
      if (it.lat == null || it.lng == null) return;
      out.push({ id: it.item_id, lat: it.lat, lng: it.lng, label: it.name, kind: it.kind, time: `${it.start}–${it.end}` });
      void i;
    });
    if (hotel && !out.some((p) => p.id === hotel.place_id)) {
      out.push({ id: hotel.place_id, lat: hotel.lat, lng: hotel.lng, label: hotel.name, kind: "hotel", time: "住宿" });
    }
    return out;
  }, [items, hotel]);

  const center: [number, number] = points.length ? [points[0].lat, points[0].lng] : [40.09, 113.3];

  // 路线：起点取“上一个有坐标的地点”。像「午餐（就近自行安排）」这种没指定餐厅的项没有坐标，
  // 但它本来就不移动（就地吃），所以不该把路线截断——直接从上一个真实地点连到下一个。
  const legs = useMemo(() => {
    const l: { key: string; pts: [number, number][]; routed: boolean }[] = [];
    let prev: { lat: number; lng: number } | null = null;
    items.forEach((it) => {
      if (it.lat == null || it.lng == null) return;
      if (prev) {
        const path = it.transit_from_prev?.path ?? [];
        l.push(path.length > 1
          ? { key: it.item_id, pts: path.map(([a, b]) => [a, b] as [number, number]), routed: true }
          : { key: it.item_id, pts: [[prev.lat, prev.lng], [it.lat, it.lng]] as [number, number][], routed: false });
      }
      prev = { lat: it.lat, lng: it.lng };
    });
    return l;
  }, [items]);

  // 当前高亮这一段路：从上一个地点到 activeId 这一段
  const activeLeg = useMemo(() => (activeId ? legs.find((l) => l.key === activeId) ?? null : null), [legs, activeId]);

  // 「演示路线」：按顺序把一天里的地点走一遍，地图跟着飞、路跟着亮
  const pickRef = useRef(onPick);
  pickRef.current = onPick;
  const seq = useMemo(
    () => items.filter((it) => it.lat != null && it.lng != null).map((it) => it.item_id),
    [items],
  );
  const [tour, setTour] = useState(false);
  useEffect(() => {
    if (!tour) return;
    if (seq.length < 2) { setTour(false); return; }
    let i = 0;
    pickRef.current?.(seq[0]);
    const timer = window.setInterval(() => {
      i += 1;
      if (i >= seq.length) { window.clearInterval(timer); setTour(false); return; }
      pickRef.current?.(seq[i]);
    }, 2200);
    return () => window.clearInterval(timer);
  }, [tour, seq]);

  return (
    <div className="relative h-full w-full">
      <MapContainer center={center} zoom={13} scrollWheelZoom className="h-full w-full rounded-2xl" zoomControl={false}>
        <TileLayer
          url="https://tile.openstreetmap.org/{z}/{x}/{y}.png"
          attribution='&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
          maxZoom={19}
        />
        {legs.map((leg) => (
          <Polyline key={leg.key} positions={leg.pts}
            pathOptions={leg.routed
              ? { color: "#2563eb", weight: leg.key === activeId ? 4 : 3, opacity: leg.key === activeId ? 0.75 : 0.5 }
              : { color: "#94a3b8", weight: 2.5, opacity: leg.key === activeId ? 1 : 0.8, dashArray: "5 7" }} />
        ))}
        {points.map((p, i) => (
          <Marker key={p.id} position={[p.lat, p.lng]} icon={pinIcon(i + 1, p.kind, p.id === activeId)}
            eventHandlers={{ click: () => onPick?.(p.id) }}>
            <Popup>
              <div className="text-[14px] font-semibold">{p.label}</div>
              <div className="text-[12px] text-slate-500">{p.time}</div>
            </Popup>
          </Marker>
        ))}
        <Fit points={points} activeId={activeId} focus={activeLeg?.pts ?? null} />
      </MapContainer>
      {seq.length > 1 && (
        <button type="button" onClick={() => setTour((v) => !v)}
          className={`absolute right-3 top-3 z-[1000] rounded-full px-3 py-1.5 text-[12px] font-semibold shadow-md transition ${
            tour ? "bg-rose-600 text-white" : "bg-white/95 text-slate-700 hover:bg-white"}`}>
          {tour ? "■ 停止演示" : "▶ 演示路线"}
        </button>
      )}
    </div>
  );
}

"""Streamlit 界面：围绕用户的六个任务组织。启动：streamlit run app.py

说明：st.session_state 只保存“当前选中的旅行”等界面状态；笔记、要求、行程、工作流进度都在 SQLite 里，
关掉页面或重启服务后可以继续。
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timedelta
from pathlib import Path

import streamlit as st

from travel_agent.config import get_settings
from travel_agent.ingest.pipeline import STATUS_TEXT, apply_ocr_edit
from travel_agent.memory.requirements import KIND_LABEL, PART_LABEL, SCOPE_LABEL
from travel_agent.models import ItineraryDiff, TripParams
from travel_agent.scheduler.nightly import inject_sim_event
from travel_agent.service import TripService
from travel_agent.ui.svg_map import render_day_svg

st.set_page_config(page_title="收藏变行程 · 个性化旅游 Agent", page_icon="🧭", layout="wide")
S = get_settings()
CAT_CN = {"attraction": "景点", "restaurant": "餐厅", "hotel": "酒店", "transport": "交通", "other": "其他"}
MATCH_CN = {"matched": "已匹配", "ambiguous": "待选择", "unmatched": "未找到", "user_selected": "已选择", "not_tried": "未匹配"}
PRIO_CN = {"must": "必去", "optional": "可选", "skip": "不去", "unset": "未定"}
FACT_CN = {"confirmed": "已核实", "unverified": "未核实", "demo": "演示数据", "estimated": "估算", "seasonal": "季节参考", "historical_hint": "笔记线索"}
CHANGE_CN = {"added": "➕ 新增", "removed": "➖ 移除", "moved": "🔁 调整时间", "modified": "✏️ 变化"}


@st.cache_resource
def service() -> TripService:
    return TripService()


svc = service()
ss = st.session_state


def save_uploads(trip_id: str, files) -> list[str]:
    d = S.data_dir / "uploads" / trip_id
    d.mkdir(parents=True, exist_ok=True)
    out = []
    for f in files or []:
        b = f.getvalue()
        p = d / f"{hashlib.sha256(b).hexdigest()[:16]}{Path(f.name).suffix or '.png'}"
        p.write_bytes(b)
        out.append(str(p))
    return out


def flash(msg: str, kind: str = "info") -> None:
    ss["flash"] = (kind, msg)


# ============================================================================ 侧栏
with st.sidebar:
    st.title("🧭 收藏变行程")
    user_id = st.text_input("用户名", value=ss.get("user_id", "demo_user"), help="长期偏好按用户名保存")
    ss["user_id"] = user_id
    trips = svc.store.list_trips(user_id=user_id)
    labels = {t["trip_id"]: (t.get("title") or f"{t.get('city') or '未定城市'} · {t['params'].start_date or '未定日期'}（{t['trip_id'][-4:]}）")
              for t in trips}
    if st.button("＋ 新建旅行", width="stretch"):
        ss["trip_id"] = svc.create_trip(user_id, TripParams(origin="北京"))
        st.rerun()
    if trips:
        ids = list(labels)
        cur = ss.get("trip_id") if ss.get("trip_id") in ids else ids[-1]
        ss["trip_id"] = st.selectbox("当前旅行", ids, index=ids.index(cur), format_func=labels.get)
        with st.expander("✏️ 管理当前旅行"):
            cur_title = next((t.get("title") or "" for t in trips if t["trip_id"] == ss["trip_id"]), "")
            new_title = st.text_input("旅行名称", value=cur_title, placeholder="留空则恢复“城市 · 日期”",
                                      key=f"rename_{ss['trip_id']}")
            if st.button("保存名称", width="stretch"):
                svc.store.update_trip(ss["trip_id"], title=new_title.strip() or None)
                flash("已改名。" if new_title.strip() else "已恢复默认名称。", "success")
                st.rerun()
            st.caption("删除后，这条旅行的地点、行程和已确认的要求都会一起删掉，不能撤销。")
            sure = st.checkbox("我确认要删除这条旅行", key=f"del_ok_{ss['trip_id']}")
            if st.button("删除这条旅行", width="stretch", disabled=not sure):
                did = ss["trip_id"]
                svc.store.delete_trip(did, force=True)
                ss.pop("trip_id", None)
                flash(f"已删除旅行 {labels.get(did, did)}。", "success")
                st.rerun()
    trip_id = ss.get("trip_id")
    st.divider()
    st.caption("当前数据来源")
    for k, v in S.mode_report().items():
        st.caption(f"{'🟢' if v.startswith('真实') or v.startswith('本地') else '🟡'} **{k}**：{v}")
    st.divider()
    sim_today = st.date_input("“今天”的日期", value=ss.get("today", date.today()),
                              help="用于演示：可以把“今天”设为旅行中的某一天。真实使用时保持为当天即可。")
    ss["today"] = sim_today
    TODAY = sim_today.isoformat()

if not trip_id:
    st.info("先在左侧新建一个旅行。")
    st.stop()

trip = svc.store.get_trip(trip_id)
params: TripParams = trip["params"]
pending = svc.pending(trip_id)
itin = svc.itinerary(trip_id)
ledger = svc.ledger(trip_id)

if "flash" in ss:
    kind, msg = ss.pop("flash")
    getattr(st, kind)(msg)

# 待确认的长期偏好候选
for r in ledger.pending():
    c1, c2, c3 = st.columns([6, 1, 1])
    c1.warning(f"要把“{r.content}”保存为长期偏好，以后的旅行也默认遵守吗？（目前只对本次旅行生效）")
    if c2.button("保存为长期", key=f"lt_y_{r.req_id}"):
        flash(ledger.confirm_pending(r.req_id, True), "success"); st.rerun()
    if c3.button("仅本次", key=f"lt_n_{r.req_id}"):
        flash(ledger.confirm_pending(r.req_id, False)); st.rerun()

if pending:
    st.info({"select_city": "⏳ 正在等你选择目的地（见「④ 选城市」）", "confirm_plan": "⏳ 有一份行程草案等你确认（见「⑤ 行程」）"}[pending["kind"]])

TAB_NAMES = ["① 导入笔记", "② 确认地点", "③ 出行条件", "④ 选城市", "⑤ 行程", "⑥ 修改与复核"]

st.markdown("""
<style>
  .block-container {padding-top: 2rem; max-width: 1180px;}
  .hero {border:1px solid rgba(120,140,180,.28); border-radius:18px; padding:20px 24px 18px;
         background:linear-gradient(120deg, rgba(56,120,255,.13), rgba(56,120,255,.02) 58%, rgba(255,150,80,.10));
         margin-bottom:16px;}
  .hero h1 {font-size:1.72rem; line-height:1.25; margin:0 0 6px 0;}
  .hero p {margin:0; opacity:.72; font-size:.93rem;}
  .chips {margin-top:12px; display:flex; gap:8px; flex-wrap:wrap;}
  .chips span {border:1px solid rgba(56,120,255,.35); color:#3b82f6; border-radius:999px;
               padding:2px 10px; font-size:.76rem; white-space:nowrap;}
  .chips span.on {background:rgba(56,120,255,.16); font-weight:600;}
  div[data-testid="stMetric"] {border:1px solid rgba(127,127,127,.18); border-radius:14px;
                               padding:10px 14px; background:rgba(127,127,127,.05);}
  .stButton > button, .stDownloadButton > button {border-radius:10px;}
  div[data-testid="stExpander"] details {border-radius:12px;}
  h3 {margin-top:1.2rem;}
</style>
""", unsafe_allow_html=True)


def _pending_index(p) -> int:
    if not p:
        return 0
    return 4 if p["kind"] == "select_city" else 5


_nav_now = st.session_state.get("nav") or TAB_NAMES[0]
st.markdown(
    '<div class="hero"><h1>🧭 把小红书收藏，变成能走的行程</h1>'
    '<p>只读你提供的公开笔记 → 识别地点并对照原文 → 比较候选城市 → 排出可执行行程 → 确认后按需调整；'
    '每晚 21:00 还会按目的地时间复核天气与营业状态。</p>'
    '<div class="chips">' + "".join(
        f'<span class="{"on" if n == _nav_now else ""}">{n}</span>' for n in TAB_NAMES) + "</div></div>",
    unsafe_allow_html=True)

_tab = st.query_params.get("tab", "")           # 可用 ?tab=5 直接打开某一步（方便演示与截图）
_first = TAB_NAMES[int(_tab) - 1] if _tab.isdigit() and 1 <= int(_tab) <= 6 else None
# key 让当前步骤记在 session_state 里：点按钮触发的重跑不会把用户弹回第①步
tabs = st.tabs(TAB_NAMES, key="nav", default=None if "nav" in st.session_state else _first)


# ============================================================================ ① 导入笔记
def show_import_results(results) -> None:
    for r in results:
        icon = {"success": "✅", "partial": "🟡", "manual": "📝"}.get(r.fetch_status, "❌")
        dup = "（之前已导入，未重复获取）" if r.duplicate else ""
        head = f"{icon} **{r.status_text}** {r.title or r.source_url or r.note_key}{dup}"
        if r.fetch_reason and r.fetch_status != "manual":
            head += f"\n\n原因：{r.fetch_reason}"
        ocr = f"图片 {r.images_ok}/{r.images_total} 张；文字识别：可用 {r.ocr_ok}，无文字 {r.ocr_no_text}，质量低 {r.ocr_low_quality}，失败 {r.ocr_failed}"
        ext = {"ok": f"提取到 {r.places_found} 个地点", "cached": f"已提取过（{r.places_found} 个地点）", "no_content": "没有可用文字",
               "llm_unavailable": "大模型不可用，未能提取", "failed": "提取失败", "skipped": "未提取"}[r.extraction]
        (st.warning if r.needs_user_input else st.success)(f"{head}\n\n{ocr}；{ext}。{r.extraction_note}")


with tabs[0]:
    st.subheader("粘贴小红书笔记链接或分享文案")
    st.caption("支持一次粘贴多条链接、短链接（xhslink.com）和带链接的分享文案。只读取你提供的公开笔记，不读取收藏夹；需要登录或已失效的笔记会如实提示，可以改为粘贴正文或上传截图。")
    text = st.text_area("链接 / 分享文案", height=110, placeholder="例如：62 某某发布了一篇小红书笔记，快来看吧！ https://www.xiaohongshu.com/explore/…… 复制本条信息，打开【小红书】App查看")
    c1, c2 = st.columns([1, 3])
    if c1.button("导入", type="primary", disabled=not text.strip()):
        with st.spinner("获取笔记、识别图片文字、提取地点…（首次运行需加载 OCR 模型）"):
            ss["last_import"] = svc.import_links(trip_id, text)
        if not ss["last_import"]:
            flash("没有在这段文字里找到链接。", "warning")
        st.rerun()
    if c2.button("载入演示笔记（自编合成样本，不是真实小红书内容）"):
        with st.spinner("处理演示笔记…"):
            ss["last_import"] = svc.import_demo(trip_id)
        st.rerun()
    if ss.get("last_import"):
        show_import_results(ss["last_import"])

    with st.expander("链接读不了？直接粘贴正文或上传截图"):
        mt = st.text_input("标题（可选）", key="m_title")
        mb = st.text_area("笔记正文", key="m_body", height=100)
        mf = st.file_uploader("笔记截图（可多张）", type=["png", "jpg", "jpeg", "webp"], accept_multiple_files=True, key="m_files")
        if st.button("提交正文/截图", disabled=not (mb.strip() or mf)):
            with st.spinner("识别并提取…"):
                ss["last_import"] = [svc.import_manual(trip_id, text=mb, title=mt, image_paths=save_uploads(trip_id, mf))]
            st.rerun()

    notes = svc.store.trip_notes(user_id, trip_id)
    if notes:
        st.divider()
        st.subheader(f"已导入 {len(notes)} 篇")
    for n in notes:
        with st.expander(f"{ {'success': '✅', 'partial': '🟡', 'manual': '📝'}.get(n.status, '❌') } {n.title or n.source_url or n.note_key}　·　{STATUS_TEXT.get(n.status, n.status)}"):
            if n.source_url:
                st.caption(f"原链接：{n.source_url}　获取时间：{n.fetched_at}" + (f"　发布时间：{n.published_at}" if n.published_at else ""))
            if n.reason:
                st.caption(f"说明：{n.reason}")
            if n.body:
                st.text(n.body[:1500])
            ocr_rows = {r["image_index"]: r for r in svc.store.get_ocr(user_id, n.note_key)}
            for im in n.images:
                a, b = st.columns([1, 2])
                if im.local_path and Path(im.local_path).exists():
                    a.image(im.local_path, caption=f"图片{im.index}", width="stretch")
                else:
                    a.error(f"图片{im.index} 未获取：{im.error or im.status}")
                row = ocr_rows.get(im.index)
                if row:
                    res = row["result"]
                    stt = {"ok": "识别成功", "no_text": "没有识别到文字", "low_quality": "识别质量低，请对照原图", "failed": "识别失败"}[res["status"]]
                    b.caption(f"{stt}　｜　{len(res['lines'])} 行，低置信 {res['low_confidence_lines']} 行"
                              + ("（识别分数只代表模型对字形的把握，不代表内容正确）" if res["lines"] else ""))
                    cur = row["edited_text"] if row["edited_text"] is not None else res["text"]
                    new = b.text_area(f"图片{im.index} 的文字（可修改）", value=cur, height=140, key=f"ocr_{n.note_key}_{im.index}",
                                      label_visibility="collapsed")
                    if new != cur and b.button("保存修改并重新提取", key=f"ocrb_{n.note_key}_{im.index}"):
                        r = apply_ocr_edit(svc.store, svc.hub(), user_id, trip_id, n.note_key, im.index, new)
                        ss["last_import"] = [r]
                        st.rerun()
            if n.status in ("gone", "login_required", "failed", "partial"):
                st.markdown("**补充这篇笔记的内容**")
                sb = st.text_area("正文", key=f"sup_t_{n.note_key}", height=80)
                sf = st.file_uploader("截图", type=["png", "jpg", "jpeg", "webp"], accept_multiple_files=True, key=f"sup_f_{n.note_key}")
                if st.button("补充", key=f"sup_b_{n.note_key}", disabled=not (sb.strip() or sf)):
                    ss["last_import"] = [svc.supplement(trip_id, n.note_key, text=sb, image_paths=save_uploads(trip_id, sf))]
                    st.rerun()

# ============================================================================ ② 确认地点
CAT_ORDER = ["attraction", "restaurant", "hotel", "transport", "other"]
CAT_ICON = {"attraction": "🏛️", "restaurant": "🍜", "hotel": "🏨", "transport": "🚄", "other": "📍"}


def place_row(p) -> None:
    """一个地点的卡片：名称与依据 | 地图匹配 / 分店选择 | 意愿。"""
    c1, c2, c3 = st.columns([4, 3, 3], vertical_alignment="center")
    title = f"**{p.name}**" + (f"（{p.branch}）" if p.branch else "") + f"　{CAT_CN[p.category]}"
    if p.not_recommended:
        title += "　⚠️ 笔记作者不推荐"
    c1.markdown(title)
    bits = []
    if p.dishes:
        bits.append("菜品：" + "、".join(d.name + (f"（{d.price_hint}）" if d.price_hint else "") for d in p.dishes))
    if p.price_hints:
        bits.append("价格线索：" + "；".join(p.price_hints))
    if p.conditions:
        bits.append("条件：" + "；".join(p.conditions))
    if bits:
        c1.caption("　".join(bits) + "　（均为笔记里的历史说法，出行前需复核）")
    if p.uncertain:
        c1.caption("❓ 待确认：" + "；".join(p.uncertain))
    if p.match_status == "ambiguous":
        opts = {c.poi_id: f"{c.name}（{c.district} {c.address}）" for c in p.poi_candidates}
        pick = c2.selectbox("选择分店", list(opts), format_func=opts.get, key=f"br_{p.place_id}", label_visibility="collapsed")
        if c2.button("确定这家", key=f"brb_{p.place_id}"):
            svc.select_branch(p.place_id, pick); st.rerun()
    else:
        c2.caption(f"{ {'matched': '📍', 'user_selected': '📍', 'unmatched': '❔'}.get(p.match_status, '') } {MATCH_CN[p.match_status]}"
                   + (f"：{p.poi.name}（{p.poi.provider}）" if p.poi else "") + (f"　{p.match_note}" if p.match_note else ""))
    order = ["unset", "must", "optional", "skip"]
    new = c3.radio("意愿", order, index=order.index(p.priority), format_func=PRIO_CN.get, horizontal=True, key=f"pr_{p.place_id}",
                   label_visibility="collapsed")
    if new != p.priority:
        svc.set_priority(p.place_id, new); st.rerun()
    with c1.expander(f"来源与原文依据（{len(p.sources)} 篇笔记）"):
        for s in p.sources:
            st.markdown(f"《{s.note_title or s.note_key}》")
            for e in s.evidence:
                where = {"title": "标题", "body": "正文"}.get(e.source, f"图片{e.image_index}")
                st.caption(f"{'✔️' if e.verified else '⚠️ 未在原文找到'} {where}：“{e.quote}”")


with tabs[1]:
    places = svc.places(trip_id)
    if not places:
        st.info("导入笔记后，这里会列出识别到的地点。")
    else:
        st.caption("笔记里推荐的地点不等于你想去的。请标出**必去 / 可选 / 不去**；有多家分店的请选一家。只有匹配到地图位置的地点才能排进行程。"
                   "不想逐个点，可以直接用每组右上角的批量按钮。")
        k1, k2, k3, k4 = st.columns(4)
        k1.metric("识别到地点", len(places))
        k2.metric("必去", sum(p.priority == "must" for p in places))
        k3.metric("还没标意愿", sum(p.priority == "unset" for p in places))
        k4.metric("待选分店", sum(p.match_status == "ambiguous" for p in places))
        unset = [p for p in places if p.priority == "unset" and p.match_status in ("matched", "user_selected")]
        if unset:
            u1, u2, u3 = st.columns([5, 2, 2])
            u1.info(f"还有 {len(unset)} 个已经找到地图位置的地点没标意愿，它们不会自动排进行程（其余 "
                    f"{sum(p.priority == 'unset' for p in places) - len(unset)} 个还没匹配到具体位置，先选分店/地址）。")
            if u2.button("全部未定的标为可选", width="stretch"):
                for p in unset:
                    svc.set_priority(p.place_id, "optional")
                st.rerun()
            if u3.button("只把景点标为可选", width="stretch"):
                for p in unset:
                    if p.category == "attraction":
                        svc.set_priority(p.place_id, "optional")
                st.rerun()
        if st.toggle("只看还没标意愿的", key="only_unset"):
            places = [p for p in places if p.priority == "unset"]
        amb = [p for p in places if p.match_status == "ambiguous"]
        if amb:
            st.warning(f"有 {len(amb)} 个地点需要你选择具体分店/位置。")
        for city in sorted({p.city or "城市未知" for p in places}):
            in_city = [x for x in places if (x.city or "城市未知") == city]
            st.markdown(f"### 📍 {city}")
            for cat in CAT_ORDER:
                group = [p for p in in_city if p.category == cat]
                if not group:
                    continue
                head, b1, b2, b3 = st.columns([5, 1.6, 1.6, 1.6], vertical_alignment="center")
                head.markdown(f"#### {CAT_ICON[cat]} {CAT_CN[cat]}　<span style='color:#888;font-size:0.8em'>{len(group)} 个</span>",
                              unsafe_allow_html=True)
                for col, val, label, suffix in ((b1, "must", "全部必去", "m"), (b2, "optional", "全部可选", "o"), (b3, "skip", "全部不去", "s")):
                    if col.button(label, key=f"bulk_{cat}_{suffix}_{city}", width="stretch"):
                        for p in group:
                            svc.set_priority(p.place_id, val)
                        st.rerun()
                for p in group:
                    place_row(p)
        with st.expander("手动添加地点"):
            a, b, c = st.columns(3)
            nm = a.text_input("名称", key="add_name")
            ct = b.text_input("城市", key="add_city")
            cat = c.selectbox("类型", ["attraction", "restaurant"], format_func=CAT_CN.get, key="add_cat")
            if st.button("添加", disabled=not (nm and ct)):
                p = svc.add_place(trip_id, nm, ct, cat)
                flash(f"已添加「{nm}」：{MATCH_CN[p.match_status]}。{p.match_note}"); st.rerun()

# ============================================================================ ③ 出行条件
with tabs[2]:
    st.subheader("这次怎么去")
    with st.form("params"):
        a, b, c, d = st.columns(4)
        origin = a.text_input("出发地", value=params.origin)
        sd = b.date_input("出发日期", value=date.fromisoformat(params.start_date) if params.start_date else date.today() + timedelta(days=7))
        ed = c.date_input("返程日期", value=date.fromisoformat(params.end_date) if params.end_date else date.today() + timedelta(days=8))
        people = d.number_input("人数", 1, 10, value=params.people)
        a2, b2, c2 = st.columns(3)
        budget = a2.number_input("总预算（元，0 表示不限）", 0, 100000, value=int(params.budget_total or 0), step=100)
        arr = b2.text_input("到达目的地的时间（HH:MM，可空）", value=params.arrive_time or "")
        ret = c2.text_input("返程出发时间（HH:MM，可空）", value=params.return_time or "")
        if st.form_submit_button("保存", type="primary"):
            if ed < sd:
                st.error("返程日期不能早于出发日期。")
            else:
                svc.set_params(trip_id, TripParams(origin=origin.strip(), start_date=sd.isoformat(), end_date=ed.isoformat(), people=int(people),
                                                   budget_total=float(budget) or None, arrive_time=arr.strip() or None, return_time=ret.strip() or None))
                flash("已保存出行条件。", "success"); st.rerun()

    st.subheader("你的要求")
    st.caption("直接用一句话说，例如：“我不吃辣”“酒店每晚不超过400元，今晚可以600元”“今天累了，少走点”“明天下午换室内”。")
    with st.form("req", clear_on_submit=True):
        q = st.text_input("新的要求", label_visibility="collapsed")
        if st.form_submit_button("提交要求") and q.strip():
            res = svc.feedback(trip_id, q, today=TODAY)
            ss["last_feedback"] = res["outcome"].get("message", "")
            st.rerun()
    if ss.get("last_feedback"):
        st.info(ss["last_feedback"])
    reqs = ledger.active()
    if not reqs:
        st.caption("还没有要求。")
    for r in reqs:
        where = SCOPE_LABEL[r.scope] if r.scope in ("long_term", "trip") else f"{r.scope_date} {PART_LABEL.get(r.scope_part, '')}"
        a, b = st.columns([8, 1])
        a.markdown(f"`{where}` **{KIND_LABEL.get(r.kind, r.kind)}**　{r.content}　"
                   f"<span style='color:#888'>{'硬性' if r.strength == 'hard' else '尽量'} · { {'user_explicit': '你明确说的', 'system_inferred': '系统推测', 'note_hint': '笔记线索'}[r.source] }"
                   f"{' · 无法由程序检查' if r.kind == 'other' else ''}</span>", unsafe_allow_html=True)
        if b.button("撤销", key=f"rv_{r.req_id}"):
            from travel_agent.models import ChangeOp
            ledger.apply([ChangeOp(op="revoke", kind=r.kind, content=f"撤销：{r.content}", target_req_id=r.req_id, scope=r.scope)], "界面撤销")
            flash("已撤销。如需据此调整行程，请在「⑥ 修改与复核」点击重新检查。"); st.rerun()

# ============================================================================ ④ 选城市
with tabs[3]:
    cities = sorted({p.city for p in svc.places(trip_id) if p.city})
    ready = bool(params.start_date and params.end_date)
    if not ready:
        st.info("先在「③ 出行条件」里填写日期。")
    a, b = st.columns(2)
    with a:
        st.subheader("还没想好去哪")
        st.caption("按“这次条件下重点收藏能兑现多少”比较，而不是按收藏数量。")
        if st.button("比较候选城市", type="primary", disabled=not (ready and cities)):
            with st.spinner("查询交通与天气、粗排行程…"):
                svc.recommend(trip_id, today=TODAY)
            st.rerun()
    with b:
        st.subheader("已经定了城市")
        direct = st.selectbox("目的地", cities or ["（先导入笔记）"], label_visibility="collapsed")
        if st.button("直接规划这座城市", disabled=not (ready and cities)):
            with st.spinner("排程并校验…"):
                svc.plan_city(trip_id, direct, today=TODAY)
            ss["nav"] = TAB_NAMES[4]
            flash("已生成行程草案，请查看并确认。", "success"); st.rerun()
    if pending and pending["kind"] == "select_city":
        st.divider()
        for o in pending["options"]:
            with st.container(border=True):
                h, btn = st.columns([5, 1])
                tag = "✅ 推荐" if o["rank"] == 1 and o["feasible"] else ("可行" if o["feasible"] else "⚠️ 有硬伤")
                h.markdown(f"### {o['city']}　{tag}")
                if btn.button(f"去{o['city']}", key=f"city_{o['city']}", type="primary" if o["rank"] == 1 else "secondary"):
                    with st.spinner("生成详细行程…"):
                        svc.choose_city(trip_id, o["city"])
                    ss["nav"] = TAB_NAMES[4]          # 直接切到「⑤ 行程」，不用自己再点一次
                    flash("已生成行程草案，请查看并确认。", "success"); st.rerun()
                m1, m2, m3, m4 = st.columns(4)
                m1.metric("必去能安排", f"{o['must_scheduled']}/{o['must_total']}")
                m2.metric("收藏能安排", f"{o['favorites_scheduled']}/{o['favorites_total']}")
                m3.metric("往返耗时", f"{o['roundtrip_hours']} 小时" if o["roundtrip_hours"] is not None else "未知")
                m4.metric("预计总花费", f"{o['est_total_cost']:.0f} 元" if o["est_total_cost"] is not None else "未知")
                for r in o["reasons"]:
                    st.markdown(f"- {r}")
                if o["weather_summary"]:
                    st.markdown(f"- 天气：{o['weather_summary']}（{FACT_CN.get(o['weather_status'], o['weather_status'])}）")
                if o["dropped"]:
                    st.markdown("- 排不进去：" + "；".join(f"{u['name']}（{u['reason']}）" for u in o["dropped"][:4]))
                for r in o["booking_alerts"][:3]:
                    st.caption(f"📌 需预约：{r}")
                for r in o["risks"]:
                    st.caption(f"⚠️ {r}")
                for r in o["unknowns"]:
                    st.caption(f"❓ {r}")


# ============================================================================ ⑤ 行程
def show_diff(diff_json: str | None) -> None:
    if not diff_json:
        return
    df = ItineraryDiff.model_validate_json(diff_json)
    if not df.changes:
        return
    st.markdown("#### 改了什么、为什么")
    if df.scope_note:
        st.caption(df.scope_note)
    st.caption(df.summary)
    for c in df.changes:
        when = f"{c.before or ''}{' → ' if c.before and c.after else ''}{c.after or ''}"
        st.markdown(f"- {CHANGE_CN[c.change]} **{c.name}**　{when}　<span style='color:#888'>{c.reason}</span>", unsafe_allow_html=True)


def show_itinerary(it, editable: bool) -> None:
    c = it.cost
    m = st.columns(6)
    for col, (k, v) in zip(m, [("预计总花费", c.total), ("城际交通", c.intercity), ("住宿", c.hotel), ("门票", c.tickets), ("餐饮", c.meals), ("市内交通", c.local_transport)]):
        col.metric(k, f"{v:.0f} 元")
    st.caption(f"{c.people} 人合计。" + "；".join(c.notes))
    hard = [v for v in it.violations if v.severity == "hard"]
    soft = [v for v in it.violations if v.severity == "soft"]
    unk = [v for v in it.violations if v.severity == "unknown"]
    if hard:
        st.error("**存在冲突：**\n" + "\n".join(f"- {v.message}" for v in hard))
    else:
        st.success("程序检查：没有发现时间、预算、预约、返程等硬性冲突。" + (f"另有 {len(unk)} 项信息未核实（见下）。" if unk else ""))
    if it.hotel:
        h = it.hotel
        st.markdown(f"**🏨 住宿建议：{h.name}**　{h.nightly_price:.0f} 元/晚（{FACT_CN.get(h.price_status, h.price_status)}）" if h.nightly_price is not None
                    else f"**🏨 住宿建议：{h.name}**　房价未知")
        st.caption(f"{h.reason}　｜　洗衣：{h.laundry_note}　｜　来源：{h.source}"
                   + (f"　｜　评分 {h.rating}" if h.rating else "") + (f"　｜　{h.quote_note}" if h.quote_note else ""))
        if editable:
            cands = svc.hotel_candidates(trip_id)
            nights = [d.date for d in it.days][:-1]
            if cands and nights:
                with st.expander("登记酒店报价（影响预算与酒店比较）"):
                    st.caption("系统不代订、也不抓取第三方价格页。请把你查到的某一晚价格登记进来，来源与登记时间会一并保存；登记后在「修改与复核」里重新检查行程即可生效。")
                    a1, b1, c1, d1 = st.columns([4, 2, 2, 2])
                    names = {x.place_id: f"{x.name}（{('评分 ' + str(x.rating)) if x.rating else '无评分'}）" for x in cands}
                    pick = a1.selectbox("酒店", list(names), format_func=names.get, key=f"q_h_{it.version}")
                    day = b1.selectbox("入住日期", nights, key=f"q_d_{it.version}")
                    price = c1.number_input("每晚价格（元）", 0, 20000, 0, step=10, key=f"q_p_{it.version}")
                    if d1.button("登记", key=f"q_b_{it.version}") and price:
                        svc.set_hotel_quote(trip_id, pick, day, float(price))
                        flash(f"已登记：{names[pick]} {day} {price:.0f} 元。请到「⑥ 修改与复核」重新检查行程以更新预算。", "success")
                        st.rerun()
                    if S.wendao_api_key:
                        st.markdown("**或从携程问道查询酒店与最低价**（会按本次入住日期查询，结果标为“最低价”，下单前仍需到携程确认）")
                        wa, wb = st.columns([4, 2])
                        area = wa.text_input("区域/关键词（可空，如 古城附近）", key=f"wd_a_{it.version}")
                        bud = wb.number_input("每晚预算（0=不限）", 0, 20000, 0, step=100, key=f"wd_b_{it.version}")
                        if st.button("查询酒店与最低价", key=f"wd_q_{it.version}"):
                            with st.spinner("正在查询携程问道…"):
                                ss["wendao_result"] = svc.wendao_hotels(trip_id, area, bud or None)
                            st.rerun()
                        res = ss.get("wendao_result")
                        if res:
                            if not res.get("ok"):
                                st.warning(res.get("error"))
                            else:
                                st.caption("下面是查询结果，**还没计入预算**。点「导入为候选并登记报价」后会自动重新排程，"
                                           "报价才会进入总花费和住宿推荐。")
                                st.dataframe([{"酒店": h["name"], "最低价/晚（元）": h["price"], "位置": h["distance"],
                                               "查询日期": f"{res['checkin']} 入住"} for h in res["hotels"]],
                                             width="stretch", hide_index=True)
                                if st.button("导入为候选并登记报价", key=f"wd_i_{it.version}", type="primary"):
                                    imported, unmatched = svc.wendao_import_hotels(trip_id, res["hotels"])
                                    msg = "已导入：" + "；".join(f"{x['name']} {x['price']:.0f} 元/晚" if x["price"] else x["name"] for x in imported)
                                    if unmatched:
                                        msg += "。地图上没找到、未导入：" + "、".join(unmatched)
                                    if imported and svc.pending(trip_id):
                                        with st.spinner("按新报价重新排程…"):
                                            svc.feedback(trip_id, "")      # 空反馈 = 按当前要求重新检查，让报价立刻进入预算与推荐
                                        msg += "。已重新排程，报价已生效。"
                                    flash(msg, "success")
                                    st.rerun()
                                with st.expander("查看携程问道的原始回答"):
                                    st.markdown(res["markdown"][:4000])
                        if st.button("查询当前建议酒店的报价", key=f"wd_c_{it.version}"):
                            r = svc.wendao_quote_current(trip_id)
                            flash((f"已登记：{r['price']:.0f} 元/晚（{ '、'.join(r['nights']) }）" if r.get("ok") else f"没有拿到报价：{r.get('error')}"),
                                  "success" if r.get("ok") else "warning")
                            st.rerun()
                    txt = st.text_area("或粘贴报价文字（每行一条，如：全季酒店 12-05 328元）", key=f"q_t_{it.version}", height=80)
                    if st.button("解析并登记", key=f"q_tb_{it.version}") and txt.strip():
                        done, bad = svc.parse_quote_text(trip_id, txt)
                        if done:
                            flash("已登记：" + "；".join(done) + (f"。看不懂的行：{'；'.join(bad)}" if bad else ""), "success")
                        else:
                            flash("没能从这段文字里识别出“酒店 + 日期 + 价格”，请改用上面的表单。", "warning")
                        st.rerun()
    for dp in it.days:
        w = dp.weather or {}
        wtxt = f"{w.get('condition', '天气未知')}　{w.get('temp_min')}~{w.get('temp_max')}℃" if w else "天气未知"
        st.markdown(f"### {dp.date}　{wtxt}")
        if w:
            st.caption(f"天气来源：{w.get('source', '')}〔{FACT_CN.get(w.get('status'), '未核实')}〕" + (f"　{w.get('note')}" if w.get("note") else ""))
        if dp.travel_min:
            st.caption(f"🚕 当天在路上的时间约 {dp.travel_min} 分钟（占当天 {dp.travel_share:.0%}）")
        for tip in getattr(dp, "tips", []):
            st.info(tip)
        left, right = st.columns([5, 6])
        with left:
            for x in dp.items:
                tr = x.transit_from_prev
                if tr.minutes:
                    est = "（按直线距离估算）" if tr.basis != "routed" else ""
                    st.caption(f"　　↓ { {'walk': '步行', 'taxi': '打车'}.get(tr.mode, '') } 约 {tr.minutes} 分钟 · {'直线' if est else ''}{tr.distance_m / 1000:.1f} km{est}")
                icon = {"visit": "📍", "meal": "🍜", "arrive": "🚄", "depart": "🚄", "hotel": "🏨"}[x.kind]
                badges = ""
                if x.booking.status == "reserved":
                    badges += " 🔒已预约"
                if x.completed:
                    badges += " ✔已完成"
                if x.indoor is True and x.kind == "visit":
                    badges += " 室内"
                st.markdown(f"**{x.start}–{x.end}**　{icon} {x.name}{badges}" + (f"　¥{x.cost:.0f}" if x.cost else ""))
                for nt in x.notes:
                    st.caption(f"　　{nt}")
                if x.booking.required and x.booking.status != "reserved":
                    st.caption(f"　　📌 需预约：{x.booking.rule}（规则来源：{FACT_CN.get(x.booking.rule_status, x.booking.rule_status)}；系统不代订）")
                    if editable and st.button("我已预约，锁定这个时段", key=f"bk_{it.version}_{x.item_id}"):
                        svc.mark_reserved(trip_id, x.item_id); st.rerun()
        with right:
            st.markdown(render_day_svg(dp, it.hotel), unsafe_allow_html=True)
            if dp.clothing:
                st.caption("👕 " + "；".join(dp.clothing))
    if it.packing or it.clothing_notes:
        st.markdown("### 🎒 衣物与行李")
        for p in it.packing:
            st.markdown(f"- {p}")
        for n in it.clothing_notes:
            st.caption(n)
    if it.unscheduled:
        st.markdown("### 没有排进去的地点")
        for u in it.unscheduled:
            st.markdown(f"- **{u.name}**（{PRIO_CN.get(u.priority, '')}）：{u.reason}")
    if soft:
        st.markdown("### 提醒")
        for v in soft:
            st.markdown(f"- {v.message}")
    if unk:
        with st.expander(f"待确认的信息（{len(unk)} 项）——未知不等于没问题"):
            for v in unk:
                st.markdown(f"- {v.message}")


with tabs[4]:
    if "confirm_result" in ss:
        kind, msg = ss.pop("confirm_result")
        getattr(st, kind)(msg)
    if pending and pending["kind"] == "confirm_plan":
        d = svc.store.get_draft(pending["draft_id"])
        st.subheader("📝 行程草案（尚未生效）")
        hard = d["itinerary"].hard_violations
        if hard:
            st.warning(f"还有 {len(hard)} 项要求没满足（多半是名额不够：比如必去餐厅比正餐时段多）")
            for v in hard[:4]:
                st.markdown(f"- {v.message}")
            st.caption("「仍要采用」会把这次取舍记下来：这些地点这次不排入，之后重排不再反复报同一冲突；"
                       "也可以返回「② 确认地点」把其中几个改成可选，或增加一天再排。")
        a, b, _ = st.columns([1, 1, 5])
        if a.button(f"仍要采用（{len(hard)} 项冲突）" if hard else "确认这份行程", type="primary"):
            try:
                res = svc.confirm(trip_id, ack_conflicts=bool(hard))
                ok = res["outcome"]["status"] == "saved"
                ss["confirm_result"] = ("success" if ok else "warning", res["outcome"]["message"])
            except Exception as e:  # 让失败原因停在当前页，而不是只有一个看不见的顶部提示
                ss["confirm_result"] = ("error", f"确认没有完成：{e}")
            st.rerun()
        if b.button("放弃草案"):
            try:
                res = svc.reject(trip_id)
                ss["confirm_result"] = ("info", res["outcome"]["message"])
            except Exception as e:
                ss["confirm_result"] = ("error", f"放弃没有完成：{e}")
            st.rerun()
        st.caption("想改？直接在「⑥ 修改与复核」里说，草案会按新要求重排。")
        show_diff(d["diff_json"])
        show_itinerary(d["itinerary"], editable=False)
        if itin:
            st.divider()
    if itin and not (pending and pending["kind"] == "confirm_plan"):
        st.subheader(f"✅ 正式行程 v{itin.version}　{itin.city}　{itin.start_date} ~ {itin.end_date}")
        show_itinerary(itin, editable=True)
        with st.expander("已带的衣物（旅行开始后，穿衣建议只基于这里登记的衣物）"):
            cur = (svc.store.get_profile(user_id).get("packed") or {}).get(trip_id, [])
            txt = st.text_input("用顿号或逗号分隔", value="、".join(cur), key="packed")
            if st.button("保存已带衣物"):
                svc.set_packed(trip_id, [x.strip() for x in txt.replace(",", "、").replace("，", "、").split("、") if x.strip()])
                flash("已保存。下次调整行程时会据此给出穿衣建议。"); st.rerun()
        versions = svc.store.list_versions(trip_id)
        if len(versions) > 1:
            with st.expander(f"历史版本（共 {len(versions)} 个）"):
                for v in reversed(versions):
                    st.markdown(f"**v{v['version']}**　{v['created_at']}　{v['change_reason'] or ''}")
                    show_diff(v["diff_json"])
    if not itin and not pending:
        st.info("还没有行程。请先在「④ 选城市」比较城市或直接规划。")

# ============================================================================ ⑥ 修改与复核
with tabs[5]:
    st.subheader("想怎么改，直接说")
    st.caption("只说要改的部分即可，之前的要求（饮食、预算、返程、已预约的安排）会保留。修改先生成草案，确认后才替换正式行程。")
    with st.form("fb", clear_on_submit=True):
        fb = st.text_input("例如：明天下午换室内 / 今天累了少走点 / 取消今晚的酒店例外", label_visibility="collapsed")
        if st.form_submit_button("提交修改", type="primary") and fb.strip():
            with st.spinner("更新要求、定位受影响的安排、重排并复检…"):
                res = svc.feedback(trip_id, fb, today=TODAY)
            ss["last_change"] = res["outcome"]
            st.rerun()
    if st.button("按当前要求重新检查行程", disabled=itin is None or bool(pending)):
        res = svc.send(trip_id, {"type": "feedback", "text": "", "today": TODAY})
        ss["last_change"] = res["outcome"]; st.rerun()
    if ss.get("last_change"):
        oc = ss["last_change"]
        box = {"awaiting_confirm": st.info, "no_change": st.success, "conflict": st.error, "need_clarification": st.warning}.get(oc.get("status"), st.info)
        box(oc.get("message", ""))
        if oc.get("status") == "awaiting_confirm":
            st.caption("→ 到「⑤ 行程」查看完整草案并确认。")

    st.divider()
    st.subheader("每晚 21:00 复核次日行程")
    st.caption("真实运行时由独立的调度进程按**目的地当地时间**每晚 21:00 触发（`python -m travel_agent.scheduler.nightly`），不依赖这个页面。"
               "下面的按钮用**同一套业务逻辑**立即执行一次，属于**模拟触发**，仅用于演示。")
    if itin is None:
        st.info("确认行程后才能复核。")
    else:
        days = [d.date for d in itin.days]
        eve_options = [(date.fromisoformat(d) - timedelta(days=1)).isoformat() for d in days]
        a, b, c = st.columns(3)
        eve = a.selectbox("模拟哪一晚的 21:00", eve_options, format_func=lambda x: f"{x} 晚（复核 {(date.fromisoformat(x) + timedelta(days=1)).isoformat()}）")
        target = (date.fromisoformat(eve) + timedelta(days=1)).isoformat()
        tgt_items = [x for dd, x in itin.all_items() if dd == target and x.place_id and x.kind in ("visit", "meal")]
        ev_kind = b.selectbox("同时注入一个模拟事件（可选）", ["none", "rain_morning", "venue_closed", "booking_cancelled"],
                              format_func={"none": "不注入（看真实/当前数据）", "rain_morning": "次日上午降水", "venue_closed": "某场馆临时关闭",
                                           "booking_cancelled": "某项预约被取消"}.get)
        who = None
        if ev_kind in ("venue_closed", "booking_cancelled") and tgt_items:
            who = c.selectbox("哪一项", tgt_items, format_func=lambda x: x.name)
        if st.button("▶ 模拟 21:00 检查", type="primary", disabled=bool(pending)):
            if ev_kind == "rain_morning":
                inject_sim_event(svc.store, "rain_morning", itin.city, target)
            elif ev_kind in ("venue_closed", "booking_cancelled") and who is not None:
                inject_sim_event(svc.store, ev_kind, itin.city, target, place_id=who.place_id)
            with st.spinner("刷新天气、营业、预约信息并检查…"):
                ss["last_check"] = svc.nightly_check(trip_id, now=datetime.fromisoformat(f"{eve}T21:00:00"), trigger="simulated")
            st.rerun()
        if pending:
            st.caption("有待确认的草案时不会执行复核（避免覆盖你正在处理的修改）。")
        if ss.get("last_check"):
            lc = ss["last_check"]
            st.markdown(f"**结果：** { {'done_no_change': '无需修改（已记录检查结果）', 'done_draft': '需要调整，已生成草案等待确认', 'duplicate': '这一晚已复核过，未重复执行', 'not_due': '当前不需要复核', 'deferred': '已顺延', 'failed': '失败，已记录', 'stale': '任务已过期', 'done_conflict': '发现冲突，需要你取舍'}.get(lc['status'], lc['status']) }")
            st.info(lc.get("message", ""))
            checks = (lc.get("outcome") or {}).get("checks") or []
            if checks:
                st.dataframe([{"检查项": c["item"], "结果": c["result"], "状态": FACT_CN.get(c["status"], c["status"]), "来源": c["source"],
                               "有变化": "是" if c["changed"] else ""} for c in checks], width="stretch", hide_index=True)
        ev = svc.store.scheduled_events(trip_id)
        if ev:
            with st.expander(f"复核记录（{len(ev)} 次）"):
                st.dataframe([{"复核日": e["check_date"], "检查的日期": e["target_date"], "触发方式": {"simulated": "模拟", "scheduled": "定时"}.get(e["trigger"], e["trigger"]),
                               "结果": e["status"], "尝试次数": e["attempts"], "基于版本": f"v{e['base_version']}"} for e in ev],
                             width="stretch", hide_index=True)

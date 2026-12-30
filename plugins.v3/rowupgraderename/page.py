"""Read-only MoviePilot detail page. The host renders text and local interactions."""
from datetime import datetime, timedelta, timezone

_CHINA = timezone(timedelta(hours=8))
_LABELS = {
    "missing": "未发现候选", "ambiguous": "候选无法唯一确认", "ready": "筛选完成",
    "not_sent": "尚未提交", "blocked": "提交已拦截", "attempted": "已尝试提交",
    "unknown": "结果未知", "declined": "MP 拒绝", "accepted": "MP 已受理",
    "pending": "MP 整理中", "done": "MP 整理完成", "failed": "MP 整理失败",
}
_REASONS = {
    "no_source": "尚未找到对应来源", "filtered": "已排除广告、样片或附件，没有可整理的正片",
    "multiple_features": "有多个正片候选，无法确认本次应整理哪一个，未提交",
    "single_feature": "确认唯一正片", "matched_set": "确认匹配的文件组",
    "read_only": "只查询已有记录，未发起整理", "eligible": "原票据和来源符合恢复条件",
    "single_retry": "使用原任务恢复一次", "no_clearance": "缺少安全重试依据",
    "previous_plan": "已有计划，只核对原任务", "prior_claim": "已有派发痕迹，禁止重复提交",
    "prior_history": "发现原来源的历史记录", "source_changed": "来源已变化，已停止",
    "expired": "已过派发有效期，只核对结果", "mp_call": "已调用 MP 原生整理",
    "mp_admission": "已确认 MP 受理记录", "in_queue": "已查到对应的在途任务",
    "no_proof": "没有足够的受理证据", "mp_declined": "MP 明确拒绝了本次提交",
    "no_submission": "未发起整理", "mp_unavailable": "无法确认 MP 执行结果",
    "history_match": "已核实对应来源和作品的整理记录", "history_failed": "MP 已记录整理失败",
    "history_mismatch": "整理记录与来源、作品或目标不符，待核对",
    "season_mismatch": "明确错季，不继续整理",
    "await_history": "等待对应的整理记录", "scope": "来源不符", "directory": "目录无法核对",
    "uncertain": "票据已过期或记录不完整", "rejected": "已有拒绝记录",
}

# PageRender has no shared v-model. Follow VTab's own accessible selection.
_STYLE = """
.row-mp-detail { max-width:720px; margin:auto; }
.row-mp-detail:has(.row-mp-history-tab[aria-selected=true]) .row-mp-queue,
.row-mp-detail:not(:has(.row-mp-history-tab[aria-selected=true])) .row-mp-history { display:none; }
.row-mp-detail .v-tab { flex:1 1 50%; min-width:0; max-width:none; min-height:48px; }
.row-mp-detail .v-expansion-panel-title { padding:12px 24px; gap:12px; line-height:1.5; }
.row-mp-detail .v-expansion-panel-text__wrapper { padding:12px 24px 24px; }
.row-mp-detail .v-expansion-panel + .v-expansion-panel { border-top:1px solid rgba(var(--v-border-color),var(--v-border-opacity)); }
.row-mp-detail .row-mp-summary { display:flex; align-items:center; gap:12px; min-width:0; flex:1; }
.row-mp-detail .row-mp-identity { display:grid; min-width:0; gap:4px; flex:1; overflow-wrap:anywhere; }
.row-mp-detail .row-mp-state { font-size:13px; font-weight:600; }
.row-mp-detail .row-mp-facts { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:12px; overflow-wrap:anywhere; }
.row-mp-detail .row-mp-facts dd { margin:4px 0 0; font-size:14px; }
.row-mp-detail .row-mp-events { padding-inline-start:12px; list-style:none; border-inline-start:1px solid rgba(var(--v-border-color),var(--v-border-opacity)); }
.row-mp-detail .row-mp-events li+li { margin-top:12px; }
.row-mp-detail .row-mp-events li { overflow-wrap:anywhere; }
@media(max-width:430px) {
 .row-mp-detail .v-expansion-panel-title,.row-mp-detail .v-expansion-panel-text__wrapper { padding-inline:12px; }
}
@media(max-width:359px) {
 .row-mp-detail .row-mp-summary { align-items:stretch; flex-direction:column; gap:4px; }
}
"""


def _node(component, *content, text=None, cls="", **props):
    if cls:
        props["class"] = cls
    return {"component": component, **({"props": props} if props else {}),
            **({"content": list(content)} if content else {}), **({"text": text} if text else {})}


def _time(at):
    return datetime.fromtimestamp(at, _CHINA).strftime("%Y-%m-%d %H:%M:%S")


def _summary(row):
    state = row["state"]
    if row["reason"] == "history_mismatch":
        return "结果未知"
    if state in ("done", "failed", "declined", "accepted"):
        return _LABELS[state]
    if state == "pending" and row["reason"] == "in_queue":
        return "MP 整理中"
    if row.get("accepted"):
        return "MP 已受理"
    if row.get("attempts") or row["reason"] in ("no_proof", "mp_unavailable"):
        return "结果未知"
    if row["mode"] == "observe":
        return "仅查询"
    return "尚未提交" if row.get("attempts") == 0 else "待确认"


def _event(row):
    label = _LABELS.get(row["state"], "待确认")
    if row["stage"] == "observe":
        label = "查询整理记录"
    elif row["stage"] == "retry":
        label = {"ready": "可安全重试", "blocked": "未重试", "attempted": "已发起重试"}.get(row["state"], "核对重试")
    notes = []
    if row["stage"] == "selection":
        notes.append(" · ".join(name + " " + ("未记录" if row.get(k) is None else str(row[k]))
                                for name, k in (("候选", "candidates"), ("排除", "excluded"), ("选中", "selected"))))
    notes.append(_REASONS.get(row["reason"], "原因待核对"))
    if row.get("completed") is not None and row.get("total") is not None:
        notes.append(f"已完成 {row['completed']} / {row['total']}")
    return _node("li", _node("div", _node("span", text=label),
                             _node("time", text=_time(row["time"]), cls="text-caption text-medium-emphasis"),
                             cls="d-flex flex-wrap align-baseline ga-2"),
                 _node("div", text="。".join(notes), cls="mt-1 text-medium-emphasis", style="font-size:13px"))


def _panel(row):
    events = row.get("events", [])
    work = ("电影" if row["kind"] == "movie" else "剧集") + " · TMDB " + row["tmdb_id"]
    title = row.get("title") or work
    if row.get("title") and row.get("year"):
        title += f"（{row['year']}）"
    state = _summary(row)
    color = {"MP 整理完成": "success", "MP 整理失败": "error", "MP 拒绝": "error",
             "结果未知": "warning", "MP 已受理": "primary", "MP 整理中": "primary"}.get(state, "medium-emphasis")
    identity = _node("span", _node("span", text=title, style="font-size:15px;font-weight:600"),
                     _node("span", text=row["trace_id"], cls="text-caption text-medium-emphasis"),
                     cls="row-mp-identity")
    header = _node("VExpansionPanelTitle", _node("span", identity,
                   _node("span", text=state, cls="row-mp-state text-" + color), cls="row-mp-summary"))
    attempts, accepted = row.get("attempts"), row.get("accepted")
    last = next((e for e in reversed(events) if e["reason"] == "mp_call"), None)
    recent = _time(last["time"]) if last else "无" if attempts == 0 else "未记录"
    receipt = (f"已确认 · {accepted} 项" if accepted else "无提交记录" if attempts == 0
               else "MP 未受理" if accepted == 0 else "未确认")
    # Two discs produce two MP calls but no retry. Use per-source counts.
    retries = row.get("retries")
    if last and attempts is not None:
        recent += f" · {attempts} 次"
    facts = [("最近提交尝试", recent), ("MP 受理证据", receipt),
             ("已重试", f"{retries} 次" if retries is not None else "未记录")]
    body = [_node("p", text=work, cls="text-caption text-medium-emphasis mb-3")] if title != work else []
    body.append(_node("dl", *(_node("div", _node("dt", text=k, cls="text-caption text-medium-emphasis"),
                                     _node("dd", text=v)) for k, v in facts), cls="row-mp-facts mb-4"))
    body.append(_node("ol", *map(_event, events), cls="row-mp-events", **{"aria-label": "执行时间线（北京时间）"}))
    return _node("VExpansionPanel", header, _node("VExpansionPanelText", *body))


def detail(groups):
    tabs = _node("VTabs", _node("VTab", text="任务队列", value="queue"),
                 _node("VTab", text="整理历史", value="history", cls="row-mp-history-tab"),
                 grow=True, mandatory="force", height=48, color="primary", **{"aria-label": "整理任务"})
    panes = []
    for key, name, empty in (("active", "queue", "暂无任务"), ("history", "history", "暂无整理历史")):
        rows = groups[key]
        content = (_node("VExpansionPanels", *map(_panel, rows), variant="accordion", flat=True)
                   if rows else _node("p", text=empty, cls="py-8 text-center text-medium-emphasis"))
        panes.append(_node("section", content, cls="row-mp-" + name, role="tabpanel"))
    return [_node("div", _node("style", text=_STYLE), tabs, *panes, cls="row-mp-detail")]

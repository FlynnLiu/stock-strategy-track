#!/usr/bin/env python3
"""题材追踪 · 静态页面构建器（纯标准库，自包含 HTML：内联 CSS + 原生 JS + 内联 SVG，零外部依赖）。

输入：update.py 生成的 bundle（或 data/latest_bundle.json）
输出：theme-track/index.html
"""
from __future__ import annotations

import copy
import html
import json
import math
from pathlib import Path

HERE = Path(__file__).resolve().parent


def esc(s) -> str:
    return html.escape("" if s is None else str(s), quote=True)


def cls_pct(x) -> str:
    if x is None:
        return "flat"
    try:
        xf = float(x)
    except Exception:  # noqa: BLE001
        return "flat"
    return "up" if xf > 0 else ("down" if xf < 0 else "flat")


def fmt_pct(x, digits: int = 2, sign: bool = True) -> str:
    if x is None:
        return "-"
    try:
        xf = float(x)
    except Exception:  # noqa: BLE001
        return "-"
    s = f"{xf:+.{digits}f}%" if sign else f"{xf:.{digits}f}%"
    return s


def pct_span(x, digits: int = 2) -> str:
    return f'<span class="{cls_pct(x)}">{esc(fmt_pct(x, digits))}</span>'


def badge(text: str, bg: str, color: str, border: str | None = None) -> str:
    b = f"1px solid {border}" if border else "none"
    return f'<span style="display:inline-block;padding:1px 7px;border-radius:4px;font-size:12px;line-height:1.6;background:{bg};color:{color};border:{b};white-space:nowrap">{esc(text)}</span>'


STAGE_BADGE = {
    "L1启动确认": ("#ffedd5", "#c2410c", "#fdba74"),
    "L0预埋观察": ("#dbeafe", "#1d4ed8", "#93c5fd"),
    "L2趋势跟踪": ("#dcfce7", "#15803d", "#86efac"),
    "高位拥挤观望": ("#f3e8ff", "#7e22ce", "#d8b4fe"),
    "观察未达标": ("#f1f5f9", "#475569", "#cbd5e1"),
    "日历兑现回避": ("#fee2e2", "#b91c1c", "#fca5a5"),
    "追高回避": ("#fee2e2", "#b91c1c", "#fca5a5"),
    "证伪退潮": ("#e5e7eb", "#374151", "#9ca3af"),
}


def stage_badge(stage: str, grade: str = "") -> str:
    bg, fg, bd = STAGE_BADGE.get(stage, ("#f1f5f9", "#334155", "#cbd5e1"))
    return badge(stage, bg, fg, bd)


def outcome_badge(o: dict) -> str:
    cmap = {"pos": ("#dcfce7", "#166534"), "neg": ("#fee2e2", "#b91c1c"), "mid": ("#fef3c7", "#92400e"), "watch": ("#f1f5f9", "#475569")}
    bg, fg = cmap.get(o["color"], ("#f1f5f9", "#475569"))
    tag = f"{o['window_days']}日窗：{o['label']}" if o["complete"] else f"{o['window_days']}日窗：{o['label']}({o['obs_days']}/{o['window_days']})"
    return badge(tag, bg, fg)


def horizon_cell(h: dict) -> str:
    v = h["excess_pct"]
    tip = f"{h['effective_date']} 收盘 | 篮子区间收益 {fmt_pct(h['port_ret_pct'])} / 沪深300 {fmt_pct(h['bench_ret_pct'])} / 超额 {fmt_pct(h['excess_pct'])} | 区间最大浮亏MAE {fmt_pct(h['mae_pct'])}、最大浮盈 {fmt_pct(h['mfe_pct'])}"
    if h.get("complete"):
        return f'<td class="num" title="{esc(tip)}"><strong class="{cls_pct(v)}">{esc(fmt_pct(v, 1))}</strong></td>'
    return f'<td class="num inc-cell" title="{esc("未满目标期！仅统计已过去 " + str(h["obs_days"]) + " 个交易日（不外推）：" + tip)}"><span class="{cls_pct(v)}">{esc(fmt_pct(v, 1))}</span><span class="inc-tag">未满{h["obs_days"]}d</span></td>'


def _greedy_label_positions(pts: list[dict]) -> list[tuple[float, float]]:
    """简单贪心避让气泡文字标签，避免文字重叠（返回顺序与入参一致）。"""
    placed = []
    res: list[tuple[float, float]] = [None] * len(pts)  # type: ignore[list-item]
    for orig_idx, p in sorted(enumerate(pts), key=lambda kv: (-kv[1]["cy"], kv[1]["cx"])):
        cx, cy, r = p["cx"], p["cy"], p["r"]
        w, h = max(38, len(p["label"]) * 11), 15
        cands = [
            (cx + r + 3, cy - 6), (cx - r - w - 3, cy - 6),
            (cx - w / 2, cy - r - h - 2), (cx - w / 2, cy + r + 2),
            (cx + r + 3, cy - h - 8), (cx - r - w - 3, cy - h - 8),
            (cx + r + 3, cy + 2), (cx - r - w - 3, cy + 2),
        ]
        chosen = cands[0]
        for cand in cands:
            x, y = cand
            box = (x - 2, y - 2, x + w + 2, y + h + 2)
            clash = any(not (box[2] < pb[0] or box[0] > pb[2] or box[3] < pb[1] or box[1] > pb[3]) for pb in placed)
            if not clash:
                chosen = cand
                break
        x, y = chosen
        placed.append((x, y, x + w, y + h))
        res[orig_idx] = (x, y)
    return res


STAGE_FILL = {
    "L1启动确认": "#f97316",
    "L0预埋观察": "#3b82f6",
    "L2趋势跟踪": "#22c55e",
    "高位拥挤观望": "#a855f7",
    "观察未达标": "#94a3b8",
    "日历兑现回避": "#ef4444",
    "追高回避": "#ef4444",
    "证伪退潮": "#6b7280",
}


def svg_quadrant(live_results: list[dict]) -> str:
    W, H, L, R, T, B = 600, 430, 50, 26, 34, 52
    pw, ph = W - L - R, H - T - B

    def sx(x):
        return L + (max(0, min(100, x)) / 100.0) * pw

    def sy(y):
        return T + (1 - max(0, min(100, y)) / 100.0) * ph

    parts = [f'<svg viewBox="0 0 {W} {H}" id="quad-svg" class="quad-svg" role="img" aria-label="预期差与资金确认四象限气泡图">']
    # 甜区：B >= 48, C >= 64
    x_sw, y_sw = sx(48), sy(100)
    w_sw, h_sw = sx(100) - sx(48), sy(64) - sy(100)
    parts.append(f'<rect x="{x_sw:.1f}" y="{y_sw:.1f}" width="{w_sw:.1f}" height="{h_sw:.1f}" fill="#fef3c7" opacity="0.55" stroke="#f59e0b" stroke-dasharray="4 3"/>')
    parts.append(f'<text x="{sx(98):.1f}" y="{sy(97):.1f}" text-anchor="end" font-size="11" fill="#b45309" font-weight="600">甜点位甜区（B≥48 且 C≥64）</text>')
    # 网格与轴线
    for v in (0, 20, 40, 60, 80, 100):
        x = sx(v)
        y = sy(v)
        parts.append(f'<line x1="{x:.1f}" y1="{T}" x2="{x:.1f}" y2="{T+ph}" stroke="#e5e7eb" stroke-width="1"/>')
        parts.append(f'<line x1="{L}" y1="{y:.1f}" x2="{L+pw}" y2="{y:.1f}" stroke="#e5e7eb" stroke-width="1"/>')
        parts.append(f'<text x="{x:.1f}" y="{T+ph+16}" text-anchor="middle" font-size="10" fill="#64748b">{v}</text>')
        parts.append(f'<text x="{L-8}" y="{y+3:.1f}" text-anchor="end" font-size="10" fill="#64748b">{v}</text>')
    parts.append(f'<line x1="{sx(50):.1f}" y1="{T}" x2="{sx(50):.1f}" y2="{T+ph}" stroke="#94a3b8" stroke-dasharray="5 4"/>')
    parts.append(f'<line x1="{L}" y1="{sy(60):.1f}" x2="{L+pw}" y2="{sy(60):.1f}" stroke="#94a3b8" stroke-dasharray="5 4"/>')
    parts.append(f'<rect x="{L}" y="{T}" width="{pw}" height="{ph}" fill="none" stroke="#cbd5e1"/>')
    parts.append(f'<text x="{L+pw/2:.1f}" y="{H-8}" text-anchor="middle" font-size="12" fill="#334155" font-weight="600">B 预期差 / 未透支程度 → 越右越没透支</text>')
    parts.append(f'<text transform="translate(15,{T+ph/2:.1f}) rotate(-90)" text-anchor="middle" font-size="12" fill="#334155" font-weight="600">C 盘面与资金确认 ↑ 越强越靠上</text>')

    pts_info = []
    for r in live_results:
        b_s, c_s, a_s = r["B"]["score"], r["C"]["score"], r["A"]["score"]
        cx, cy = sx(b_s), sy(c_s)
        rad = 8.0 + a_s / 100.0 * 10.0
        short_lbl = r["short_name"].split(" ")[0].split("/")[0][:5]
        pts_info.append({"cx": cx, "cy": cy, "r": rad, "label": short_lbl})
    positions = _greedy_label_positions(pts_info)
    for r, p, (lx, ly) in zip(live_results, pts_info, positions):
        col = STAGE_FILL.get(r["stage"], "#94a3b8")
        tip = (f"{r['name']}\n阶段：{r['stage']}｜{r['grade']}\n"
               f"A催化={r['A']['score']:.1f}  B预期差={r['B']['score']:.1f}  C资金确认={r['C']['score']:.1f}  契合分={r['sweet_score']:.1f}\n"
               f"今日超额 {fmt_pct(r['C']['stats']['today_ex_pct'])}｜涨停 {r['C']['stats']['n_limit_up']} 只｜点击查看详情")
        parts.append(
            f'<g class="quad-node" data-theme="{esc(r["theme_id"])}" data-tip="{esc(tip)}" style="cursor:pointer">'
            f'<circle cx="{p["cx"]:.1f}" cy="{p["cy"]:.1f}" r="{p["r"]:.1f}" fill="{col}" fill-opacity="0.78" stroke="#ffffff" stroke-width="1.6">'
            f'<title>{esc(tip)}</title></circle>'
            f'<text x="{lx:.1f}" y="{ly+10:.1f}" font-size="11" font-weight="600" fill="#1e293b" style="pointer-events:none">{esc(p["label"])}</text>'
            f'</g>'
        )
    parts.append("</svg>")
    return "".join(parts)


def svg_theme_chart(cs: dict, wave_start: str, event_date: str | None, uid: str) -> str:
    dates, bas, mid, exs = cs["dates"], cs["basket"], cs["mid_army"], cs["excess_pct"]
    n = len(dates)
    if n < 2:
        return "<div>曲线数据不足</div>"
    bens = [round(b - e, 2) for b, e in zip(bas, exs)]  # 沪深300同归一净值（basket = bench_norm + excess_pct）
    W, L, R, T1, H1, T2, H2 = 920, 52, 52, 28, 168, 224, 66
    H = 318
    pw = W - L - R

    all_nav = bas + mid + bens
    ylo = math.floor((min(all_nav) - 3) / 5) * 5
    yhi = math.ceil((max(all_nav) + 3) / 5) * 5
    elo = min(0.0, min(exs) - 2)
    ehi = max(2.0, max(exs) + 2)

    def px(i):
        return L + (i / (n - 1)) * pw

    def py1(v):
        return T1 + (1 - (v - ylo) / max(1e-6, yhi - ylo)) * H1

    def py2(v):
        return T2 + (1 - (v - elo) / max(1e-6, ehi - elo)) * H2

    def path_of(vals, py_fn):
        return " ".join(("M" if i == 0 else "L") + f"{px(i):.1f},{py_fn(v):.1f}" for i, v in enumerate(vals))

    p = [f'<svg viewBox="0 0 {W} {H}" class="line-chart" data-chart="{esc(json.dumps({"dates": dates, "basket": bas, "mid": mid, "bench": bens, "ex": exs}, separators=(",", ":")))}">']
    # 主图网格与Y轴标签
    for frac in (0, 0.25, 0.5, 0.75, 1.0):
        v = ylo + frac * (yhi - ylo)
        y = py1(v)
        p.append(f'<line x1="{L}" y1="{y:.1f}" x2="{L+pw}" y2="{y:.1f}" stroke="#e2e8f0" stroke-width="1"/>')
        p.append(f'<text x="{L-6}" y="{y+3:.1f}" text-anchor="end" font-size="10" fill="#64748b">{v:.0f}</text>')
    p.append(f'<text x="{L}" y="{T1-10}" font-size="11" fill="#2563eb" font-weight="600">— 自建篮子等权净值</text>')
    p.append(f'<text x="{L+130}" y="{T1-10}" font-size="11" fill="#7c3aed" font-weight="600">- - 中军层净值</text>')
    p.append(f'<text x="{L+230}" y="{T1-10}" font-size="11" fill="#64748b" font-weight="600">— 沪深300同起点净值</text>')
    p.append(f'<text x="{L+pw}" y="{T1-10}" text-anchor="end" font-size="11" fill="#c2410c">下副图：相对沪深300超额收益(pct)</text>')

    # D0 与事件日竖线
    if wave_start in dates:
        wi = dates.index(wave_start)
        p.append(f'<line x1="{px(wi):.1f}" y1="{T1}" x2="{px(wi):.1f}" y2="{T2+H2}" stroke="#dc2626" stroke-dasharray="4 3" stroke-width="1.2"/>')
        p.append(f'<text x="{px(wi)+4:.1f}" y="{T1+H1+12}" font-size="10" fill="#dc2626" font-weight="600">本轮起点 {wave_start}</text>')
    if event_date and event_date in dates:
        ei = dates.index(event_date)
        p.append(f'<line x1="{px(ei):.1f}" y1="{T1}" x2="{px(ei):.1f}" y2="{T2+H2}" stroke="#475569" stroke-dasharray="3 3" stroke-width="1.2"/>')
        p.append(f'<text x="{px(ei)+4:.1f}" y="{T1+12}" font-size="10" fill="#334155">日历事件 {event_date}</text>')

    p.append(f'<path d="{path_of(bens, py1)}" fill="none" stroke="#64748b" stroke-width="1.5" stroke-dasharray="5 3"/>')
    p.append(f'<path d="{path_of(mid, py1)}" fill="none" stroke="#7c3aed" stroke-width="1.3" stroke-dasharray="2 2"/>')
    p.append(f'<path d="{path_of(bas, py1)}" fill="none" stroke="#2563eb" stroke-width="2.2"/>')

    # 副图超额
    p.append(f'<line x1="{L}" y1="{py2(0):.1f}" x2="{L+pw}" y2="{py2(0):.1f}" stroke="#94a3b8" stroke-width="1"/>')
    p.append(f'<line x1="{L}" y1="{T2}" x2="{L+pw}" y2="{T2}" stroke="#e2e8f0"/>')
    p.append(f'<line x1="{L}" y1="{T2+H2}" x2="{L+pw}" y2="{T2+H2}" stroke="#cbd5e1"/>')
    p.append(f'<text x="{L-6}" y="{py2(0)+3:.1f}" text-anchor="end" font-size="10" fill="#64748b">0%</text>')
    p.append(f'<text x="{L-6}" y="{T2+8}" text-anchor="end" font-size="10" fill="#64748b">{ehi:.0f}%</text>')
    p.append(f'<text x="{L-6}" y="{T2+H2}" text-anchor="end" font-size="10" fill="#64748b">{elo:.0f}%</text>')
    area_d = path_of(exs, py2) + f" L{px(n-1):.1f},{py2(0):.1f} L{px(0):.1f},{py2(0):.1f} Z"
    p.append(f'<path d="{area_d}" fill="#f97316" fill-opacity="0.16" stroke="none"/>')
    p.append(f'<path d="{path_of(exs, py2)}" fill="none" stroke="#ea580c" stroke-width="1.6"/>')

    for idx in sorted(set([0, n // 4, n // 2, (3 * n) // 4, n - 1])):
        p.append(f'<text x="{px(idx):.1f}" y="{H-4}" text-anchor="middle" font-size="10" fill="#64748b">{esc(dates[idx][5:])}</text>')
    p.append(f'<line class="crosshair" id="ch-{esc(uid)}" x1="0" y1="{T1}" x2="0" y2="{T2+H2}" stroke="#0f172a" stroke-width="1" opacity="0"/>')
    p.append("</svg>")
    return "".join(p)


def svg_excess_curve(o20: dict, o10: dict, uid: str) -> str:
    # 优先画满20日已观测曲线（curve 实际长度 = obs_days 上限20），并标第10日竖线
    curve = o20["curve"]
    n = len(curve)
    if n < 2:
        return "<div>曲线数据不足</div>"
    vals = [p["excess_pct"] for p in curve]
    W, L, R, T, H = 520, 46, 18, 22, 136
    pw = W - L - R
    lo, hi = min(0.0, min(vals) - 2), max(1.0, max(vals) + 2)
    if hi - lo < 5:
        hi = lo + 5

    def px(i):
        return L + (i / (n - 1)) * pw

    def py(v):
        return T + (1 - (v - lo) / (hi - lo)) * H

    p = [f'<svg viewBox="0 0 {W} {H+42}" class="line-chart" data-chart="{esc(json.dumps({"dates": [x["date"] for x in curve], "ex_only": vals, "b_only": [x["ret_pct"] for x in curve], "m_only": [x["bench_pct"] for x in curve]}, separators=(",", ":")))}">']
    p.append(f'<text x="{L}" y="12" font-size="11" fill="#334155" font-weight="600">相对D-1收盘累计超额曲线（前10交易日实线区，第10日后淡色区）</text>')
    if n > 10:
        x10 = px(9)
        p.append(f'<rect x="{x10:.1f}" y="{T}" width="{L+pw-x10:.1f}" height="{H}" fill="#f8fafc"/>')
    for frac in (0, 0.5, 1):
        v = lo + frac * (hi - lo)
        y = py(v)
        p.append(f'<line x1="{L}" y1="{y:.1f}" x2="{L+pw}" y2="{y:.1f}" stroke="#e2e8f0"/>')
        p.append(f'<text x="{L-5}" y="{y+3:.1f}" text-anchor="end" font-size="10" fill="#64748b">{v:+.0f}%</text>')
    p.append(f'<line x1="{L}" y1="{py(0):.1f}" x2="{L+pw}" y2="{py(0):.1f}" stroke="#64748b" stroke-width="1.2"/>')
    d = " ".join(("M" if i == 0 else "L") + f"{px(i):.1f},{py(v):.1f}" for i, v in enumerate(vals))
    p.append(f'<path d="{d}" fill="none" stroke="#2563eb" stroke-width="2.2"/>')
    for i in range(0, n, max(1, n // 5)):
        p.append(f'<circle cx="{px(i):.1f}" cy="{py(vals[i]):.1f}" r="2.6" fill="#2563eb"/>')
    if n >= 10:
        x10 = px(9)
        p.append(f'<line x1="{x10:.1f}" y1="{T}" x2="{x10:.1f}" y2="{T+H}" stroke="#f59e0b" stroke-dasharray="4 3"/>')
        p.append(f'<text x="{x10-2:.1f}" y="{H+T+12}" text-anchor="end" font-size="10" fill="#b45309">第10日</text>')
    for i in sorted(set([0, min(9, n - 1), n - 1])):
        p.append(f'<text x="{px(i):.1f}" y="{H+T+26}" text-anchor="middle" font-size="10" fill="#64748b">D{i+1} {curve[i]["date"][5:]}</text>')
    p.append("</svg>")
    return "".join(p)


def svg_sim_curves(sm_t1: dict, sm_t2: dict, sm_lay: dict) -> str:
    c1 = sm_t1["curve"]
    n = len(c1)
    if n < 2:
        return "<div>模拟曲线数据不足</div>"
    W, L, R, T, H = 520, 44, 18, 24, 136
    pw = W - L - R
    allv = [p["nav"] for p in c1] + [p["nav"] for p in sm_t2["curve"]] + [p["nav"] for p in sm_lay["curve"]] + [p["bench_nav"] for p in c1]
    lo, hi = min(allv + [1.0]) - 0.03, max(allv + [1.0]) + 0.03

    def px(i):
        return L + (i / (n - 1)) * pw

    def py(v):
        return T + (1 - (v - lo) / max(1e-6, hi - lo)) * H

    def path(vals):
        return " ".join(("M" if i == 0 else "L") + f"{px(i):.1f},{py(v):.1f}" for i, v in enumerate(vals))

    p = [f'<svg viewBox="0 0 {W} {H+40}" class="sim-svg">']
    p.append(f'<text x="{L}" y="12" font-size="11" fill="#334155" font-weight="600">规则模拟净值（初始=1.0，已扣双边15bp）</text>')
    for frac in (0, 0.5, 1):
        v = lo + frac * (hi - lo)
        p.append(f'<line x1="{L}" y1="{py(v):.1f}" x2="{L+pw}" y2="{py(v):.1f}" stroke="#e2e8f0"/>')
        p.append(f'<text x="{L-4}" y="{py(v)+3:.1f}" text-anchor="end" font-size="10" fill="#64748b">{v:.2f}</text>')
    p.append(f'<path d="{path([x["nav"] for x in sm_t1["curve"]])}" fill="none" stroke="#94a3b8" stroke-width="1.5"/>')
    p.append(f'<path d="{path([x["nav"] for x in sm_t2["curve"]])}" fill="none" stroke="#3b82f6" stroke-width="1.5"/>')
    p.append(f'<path d="{path([x["nav"] for x in sm_lay["curve"]])}" fill="none" stroke="#ea580c" stroke-width="2.3"/>')
    p.append(f'<path d="{path([x["bench_nav"] for x in c1])}" fill="none" stroke="#1e293b" stroke-dasharray="4 3" stroke-width="1.4"/>')
    for txt, col, xpos in (("橙粗：分层执行", "#ea580c", L), ("蓝：全T+2确认", "#3b82f6", L + 105), ("灰：全T+1追", "#64748b", L + 215), ("黑虚：沪深300", "#1e293b", L + 310)):
        p.append(f'<text x="{xpos}" y="{T+H+18}" font-size="10" fill="{col}" font-weight="600">{esc(txt)}</text>')
    p.append(f'<text x="{L}" y="{T+H+32}" font-size="10" fill="#64748b">{esc(c1[0]["date"])} → {esc(c1[-1]["date"])}</text>')
    p.append("</svg>")
    return "".join(p)


def build_auto_summary(live_results: list[dict]) -> str:
    sweets = [r for r in live_results if r["is_sweet"]]
    l1_nonsweet = [r for r in live_results if r["stage"] == "L1启动确认" and not r["is_sweet"]]
    l0s = [r for r in live_results if r["stage"] == "L0预埋观察"]
    blocked = [r for r in live_results if r["stage"] in ("日历兑现回避", "追高回避", "证伪退潮", "高位拥挤观望")]

    out = []
    if sweets:
        names = "、".join(f"<b>{esc(r['short_name'])}</b>（A{r['A']['score']:.0f}/B{r['B']['score']:.0f}/C{r['C']['score']:.0f}，今日超额{fmt_pct(r['C']['stats']['today_ex_pct'],1)}）" for r in sweets)
        out.append(f'<div class="sum-item"><span class="dot-sweet"></span><div><b>埋伏甜点位（浅黄底行）</b>：{names}。三维共振且未触发禁买闸门，动作：在最早可交易日按开盘确认纪律跟踪，不假设能买在上一收盘价。</div></div>')
    else:
        out.append('<div class="sum-item"><span class="dot-watch"></span><div><b>埋伏甜点位</b>：当前无满足 A/B/C 甜点位阈值的题材，宁可空仓观察不在非甜点位强凑。</div></div>')

    if l1_nonsweet:
        items = "".join(f'<li><b>{esc(r["short_name"])}</b>：{esc(r["grade"])}（C={r["C"]["score"]:.1f} 盘面很强但 B={r["B"]["score"]:.1f} 预期差已收窄；今日超额 {fmt_pct(r["C"]["stats"]["today_ex_pct"],1)}、涨停 {r["C"]["stats"]["n_limit_up"]} 只）</li>' for r in l1_nonsweet)
        out.append(f'<div class="sum-item"><span class="dot-l1"></span><div><b>L1 启动但非甜点位（别当低位埋伏追）</b>：<ul class="tight-ul">{items}</ul></div></div>')

    if l0s:
        items = "".join(f'<li><b>{esc(r["short_name"])}</b>：B={r["B"]["score"]:.1f}（未透支）/ C={r["C"]["score"]:.1f}（资金尚未全面确认），{esc(r["grade"])}</li>' for r in l0s)
        out.append(f'<div class="sum-item"><span class="dot-l0"></span><div><b>L0 左侧预埋观察</b>（买的是催化接力预期而非已爆发，必须小仓、看边界证伪）：<ul class="tight-ul">{items}</ul></div></div>')

    if blocked:
        items = "".join(f'<li><b>{esc(r["short_name"])}</b>：{esc(r["stage"])}｜{esc(r["gates"][0]["name"] if r["gates"] else r["grade"])}</li>' for r in blocked[:4])
        out.append(f'<div class="sum-item"><span class="dot-block"></span><div><b>回避 / 不新开仓区</b>（禁追高不等于持仓立刻割，分轨止损见个股与回放）：<ul class="tight-ul">{items}</ul></div></div>')
    return "".join(out)


def render_radar(bundle: dict) -> str:
    live = bundle["live_results"]
    n_sweet = sum(1 for r in live if r["is_sweet"])
    n_l1 = sum(1 for r in live if r["stage"] == "L1启动确认")
    n_l0 = sum(1 for r in live if r["stage"] == "L0预埋观察")
    n_block = sum(1 for r in live if r["no_new_buy"] and r["stage"] != "L0预埋观察")

    rows_html = []
    for r in live:
        tid = r["theme_id"]
        st = r["C"]["stats"]
        wv = r["B"]["wave"]
        row_cls = "radar-main row-sweet" if r["is_sweet"] else "radar-main"
        gtxt = esc(r["grade"])
        if r["is_sweet"]:
            gtxt = "🌟 " + gtxt
        # 优先级排序整数：甜点位=1，L1=2，L0=3，L2=4，其他=5..8
        prio = r.get("stage_rank", 9)
        act_short = ("可重点跟踪（开盘确认纪律）" if r["is_sweet"]
                     else ("右侧强信号但性价比一般，不追竞价" if ("右侧强确认" in r["grade"] or "性价比" in r["grade"])
                           else ("小仓埋伏/等资金接力确认" if (r["stage"] == "L0预埋观察" and not r["grade"].startswith("只观察")) else
                                 ("趋势持有跟踪，不新开埋伏" if r["stage"] == "L2趋势跟踪" else "观望/不新开仓"))))
        rows_html.append(
            f'<tr class="{row_cls}" data-theme="{esc(tid)}" data-prio="{prio}" data-is-sweet="{1 if r["is_sweet"] else 0}" '
            f'data-stage="{esc(r["stage"])}" data-sweet="{r["sweet_score"]}" data-a="{r["A"]["score"]}" data-b="{r["B"]["score"]}" data-c="{r["C"]["score"]}" data-todayex="{st["today_ex_pct"]}" '
            f'data-nobuy="{1 if r["no_new_buy"] else 0}">'
            f'<td><a href="javascript:void(0)" class="theme-link" data-open-theme="{esc(tid)}"><b>{esc(r["short_name"])}</b></a><div class="sub-note">{esc(r["name"])}</div></td>'
            f'<td>{stage_badge(r["stage"])}<div class="grade-line" title="{esc(gtxt)}">{gtxt}</div></td>'
            f'<td class="num"><b>{r["A"]["score"]:.1f}</b></td>'
            f'<td class="num"><b>{r["B"]["score"]:.1f}</b></td>'
            f'<td class="num"><b>{r["C"]["score"]:.1f}</b></td>'
            f'<td class="num"><strong class="sweet-num">{r["sweet_score"]:.1f}</strong></td>'
            f'<td class="num">{esc(wv["wave_day_label"])}<div class="sub-note">超额 {fmt_pct(wv["ret_since_wave_ex_pct"], 1)}</div></td>'
            f'<td class="num">{pct_span(st["today_ex_pct"], 1)}<div class="sub-note">涨{st["up_count"]}/{st["n_traded"]}·涨停{st["n_limit_up"]}</div></td>'
            f'<td class="num">{pct_span(st["mid_today_ex_pct"], 1)}{("<div class=\"sub-note down\">背离</div>" if st["mid_divergence"] else "")}</td>'
            f'<td class="num">{st["vol_ratio_1d"]:.2f}x<div class="sub-note">炸板{st["broken_rate_pct"]:.0f}%</div></td>'
            f'<td><div class="act-cell">{esc(act_short)}</div><div class="sub-note">最早 {esc(r["entry_timing"]["next_trade_date"])} 开盘</div></td>'
            f'<td class="center"><button class="btn-xs btn-expand" data-target="exp-{esc(tid)}">明细 ▾</button></td>'
            f'</tr>'
        )
        rows_html.append(f'<tr class="expand-row" id="exp-{esc(tid)}" data-parent-theme="{esc(tid)}" style="display:none"><td colspan="12">{render_radar_expand(r, bundle["meta"])}</td></tr>')

    # 读取同花顺资金净流入与排名摘要（仅交叉参考展示，不入C分）
    legend = "".join(
        f'<span class="lg"><i style="background:{c}"></i>{t}</span>'
        for t, c in (("L1启动确认", STAGE_FILL["L1启动确认"]), ("L0预埋观察", STAGE_FILL["L0预埋观察"]), ("L2趋势跟踪", STAGE_FILL["L2趋势跟踪"]),
                     ("拥挤/其他观察", STAGE_FILL["高位拥挤观望"]), ("回避/证伪", STAGE_FILL["追高回避"]))
    )

    return f"""
<section id="panel-radar" class="sub-panel">
  <div class="kpi-grid-4">
    <div class="kpi-card kpi-sweet"><div class="kpi-title">🌟 埋伏甜点位（浅黄底行）</div><div class="kpi-val">{n_sweet}</div><div class="kpi-sub">B≥48 & C≥64 & A≥62，且无禁买闸门</div></div>
    <div class="kpi-card"><div class="kpi-title">L1 启动确认（全部）</div><div class="kpi-val">{n_l1}</div><div class="kpi-sub">含甜点位、右侧强确认与初步确认</div></div>
    <div class="kpi-card kpi-l0"><div class="kpi-title">L0 左侧预埋观察</div><div class="kpi-val">{n_l0}</div><div class="kpi-sub">预期差尚在、等待资金确认或临近催化</div></div>
    <div class="kpi-card kpi-block"><div class="kpi-title">禁新开仓（回避/退潮）</div><div class="kpi-val">{n_block}</div><div class="kpi-sub">日历兑现 / 高开低走 / 证伪 / 拥挤</div></div>
  </div>

  <div class="rule-strip">
    <b>阅读口径（为什么 L1 甜点位行有暖黄底，而涨停潮不一定有）：</b>本模块目标是「提前埋伏走 1~2 周的趋势题材」，不是追当日涨停潮。
    <b>A 催化质量</b>只看外部消息与产业事实（不看股价）；<b>B 预期差</b>越高越未透支（衡量位置）；<b>C 资金确认</b>只看可回放 K 线（超额/量能/涨停宽度/中军/收盘位置）。
    <b>甜点位</b>必须三者共振且避开日历落地与开盘透支硬闸门。同花顺板块涨幅/净流入只作交叉验证展示，<b>不计入 C 总分</b>（保证历史回放同口径）。
    <b>禁追高 ≠ 立刻割肉</b>：高开低走/冲高回吐阻止「新开仓」，持仓是否退出由独立的分轨止损规则（左侧逻辑止损 vs 趋势跟踪止损）决定。
  </div>

  <div class="radar-top-grid">
    <div class="card">
      <div class="card-h"><h3>预期差 × 资金确认 四象限气泡图</h3><span class="muted">气泡大小 = A 催化质量｜点击圆点看详情</span></div>
      {svg_quadrant(live)}
      <div class="legend-bar">{legend}<span class="lg" style="margin-left:auto">虚线：B=50 / C=60</span></div>
    </div>
    <div class="card">
      <div class="card-h"><h3>当前盘面结论速览（自动由三轴生成）</h3><span class="muted">数据日 {esc(bundle["meta"]["eval_date"])}</span></div>
      <div class="auto-summary">{build_auto_summary(live)}</div>
      <div class="tip-box">
        <b>最早可交易时点（铁律）</b>：行情日为 {esc(bundle["meta"]["eval_date"])}（{esc(bundle["meta"]["price_as_of_label"])}），A股下一交易日为 <b>{esc(bundle["meta"]["next_trade_date"])}</b>。
        所有 T 日收盘信号的可执行买点最早为 <b>{esc(bundle["meta"]["next_trade_date"])} 开盘</b>，绝不假设能按 {esc(bundle["meta"]["eval_date"])} 收盘价成交。
        当前时间点若在收盘后，A 轴已计入 <b>{esc(bundle["meta"]["news_cutoff"])}</b> 前已公开的最新盘后消息。
      </div>
    </div>
  </div>

  <div class="card" style="margin-top:12px">
    <div class="filter-bar">
      <div class="chips" id="radar-chips">
        <button class="chip active" data-rfilter="all">全部（{len(live)}）</button>
        <button class="chip" data-rfilter="sweet">🌟 甜点位（{n_sweet}）</button>
        <button class="chip" data-rfilter="L1启动确认">L1 启动确认</button>
        <button class="chip" data-rfilter="L0预埋观察">L0 预埋观察</button>
        <button class="chip" data-rfilter="L2趋势跟踪">L2 趋势跟踪</button>
        <button class="chip" data-rfilter="nobuy">禁新开仓/回避</button>
      </div>
      <label class="sort-lbl">排序：
        <select id="radar-sort">
          <option value="default">阶段优先级 + 埋伏契合分</option>
          <option value="sweet">埋伏契合分 sweet_score</option>
          <option value="c">C 资金确认分</option>
          <option value="b">B 预期差分（最未透支）</option>
          <option value="a">A 催化质量分</option>
          <option value="todayex">今日超额收益</option>
        </select>
      </label>
    </div>
    <div class="table-wrap">
      <table class="tbl radar-tbl">
        <thead><tr>
          <th>题材 / 样本池</th><th>生命周期 / 评级</th>
          <th class="num" title="外部催化质量（不看股价）">A 催化</th>
          <th class="num" title="预期差/未透支程度（越高越好）">B 预期差</th>
          <th class="num" title="盘面与资金确认（纯K线可回放）">C 资金</th>
          <th class="num" title="√(B×C)×(0.55+0.45×A/100)，几何不互补掩盖">契合分</th>
          <th class="num">波次/超额</th><th class="num">今日/宽度</th><th class="num">中军超额</th>
          <th class="num">量比/炸板</th><th>操作倾向与最早买点</th><th class="center">展开</th>
        </tr></thead>
        <tbody id="radar-tbody">{''.join(rows_html)}</tbody>
      </table>
    </div>
    <div class="foot-note">红涨绿跌；「浅黄底行」= 埋伏甜点位（L0/L1 可操作候选），白底非甜点位行不代表会跌，而是预期差或位置不满足「提前埋伏」性价比。点击「明细 ▾」展开 A/B/C 子项、THS 板块交叉验证、硬闸门与成分边界。</div>
  </div>
</section>
"""


def render_ths_card(tb: dict | None, tmeta: dict, pool_codes: set[str], st_today_ex: float) -> str:
    role = "主对照板块" if tmeta.get("role") == "primary" else "副参考板块"
    if not tb or not tb.get("ok"):
        return f'<div class="ths-card"><b>{esc(tmeta.get("name"))}（{role}）</b><div class="muted">同花顺板块本次抓取失败（已重试，历史分数不受影响）</div></div>'
    tops = tb.get("top_stocks") or []
    top_codes = {x["code"] for x in tops}
    overlap = len(top_codes & pool_codes)
    top_chips = "".join(
        f'<span class="mini-chip">{esc(x["name"])} <span class="{cls_pct(x["chg_pct"])}">{fmt_pct(x["chg_pct"],1)}</span></span>'
        for x in tops[:6]
    )
    rank_txt = f"{tb['rank']}/{tb['total_rank']}" if tb.get("rank") is not None else "-"
    return f"""
    <div class="ths-card">
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px">
        <b>{esc(tmeta.get('name'))} <span class="muted" style="font-weight:400">THS {esc(tb['code'])} · {role}</span></b>
        <a href="{esc(tb['url'])}" target="_blank" rel="noopener noreferrer">THS原页 ↗</a>
      </div>
      <div class="ths-kv">
        <span>板块涨幅 <b class="{cls_pct(tb['pct'])}">{fmt_pct(tb['pct'])}</b></span>
        <span>涨幅排名 <b>{esc(rank_txt)}</b></span>
        <span>涨/跌家数 <b>{tb['up']}/{tb['down']}</b></span>
        <span>资金净流入(估算) <b class="{cls_pct(tb['inflow_yi'])}">{tb['inflow_yi'] if tb['inflow_yi'] is not None else '-'}亿</b></span>
        <span>成交额 <b>{tb['amt_yi'] if tb['amt_yi'] is not None else '-'}亿</b></span>
      </div>
      <div class="ths-kv" style="margin-top:4px">
        <span>自建高纯度篮子当日超额 <b class="{cls_pct(st_today_ex)}">{fmt_pct(st_today_ex)}</b></span>
        <span>与THS前10领涨股重合 <b>{overlap}/10</b></span>
      </div>
      <div class="top-chips">{top_chips}</div>
      <div class="foot-note">抓取时点 {esc(tb.get('fetched_at', '-'))}。THS「资金净流入」为大单主动买卖平台估算口径，非真实机构持仓，且无法回溯历史每日快照，<b>仅作交叉参考、不计入C轴总分</b>。</div>
    </div>"""


def render_radar_expand(r: dict, meta: dict) -> str:
    a, b, c = r["A"], r["B"], r["C"]
    ap, bp = a["parts"], b["parts"]
    st = c["stats"]
    pool_codes = {x["code"] for x in r["stock_rows"]}

    gates_html = ""
    if r["gates"]:
        gates_html = '<div class="gate-list">' + "".join(
            f'<div class="gate-item"><b>[{esc(g["name"])}]</b> {esc(g["reason"])}</div>' for g in r["gates"]
        ) + "</div>"
    warns_html = ""
    if r["warnings"]:
        warns_html = '<ul class="warn-ul">' + "".join(f"<li>{esc(w)}</li>" for w in r["warnings"]) + "</ul>"

    tmap_cfg = next((t for t in meta.get("themes_cfg_list", []) if t["id"] == r["theme_id"]), None)
    # theme_cfg 从 bundle themes_cfg 附加到每个 live_result 不可用时在外部塞入，这里从 r 自带字段读取（update.py 放入 r['cfg']）

    cfg = r.get("cfg") or {}
    risk_flags = "".join(badge(x, "#fef2f2", "#991b1b") for x in (cfg.get("risk_flags") or []))

    ths_cards = "".join(
        render_ths_card(tb, tm, pool_codes, st["today_ex_pct"])
        for tb, tm in zip(r.get("ths_boards_all") or [], r.get("ths_boards_meta") or [])
    )

    cats_top = sorted(
        [c for c in (meta.get("_cats") or []) if c.get("theme_id") == r["theme_id"] and c.get("polarity", 1) > 0 and not c.get("is_rehash")],
        key=lambda x: x.get("publish_time", ""), reverse=True
    )[:4]
    # meta 不保证带 _cats，使用 r['visible_cats_top']（update/build 注入）
    vc = r.get("visible_cats_top") or cats_top
    vc_html = "".join(
        f'<li><span class="muted">[{esc(x["publish_time"])}]</span> {esc(x["title"])} <a href="{esc(x["url"])}" target="_blank" rel="noopener noreferrer">原文 ↗</a></li>'
        for x in vc[:4]
    ) or '<li class="muted">近120天内无符合入分条件的正向新催化（只看外部事实）。</li>'

    return f"""
<div class="expand-grid">
  <div class="exp-block">
    <h4>A 催化质量 = {a['score']:.1f}（不看A股价格）</h4>
    <table class="mini-tbl"><tbody>
      <tr><td>来源权威度</td><td class="num">{ap['authority']:.1f}</td><td>新鲜度</td><td class="num">{ap['freshness']:.1f} <span class="muted">({esc(str(a['last_fresh_days']) + '天' if a['last_fresh_days'] is not None else '无新消息')})</span></td></tr>
      <tr><td>增量超预期(原值)</td><td class="num">{ap['delta']:.1f}</td><td>风险扣分</td><td class="num down">-{ap['risk_penalty']:.1f} → {ap['delta_eff']:.1f}</td></tr>
      <tr><td>业绩传导(扣分后)</td><td class="num">{ap['transmission_eff']:.1f}</td><td>未来30日接力分</td><td class="num">{ap['relay']:.1f} <span class="muted">(硬节点{a['future_node_30d']['exact']}/窗口{a['future_node_30d']['window']})</span></td></tr>
    </tbody></table>
    <div class="sub-h">近期未重复计入的正向核心催化：</div>
    <ul class="tight-ul small-ul">{vc_html}</ul>
  </div>
  <div class="exp-block">
    <h4>B 预期差 {b['score']:.1f} × C 资金确认 {c['score']:.1f}</h4>
    <table class="mini-tbl"><tbody>
      <tr><td>B1 事前10日超额 {bp['pre10_ex_pct']:+.1f}%</td><td class="num">{bp['b1']:.1f}</td><td>B2 累计波超额/5日量比</td><td class="num">{bp['b2']:.1f} <span class="muted">({bp['vr5']}x)</span></td></tr>
      <tr><td>B3 开盘跳空P50 {bp['median_open_gap_pct']:+.2f}%</td><td class="num">{bp['b3']:.1f}</td><td>B4 日历落地位置</td><td class="num">{bp['b4']:.1f}</td></tr>
      <tr><td>C1 超额强度</td><td class="num">{c['parts']['c1_excess']:.1f}</td><td>C2 相对全A量能热度</td><td class="num">{c['parts']['c2_rel_vol']:.1f} <span class="muted">(今日相对量 {st['rel_vol_heat']}x)</span></td></tr>
      <tr><td>C3 宽度与涨停梯队</td><td class="num">{c['parts']['c3_breadth_ladder']:.1f}</td><td>涨停/触板/最高连板</td><td class="num">{st['n_limit_up']} / {st['n_touched_limit']} / {st['max_streak']}板</td></tr>
      <tr><td>C4 中军确认 {st['mid_today_ex_pct']:+.2f}%</td><td class="num">{c['parts']['c4_mid_army']:.1f}</td><td>C5 收盘位置/均线</td><td class="num">{c['parts']['c5_close_pos']:.1f} <span class="muted">(CLV {st['mean_clv']:.2f})</span></td></tr>
    </tbody></table>
    <div class="kv-line"><b>当日盘面体检：</b>自建篮子涨跌 {fmt_pct(st['today_ret_pct'])} vs 沪深300 {fmt_pct(st['bench_today_pct'])}（超额 {fmt_pct(st['today_ex_pct'])}）；上涨宽度 {st['up_pct']:.0f}%，涨幅≥5%占 {st['strong_pct']:.0f}%，炸板率 {st['broken_rate_pct']:.1f}%，量比 {st['vol_ratio_1d']}x（近5日量比 {st['vol_ratio_5d']}x），近10日最高 {st['max_lu_in_10d']} 次涨停。</div>
    <div class="kv-line"><b>持仓动作（分轨止损）</b>：{esc(r['holding_action'])}{('｜退出触发：' + esc('；'.join(r['exit_reasons']))) if r['exit_reasons'] else ''}；新开仓：{'禁新开仓' if r['no_new_buy'] else '允许按阶段观察'}。</div>
  </div>
  <div class="exp-block">
    <h4>边界、风险与操作纪律</h4>
    <div class="kv-line"><b>核心逻辑：</b>{esc(cfg.get('thesis', ''))}</div>
    <div class="kv-line"><b>受益边界：</b>{esc(cfg.get('boundary', ''))}</div>
    <div class="kv-line"><b>进场纪律：</b>{esc(cfg.get('entry_note', ''))}</div>
    <div class="kv-line"><b>退出纪律：</b>{esc(cfg.get('exit_note', ''))}</div>
    <div style="margin:6px 0">{risk_flags}</div>
    {warns_html}
  </div>
</div>
{gates_html}
<div class="ths-grid">{ths_cards}</div>
<div class="foot-note" style="margin-top:6px"><a href="javascript:void(0)" class="theme-link" data-open-theme="{esc(r['theme_id'])}">进入「题材详情与成分分层」查看完整分层个股与120日超额曲线 →</a></div>
"""


def render_calendar_panel(bundle: dict) -> str:
    cv = bundle["calendar_view"]
    cats = sorted(bundle["catalysts"], key=lambda x: x.get("publish_time", ""), reverse=True)
    theme_opts = '<option value="all">全部题材</option>' + "".join(
        f'<option value="{esc(t["id"])}">{esc(t["short_name"])}</option>' for t in bundle["themes_cfg"]
    )

    def node_rows(nodes, muted=False):
        out = []
        for n in nodes:
            prec = n.get("date_precision")
            pol = n.get("polarity", 1)
            if pol == -1:
                pb = badge("风险验证窗", "#fee2e2", "#b91c1c")
            elif prec == "exact":
                pb = badge("确定日期", "#dcfce7", "#166534")
            else:
                pb = badge("预计窗口·非定档", "#fef3c7", "#92400e")
            dt_s = n["date"] if prec == "exact" else f"{n.get('window_start')} ~ {n.get('window_end')}"
            if prec != "exact":
                dt_s = f"{n.get('window_start')} ~ {n.get('window_end')}"
            dleft = n.get("calendar_days_from_eval")
            if dleft is None:
                dl = "-"
            elif dleft >= 0:
                dl = f"{dleft} 天后" + (f"（{n['landing_trade_date']}交易日）" if prec == "exact" and n.get("landing_trade_date") != n.get("date") else "")
            else:
                dl = f"已过去 {-dleft} 天"
            pol_b = badge("正向节点", "#ecfdf5", "#047857") if pol != -1 else badge("风险观察", "#fef2f2", "#b91c1c")
            out.append(
                f'<tr class="{("tr-muted" if muted else "")}"><td><b>{esc(dt_s)}</b><div>{pb}</div></td>'
                f'<td>{esc(n.get("source_name") and (next((t["short_name"] for t in bundle["themes_cfg"] if t["id"] == n["theme_id"]), "市场级")))}<div>{pol_b}</div></td>'
                f'<td><b>{esc(n["title"])}</b><div class="sub-note">{esc(n.get("note", ""))}</div></td>'
                f'<td>{esc(dl)}<div class="sub-note">known_from: {esc(n.get("known_from", "-"))}</div></td>'
                f'<td><a href="{esc(n.get("url", ""))}" target="_blank" rel="noopener noreferrer">来源 ↗</a></td></tr>'
            )
        return "".join(out)

    cat_rows = []
    for c in cats:
        ss = c.get("subscores") or {}
        pol_tag = badge("正向催化", "#ecfdf5", "#047857") if c.get("polarity", 1) > 0 else badge("负向风险", "#fef2f2", "#b91c1c")
        rehash_tag = badge("二次发酵·不刷新新鲜度", "#f1f5f9", "#64748b") if c.get("is_rehash") else badge("独立增量", "#eff6ff", "#1d4ed8")
        pen_txt = f" 扣分{c.get('penalty', 0)}" if c.get("polarity", 1) < 0 else ""
        tname = next((t["short_name"] for t in bundle["themes_cfg"] if t["id"] == c["theme_id"]), c["theme_id"])
        ptime = esc(c["publish_time"]) + ("" if len(c["publish_time"]) > 10 else "（纯日期按15:00）")
        cat_rows.append(
            f'<tr class="cat-row" data-theme="{esc(c["theme_id"])}" data-pol="{c.get("polarity", 1)}" data-search="{esc((c["title"] + " " + c.get("summary", "")).lower())}">'
            f'<td class="nowrap">{ptime}<div class="sub-note">{esc(c.get("stage", ""))}</div></td>'
            f'<td>{esc(tname)}</td>'
            f'<td>{pol_tag}<div style="margin-top:3px">{rehash_tag}</div></td>'
            f'<td><b>{esc(c["title"])}</b><div class="sub-note" style="white-space:normal;max-width:520px">{esc(c.get("summary", ""))}</div>{f"<div class=sub-note>核验备注：{esc(c['note'])}</div>" if c.get("note") else ""}</td>'
            f'<td class="num nowrap">权{ss.get("authority", "-")}/增{ss.get("delta", "-")}/传{ss.get("transmission", "-")}<div class="sub-note">权重{esc(c.get("importance", 1))}{pen_txt}</div></td>'
            f'<td><a href="{esc(c["url"])}" target="_blank" rel="noopener noreferrer">{esc(c.get("source", "原文"))[:18]} ↗</a></td></tr>'
        )

    # 传闻隔离池：当前第一轮未录入未经证实的小作文（宁缺毋滥），展示隔离规则；同时统计新浪粗筛条数
    news_items = (bundle.get("news") or {}).get("items") or []
    nmeta = (bundle.get("news") or {}).get("meta") or {}
    news_rows = []
    for it in news_items:
        mt = it.get("matched_themes") or {}
        if not mt:
            continue
        tshort = nmeta.get("theme_short_names") or {}
        mbadges = []
        for tid, kws in mt.items():
            lbl = tshort.get(tid, tid)
            mbadges.append(badge(f"{lbl}: {'/'.join(kws[:3])}", "#eef2ff", "#3730a3"))
        fsa = it.get("first_seen_at", "")
        fs_html = f'<div class="sub-note">首次抓到: {esc(fsa)}</div>' if fsa else ""
        txt = it["text"]
        short_txt = txt if len(txt) <= 170 else txt[:170] + "…"
        search_s = esc((txt + " " + " ".join(k for kws in mt.values() for k in kws)).lower())
        news_rows.append(
            f'<tr class="news-row" data-search="{search_s}">'
            f'<td class="nowrap"><b>{esc(it["publish_time"][:16])}</b>{fs_html}</td>'
            f'<td>{"".join(mbadges)}</td>'
            f'<td style="max-width:680px;white-space:normal" title="{esc(txt)}">{esc(short_txt)}</td>'
            f'<td><a href="{esc(it["url"])}" target="_blank" rel="noopener noreferrer">原文 ↗</a></td></tr>'
        )
    if not news_rows:
        news_rows.append('<tr><td colspan="4" class="center muted">近72小时归档中暂无命中种子题材关键词的新浪快讯（日常每次更新自动增量落盘积累）。</td></tr>')

    return f"""
<section id="panel-calendar" class="sub-panel">
  <div class="card">
    <div class="card-h"><h3>未来 45 天催化日历与政策/业绩验证窗口</h3><span class="muted">历史回测只使用 known_from ≤ 评估时点 的节点（防未来定档）</span></div>
    <div class="rule-strip">确定日期（绿标）与预计窗口（黄标）严格区分：<b>预计窗口不是官方定档日</b>，只给 B4 的有限窗口分（节点分权重打折）并在此显著标注。负向「风险验证窗」（如年报预告对无收入概念股）<b>不计入利好接力节点数</b>。</div>
    <div class="table-wrap"><table class="tbl">
      <thead><tr><th>日期 / 窗口</th><th>主题与方向</th><th>节点内容与含义</th><th>距离与最早公开日</th><th>来源</th></tr></thead>
      <tbody>{node_rows(cv['soon']) or '<tr><td colspan="5" class="center muted">未来45天暂无入册节点</td></tr>'}</tbody>
    </table></div>
    <details style="margin-top:8px"><summary class="clickable">已落地过去节点回看（{len(cv['passed'])} 条，供复盘对照）</summary>
      <div class="table-wrap" style="margin-top:8px"><table class="tbl">
        <thead><tr><th>日期 / 窗口</th><th>主题与方向</th><th>节点内容与含义</th><th>距离与最早公开日</th><th>来源</th></tr></thead>
        <tbody>{node_rows(cv['passed'], muted=True) or '<tr><td colspan="5" class="center muted">无</td></tr>'}</tbody>
      </table></div>
    </details>
  </div>

  <div class="card" style="margin-top:12px">
    <div class="card-h"><h3>精选催化库（经语义复核，计入 A 轴）</h3><span class="muted">共 {len(cats)} 条｜所有行情数字一律由本地K线计算，新闻正文价格不直接抄入评分</span></div>
    <div class="filter-bar">
      <label>主题筛选 <select id="cat-theme-filter">{theme_opts}</select></label>
      <label>方向筛选 <select id="cat-pol-filter"><option value="all">全部（正+负）</option><option value="1">只看正向催化</option><option value="-1">只看负向风险/证伪</option></select></label>
      <input type="text" id="cat-q" class="search-in" placeholder="搜索标题、摘要关键词（如：关税 / PQC / 风险提示）…" />
      <span id="cat-count" class="muted"></span>
    </div>
    <div class="table-wrap"><table class="tbl">
      <thead><tr><th>首次公开可获知时间</th><th>题材</th><th>方向/新鲜性</th><th>催化内容、摘要与核验备注</th><th class="num">三子分</th><th>来源原文</th></tr></thead>
      <tbody id="cat-tbody">{''.join(cat_rows)}</tbody>
    </table></div>
  </div>

  <div class="two-col-equal" style="margin-top:12px">
    <div class="card">
      <div class="card-h"><h3>传闻 · 小作文 · 未证实预期隔离池</h3>{badge("永不直接入A分", "#fef3c7", "#92400e")}</div>
      <div class="rule-strip">隔离原则：微信群截图、无署名纪要、“据传某厂下大单”、无原始公告链接的二次转述，一律进入本隔离池，只作跟踪线索，<b>不给 A 轴加分</b>。只有拿到官方公告、权威媒体首发或官方数据原文后，才转为精选催化并记录真实公开时间。
        <br>第一阶段种子库采取宁缺毋滥原则，未把未核实传闻写入分数；新浪快流中的标题党同样只停留在下方粗筛区。</div>
    </div>
    <div class="card">
      <div class="card-h"><h3>新浪 7×24 实时归档说明</h3></div>
      <div class="kv-line">本地累计归档 <b>{esc(nmeta.get('archive_count', 0))}</b> 条｜本次运行新抓 <b>{esc(nmeta.get('new_this_run', 0))}</b> 条｜最新一条时间 <b>{esc(nmeta.get('latest_in_archive') or '-')}</b></div>
      <div class="kv-line">归档最早覆盖时间：{esc(nmeta.get('earliest_in_archive') or '-')}（新浪接口单次分页仅能回看近 1~2 天，故坚持每次更新增量落盘积累，绝不把后来的抓取时间冒充首发时间）。</div>
      <div class="kv-line">历史回填/初始种子条目的 <code>first_seen_at</code> 仅表示本模块首次抓到时刻；已存在 ID 每次更新只追加内容、<b>绝不覆盖原有 first_seen_at</b>。</div>
    </div>
  </div>

  <div class="card" style="margin-top:12px">
    <div class="card-h"><h3>新浪 7×24 关键词初筛流（自动匹配，未语义复核，<span class="down">不计入 A 轴</span>）</h3><span class="muted">命中种子题材关键词的近72小时快讯 {sum(1 for x in news_items if x.get('matched_themes'))} 条</span></div>
    <div class="filter-bar">
      <input type="text" id="news-q" class="search-in" placeholder="过滤快讯关键词（如：铜 / 昇腾 / 数据局 / 网安）…" style="width:340px" />
      <span class="muted">提示：自动匹配容易把“收评复述”“海外某公司无关动态”“旧闻回顾”匹配进来，仅作扫一眼的雷达补充。</span>
    </div>
    <div class="table-wrap" style="max-height:460px;overflow:auto"><table class="tbl">
      <thead><tr><th>发布时间 / 首次抓到</th><th>命中题材与关键词</th><th>快讯内容</th><th>链接</th></tr></thead>
      <tbody id="news-tbody">{''.join(news_rows)}</tbody>
    </table></div>
  </div>
</section>
"""


def stock_external_url(code: str) -> str:
    return ("https://gu.qq.com/sh" if code.startswith("6") else "https://gu.qq.com/sz") + code


def render_detail_panel(bundle: dict) -> str:
    live_by_id = {r["theme_id"]: r for r in bundle["live_results"]}
    themes_cfg = bundle["themes_cfg"]

    # pills 按雷达顺序展示
    pill_order = [r["theme_id"] for r in bundle["live_results"]]
    tmap_cfg = {t["id"]: t for t in themes_cfg}
    pills = []
    for idx, tid in enumerate(pill_order):
        r = live_by_id[tid]
        active = " active" if idx == 0 else ""
        dot_col = STAGE_FILL.get(r["stage"], "#94a3b8")
        pills.append(
            f'<button class="tpill{active}" data-theme-btn="{esc(tid)}"><i style="background:{dot_col}"></i>{esc(r["short_name"])}'
            f'<span class="tpill-sc">{r["sweet_score"]:.0f}</span></button>'
        )

    panels = []
    for idx, tid in enumerate(pill_order):
        r = live_by_id[tid]
        cfg = tmap_cfg[tid]
        active = " active" if idx == 0 else ""
        st = r["C"]["stats"]
        wv = r["B"]["wave"]
        layer_badges = {
            "core": badge("弹性核心", "#fee2e2", "#b91c1c"),
            "mid": badge("趋势中军", "#dbeafe", "#1d4ed8"),
            "follow": badge("扩散层", "#f1f5f9", "#475569"),
        }
        srows = []
        for s in sorted(r["stock_rows"], key=lambda x: ({"core": 0, "mid": 1, "follow": 2}.get(x["layer"], 3), -x["purity"])):
            st_b = (badge(f"{s['streak']}连板", "#dc2626", "#fff") if s["streak"] >= 2 else
                    (badge("涨停", "#ef4444", "#fff") if s["is_limit_up"] else (f'<span class="muted">近涨 {fmt_pct(s["high_gain_pct"],1)}</span>' if s["high_gain_pct"] is not None else "-")))
            turn_s = f'{s["turnover_pct"]:.1f}%' if s.get("turnover_pct") is not None else "-"
            mcap_s = f'{s["float_mcap_yi"]:.0f}亿' if s.get("float_mcap_yi") is not None else "-"
            amt_s = f'{s["amount_yi_q"]:.1f}' if s.get("amount_yi_q") is not None else f'{s["amount_yi_today"]:.1f}'
            srows.append(
                f'<tr class="stk-row" data-layer="{esc(s["layer"])}">'
                f'<td><a href="{stock_external_url(s["code"])}" target="_blank" rel="noopener noreferrer"><b>{esc(s["name"])}</b> <span class="muted">{esc(s["code"])}</span> ↗</a></td>'
                f'<td>{layer_badges.get(s["layer"], s["layer"])}</td>'
                f'<td class="num">{s["purity"]}</td>'
                f'<td class="num">{s["close"]:.3f}</td>'
                f'<td class="num"><b>{pct_span(s["chg_pct"])}</b></td>'
                f'<td class="num">{pct_span(s["open_gap_pct"])}</td>'
                f'<td class="num">{pct_span(s["ret5_pct"], 1)}</td>'
                f'<td class="num">{amt_s}亿</td>'
                f'<td class="num">{turn_s}</td>'
                f'<td class="num">{mcap_s}</td>'
                f'<td>{st_b}</td>'
                f'<td style="max-width:340px;white-space:normal" class="sub-note" >{esc(s["reason"])}</td></tr>'
            )
        excl_html = ""
        if r["excluded_stocks"]:
            excl_html = '<div class="tip-box" style="margin-top:8px"><b>自动剔除/未入池标的</b>：' + "；".join(f'{esc(x["name"])}({esc(x["code"])})：{esc(x["reason"])}' for x in r["excluded_stocks"]) + "</div>"

        gates_html = ""
        if r["gates"]:
            gates_html = '<div class="gate-list">' + "".join(f'<div class="gate-item"><b>[{esc(g["name"])}]</b> {esc(g["reason"])}</div>' for g in r["gates"]) + "</div>"
        warns_html = "".join(f'<li>{esc(w)}</li>' for w in r["warnings"])
        risk_badges = "".join(badge(x, "#fef2f2", "#991b1b") for x in (cfg.get("risk_flags") or []))

        panels.append(f"""
<div class="detail-panel{active}" data-theme-panel="{esc(tid)}">
  <div class="card">
    <div style="display:flex;justify-content:space-between;align-items:flex-start;flex-wrap:wrap;gap:10px">
      <div>
        <h2 style="margin:0;font-size:19px">{esc(cfg["name"])}</h2>
        <div class="sub-note">原型：{esc(r["archetype"])}｜本轮起点 wave_start = {esc(wv["wave_start_date"])}（当前 {esc(wv["wave_day_label"])}，本波相对沪深300超额 {fmt_pct(wv["ret_since_wave_ex_pct"])}，篮子绝对涨跌 {fmt_pct(wv["ret_since_wave_pct"])} vs 沪深300 {fmt_pct(wv["bench_since_wave_pct"])}）</div>
      </div>
      <div style="text-align:right">{stage_badge(r["stage"])} <span class="grade-big">{esc(r["grade"])}</span><div class="sub-note">埋伏契合分 <b class="sweet-num">{r["sweet_score"]}</b>｜数据 {esc(r["eval_date"])}</div></div>
    </div>
    {gates_html}
    {f'<ul class="warn-ul">{warns_html}</ul>' if warns_html else ''}
    <div class="abc-cards">
      <div class="abc-box"><div class="abc-t">A 催化质量（外部事实）</div><div class="abc-s">{r['A']['score']:.1f}</div><div class="abc-d">权{ r['A']['parts']['authority']:.0f} / 增{ r['A']['parts']['delta_eff']:.0f}(扣{ r['A']['parts']['risk_penalty']:.0f}) / 传{ r['A']['parts']['transmission_eff']:.0f} / 接力{ r['A']['parts']['relay']:.0f} / 鲜{ r['A']['parts']['freshness']:.0f}</div></div>
      <div class="abc-box"><div class="abc-t">B 预期差（越高越未透支）</div><div class="abc-s">{r['B']['score']:.1f}</div><div class="abc-d">事前空间{ r['B']['parts']['b1']:.0f} / 涨幅量能{ r['B']['parts']['b2']:.0f} / 开盘透支{ r['B']['parts']['b3']:.0f} / 日历距离{ r['B']['parts']['b4']:.0f}</div></div>
      <div class="abc-box"><div class="abc-t">C 盘面与资金确认（纯K线）</div><div class="abc-s">{r['C']['score']:.1f}</div><div class="abc-d">超额{ r['C']['parts']['c1_excess']:.0f} / 量能{ r['C']['parts']['c2_rel_vol']:.0f} / 梯队宽度{ r['C']['parts']['c3_breadth_ladder']:.0f} / 中军{ r['C']['parts']['c4_mid_army']:.0f} / 收盘{ r['C']['parts']['c5_close_pos']:.0f}</div></div>
      <div class="abc-box abc-ledger"><div class="abc-t">最早可执行买入时点</div><div style="font-size:20px;font-weight:700;margin:8px 0;color:#1d4ed8">{esc(r["entry_timing"]["next_trade_date"])} 开盘</div><div class="abc-d">不假设买在 {esc(r["eval_date"])} 收盘；禁新开仓={esc("是" if r["no_new_buy"] else "否")}｜持仓动作：{esc(r["holding_action"])}</div></div>
    </div>
    <div class="thesis-box">
      <div><b>逻辑内核：</b>{esc(cfg.get("thesis", ""))}</div>
      <div style="margin-top:5px"><b>受益边界（买什么不买什么）：</b>{esc(cfg.get("boundary", ""))}</div>
      <div style="margin-top:5px"><b>进场纪律：</b>{esc(cfg.get("entry_note", ""))}</div>
      <div style="margin-top:5px"><b>退出纪律：</b>{esc(cfg.get("exit_note", ""))}</div>
      <div style="margin-top:6px">{risk_badges}</div>
    </div>
  </div>

  <div class="card" style="margin-top:12px">
    <div class="card-h"><h3>120 交易日自建等权净值 vs 沪深300 与超额曲线</h3><span class="muted">鼠标在图上移动查看每日数值；红竖虚线 = 本轮起点，灰竖虚线 = 日历事件日</span></div>
    {svg_theme_chart(r["chart_series"], wv["wave_start_date"], cfg.get("event_date"), "d-" + tid)}
  </div>

  <div class="card" style="margin-top:12px">
    <div class="filter-bar">
      <h3 style="margin:0">成分股三层结构（共 {len(r["stock_rows"])} 只计分）</h3>
      <div class="chips layer-chips">
        <button class="chip active" data-lfilter="all">全部</button>
        <button class="chip" data-lfilter="core">弹性核心 core</button>
        <button class="chip" data-lfilter="mid">趋势中军 mid</button>
        <button class="chip" data-lfilter="follow">扩散层 follow</button>
      </div>
    </div>
    <div class="table-wrap"><table class="tbl stk-tbl">
      <thead><tr><th>名称 / 代码（腾讯行情外链）</th><th>层级</th><th class="num">纯度</th><th class="num">现价</th><th class="num">今日涨跌</th><th class="num">开盘跳空</th><th class="num">近5日涨跌</th><th class="num">成交额</th><th class="num">换手</th><th class="num">流通市值</th><th>涨停/高度</th><th>入选逻辑与业务边界</th></tr></thead>
      <tbody>{''.join(srows)}</tbody>
    </table></div>
    <div class="foot-note">个股外链跳转腾讯自选股页面（gu.qq.com）。不链接本地 8775/8777 的 /detail 接口，因为该接口只接受各自 watchlist 内标的，池外个股会返回 404。市值/换手/成交额取自腾讯最新报价快照，收益与涨停判定用前复权K线。</div>
    {excl_html}
  </div>
</div>
""")
    return f'<section id="panel-detail" class="sub-panel"><div class="theme-pills">{"".join(pills)}</div>{"".join(panels)}</section>'


MODE_LABELS = {
    "t1_open": ("T+1 开盘直接追", "T日收盘信号 → T+1开盘价直接买（最快，承担隔夜消息次日竞价高开与分歧盲盒）"),
    "t2_confirm": ("全量 T+2 确认买", "所有信号统一等 T+1 收盘承接确认（未破信号日收盘且无禁买/退出信号）→ T+2开盘买"),
    "layered": ("分层执行（研究主参考）", "L0 左侧预埋信号：T+1开盘直接埋伏（配左侧逻辑止损）；L1 右侧确认信号：等 T+1 承接确认后 T+2 开盘买"),
}


def render_sim_block(sm: dict, mode_key: str) -> str:
    label, desc = MODE_LABELS[mode_key]
    s = sm["summary"]
    tr_rows = []
    for t in sm["trades"]:
        tr_rows.append(
            f'<tr><td>{esc(t["signal_date"])}</td><td><b>{esc(t["entry_date"])}</b><div class="sub-note">开盘价</div></td>'
            f'<td>{esc(t["exit_date"])}<div class="sub-note">{esc(t["exit_basis"])}</div></td>'
            f'<td class="num">{t["holding_days"]}日</td><td>{esc(t["entry_stage"])}</td>'
            f'<td class="num">{pct_span(t["net_ret_pct"])}</td><td class="num">{pct_span(t["bench_ret_pct"])}</td><td class="num"><b>{pct_span(t["excess_pct"])}</b></td>'
            f'<td style="max-width:320px;white-space:normal" class="sub-note">{esc(t["exit_reason"])}</td></tr>'
        )
    if not tr_rows:
        tr_rows.append('<tr><td colspan="9" class="center muted">窗口内无已平仓交易（信号未通过或未触发买点），不强行制造交易</td></tr>')

    open_html = ""
    if sm.get("open_position"):
        op = sm["open_position"]
        open_html = (f'<div class="tip-box" style="margin-top:8px"><b>期末仍持仓（未平仓浮动，不计入上方已平仓胜率）</b>：'
                     f'于 {esc(op["entry_date"])} 开盘买入，截至 {esc(op["as_of"])} 浮动收益 <b class="{cls_pct(op["floating_total_ret_pct"])}">{fmt_pct(op["floating_total_ret_pct"])}</b>，'
                     f'计入期末总净值。共 {len(op["codes"])} 只可成交标的等权。</div>')
    sk_html = ""
    if sm.get("skipped_limit_opens"):
        names = "、".join(f'{x["name"]}({x["date"][5:]})' for x in sm["skipped_limit_opens"])
        sk_html = f'<div class="foot-note">🔒 开盘涨停不可成交已剔除（{len(sm["skipped_limit_opens"])} 只次）：{esc(names)}</div>'

    return f"""
<div class="sim-mode-box" data-sim-mode="{mode_key}">
  <div class="sim-mode-h"><b>{esc(label)}</b><span class="muted">{esc(desc)}</span></div>
  <div class="sim-kpis">
    <div>已平仓笔数 <b>{s["n_trades"]}</b></div>
    <div>超额胜率 <b>{(str(s["win_rate_excess_pct"]) + "%") if s["win_rate_excess_pct"] is not None else "-"}</b></div>
    <div>平仓平均超额 <b>{fmt_pct(s["avg_excess_pct"], 1) if s["avg_excess_pct"] is not None else "-"}</b></div>
    <div>区间总净值变动 <b class="{cls_pct(s["total_return_pct"])}">{fmt_pct(s["total_return_pct"], 1)}</b></div>
    <div>同期沪深300 <b class="{cls_pct(s["bench_return_pct"])}">{fmt_pct(s["bench_return_pct"], 1)}</b></div>
    <div>期末未平浮动 <b class="{cls_pct(s.get("open_unclosed_ret_pct"))}">{fmt_pct(s.get("open_unclosed_ret_pct"), 1)}</b></div>
    <div>确认未过取消 <b>{s.get("cancelled_count", 0)}</b> 次</div>
  </div>
  <div class="table-wrap"><table class="tbl mini-table">
    <thead><tr><th>信号日(收盘)</th><th>实际买入日</th><th>退出日/价格基准</th><th class="num">持有</th><th>入场阶段</th><th class="num">净收益</th><th class="num">基准</th><th class="num">超额</th><th>退出原因</th></tr></thead>
    <tbody>{''.join(tr_rows)}</tbody>
  </table></div>
  {open_html}{sk_html}
</div>
"""


def render_cases_panel(bundle: dict) -> str:
    cases = bundle["cases"]

    # 汇总表：三执行模式全样本横向对比
    sum_rows = []
    for mk in ("t1_open", "t2_confirm", "layered"):
        lbl, desc = MODE_LABELS[mk]
        cells = []
        all_trades = []
        nav_gains = []
        for c in cases:
            sm = c["sim_modes"][mk]
            s = sm["summary"]
            nav_gains.append(s["total_return_pct"])
            all_trades.extend(sm["trades"])
            fl_s = f'+{s["open_unclosed_ret_pct"]:.1f}%' if s["open_unclosed_ret_pct"] > 0 else f'{s["open_unclosed_ret_pct"]:.1f}%'
            cells.append(
                f'<td class="num">净{fmt_pct(s["total_return_pct"],1)}<div class="sub-note">平仓{s["n_trades"]}笔 / 浮{fl_s}</div></td>'
            )
        n_tot = len(all_trades)
        win_tot = round(sum(1 for t in all_trades if t["excess_pct"] > 0) / n_tot * 100, 1) if n_tot else None
        avg_ex_tot = round(sum(t["excess_pct"] for t in all_trades) / n_tot, 2) if n_tot else None
        avg_nav = round(sum(nav_gains) / len(nav_gains), 2) if nav_gains else 0.0
        sum_rows.append(
            f'<tr><td style="white-space:normal"><b>{esc(lbl)}</b><div class="sub-note" style="max-width:260px">{esc(desc)}</div></td>'
            + "".join(cells) +
            f'<td class="num">{n_tot}笔<br><span class="sub-note">胜率{win_tot if win_tot is not None else "-"}% / 均超{fmt_pct(avg_ex_tot,1) if avg_ex_tot is not None else "-"}</span><div class="sub-note">6例平均净值 {fmt_pct(avg_nav,1)}</div></td></tr>'
        )

    case_cards = []
    for c in cases:
        o10, o20 = c["outcome_10d"], c["outcome_20d"]
        grp_b = badge("用户正例", "#dcfce7", "#166534") if c["group"] == "positive" else (badge("用户反例实证", "#fee2e2", "#b91c1c") if c["group"] == "negative" else badge("补充对照样本", "#fef3c7", "#92400e"))
        src_links = " ".join(f'<a href="{esc(u)}" target="_blank" rel="noopener noreferrer">[{i+1}]原文 ↗</a>' for i, u in enumerate(c["sources"]))

        # 入场前瞻表
        te_rows = []
        for te in c["trades_entry"]:
            hs = te["horizons"]
            fe = te.get("fixed_exit")
            fe_txt = ""
            if fe:
                fe_txt = f'<div class="sub-note" style="color:#1d4ed8;font-weight:600">固定退出 {fe["exit_date"]}：净{fmt_pct(fe["port_ret_pct"])} / 超额 <b class="{cls_pct(fe["excess_pct"])}">{fmt_pct(fe["excess_pct"])}</b>（MAE {fmt_pct(fe["mae_pct"],1)}）</div>'
            te_rows.append(
                f'<tr><td style="white-space:normal;max-width:300px">{esc(te["label"])}{fe_txt}</td>'
                f'<td class="nowrap">{esc(te["entry_date"])}<br><span class="sub-note">{("开盘价" if te["entry_field"]=="open" else "收盘价")}买 · {te["n_bought"]}只</span></td>'
                f'<td class="num" title="入场日当日盘中最高价相对买入价 / 收盘价相对买入价 / 收盘距当日最高点回落">{pct_span(te["d0_open_to_high_avg_pct"],1)}<br>{pct_span(te["d0_open_to_close_avg_pct"],1)}<div class="sub-note">回落 {fmt_pct(te["d0_close_vs_high_avg_pct"],1)}</div></td>'
                f'{horizon_cell(hs["T+1"])}{horizon_cell(hs["T+5"])}{horizon_cell(hs["T+10"])}{horizon_cell(hs["T+20"])}{horizon_cell(hs["最新收盘"])}</tr>'
            )

        # 关键时点信号回放
        ks_rows = []
        for ks in c["key_snaps"]:
            ks_rows.append(
                f'<tr><td>{esc(ks["date"])}</td><td>{stage_badge(ks["stage"])}</td><td class="num">A{ks["A"]:.0f} / B{ks["B"]:.0f} / C{ks["C"]:.0f}</td>'
                f'<td class="num">{fmt_pct(ks["today_ex"],1)}</td><td class="num">{fmt_pct(ks["open_gap_med"],1)}% / CLV {ks["clv"]:.2f}</td>'
                f'<td>{esc(ks["grade"])}<div class="sub-note">{esc(ks["holding_action"])}</div></td></tr>'
            )

        # 全量逐日回放折叠行
        tl_rows = "".join(
            f'<tr><td>{esc(x["date"])}</td><td>{esc(x["stage"])}</td><td class="num">{x["A"]:.0f}/{x["B"]:.0f}/{x["C"]:.0f}</td><td class="num">{x["sweet"]:.1f}</td><td class="num">{fmt_pct(x["today_ex"],1)}</td><td class="num">{x["up_pct"]:.0f}%</td><td class="num">{x["n_lu"]}</td><td>{esc(x["holding_action"])}</td></tr>'
            for x in c["timeline"]
        )

        # 个股分化 top/bottom 摘要（以主口径 entry 的 T+10 超额排序）
        prim_te = c["trades_entry"][0]
        sd = prim_te["stocks_detail"]
        tops = "、".join(f'{x["name"]}({fmt_pct(x["T+10_ex_pct"],0)}{"" if x["T+10_complete"] else "*"})' for x in sd[:4])
        bots = "、".join(f'{x["name"]}({fmt_pct(x["T+10_ex_pct"],0)}{"" if x["T+10_complete"] else "*"})' for x in sd[-3:])

        lay_sm = c["sim_modes"]["layered"]
        case_cards.append(f"""
<div class="card case-card" id="cc-{esc(c['id'])}">
  <div class="case-h">
    <div><span class="case-title">{esc(c["title"])}</span> {grp_b}</div>
    <div class="outcome-badges">{outcome_badge(o10)} {outcome_badge(o20)}</div>
  </div>
  <div class="quote-bar">{esc(c["user_ref"])}</div>
  <div class="case-meta-grid">
    <div><b>波起点 / D0：</b>{esc(c["wave_start_date"])} / {esc(c["d0_date"])}｜观察股票数 {c["pool_size"]} 只（成分池口径见说明）</div>
    <div><b>事件时间线：</b>{esc(c["timeline_note"])}</div>
    <div><b>规律拆解：</b>{esc(c["why_it_mattered"])}</div>
    <div><b>参考原文：</b>{src_links}</div>
  </div>
  <div class="case-two-charts">
    <div class="mini-chart-box">{svg_excess_curve(o20, o10, c["id"])}</div>
    <div class="mini-chart-box">{svg_sim_curves(c["sim_modes"]["t1_open"], c["sim_modes"]["t2_confirm"], lay_sm)}</div>
  </div>

  <h4 class="sec-h">① 指定买点买入后的真实收益与超额（买入持有口径，不加杠杆，对比沪深300同字段收益）</h4>
  <div class="table-wrap"><table class="tbl mini-table">
    <thead><tr><th>买点口径说明</th><th>实际入场日</th><th class="num">入场日开→高 / 收 / 回落</th><th class="num">T+1超额</th><th class="num">T+5超额</th><th class="num">T+10超额</th><th class="num">T+20超额</th><th class="num">最新收盘超额</th></tr></thead>
    <tbody>{''.join(te_rows)}</tbody>
  </table></div>
  <div class="foot-note">悬停任意收益格查看具体日期、篮子收益、基准收益与MAE。标「未满Xd」单元格表示目标交易日尚未到达，只显示已过去的 X 个交易日实际结果（绝不外推）——例如 12/21 网安至今仅 9 个交易日。固定退出对照中的“收盘近似”对应14:50后了结近似收盘价。带 * 个股分化（最高 {esc(tops)}；最弱 {esc(bots)}）。</div>

  <h4 class="sec-h">② 点时信号回放（只用 ≤ 当日15:00 的新闻、日历与K线）</h4>
  <div class="table-wrap"><table class="tbl mini-table">
    <thead><tr><th>回放日期</th><th>当时信号阶段</th><th class="num">A / B / C</th><th class="num">当时超额</th><th class="num">竞价跳空P50 / CLV</th><th>当时评级与持仓动作</th></tr></thead>
    <tbody>{''.join(ks_rows)}</tbody>
  </table></div>
  <details style="margin-top:6px"><summary class="clickable">展开完整逐日信号回放明细（共 {len(c["timeline"])} 个交易日）</summary>
    <div class="table-wrap" style="max-height:300px;overflow:auto;margin-top:6px"><table class="tbl mini-table">
      <thead><tr><th>日期</th><th>阶段</th><th class="num">A/B/C</th><th class="num">契合分</th><th class="num">当日超额</th><th class="num">上涨占比</th><th class="num">涨停</th><th>持仓动作</th></tr></thead>
      <tbody>{tl_rows}</tbody>
    </table></div>
  </details>

  <h4 class="sec-h">③ 规则模拟明细（同一信号、三种固定执行时点对照；规则未按单个案例调参）</h4>
  <div class="sim-tabs-row">
    <button class="smtab" data-sim-target="lay-{c["id"]}" data-mode="layered">分层执行</button>
    <button class="smtab" data-sim-target="lay-{c["id"]}" data-mode="t1_open">全T+1开盘追</button>
    <button class="smtab" data-sim-target="lay-{c["id"]}" data-mode="t2_confirm">全T+2确认买</button>
  </div>
  <div id="lay-{c['id']}" class="sim-wrap">
    {render_sim_block(c["sim_modes"]["layered"], "layered")}
    {render_sim_block(c["sim_modes"]["t1_open"], "t1_open")}
    {render_sim_block(c["sim_modes"]["t2_confirm"], "t2_confirm")}
  </div>
</div>
""")

    return f"""
<section id="panel-cases" class="sub-panel">
  <div class="warn-banner">
    <b>⚠️ 样本极小 · 只做规则体检，不作统计显著性结论；第一阶段不建模拟仓、不自动交易。</b><br>
    1）本页只回放 6 个种子案例（用户 5 个原始例子 + PQC 首轮补充对照），样本极少，任何胜率或总净值都不能外推为策略真实胜率。<br>
    2）<b>成分池事后偏差说明</b>：MVP 阶段历史回放使用当前人工审核的纯度池回看（PQC 首轮单独指定 7 只纯 PQC 股）。K线价格、新闻公开时间、日历 known_from、信号计算严格只用 ≤ 当日 15:00 的信息（已通过 222 次物理截断对抗比对验证 100% 一致），但“今天选哪些股进观察池”本身在几个月前并未逐日落盘。自今日起每次更新都会保存 <code>data/snapshots/&#123;date&#125;.json</code>（含当日真实计分成分股代码），今后回看即使用当日快照池，彻底消除该偏差。<br>
    3）<b>执行纪律</b>：T 日收盘信号绝不按 T 日收盘价成交；开盘涨停（接近涨停价开盘）或停牌股票按不可成交剔除；双边交易成本按 15bp 扣除；日历/落地事件在落地前最后 1 个交易日于 14:50 后按收盘价近似止盈（明确标注近似）。
  </div>

  <div class="card" style="margin-bottom:12px">
    <div class="card-h"><h3>三种固定执行时点横向对照（左侧埋伏与右侧追买不能用同一确认标准）</h3></div>
    <div class="table-wrap"><table class="tbl mini-table">
      <thead><tr><th>执行模式</th>{"".join(f"<th class='num'>{esc(c['theme_short_name'])}</th>" for c in cases)}<th class="num">全部案例合计</th></tr></thead>
      <tbody>{''.join(sum_rows)}</tbody>
    </table></div>
    <div class="foot-note">注：每格「净」为该案例观察窗口内规则模拟组合总净值变动（含期末未平仓浮动，单独列在“浮”里，不混入已平仓胜率），「平仓n笔」只统计已卖出落袋的回合。6例平均净值是简单算术平均（非组合复利）。</div>
  </div>

  {''.join(case_cards)}

  <div class="card" style="margin-top:12px">
    <div class="card-h"><h3>方法论与局限声明（当前版本 v1 规则）</h3></div>
    <ul class="method-ul">
      <li><b>三轴正交防掩盖</b>：A（外部信息）不看股价；C（盘面）不看新闻（自检证明删光新闻 C 分完全不变）；B 衡量当前价格已定价多少预期。综合分 total_score 只作参考，排序用几何平均型的 sweet_score，防止一项满分掩盖另一项不及格。</li>
      <li><b>左侧与右侧止损分开</b>：左侧 L0 买入时本就在 MA10 下方或附近，若用“跌破MA10/C&lt;40”止损必然在 2 周发酵期被洗出（早期测试实测会被洗在厄尔尼诺 8/18 起涨前）。因此未升级 L0 仓只看日历落地、逻辑证伪、风险催化密集与浮亏 -8% 硬止损；升级到 L1/L2 后才切换趋势跟踪止损。</li>
      <li><b>左侧与右侧买点执行分开</b>：L1 右侧信号最怕隔夜利好次日竞价透支（全 T+1 追在网安 12/22 分歧买在高点）；但 L0 左侧信号次日微跌是常态，若一刀切要求“次日收盘必须 ≥ 信号日收盘”会把左侧买点全部筛掉。分层执行模式把两者分开处理，但它在震荡假突破样本（如光模块后续波段）依然会亏损，已如实展示。</li>
      <li><b>同花顺资金净流入不进总分</b>：THS 资金净流入无法历史逐日回放（分页 AJAX 需 hexin-v，第一页HTML可取但历史日期快照不存在），所以只作当日展示交叉参考。C 轴 100% 由 K 线和报价计算，保证点时回放同口径。</li>
    </ul>
  </div>
</section>
"""


# ── 实时追踪首页（① 实时追踪：仅「全部题材操作信号分级一览」单表） + ② 模拟仓 ──

RT_ACT_BRIEF = {
    "重仓入场": "6只×100万（600万）",
    "轻仓试错": "核心2+中军2 各50万（200万）",
    "提前埋伏": "核心2只 各50万（100万）",
    "清仓离场": "清仓全卖",
    "保持观察": "不入场",
}


def _rt_next_refresh_info(now_dt=None) -> dict:
    from datetime import datetime
    import live_strategy as _ls
    now_dt = now_dt or datetime.now()
    today = now_dt.strftime("%Y-%m-%d")
    hms = now_dt.strftime("%H:%M:%S")
    is_td = sc_next_refresh_helper("is_td", today)
    next_d, next_hm = None, None
    if is_td:
        for hm in _ls.SLOT_TIMES:
            if hms < f"{hm}:10":
                next_d, next_hm = today, hm
                break
    if not next_d:
        next_d, next_hm = sc_next_refresh_helper("next_td", today), _ls.SLOT_TIMES[0]
    target_dt = datetime.strptime(f"{next_d} {next_hm}:00", "%Y-%m-%d %H:%M:%S")
    delta_s = max(0, int((target_dt - now_dt).total_seconds()))
    hh, rem = divmod(delta_s, 3600)
    mm, ss = divmod(rem, 60)
    day_tag = "今日" if next_d == today else next_d
    return {"next_date": next_d, "next_slot": next_hm, "text": f"{day_tag} {next_hm}（约 {hh}小时{mm:02d}分后）", "epoch": int(target_dt.timestamp())}


def sc_next_refresh_helper(kind: str, dstr: str):
    import scoring as _sc
    if kind == "is_td":
        return _sc.is_trading_day(dstr)
    return _sc.next_trading_day(dstr, include_self=False)


def _act_badge(action: str, big: bool = False) -> str:
    import live_strategy as ls_b
    m = ls_b.action_meta(action)
    if big:
        return (f'<span style="display:inline-block;padding:8px 22px;border-radius:10px;font-size:28px;font-weight:800;'
                f'letter-spacing:1px;background:{m["bg"]};color:{m["color"]};border:2px solid {m["border"]};line-height:1.25">{esc(action)}</span>')
    return badge(action, m["bg"], m["color"], m["border"])


def _fmt_wan(v, digits: int = 2) -> str:
    try:
        return f"{float(v) / 10000:,.{digits}f}"
    except Exception:  # noqa: BLE001
        return "-"


def _ret5_live(pick: dict, lq: dict | None):
    """把 5 日涨跌幅滚动到最新价口径：(1+ret5_sig) × (1+今涨最新) ÷ (1+信号时今涨) − 1。"""
    r5 = pick.get("ret5_pct")
    if r5 is None:
        return None
    if not lq or lq.get("chg_pct") is None or pick.get("chg_pct") is None:
        return r5
    try:
        lc = float(lq["chg_pct"])
        s0 = float(pick["chg_pct"])
    except Exception:  # noqa: BLE001
        return r5
    if (1.0 + s0 / 100.0) <= 0.05:
        return r5
    try:
        return ((1.0 + float(r5) / 100.0) * (1.0 + lc / 100.0) / (1.0 + s0 / 100.0) - 1.0) * 100.0
    except Exception:  # noqa: BLE001
        return r5


def _render_equity_svg(equity_series: list[dict], init_cash: float) -> str:
    if not equity_series or len(equity_series) < 2:
        init_w = init_cash / 10000.0
        return f'''<div style="height:190px;display:flex;flex-direction:column;align-items:center;justify-content:center;background:#f8fafc;border:1px dashed #cbd5e1;border-radius:8px;color:#64748b;font-size:12.5px">
          <div style="font-size:26px;font-weight:800;color:#1e293b;margin-bottom:4px">{init_w:,.0f} 万元</div>
          <div>初始净值基准线 {init_w:.0f} 万（资金上限 1 亿元）</div>
          <div style="margin-top:6px;font-size:11.5px">模拟仓净值曲线将随正式信号执行与盘中估值自动绘制</div>
        </div>'''
    pts = equity_series[-120:]
    vals = [float(p["equity"]) for p in pts]
    vmin = min(min(vals), init_cash)
    vmax = max(max(vals), init_cash)
    if vmax - vmin < 1.0:
        vmax = init_cash * 1.01
        vmin = init_cash * 0.99
    pad = (vmax - vmin) * 0.12
    vmin -= pad
    vmax += pad
    W, H, L, R, T, B = 620, 195, 58, 16, 14, 30
    iw, ih = W - L - R, H - T - B

    def xy(i, v):
        x = L + (iw * i / max(1, len(pts) - 1))
        y = T + ih * (1 - (v - vmin) / (vmax - vmin))
        return x, y

    base_y = T + ih * (1 - (init_cash - vmin) / (vmax - vmin))
    coords = [xy(i, v) for i, v in enumerate(vals)]
    poly = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    area = f"{L},{T+ih} " + poly + f" {L+iw},{T+ih}"
    lx, ly = coords[-1]
    last_eq = vals[-1]
    up_col = "#dc2626" if last_eq >= init_cash else "#16a34a"
    dates_lbl = pts[-1]["ts"][5:16]
    circles = "".join(
        f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5" fill="transparent"><title>{esc(p["ts"])} 净值 {p["equity"]/10000:,.2f}万 (盈亏 {p["pnl"]/10000:+,.2f}万)</title></circle>'
        for (x, y), p in zip(coords, pts)
    )
    return f'''<svg viewBox="0 0 {W} {H}" style="width:100%;height:auto;display:block;background:#fff;border:1px solid #e5eaf1;border-radius:8px">
      <line x1="{L}" y1="{base_y:.1f}" x2="{L+iw}" y2="{base_y:.1f}" stroke="#94a3b8" stroke-dasharray="4,3" stroke-width="1"/>
      <polygon points="{area}" fill="{up_col}" opacity="0.08"/>
      <polyline points="{poly}" fill="none" stroke="{up_col}" stroke-width="2.2"/>
      {circles}
      <circle cx="{lx:.1f}" cy="{ly:.1f}" r="3.5" fill="{up_col}"/>
      <text x="{L-6}" y="{T+6}" text-anchor="end" font-size="10" fill="#64748b">{vmax/10000:,.1f}万</text>
      <text x="{L-6}" y="{T+ih}" text-anchor="end" font-size="10" fill="#64748b">{vmin/10000:,.1f}万</text>
      <text x="{L-6}" y="{base_y+3:.1f}" text-anchor="end" font-size="10" fill="#64748b">{init_cash/10000:,.0f}万</text>
      <text x="{L}" y="{H-8}" font-size="10" fill="#64748b">{esc(pts[0]["ts"][:10])}</text>
      <text x="{L+iw}" y="{H-8}" text-anchor="end" font-size="10" fill="#64748b">截至 {esc(dates_lbl)}｜最新 {last_eq/10000:,.2f}万</text>
    </svg>'''


def _load_rt_ctx(bundle: dict) -> dict:
    import copy as _copy
    import time as _time
    from datetime import datetime as _dt
    import live_strategy as ls_b

    ddir = HERE / "data"

    def _rj(name, default=None):
        fp = ddir / name
        if not fp.exists():
            return _copy.deepcopy(default) if default is not None else None
        try:
            return json.loads(fp.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return _copy.deepcopy(default) if default is not None else None

    rt_state = _rj("rt_state.json", {}) or {}
    acct = _rj("sim_account.json", None)
    now_s = _dt.now().strftime("%Y-%m-%d %H:%M:%S")
    acct_is_new = False
    if not acct:
        acct = ls_b.init_account(now_s)
        acct_is_new = True
    else:
        acct = ls_b.ensure_account_v2(copy.deepcopy(acct), now_s)

    cur_official = ls_b.upgrade_legacy_signal(rt_state.get("current_official"))
    preview = ls_b.upgrade_legacy_signal(rt_state.get("latest_preview"))
    latest_quotes = rt_state.get("latest_quotes") or {}
    hb = _rj("rt_heartbeat.json", {}) or {}
    daemon_alive = bool(hb.get("running")) and (_time.time() - float(hb.get("epoch", 0) or 0) < 120)

    if not cur_official and not preview:
        preview = ls_b.decide_signals(bundle["live_results"], acct, now_s, "收盘预案预览（未交易）", is_official=False,
                                      signal_id=f"fallback_{now_s}")

    sig = cur_official or preview
    is_preview_main = cur_official is None
    acct_m = _copy.deepcopy(acct)
    pseudo_q = {c: {"price": q.get("price")} for c, q in latest_quotes.items() if q and q.get("price")}
    st = ls_b.mark_account(acct_m, pseudo_q, now_s)
    nri = _rt_next_refresh_info()
    return {
        "rt_state": rt_state, "acct": acct, "acct_m": acct_m, "acct_is_new": acct_is_new,
        "cur_official": cur_official, "preview": preview, "sig": sig, "is_preview_main": is_preview_main,
        "latest_quotes": latest_quotes, "hb": hb, "daemon_alive": daemon_alive, "st": st, "nri": nri, "now_s": now_s,
    }


def _rt_countdown_script() -> str:
    import scoring as _sc_rt
    import live_strategy as _ls
    hol_js = json.dumps(sorted(_sc_rt._holiday_set()), ensure_ascii=False)
    slots_js = json.dumps(_ls.SLOT_TIMES, ensure_ascii=False)
    return f"""<script>
(function(){{
  var hol = {{}}; ({hol_js}).forEach(function(d){{ hol[d]=1; }});
  var SLOTS = {slots_js};
  function pad(n){{ return (n<10?'0':'')+n; }}
  function fmtD(d){{ return d.getFullYear()+'-'+pad(d.getMonth()+1)+'-'+pad(d.getDate()); }}
  function isTD(d){{ var w=d.getDay(); return w>=1 && w<=5 && !hol[fmtD(d)]; }}
  function slotDate(d, hm){{ var p=hm.split(':'); return new Date(d.getFullYear(), d.getMonth(), d.getDate(), parseInt(p[0],10), parseInt(p[1],10), 10); }}
  function tick(){{
    var now = new Date();
    var target = null;
    if (isTD(now)) {{
      for (var i=0;i<SLOTS.length;i++) {{ var t=slotDate(now, SLOTS[i]); if (now < t) {{ target=t; break; }} }}
    }}
    if (!target) {{
      var d = new Date(now.getFullYear(), now.getMonth(), now.getDate()+1);
      var guard = 0;
      while (!isTD(d) && guard < 60) {{ d = new Date(d.getFullYear(), d.getMonth(), d.getDate()+1); guard++; }}
      target = slotDate(d, SLOTS[0]);
    }}
    var sec = Math.max(0, Math.floor((target - now)/1000));
    var days = Math.floor(sec/86400); sec %= 86400;
    var hh = Math.floor(sec/3600), mm = Math.floor((sec%3600)/60);
    var cd = (days>0 ? days+'天' : '') + hh + '小时' + pad(mm) + '分后';
    var label = (fmtD(target) === fmtD(now) ? '今日 ' : fmtD(target)+' ') + pad(target.getHours()) + ':' + pad(target.getMinutes());
    var el = document.getElementById('rt-next-refresh-txt');
    if (el) el.textContent = label + '（约 ' + cd + '）';
  }}
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', tick);
  else tick();
  setInterval(tick, 1000);
}})();
</script>"""


def render_rt_panel(bundle: dict, ctx: dict | None = None) -> str:
    """① 实时追踪首页：只保留一张「全部题材操作信号分级一览」表（多题材并行：所有信号题材都标本轮执行）。"""
    import live_strategy as ls_b
    ctx = ctx or _load_rt_ctx(bundle)
    sig = ls_b.upgrade_legacy_signal(ctx["sig"])
    is_preview_main = ctx["is_preview_main"]
    latest_quotes = ctx["latest_quotes"]
    st = ctx["st"]
    hb = ctx["hb"]
    daemon_alive = ctx["daemon_alive"]
    nri = ctx["nri"]

    buy_plans = sig.get("buy_plans") or []
    exit_plans = sig.get("exit_plans") or []
    buy_by_tid = {bp["theme_id"]: bp for bp in buy_plans}
    exit_by_tid = {ep["theme_id"]: ep for ep in exit_plans}
    bp_targets_by_tid = {bp["theme_id"]: {t["code"]: t for t in (bp.get("plan") or {}).get("targets", [])} for bp in buy_plans}

    # 跨分仓持仓：code -> [rows...]
    held_by_code = {}
    for r in (st.get("pos_rows") or []):
        held_by_code.setdefault(r["code"], []).append(r)

    exec_res = sig.get("exec_result") or {}
    fill_by_key = {}
    sell_ok_by_key = {}
    sell_fail_by_key = {}
    theme_fill_cnt = {}
    if not is_preview_main:
        for f in (exec_res.get("fills") or []):
            tid = f.get("theme_id")
            if not tid:
                continue
            d = theme_fill_cnt.setdefault(tid, {"buy_ok": 0, "buy_fail": 0, "sell_ok": 0, "sell_fail": 0})
            sv_key = f.get("sleeve")
            if not sv_key and tid in buy_by_tid:
                sv_key = buy_by_tid[tid]["action"]   # 兼容旧版单主选信号（成交回显无 sleeve 字段）
            if f.get("side") == "买":
                d["buy_ok" if f.get("ok") else "buy_fail"] += 1
                fill_by_key.setdefault((tid, sv_key, f.get("code")), f)
            else:
                d["sell_ok" if f.get("ok") else "sell_fail"] += 1
                if f.get("ok"):
                    sell_ok_by_key[(tid, f.get("code"))] = sell_ok_by_key.get((tid, f.get("code")), 0) + 1
                else:
                    sell_fail_by_key.setdefault((tid, f.get("code")), f)

    if daemon_alive:
        sched_badge = badge(f"定时器值守中 (PID {hb.get('pid')}) · 检测于 {str(hb.get('ts', ''))[11:16]}", "#dcfce7", "#15803d", "#86efac")
    else:
        sched_badge = badge("定时器未运行（python rt_service.py start 启动）", "#fef3c7", "#b45309", "#fcd34d")

    parallel_txt = "多题材并行" if sig.get("multi") else "单主选（旧规则，自 2027-01-04 09:25 起为多题材并行）"
    mode_txt = (f"正式档位 {sig.get('slot_label') or ''} · {parallel_txt} · 已驱动模拟仓" if not is_preview_main else f"预案预览（未交易）· {parallel_txt}")

    board = sig.get("theme_board") or []
    lr_map = {r["theme_id"]: r for r in bundle.get("live_results", [])}
    tb_rows = []
    for b in board:
        action = b["action"]
        tid = b["theme_id"]
        bp = buy_by_tid.get(tid)
        ep = exit_by_tid.get(tid)
        is_exec_row = bool(bp or ep or b.get("is_exec"))
        exec_kind = "buy" if bp else ("exit" if ep else b.get("exec_kind"))
        picks = b.get("picks")
        if not picks:
            rr = lr_map.get(tid)
            picks = ls_b.build_layer_picks(rr) if rr else {}

        if bp:
            plan_map = bp_targets_by_tid.get(tid, {})
        elif ep:
            plan_map = {}
        else:
            try:
                plan_map = {t["code"]: t for t in ls_b.plan_for_action(action, picks).get("targets", [])}
            except Exception:  # noqa: BLE001
                plan_map = {}

        brief = RT_ACT_BRIEF.get(action, "")
        fc = theme_fill_cnt.get(tid) or {}
        if is_exec_row:
            if exec_kind == "exit" or action == ls_b.ACT_EXIT:
                brief = "清仓全卖（仅该题材）"
                if not is_preview_main and exec_res:
                    brief += f" · 已执行：卖{fc.get('sell_ok', 0)}笔" + (f"/未成{fc.get('sell_fail', 0)}" if fc.get("sell_fail") else "")
            elif not is_preview_main and exec_res:
                brief += f" · 已执行：买{fc.get('buy_ok', 0)}笔" + (f"/未成{fc.get('buy_fail', 0)}" if fc.get("buy_fail") else "")
            else:
                brief += " · 本轮计划执行"
        elif action == ls_b.ACT_EXIT:
            nh_theme = sum(int(v) for r in (st.get("pos_rows") or []) if r.get("theme_id") == tid for v in [1])
            brief = "清仓全卖" + (f"（该题材持仓 {nh_theme} 只）" if nh_theme else "（当前无持仓）")

        main_tag = ""
        if is_exec_row:
            main_tag = ' <span class="rb-tag rb-main">本轮执行</span>' + (' <span class="rb-tag rb-pre">预览</span>' if is_preview_main else "")
        hs = b.get("held_sleeves") or sorted({r["sleeve_label"] for r in (st.get("pos_rows") or []) if r.get("theme_id") == tid})
        held_tag = (f' <span class="rb-tag rb-held" title="分仓持有：{esc("、".join(hs))}">持仓中</span>' if (b.get("held_in_sim") or hs) else "")
        sweet_cls = " row-sweet" if b.get("is_sweet") else ""
        main_cls = " rt-main-row" if is_exec_row else ""

        def _layer_cell(lay):
            xs = picks.get(lay) or []
            if not xs:
                return '<span class="muted">—</span>'
            out = []
            for x in xs:
                code = x["code"]
                t_info = plan_map.get(code) or {}
                per_amt = t_info.get("per_amt")
                rows_h = held_by_code.get(code) or []
                hp = rows_h[0] if rows_h else None
                lq = latest_quotes.get(code) or {}
                chg = lq.get("chg_pct") if lq.get("chg_pct") is not None else x.get("chg_pct")
                r5 = _ret5_live(x, lq)
                if action == ls_b.ACT_EXIT:
                    atxt, acls = ("全卖", "sb-a-sell") if hp else ("若持有→卖", "sb-a-ghost")
                elif per_amt:
                    atxt, acls = f"买{per_amt / 10000:.0f}万", "sb-a-buy"
                elif hp:
                    atxt, acls = "持有", "sb-a-hold"
                else:
                    atxt, acls = "观察", "sb-a-watch"
                fill_h = ""
                if is_exec_row and not is_preview_main and exec_res:
                    if exec_kind == "buy" and per_amt:
                        fl = fill_by_key.get((tid, action, code))
                        if fl is not None:
                            if fl.get("ok"):
                                fill_h = '<span class="sb-fill ok">成交</span>'
                            else:
                                fill_h = f'<span class="sb-fill no" title="{esc(fl.get("reason", ""))}">未成</span>'
                    elif exec_kind == "exit":
                        cnt = sell_ok_by_key.get((tid, code), 0)
                        fl = sell_fail_by_key.get((tid, code))
                        if cnt:
                            fill_h = f'<span class="sb-fill ok">成交{"×" + str(cnt) if cnt > 1 else ""}</span>'
                        elif fl is not None:
                            fill_h = f'<span class="sb-fill no" title="{esc(fl.get("reason", ""))}">未成</span>'
                hold_h = ""
                if rows_h:
                    svs = "、".join(f'{r["sleeve_label"]} {r["mv"] / 10000:.1f}万' for r in rows_h)
                    tot_qty = sum(int(r["qty"]) for r in rows_h)
                    hold_h = f'<span class="sb-hold" title="模拟仓分仓持有：{esc(svs)}（合计 {tot_qty:,} 股）">持</span>'
                lu_h = '<span class="sb-lu">停</span>' if x.get("is_limit_up") else ""
                px = lq.get("price") if lq.get("price") else x.get("close")
                px_s = (f"{px:.3f}" if code.startswith(("15", "51", "58", "56")) else f"{px:.2f}") if px else "—"
                tip = f"{x['name']} {code}｜纯度 {x.get('purity', '—')}｜现价 {px_s}｜今 {fmt_pct(chg, 2)}｜5日 {fmt_pct(r5, 2)}"
                out.append(
                    f'<div class="sb-line" title="{esc(tip)}">'
                    f'<span class="sb-nm"><a href="{esc(stock_external_url(code))}" target="_blank" rel="noopener">{esc(x["name"])}</a>{hold_h}{lu_h}</span>'
                    f'<span class="sb-p {cls_pct(chg)}">{esc(fmt_pct(chg, 1))}</span>'
                    f'<span class="sb-p5 {cls_pct(r5)}">5日 {esc(fmt_pct(r5, 1))}</span>'
                    f'<span class="sb-act {acls}">{esc(atxt)}</span>{fill_h}'
                    f'</div>'
                )
            return "".join(out)

        tb_rows.append(f'''<tr class="{sweet_cls.strip()}{main_cls}" data-theme="{esc(tid)}">
          <td class="rb-theme"><a href="#detail" data-open-theme="{esc(tid)}" class="theme-link">{esc(b['short_name'])}</a>{main_tag}{held_tag}<div class="sub-note">{esc(b['stage'])} · {esc(b.get('grade', ''))}</div></td>
          <td class="rb-act">{_act_badge(action)}<div class="rb-brief">{esc(brief)}</div></td>
          <td class="num"><b>{b["A"]:.0f}</b></td>
          <td class="num"><b>{b["B"]:.0f}</b></td>
          <td class="num"><b>{b["C"]:.0f}</b></td>
          <td class="num sweet-num">{b["sweet_score"]:.1f}</td>
          <td class="rb-stk">{_layer_cell("core")}</td>
          <td class="rb-stk">{_layer_cell("mid")}</td>
          <td class="rb-stk">{_layer_cell("follow")}</td>
          <td class="rb-reason">{esc(b["reason"])}</td>
        </tr>''')

    preview_notice = ""
    if is_preview_main:
        next_td = sc_next_refresh_helper("next_td", bundle["meta"].get("eval_date", ctx["now_s"][:10]))
        preview_notice = (f'<div class="rt-preview-note">当前为收盘预案预览（未交易，基于 {esc(sig.get("eval_date") or bundle["meta"]["eval_date"])} 收盘数据）；'
                          f'模拟仓分三类策略分仓（重仓入场 {ls_b.SLEEVE_ALLOC[ls_b.ACT_HEAVY] / 1e4:,.0f} 万 / 轻仓试错 {ls_b.SLEEVE_ALLOC[ls_b.ACT_LIGHT] / 1e4:,.0f} 万 / 提前埋伏 {ls_b.SLEEVE_ALLOC[ls_b.ACT_EARLY] / 1e4:,.0f} 万），'
                          f'<b>有买入信号的题材都会并行执行</b>；首个正式信号将于 <b>{esc(next_td)} 09:25</b> 起每 30 分钟由后台定时器自动生成并驱动模拟仓。</div>')

    slots_txt = " / ".join(ls_b.SLOT_TIMES)
    return f'''<section class="sub-panel active" id="panel-rt">
  <div class="card rt-home-card">
    <div class="rt-home-head">
      <div>
        <h3 style="display:inline">全部 {len(board)} 个题材操作信号分级一览</h3>
        <span class="rt-sig-meta">信号：{esc(str(sig.get("ts", ""))[:16])} · {esc(mode_txt)}</span>
      </div>
      <div class="rt-home-meta">
        <span class="rt-chip-s">下次自动刷新：<b id="rt-next-refresh-txt">{esc(nri["text"])}</b></span>
        {sched_badge}
      </div>
    </div>
    {preview_notice}
    <div class="table-wrap"><table class="tbl rt-board-tbl">
      <thead><tr>
        <th class="rb-theme">题材 / 阶段</th>
        <th class="rb-act">操作结论 / 动作</th>
        <th class="num rb-num">A</th><th class="num rb-num">B</th><th class="num rb-num">C</th><th class="num rb-sweet">甜点分</th>
        <th class="rb-stk-w">弹性核心 2</th><th class="rb-stk-w">趋势中军 2</th><th class="rb-stk-w">扩散后排 2</th>
        <th class="rb-reason">判定依据</th>
      </tr></thead>
      <tbody>{''.join(tb_rows)}</tbody>
    </table></div>
    <div class="foot-note">
      口径：交易日 <b>{esc(slots_txt)}</b> 每 30 分钟自动刷新一档（09:25 起、午休跳过、14:55 收盘前最后一档，<b>收盘后不刷新</b>）；每档给出各题材分级与动作，
      <b>所有「重仓入场 / 轻仓试错 / 提前埋伏」题材的信号都会并行买入</b>（分别记入三个独立策略分仓：重仓入场 / 轻仓试错 / 提前埋伏，各自独立现金·持仓·流水·净值，便于逐策略复盘调优）；
      持仓题材按各自分轨纪律独立触发「清仓离场」（只卖该题材持仓，不连坐其他题材/分仓）。保持观察题材不买入。
      个股「今」= 最新报价涨跌幅，「5日」= 近 5 个交易日涨跌幅（随最新价滚动，最新一次 = {esc(str(sig.get("ts", ""))[11:16])}）；
      <span class="sb-hold">持</span> = 模拟仓当前持有（悬停看各分仓持仓），<span class="sb-lu">停</span> = 涨停/停牌标记（涨停买不进）。
      <span class="sb-act sb-a-buy">买</span> 目标买入、<span class="sb-act sb-a-sell">卖</span> 卖出、<span class="sb-act sb-a-hold">持有</span> 已持有跟踪、<span class="sb-act sb-a-watch">观察</span> 不入场。
      <span class="rb-tag rb-main">本轮执行</span> = 该题材本轮有买入或清仓计划并已驱动（预览时未交易）。
    </div>
  </div>
</section>
{_rt_countdown_script()}'''


def render_sim_panel(bundle: dict, ctx: dict | None = None) -> str:
    """② 模拟仓：合计 KPI + 三类策略分仓独立记账（重仓入场/轻仓试错/提前埋伏）+ 持仓/净值/执行明细/历史/流水/规则。"""
    import live_strategy as ls_b
    ctx = ctx or _load_rt_ctx(bundle)
    sig = ls_b.upgrade_legacy_signal(ctx["sig"])
    is_preview_main = ctx["is_preview_main"]
    st = ctx["st"]
    acct = ctx["acct"]
    daemon_alive = ctx["daemon_alive"]
    hb = ctx["hb"]
    nri = ctx["nri"]
    rt_state = ctx["rt_state"]
    cur_official = ctx["cur_official"]
    preview = ctx["preview"]

    action = sig["action"]
    am = ls_b.action_meta(action)
    meta_b = sig.get("action_meta") or am
    buy_plans = sig.get("buy_plans") or []
    exit_plans = sig.get("exit_plans") or []
    sleeve_stats = st.get("sleeve_stats") or {}

    ddir = HERE / "data"

    def _rj(name, default=None):
        fp = ddir / name
        if not fp.exists():
            return default
        try:
            return json.loads(fp.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return default

    if daemon_alive:
        sched_badge = badge(f"定时器值守中 (PID {hb.get('pid')}) · 检测于 {str(hb.get('ts', ''))[11:16]}", "#dcfce7", "#15803d", "#86efac")
    else:
        sched_badge = badge("定时器未运行（python rt_service.py start 启动）", "#fef3c7", "#b45309", "#fcd34d")

    exec_badge_html = ""
    exec_res = sig.get("exec_result")
    if exec_res and not is_preview_main:
        exec_badge_html = f'<div style="margin-top:8px;font-size:12.5px">本次模拟仓执行：<b>{esc(exec_res.get("summary_text", ""))}</b></div>'
        if exec_res.get("fills"):
            nf = len(exec_res["fills"])
            nok = sum(1 for f in exec_res["fills"] if f.get("ok"))
            exec_badge_html += f'<div class="sub-note">执行明细 {nf} 条（成交 {nok} 条 / 未成交或跳过 {nf - nok} 条），见下方「最近一次信号执行明细」</div>'
    elif is_preview_main:
        exec_badge_html = f'<div style="margin-top:8px;font-size:12.5px;color:#475569">本次计划动作：{esc(sig["plan"]["summary"])}</div>'
    else:
        exec_badge_html = f'<div style="margin-top:8px;font-size:12.5px">计划动作：{esc(sig["plan"]["summary"])}</div>'

    drift_html = ""
    if not is_preview_main and preview:
        def _sig_key(s):
            return (tuple(sorted((bp["theme_id"], bp["action"]) for bp in (s.get("buy_plans") or []))),
                    tuple(sorted(ep["theme_id"] for ep in (s.get("exit_plans") or []))))
        if _sig_key(preview) != _sig_key(cur_official) or preview.get("action") != cur_official.get("action"):
            drift_html = f'''<div class="rule-strip" style="border-left-color:#f59e0b;background:#fffbeb;margin-top:8px;margin-bottom:0">
              即时参考（手动更新测算、<b>未触发交易</b>）：{esc(preview.get("plan", {}).get("summary", ""))}
              （生成于 {esc(preview["ts"])}）。正式执行仍以本轮正式定时信号 <b>{esc(cur_official.get("slot_label"))}</b>（{esc(cur_official["ts"])}）为准。
            </div>'''
        else:
            drift_html = f'''<div class="foot-note">注：手动即时测算结论与当前生效正式信号一致（生成于 {esc(preview["ts"])}，未额外交易）。</div>'''

    # 本轮计划列表（多题材）
    plan_lines = []
    for bp in buy_plans:
        plan_lines.append(
            f'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:5px 0">'
            f'{_act_badge(bp["action"])}'
            f'<a href="#detail" data-open-theme="{esc(bp["theme_id"])}" style="font-size:15px;font-weight:800;color:#1e293b">{esc(bp["name"])}</a>'
            f'{stage_badge(bp.get("stage", ""))}<span class="grade-sm">{esc(bp.get("grade", ""))}</span>'
            f'<span class="rt-chip">A {bp["A"]:.0f} · B {bp["B"]:.0f} · C {bp["C"]:.0f}</span>'
            f'<span style="font-size:12px;color:#475569">{esc(bp["plan"]["summary"])}</span>'
            f'</div>')
    for ep in exit_plans:
        plan_lines.append(
            f'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:5px 0">'
            f'{_act_badge(ls_b.ACT_EXIT)}'
            f'<a href="#detail" data-open-theme="{esc(ep["theme_id"])}" style="font-size:15px;font-weight:800;color:#1e293b">{esc(ep["name"])}</a>'
            f'<span style="font-size:12px;color:#475569">{esc(ep["plan"]["summary"])}</span>'
            f'</div>')
    if plan_lines:
        banner_themes_html = "".join(plan_lines)
    else:
        # 保持观察（或旧版单结论无计划）：沿用单主题展示
        banner_themes_html = (
            f'<div style="display:flex;align-items:baseline;gap:10px;flex-wrap:wrap">'
            f'<span style="font-size:13px;color:#64748b">相关题材：</span>'
            f'<a href="#detail" data-open-theme="{esc(sig["theme_id"])}" style="font-size:22px;font-weight:800;color:#1e293b">{esc(sig["theme_name"])}</a>'
            f'{stage_badge(sig.get("stage", ""))}<span class="grade-big">{esc(sig.get("grade", ""))}</span></div>'
            f'<div style="display:flex;gap:10px;flex-wrap:wrap;margin-top:10px;font-size:12.5px">'
            f'<span class="rt-chip">A 外部催化 <b>{sig["A"]:.1f}</b></span>'
            f'<span class="rt-chip">B 预期差 <b>{sig["B"]:.1f}</b></span>'
            f'<span class="rt-chip">C 盘面承接 <b>{sig["C"]:.1f}</b></span>'
            f'<span class="rt-chip">甜点位分 <b>{sig.get("sweet_score", 0):.1f}</b></span></div>')

    banner_html = f'''
  <div class="rt-banner" style="border-left:6px solid {am["color"]};background:linear-gradient(135deg, {am["bg"]} 0%, #ffffff 55%)">
    <div class="rt-banner-main">
      <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:8px">
        <span style="font-size:12px;font-weight:700;color:#475569;letter-spacing:1px">当前操作结论</span>
        {_act_badge(action, big=True)}
        {badge(sig.get("mode_label", "预览"), meta_b["bg"], meta_b["color"], meta_b["border"])}
        {badge("三类策略分仓独立记账", "#eef2ff", "#3730a3", "#a5b4fc")}
      </div>
      {banner_themes_html}
      {exec_badge_html}
      {drift_html}
    </div>
    <div class="rt-banner-side">
      <div class="kv-line"><b>信号时点：</b>{esc(sig["ts"])}</div>
      <div class="kv-line"><b>信号档位：</b>{esc(sig.get("slot_label") or "—")}　<b>类型：</b>{"正式定时信号（已驱动模拟仓）" if sig.get("is_official") else "参考预览（不交易）"}</div>
      <div class="kv-line"><b>调度状态：</b>{sched_badge}</div>
      <div class="kv-line"><b>下次计划刷新：</b><span style="color:#1d4ed8;font-weight:700">{esc(nri["text"])}</span></div>
      <div class="kv-line muted" style="font-size:11.5px">标的最新价与持仓估值刷新：{esc(rt_state.get("last_valuation_ts") or rt_state.get("updated_at") or bundle["meta"]["price_as_of_label"])}</div>
    </div>
  </div>'''

    # 执行明细（最近一次，带分仓列）
    last_exec = acct.get("last_exec")
    last_fills_html = ""
    if last_exec and last_exec.get("fills"):
        frows = []
        for f in last_exec["fills"]:
            side_c = "up" if f["side"] == "买" else "down"
            st_tag = badge("成交", "#dcfce7", "#166534") if f.get("ok") else badge("未成交/跳过", "#f1f5f9", "#64748b")
            amt_s = f"{f['amount']/10000:,.2f}万" if f.get("amount") else "—"
            px_s = f"{f['price']:.3f}" if f.get("price") else "—"
            q_s = f"{f['qty']:,}" if f.get("qty") else "—"
            sv = f.get("sleeve") or ""
            if not sv:
                le_act = (acct.get("last_exec") or {}).get("action") or ""
                sv = le_act if le_act in ls_b.SLEEVE_ALLOC else ""
            sv_badge = _act_badge(sv) if sv in ls_b.SLEEVE_ALLOC else f'<span class="muted">{esc(sv or "—")}</span>'
            frows.append(f'<tr><td class="{side_c}" style="font-weight:700">{esc(f["side"])}</td><td>{sv_badge}</td><td>{esc(f["name"] or "—")}</td><td class="center">{st_tag}</td><td class="num">{px_s}</td><td class="num">{q_s}</td><td class="num">{amt_s}</td><td style="font-size:11.5px;color:#475569">{esc(f.get("reason", ""))}</td></tr>')
        last_fills_html = f'''<details open style="margin-top:8px;background:#fff;border:1px solid #e5eaf1;border-radius:8px;padding:8px 10px">
          <summary style="cursor:pointer;font-weight:700;font-size:12.5px;color:#1e3a8a">最近一次信号执行明细（{esc(last_exec.get("slot") or "")} · {esc(last_exec.get("action") or "")}，含未成交原因，点击收起）</summary>
          <div class="foot-note" style="margin:6px 0">{esc(last_exec.get("summary", ""))}（执行于 {esc(last_exec.get("ts", ""))}）</div>
          <div class="table-wrap"><table class="tbl mini-table"><thead><tr><th>方向</th><th>分仓</th><th>标的</th><th class="center">状态</th><th class="num">价格</th><th class="num">股数</th><th class="num">金额</th><th>说明</th></tr></thead><tbody>{''.join(frows)}</tbody></table></div>
        </details>'''

    init_cash = float(acct.get("meta", {}).get("init_cash", ls_b.INIT_CASH))

    # 合计 KPI
    pos_pct = (st["mv"] / st["equity"] * 100.0) if st["equity"] else 0.0
    risk_badge = badge("正常跟踪", "#dcfce7", "#15803d") if not st["pending_exit"] else badge(f"清仓补卖中（{len(st.get('pending_exits') or [])} 题材）", "#fff7ed", "#c2410c")
    kpi6_html = f'''
  <div class="rt-kpi6">
    <div class="kpi-card"><div class="kpi-title">模拟仓总资产</div><div class="kpi-val">{st["equity"]/10000:,.2f}<span style="font-size:14px;font-weight:600"> 万</span></div><div class="kpi-sub">累计盈亏 <span class="{cls_pct(st["pnl"])}">{st["pnl"]/10000:+,.2f} 万 ({fmt_pct(st["ret_pct"])})</span></div></div>
    <div class="kpi-card"><div class="kpi-title">当前总仓位</div><div class="kpi-val">{pos_pct:.1f}%</div><div class="kpi-sub">持仓市值 {st["mv"]/10000:,.2f} 万</div></div>
    <div class="kpi-card"><div class="kpi-title">可用现金（三分仓合计）</div><div class="kpi-val">{st["cash"]/10000:,.2f}<span style="font-size:14px;font-weight:600"> 万</span></div><div class="kpi-sub">资金上限 {init_cash/1e8:.0f} 亿元（{init_cash/10000:,.0f} 万）· 整手 100 股</div></div>
    <div class="kpi-card"><div class="kpi-title">持仓浮动盈亏</div><div class="kpi-val {cls_pct(st["float_pnl"])}">{st["float_pnl"]/10000:+,.2f}<span style="font-size:14px"> 万</span></div><div class="kpi-sub">按持仓成本收益率 {fmt_pct(st["float_pnl_pct"])}</div></div>
    <div class="kpi-card"><div class="kpi-title">持仓覆盖</div><div class="kpi-val">{st["n_pos"]}<span style="font-size:14px;font-weight:600"> 只 / {st["n_themes"]} 题材</span></div><div class="kpi-sub">分仓持仓 {st.get("n_positions", st["n_pos"])} 笔 · 累计成交 {st["n_trades"]} 笔（双边15bp费用）</div></div>
    <div class="kpi-card"><div class="kpi-title">风控状态</div><div style="font-size:20px;font-weight:800;margin:9px 0 7px">{risk_badge}</div><div class="kpi-sub">T+1 可卖锁定与按题材分轨退出纪律已启用</div></div>
  </div>'''

    # 三类策略分仓卡片 + 分仓持仓 / 分仓净值
    sleeve_cards = []
    sleeve_pos_blocks = []
    sleeve_eq_blocks = []
    lay_cn_map = {"core": "核心", "mid": "中军", "follow": "后排"}
    for a in ls_b.SLEEVE_ACTIONS:
        ss = sleeve_stats.get(a) or {}
        if not ss:
            continue
        mm = ls_b.action_meta(a)
        s_init = float(ss.get("init_cash", 0))
        sleeve_cards.append(
            f'<div class="kpi-card" style="border-left:4px solid {mm["color"]}">'
            f'<div class="kpi-title">{_act_badge(a)} <span class="muted" style="font-weight:500">额度 {s_init/10000:,.0f} 万</span></div>'
            f'<div class="kpi-val">{ss["equity"]/10000:,.2f}<span style="font-size:13px;font-weight:600"> 万</span></div>'
            f'<div class="kpi-sub">累计盈亏 <span class="{cls_pct(ss["pnl"])}">{ss["pnl"]/10000:+,.2f} 万 ({fmt_pct(ss["ret_pct"])})</span></div>'
            f'<div class="kpi-sub" style="margin-top:4px">现金 {ss["cash"]/10000:,.2f} 万 · 持仓 {ss["n_pos"]} 只 / 市值 {ss["mv"]/10000:,.2f} 万</div>'
            f'<div class="kpi-sub">浮盈 <span class="{cls_pct(ss["float_pnl"])}">{ss["float_pnl"]/10000:+,.2f} 万</span> · 已实现 <span class="{cls_pct(ss["realized_pnl"])}">{ss["realized_pnl"]/10000:+,.2f} 万</span> · 成交 {ss["n_trades"]} 笔</div>'
            f'</div>')
        prs = ss.get("pos_rows") or []
        if prs:
            pr_rows = []
            for p in prs:
                pr_rows.append(f'''<tr>
                  <td><a href="{esc(stock_external_url(p["code"]))}" target="_blank" rel="noopener" style="font-weight:700">{esc(p["name"])}</a><div class="sub-note">{esc(p["code"])}</div></td>
                  <td><a href="#detail" data-open-theme="{esc(p["theme_id"] or "")}">{esc(p["theme_name"])}</a><div class="sub-note">{esc(p["layer_label"])}</div></td>
                  <td class="num">{p["qty"]:,}<div class="sub-note">T+1可卖 {p["avail_qty"]:,}{("（今买锁" + str(p["t1_locked"]) + "）") if p["t1_locked"] else ""}</div></td>
                  <td class="num">{p["cost_px"]:.3f}<div class="sub-note">现价 {p["last"]:.3f}</div></td>
                  <td class="num">{p["mv"]/10000:,.2f}万</td>
                  <td class="num"><strong class="{cls_pct(p["pnl"])}">{p["pnl"]/10000:+,.2f}万</strong><div class="sub-note {cls_pct(p["ret_pct"])}">{fmt_pct(p["ret_pct"])}</div></td>
                  <td>{_act_badge(a)}</td>
                </tr>''')
            inner = f'''<div class="table-wrap"><table class="tbl mini-table">
              <thead><tr><th>持仓标的</th><th>归属题材 / 分层</th><th class="num">持股 / 可卖</th><th class="num">成本 / 现价</th><th class="num">市值</th><th class="num">浮动盈亏</th><th>策略分仓</th></tr></thead>
              <tbody>{''.join(pr_rows)}</tbody></table></div>'''
        else:
            inner = f'''<div style="background:#f8fafc;border:1px dashed #cbd5e1;border-radius:8px;padding:16px 12px;text-align:center;color:#64748b;font-size:12.3px">
              {ls_b.SLEEVE_LABEL.get(a, a)}当前<b>空仓</b>，可用现金 <b>{ss["cash"]/10000:,.2f} 万元</b>（额度 {s_init/10000:,.0f} 万）。
            </div>'''
        sleeve_pos_blocks.append(
            f'<div style="margin-top:10px">'
            f'<div style="display:flex;gap:8px;align-items:baseline;flex-wrap:wrap;margin:4px 0 6px">'
            f'{_act_badge(a)}<b style="font-size:13.5px">{esc(ls_b.SLEEVE_LABEL.get(a, a))}</b>'
            f'<span class="muted" style="font-size:12px">额度 {s_init/10000:,.0f} 万 · 总资产 {ss["equity"]/10000:,.2f} 万 · 累计 {fmt_pct(ss["ret_pct"])}（{ss["pnl"]/10000:+,.2f} 万）· 现金 {ss["cash"]/10000:,.2f} 万 · 已实现 {ss["realized_pnl"]/10000:+,.2f} 万</span>'
            f'</div>{inner}</div>')
        sleeve_eq_blocks.append(
            f'<div><div style="font-size:12px;font-weight:700;margin:2px 0 5px">{_act_badge(a)} 分仓净值（额度 {s_init/10000:,.0f} 万）</div>'
            f'{_render_equity_svg((acct.get("sleeves") or {}).get(a, {}).get("equity") or [], s_init)}</div>')

    sleeve_cards_html = f'''
  <div class="rt-kpi3">{''.join(sleeve_cards)}</div>'''
    pos_all_html = ''.join(sleeve_pos_blocks) if sleeve_pos_blocks else f'''<div style="background:#f8fafc;border:1px dashed #cbd5e1;border-radius:8px;padding:26px 14px;text-align:center;color:#64748b;font-size:12.8px">
          当前模拟仓 <b>空仓</b>，可用现金 <b>{st["cash"]/10000:,.2f} 万元</b>（资金上限 {init_cash/1e8:.0f} 亿元）。<br/>
          <span style="font-size:11.5px">{"预览模式不执行交易；将在下一交易日 09:25 起（每 30 分钟一档）首个正式信号时按规则并行建仓。" if is_preview_main else "最近一次正式信号未触发新增买入（如保持观察或标的已足额/涨停），后续信号继续跟踪。"}</span>
        </div>'''
    sleeve_eq_html = f'<div class="rt-kpi3" style="align-items:start">{"" .join(sleeve_eq_blocks)}</div>' if sleeve_eq_blocks else ""

    total_eq_svg = _render_equity_svg(acct.get("equity") or [], init_cash)

    sim_html = f'''
  <div class="card" style="margin-bottom:12px">
    <div class="card-h">
      <h3>模拟仓账户（多题材并行 · 三类策略分仓独立记账 · 资金上限 {init_cash/1e8:.0f} 亿元）</h3>
      <span class="muted" style="font-size:12px">重仓入场 / 轻仓试错 / 提前埋伏 各自独立额度·现金·持仓·流水·净值 · 有信号都买 · T+1 · 涨停不买 / 跌停不卖顺延 · 单边费率 7.5bp</span>
    </div>
    {kpi6_html}
    {sleeve_cards_html}
    <div style="margin-top:14px">
      <h4 style="margin:2px 0 8px">三类策略分仓持仓明细（各自独立，T+1 可卖股数与实时浮动盈亏）</h4>
      {pos_all_html}
    </div>
    <div style="margin-top:14px">
      <h4 style="margin:2px 0 8px">合计净值曲线（鼠标悬停数据点看时点净值）</h4>
      {total_eq_svg}
    </div>
    {f'<div style="margin-top:14px"><h4 style="margin:2px 0 8px">策略分仓净值曲线（三类对比，便于逐策略复盘调优）</h4>{sleeve_eq_html}</div>' if sleeve_eq_html else ''}
    {last_fills_html}
  </div>'''

    # 信号历史 & 成交流水（分仓）
    hist_obj = _rj("signal_history.json", {"signals": []}) or {"signals": []}
    sig_hist = hist_obj.get("signals") or []
    if sig_hist:
        h_rows = []
        for s in sig_hist[:20]:
            su = ls_b.upgrade_legacy_signal(s)
            co_m = ls_b.action_meta(su.get("action", ls_b.ACT_HOLD))
            ex_r = su.get("exec_result") or {}
            themes_txt = "、".join(bp["short_name"] for bp in (su.get("buy_plans") or [])[:4]) or su.get("theme_short_name", "—")
            h_rows.append(f'''<tr>
              <td class="nowrap">{esc(su["ts"][:16])}</td>
              <td class="center"><b>{esc(su.get("slot_label") or "—")}</b></td>
              <td>{badge(su.get("action", "—"), co_m["bg"], co_m["color"], co_m["border"])}</td>
              <td>{esc(themes_txt)}</td>
              <td style="max-width:230px;font-size:11.5px;white-space:normal">{esc((su.get("plan") or {}).get("summary", ""))}</td>
              <td style="max-width:300px;font-size:11.5px;white-space:normal">{esc(ex_r.get("summary_text", "—"))}</td>
            </tr>''')
        hist_html = f'''<div class="table-wrap"><table class="tbl mini-table">
          <thead><tr><th>生成时间</th><th class="center">档位</th><th>操作结论</th><th>相关题材</th><th>目标动作</th><th>模拟仓执行摘要</th></tr></thead>
          <tbody>{''.join(h_rows)}</tbody></table></div>'''
    else:
        hist_html = '''<div style="background:#f8fafc;border:1px dashed #cbd5e1;border-radius:8px;padding:18px;text-align:center;color:#64748b;font-size:12.5px">
          尚未产生正式定时信号记录。首个交易日 09:25 档位生成后，每次正式信号及执行摘要都会按时间倒序记录在这里（永不覆盖、便于复盘）。</div>'''

    trades_all = ls_b.all_trades(acct)
    trades = list(reversed(trades_all))[:40]
    if trades:
        t_rows = []
        for tr in trades:
            side_c = "up" if tr["side"] == "买" else "down"
            lay_cn = lay_cn_map.get(tr.get("layer"), "中军")
            sv = tr.get("sleeve") or tr.get("strategy") or ""
            sv_badge = _act_badge(sv) if sv in ls_b.SLEEVE_ALLOC else f'<span class="muted">{esc(sv or "—")}</span>'
            t_rows.append(f'''<tr>
              <td class="nowrap">{esc(tr["ts"][:16])}</td>
              <td>{sv_badge}</td>
              <td><span class="{side_c}" style="font-weight:800">{esc(tr["side"])}</span></td>
              <td><b>{esc(tr["name"])}</b><div class="sub-note">{esc(tr["code"])}</div></td>
              <td style="font-size:11.5px">{esc(tr.get("theme_name") or tr.get("theme_id") or "")}<div class="sub-note">{lay_cn}</div></td>
              <td class="num">{tr["price"]:.3f}</td>
              <td class="num">{tr["qty"]:,}</td>
              <td class="num">{tr["amount"]/10000:,.2f}万<div class="sub-note">费 {tr.get("fee", 0):.0f}元</div></td>
              <td style="font-size:11px">{esc(tr.get("action_label") or "")}<div class="sub-note">{esc((tr.get("reason") or "")[:24])}</div></td>
            </tr>''')
        trades_html = f'''<div class="table-wrap"><table class="tbl mini-table">
          <thead><tr><th>成交时间</th><th>策略分仓</th><th>方向</th><th>标的</th><th>题材 / 层</th><th class="num">成交价</th><th class="num">股数</th><th class="num">成交额</th><th>触发动作</th></tr></thead>
          <tbody>{''.join(t_rows)}</tbody></table></div>'''
    else:
        trades_html = '''<div style="background:#f8fafc;border:1px dashed #cbd5e1;border-radius:8px;padding:18px;text-align:center;color:#64748b;font-size:12.5px">
          暂无模拟成交记录。只有交易日 09:25 起每 30 分钟一档的正式信号才会驱动模拟仓下单（手动「更新题材追踪」只更新预览，不产生虚假历史成交）。</div>'''

    exec_sec_html = f'''
  <div class="two-col-equal" id="rt-exec-section" style="margin-bottom:12px">
    <div class="card">
      <div class="card-h"><h3>正式信号历史（最近 {min(len(sig_hist), 20)} 条 / 共 {len(sig_hist)} 条）</h3></div>
      {hist_html}
    </div>
    <div class="card">
      <div class="card-h"><h3>模拟成交明细流水（最近 {len(trades)} 笔 / 共 {len(trades_all)} 笔 · 含策略分仓）</h3></div>
      {trades_html}
    </div>
  </div>'''

    # 规则说明
    slots_txt = " / ".join(ls_b.SLOT_TIMES)
    rule_rows = []
    cap_ref_map = {
        "重仓入场": "重仓入场分仓额度 6000 万；每题材 6 只 × 100 万",
        "轻仓试错": "轻仓试错分仓额度 2500 万；每题材 4 只 × 50 万",
        "提前埋伏": "提前埋伏分仓额度 1500 万；每题材 2 只 × 50 万",
        "清仓离场": "0（仅卖出触发题材在各分仓的持仓）",
        "保持观察": "0（不新开、不加仓）",
    }
    for a in ("重仓入场", "轻仓试错", "提前埋伏", "清仓离场", "保持观察"):
        m = ls_b.action_meta(a)
        trig = {
            "重仓入场": "L1 启动确认且为「甜点位」，中军承接 C4≥65、无中军背离，开盘跳空≤3%、盘中回吐≤3.5%，本轮波段超额≤25% 未透支，且不临近落地窗口。所有满足条件的题材都会并行买入",
            "轻仓试错": "L1 可买但未达重仓细项：①起爆第 0~1 天资金强度先行（B≥60/C≥62/C4≥60、跳空≤3.5%）；或 ②L1 质地尚可（A≥55/B≥48/C≥62/C4≥55），或距落地交易日≤2 天降档保护。与重仓/埋伏并行执行",
            "提前埋伏": "L0 左侧预埋且可买，A≥65 强催化真实驱动（排除 B4 自弹假预期差）、B≥55 预期差充足、无中军背离、非落地前 1 日；买入弹性核心 2 只（中军/后排不买）。与其他买入信号并行执行",
            "清仓离场": "按持仓题材独立触发：该题材按自身分轨纪律出现退出理由（左侧未升级看日历落地/证伪/负向催化/浮亏-8%；已升级趋势轨看 MA5/MA10/C 分退潮/拥挤等），只卖该题材在三个分仓的持仓；T+1/跌停未卖完挂 pending_exits 下轮优先补卖",
            "保持观察": "非上述买入/清仓条件：如 L2 趋势进行中（不追高新开）、禁新开/日历已消耗闸门、冲高回吐追高回避、观察未达标三轴未共振、假左侧（B4 自弹而 A<65）",
        }[a]
        rule_rows.append(f'''<tr>
          <td>{_act_badge(a)}</td>
          <td style="font-size:12px;max-width:520px;white-space:normal">{esc(trig)}</td>
          <td><b>{esc(m["rule"])}</b></td>
          <td style="font-size:12px;white-space:normal;min-width:150px">{esc(cap_ref_map[a])}</td>
        </tr>''')

    rules_html = f'''
  <div class="card">
    <div class="card-h"><h3>实时追踪首页与模拟仓规则口径（透明可复盘）</h3>
      <span class="muted" style="font-size:12px">题材池 / 催化库 / 日历库由你手动口令「更新题材追踪」维护，定时器绝不自动改题材</span>
    </div>
    <div class="rule-strip" style="margin-bottom:10px;background:#eef2ff;border-left-color:#6366f1">
      <b>多题材并行 + 三类策略分仓（2026-12-31 起）：</b>同一档位所有「重仓入场 / 轻仓试错 / 提前埋伏」题材全部并行下单，不再只做唯一主选；三类动作分别记入 <b>重仓入场分仓（6000 万）/ 轻仓试错分仓（2500 万）/ 提前埋伏分仓（1500 万）</b>，各自独立现金、持仓、成交流水、净值曲线与已实现盈亏。同一标的可被不同分仓同时持有，各记各的账、互不补差；同一分仓同标的已足额（≥目标 90%）不重复买、不足只补差额。清仓离场按<b>持仓题材</b>独立触发，只卖该题材的 lots，不影响其他题材/分仓。
    </div>
    <div class="table-wrap"><table class="tbl mini-table">
      <thead><tr><th>操作结论</th><th>触发条件口径</th><th>模拟仓买卖规则</th><th>单次资金规模与分仓额度</th></tr></thead>
      <tbody>{''.join(rule_rows)}</tbody>
    </table></div>
    <div class="two-col-equal" style="margin-top:10px;gap:10px">
      <div class="rule-strip" style="margin-bottom:0">
        <b>自动刷新与并发安全：</b>交易日 <b>{esc(slots_txt)}</b> 共 9 档，每 30 分钟生成一次正式信号并驱动模拟仓（每档 +10 秒触发，补跑窗口 20 分钟，11:25 档截至 11:30、14:55 档截至 14:59:50；午休与 <b>收盘后均不刷新</b>）。同一档位信号 ID 幂等只执行一次，重启进程不会重复下单；手动「更新题材追踪」只刷新预览参考与模拟仓估值，<b>绝不交易、绝不覆盖当日已执行正式信号</b>。交易时段每 60 秒做一次轻量报价估值更新持仓浮盈。
      </div>
      <div class="rule-strip" style="margin-bottom:0">
        <b>交易细节与分层选股：</b>模拟仓资金上限 <b>1 亿元</b>（按 6000/2500/1500 万分为三类策略额度）；整手 100 股向下取整（含买入手续费总额不超目标金额）；严格 T+1（当日买入当日不可卖，遇该题材清仓则挂起下轮优先补卖、补卖期间该题材不新买，其他题材照常可买）；涨停买不进、跌停卖不出；单边费率 7.5bp（与案例回放一致）。标的排序结合纯度、分层位置（奖励温和趋势、惩罚高位过热与高开透支、剔除 ST 与交叉观察股）。
      </div>
    </div>
  </div>'''

    err_html = f'<div class="warn-banner" style="margin-top:10px"><b>最近一次定时任务异常记录：</b>{esc(rt_state.get("last_error"))}（定时器会在补跑窗口内自动退避重试）</div>' if rt_state.get("last_error") else ""

    return f'''<section class="sub-panel" id="panel-sim">
  {banner_html}
  {sim_html}
  {exec_sec_html}
  {rules_html}
  {err_html}
</section>'''


def per_layer_rule(action: str, lay: str) -> str:
    if action == "重仓入场":
        return "目标各买 100 万"
    if action == "轻仓试错":
        return "目标各买 50 万" if lay in ("core", "mid") else "不买（观察）"
    if action == "提前埋伏":
        return "目标各买 50 万" if lay == "core" else "不买（观察）"
    if action == "清仓离场":
        return "全卖离场"
    return "不入场"


# ── 样式与前端脚本（全部内联，零外部 CDN 依赖）──


CSS = r"""
:root{--bg:#f5f7fa;--card:#ffffff;--line:#e5eaf1;--txt:#1f2937;--muted:#64748b;--blue:#2563eb;--red:#dc2626;--green:#16a34a;--orange:#ea580c}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;font-size:13px;line-height:1.55}
a{color:#2563eb;text-decoration:none}a:hover{text-decoration:underline}
.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}.center{text-align:center}.nowrap{white-space:nowrap}
.up{color:var(--red)}.down{color:var(--green)}.flat{color:#475569}.muted{color:var(--muted)}
h3{margin:0;font-size:15px}h4{margin:0 0 6px;font-size:13.5px}
.wrap{max-width:1660px;margin:0 auto;padding:12px 16px 36px}
.topbar{background:#fff;border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:10px}
.top-title{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px}
.top-title h1{margin:0;font-size:22px;letter-spacing:.5px}.subtitle{color:var(--muted);font-size:13px;margin-top:2px}
.cmd-pill{background:#eff6ff;color:#1d4ed8;border:1px solid #bfdbfe;border-radius:8px;padding:6px 12px;font-size:13px;font-weight:600}
.meta-strip{display:flex;flex-wrap:wrap;gap:6px 18px;margin-top:10px;padding-top:8px;border-top:1px dashed var(--line);font-size:12px;color:#475569}
.env-strip{display:grid;grid-template-columns:repeat(4,minmax(120px,1fr)) 1.3fr;gap:8px;margin-bottom:10px}
.env-card{background:#fff;border:1px solid var(--line);border-radius:8px;padding:9px 12px}
.env-card .en-t{font-size:12px;color:var(--muted)}.env-card .en-v{font-size:20px;font-weight:700;font-variant-numeric:tabular-nums;margin:2px 0}
.subnav{display:flex;gap:6px;background:#e9edf5;padding:5px;border-radius:10px;margin-bottom:12px;flex-wrap:wrap}
.subnav button{border:0;background:transparent;padding:9px 18px;border-radius:8px;font-size:14px;font-weight:600;color:#475569;cursor:pointer}
.subnav button.active{background:#fff;color:#1d4ed8;box-shadow:0 1px 4px rgba(0,0,0,.08)}
.sub-panel{display:none}.sub-panel.active{display:block}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;box-shadow:0 1px 2px rgba(16,24,40,.02)}
.card-h{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:10px}
.kpi-grid-4{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-bottom:10px}
.kpi-card{background:#fff;border:1px solid var(--line);border-radius:10px;padding:10px 14px}
.kpi-title{font-size:12px;color:#475569;font-weight:600}.kpi-val{font-size:28px;font-weight:800;margin:3px 0;font-variant-numeric:tabular-nums}.kpi-sub{font-size:11px;color:var(--muted)}
.kpi-sweet{background:#fffbeb;border-color:#fcd34d}.kpi-sweet .kpi-val{color:#b45309}.kpi-l0 .kpi-val{color:#1d4ed8}.kpi-block .kpi-val{color:#64748b}
.rule-strip{background:#f8fafc;border:1px solid #e2e8f0;border-left:4px solid #3b82f6;padding:8px 12px;border-radius:6px;font-size:12px;color:#334155;margin-bottom:10px}
.radar-top-grid{display:grid;grid-template-columns:minmax(0,1.25fr) minmax(0,1fr);gap:12px}
.two-col-equal{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.legend-bar{display:flex;flex-wrap:wrap;gap:12px;font-size:11px;color:#475569;margin-top:4px}.lg i{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:4px}
.quad-svg{width:100%;height:auto;display:block}
.line-chart{width:100%;height:auto;display:block;cursor:crosshair}
.sim-svg{width:100%;height:auto;display:block}
.auto-summary .sum-item{display:flex;gap:8px;margin-bottom:10px;align-items:flex-start;font-size:13px}
.dot-sweet,.dot-l1,.dot-l0,.dot-block,.dot-watch{display:inline-block;width:10px;height:10px;border-radius:50%;margin-top:5px;flex-shrink:0}
.dot-sweet{background:#f59e0b}.dot-l1{background:#f97316}.dot-l0{background:#3b82f6}.dot-block{background:#ef4444}.dot-watch{background:#94a3b8}
.tight-ul{margin:4px 0;padding-left:18px}.small-ul{font-size:12px;margin:2px 0}
.tip-box{background:#f8fafc;border:1px dashed #cbd5e1;border-radius:6px;padding:8px 10px;font-size:12px;color:#334155;margin-top:8px}
.filter-bar{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:10px}
.chips{display:flex;flex-wrap:wrap;gap:6px}
.chip{border:1px solid #cbd5e1;background:#fff;color:#334155;padding:4px 11px;border-radius:16px;font-size:12px;cursor:pointer}
.chip.active{background:#1d4ed8;color:#fff;border-color:#1d4ed8}
.sort-lbl,label{font-size:12px;color:#475569}select,input[type=text]{border:1px solid #cbd5e1;border-radius:6px;padding:5px 8px;font-size:12px;background:#fff;color:#1f2937}
.search-in{width:300px}
.table-wrap{width:100%;overflow-x:auto}
.tbl{width:100%;border-collapse:collapse;font-size:12.5px}
.tbl th{background:#f8fafc;color:#475569;font-weight:600;text-align:left;padding:8px 8px;border-bottom:1px solid var(--line);white-space:nowrap}
.tbl td{padding:8px;border-bottom:1px solid #eef2f7;vertical-align:middle}
.tbl tr:hover td{background:#f8fafc}
.radar-tbl tr.row-sweet td{background:#fff3bf!important}
.radar-tbl tr.row-sweet:hover td{background:#ffeb99!important}
.expand-row td{background:#fbfdff!important;padding:12px!important}
.sub-note{font-size:11px;color:#64748b;line-height:1.4}
.grade-line{font-size:11px;color:#c2410c;margin-top:2px;font-weight:600;max-width:175px;white-space:normal}
.sweet-num{color:#b45309;font-size:14px}.act-cell{font-size:12px;color:#1e293b;max-width:170px;white-space:normal}
.btn-xs{border:1px solid #cbd5e1;background:#fff;border-radius:5px;padding:3px 8px;font-size:12px;cursor:pointer;color:#1d4ed8}
.expand-grid{display:grid;grid-template-columns:1.05fr 1.15fr 1.3fr;gap:12px}
.exp-block{background:#fff;border:1px solid var(--line);border-radius:8px;padding:10px}
.mini-tbl{width:100%;border-collapse:collapse;font-size:12px;margin-bottom:6px}
.mini-tbl td{border-bottom:1px dashed #eef2f7;padding:4px 5px}
.kv-line{font-size:12px;margin:5px 0;line-height:1.55}
.ths-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:10px;margin-top:10px}
.ths-card{background:#fff;border:1px solid #e2e8f0;border-radius:8px;padding:9px 11px;font-size:12px}
.ths-kv{display:flex;flex-wrap:wrap;gap:4px 14px;margin-top:6px}
.top-chips{display:flex;flex-wrap:wrap;gap:5px;margin-top:6px}
.mini-chip{background:#f1f5f9;border-radius:4px;padding:1px 6px;font-size:11px}
.gate-list{margin:8px 0}.gate-item{background:#fef2f2;border:1px solid #fecaca;color:#991b1b;padding:6px 10px;border-radius:6px;margin-bottom:5px;font-size:12px}
.warn-ul{margin:8px 0;padding-left:20px;color:#b45309;font-size:12px}.warn-ul li{margin-bottom:3px}
.foot-note{font-size:11.5px;color:#64748b;margin-top:7px;line-height:1.5}
.theme-link{font-weight:600;font-size:13px}
.theme-pills{display:flex;flex-wrap:wrap;gap:7px;margin-bottom:12px}
.tpill{border:1px solid #cbd5e1;background:#fff;border-radius:20px;padding:6px 12px;font-size:13px;cursor:pointer;font-weight:600;color:#334155;display:flex;align-items:center;gap:6px}
.tpill i{display:inline-block;width:8px;height:8px;border-radius:50%}.tpill.active{border-color:#1d4ed8;background:#eff6ff;color:#1d4ed8}
.tpill-sc{font-size:11px;background:#f1f5f9;border-radius:8px;padding:0 5px;color:#475569}
.detail-panel{display:none}.detail-panel.active{display:block}
.abc-cards{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-top:12px}
.abc-box{border:1px solid var(--line);background:#f8fafc;border-radius:8px;padding:10px 12px}.abc-t{font-size:12px;color:#475569;font-weight:600}.abc-s{font-size:28px;font-weight:800;color:#1e293b;margin:2px 0}.abc-d{font-size:11px;color:#64748b}
.abc-ledger{background:#eff6ff;border-color:#bfdbfe}
.thesis-box{margin-top:10px;font-size:12.5px;line-height:1.6;background:#fff;border-top:1px dashed var(--line);padding-top:9px}
.grade-big{font-size:14px;font-weight:700;color:#c2410c;margin-left:6px}
.tr-muted td{background:#f8fafc;color:#64748b}
.warn-banner{background:#fffbeb;border:1px solid #fcd34d;border-left:5px solid #f59e0b;border-radius:8px;padding:12px 14px;margin-bottom:12px;font-size:12.5px;color:#78350f;line-height:1.7}
.case-card{margin-bottom:14px}
.case-h{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px}
.case-title{font-size:17px;font-weight:700;margin-right:8px}.outcome-badges{display:flex;gap:6px;flex-wrap:wrap}
.quote-bar{margin:9px 0;background:#f1f5f9;border-left:3px solid #64748b;padding:6px 10px;font-size:12.5px;color:#334155;border-radius:0 5px 5px 0}
.case-meta-grid{display:grid;gap:4px;font-size:12.5px;margin-bottom:10px}
.case-two-charts{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:8px 0}
.mini-chart-box{border:1px solid #eef2f7;border-radius:8px;padding:6px;background:#fff}
.sec-h{margin:14px 0 6px;font-size:14px;color:#1e293b;border-left:3px solid #3b82f6;padding-left:7px}
.mini-table th{font-size:11.5px;padding:6px}.mini-table td{font-size:12px;padding:6px}
.inc-cell{background:#fafafa}.inc-tag{display:block;font-size:10px;color:#94a3b8}
.sim-kpis{display:flex;flex-wrap:wrap;gap:6px 16px;background:#f8fafc;border-radius:6px;padding:7px 10px;margin:8px 0;font-size:12px}
.sim-mode-h{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;font-size:13px}
.sim-tabs-row{display:flex;gap:6px;margin-bottom:8px}
.smtab{border:1px solid #cbd5e1;background:#fff;padding:4px 12px;border-radius:6px;font-size:12px;cursor:pointer;font-weight:600;color:#475569}
.smtab.active{background:#ea580c;color:#fff;border-color:#ea580c}
.method-ul{padding-left:20px;font-size:12.5px;line-height:1.8;margin:4px 0}
.clickable{cursor:pointer;font-weight:600;color:#1d4ed8;font-size:12.5px}
.footer{margin-top:16px;background:#fff;border:1px solid var(--line);border-radius:10px;padding:12px 14px;font-size:11.5px;color:#64748b;line-height:1.7}
#panel-sim .rt-banner{display:grid;grid-template-columns:minmax(0,1.5fr) minmax(300px,1fr);gap:16px;background:#fff;border:1px solid var(--line);border-radius:12px;padding:16px 18px;box-shadow:0 2px 6px rgba(16,24,40,.04);margin-bottom:12px}
#panel-sim .rt-banner-side{background:rgba(255,255,255,.85);border:1px solid rgba(226,232,240,.9);border-radius:10px;padding:11px 14px;align-self:start}
#panel-sim .rt-chip{display:inline-block;background:rgba(255,255,255,.9);border:1px solid #e2e8f0;padding:3px 10px;border-radius:6px;color:#475569}
#panel-sim .rt-kpi6{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:10px;margin-bottom:12px}
#panel-sim .rt-kpi3{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin-bottom:12px}
#panel-sim .rt-kpi6 .kpi-card{padding:10px 12px}
#panel-sim .rt-kpi6 .kpi-val{font-size:23px}
#panel-sim .rt-sim-grid{display:grid;grid-template-columns:minmax(0,1.45fr) minmax(300px,1fr);gap:14px}
@media(max-width:1300px){#panel-sim .rt-kpi6{grid-template-columns:repeat(3,1fr)}#panel-sim .rt-kpi3{grid-template-columns:1fr}}
@media(max-width:900px){#panel-sim .rt-banner,#panel-sim .rt-sim-grid{grid-template-columns:1fr}#panel-sim .rt-kpi6{grid-template-columns:repeat(2,1fr)}#panel-sim .rt-kpi3{grid-template-columns:1fr}}
/* ① 实时追踪首页：单表布局 */
.rt-home-card{padding:12px 14px}
.rt-home-head{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:8px}
.rt-home-head h3{font-size:16px}
.rt-sig-meta{font-size:12px;color:#64748b;margin-left:8px}
.rt-home-meta{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:12px}
.rt-chip-s{background:#eff6ff;border:1px solid #bfdbfe;border-radius:6px;padding:3px 9px;color:#1e3a8a}
.rt-preview-note{background:#eff6ff;border:1px solid #93c5fd;border-left:4px solid #2563eb;border-radius:6px;padding:6px 10px;font-size:12px;color:#1e3a8a;margin-bottom:8px}
.rt-board-tbl{font-size:12px;table-layout:fixed;width:100%;min-width:0}
.rt-board-tbl th{padding:7px 5px;font-size:11.5px}
.rt-board-tbl td{padding:7px 5px;vertical-align:top}
.rt-board-tbl .rb-theme{width:128px}
.rt-board-tbl .rb-act{width:106px}
.rt-board-tbl .rb-num{width:34px}
.rt-board-tbl .rb-sweet{width:46px}
.rt-board-tbl .rb-reason{width:196px;font-size:11px;color:#475569;white-space:normal;line-height:1.45}
.rt-board-tbl tr.row-sweet td{background:#fffbeb!important}
.rt-board-tbl tr.row-sweet:hover td{background:#fef3c7!important}
.rt-board-tbl tr.rt-main-row td{background:rgba(37,99,235,.045)}
.rt-board-tbl tr.rt-main-row:hover td{background:rgba(37,99,235,.08)}
.rb-tag{display:inline-block;font-size:10px;font-weight:700;padding:0 4px;border-radius:3px;margin-left:2px;vertical-align:middle;line-height:1.6}
.rb-main{background:#fef3c7;color:#92400e;border:1px solid #fcd34d}
.rb-pre{background:#e0f2fe;color:#075985;border:1px solid #7dd3fc}
.rb-held{background:#dcfce7;color:#166534;border:1px solid #86efac}
.rb-brief{font-size:10.5px;color:#64748b;line-height:1.4;margin-top:3px;white-space:normal}
.sb-line{display:flex;align-items:center;gap:4px;line-height:1.8;white-space:nowrap}
.sb-line + .sb-line{border-top:1px dashed #eef2f7}
.sb-nm{flex:0 0 74px;min-width:0;overflow:hidden;text-overflow:ellipsis;font-weight:600;font-size:11.5px}
.sb-nm a{color:#1e293b}
.sb-p{flex:0 0 46px;text-align:right;font-variant-numeric:tabular-nums;font-weight:700;font-size:11.5px}
.sb-p5{flex:0 0 60px;text-align:right;font-variant-numeric:tabular-nums;font-size:11px}
.sb-act{flex:0 0 auto;font-size:10.5px;font-weight:700;padding:0 4px;border-radius:3px;line-height:1.65}
.sb-a-buy{background:#fee2e2;color:#b91c1c}
.sb-a-sell{background:#dcfce7;color:#166534}
.sb-a-hold{background:#dbeafe;color:#1d4ed8}
.sb-a-watch{background:#f1f5f9;color:#64748b}
.sb-a-ghost{background:#f8fafc;color:#94a3b8;border:1px dashed #cbd5e1}
.sb-hold{display:inline-block;background:#1d4ed8;color:#fff;font-size:9px;line-height:1.4;padding:0 3px;border-radius:2px;margin-left:2px;vertical-align:middle}
.sb-lu{display:inline-block;background:#fef3c7;color:#b45309;font-size:9px;line-height:1.4;padding:0 3px;border-radius:2px;margin-left:2px;vertical-align:middle}
.sb-fill{font-size:9.5px;margin-left:1px;padding:0 3px;border-radius:2px;font-weight:700}
.sb-fill.ok{background:#dcfce7;color:#166534}
.sb-fill.no{background:#fee2e2;color:#b91c1c;cursor:help}
@media(max-width:1400px){.rt-board-tbl .rb-reason{display:none}}
#chart-tip{position:fixed;pointer-events:none;background:rgba(15,23,42,.94);color:#fff;padding:8px 10px;border-radius:6px;font-size:12px;line-height:1.55;z-index:9999;display:none;white-space:pre-line;box-shadow:0 4px 14px rgba(0,0,0,.2)}
code{background:#f1f5f9;padding:1px 4px;border-radius:3px;font-size:11.5px}
@media(max-width:1200px){.radar-top-grid,.case-two-charts,.expand-grid,.two-col-equal{grid-template-columns:1fr}.env-strip{grid-template-columns:repeat(2,1fr)}.abc-cards{grid-template-columns:repeat(2,1fr)}}
@media(max-width:760px){.kpi-grid-4{grid-template-columns:repeat(2,1fr)}.abc-cards{grid-template-columns:1fr}}
"""

JS = r"""
window.__JS_ERRORS = [];
window.addEventListener('error', function(e){ window.__JS_ERRORS.push(String(e.message || e)); });

(function(){
  function $(s, root){ return (root || document).querySelector(s); }
  function $all(s, root){ return Array.prototype.slice.call((root || document).querySelectorAll(s)); }

  var tip = document.createElement('div'); tip.id = 'chart-tip'; document.body.appendChild(tip);
  function showTip(htmlTxt, ev){ tip.textContent = htmlTxt; tip.style.display = 'block';
    var x = ev.clientX + 14, y = ev.clientY + 14;
    if (x + 320 > window.innerWidth) x = ev.clientX - 320;
    if (y + 140 > window.innerHeight) y = ev.clientY - 140;
    tip.style.left = x + 'px'; tip.style.top = y + 'px'; }
  function hideTip(){ tip.style.display = 'none'; }

  // 一级子tab切换
  function switchSub(name, pushHash){
    $all('.subnav button').forEach(function(b){ b.classList.toggle('active', b.getAttribute('data-subtab') === name); });
    $all('.sub-panel').forEach(function(p){ p.classList.toggle('active', p.id === 'panel-' + name); });
    if (pushHash !== false) { try { history.replaceState(null, '', '#' + name); } catch(e){} }
  }
  $all('.subnav button').forEach(function(b){ b.addEventListener('click', function(){ switchSub(b.getAttribute('data-subtab')); }); });

  // 题材详情切换
  function openThemeDetail(tid){
    switchSub('detail');
    $all('.tpill').forEach(function(p){ p.classList.toggle('active', p.getAttribute('data-theme-btn') === tid); });
    $all('.detail-panel').forEach(function(p){ p.classList.toggle('active', p.getAttribute('data-theme-panel') === tid); });
  }
  window.openThemeDetail = openThemeDetail;
  $all('[data-theme-btn]').forEach(function(b){ b.addEventListener('click', function(){ openThemeDetail(b.getAttribute('data-theme-btn')); }); });
  $all('[data-open-theme]').forEach(function(a){ a.addEventListener('click', function(ev){ ev.preventDefault(); openThemeDetail(a.getAttribute('data-open-theme')); }); });
  $all('.quad-node').forEach(function(g){
    g.addEventListener('click', function(){ openThemeDetail(g.getAttribute('data-theme')); });
    g.addEventListener('mousemove', function(ev){ showTip(g.getAttribute('data-tip') || '', ev); });
    g.addEventListener('mouseleave', hideTip);
  });

  // 雷达筛选、排序、展开明细
  var curFilter = 'all';
  function applyRadar(){
    var tb = document.getElementById('radar-tbody'); if (!tb) return;
    var mainRows = $all('tr.radar-main', tb);
    var mode = (document.getElementById('radar-sort') || {}).value || 'default';
    mainRows.sort(function(a, b){
      if (mode !== 'default'){
        var k = mode === 'c' ? 'data-c' : mode === 'b' ? 'data-b' : mode === 'a' ? 'data-a' : mode === 'todayex' ? 'data-todayex' : 'data-sweet';
        return parseFloat(b.getAttribute(k) || 0) - parseFloat(a.getAttribute(k) || 0);
      }
      var p1 = parseInt(a.getAttribute('data-prio') || '9', 10), p2 = parseInt(b.getAttribute('data-prio') || '9', 10);
      if (p1 !== p2) return p1 - p2;
      return parseFloat(b.getAttribute('data-sweet') || 0) - parseFloat(a.getAttribute('data-sweet') || 0);
    });
    mainRows.forEach(function(r){
      var stg = r.getAttribute('data-stage') || '';
      var isSweet = r.getAttribute('data-is-sweet') === '1';
      var noBuy = r.getAttribute('data-nobuy') === '1';
      var show = true;
      if (curFilter === 'sweet') show = isSweet;
      else if (curFilter === 'nobuy') show = noBuy;
      else if (curFilter !== 'all') show = (stg === curFilter);
      var expId = 'exp-' + r.getAttribute('data-theme');
      var ex = document.getElementById(expId);
      tb.appendChild(r);
      if (ex) tb.appendChild(ex);
      r.style.display = show ? '' : 'none';
      if (ex && !show) ex.style.display = 'none';
    });
  }
  $all('#radar-chips .chip').forEach(function(c){
    c.addEventListener('click', function(){
      $all('#radar-chips .chip').forEach(function(x){ x.classList.remove('active'); });
      c.classList.add('active'); curFilter = c.getAttribute('data-rfilter'); applyRadar();
    });
  });
  var sortSel = document.getElementById('radar-sort'); if (sortSel) sortSel.addEventListener('change', applyRadar);
  $all('.btn-expand').forEach(function(btn){
    btn.addEventListener('click', function(){
      var t = document.getElementById(btn.getAttribute('data-target'));
      if (!t) return;
      var open = (t.style.display === 'none' || !t.style.display);
      t.style.display = open ? 'table-row' : 'none';
      btn.textContent = open ? '收起 ▴' : '明细 ▾';
    });
  });

  // 成分层筛选
  $all('.detail-panel').forEach(function(panel){
    $all('.layer-chips .chip', panel).forEach(function(ch){
      ch.addEventListener('click', function(){
        $all('.layer-chips .chip', panel).forEach(function(x){ x.classList.remove('active'); });
        ch.classList.add('active');
        var lv = ch.getAttribute('data-lfilter');
        $all('.stk-row', panel).forEach(function(tr){ tr.style.display = (lv === 'all' || tr.getAttribute('data-layer') === lv) ? '' : 'none'; });
      });
    });
  });

  // 催化筛选
  function applyCat(){
    var th = (document.getElementById('cat-theme-filter') || {}).value || 'all';
    var po = (document.getElementById('cat-pol-filter') || {}).value || 'all';
    var q = ((document.getElementById('cat-q') || {}).value || '').toLowerCase().trim();
    var cnt = 0;
    $all('#cat-tbody .cat-row').forEach(function(r){
      var ok = (th === 'all' || r.getAttribute('data-theme') === th) &&
               (po === 'all' || r.getAttribute('data-pol') === po) &&
               (!q || (r.getAttribute('data-search') || '').indexOf(q) >= 0);
      r.style.display = ok ? '' : 'none'; if (ok) cnt++;
    });
    var cEl = document.getElementById('cat-count'); if (cEl) cEl.textContent = '显示 ' + cnt + ' 条';
  }
  ['cat-theme-filter', 'cat-pol-filter', 'cat-q'].forEach(function(id){
    var el = document.getElementById(id); if (el) el.addEventListener(id === 'cat-q' ? 'input' : 'change', applyCat);
  });
  applyCat();
  var nq = document.getElementById('news-q');
  if (nq) nq.addEventListener('input', function(){
    var q = nq.value.toLowerCase().trim();
    $all('#news-tbody .news-row').forEach(function(r){
      r.style.display = (!q || (r.getAttribute('data-search') || '').indexOf(q) >= 0) ? '' : 'none';
    });
  });

  // 案例模拟三模式切换
  $all('.smtab').forEach(function(btn){
    btn.addEventListener('click', function(){
      var row = btn.parentElement;
      $all('.smtab', row).forEach(function(x){ x.classList.remove('active'); });
      btn.classList.add('active');
      var mode = btn.getAttribute('data-mode');
      var wrap = document.getElementById(btn.getAttribute('data-sim-target'));
      if (!wrap) return;
      $all('.sim-mode-box', wrap).forEach(function(box){ box.style.display = box.getAttribute('data-sim-mode') === mode ? '' : 'none'; });
    });
  });
  // 初始化：默认分层执行激活，并显示对应盒子
  $all('.sim-wrap').forEach(function(wrap){
    var boxL = $('.sim-mode-box[data-sim-mode="layered"]', wrap);
    var rest = $all('.sim-mode-box', wrap).filter(function(x){ return x !== boxL; });
    rest.forEach(function(x){ if (x.parentElement !== wrap) { wrap.appendChild(x); } });
    $all('.sim-mode-box', wrap).forEach(function(box){ box.style.display = box.getAttribute('data-sim-mode') === 'layered' ? '' : 'none'; });
    var row = wrap.previousElementSibling;
    if (row) { var first = $('.smtab', row); if (first) first.classList.add('active'); }
  });

  // SVG 曲线 hover 十字线与提示
  $all('svg.line-chart[data-chart]').forEach(function(svg){
    var data; try { data = JSON.parse(svg.getAttribute('data-chart')); } catch(e){ return; }
    if (!data || !data.dates || data.dates.length < 2) return;
    svg.addEventListener('mousemove', function(ev){
      var rect = svg.getBoundingClientRect();
      if (!rect.width) return;
      var vb = svg.viewBox && svg.viewBox.baseVal ? svg.viewBox.baseVal.width : 520;
      var L = vb > 700 ? 52 : 46, R = vb > 700 ? 52 : 18;
      var px = (ev.clientX - rect.left) / rect.width * vb;
      var n = data.dates.length;
      var ratio = (px - L) / (vb - L - R);
      var idx = Math.round(ratio * (n - 1));
      if (idx < 0) idx = 0; if (idx >= n) idx = n - 1;
      var txt;
      if (data.ex_only) {
        txt = '第 ' + (idx + 1) + ' 交易日（' + data.dates[idx] + '）\n篮子累计涨跌: ' + (data.b_only[idx] >= 0 ? '+' : '') + data.b_only[idx].toFixed(2) + '%\n沪深300累计: ' + (data.m_only[idx] >= 0 ? '+' : '') + data.m_only[idx].toFixed(2) + '%\n累计超额: ' + (data.ex_only[idx] >= 0 ? '+' : '') + data.ex_only[idx].toFixed(2) + 'pct';
      } else {
        txt = data.dates[idx] + '\n自建篮子净值: ' + data.basket[idx].toFixed(2) + '\n中军层净值: ' + data.mid[idx].toFixed(2) + '\n沪深300净值: ' + data.bench[idx].toFixed(2) + '\n相对超额: ' + (data.ex[idx] >= 0 ? '+' : '') + data.ex[idx].toFixed(2) + 'pct';
      }
      showTip(txt, ev);
    });
    svg.addEventListener('mouseleave', hideTip);
  });

  // 根据 hash 初始化子tab（支持外部直接链接 index.html#cases 等）
  var h = (location.hash || '').replace('#', '');
  if (['rt', 'sim', 'radar', 'calendar', 'detail', 'cases'].indexOf(h) >= 0) switchSub(h, false);
})();
"""


def build_html(bundle: dict, out_path: Path | None = None) -> Path:
    # 给 live_result 附加 cfg（供展开区展示 thesis/boundary/notes）与近期可见催化摘要
    tmap_cfg = {t["id"]: t for t in bundle["themes_cfg"]}
    cats_all = bundle["catalysts"]
    cutoff_s = bundle["meta"]["news_cutoff"]
    from datetime import datetime
    import scoring as _sc_local
    cdt = _sc_local.parse_dt(cutoff_s, 15) or datetime(2026, 12, 31, 23, 59)

    for r in bundle["live_results"]:
        tid = r["theme_id"]
        r["cfg"] = tmap_cfg.get(tid, {})
        vis = []
        for c in cats_all:
            if c.get("theme_id") != tid or c.get("polarity", 1) <= 0 or c.get("is_rehash"):
                continue
            pdt = _sc_local.parse_dt(c.get("publish_time"), 15)
            if pdt and pdt <= cdt and (cdt - pdt).days <= 120:
                vis.append(c)
        vis.sort(key=lambda x: x.get("publish_time", ""), reverse=True)
        r["visible_cats_top"] = vis[:6]

    m_env = bundle["mkt_env"]
    meta = bundle["meta"]
    env_cards = []
    for idx in m_env["indices"]:
        pr = f'{idx["price"]:.2f}' if idx.get("price") else "-"
        ch = fmt_pct(idx.get("chg_pct"))
        env_cards.append(f'<div class="env-card"><div class="en-t">{esc(idx["label"])}</div><div class="en-v {cls_pct(idx.get("chg_pct"))}">{esc(pr)}</div><div class="{cls_pct(idx.get("chg_pct"))}">{esc(ch)}</div></div>')
    env_cards.append(
        f'<div class="env-card"><div class="en-t">沪深两市成交额（沪+深综指口径，本地原始报价相加）</div>'
        f'<div class="en-v">{m_env["turnover_wan_yi"]:.2f} 万亿</div><div class="muted">数据时点 {esc(m_env["quote_ts_sample"] or m_env["eval_date"])}｜新闻正文成交额不采信</div></div>'
    )

    ths_rng = meta.get("ths_fetched_range") or []
    ths_ts_s = (ths_rng[0] + (" ~ " + ths_rng[-1] if len(ths_rng) > 1 else "")) if ths_rng else "未抓取（离线重建）"
    nmeta = meta.get("news_meta") or {}
    scmeta = meta.get("selfcheck") or {}
    err_txt = ""
    if meta.get("kline_errors"):
        err_txt = f'K线降级/异常提示 {len(meta["kline_errors"])} 条：' + "；".join(str(x)[:70] for x in meta["kline_errors"][:4])

    cases_html = render_cases_panel(bundle)
    rt_ctx = _load_rt_ctx(bundle)
    rt_panel_html = render_rt_panel(bundle, rt_ctx)
    sim_panel_html = render_sim_panel(bundle, rt_ctx)

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>题材追踪 · 消息催化与资金承接雷达</title>
<style>{CSS}</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div class="top-title">
      <div>
        <h1>题材追踪</h1>
        <div class="subtitle">提前埋伏能走 1~2 周的趋势性题材，过滤“一日游”与日历兑现陷阱 · 预期差管理而非新闻聚合器</div>
      </div>
      <div class="cmd-pill">刷新口令：「更新题材追踪」</div>
    </div>
    <div class="meta-strip">
      <span>行情截至：<b>{esc(m_env["price_as_of_label"])}</b>（最新报价时间戳 {esc(m_env["quote_ts_sample"] or '-')}）</span>
      <span>催化/日历计分截至：<b>{esc(meta["news_cutoff"])}</b>（含收盘后已公开消息，用于下一交易日决策）</span>
      <span>最早可执行买点：<b class="up">{esc(meta["next_trade_date"])} 开盘</b></span>
      <span>同花顺板块抓取：{esc(ths_ts_s)}</span>
      <span>页面生成（仅页脚）：{esc(meta["built_at"])}</span>
    </div>
  </div>

  <div class="env-strip">{''.join(env_cards)}</div>

  <nav class="subnav" role="tablist">
    <button class="active" data-subtab="rt" role="tab">① 实时追踪</button>
    <button data-subtab="sim" role="tab">② 模拟仓</button>
    <button data-subtab="radar" role="tab">③ 埋伏雷达</button>
    <button data-subtab="calendar" role="tab">④ 催化日历与消息流</button>
    <button data-subtab="detail" role="tab">⑤ 题材详情与成分分层</button>
    <button data-subtab="cases" role="tab">⑥ 案例回放与规则体检</button>
  </nav>

  {rt_panel_html}
  {sim_panel_html}
  {render_radar(bundle)}
  {render_calendar_panel(bundle)}
  {render_detail_panel(bundle)}
  {cases_html}

  <div class="footer">
    <div><b>自检状态：</b>{"✅ PASS" if scmeta.get("pass") else "❌ FAIL"} — {esc(scmeta.get("n_checks", 0))} 组不变量检查通过，其中点时截断对抗比对 {esc(scmeta.get("n_no_lookahead_comparisons", 0))} 次（全量含未来数据输入 vs 物理截断到 t 输入，A/B/C/阶段/买卖信号 100% 一致）。每次更新同步保存 data/snapshots/&#123;trade_date&#125;.json 记录当日计分成分池。</div>
    <div><b>数据源与可用性：</b>腾讯实时报价（qt.gtimg.cn）与日线K线（多域名 ifzq.gtimg.cn / proxy.finance.qq.com 回退 + 本地增量缓存，新浪日线兜底）；同花顺概念页静态 HTML（12/12 板块摘要可取，AJAX分页与 mini_racer 不用）；新浪 7×24 快讯 API 增量落盘。东财 push2、财联社签名接口、akshare THS 接口在本机不可用或易触发风控，故刻意未依赖。板块「资金净流入」为平台大单估算仅作交叉参考、不进 C 总分。</div>
    <div><b>隔离与口令铁律：</b>本模块无常驻 HTTP 端口；实时信号定时器为无端口本地调度进程（rt_service.py，用 python rt_service.py start|stop|status 启停；track.sh 仅为 macOS/Linux 包装），绝不触碰 8775/8777 服务，绝不写其他模块目录。交易日 09:25 起每 30 分钟（09:25 / 09:55 / 10:25 / 10:55 / 11:25 / 13:25 / 13:55 / 14:25 / 14:55）自动刷新操作信号并驱动模拟仓，午休与收盘后不刷新；题材配置本身只由口令「更新题材追踪」手动更新。「更新今日数据」「更新数据」专属操作追踪 money-management，本模块收到会直接拒绝（退出码2）。模拟仓为本地模拟记录，不构成投资建议。</div>
    {f'<div style="color:#b45309">{esc(err_txt)}</div>' if err_txt else ''}
  </div>
</div>
<script>{JS}</script>
</body>
</html>
"""
    out_path = out_path or (HERE / "index.html")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".html.tmp")
    tmp.write_text(doc, encoding="utf-8")
    tmp.replace(out_path)
    return out_path


if __name__ == "__main__":
    p = HERE / "data" / "latest_bundle.json"
    if not p.exists():
        raise SystemExit("未找到 data/latest_bundle.json，请先运行 python3 update.py 更新题材追踪")
    b = json.loads(p.read_text(encoding="utf-8"))
    print("built:", build_html(b))

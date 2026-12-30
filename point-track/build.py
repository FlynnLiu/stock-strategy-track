#!/usr/bin/env python3
"""point-track · 页面渲染

4 个 Tab：实时追踪 / 策略明细 / 回测收益 / 模拟仓

刷新策略（2026-11-20 改）：
  · **只在交易日盘中**自动重载 —— 页面每 20s 问一次本地 /status，数据时刻变了才 reload
  · 非交易时段不重载，只把状态行改成「待机（非交易时段不刷新）· 上次检查 HH:MM:SS」
  · 连不上本地服务 / 盘中行情久未更新 → 在页头亮出醒目提示（告诉用户让我重启）
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys_path = HERE / "core"
import sys                                   # noqa: E402
sys.path.insert(0, str(sys_path))
import account as AC                         # noqa: E402
import strategies as S                       # noqa: E402
import market_calendar as CAL                # noqa: E402
import baseline as BL                        # noqa: E402  （逐只波段盈亏 / 基线超额）

DATA = HERE / "data"
PT_PORT = int(os.environ.get("PT_PORT", "8775"))   # 与 service.py 的手动刷新端口一致
# 自动刷新频率**对齐服务轮次**（2026-12-04）：服务 30 分钟一轮（行情与信号同轮），
# 页面就 30 分钟查一次。/status 里数据时刻变了才 reload，所以这个间隔只是"多久问一次"。
INTERVAL = int(os.environ.get("PT_INTERVAL", "1800"))
OUT = HERE / "index.html"


def J(p: Path, default=None):
    if not p.exists():
        return default if default is not None else {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:                        # noqa: BLE001
        return default if default is not None else {}


def fmt(v, d=2, unit=""):
    if v is None:
        return "—"
    return f"{v:,.{d}f}{unit}"


def symlink(inner: str, code: str, name: str = "") -> str:
    """标的名称 → 指标详情页链接（2026-12-29）。相对路径，file:// 与 iframe 内均可用。"""
    return (f'<a class="symlink" href="../stock-detail/index.html?code={code}&src=point" '
            f'title="查看 {name or code} 指标详情">{inner}</a>')


# ---------------------------------------------------------------------------
def tab_pools(pools: dict) -> str:
    """实时追踪子 tab：四策略（user / s2 / third / fourth）双视图。

    · 默认「矩阵总览」：一只标的只占一行，公共列（标的/现价/涨跌）只出现一次，
      右侧四列并排横向对比四策略，屏效与可读性最优，零横向滚动。
    · 一键切换「分策略明细」：2×2 四宫格，每格完整保留买入池/卖出池两张 6 列明细表。
    · 今日有操作/计划今日操作（如等14:00窗口）标的置顶且先买后卖；淡黄底只加在有成交或计划今日操作的策略格。
    · 顶部 6 个纯前端筛选胶囊（全部 / 今日有操作 / 今日新信号 / 买入信号 / 卖出信号 / 当前有持仓），不发请求、不打断定时器。
    """
    stocks = pools.get("stocks", [])
    meta = pools.get("meta", {})
    live_now = CAL.in_session()
    _day = str(meta.get("bar_dt") or "")[:10]
    _hhmm = str(meta.get("bar_dt") or "")[11:16]
    _sess_code, _ = CAL.session_state()
    _off_why = "" if live_now else {
        "pre": "未开盘", "lunch": "午休中", "post": "已收盘",
        "closed": "休市", "holiday": "休市"}.get(_sess_code, "已收盘")
    if live_now and _hhmm == "15:00":
        _off_why = "已收盘"
    _closed_bar = bool(_off_why)

    ACCS = {k: AC.load(k) for k in AC.ACCOUNTS}
    STRATS = (("user", "策略1 · 用户基准", "MA5 + 30m/60m MACD"),
              ("s2", "策略2 · 5日线防贴顶", "策略1 + 防贴顶 + ATR止损"),
              ("third", "策略3 · 60min", "60m MACD + BOLL中轨"),
              ("fourth", "策略4 · 资金流CMF", "CMF主力流 + 量能节奏"))

    def P(x):
        return x.get("pools") or {}

    def poses(strat) -> dict:
        return (ACCS.get(strat) or {}).get("positions") or {}

    def holding(strat, code) -> bool:
        return code in poses(strat)

    def trades_of(strat, code) -> list:
        tr = [t for t in ((ACCS.get(strat) or {}).get("trades") or [])
              if str(t.get("code")) == code]
        tr.sort(key=lambda t: str(t.get("ts") or ""))
        return tr

    def prev_state(strat, code, side: str) -> tuple[bool, str, str]:
        trs = trades_of(strat, code)
        td = [t for t in trs
              if str(t.get("ts"))[:10] == _day and t.get("side") == side]
        if td:
            cut = str(td[0].get("ts") or "")
            had = (side == "sell")
        else:
            cut = "9999-99-99"
            had = holding(strat, code)
        before = [t for t in trs if str(t.get("ts")) < cut]
        if had:
            buys = [t for t in before if t.get("side") == "buy"]
            if buys:
                return True, str(buys[-1].get("ts") or ""), "建仓"
            _ets = str((poses(strat).get(code) or {}).get("entry_ts") or "")
            return True, _ets, ("建仓" if _ets else "")
        sells = [t for t in before if t.get("side") == "sell"]
        if sells:
            return False, str(sells[-1].get("ts") or ""), "清仓"
        return False, "", ""

    def _why_buy(x, strat) -> str:
        if _closed_bar:
            return _off_why
        _lu, _px = x.get("lim_up"), (x.get("price") or 0)
        if _lu and _px >= _lu - 1e-6:
            return "已涨停"
        w = str(((x.get("entry") or {}).get(strat) or {}).get("why") or "")
        if "确认不足" in w:
            _m = re.search(r"\((\d+)/(\d+)根\)", w)
            if _m:
                return f"待确认第 {int(_m.group(2))} 根（现 {_m.group(1)}）"
            return "待确认"
        if w.startswith("等 "):
            _t = w[2:].split("（")[0].strip()
            return f"待 {_t} 操作" if _t else "待窗口"
        if "已过" in w:
            _m = re.search(r"等明日\s*(\d{2}:\d{2})", w)
            return f"待明日 {_m.group(1)} 操作" if _m else "待明日操作"
        if w:
            return w
        return "待执行"

    def _why_sell(x, strat, code) -> str:
        if ((x.get("veto") or {}).get(strat) or ""):
            return "风控持有"
        if _closed_bar:
            return _off_why
        _ld, _px = x.get("lim_dn"), (x.get("price") or 0)
        if _ld and _px and _px <= _ld + 1e-6:
            return "已跌停"
        _ets = str((poses(strat).get(code) or {}).get("entry_ts") or "")
        if _ets[:10] == _day:
            return "待 T+1 解锁"
        return "待执行"

    def today_op(x, strat, side) -> tuple[str, str, str]:
        code = x["code"]
        td = [t for t in trades_of(strat, code)
              if str(t.get("ts"))[:10] == _day]
        if side == "buy":
            buys = [t for t in td if t.get("side") == "buy"]
            if buys:
                return "买入", str(buys[-1].get("ts") or "")[5:16], "new"
            if prev_state(strat, code, "buy")[0]:
                return "持有", "", "okg"
            return f"买入观望·{_why_buy(x, strat)}", "", "amber"
        sells = [t for t in td if t.get("side") == "sell"]
        if sells:
            return "卖出", str(sells[-1].get("ts") or "")[5:16], "dng"
        if not prev_state(strat, code, "sell")[0]:
            return "维持空仓", "", "mut"
        return f"卖出观望·{_why_sell(x, strat, code)}", "", "amber"

    def _sig_times(x, strat, side) -> str:
        _ss = str((x.get("sig_since") or {}).get(strat) or "")
        lst = (((x.get("sig_today") or {}).get(strat) or {}).get(side) or [])
        if _ss and len(_ss) >= 16:
            if _ss[:10] == _day:
                return _ss[11:16]
            return f'<span class="sm">持续中（{_ss[5:16]} 起）</span>'
        if lst:
            return "、".join(lst)
        return '<span class="sm">—</span>'

    def _sig_short(x, strat) -> str:
        _ss = str((x.get("sig_since") or {}).get(strat) or "")
        if len(_ss) >= 16:
            if _ss[:10] == _day:
                return _ss[11:16]
            return f"持续·{_ss[5:10]}起"
        return "—"

    def _ss_is_today(x, strat) -> bool:
        _ss = str((x.get("sig_since") or {}).get(strat) or "")
        return len(_ss) >= 16 and _ss[:10] == _day

    def _sort_key(x, strat, side):
        lst = (((x.get("sig_today") or {}).get(strat) or {}).get(side) or [])
        if lst:
            return str(lst[-1])
        return str((x.get("sig_since") or {}).get(strat) or "")[11:16]

    def row(x, strat, side):
        chg = x.get("chg")
        if chg is None:
            chg_cell = '<td class="num">—</td>'
        else:
            cls = "up" if chg > 0 else ("dn" if chg < 0 else "")
            chg_cell = f'<td class="num {cls}">{chg:+.2f}%</td>'
        _kind = x.get("kind") or "stock"
        _kd = '<i class="kdb etf">ETF</i>' if _kind == "etf" else ""
        _np = 3 if _kind == "etf" else 2
        sig_cell = f'<td class="sigt">{_sig_times(x, strat, side)}</td>'
        had, ts, kind = prev_state(strat, x["code"], side)
        _st = ('<b class="sth">已建仓</b>' if had else '<b class="stn">未建仓</b>')
        _st2 = (f'<span class="oth">{kind} {ts[5:16]}</span>'
                if len(ts) >= 16 else "")
        st_cell = f'<td class="st">{_st}{_st2}</td>'
        lab, ots, ocls = today_op(x, strat, side)
        op_cell = (f'<td class="op {ocls}">{lab}'
                   + (f'<span class="oth">{ots}</span>' if ots else "")
                   + '</td>')
        _nm = f'{x["name"]}{_kd}<span class="cd">{x["code"]}</span>'
        return (f'<tr><td class="nm">{symlink(_nm, x["code"], x["name"])}</td>'
                f'<td class="num">{fmt(x["price"], _np)}</td>'
                f'{chg_cell}{sig_cell}{st_cell}{op_cell}</tr>')

    def pool(title, rows, side, strat, empty, cls=""):
        _head = ('<th>标的</th><th class="num">现价</th><th class="num">涨跌</th>'
                 '<th>信号起点<small>（今日新触发）</small></th>'
                 '<th>操作前状态</th>'
                 '<th>今日操作</th>')
        if not rows:
            return (f'<div class="box {cls}"><div class="bt">{title}'
                    f'<span class="cnt">0 只</span></div>'
                    f'<div class="empty">{empty}</div></div>')
        body = "".join(row(x, strat, side) for x in rows)
        return (f'<div class="box {cls}"><div class="bt">{title}'
                f'<span class="cnt">{len(rows)} 只</span></div>'
                f'<table><thead><tr>{_head}</tr></thead>'
                f'<tbody>{body}</tbody></table></div>')

    def split(strat) -> dict:
        buy = [x for x in stocks if P(x).get(strat) == "buy"]
        sell = [x for x in stocks if P(x).get(strat) == "sell"]
        sold = []
        for x in stocks:
            if x in sell or holding(strat, x["code"]):
                continue
            trs = trades_of(strat, x["code"])
            _td = [t for t in trs
                   if str(t.get("ts"))[:10] == _day and t.get("side") == "sell"]
            if _td:
                sold.append((x, str(_td[-1].get("ts") or "")[5:16]))
        out = {}
        for side, rows in (("buy", buy), ("sell", sell)):
            rows = sorted(rows, key=lambda x: -(x.get("chg") or 0))
            rows.sort(key=lambda x: _sort_key(x, strat, side), reverse=True)
            out[side] = rows
        out["sold"] = sold
        return out

    SPL = {k: split(k) for k, _, _ in STRATS}

    _bar_hm = str(meta.get("bar_dt") or "")[11:16]
    _is_close_bar = (_bar_hm == "15:00")

    def cell_act(x, strat) -> dict | None:
        """该策略格今日动作：今日已成交（done=True）或计划今日操作（done=False）。
        计划今日买：空仓 + 买入池 + 非收盘bar + op=='待建仓'（窗口未到如等14:00、或待确认，窗口已过则为'待明日建仓'）。
        计划今日卖：持仓 + 非T1锁定 + 非收盘bar + 无成本风控veto +（op为待卖出/止损待卖 或 方向信号sell）。
        空仓的卖出池信号无仓可卖、T+1锁死与15:00顺延次日，均不计入「计划今日操作」。
        """
        code = x["code"]
        pos = poses(strat).get(code)
        sig = P(x).get(strat)
        op = str((x.get("op") or {}).get(strat) or "")
        veto = bool((x.get("veto") or {}).get(strat))
        td = [t for t in trades_of(strat, code) if str(t.get("ts") or "")[:10] == _day]

        plan_buy = bool((not _is_close_bar) and pos is None and sig == "buy" and op == "待建仓")
        t1_lock = bool(pos) and str(pos.get("entry_ts") or "")[:10] == _day
        plan_sell = bool((not _is_close_bar) and pos is not None and not t1_lock and not veto
                         and (op in ("待卖出", "止损待卖") or sig == "sell"))
        if plan_buy:
            _lu, _px = x.get("lim_up"), (x.get("price") or 0)
            if _lu and _px >= _lu - 1e-6:
                reason = "涨停待开"
            else:
                w = str(((x.get("entry") or {}).get(strat) or {}).get("why") or "")
                if "确认不足" in w:
                    m2 = re.search(r"\((\d+)/(\d+)根\)", w)
                    reason = f"确认{m2.group(1)}/{m2.group(2)}" if m2 else "待确认"
                else:
                    mt = re.search(r"(\d{2}:\d{2})", w) if ("明日" not in w and "已过" not in w) else None
                    reason = f"等{mt.group(1)}" if mt else "待执行"
            return {"side": "buy", "done": False, "reason": reason}
        if plan_sell:
            _ld, _px = x.get("lim_dn"), (x.get("price") or 0)
            reason = "跌停待卖" if (_ld and _px and _px <= _ld + 1e-6) else "待执行"
            return {"side": "sell", "done": False, "reason": reason}
        if td:
            return {"side": td[-1].get("side") or "buy", "done": True, "reason": ""}
        return None

    def mx_cell(x, strat, sname, ca=None):
        if ca is None:
            ca = cell_act(x, strat)
        sig = P(x).get(strat)
        code = x["code"]
        ss_full = str((x.get("sig_since") or {}).get(strat) or "")
        is_today_start = _ss_is_today(x, strat) and sig in ("buy", "sell")
        if len(ss_full) >= 16:
            ss_txt = ss_full[11:16] if is_today_start else f"持续 {ss_full[5:10]}"
        else:
            ss_txt = "—"
        p_ = poses(strat).get(code)
        is_hold = p_ is not None
        # 今日真实成交（来自模拟仓账本 trades，非信号轮询时刻）
        td = [t for t in trades_of(strat, code) if str(t.get("ts") or "")[:10] == _day]
        deal_html = ""
        if td:
            _last_t = td[-1]
            _hm = str(_last_t.get("ts") or "")[11:16]
            _side_txt = "今买" if _last_t.get("side") == "buy" else "今卖"
            _dcls = "up" if _last_t.get("side") == "buy" else "dn"
            _cnt = f"×{len(td)}" if len(td) > 1 else ""
            deal_html = f' <b class="mxdeal {_dcls}">{_side_txt}{_hm}{_cnt}</b>'
        # 计划今日操作（尚未成交）标签：红底=计划买，绿底=计划卖
        plan_html = ""
        if ca and not ca["done"]:
            if ca["side"] == "buy":
                plan_html = ' <span class="mxplan pb">计划买</span>'
            else:
                plan_html = ' <span class="mxplan ps">计划卖</span>'
        # 当前真实持仓态（与模拟仓 positions 完全一致）
        pnl_html = ""
        if is_hold:
            cost = p_.get("cost")
            last = x.get("price") or p_.get("last")
            if cost and last:
                r = (last / cost - 1) * 100
                pc = "up" if r > 0 else ("dn" if r < 0 else "")
                pnl_html = f' <span class="{pc}" style="font-size:11px">{r:+.1f}%</span>'
            pos_html = '<b class="mxhold">持仓中</b>' + pnl_html
        else:
            pos_html = '<span class="mxflat">空仓</span>'

        act_line = (
            "今日动作：今日已" + ("买入" if ca["side"] == "buy" else "卖出") + "（真实成交，加淡黄底并置顶）"
            if (ca and ca["done"]) else (
                "今日动作：计划今日" + ("买入" if ca["side"] == "buy" else "卖出")
                + f"（尚未成交：{ca['reason']}，加淡黄底并置顶）" if ca else
                "今日动作：今日无成交，也不计划今日操作（白底，排在操作/计划之后）"
            )
        )
        td_txt = "；".join(f"{str(t.get('ts'))[11:16]} {'买' if t.get('side')=='buy' else '卖'}@{t.get('price')}" for t in td) or "今日无成交"

        if sig in ("buy", "sell"):
            badge = '<span class="mbs b-buy">买</span>' if sig == "buy" else '<span class="mbs b-sell">卖</span>'
            if ca and not ca["done"]:
                st_short = ("计划买·" if ca["side"] == "buy" else "计划卖·") + ca["reason"]
            else:
                lab, _ots, _ocls = today_op(x, strat, sig)
                if lab == "买入":
                    st_short = "今日已买" if not deal_html else "买入信号"
                elif lab == "卖出":
                    st_short = "今日已卖" if not deal_html else "卖出信号"
                elif lab.startswith("买入观望·"):
                    st_short = "待买:" + lab.split("·", 1)[1]
                elif lab.startswith("卖出观望·"):
                    st_short = "待卖:" + lab.split("·", 1)[1]
                else:
                    st_short = lab
                st_short = re.sub(r"待确认第\s*(\d+)\s*根（现\s*(\d+)）", r"待确认\2/\1", st_short)
                st_short = st_short.replace("（", "(").replace("）", ")")
            if len(st_short) > 12:
                st_short = st_short[:11] + "…"
            line1 = f'{badge}{pos_html}{deal_html}{plan_html}'
            st_html = f'<b class="mxst-today">{ss_txt}</b>' if is_today_start else ss_txt
            line2 = f'{st_html} · {st_short}'
            ps_had, ps_ts, _ = prev_state(strat, code, sig)
            title = (
                f"{sname}\n"
                f"当前信号：{'买入池' if sig == 'buy' else '卖出池'}（起点 {ss_full or '—'}）\n"
                f"当前模拟仓：{'持仓中（成本 ' + str(p_.get('cost')) + '）' if is_hold else '空仓'}\n"
                f"今日成交：{td_txt}\n"
                f"{act_line}\n"
                f"今日该方向操作前：{'已建仓' if ps_had else '未建仓'}"
            )
            td_cls = "mxtd mxact" if ca else "mxtd"
            return (f'<td class="{td_cls}" title="{title}">'
                    f'<div class="mxl1">{line1}</div>'
                    f'<div class="mxl2">{line2}</div></td>')

        # 无池子方向信号（如硬止损欠卖单独立于池子信号，仍需亮底提示计划今日卖）
        base_title = f"{sname}\n当前模拟仓{'持仓中（成本 ' + str(p_.get('cost')) + '）' if is_hold else '空仓'}，无池子方向信号\n今日成交：{td_txt}\n{act_line}"
        td_cls = "mxtd mxact" if ca else "mxtd mxnone"
        sub2 = (f"{('计划买·' if ca['side'] == 'buy' else '计划卖·') + ca['reason']}"
                if (ca and not ca["done"]) else "观望 · 无方向信号")
        return (f'<td class="{td_cls}" title="{base_title}">'
                f'<div class="mxl1">{pos_html}{deal_html}{plan_html}</div>'
                f'<div class="mxl2">{sub2}</div></td>')

    mx_rows = []
    n_new_any = n_buy_any = n_sell_any = n_hold_any = n_act_any = 0
    STRAT_KEYS = [k for k, _, _ in STRATS]

    def _mx_meta(x):
        cas = {k: cell_act(x, k) for k in STRAT_KEYS}
        live = [cas[k] for k in STRAT_KEYS if cas[k]]
        is_act = bool(live)
        is_buy_act = any(a["side"] == "buy" for a in live)
        # 行分组：0 = 含买（今日已买或计划今日买）置顶第一组；1 = 纯卖（今日已卖或计划今日卖）第二组；2 = 无今日操作/计划排最后
        grp = 0 if is_buy_act else (1 if is_act else 2)
        if grp == 0:
            sub = 0 if any(a["done"] and a["side"] == "buy" for a in live) else 1
            tss = ([str(t.get("ts") or "") for k in STRAT_KEYS for t in trades_of(k, x["code"])
                    if str(t.get("ts") or "")[:10] == _day and t.get("side") == "buy"]
                   if sub == 0 else
                   [str((x.get("sig_since") or {}).get(k) or "") for k in STRAT_KEYS
                    if cas[k] and not cas[k]["done"] and cas[k]["side"] == "buy"])
            ts_ref = max(tss) if tss else ""
        elif grp == 1:
            sub = 0 if any(a["done"] and a["side"] == "sell" for a in live) else 1
            tss = ([str(t.get("ts") or "") for k in STRAT_KEYS for t in trades_of(k, x["code"])
                    if str(t.get("ts") or "")[:10] == _day and t.get("side") == "sell"]
                   if sub == 0 else
                   [str((x.get("sig_since") or {}).get(k) or "") for k in STRAT_KEYS
                    if cas[k] and not cas[k]["done"] and cas[k]["side"] == "sell"])
            ts_ref = max(tss) if tss else ""
        else:
            sub, ts_ref = 0, ""
        nact = sum(1 for k in STRAT_KEYS if P(x).get(k) in ("buy", "sell"))
        nnew = sum(1 for k in STRAT_KEYS if _ss_is_today(x, k) and P(x).get(k) in ("buy", "sell"))
        return {"grp": grp, "sub": sub, "ts": ts_ref, "nactlive": len(live), "nact": nact,
                "nnew": nnew, "chg": x.get("chg") or 0, "code": x["code"], "cas": cas, "act": is_act}

    def _cmp_int(a, b):
        return (a > b) - (a < b)

    def _mx_cmp(xa, xb):
        ma, mb = _mx_meta(xa), _mx_meta(xb)
        for k in ("grp", "sub"):
            c = _cmp_int(ma[k], mb[k])
            if c:
                return c
        if ma["ts"] != mb["ts"]:
            return -1 if ma["ts"] > mb["ts"] else 1   # 时间晚的在前
        for k in ("nactlive", "nact", "nnew"):
            c = -_cmp_int(ma[k], mb[k])
            if c:
                return c
        c = -_cmp_int(ma["chg"], mb["chg"])
        if c:
            return c
        return -1 if ma["code"] < mb["code"] else (1 if ma["code"] > mb["code"] else 0)

    from functools import cmp_to_key
    _META = {x["code"]: _mx_meta(x) for x in stocks}
    for x in sorted(stocks, key=cmp_to_key(_mx_cmp)):
        m = _META[x["code"]]
        flags = {k: P(x).get(k) for k in STRAT_KEYS}
        is_new = any(flags[k] in ("buy", "sell") and _ss_is_today(x, k) for k in STRAT_KEYS)
        is_buy = any(flags[k] == "buy" for k in STRAT_KEYS)
        is_sell = any(flags[k] == "sell" for k in STRAT_KEYS)
        is_hold = any(holding(k, x["code"]) for k in STRAT_KEYS)
        is_act = m["act"]
        n_new_any += int(is_new)
        n_buy_any += int(is_buy)
        n_sell_any += int(is_sell)
        n_hold_any += int(is_hold)
        n_act_any += int(is_act)
        chg = x.get("chg")
        ccls = "up" if (chg or 0) > 0 else ("dn" if (chg or 0) < 0 else "")
        ctxt = f"{chg:+.2f}%" if chg is not None else "—"
        _np = 3 if x.get("kind") == "etf" else 2
        nbadge = '<span class="nbdg">新</span>' if is_new else ""
        cells = "".join(mx_cell(x, k, sname, m["cas"][k]) for k, sname, _ in STRATS)
        _mxn = (f'<div class="mxnm1">{x["name"]}{nbadge}</div>'
                f'<div class="mxnm2">{x["code"]}</div>')
        mx_rows.append(
            f'<tr data-act="{int(is_act)}" data-new="{int(is_new)}" data-buy="{int(is_buy)}" '
            f'data-sell="{int(is_sell)}" data-hold="{int(is_hold)}">'
            f'<td class="mxnm">{symlink(_mxn, x["code"], x["name"])}</td>'
            f'<td class="num mxpx">{fmt(x["price"], _np)}</td>'
            f'<td class="num {ccls} mxchg">{ctxt}</td>'
            f'{cells}</tr>')

    _ths = ('<th>标的</th><th class="num">现价</th><th class="num">涨跌</th>')
    for k, sname, ssub in STRATS:
        _ths += (f'<th class="mxth {"f4th" if k == "fourth" else ""}">'
                 f'{sname}<div class="mxsub">{ssub} · 买 {len(SPL[k]["buy"])} / 卖 {len(SPL[k]["sell"])}</div></th>')

    matrix_html = (
        '<div class="box mxbox" id="ptMatBox">'
        '<div class="mxempty" id="ptMxEmpty" style="display:none">当前筛选条件下没有匹配的标的</div>'
        f'<table class="mxt"><colgroup><col style="width:14%"><col style="width:6.5%">'
        f'<col style="width:7%"><col style="width:18.125%"><col style="width:18.125%">'
        f'<col style="width:18.125%"><col style="width:18.125%"></colgroup>'
        f'<thead><tr>{_ths}</tr></thead><tbody id="ptMxBody">{"".join(mx_rows)}</tbody></table>'
        '</div>')

    cards_html = []
    for k, sname, ssub in STRATS:
        d = SPL[k]
        sold_html = ""
        if d["sold"]:
            _p = "、".join(f"{x['name']}（{ts} 清仓）" for x, ts in d["sold"])
            sold_html = (f'<div class="ctip" style="padding-top:3px;padding-bottom:2px">'
                         f'<b>今日已清仓</b>：{_p} <span class="muted">（已无卖出信号）</span></div>')
        head = (f'<div class="colhead {"f4th" if k == "fourth" else ""}">'
                f'<b>{sname}</b><span>{ssub}</span>'
                f'<em>买 {len(d["buy"])} · 卖 {len(d["sell"])}</em></div>')
        b1 = pool("买入信号池", d["buy"], "buy", k, "暂无（当前无标的发出买入信号）")
        b2 = pool("卖出信号池", d["sell"], "sell", k, "暂无（当前无标的发出卖出信号）", "sellbox")
        cards_html.append(f'<div class="gcell">{head}{b1}{sold_html}{b2}</div>')
    detail_html = f'<div class="grid2x2" id="ptDetailBox">{"".join(cards_html)}</div>'

    toolbar = f"""
<div class="pttoolbar">
  <div class="ptvgrp">
    <button type="button" class="ptvbtn on" data-ptview="matrix">矩阵总览（四策略横向对比）</button>
    <button type="button" class="ptvbtn" data-ptview="detail">分策略明细（2×2 完整池表）</button>
  </div>
  <div class="ptfgrp" id="ptFilterGrp">
    <span class="ptflab">筛选：</span>
    <button type="button" class="ptfbtn on" data-ptfilter="all">全部 {len(stocks)}</button>
    <button type="button" class="ptfbtn" data-ptfilter="act">今日有操作 {n_act_any}</button>
    <button type="button" class="ptfbtn" data-ptfilter="new">今日新信号 {n_new_any}</button>
    <button type="button" class="ptfbtn" data-ptfilter="buy">含买入信号 {n_buy_any}</button>
    <button type="button" class="ptfbtn" data-ptfilter="sell">含卖出信号 {n_sell_any}</button>
    <button type="button" class="ptfbtn" data-ptfilter="hold">当前有持仓 {n_hold_any}</button>
  </div>
  <span class="pttip" id="ptModeTip">今日有操作/计划操作置顶（先买后卖）；淡黄底 = 今日有成交或计划今日操作，「计划买/卖」= 尚未成交</span>
</div>"""

    legend = """
<div class="ctip" style="background:#f7f9fc;border-radius:8px;padding:8px 12px;margin-top:2px">
  <b>四策略矩阵口径</b>（策略1 用户基准 · 策略2 5日线防贴顶 · 策略3 60min MACD · 策略4 资金流CMF）：<br>
  · <b>第一行 = 当前真实持仓与今日成交</b>：<span class="mbs b-buy">买</span> / <span class="mbs b-sell">卖</span> 为当前方向信号；
    <span class="mxhold">持仓中</span>（含浮盈%）/ <span class="mxflat">空仓</span> 来自该策略<b>当前模拟仓真实持仓</b>；
    加粗 <b class="mxdeal up">今买HH:MM</b> / <b class="mxdeal dn">今卖HH:MM</b> 为该策略<b>今日账本真实成交</b>（×N 表示今日多笔，取最新一笔）。<br>
  · <b>第二行 = 信号起点与状态原因</b>：起点显示 <code>HH:MM</code>（今日新触发为琥珀加粗字）或 <code>持续 MM-DD</code>；后半段为当前状态或计划原因（如 <code>计划买·等14:00</code>、<code>计划卖·待执行</code>、<code>待买:已收盘</code>）。<br>
  · <b>底色与置顶排序</b>：只有<b>今日有真实成交</b>（显示加粗今买/今卖）或<b>计划今日操作</b>（尚未成交，显示 <span class="mxplan pb">计划买</span>/<span class="mxplan ps">计划卖</span> 标签）的策略格才加<b>淡黄底</b>。
    今日操作与计划标的整体置顶，<b>先放买（今日已买或计划今日买）再放卖（今日已卖或计划今日卖）</b>；其余标的排后且白底。<br>
  · <b>「计划今日操作」口径</b>（与盘中追踪完全一致）：计划买 = 当前空仓、在买入池且今日建仓窗口未过（后端 <code>op=待建仓</code>，如信号等待 14:00 窗口或待确认，不含已过窗口的「待明日建仓」）；
    计划卖 = 当前持仓、未受 T+1 锁定、无成本型风控否决，且待执行卖出（<code>op=待卖出/止损待卖</code> 或持仓卖出信号成立，不含 15:00 收盘顺延次日与 T+1 锁定）。空仓触发卖出信号因无仓可卖不计入。<br>
  · <b>筛选胶囊</b>：「今日有操作」= 至少一个策略格今日有真实成交或计划今日操作；「今日新信号」= 至少一个策略的信号起点落在今日且在买/卖池；「当前有持仓」= 至少一个策略模拟仓当前持有该股。「新」徽标仅代表今日新信号。
</div>"""

    js = r"""
<script>
(function () {
  function bindPoolsToolbar() {
    var root = document.getElementById('ptMatBox');
    var detail = document.getElementById('ptDetailBox');
    if (!root || !detail || root.dataset.bound) return;
    root.dataset.bound = '1';
    var vbtns = [].slice.call(document.querySelectorAll('[data-ptview]'));
    var fbtns = [].slice.call(document.querySelectorAll('[data-ptfilter]'));
    var fgrp = document.getElementById('ptFilterGrp');
    var mtip = document.getElementById('ptModeTip');
    var empty = document.getElementById('ptMxEmpty');
    var rows = [].slice.call(document.querySelectorAll('#ptMxBody tr'));
    var curView = 'matrix', curFilter = 'all';
    try {
      curView = localStorage.getItem('pt_pools_view') || 'matrix';
      curFilter = localStorage.getItem('pt_pools_filter') || 'all';
    } catch (e) {}
    if (curView !== 'matrix' && curView !== 'detail') curView = 'matrix';
    if (['all', 'act', 'new', 'buy', 'sell', 'hold'].indexOf(curFilter) < 0) curFilter = 'all';

    function render() {
      var isM = curView === 'matrix';
      root.style.display = isM ? '' : 'none';
      detail.style.display = isM ? 'none' : '';
      if (fgrp) fgrp.style.display = isM ? '' : 'none';
      if (mtip) mtip.textContent = isM
        ? '今日有操作/计划操作置顶（先买后卖）；淡黄底 = 今日有成交或计划今日操作，「计划买/卖」= 尚未成交'
        : '每个策略一格，买入池与卖出池独立成表（字段与原版完全一致）';
      vbtns.forEach(function (b) { b.classList.toggle('on', b.dataset.ptview === curView); });
      fbtns.forEach(function (b) { b.classList.toggle('on', b.dataset.ptfilter === curFilter); });
      if (isM) {
        var vis = 0;
        rows.forEach(function (tr) {
          var ok = (curFilter === 'all') || tr.dataset[curFilter] === '1';
          tr.style.display = ok ? '' : 'none';
          if (ok) vis++;
        });
        if (empty) empty.style.display = vis ? 'none' : '';
      }
      try {
        localStorage.setItem('pt_pools_view', curView);
        localStorage.setItem('pt_pools_filter', curFilter);
      } catch (e) {}
    }
    vbtns.forEach(function (b) {
      b.addEventListener('click', function () { curView = b.dataset.ptview; render(); });
    });
    fbtns.forEach(function (b) {
      b.addEventListener('click', function () { curFilter = b.dataset.ptfilter; render(); });
    });
    render();
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', bindPoolsToolbar);
  } else {
    bindPoolsToolbar();
  }
})();
</script>
"""
    return toolbar + '<div id="ptViewWrap">' + matrix_html + detail_html + '</div>' + legend + js


def tab_rules(pools: dict | None = None) -> str:
    """策略明细：展示当前在跑的四策略（user / s2 / third / fourth）规则与实时信号计数。"""
    st = (pools or {}).get("stocks") or []

    def _cnt(k, side):
        return sum(1 for x in st if (x.get("pools") or {}).get(k) == side)

    cnt_txt = (f"当前实时池计数：策略1 买 <b>{_cnt('user', 'buy')}</b> / 卖 <b>{_cnt('user', 'sell')}</b> ｜ "
               f"策略2 买 <b>{_cnt('s2', 'buy')}</b> / 卖 <b>{_cnt('s2', 'sell')}</b> ｜ "
               f"策略3 买 <b>{_cnt('third', 'buy')}</b> / 卖 <b>{_cnt('third', 'sell')}</b> ｜ "
               f"策略4 买 <b>{_cnt('fourth', 'buy')}</b> / 卖 <b>{_cnt('fourth', 'sell')}</b>")

    # 动态读取 backtest.json，与回测页同源计算策略4的回测摘要
    bt4_txt = ""
    try:
        import json as _json
        from backtest import summarize as _btsum
        _bfile = Path(__file__).resolve().parent / "data" / "backtest.json"
        _bt = _json.loads(_bfile.read_text(encoding="utf-8")) if _bfile.exists() else {}

        def _fs(sm):
            return (f"收益 <b>{float(sm.get('ret') or 0)*100:+.2f}%</b>、超额持有 "
                    f"{float(sm.get('excess') or 0)*100:+.2f}%、最大回撤 "
                    f"<b>{float(sm.get('mdd') or 0)*100:.2f}%</b>、胜率 {float(sm.get('win') or 0)*100:.1f}%")

        _lines = []
        _r4 = ((_bt.get("fourth") or {}).get("rows")) or []
        if _r4:
            _pool_r4 = [r for r in _r4 if r.get("pool", True)]
            _all4 = (_bt.get("fourth") or {}).get("summary") or _btsum(_r4)
            _lines.append(f"· <b>全池 {_r4 and len(_r4)} 只 · 全区间</b>（{_bt.get('meta',{}).get('range',{}).get('start','')} ~ {_bt.get('meta',{}).get('range',{}).get('end','')}）：{_fs(_all4)}")
            if _pool_r4:
                _lines.append(f"· <b>核心底池 {len(_pool_r4)} 只 · 全区间</b>：{_fs(_btsum(_pool_r4))}")
        _s11 = _bt.get("since1101") or {}
        _r11 = ((_s11.get("fourth") or {}).get("rows")) or []
        if _r11:
            _p11 = [r for r in _r11 if r.get("pool", True)]
            if _p11:
                _lines.append(f"· <b>核心底池 {len(_p11)} 只 · 11-01 至今</b>：{_fs(_btsum(_p11))}（<b>最大回撤四策略最小</b>）")
        if _lines:
            bt4_txt = ("<br><b>回测表现（读取自最新 backtest.json，与回测页口径一致）</b>：<br>　"
                       + "<br>　".join(_lines))
    except Exception:
        bt4_txt = ""

    return f"""
<div class="box" style="border-left:3px solid #2563eb">
  <div class="bt">四策略总览（2026-12-28 起策略1/2/3 全保留 + 策略4 资金流CMF 转正上线）</div>
  <div class="note">{cnt_txt}</div>
  <div class="note" style="margin-top:6px">
    波段追踪由 <b>策略1（用户基准 · 5日线）</b>、<b>策略2（5日线防贴顶 + ATR 止损）</b>、
    <b>策略3（60min MACD + BOLL 中轨）</b>、<b>策略4（资金流 CMF-Pro · 量价资金流）</b> 四套策略独立覆盖运行。
    前三套均线/MACD 策略逻辑同源、持仓重叠较高，<b>全部保留不动</b>；新增的策略4 从主动买卖盘资金流与量能节奏切入，
    与策略1 持仓重叠度低（Jaccard 约 31.8%），提供差异化的收益与风控视角。
    实时追踪（含双视图矩阵总览）、盘中追踪、底池、模拟仓与回测页全部统一为这四策略；旧超跌 mine、双池重叠 both 与 13/123 重叠已彻底移除。
  </div>
</div>

<div class="box">
  <div class="bt">策略1 · 用户基准（内部键 user，账本 account_user.json）</div>
  <div class="note">
    <b>买入条件（全部同时满足）</b>：① 现价 ≥ 实时5日线（最近4日收盘 + 当前价 ÷ 5）；② 30min MACD 红柱或金叉；
    ③ 30min MA5 ≥ MA20（或金叉）；④ 60min MACD 红柱；⑤ 现价 ≥ 当日均价 VWAP；⑥ 距上次卖出已冷却 ≥ 16 根 30min bar。<br>
    <b>建仓时机</b>：仅在 <b>14:00 ~ 14:30</b> 窗口内建仓，且买入信号需<b>连续成立 ≥ 2 根</b> 30min bar。<br>
    <b>卖出条件（不受买入窗口限制）</b>：现价 &lt; 5日线 <b>且</b>（30min 绿柱或死叉）<b>且</b>（30min MA5 ≤ MA20 或死叉）。
  </div>
</div>

<div class="box" style="border-left:3px solid #16a34a">
  <div class="bt">策略2 · 新策略2：5日线防贴顶增强 + ATR 自适应止损（内部键 s2，账本 account_s2.json）</div>
  <div class="note">
    来自 2026-12-27《策略2 重新挖掘研究报告》的候选 C，冻结参数固定运行（不做自动滚动调参）。<br>
    <b>买入条件</b>：策略1 的<b>全部买入条件</b> ＋ 以下三道过滤：
    ① <b>当日涨幅 ≥ 0</b>（现价不低于昨日收盘价）；
    ② <b>防贴顶过滤</b>：现价距「昨日及以前 20 个交易日最高价（严格不含当日未完成日线）」至少留出 <b>0.5%</b> 空间
    （<code>px / hi20_prev - 1 ≤ -0.005</code>）；
    ③ <b>冷却 16 根</b> 30min bar。<br>
    <b>建仓时机</b>：与策略1 相同（<b>14:00 ~ 14:30</b> 窗口 + 连续确认 <b>2</b> 根 + 非涨停）。<br>
    <b>卖出条件（持仓口径，满足其一即卖，不限时段窗口）</b>：
    ① <b>ATR 自适应止损</b>：<code>w = min(max(2.0 × 买入bar的30m ATR14 ÷ 买入成本, 3%), 15%)</code>，浮亏 <code>px/cost - 1 ≤ -w</code> 时卖出；
    ② <b>策略1 破位卖出</b>：同策略1 破位三条件。
  </div>
</div>

<div class="box">
  <div class="bt">策略3 · 60min（内部键 third，账本 account_third.json）</div>
  <div class="note">
    <b>买入条件</b>：60min MACD 红柱（<code>hist &gt; 0</code>）<b>且</b> 现价 &gt; 60min BOLL(20,2) 中轨 <b>且</b> 现价 ≥ 当日 VWAP。<br>
    <b>建仓时机</b>：仅在 <b>14:00</b> 这一根 30min bar 买入（60min K 线在 14:00 收盘才出新一根数据），一次确认。<br>
    <b>卖出条件</b>：60min MACD 绿柱（<code>hist &lt; 0</code>）<b>或</b> 现价 &lt; 60min BOLL 中轨（OR，任一触发立即卖，不受窗口限制）。
  </div>
</div>

<div class="box" style="border-left:3px solid #7c3aed;background:linear-gradient(180deg,#fcfaff 0%,#ffffff 60%)">
  <div class="bt" style="color:#5b21b6">策略4 · 资金流 CMF-Pro（新转正，内部键 fourth，账本 account_fourth.json）</div>
  <div class="note">
    定位：量价关系 / 主力资金流策略。核心指标为 <b>CMF(k) 蔡金资金流</b>——最近 k 根 30min bar 的资金流乘数按成交量加权均值：
    <code>MFM = ((C−L)−(H−C))/(H−L)</code>（收盘越靠近最高说明主动买盘越积极），<code>CMF(k) = Σ(MFM×Vol) ÷ ΣVol</code>，直接刻画资金净流入强度，<b>不依赖均线方向</b>。<br>
    <b>指标与参数</b>（参数在 7~11 月训练/验证集选定并冻结，未按 12 月表现调参）：
    中期资金流 <code>CMF16</code>（约 2 日，买阈值 <b>0.04</b> / 卖阈值 <b>−0.02</b>）；
    短期资金流 <code>CMF10</code>（约 1.2 日，过滤阈值 ≥ 0 / 踩踏阈值 <b>−0.12</b>）；
    量能节奏 <code>pace</code>：今日截至当前时刻的累计成交量进度 ÷ 过去 10 个完整交易日同一时刻的平均日内成交量进度，买入要求 <code>pace ≥ 0.75</code>（剔除缩量冷门/无量假突破）。<br>
    <b>买入条件（全部同时满足）</b>：① <code>CMF16 ≥ 0.04</code>（中期资金持续净流入）；
    ② <code>CMF10 ≥ 0</code>（短期资金未背离流出）；
    ③ <code>pace ≥ 0.75</code>（量能活跃度不低于近期常态的 75%）；
    ④ 现价 ≥ 当日均价 VWAP；
    ⑤ 距同策略上次卖出冷却 <b>≥ 16 根</b> 30min bar。<br>
    <b>建仓时机</b>：仅在 <b>14:00 ~ 14:30</b> 窗口内建仓，买入信号需<b>连续成立 ≥ 2 根</b> 30min bar（与策略1 一致，避开早盘噪声）。<br>
    <b>卖出条件（持仓口径，满足其一即卖，不限买入窗口）</b>：
    ① <b>8% 硬止损</b>：<code>px/cost − 1 ≤ −8%</code>；
    ② <b>短期踩踏离场</b>：<code>CMF10 &lt; −0.12</code> <b>且</b> 当日跌幅 &lt; <b>−1.5%</b>（资金恐慌流出 + 价格确认同步走弱）；
    ③ <b>双共振离场</b>：<code>CMF16 &lt; −0.02</code>（中期资金转净流出）<b>且</b> 现价跌破 <b>30min MA20</b>（资金与价格趋势双确认才卖，避免单指标毛刺洗飞）。<br>
    <b>页面展示口径说明</b>：模拟仓持仓股严格按上述三条持仓规则判卖；「卖出池」展示满足②或③方向性出场的标的（不带成本项），与策略1/2/3 的池子/持仓口径一致。{bt4_txt}<br>
    <b>适用边界与防过拟合提示</b>：参数严格按 7~11 月样本选定，12 月为定参后数据。策略4 在 6~7 月高波动急跌段和扩池 77 只上的表现弱于均线策略（全区间核心底池收益低于策略1 但回撤更小）；
    其核心优势在于 <b>11 月以来的低回撤（四策略最小）+ 高胜率 + 与策略1/2/3 的低相关性互补</b>。仅建议用于 39 只核心底池跟踪，不建议直接外推到小盘低流动性标的。
  </div>
</div>

<div class="box">
  <div class="bt">四策略共用的交易纪律与执行边界</div>
  <div class="note">
    · <b>独立账本与额度</b>：四本模拟仓各自独立现金与持仓，初始本金 = 100 万 × 底池标的数，单只单笔买入预算 100 万元、一次买满整手（一手超过 100 万预算时按一手成交，预留手续费现金约束）。<br>
    · <b>A股 T+1</b>：当日买入的股份当日不可卖；卖出信号被 T+1 锁住时记挂起卖单（<code>sell_pending</code>），次一可交易日且卖出理由仍成立时补卖（若理由消失自动取消欠单，防「先卖后立刻买回」）。<br>
    · <b>涨跌停约束</b>：涨停价买不进（下轮重试），跌停价卖不出（挂欠单，跌停打开立即补卖）；补卖成功后当日禁买，正常卖出同一根 bar 内不买回。<br>
    · <b>15:00 收盘 bar 不成交</b>：14:30~15:00 这根 bar 收盘后连续竞价已结束，只更新信号与估值、不下单，欠单顺延次日。<br>
    · <b>费用口径</b>：模拟仓实盘/回溯按成交额计佣金万 2.5（最低 5 元）+ 印花税 0.05%（仅卖出、股票），不计额外虚拟滑点；
    回测页（<code>bt_tranche.run_tranche</code>）在相同信号与时机规则上另加双边 10bp 滑点，并同样执行 15:00 不成交与冷却规则。<br>
    · <b>冷却期恢复</b>：服务重启时冷却状态先从 <code>pools.json</code> 恢复，缺失时自动从各账户最后一笔卖出流水回填，不会因重启丢失冷却保护。<br>
    · <b>新策略回溯方式</b>：策略4 上线时以 <code>rebuild_accounts.py --only=fourth --with-cache</code> 单独重放生成
    <code>account_fourth.json</code>（起点 2026-12-07 10:00，按已收盘 bar 收盘价成交至最新已收盘 bar），<b>绝不覆盖或改写</b> 策略1/2/3 已有的实盘模拟仓账本与今日实盘非整点成交流水。
  </div>
</div>"""




FIXNOTE = """<div class="box" style="border-left:3px solid #2563eb;background:#f8fbff">
  <div class="bt">回测口径说明（2026-12-28 四策略版 · 策略1 / 策略2 / 策略3 / 策略4）</div>
  <div class="note">
    · 本页包含 <b>策略1（user · 5日线基准）</b>、<b>策略2（s2 · 5日线防贴顶）</b>、<b>策略3（third · 60min）</b>、
      <b>策略4（fourth · 资金流CMF）</b> 四套策略与买入持有基准（已移除早期超跌 mine、双池重叠与 13/123 重叠）。<br>
    · 四策略统一使用生产引擎 <code>bt_tranche.run_tranche</code>、同一批本地 30min 已收盘 K 线、
      同一建仓时机配置（<code>ENTRY_TIMING</code>：策略1/2/4 为 14:00~14:30 + 确认2根，策略3 为 14:00 + 确认1根）；
      策略2 的 ATR 自适应止损、策略4 的 8%硬止损/短期踩踏/资金流双共振出场均在各自信号函数持仓分支内原生执行。<br>
    · 成本 = 双边 10bp 滑点 + 佣金万2.5（最低5元）+ 卖出印花税 0.05%；15:00 收盘 bar 不成交；
      指标预热不足处（前 45 根）不交易；已修复分段回测末根估值使用全序列末根价格的未来函数（分段/全窗口口径现已严格一致）。<br>
    · 回测不修改模拟仓账本；模拟仓的真实表现请看「底池」与「模拟仓」子 tab（按账户成交口径记账）。
  </div>
</div>"""


def _bt_snapshot(bt: dict, tag: str, recommend: dict | None = None) -> str:
    """单个回测区间的面板：全量/底池汇总对比表 + 可排序/筛选的逐标的明细表（策略1/2/3/4）。"""
    from backtest import summarize as _bt_summarize
    S_KEYS = ("user", "s2", "third", "fourth")
    LBL = {"user": "策略1 · 5日线基准", "s2": "策略2 · 5日线防贴顶", "third": "策略3 · 60min", "fourth": "策略4 · 资金流CMF"}
    rec = recommend or {}
    _rec_s1_top = {str(x.get("code")): x for x in (rec.get("s1") or [])}
    _rec_s2_top = {str(x.get("code")): x for x in (rec.get("s2") or [])}
    _rec_sc_s1 = (rec.get("scores") or {}).get("s1") or {}
    _rec_sc_s2 = (rec.get("scores") or {}).get("s2") or {}
    _n_rec_s1 = len(_rec_s1_top)
    _n_rec_s2 = len(_rec_s2_top)
    _n_rec_inter = len(set(_rec_s1_top) & set(_rec_s2_top))

    def _summary_table(subset: str) -> str:
        sums = {}
        bh_sum = None
        for k in S_KEYS:
            rows = (bt.get(k) or {}).get("rows") or []
            if subset == "pool":
                rows = [r for r in rows if r.get("pool", True)]
            sm = _bt_summarize(rows) if rows else (bt.get(k) or {}).get("summary") or {}
            sums[k] = sm
            bh_sum = sm.get("bh", 0.0)
        bh_sum = float(bh_sum or 0.0)
        bh_mdd = 0.0  # 页面不单独列持有 MDD，展示收益与超额对照即可

        def srow(label, sm, hi=False):
            ret = float(sm.get("ret") or 0.0)
            ex = float(sm.get("excess") or 0.0)
            mdd = float(sm.get("mdd") or 0.0)
            trades = float(sm.get("trades") or 0.0)
            win = float(sm.get("win") or 0.0) * 100
            calmar = (ret / abs(mdd)) if mdd < -1e-9 else None
            cls_r = "up" if ret > 0 else ("dn" if ret < 0 else "")
            cls_e = "up" if ex > 0 else ("dn" if ex < 0 else "")
            style = ' style="background:#f0f7ff;font-weight:600"' if hi else ""
            cal_txt = f"{calmar:.2f}" if calmar is not None else "—"
            return (f"<tr{style}><td>{label}</td>"
                    f'<td class="num {cls_r}">{ret*100:+.2f}%</td>'
                    f'<td class="num {cls_e}">{ex*100:+.2f}%</td>'
                    f'<td class="num dn">{mdd*100:.2f}%</td>'
                    f'<td class="num">{trades:.1f}</td>'
                    f'<td class="num">{win:.1f}%</td>'
                    f'<td class="num">{cal_txt}</td></tr>')

        rows_h = (srow(LBL["user"], sums["user"])
                  + srow(LBL["s2"], sums["s2"], hi=True)
                  + srow(LBL["third"], sums["third"])
                  + srow(LBL["fourth"], sums["fourth"], hi=True)
                  + f'<tr><td>买入持有（不动）</td><td class="num">{bh_sum*100:+.2f}%</td>'
                    f'<td class="num">0.00%</td><td class="num">—</td>'
                    f'<td class="num">—</td><td class="num">—</td><td class="num">—</td></tr>')
        return f"""
<table class="bt-sum-tbl"><thead><tr>
  <th>策略</th><th class="num">绝对收益</th><th class="num">超额(vs买入持有)</th>
  <th class="num">最大回撤</th><th class="num">平均笔数/只</th><th class="num">胜率</th><th class="num">收益/回撤比</th>
</tr></thead><tbody>{rows_h}</tbody></table>"""

    _n_all = len((bt.get("user") or {}).get("rows") or [])
    _n_pool_rows = sum(1 for r in ((bt.get("user") or {}).get("rows") or []) if r.get("pool", True))

    # ---- 逐标的明细（服务端按策略2 收益降序输出初始顺序）----
    u_map = {r["code"]: r for r in (bt.get("user") or {}).get("rows") or []}
    s2_map = {r["code"]: r for r in (bt.get("s2") or {}).get("rows") or []}
    t3_map = {r["code"]: r for r in (bt.get("third") or {}).get("rows") or []}
    t4_map = {r["code"]: r for r in (bt.get("fourth") or {}).get("rows") or []}
    order_codes = sorted(u_map.keys(),
                         key=lambda c: -(s2_map.get(c, {}).get("ret") or 0.0))

    def _num(v):
        try:
            return f"{float(v):.6f}"
        except (TypeError, ValueError):
            return "0"

    def cell(r):
        if not r:
            return '<td class="num">—</td>'
        ret, ex = r.get("ret") or 0.0, r.get("excess") or 0.0
        tr_n, win = r.get("trades") or 0, (r.get("win") or 0.0) * 100
        cls_r = "up" if ret > 0 else ("dn" if ret < 0 else "")
        cls_e = "up" if ex > 0 else ("dn" if ex < 0 else "")
        return (f'<td class="num"><b class="{cls_r}">{ret*100:+.2f}%</b>'
                f'<div class="sm"><span class="{cls_e}">超额 {ex*100:+.2f}%</span>'
                f' · {tr_n}笔 · 胜率{win:.0f}%</div></td>')

    trs_html = []
    for code in order_codes:
        uu = u_map.get(code) or {}
        ss2 = s2_map.get(code) or {}
        tt3 = t3_map.get(code) or {}
        tt4 = t4_map.get(code) or {}
        _r1 = _rec_s1_top.get(code)
        _r2 = _rec_s2_top.get(code)
        badges = ""
        if _r1:
            badges += f'<i class="kdb rec s1" title="策略1 推荐 Top{_n_rec_s1} · 第 {_r1.get("rank","")} 名 · 综合分 {_r1.get("score","")}">策略1荐</i>'
        if _r2:
            badges += f'<i class="kdb rec s2" title="策略2 推荐 Top{_n_rec_s2} · 第 {_r2.get("rank","")} 名 · 综合分 {_r2.get("score","")}">策略2荐</i>'
        if uu.get("pool", True):
            badges += '<i class="kdb pool">底池</i>'
        # 策略2 超额减策略1 超额（pt）
        diff_ex = ((ss2.get("excess") or 0.0) - (uu.get("excess") or 0.0)) * 100
        cls_d = "up" if diff_ex > 0 else ("dn" if diff_ex < 0 else "")
        bh_row = '<td class="num">' + (f"{(uu.get('bh') or 0)*100:+.2f}%") + "</td>"
        trs_html.append(
            f'<tr data-u-ret="{_num(uu.get("ret"))}" data-u-ex="{_num(uu.get("excess"))}" '
            f'data-u-trades="{_num(uu.get("trades"))}" data-u-win="{_num(uu.get("win"))}" '
            f'data-s2-ret="{_num(ss2.get("ret"))}" data-s2-ex="{_num(ss2.get("excess"))}" '
            f'data-s2-trades="{_num(ss2.get("trades"))}" data-s2-win="{_num(ss2.get("win"))}" '
            f'data-t3-ret="{_num(tt3.get("ret"))}" data-t3-ex="{_num(tt3.get("excess"))}" '
            f'data-t3-trades="{_num(tt3.get("trades"))}" data-t3-win="{_num(tt3.get("win"))}" '
            f'data-t4-ret="{_num(tt4.get("ret"))}" data-t4-ex="{_num(tt4.get("excess"))}" '
            f'data-t4-trades="{_num(tt4.get("trades"))}" data-t4-win="{_num(tt4.get("win"))}" '
            f'data-bh="{_num(uu.get("bh"))}" data-d-ex="{_num(diff_ex)}" '
            f'data-pool="{1 if uu.get("pool", True) else 0}" '
            f'data-rec-s1="{1 if _r1 else 0}" data-rec-s2="{1 if _r2 else 0}">'
            f'<td class="nm">{uu.get("name", code)}<span class="cd">{code}</span> {badges}</td>'
            + cell(uu) + cell(ss2) + cell(tt3) + cell(tt4)
            + bh_row
            + f'<td class="num {cls_d}">{diff_ex:+.2f}pt</td></tr>'
        )

    _sk_opts = [
        ("s2_ret", "策略2 绝对收益"), ("s2_ex", "策略2 超额收益"),
        ("u_ret", "策略1 绝对收益"), ("u_ex", "策略1 超额收益"),
        ("t3_ret", "策略3 绝对收益"), ("t3_ex", "策略3 超额收益"),
        ("t4_ret", "策略4 绝对收益"), ("t4_ex", "策略4 超额收益"),
        ("d_ex", "策略2 比策略1 超额差"), ("bh", "买入持有收益"),
        ("s2_trades", "策略2 笔数"), ("s2_win", "策略2 胜率"),
        ("u_trades", "策略1 笔数"), ("t3_trades", "策略3 笔数"), ("t4_trades", "策略4 笔数"),
    ]
    _opts_html = "".join(
        f'<option value="{k}"{" selected" if k == "s2_ret" else ""}>{lab}</option>'
        for k, lab in _sk_opts)

    return f"""
<div class="btsumtabs" role="tablist" aria-label="汇总标的范围">
  <span class="sl">汇总范围</span>
  <button type="button" class="btsumtab on" data-scope="all" role="tab" aria-selected="true">全量 {_n_all} 只（底池 {_n_pool_rows} + 扩展 {_n_all - _n_pool_rows}）</button>
  <button type="button" class="btsumtab" data-scope="pool" role="tab" aria-selected="false">只看底池 {_n_pool_rows} 只</button>
</div>
<div class="btsum on" data-scope="all">{_summary_table("all")}</div>
<div class="btsum" data-scope="pool">{_summary_table("pool")}</div>

<div class="box btdetail" id="btDetail-{tag}" data-bt="{tag}">
  <div class="bt">逐标的收益明细（策略1 / 策略2 / 策略3 / 策略4）
    <span class="cnt">点击表头或下方条件可排序筛选</span>
  </div>
  <div class="bt-toolbar">
    <label>排序：<select class="bt-sortkey">{_opts_html}</select></label>
    <button type="button" class="bt-sortdir">↓ 降序</button>
    <label class="chk"><input type="checkbox" class="bt-onlypool"> 只看底池</label>
    <label>推荐：<select class="bt-recflt">
      <option value="all">全部标的</option>
      <option value="s1">仅策略1 推荐（{_n_rec_s1}）</option>
      <option value="s2">仅策略2 推荐（{_n_rec_s2}）</option>
      <option value="either">任一策略推荐</option>
      <option value="inter">两策略共同推荐（{_n_rec_inter}）</option>
    </select></label>
    <span class="sm bt-sorthint"></span>
  </div>
  <div style="overflow-x:auto">
  <table class="bt-tbl"><thead><tr>
    <th>标的</th>
    <th class="num" data-skey="u_ret" title="点击按策略1收益排序">策略1 收益（超额·笔数·胜率）</th>
    <th class="num" data-skey="s2_ret" title="点击按策略2收益排序">策略2（新）收益（超额·笔数·胜率）</th>
    <th class="num" data-skey="t3_ret" title="点击按策略3收益排序">策略3 收益（超额·笔数·胜率）</th>
    <th class="num" data-skey="t4_ret" title="点击按策略4收益排序">策略4 收益（超额·笔数·胜率）</th>
    <th class="num" data-skey="bh" title="点击按买入持有排序">买入持有</th>
    <th class="num" data-skey="d_ex" title="点击按策略2减策略1超额差排序">策略2 比策略1<br>超额差</th>
  </tr></thead><tbody>{"".join(trs_html)}</tbody></table>
  </div>
  <div class="ctip">
    徽标说明：<i class="kdb rec s1">策略1荐</i> / <i class="kdb rec s2">策略2荐</i> = 按全区间与 11-01 至今两段、
    绝对收益与超额收益四项百分位等权综合分各选出的 Top{rec.get("meta", {}).get("top_n", 30)}（仅供选股参考，回测本身对全池全部标的统一运行）。
  </div>
</div>"""

def tab_backtest(bt: dict) -> str:
    """回测收益子 tab（策略1/2/3/4，支持默认全区间与「11-01 至今」两个区间切换）。"""
    if not bt:
        return '<div class="box"><div class="empty">尚无回测数据，先运行 python backtest.py</div></div>'
    _snaps = [("full", "默认区间", bt)]
    _s2 = bt.get("since1101")
    if _s2:
        _snaps.append(("1101", (_s2.get("meta") or {}).get("label") or "11-01 至今", _s2))
    _btns = ""
    _panels = ""
    for _tag, _lab, _snap in _snaps:
        _rng = ((_snap.get("meta") or {}).get("range") or {})
        _sub = (f'{_rng.get("start","")} ~ {_rng.get("end","")}' if _rng.get("start") else "")
        _btns += (
            f'<button type="button" class="btrtab{" on" if _tag == "full" else ""}" '
            f'data-bt="{_tag}" role="tab">{_lab}<span class="sm">{_sub}</span></button>')
        _panels += (
            f'<div class="btpanel{" on" if _tag == "full" else ""}" data-bt="{_tag}">'
            f'{_bt_snapshot(_snap, _tag, bt.get("recommend"))}</div>')
    _tabbar = ""
    if len(_snaps) > 1:
        _tabbar = (f'<div class="btrtabs" id="btRangeTabs" role="tablist">'
                   f'<span class="sl">回测区间</span>{_btns}</div>')
    return FIXNOTE + _tabbar + _panels


def tab_pool() -> str:
    """底池：按标的看模拟仓表现，**支持多策略切换**（2026-12-03 用户要求）

    三列核心口径：
      · **波段盈亏** = 市值 − 净投入（该标的累计交易盈亏，含当前持仓浮盈）
      · **累计超额收益** = 波段盈亏 − 基线盈亏
        （基线 = 11-20 收盘 **满仓 100 万**买入持有不动，四本账共用同一条基线）
      · **累计总收益** = 波段盈亏 ÷ 单只额度

    策略切换：顶部四张卡片各代表一本账（策略1 / 策略2 / 策略3 / 策略4），
    点卡片切到那本账的底池表，再点一次回策略1（= 默认视图）。
    写法照搬「模拟仓」Tab 的 `.accf` 筛选器：内容全部**服务端渲染好**，
    JS 只切 `display`，所以切换不打乱排序、也不发请求。
    """
    def cls(v):
        """涨红跌绿（本模块没有全局 cls，其他 tab 都是就地写的）"""
        if v is None:
            return ""
        return "up" if v > 0 else ("dn" if v < 0 else "")

    def f2(v, d=2):
        return fmt(v, d)

    def pct(v, d=2):
        return "—" if v is None else f"{v*100:+,.{d}f}%"

    wl = json.loads((HERE / "watchlist.json").read_text(encoding="utf-8")).get("stocks") or []
    pools = J(DATA / "pools.json", {})
    px = {r["code"]: r.get("price") for r in (pools.get("stocks") or []) if r.get("price")}

    # 四本账各算一份（基线共用，因为基线跟策略无关、只跟标的与日期有关）
    data = {}
    for key in AC.ACCOUNTS:
        acc = AC.load(key)
        if not acc:
            continue
        quota = float((acc.get("meta") or {}).get("amount_per_trade") or 1_000_000)
        data[key] = {
            "acc": acc, "quota": quota,
            "sm": BL.summary(acc, wl, quota, px),
            "name": (AC.ACCOUNTS[key].get("name") or key),
            "short": (AC.ACCOUNTS[key].get("name") or key).split("·")[-1].strip(),
        }
    if not data:
        return '<div class="box"><div class="empty">尚无模拟仓数据</div></div>'

    first = "user" if "user" in data else next(iter(data))

    # ---------- 顶部：四张可点击的策略卡 ----------
    cards = ""
    for key, d in data.items():
        sm = d["sm"]
        cards += f'''<div class="psc{' on' if key == first else ''}" data-strat="{key}"
     role="button" tabindex="0"
     title="点击查看「{d['short']}」的底池明细">
  <div class="psn">{d['name']}<span class="pschk">查看中</span></div>
  <div class="psrow"><span>波段盈亏</span>
    <b class="{cls(sm['wave'])}">{f2(sm['wave'],0)}</b></div>
  <div class="psrow"><span>累计超额</span>
    <b class="{cls(sm['excess'])}">{f2(sm['excess'],0)}
      <span class="sm">{pct(sm['excess_ret'])}</span></b></div>
  <div class="psrow"><span>持仓 / 交易过</span>
    <b>{sm['n_holding']} / {sm['n_traded']}<span class="sm">仓位 {sm['pos_pct']*100:.0f}%</span></b></div>
</div>'''

    # ---------- 每本账一块明细（KPI + 表 + 说明）----------
    bodies = ""
    for key, d in data.items():
        sm, quota = d["sm"], d["quota"]
        kpi = f"""<div class="kpis">
  <div class="kpi"><div class="kl">波段盈亏合计</div>
    <div class="kv {cls(sm['wave'])}">{f2(sm['wave'],0)}</div>
    <div class="kn">≈ 已实现 {f2(sm['realized'],0)} + 浮动 {f2(sm['float'],0)}
      − 买入费 {f2(sm['buy_fee'],0)}<span class="sm">　取整残差
      {sm['ident_gap']:+.2f}</span></div></div>
  <div class="kpi"><div class="kl">基线（{sm['base_date']} 满仓不动）</div>
    <div class="kv {cls(sm['base'])}">{f2(sm['base'],0)}</div>
    <div class="kn">基准收益 {pct(sm['base_ret'])}　{f2(quota,0)}/只</div></div>
  <div class="kpi"><div class="kl">累计超额收益</div>
    <div class="kv {cls(sm['excess'])}">{f2(sm['excess'],0)}</div>
    <div class="kn">{pct(sm['excess_ret'])}（本金 {f2(sm['init'],0)}）</div></div>
  <div class="kpi"><div class="kl">持仓 / 交易过</div>
    <div class="kv">{sm['n_holding']} / {sm['n_traded']}</div>
    <div class="kn">共 {len(wl)} 只 · 仓位 {sm['pos_pct']*100:.0f}%</div></div>
</div>"""

        # 按「累计超额」降序：最好的在最上，最差的在最下
        order = sorted(sm["per"].values(),
                       key=lambda v: -(v["excess"] if v["excess"] is not None else -1e18))
        body = ""
        for v in order:
            tag = ('<span class="tag red">持仓</span>' if v["holding"]
                   else ('<span class="tag gray">空仓</span>'))
            body += f'''<tr class="{'hl' if v['holding'] else ''}">
  <td class="nm">{v['name']}<span class="cd">{v['code']}</span></td>
  <td class="num">{f2(v['px'], 2) if v['px'] else '—'}</td>
  <td class="num sm">{f2(v['p0'], 2) if v['p0'] else '—'}</td>
  <td class="num {cls(v['wave'])}" title="≈ 已实现 {f2(v['realized'],0)} + 浮动 {f2(v['float'],0)} − 买入费 {f2(v['buy_fee'],0)}（取整残差 {v['ident_gap']:+.2f}）">{f2(v['wave'], 0)}</td>
  <td class="num">{f2(v['base'], 0) if v['base'] is not None else '—'}</td>
  <td class="num {cls(v['excess'])}">{f2(v['excess'], 0) if v['excess'] is not None else '—'}</td>
  <td class="num {cls(v['excess_ret'])}">{pct(v['excess_ret']) if v['excess_ret'] is not None else '—'}</td>
  <td class="num {cls(v['total_ret'])}">{pct(v['total_ret'])}</td>
  <td class="num sm">{v['trips']}</td>
  <td>{tag}</td>
</tr>'''

        tot = f'''<tr class="tot">
  <td>合计 / 平均</td><td></td><td></td>
  <td class="num {cls(sm['wave'])}">{f2(sm['wave'],0)}</td>
  <td class="num">{f2(sm['base'],0)}</td>
  <td class="num {cls(sm['excess'])}">{f2(sm['excess'],0)}</td>
  <td class="num {cls(sm['excess_ret'])}">{pct(sm['excess_ret'])}</td>
  <td class="num {cls(sm['actual_ret'])}">{pct(sm['actual_ret'])}</td>
  <td class="num sm">{sum(v['trips'] for v in sm['per'].values())}</td>
  <td></td></tr>'''

        bodies += f"""<div class="pbody{' hide' if key != first else ''}" data-strat="{key}">
  {kpi}
  <div class="scr"><table class="tbl">
    <thead><tr><th>标的</th><th class="num">现价</th><th class="num">基线价</th>
      <th class="num">波段盈亏</th><th class="num">基线盈亏</th>
      <th class="num">累计超额</th><th class="num">超额收益</th>
      <th class="num">累计总收益</th><th class="num">往返</th><th>模拟仓</th></tr></thead>
    <tbody>{body}{tot}</tbody></table></div>
</div>"""

    return f"""<div class="box" id="ppool">
  <div class="bt">底池 · 按标的看模拟仓表现
    <span class="cnt">四本账共用基线 = {data[first]['sm']['base_date']} 收盘价<b>满仓持有不动</b>
      （{f2(data[first]['quota'],0)}/只）　「累计总收益」分母固定为额度</span></div>
  <div class="pstrats">{cards}</div>
  <div class="sect">三列怎么算
    <span class="rhint">波段盈亏 = 市值 − 净投入（累计，含当前浮盈）；
      累计超额 = 波段盈亏 − 基线盈亏；累计总收益 = 波段盈亏 ÷ 单只额度</span></div>
  {bodies}
  <div class="note">
    · <b>波段盈亏</b>是「买入→卖出（或至今）」的累加。它<b>不等于</b>「模拟仓」页的
      「已实现盈亏」——两者差<b>当前持仓的浮动盈利</b>：
      波段盈亏 ≈ 已实现（已卖出笔）+ 浮动（当前持仓）− 买入费。
      「已实现」只算已经落袋的部分。
    · 上面那个「取整残差」（¥ 几十元级）<b>不是账错</b>：行情源给的 30 分钟收盘价是
      <b>4 位小数</b>（如 25.9894），而账本的成本价只存 <b>3 位</b>（A 股报价习惯）
      → 买入金额按 4 位价结算、成本额按 3 位价折算，逐只差「数量 × 第 4 位小数」。
      现金、市值、账户总额三条都<b>精确闭合（差 0）</b>，只有这一列的拆分带残差；
      残差恒等于「Σ(数量 × 账本价 − 买入金额)」，校验脚本按此硬判。
    · <b>累计超额为负</b>不一定是选股差：本模块账户平均仓位通常只有三到五成
      （策略只在买入池时持仓），而基线是满仓 ——
      上涨行情里「没满仓」本身就是机会成本。这是策略的真实代价，不是算错。
    · <b>累计总收益</b>用固定分母（单只额度），所以能和基线、能和其他标的横比；
      若用「累计投入」作分母，交易次数多的标的会显得虚低。
    · <b>策略切换</b>：点上方卡片切到那本账，再点一次回策略1。基线四本账相同
      （只跟标的与日期有关），所以超额差异来自各自的交易。
  </div>
</div>"""


def tab_accounts() -> str:
    cards, poses, trades, swings = [], [], [], []
    for key, meta in AC.ACCOUNTS.items():
        acc = AC.load(key)
        s = AC.summary(acc)
        _short = meta["name"].split("·")[-1].strip()
        cards.append(f"""
<div class="acc accf" data-strat="{key}" role="button" tabindex="0"
     title="点击只看「{_short}」的持仓／成交／波段，再点一次取消">
  <div class="an">{meta["name"]}<span class="afchk">只看</span></div>
  <div class="aret {('up' if s['ret'] > 0 else 'dn' if s['ret'] < 0 else '')}">{s["ret"]:+.2f}%
    <span class="th">总收益<span class="tag">资金曲线</span></span></div>
  <div class="arow"><span>总资产</span><b>{fmt(s["total"], 0)}</b></div>
  <div class="arow"><span>现金 / 持仓市值</span><b>{fmt(s["cash"], 0)} / {fmt(s["mv"], 0)}</b></div>
  <div class="arow"><span>持仓 / 已平仓</span><b>{s["n_pos"]} / {s["n_trades"]}</b></div>
  <div class="arow"><span>已实现盈亏</span><b class="{'up' if s['realized']>0 else 'dn' if s['realized']<0 else ''}">{fmt(s["realized"], 0)}</b></div>

  <div class="asplit">波段（买入→卖出）<span>{s["n_trades"]} 笔</span></div>
  <div class="abig {('up' if s['avg_pnl_pct'] > 0 else 'dn' if s['avg_pnl_pct'] < 0 else '')}">
    {s["avg_pnl_pct"]:+.2f}%<span class="th">平均每笔收益（等权）</span></div>
  <div class="arow"><span>中位 / 最好 / 最差</span>
    <b>{s["med_pnl_pct"]:+.2f}% / {s["best_pct"]:+.2f}% / {s["worst_pct"]:+.2f}%</b></div>
  <div class="arow"><span>平均盈利 / 平均亏损</span>
    <b>{('%.2f%%' % s["avg_win_pct"]) if s["n_trades"] and s["win"] > 0 else "—"} /
       {('%.2f%%' % s["avg_loss_pct"]) if s["win"] < 100 else "—"}</b></div>
  <div class="arow"><span>胜率 / 盈亏比</span>
    <b>{s["win"]:.0f}% / {('%.2f' % s["pl_ratio"]) if s["pl_ratio"] is not None else "—"}</b></div>
  <div class="arow"><span>平均持有 / 平均每笔盈亏</span>
    <b>{('%.1f 天' % s["avg_hold"]) if s["avg_hold"] is not None else "—"} /
       {s["avg_pnl_amt"]:+.0f} 元</b></div>
</div>""")
        for code, p in (acc.get("positions") or {}).items():
            _extra_tag = ""
            if key == "s2" and p.get("entry_atr") and (p.get("cost") or 0) > 0:
                _w = min(max(2.0 * float(p["entry_atr"]) / float(p["cost"]), 0.03), 0.15)
                _extra_tag = (f'　<span class="sm" title="策略2 ATR自适应止损线（入场30m ATR×2，夹紧3%~15%）">'
                              f'止损线 -{_w*100:.2f}%</span>')
            poses.append(
                f'<tr data-strat="{key}">'
                f'<td class="nm">{p["name"]}<span class="cd">{code}</span></td>'
                f'<td>{_short}</td>'
                f'<td class="num">{p["qty"]}</td><td class="num">{fmt(p["cost"],2)}</td>'
                f'<td class="num">{fmt(p.get("last"),2)}</td>'
                f'<td class="num {"up" if (p.get("pnl_pct") or 0) > 0 else "dn"}">{p.get("pnl_pct",0):+.2f}%</td>'
                f'<td class="num">{fmt(p.get("mkt_val"),0)}</td>'
                f'<td class="sm">{p.get("entry_ts","")}'
                + ('　<b class="amber">待补仓</b>' if p.get("pending") else "")
                + ('　<b class="blue">一次性建仓</b>' if p.get("oneshot") else "")
                + _extra_tag
                + "</td></tr>")

        # 波段明细：买入→卖出一行，按卖出时间倒序
        for w in reversed(s["swings"][-60:]):
            hold = ""
            if w["buy_ts"]:
                hold = (w["buy_ts"][5:10] + " → " + w["sell_ts"][5:16])
            ret_c = "up" if (w["pnl_pct"] or 0) > 0 else ("dn" if (w["pnl_pct"] or 0) < 0 else "")
            swings.append(
                f'<tr data-strat="{key}"><td>{_short}</td>'
                f'<td class="nm">{w["name"]}<span class="cd">{w["code"]}</span></td>'
                f'<td class="hold">{hold or "—"}</td>'
                f'<td class="num">{fmt(w.get("buy"), 2)}</td>'
                f'<td class="num">{fmt(w.get("sell"), 2)}</td>'
                f'<td class="num {ret_c}"><b>{w["pnl_pct"]:+.2f}%</b></td>'
                f'<td class="num {ret_c}">{w["pnl"]:+.0f}</td>'
                f'<td class="num">{fmt(w.get("fee"), 0)}</td>'
                f'<td class="sm">{w.get("reason","")}</td></tr>')

        SIDE_TXT = {"buy": "买入", "add": "补仓", "sell": "卖出", "note": "备注"}
        SIDE_CLS = {"buy": "up", "add": "up", "sell": "dn", "note": "sm"}
        for t in reversed((acc.get("trades") or [])[-40:]):
            sd_ = t.get("side", "buy")
            pnl = ""
            if sd_ == "sell":
                pnl = (f'<b class="{"up" if t.get("pnl",0) > 0 else "dn"}">'
                       f'{t.get("pnl_pct",0):+.2f}%</b>')
            trades.append(
                f'<tr data-strat="{key}"><td class="sm">{t["ts"]}</td>'
                f'<td>{_short}</td>'
                f'<td class="nm">{t["name"]}<span class="cd">{t["code"]}</span></td>'
                f'<td class="{SIDE_CLS.get(sd_,"")}">{SIDE_TXT.get(sd_, sd_)}</td>'
                f'<td class="num">{t["qty"] or "—"}</td><td class="num">{fmt(t["price"],2)}</td>'
                f'<td class="num">{fmt(t["amount"],0)}</td><td class="num">{pnl}</td>'
                f'<td class="sm">{t.get("reason","")}</td></tr>')

    pos_html = ("<table><thead><tr><th>标的</th><th>账户</th><th class='num'>股数</th>"
                "<th class='num'>成本</th><th class='num'>现价</th><th class='num'>浮动</th>"
                "<th class='num'>市值</th><th>建仓时间</th></tr></thead>"
                f"<tbody>{''.join(poses) or '<tr><td colspan=8 class=\"empty\">暂无持仓</td></tr>'}</tbody></table>")
    tr_html = ("<table><thead><tr><th>时间</th><th>账户</th><th>标的</th><th>方向</th>"
               "<th class='num'>股数</th><th class='num'>价格</th><th class='num'>金额</th>"
               "<th class='num'>盈亏</th><th>触发</th></tr></thead>"
               f"<tbody>{''.join(trades) or '<tr><td colspan=9 class=\"empty\">暂无成交</td></tr>'}</tbody></table>")

    # T+1 提示：统计今天建仓的持仓（这些今天不能卖）。按标的去重（可能多个仓同时持有）
    _today = datetime.now().strftime("%Y-%m-%d")
    _locked: set[str] = set()
    for _k in AC.ACCOUNTS:
        for _p in (AC.load(_k).get("positions") or {}).values():
            if (_p.get("entry_ts") or "")[:10] == _today:
                _locked.add(_p.get("name") or _p.get("code", ""))
    t1_note = (f'当前有 <b>{len(_locked)} 只</b>今天建仓、今天不可卖'
               f'（{"、".join(sorted(_locked))}）。'
               if _locked else '当前没有受 T+1 限制的持仓。')

    # 用真实数据生成「两种口径」的对比说明（不写死数字，避免过期）
    _cmp_note = ""
    _u = AC.summary(AC.load("user"))
    if _u.get("n_trades"):
        _gap = _u["avg_pnl_pct"] - _u["ret"]
        if _u["avg_pnl_pct"] < 0 < _u["ret"] or (_u["avg_pnl_pct"] < -1 and _u["ret"] > -1):
            _cmp_note = (f'当前就是典型反差：<b>总收益 {_u["ret"]:+.2f}%，但平均每笔 '
                         f'{_u["avg_pnl_pct"]:+.2f}%</b>（差 {_gap:+.2f} pt）'
                         f'—— 策略在亏，但因为每笔仓位只占总资金 '
                         f'{_u["exposure"]:.1f}%，本金几乎没被伤到。'
                         f'<b>不要因为总收益好看就以为策略有效。</b>')
        elif _u["avg_pnl_pct"] > 0 > _u["ret"]:
            _cmp_note = (f'当前平均每笔 {_u["avg_pnl_pct"]:+.2f}% 为正、但总收益 '
                         f'{_u["ret"]:+.2f}% 为负 —— 通常是仓位过重导致回撤拖累，'
                         f'或未平仓的浮亏占了大头（当前持仓 {_u["n_pos"]} 只）。')
        else:
            _cmp_note = (f'当前总收益 {_u["ret"]:+.2f}%、平均每笔 {_u["avg_pnl_pct"]:+.2f}%，'
                         f'两个口径方向一致。')
    sw_html = ("<table class=\"sw\"><thead><tr><th>账户</th><th>标的</th>"
               "<th>买入 → 卖出</th><th class='num'>买价</th><th class='num'>卖价</th>"
               "<th class='num'>波段收益</th><th class='num'>盈亏(元)</th>"
               "<th class='num'>费用</th><th>触发</th></tr></thead>"
               f"<tbody>{''.join(swings) or '<tr><td colspan=9 class=\"empty\">暂无已完成波段</td></tr>'}</tbody></table>")

    # 版块顺序（2026-12-09 用户要求）：持仓 → 成交 → 波段明细。
    # 前两块是「现在什么状态、刚发生了什么」，复盘时第一眼就该看到；
    # 波段明细是回合级统计，往前翻的时候再往下看。
    # ⚠️ 三块都由 id 定位（#boxPos / #boxTrades / #boxSwings），下面的
    #    acApply() 只按 id 取元素，所以调顺序不会影响卡片筛选逻辑。
    return f"""
<div class="fbar" id="fbar">
  <span class="fmsg">点上方任意卡片 → 只看该策略的持仓／成交／波段</span>
  <button class="fclear" id="fclear" type="button" hidden>显示全部</button>
</div>
<div class="accs">{"".join(cards)}</div>
<div class="box" id="boxPos"><div class="bt">当前持仓
  <span class="fcnt" data-fcnt></span></div>{pos_html}</div>
<div class="box" id="boxTrades"><div class="bt">成交与复盘记录（最近 40 笔/账户）
  <span class="fcnt" data-fcnt></span></div>{tr_html}
<div class="ctip">每笔买卖同时写入流水文件，便于复盘：<code>data/run/account_user.log</code>
（人看）与 <code>account_user.csv</code>（Excel 可直接统计），其余三本账同名。</div></div>
<div class="box" id="boxSwings"><div class="bt">波段明细（买入→卖出，最近 60 笔/账户）
  <span class="cnt">每一行是一个完整回合，可用于复盘</span>
  <span class="fcnt" data-fcnt></span></div>{sw_html}
  <div class="ctip"><b>交易规则：A 股 T+1</b> —— 当天买入的股票当天不能卖出
    （<code>core/account.py::t1_locked</code>）。若当天出现卖出信号会被<b>拦住</b>，
    并把信号状态回退，下一轮自动重试；{t1_note}</div>
  <div class="ctip"><b>两种收益口径别混看</b>：
    <b>总收益</b>（卡片顶部大字）是资金曲线的首尾变化，会被仓位占比稀释 ——
    单笔仓位 {AC.AMOUNT/10000:.0f} 万，而本金是「{AC.AMOUNT/10000:.0f} 万 × 标的数」，
    所以一笔 −5% 对总资产的冲击通常不到 0.05%。
    <b>平均每笔收益</b>（卡片中部）才是策略本身的质量，不被仓位大小稀释。<br>
    {_cmp_note}
    数据源：<code>data/run/swings_&lt;仓&gt;.csv</code>（每回合一行，含持有天数，可直接用 Excel 统计）；
    逐笔委托流水在 <code>account_&lt;仓&gt;.csv</code>。</div>
</div>"""


def _next_round_at(interval: int, settle: int = 195) -> str | None:
    """下一轮信号的时刻（按**当前**时刻算，不读 meta 里的旧值）

    🔴 为什么渲染时要重算（2026-12-09 修）：`meta.next_at` 是**上一轮**算的。
       11:33 那轮算出「下一轮 12:03:15」，可 11:36 就午休了、12:03 根本不会跑；
       页面如果照抄 meta，午休期间就会一直挂着这个假倒计时。
       所以渲染时以当下为准：不在交易时段 → None（页面显示休市）；
       目标落在休市区间 → 按 interval 顺延到下一个时段内。
    """
    now = datetime.now()
    if not CAL.in_session(now):
        return None
    slots = max(1, interval // 60)
    base = now.replace(second=0, microsecond=0) + timedelta(
        minutes=((now.minute // slots) * slots + slots) - now.minute)
    tgt = base + timedelta(seconds=settle)
    if tgt <= now:
        tgt += timedelta(seconds=interval)
    for _ in range(64):
        if tgt.date() != now.date():         # 跨日 = 今天已无下一轮（别顺到明早 09:33）
            return None
        if CAL.in_session(tgt):
            return tgt.strftime("%H:%M:%S")
        tgt += timedelta(seconds=interval)
    # 🔴 顺延一整天都没落进交易时段 = 今天已没有下一轮（收盘前后那几轮）
    #    必须返回 None，否则会返回「64 步之后」那个随机时刻（实测 14:50 → 次日 09:33:15）
    return None


def render() -> str:
    pools = J(DATA / "pools.json")
    bt = J(DATA / "backtest.json")
    meta = pools.get("meta", {})
    updated = meta.get("updated", "—")
    # 🔴 「页面」必须是 **HTML 构建时刻**，不是轮次时刻（2026-12-09 修）：
    #   原来这里直接用 meta.updated，午休没有新轮次时页面明明 11:44 重建，
    #   却写「页面 11:33」—— 正是用户抱怨的「页面时间和信号时间混在一起」。
    #   轮次时刻改挂 title，信号时刻另有一整条（#sigClock）。
    _page_at = datetime.now().strftime("%Y-%m-%d %H:%M")
    n = meta.get("n", 0)
    _bar = meta.get("bar_dt") or ""
    bar_dt_txt = (f'{_bar[5:16]} 30min 收盘' if _bar else "—")
    # 用**当前**时段判断，不用 meta.in_session（那是上一轮的值，午休期间会过时）
    live = CAL.in_session()
    # 信号**自身**的时刻条（2026-12-09 用户要求：要能看出信号是不是最新一轮算的）
    sig_at = str(meta.get("sig_at") or "")
    sig_hms = sig_at[11:] if len(sig_at) >= 19 else "—"
    # 下一轮按当前时刻重算（不读 meta.next_at，见 _next_round_at 的注释）
    next_at = _next_round_at(meta.get("interval") or 1800)
    sig_lag = None
    try:
        if sig_at:
            sig_lag = (datetime.now() - datetime.strptime(sig_at, "%Y-%m-%d %H:%M:%S")
                       ).total_seconds() / 60
    except ValueError:                      # noqa: BLE001
        sig_lag = None                      # sig_at 格式异常 → 不显示"多久前"，别让页面崩
    _stale_min = (meta.get("interval") or 1800) / 60 + 8
    sig_stale = bool(live and sig_lag is not None and sig_lag > _stale_min)
    sig_ago_html = ""
    if sig_lag is not None:
        _lag = ("刚刚" if sig_lag < 1 else f"{sig_lag:.0f} 分钟前")
        sig_ago_html = f'<span class="muted">（{_lag}）</span>'
    if sig_stale:
        sig_next_html = (f'<span class="dn" id="sigStale">⚠ 已 {sig_lag:.0f} 分钟未更新'
                         f'（应每 {(meta.get("interval") or 1800)//60} 分钟一轮）</span>')
    elif live and next_at:
        sig_next_html = f'下一轮 <b id="nextTime">{next_at}</b>'
    elif live:
        # 盘中但今天已无下一轮（14:48 之后到 15:02 之间）—— 别留空白、也别编时刻
        sig_next_html = ('<span class="muted" id="nextTime">'
                         '今日盘中信号已结束（15:10 收盘定稿）</span>')
    else:
        # 区分「午间休市」与「已收盘」：午休还会恢复，说成"收盘后不再更新"是错的
        _code, _lab = CAL.session_state()
        _txt = ("午间休市，下午开盘后恢复" if _code == "lunch"
                else ("盘前待开" if _code == "pre" else "收盘后不再更新"))
        sig_next_html = f'<span class="muted" id="sigStale">{_txt}</span>'
    sess_code, sess_label = CAL.session_state()
    next_open = CAL.next_session_text()
    sess_text = sess_label + ("" if sess_code == "open" else f" · 下次 {next_open}")

    # ===== 信号数据是否已更新（2026-12-10 用户要求）=====
    # 🔴 用户原话：「页面上需要明确显示信号数据的更新时间（不是页面刷新时间，
    #    是信号的更新时间，要能明确体现出来当轮信号是否已更新）」。
    #    所以页头拆成两行：第一行是**页面**（渲染时刻），第二行是**信号数据**。
    #    判据 = `meta.expect_bar`（此刻应该已有哪根 30min bar）与 `meta.bar_dt`
    #    （信号实际基于哪根）比大小；`service` 在数据迟到时会每 60s 重试，
    #    重试次数也一并显示（`meta.retry`），否则用户只看到"没更新"却不知道在补。
    _exp = str(meta.get("expect_bar") or "")
    _bd = str(meta.get("bar_dt") or "")
    _retry = int(meta.get("retry") or 0)
    _bar_ok = (not _exp) or (bool(_bd) and _bd[:16] >= _exp)
    # ⚠️ 这里**只**用落盘 meta 的口径，不现算 `expect_bar`（2026-12-11）：
    #    本文件拿不到 service 的 `_expected_bar()`/`FINAL_AFTER`（会循环导入），
    #    自己复刻一份就成了「两套实现」——下次改 service 必忘这边。
    #    「收盘定稿中」这个状态**只在前端 `paintBar()` 里判**：
    #    `/status` 顶层带 `final_day`/`today`/`final_after`，且 `tick()` 每轮都会
    #    重写 `#barState`，所以首屏这一版活不过一秒，不需要在这里重复逻辑。
    if _exp and not _bar_ok:
        _et = _exp[11:16] if len(_exp) >= 16 else "—"
        _rt = f"（第 {_retry} 次重试中）" if _retry else ""
        bar_ok_html = (f'<span class="bwait" id="barState">'
                       f'⏳ 应到 {_et} 那根还没到{_rt}</span>')
    elif _exp:
        bar_ok_html = '<span class="bok" id="barState">✓ 已更新到本轮</span>'
    else:
        _hint = ("盘前，暂无应有 bar" if sess_code == "pre"
                 else "等服务下一轮给出应有 bar")
        bar_ok_html = f'<span class="muted" id="barState">{_hint}</span>'

    tabs = [("实时追踪", tab_pools(pools)), ("策略明细", tab_rules(pools)),
            ("回测收益", tab_backtest(bt)), ("底池", tab_pool()),
            ("模拟仓", tab_accounts())]

    btns = "".join(
        f'<button class="tab{" on" if i == 0 else ""}" data-i="{i}">{t[0]}</button>'
        for i, t in enumerate(tabs))
    panels = "".join(
        f'<div class="pane{" on" if i == 0 else ""}" data-i="{i}">{t[1]}</div>'
        for i, t in enumerate(tabs))

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>波段追踪 · point-track</title>
<style>
  :root {{ --bg:#f6f8fb; --panel:#fff; --line:#e3e8ef; --text:#1f2937; --sec:#5b6b7f;
           --muted:#97a3b4; --blue:#185FA5; --red:#d64541; --green:#12864a; --amber:#b87514; }}
  * {{ margin:0; padding:0; box-sizing:border-box; }}
  body {{ background:var(--bg); color:var(--text); font-size:13px;
         font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif; padding:14px 16px 40px; }}
  header {{ background:var(--panel); border:1px solid var(--line); border-radius:10px;
           padding:13px 17px; margin-bottom:12px; }}
  header h1 {{ font-size:18px; font-weight:700; }}
  header h1 .thin {{ font-weight:400; color:var(--muted); }}
  header .sub {{ font-size:12px; color:var(--sec); margin-top:5px; line-height:1.7; }}
  .dot {{ display:inline-block; width:7px; height:7px; border-radius:50%; margin-right:5px; }}
  .refresh {{ position:absolute; right:17px; top:15px; font-family:inherit; font-size:12px;
              padding:5px 12px; border-radius:6px; border:1px solid var(--line);
              background:#fff; color:var(--sec); cursor:pointer; }}
  .refresh:hover {{ background:#f4f7fc; border-color:#c9d4e3; }}
  .refresh:disabled {{ opacity:.6; cursor:default; }}
  header {{ position:relative; }}
  .dot.on {{ background:var(--green); }} .dot.off {{ background:var(--muted); }}
  .live {{ color:var(--sec); }}
  .live.on::before {{ content:"●"; font-size:7px; vertical-align:2px;
                      margin-right:4px; color:var(--green); }}
  .live.off {{ color:var(--amber); }}
  .live.off::before {{ content:"●"; font-size:7px; vertical-align:2px;
                       margin-right:4px; color:var(--amber); }}
  .sess {{ font-weight:600; color:var(--sec); }}
  .sess.open {{ color:var(--red); }}
  #dataTime.stale {{ color:var(--amber); font-weight:700; }}
  /* 第二行「信号数据」：与第一行「页面」分开，避免两个时刻被读成同一个（2026-12-10）*/
  header .sigrow {{ margin-top:2px; display:flex; align-items:baseline;
                    gap:7px; flex-wrap:wrap; }}
  .siglab {{ font-size:10px; color:var(--muted); background:#eef3fa;
             border:1px solid #dde6f1; border-radius:5px; padding:0 5px;
             white-space:nowrap; }}
  .bok {{ font-size:11px; color:var(--green); font-weight:600; white-space:nowrap; }}
  .bwait {{ font-size:11px; color:var(--amber); font-weight:600; white-space:nowrap;
            background:#fff4e5; border:1px solid #f0cfa0; border-radius:5px;
            padding:0 5px; }}
  .warnbar {{ display:none; margin-top:8px; padding:7px 11px; border-radius:7px;
              background:#fff4e5; border:1px solid #f0cfa0; color:#8a5209;
              font-size:12px; line-height:1.7; }}
  .warnbar.on {{ display:block; }}
  .warnbar b {{ color:#a13b0b; }}

  .tabs {{ display:flex; gap:0; margin-bottom:12px; background:var(--panel);
           border:1px solid var(--line); border-radius:9px; overflow:hidden; width:fit-content; }}
  .tab {{ font-family:inherit; font-size:13px; padding:8px 18px; border:none; background:#fff;
          color:var(--sec); cursor:pointer; border-right:1px solid var(--line); }}
  .tab:last-child {{ border-right:none; }}
  .tab:hover {{ background:#f4f7fc; }}
  .tab.on {{ background:var(--blue); color:#fff; font-weight:600; }}
  .pane {{ display:none; }} .pane.on {{ display:block; }}
  /* 首页三列：策略1 / 策略2 / 双池重叠。按列分组，窄屏降列时买入池与卖出池不会错位 */
  .cols3 {{ display:grid; grid-template-columns:repeat(3,minmax(0,1fr));
            gap:12px; align-items:start; margin-bottom:0; }}
  .cols3 .col {{ min-width:0; }}
  .cols3 .col .box:last-of-type {{ margin-bottom:0; }}
  @media (max-width:1500px) {{ .cols3 {{ grid-template-columns:repeat(2,minmax(0,1fr)); }} }}
  @media (max-width:1000px) {{ .cols3 {{ grid-template-columns:1fr; }} }}
  /* ---- 实时追踪：四策略双视图（矩阵总览 + 2×2 分策略明细） ---- */
  .pttoolbar {{ display:flex; align-items:center; gap:12px; flex-wrap:wrap;
                margin:0 0 10px; padding:9px 12px; background:var(--panel);
                border:1px solid var(--line); border-radius:9px; }}
  .ptvgrp {{ display:flex; border:1px solid #d5deeb; border-radius:7px; overflow:hidden; }}
  .ptvbtn {{ font-family:inherit; font-size:12px; padding:6px 14px; border:none;
             background:#fff; color:var(--sec); cursor:pointer; font-weight:600;
             border-right:1px solid #d5deeb; }}
  .ptvbtn:last-child {{ border-right:none; }}
  .ptvbtn:hover {{ background:#f4f7fc; }}
  .ptvbtn.on {{ background:var(--blue); color:#fff; }}
  .ptfgrp {{ display:flex; align-items:center; gap:6px; flex-wrap:wrap; }}
  .ptflab {{ font-size:12px; color:var(--sec); margin-right:2px; }}
  .ptfbtn {{ font-family:inherit; font-size:11.5px; padding:4px 11px; border-radius:14px;
             border:1px solid #dce4ef; background:#f8fafd; color:var(--sec); cursor:pointer; }}
  .ptfbtn:hover {{ border-color:#b7c7dd; background:#f0f5fc; }}
  .ptfbtn.on {{ background:#e8f1fd; border-color:#7eaae0; color:#165a9e; font-weight:600; }}
  .pttip {{ font-size:11px; color:var(--muted); margin-left:auto; }}
  @media (max-width:1500px) {{ .pttip {{ display:none; }} }}

  .mxbox {{ overflow-x:hidden !important; padding:0 !important; }}
  table.mxt {{ width:100%; table-layout:fixed; border-collapse:separate;
               border-spacing:0; font-size:12px; }}
  table.mxt th {{ padding:8px 8px; font-weight:700; font-size:12px; vertical-align:middle;
                  border-bottom:1px solid var(--line); white-space:normal; line-height:1.35; }}
  table.mxt th.mxth {{ text-align:left; border-left:1px solid #e8edf5; }}
  table.mxt th.mxth.f4th {{ background:#f6f3ff; color:#5b21b6; }}
  table.mxt th.mxth.f4th .mxsub {{ color:#8b7ec8; }}
  .mxsub {{ font-size:10.5px; font-weight:400; color:var(--muted); margin-top:2px;
            white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
  table.mxt td {{ padding:6px 8px; border-bottom:1px solid #eef2f7; vertical-align:middle; overflow:hidden; }}
  table.mxt tbody tr:hover td {{ background-color:#f8fbff; }}
  table.mxt td.mxtd {{ border-left:1px solid #edf1f7; }}
  table.mxt td.mxtd.mxact {{ background:#fffaeb; }}
  table.mxt tbody tr:hover td.mxact {{ background:#fff3d6; }}
  .mxplan {{ display:inline-block; flex:none; font-size:10px; font-weight:700; border-radius:4px;
             padding:0 4px; line-height:17px; }}
  .mxplan.pb {{ background:#fde8e8; color:#c53030; border:1px solid #f5b8b8; }}
  .mxplan.ps {{ background:#e5f6ec; color:#15803d; border:1px solid #a7e0bb; }}
  .mxl1 {{ display:flex; align-items:center; gap:4px; white-space:nowrap; overflow:hidden; }}
  .mxl2 {{ font-size:10.5px; color:#8a97a8; margin-top:3px; white-space:nowrap; }}
  .mxst-today {{ color:#b45309; font-weight:700; }}
  .mxtd.mxnone {{ text-align:left; color:#c3ccd9; }}
  .mxtd.mxnone .mxl2 {{ color:#d0d7e2; font-size:10px; margin-top:1px; }}
  .mxnone .mxl1 {{ height:18px; line-height:18px; }}
  .mxot {{ font-size:10.5px; opacity:.85; font-weight:400; }}
  .mxhold {{ font-size:10.5px; font-weight:600; color:#64748b; background:#f1f5f9;
             border:1px solid #e2e8f0; border-radius:4px; padding:1px 5px; }}
  .mbs {{ display:inline-block; flex:none; font-size:10.5px; font-weight:700;
          border-radius:4px; padding:0 5px; line-height:18px; text-align:center; min-width:24px; }}
  .b-buy {{ background:#fde8e8; color:#c53030; border:1px solid #f5b8b8; }}
  .b-sell {{ background:#e5f6ec; color:#15803d; border:1px solid #a7e0bb; }}
  .mop {{ font-size:11.5px; font-weight:600; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
  .mop.new {{ color:var(--red); }} .mop.dng {{ color:var(--green); }}
  .mop.okg {{ color:#15803d; }} .mop.amber {{ color:var(--amber); }} .mop.mut {{ color:var(--muted); font-weight:400; }}
  .mxnm {{ background:#fcfdff; }}
  .symlink {{ color:inherit; text-decoration:none; display:block; cursor:pointer; }}
  .symlink:hover {{ color:var(--blue); }}
  .symlink:hover .cd, .symlink:hover .mxnm2 {{ color:var(--blue); }}
  .mxnm1 {{ font-weight:700; font-size:12.5px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
  .mxnm2 {{ font-size:10px; color:var(--muted); margin-top:2px; font-variant-numeric:tabular-nums; }}
  .mxpx, .mxchg {{ font-weight:600; font-size:12px; white-space:nowrap; }}
  .nbdg {{ display:inline-block; font-size:9.5px; font-weight:700; color:#b45309; background:#fef3c7;
           border:1px solid #fcd34d; border-radius:3px; padding:0 3px; margin-left:4px; vertical-align:1px; }}
  .mxempty {{ padding:26px 0; text-align:center; color:var(--muted); font-size:12px; }}

  .grid2x2 {{ display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:12px; align-items:start; }}
  .gcell {{ background:#f9fbfd; border:1px solid var(--line); border-radius:10px; padding:10px; min-width:0; }}
  .gcell .box {{ margin-bottom:8px; padding:9px 11px; overflow-x:hidden !important; }}
  .gcell table {{ table-layout:fixed; font-size:11.5px; }}
  .gcell th {{ padding:5px 4px; font-size:11px; white-space:normal; line-height:1.25; }}
  .gcell th small {{ display:block; font-weight:400; font-size:9.5px; color:var(--muted); }}
  .gcell td {{ padding:5px 4px; font-size:11px; overflow:hidden; }}
  .gcell td.sigt {{ font-size:10.5px; max-width:none; }}
  .gcell td.op {{ font-size:10.5px; white-space:normal; word-break:break-all; }}
  .gcell td.nm {{ font-size:11px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
  .gcell .cd {{ font-size:9.5px; }}
  .colhead {{ display:flex; align-items:baseline; gap:8px; padding:2px 2px 8px; flex-wrap:wrap; }}
  .colhead b {{ font-size:13.5px; }}
  .colhead span {{ font-size:11px; color:var(--sec); }}
  .colhead em {{ margin-left:auto; font-style:normal; font-size:11px; font-weight:600; color:#165a9e; }}
  .colhead.f4th b {{ color:#5b21b6; }}
  @media (max-width:1180px) {{ .grid2x2 {{ grid-template-columns:1fr; }} }}
  .ctip {{ font-size:10.5px; color:var(--muted); line-height:1.7; padding:7px 3px 0; }}
  .ctip b {{ color:var(--sec); font-weight:600; }}
  .box {{ background:var(--panel); border:1px solid var(--line); border-radius:9px;
          padding:11px 13px; margin-bottom:12px; overflow-x:auto; }}
  .bt {{ font-size:13px; font-weight:700; margin-bottom:9px; display:flex;
         align-items:baseline; gap:8px; }}
  .cnt {{ font-size:11px; font-weight:400; color:var(--muted); }}
  .empty {{ font-size:12px; color:var(--muted); padding:14px 0; text-align:center; }}

  table {{ width:100%; border-collapse:collapse; font-size:12px; font-variant-numeric:tabular-nums; }}
  th {{ text-align:left; font-weight:600; color:var(--sec); padding:6px 7px;
        border-bottom:1px solid var(--line); background:#fbfcfe; white-space:nowrap; }}
  th.num, td.num {{ text-align:right; }}
  td {{ padding:5px 7px; border-bottom:1px solid #f2f5f9; }}
  .nm {{ font-weight:600; }}
  /* ---- 底池页（2026-12-03 新增 tab）---- */
  .kpis {{ display:grid; grid-template-columns:repeat(4,1fr); gap:9px; margin:4px 0 8px; }}
  .kpi {{ background:#fbfcfe; border:1px solid var(--line); border-radius:8px; padding:8px 11px; }}
  .kl {{ font-size:10.5px; color:var(--muted); }}
  .kv {{ font-size:17px; font-weight:700; margin-top:2px; font-variant-numeric:tabular-nums; }}
  .kv.up {{ color:var(--red); }} .kv.dn {{ color:var(--green); }}
  .kn {{ font-size:10px; color:var(--muted); margin-top:1px; }}
  .sect {{ font-size:11.5px; font-weight:700; color:var(--sec); margin:12px 0 6px; }}
  .rhint {{ font-weight:400; font-size:10.5px; color:var(--muted); margin-left:6px; }}
  /* 底池页表格**不滚动**，整块铺开（2026-12-03 用户要求）—— 28 行一屏看完 */
  .scr {{ max-height:none; overflow:visible; }}
  .tbl {{ width:100%; border-collapse:collapse; font-size:12px; }}
  .tbl th {{ text-align:left; font-weight:600; color:var(--sec); padding:6px 7px;
            border-bottom:1px solid var(--line); background:#fbfcfe; white-space:nowrap; }}
  .tbl th.num, .tbl td.num {{ text-align:right; }}
  .tbl td {{ padding:5px 7px; border-bottom:1px solid #f2f5f9; }}
  .tbl td.nm {{ font-weight:600; white-space:nowrap; }}
  .tbl tr.tot td {{ border-top:2px solid var(--line); font-weight:700; background:#fcfdff; }}
  .tbl tr.hl {{ background:#fcfdff; }}
  @media (max-width:1000px) {{ .kpis {{ grid-template-columns:1fr; }} }}
  /* ---- 底池页：策略切换卡（点卡片切账本）---- */
  .pstrats {{ display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:9px; margin:6px 0 8px; }}
  .psc {{ background:#fbfcfe; border:1px solid var(--line); border-radius:8px;
    padding:8px 11px; cursor:pointer; transition:border-color .15s, box-shadow .15s; }}
  .psc:hover {{ border-color:var(--blue); box-shadow:0 2px 10px rgba(24,95,165,.10); }}
  .psc:focus-visible {{ outline:2px solid var(--blue); outline-offset:2px; }}
  .psc.on {{ border-color:var(--blue); box-shadow:0 0 0 2px rgba(24,95,165,.16);
    background:#f7faff; }}
  .psn {{ font-size:11px; font-weight:600; margin-bottom:3px; }}
  .pschk {{ float:right; font-size:9.5px; font-weight:600; color:#fff; background:var(--blue);
    border-radius:8px; padding:0 6px; opacity:0; transition:opacity .15s; }}
  .psc.on .pschk {{ opacity:1; }}
  .psrow {{ display:flex; justify-content:space-between; font-size:10.5px; color:var(--sec);
    line-height:1.7; }}
  .psrow b {{ font-variant-numeric:tabular-nums; }}
  .psrow .sm {{ font-size:9.5px; color:var(--muted); margin-left:4px; }}
  .pbody.hide {{ display:none; }}
  @media (max-width:1200px) {{ .pstrats {{ grid-template-columns:repeat(2,minmax(0,1fr)); }} }}
  @media (max-width:800px) {{ .pstrats {{ grid-template-columns:1fr; }} }}
  .cd {{ font-size:10px; color:var(--muted); margin-left:5px; }}
  /* ETF 徽标：只标"这是 ETF"，不改变表格结构 */
  .kdb {{ font-style:normal; font-size:9px; font-weight:700; letter-spacing:.3px;
         padding:1px 4px; border-radius:3px; margin-left:5px; vertical-align:1px; }}
  .kdb.etf {{ background:#eaf4fb; color:#1f5f8b; border:1px solid #c7e0f0; }}
  /* 回测页：底池标记「池」 */
  .kdb.pool {{ background:#eef7ee; color:#256b3f; border:1px solid #cbe4d4; }}
  /* 回测页：策略推荐徽标（2026-12-20） */
  .kdb.rec {{ letter-spacing:0; }}
  .kdb.rec.s1 {{ background:#eef4ff; color:#1d4ed8; border:1px solid #c7d9f7; }}
  .kdb.rec.s2 {{ background:#e9f9ef; color:#15803d; border:1px solid #b7e4c7; }}
  /* 回测页：逐标的排序工具条（2026-12-19） */
  .btsort {{ display:flex; align-items:center; gap:8px; flex-wrap:wrap; margin:0 0 9px; }}
  .btsort .sl {{ font-size:11px; color:var(--muted); }}
  .btsort select {{ font:inherit; font-size:11.5px; padding:3px 7px; border-radius:6px;
                    border:1px solid var(--line); background:#fff; color:var(--text); }}
  .btsort button {{ font:inherit; font-size:11.5px; padding:3px 10px; border-radius:6px;
                    border:1px solid var(--line); background:#fff; color:var(--sec); cursor:pointer; }}
  .btsort button:hover {{ background:#f4f7fc; border-color:#c9d4e3; }}
  .btsort .bchk {{ font-size:11.5px; color:var(--sec); display:flex; align-items:center;
                   gap:4px; cursor:pointer; user-select:none; }}
  .btsort .sm {{ margin-left:2px; }}
  /* 回测页：区间切换（2026-12-20） */
  .bt-toolbar {{ display:flex; align-items:center; gap:12px; flex-wrap:wrap; margin:8px 0 10px; font-size:12px; }}
  .bt-toolbar select {{ font:inherit; padding:3px 6px; border:1px solid #d4dce8; border-radius:6px; background:#fff; }}
  .bt-toolbar button {{ font:inherit; padding:3px 10px; border:1px solid #d4dce8; border-radius:6px; background:#f8fafc; cursor:pointer; }}
  .bt-toolbar label.chk {{ display:inline-flex; align-items:center; gap:4px; cursor:pointer; }}
  .bt-sum-tbl {{ margin-bottom:14px; }}
  .btrtabs {{ display:flex; align-items:center; gap:8px; flex-wrap:wrap; margin:0 0 10px; }}
  .btrtabs .sl {{ font-size:11px; color:var(--muted); }}
  .btrtab {{ font:inherit; font-size:12px; padding:5px 12px; border-radius:7px;
             border:1px solid var(--line); background:#fff; color:var(--sec);
             cursor:pointer; display:inline-flex; align-items:baseline; gap:6px; }}
  .btrtab:hover {{ background:#f4f7fc; border-color:#c9d4e3; }}
  .btrtab.on {{ background:var(--blue); color:#fff; border-color:var(--blue); font-weight:600; }}
  .btrtab .sm {{ font-size:10px; color:var(--muted); }}
  .btrtab.on .sm {{ color:#dbe8f7; }}
  .btpanel {{ display:none; }}
  .btpanel.on {{ display:block; }}
  /* 汇总对比：全量 / 只看底池 范围切换（2026-12-26） */
  .btsumtabs {{ display:flex; align-items:center; gap:8px; flex-wrap:wrap; margin:0 0 8px; }}
  .btsumtabs .sl {{ font-size:11px; color:var(--muted); }}
  .btsumtab {{ font:inherit; font-size:11.5px; padding:3px 11px; border-radius:6px;
               border:1px solid var(--line); background:#fff; color:var(--sec); cursor:pointer; }}
  .btsumtab:hover {{ background:#f4f7fc; border-color:#c9d4e3; }}
  .btsumtab.on {{ background:var(--blue); color:#fff; border-color:var(--blue); font-weight:600; }}
  .btsum {{ display:none; }}
  .btsum.on {{ display:block; }}
  th[data-skey] {{ cursor:pointer; }}
  th[data-skey]:hover {{ color:var(--blue); }}
  .sm {{ font-size:10.5px; color:var(--muted); }}
  .th {{ font-size:9.5px; font-weight:400; color:var(--muted); }}
  .up {{ color:var(--red); }} .dn {{ color:var(--green); }}
  .tag {{ font-size:10px; color:var(--muted); }}

  /* 双池重叠列：淡暖底 + 左侧色条，与两套单策略池区分开（但仍是一张普通池子表） */
  .ovbox {{ background:linear-gradient(180deg,#fffaf7,#fff 60%); border-color:#f0d3c9;
           border-left:3px solid #d97757; }}
  .ovbox .bt {{ color:#b3341f; }}
  .ovbox.sellbox {{ background:linear-gradient(180deg,#f8fcf9,#fff 60%); border-color:#cfe4d6;
                    border-left:3px solid #5c9e73; }}
  .ovbox.sellbox .bt {{ color:#12864a; }}
  .sellbox .bt {{ color:var(--green); }}

  .rule {{ font-size:12px; color:var(--text); line-height:1.85; }}
  .rule p {{ margin:6px 0 3px; }} .rule b {{ color:var(--blue); }}
  .rule ol {{ margin:0 0 8px 18px; }} .rule li {{ margin:2px 0; }}
  .rule .muted {{ color:var(--muted); font-size:11.5px; margin-top:6px; }}
  .rule .sub {{ margin:2px 0 2px 14px; font-size:11.5px; color:var(--sec); }}
  .rule .hl {{ color:#b3341f; font-weight:600; }}
  table.cmpt {{ width:100%; border-collapse:collapse; font-size:11.5px; margin:4px 0 8px; }}
  table.cmpt th {{ text-align:left; padding:4px 7px; background:#f4f7fc;
                   border-bottom:1px solid var(--line); font-weight:600; color:var(--sec); }}
  table.cmpt td {{ padding:4px 7px; border-bottom:1px solid #f2f5f9; }}
  table.cmpt td:first-child {{ color:var(--muted); width:22%; }}
  table.cmpt b {{ color:var(--blue); }}
  tr.hl2 td {{ background:#f0f8f2; }}
  .verdict .muted {{ color:var(--muted); font-size:11.5px; line-height:1.8; }}

  /* 收益对比条（独立块，不塞进表格单元格） */
  .bchart {{ margin:2px 0 14px; }}
  .brow {{ display:flex; align-items:center; gap:10px; padding:4px 0; }}
  .bl {{ width:130px; flex:none; font-size:12px; color:var(--sec); white-space:nowrap; }}
  .bwrap {{ flex:1; height:12px; background:#f2f5f9; border-radius:6px;
            position:relative; overflow:hidden; }}
  .bwrap i {{ position:absolute; left:0; top:0; height:100%; border-radius:6px; }}
  .bwrap i.pos {{ background:var(--red); opacity:.7; }}
  .bwrap i.neg {{ background:var(--green); opacity:.7; }}
  .bwrap i.b3 {{ opacity:.45; }}
  .bwrap i.b4 {{ background:var(--amber); opacity:.75; }}
  .bwrap i.b5 {{ background:var(--blue); opacity:.75; }}
  .bwrap i.b6 {{ background:#7c3aed; opacity:.72; }}
  .bwrap i.b7 {{ background:#0f766e; opacity:.72; }}
  .bv {{ width:76px; flex:none; text-align:right; font-size:12px; font-weight:700;
         font-variant-numeric:tabular-nums; }}
  .bv.pos {{ color:var(--red); }} .bv.neg {{ color:var(--green); }}

  /* 汇总表：固定列宽，避免浏览器把策略名列挤成 40px */
  table.stat {{ table-layout:fixed; }}
  table.stat th {{ vertical-align:bottom; line-height:1.4; white-space:normal; }}
  table.stat td.nm {{ white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
  table.stat .th {{ display:block; font-size:9.5px; font-weight:400; color:var(--muted); }}
  tr.mine td {{ background:#f7fbff; }}
  tr.s3 td {{ background:#f4f8ff; }}
  tr.ov td {{ background:#fffaf3; }}
  tr.ov td.nm {{ color:#a8631a; }}
  tr.o13 td {{ background:#f7f5ff; }}
  tr.o13 td.nm {{ color:#5b3cc4; }}
  tr.o123 td {{ background:#f0fbf9; }}
  tr.o123 td.nm {{ color:#0f766e; }}
  tr.bh td {{ color:var(--sec); }}
  .verdict {{ margin-top:10px; font-size:12px; color:var(--sec); }}
  .verdict b {{ color:var(--text); }}
  .ok {{ color:var(--green) !important; }} .bad {{ color:var(--red) !important; }}
  .note {{ font-size:12px; color:var(--sec); line-height:1.85; }}
  .note b {{ color:var(--text); }}

  .accs {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(250px,1fr));
           gap:12px; margin-bottom:12px; }}
  .acc {{ background:var(--panel); border:1px solid var(--line); border-radius:9px; padding:12px 14px; }}
  /* 汇总卡片可点击筛选：hover 抬一下 + 选中态加粗边框，明确"这卡是开关" */
  .accf {{ cursor:pointer; transition:border-color .15s, box-shadow .15s, transform .12s;
           position:relative; user-select:none; }}
  .accf:hover {{ border-color:var(--blue); box-shadow:0 2px 10px rgba(24,95,165,.10);
                 transform:translateY(-1px); }}
  .accf:focus-visible {{ outline:2px solid var(--blue); outline-offset:2px; }}
  .accf.on {{ border-color:var(--blue); box-shadow:0 0 0 2px rgba(24,95,165,.16); }}
  .afchk {{ float:right; font-size:10px; font-weight:600; color:var(--blue);
            border:1px solid var(--blue); border-radius:10px; padding:0 6px;
            opacity:0; transition:opacity .15s; }}
  .accf:hover .afchk {{ opacity:.55; }}
  .accf.on .afchk {{ opacity:1; color:#fff; background:var(--blue); }}
  .fbar {{ display:flex; align-items:center; gap:10px; font-size:11.5px;
           color:var(--muted); margin:0 0 8px; min-height:22px; }}
  .fbar.on {{ color:var(--blue); }}
  .fbar .fmsg b {{ color:var(--text); }}
  .fclear {{ font:inherit; font-size:11px; cursor:pointer; color:var(--blue);
             background:transparent; border:1px solid var(--blue); border-radius:12px;
             padding:2px 10px; }}
  .fclear:hover {{ background:var(--blue); color:#fff; }}
  .fcnt {{ font-size:10.5px; color:var(--muted); margin-left:6px; }}
  .fcnt.on {{ color:var(--blue); font-weight:600; }}
  .an {{ font-size:12px; font-weight:600; color:var(--sec); }}
  .aret {{ font-size:24px; font-weight:700; margin:4px 0 8px; font-variant-numeric:tabular-nums; }}
  .arow {{ display:flex; justify-content:space-between; font-size:11.5px;
           color:var(--muted); padding:2px 0; }}
  .arow b {{ color:var(--text); font-weight:600; font-variant-numeric:tabular-nums; }}
  .arow b.up {{ color:var(--red); }} .arow b.dn {{ color:var(--green); }}
  /* 波段区块：与「总收益」区分开 —— 一个是资金曲线，一个是每笔质量 */
  .asplit {{ margin:10px 0 6px; padding-top:8px; border-top:1px dashed var(--line);
             font-size:11px; font-weight:600; color:var(--sec); display:flex;
             justify-content:space-between; align-items:baseline; }}
  .asplit span {{ font-weight:400; color:var(--muted); }}
  .abig {{ font-size:17px; font-weight:700; font-variant-numeric:tabular-nums; }}
  .abig.up {{ color:var(--red); }} .abig.dn {{ color:var(--green); }}
  .abig .th {{ font-size:10px; font-weight:400; color:var(--muted); display:block; margin-top:1px; }}
  /* 波段明细表：买入→卖出一行，便于复盘 */
  table.sw tbody tr:hover td {{ background:#f7fbff; }}
  table.sw td.hold {{ color:var(--muted); font-size:11px; }}
  /* 观察池：有买入信号但时机未到 */
  .watchbox {{ margin-top:10px; }}
  .watchbox .bt .cnt {{ font-weight:400; color:var(--amber); }}
  .watchbox td.why {{ font-size:11px; color:#b87514; white-space:nowrap; }}
  .watchbox td .code {{ display:block; font-size:9.5px; color:var(--muted); }}
  /* 「保持」标记：池子状态靠去抖维持，即时信号已不满足 */
  .holdmk {{ display:inline-block; margin-left:4px; padding:0 4px; border-radius:3px;
            font-size:.82em; font-style:normal; background:#fff3e0; color:#b87514; }}
  /* 信号持续时长 + 当前操作 */
  td .th {{ font-size:10px; color:var(--muted); margin-left:1px; }}
  td .th2 {{ font-size:10px; color:var(--muted); display:block; line-height:1.1; }}
  td.op {{ font-size:11px; font-weight:600; white-space:nowrap; }}
  /* 当前操作下方的时刻 + 风控标记（2026-12-03） */
  .oth {{ display:block; font-size:9px; color:var(--muted); line-height:1.25; }}
  /* 信号起始时刻（2026-12-10）：只在「信号晚于成交」时出现，与成交时刻分两行，
     避免把信号时刻读成建仓时刻 */
  .sigth {{ display:block; font-size:9px; color:var(--muted); opacity:.72;
    line-height:1.3; white-space:nowrap; }}
  .vto {{ display:inline-block; font-size:9px; color:#8a6414; background:#fdf6e7;
    border:1px solid #f0e3c2; border-radius:7px; padding:0 4px; margin-top:1px;
    cursor:help; font-weight:400; }}
  td.op.amber {{ color:var(--amber); }}
  td.op.okg {{ color:var(--green); }}
  td.op.blue {{ color:var(--blue); }}
  td.op.dng {{ color:var(--green); opacity:.85; }}
  td.op.pur {{ color:var(--amber); }}
  td.op.mut {{ color:var(--muted); font-weight:400; }}
  td.op.new {{ color:#c0392b; }}
  /* ===== 池子重建（2026-12-10）：信号触发时间 / 当前状态 ===== */
  /* 信号时刻列表：一天最多 8 根 bar，允许换行，等宽数字便于竖着扫 */
  td.sigt {{ font-size:11px; line-height:1.5; font-variant-numeric:tabular-nums;
            color:#2c3e50; white-space:normal; word-break:keep-all; max-width:132px; }}
  td.st {{ font-size:11px; white-space:nowrap; }}
  td.st b.sth {{ color:var(--green); font-weight:600; }}
  td.st b.stn {{ color:var(--muted); font-weight:600; }}
  .sm {{ font-size:10px; color:var(--muted); }}
  th small {{ display:block; font-size:9px; font-weight:400; color:var(--muted);
              opacity:.8; margin-top:1px; }}
  footer {{ margin-top:14px; text-align:center; font-size:11px; color:var(--muted); line-height:1.9; }}
.mxflat{{color:#8a94a6;font-size:12px}}.mxdeal{{font-weight:700;font-size:12px;margin-left:3px;white-space:nowrap}}.mxdeal.up{{color:#dc2626}}.mxdeal.dn{{color:#059669}}
</style>
</head>
<body>
<header>
  <h1>波段追踪 <span class="thin">· 四策略波段点</span></h1>
  <div class="sub">
        <span class="dot {"on" if live else "off"}"></span>
    页面 <b id="dataTime" title="本轮数据 {updated}">{_page_at}</b>　·　监控 {n} 只标的　·　
    <span class="sess {"open" if sess_code == "open" else ""}" id="sessState">{sess_text}</span>　·　
    <span id="liveState" class="live">检查中…</span>
  </div>
  <div class="sub sigrow" id="sigRow">
    <span class="siglab">信号数据</span>
    <span id="sigClock"><b id="sigTime">{sig_hms}</b>{sig_ago_html}　·　
    基于 <b id="barTime">{bar_dt_txt}</b>　·　{sig_next_html}</span>
    {bar_ok_html}
  </div>
  <div class="warnbar" id="warnBar"></div>
  <button class="refresh" id="btnRefresh" onclick="doRefresh()">⟳ 立即刷新</button>
</header>
<div class="tabs">{btns}</div>
{panels}
<footer>
  策略1 = 你的基准（MA5 + 30min MACD + 5日线窗口确认）；策略2 = 策略1 防贴顶与当日涨幅增强 + ATR 自适应止损（2026-12-27 起替代旧策略2）；
  策略3 = 60min MACD + BOLL 中轨 + VWAP；策略4 = 资金流 CMF-Pro（CMF16/CMF10 + 量能节奏 pace，2026-12-28 转正）。
  实时追踪（支持矩阵总览 / 2×2 明细切换）、底池、模拟仓、回测统一为策略1 / 策略2 / 策略3 / 策略4 四策略并行，旧超跌策略与双池重叠已移除。<br>
  池子为空也会显示「暂无」，代表当前确实没有信号，不是页面出错。<br>
  模拟仓单只额度 <b>{AC.AMOUNT/10000:.0f} 万元</b>（分 {n} 只标的，本金 {AC.AMOUNT*n/10000:.0f} 万）·
  由 <code>point-track/build.py</code> 生成于 {datetime.now():%Y-%m-%d %H:%M}
</footer>
<script>
var PT_PORT = {PT_PORT};
var REFRESH_MS = {INTERVAL * 1000};
// 「行情停更」判据：必须明显大于一轮间隔（30 分钟）才算异常，
// 否则每轮之间那段正常的等待会被误判成"接口停了"（2026-12-04 实际踩过）。
var STALE_MIN = Math.round(REFRESH_MS / 60000) + 10;
var IDLE_PROBE_MS = 300000;   // 收盘后探活间隔（只查状态，不刷新页面）
// 页面若是通过 http://127.0.0.1:8775/ 打开的，同源用相对路径（否则 Chrome 会拦混合来源）；
// 若是 file:// 打开的，只能走绝对地址。两种情况都指向本地服务。
var API = (location.port === String(PT_PORT)) ? '' : ('http://127.0.0.1:' + PT_PORT);
// 每分钟数据都会更新 → 页面也随之重载。**必须保住滚动位置**，
// 否则看着某只票时被弹回顶部，体验很差。
try {{
  var _sy = sessionStorage.getItem('pt_scroll');
  if (_sy !== null) {{
    sessionStorage.removeItem('pt_scroll');
    window.addEventListener('load', function () {{ window.scrollTo(0, Number(_sy) || 0); }});
  }}
}} catch (e) {{}}
window.addEventListener('beforeunload', function () {{
  try {{ sessionStorage.setItem('pt_scroll', String(window.scrollY || 0)); }} catch (e) {{}}
}});

// 本页渲染时的数据时刻：JS 拿它和 /status 比，**只在数据真的变了才重载**。
// ⚠️ 2026-11-20 起：去掉了 <meta refresh>。页面只在**交易日盘中**自动重载，
//    其余时间保持原样不动（服务照常在跑，只是不做刷新），避免无意义的闪烁与耗电。
var PAGE_UPDATED = "{updated}";
var SESS0 = "{sess_code}";
var NEXT_OPEN = "{next_open}";

function doRefresh() {{
  var btn = document.getElementById('btnRefresh');
  var old = btn.textContent;
  btn.disabled = true;
  btn.textContent = '刷新中…';
  fetch(API + '/refresh', {{ cache: 'no-store' }})
    .then(function (r) {{ return r.json(); }})
    .then(function (j) {{
      btn.disabled = false;
      if (j.ok) {{
        btn.textContent = '✓ 已刷新';
        setTimeout(function () {{ location.reload(); }}, 350);
      }} else {{
        btn.textContent = old;
        alert('刷新失败：' + (j.err || '未知错误'));
      }}
    }})
    .catch(function () {{
      btn.disabled = false;
      btn.textContent = old;
      alert('无法连接本地刷新服务（127.0.0.1:' + PT_PORT + '）。'
            + '请在对话里说「重启波段追踪」或手动执行 python service.py start');
    }});
}}

// ---- 状态提示条（服务断开 / 行情久未更新，都显示在这里）----
var WARNED = false;
function warn(html) {{
  var wb = document.getElementById('warnBar');
  if (!wb) return;
  wb.innerHTML = html;
  wb.className = 'warnbar on';
  WARNED = true;
  var dt = document.getElementById('dataTime');
  if (dt) dt.className = 'stale';
}}
function clearWarn() {{
  var wb = document.getElementById('warnBar');
  if (wb && WARNED) {{ wb.className = 'warnbar'; wb.innerHTML = ''; WARNED = false; }}
  var dt = document.getElementById('dataTime');
  if (dt) dt.className = '';
}}

// ---- 自动刷新：轮询 /status，数据变了才重载；非交易时段只更新状态文字 ----
var fails = 0;
var RKEY = 'pt_autoreload';
function reloadCount(delta) {{
  var n = 0;
  try {{ n = Number(sessionStorage.getItem(RKEY) || 0) || 0; }} catch (e) {{}}
  n += delta;
  try {{ sessionStorage.setItem(RKEY, String(n)); }} catch (e) {{}}
  return n;
}}

function setSess(label, isOpen) {{
  var s = document.getElementById('sessState');
  if (!s) return;
  s.textContent = label;
  s.className = 'sess' + (isOpen ? ' open' : '');
}}

// 信号时刻条（#sigClock）的实时重绘 —— 与服务端 build.py::render 同一口径。
// 为什么前端也要画一遍：页面 30 分钟才 reload，但「这个信号是几点算的、
// 下一轮什么时候」随时都该是最新的；否则用户看到的永远是上一轮的时刻。
// ⚠️ 两端必须同改，别让口径漂移。
function _p_hm(ts) {{
  if (!ts) return '—';
  var s = String(ts);
  return s.length >= 16 ? s.substring(11, 16) : s;
}}
function _p_ago(ts) {{
  if (!ts) return null;
  var t = Date.parse(String(ts).replace(' ', 'T'));
  if (isNaN(t)) return null;
  var m = (Date.now() - t) / 60000;
  if (m < 1) return '刚刚';
  return Math.round(m) + ' 分钟前';
}}
// `next_at` 来自 `/status`，是**上一轮算出来的**：跨过午休后它会变成过去时刻
// （11:33 那轮算的「12:03:15」会挂在 12:57 才恢复的页面上）→ 过去时刻不显示，
// 改说「下一轮计算中」，不给假倒计时（2026-12-09）。
function _p_past(hms) {{
  if (!hms) return true;
  return String(hms) <= new Date().toTimeString().slice(0, 8);
}}
function paintSig(m, isOpen, sess) {{
  var box = document.getElementById('sigClock');
  if (!box || !m) return;
  var sigAt = m.sig_at || '';
  var s = '<b id="sigTime">'
        + (String(sigAt).length >= 19 ? String(sigAt).substring(11, 19) : '—') + '</b>';
  var ag = _p_ago(sigAt);
  if (ag) s += '<span class="muted">（' + ag + '）</span>';
  s += '　·　基于 <b id="barTime">'
     + (m.bar_dt ? _p_hm(m.bar_dt) + ' 30min 收盘' : '—') + '</b>　·　';

  var lag = (sigAt ? (Date.now() - Date.parse(String(sigAt).replace(' ', 'T'))) / 60000 : 0);
  var per = (m.interval || 1800) / 60;
  if (isOpen && lag > per + 8) {{
    s += '<span class="dn">⚠ 已 ' + Math.round(lag) + ' 分钟未更新（应每 ' + per + ' 分钟一轮）</span>';
  }} else if (isOpen && m.next_at && !_p_past(m.next_at)) {{
    s += '下一轮 <b>' + m.next_at + '</b>';
  }} else if (isOpen && m.next_at) {{
    s += '<span class="muted">下一轮计算中…</span>';      // 上一轮算的时刻已过（跨午休）
  }} else if (isOpen) {{
    s += '<span class="muted">今日盘中信号已结束（15:10 收盘定稿）</span>';
  }} else {{
    // 午休还会恢复，别写成"收盘后不再更新"（2026-12-09）
    var lab = (sess === 'lunch') ? '午间休市，下午开盘后恢复'
            : ((sess === 'pre') ? '盘前待开' : '收盘后不再更新');
    s += '<span class="muted">' + lab + '</span>';
  }}
  box.innerHTML = s;
  paintBar(m, isOpen);
}}

// 「信号数据是否已更新」徽标 —— 与 build.py::render 里的 bar_ok_html 同一口径。
// 判据：`expect_bar`（此刻该有哪根 30min bar）vs `bar_dt`（信号实际基于哪根）。
// 服务端在 bar 迟到时会每 60s 重试一次，`retry` 就是重试次数。
//
// 🔴 必须区分两种「没更新」（2026-12-11 用户反馈「显示应到 15:00 那根还没到」）：
//   ① 盘中数据迟到 → 真的在补抓，`retry` 会涨，文案「（第 n 次重试中）」。
//   ② **收盘后等定稿窗口**（15:00~15:10）→ 服务**故意**什么都不做
//      （`FINAL_AFTER=15:10`，要给新浪 10 分钟落定），`retry` 恒为 0。
//      但 `expect_bar` 是 `/status` **现算**的（已经到 15:00），而 `bar_dt` 是
//      **上一轮落盘**的（还停在 14:30）→ 旧文案会一直喊「还没到」，
//      期间点「立即刷新」也没用（盘后未定稿只重建页面）。这不是故障，是等待。
//      所以这里要说清「在等定稿、预计几分完成」，而不是报警。
function paintBar(m, isOpen) {{
  var bs = document.getElementById('barState');
  if (!bs) return;
  var exp = String(m.expect_bar || ''), bd = String(m.bar_dt || '');
  var ok = (m.bar_ok === true) || (!exp);
  if (!exp) {{
    bs.className = 'muted';
    bs.textContent = '盘前，暂无应有 bar';
    return;
  }}
  if (ok && bd.substring(0, 16) >= exp.substring(0, 16)) {{
    bs.className = 'bok';
    bs.textContent = '✓ 已更新到本轮';
    return;
  }}
  // 收盘后、今天还没定稿 → 「等定稿」，不是「数据没到」
  // ⚠️ 日期一律用 `/status` 给的 `today`，别用 new Date().toISOString()（UTC，差 8 小时）
  var _done = m.final_day && String(m.final_day) === String(m.today || '');
  if (!isOpen && !_done) {{
    bs.className = 'bwait';
    bs.textContent = '⏳ 收盘定稿中：信号停在 ' + (_p_hm(bd) || '—')
                   + '，约 ' + (m.final_after || '15:10') + ' 定稿';
    return;
  }}
  var rt = m.retry ? '（第 ' + m.retry + ' 次重试中）' : '';
  bs.className = 'bwait';
  bs.textContent = '⏳ 应到 ' + _p_hm(exp) + ' 那根还没到' + rt;
}}

function tick() {{
  var el = document.getElementById('liveState');
  fetch(API + '/status?_=' + Date.now(), {{ cache: 'no-store' }})
    .then(function (r) {{ return r.json(); }})
    .then(function (j) {{
      fails = 0;
      var up = (j.meta && j.meta.updated) || '';
      var hhmmss = new Date().toTimeString().slice(0, 8);
      var isOpen = !!j.in_session;
      setSess((j.session_label || '') + (isOpen ? '' : ' · 下次 ' + (j.next_open || NEXT_OPEN)), isOpen);
      // 信号时刻条每轮都刷（不依赖整页 reload）→ 永远看得到「信号几点算的、下一轮何时」
      // ⚠️ expect_bar / bar_ok / retry / bar_dt 是 `/status` 的**顶层**字段
      //   （每轮现算），meta 里那份是上一轮落盘的 → 顶层优先，缺失才回落到 meta。
      try {{
        var _mm = Object.assign({{}}, j.meta || {{}});
        if (j.expect_bar !== undefined) _mm.expect_bar = j.expect_bar;
        if (j.bar_dt) _mm.bar_dt = j.bar_dt;
        if (j.bar_ok !== undefined) _mm.bar_ok = j.bar_ok;
        if (j.retry !== undefined) _mm.retry = j.retry;
        // 「今天定稿了没」也走顶层（meta 里没有）→ 决定徽标说「等定稿」还是「没到」
        if (j.final_day !== undefined) _mm.final_day = j.final_day;
        if (j.today) _mm.today = j.today;
        if (j.final_after) _mm.final_after = j.final_after;
        paintSig(_mm, isOpen, j.session);
      }} catch (e) {{}}

      // ① 盘中：先看行情是不是真的在更新（服务活着但网断了也属于"停更"）
      if (isOpen) {{
        var age = (j.now_ts && j.last_ok_ts) ? (j.now_ts - j.last_ok_ts) / 60 : 1e9;
        var warm = j.uptime !== undefined && j.uptime < 600;   // 刚启动 10 分钟内不算异常
        if (!j.last_ok_ts && warm) {{
          // 服务刚起来、首轮还没跑完 —— 这不是故障，别弹告警
          clearWarn();
        }} else if (j.net_ok === false) {{
          warn('<b>⚠ 服务连不上行情源</b> —— ' + (j.net_msg || '') + '<br>'
             + '价格停在 ' + (j.last_ok || up || '—') + '。可能是断网，或宿主网络环境变了。'
             + '<b>请在对话里说「重启波段追踪」</b>。');
        }} else if (!j.last_ok_ts || age > STALE_MIN) {{
          // ⚠ 阈值必须 > 一轮间隔：合并后行情与信号同轮（30 分钟），
          //    拿 12 分钟判「停更」会在每轮后第 13 分钟必然误报。
          warn('<b>⚠ 行情已 ' + (age > 1000 ? '很久' : Math.round(age) + ' 分钟')
             + '没更新</b>（本地服务在，但可能断网/接口停了）。价格停在 '
             + (j.last_ok || '—') + '，信号停在 ' + (up || '—')
             + '。若一直不恢复，请在对话里说「重启波段追踪」。');
        }} else if (j.meta && j.meta.trusted === false) {{
          warn('⚠ 本轮数据不完整（' + (j.note || '覆盖不足或用了旧缓存')
             + '），<b>已跳过下单</b>以免误判「首次进入」。下一轮会自动重试。');
        }} else if (j.stale > 0) {{
          warn('⚠ 上一轮有 ' + j.stale + ' 只标的用了旧 K 线缓存，信号可能略微滞后（仍在正常轮询）。');
        }} else if (j.aborted) {{
          warn('⚠ 上一轮提前中止（' + j.aborted + '），下一轮会自动重试。');
        }} else {{
          clearWarn();
        }}

        // ② 数据变了才重载（带死循环护栏）
        if (up && PAGE_UPDATED && up !== PAGE_UPDATED) {{
          var n = reloadCount(0);
          if (n >= 3) {{
            el.textContent = '数据已到 ' + up + '，但页面未重建（连续 ' + n
                           + ' 次重载仍不一致）· 请点「立即刷新」';
            el.className = 'live off';
            schedule(REFRESH_MS);
            return;
          }}
          reloadCount(1);
          el.textContent = '发现新数据 ' + up + '，正在刷新…';
          el.className = 'live on';
          location.reload();
          return;
        }}
        reloadCount(0);
        try {{ sessionStorage.setItem(RKEY, '0'); }} catch (e) {{}}
        el.textContent = '盘中自动刷新（每 ' + (REFRESH_MS / 60000) + ' 分钟，对齐信号）· 上次检查 ' + hhmmss;
        el.className = 'live on';
        schedule(REFRESH_MS);
      }} else {{
        // ③ 非交易时段：**不重载**，只显示"待机中"，并定期回来看是否开盘
        clearWarn();
        el.textContent = '待机（已收盘，不自动刷新）· 上次检查 ' + hhmmss;
        el.className = 'live off';
        // 收盘后**不刷新页面**，只 5 分钟探一次状态 → 次日开盘能自动恢复
        schedule(IDLE_PROBE_MS);
      }}
    }})
    .catch(function () {{
      fails++;
      var el2 = document.getElementById('liveState');
      if (el2) {{
        el2.textContent = '⚠ 连不上本地服务（第 ' + fails + ' 次）';
        el2.className = 'live off';
      }}
      warn(openByClock()
        ? ('<b>⚠ 本地服务已断开</b> —— 行情与模拟仓都停止更新，页面上的数据不会再变。<br>'
           + '请在对话里说「重启波段追踪」，我会重新拉起后台服务。'
           + '<span style="color:#a9825a">（第 ' + fails + ' 次重试未成功）</span>')
        : ('<b>⚠ 本地服务未运行</b>（现在是非交易时段，页面数据保持不动，不影响复盘）。<br>'
           + '开盘前在对话里说「启动波段追踪」即可。'
           + '<span style="color:#a9825a">（第 ' + fails + ' 次重试未成功）</span>'));
      schedule(REFRESH_MS);
    }});
}}

var TIMER = null;
function schedule(ms) {{
  if (TIMER) clearTimeout(TIMER);
  TIMER = setTimeout(tick, ms);
}}

// 仅用于「提示语措辞」（服务连不上时，分盘中/非盘中两种情况说话）。
// 真正的交易日判断仍以服务端 /status 为准（本地无法知道节假日）。
function openByClock() {{
  var d = new Date(), wd = d.getDay();
  if (wd === 0 || wd === 6) return false;
  var m = d.getHours() * 60 + d.getMinutes();
  return (m >= 565 && m <= 692) || (m >= 777 && m <= 902);
}}
tick();
// 从后台切回来时立刻查一次，避免"切回来看还是旧页"
document.addEventListener('visibilitychange', function () {{
  if (!document.hidden) tick();
}});

document.querySelectorAll('.tab').forEach(function (b) {{
  b.addEventListener('click', function () {{
    var i = b.dataset.i;
    document.querySelectorAll('.tab').forEach(function (x) {{ x.classList.toggle('on', x === b); }});
    document.querySelectorAll('.pane').forEach(function (p) {{
      p.classList.toggle('on', p.dataset.i === i);
    }});
    try {{ localStorage.setItem('pt_tab', i); }} catch (e) {{}}
  }});
}});
try {{
  var keep = localStorage.getItem('pt_tab');
  if (keep) {{ var el = document.querySelector('.tab[data-i="' + keep + '"]'); if (el) el.click(); }}
}} catch (e) {{}}

// ---------------- 底池页：点策略卡切换四本账 ----------------
// 内容全部服务端渲染好（每本账一个 .pbody），这里只切 display：
// 不重算、不打乱排序、切 tab / 刷新后仍记住上次选的策略。
// 作用域限定在 #ppool（模拟仓页用的是另一套 .accf 筛选器，互不干扰）。
function ppBind() {{
  var root = document.getElementById('ppool');
  if (!root) return;
  var bodies = [].slice.call(root.querySelectorAll('.pbody[data-strat]'));
  if (!bodies.length) return;
  var cards = [].slice.call(root.querySelectorAll('.psc'));
  var def = bodies[0].dataset.strat;
  var cur = null;
  try {{ cur = localStorage.getItem('pt_ppk'); }} catch (e) {{}}

  function apply() {{
    var on = cur || def;
    cards.forEach(function (c) {{ c.classList.toggle('on', c.dataset.strat === on); }});
    bodies.forEach(function (b) {{ b.classList.toggle('hide', b.dataset.strat !== on); }});
    try {{ localStorage.setItem('pt_ppk', on); }} catch (e) {{}}
  }}
  cards.forEach(function (c) {{
    c.addEventListener('click', function () {{
      // 再点当前卡 → 回策略1
      cur = (c.dataset.strat === (cur || def)) ? def : c.dataset.strat;
      apply();
    }});
    c.addEventListener('keydown', function (e) {{
      if (e.key === 'Enter' || e.key === ' ') {{ e.preventDefault(); c.click(); }}
    }});
  }});
  apply();
}}
ppBind();

// ---------------- 账户页：点汇总卡片筛选四个模块 ----------------
// 设计要点：
//  · 卡片即筛选器（不需要额外的下拉框），再点一次取消 → 回到全部
//  · 用 data-strat 在行上打标，JS 只切 display，不改结构 → 不会打乱排序
//  · 筛选状态写 localStorage，刷新/切 tab 后保持（复盘时常常反复看同一个仓）
//  · 三张表的表头「账户」列在单选时没有信息量 → 顺便隐藏该列（colIdx 标记）
var ACF = {{ strat: null }};

function acApply() {{
  if (ACF.strat && !document.querySelector('.accf[data-strat="' + ACF.strat + '"]')) {{ ACF.strat = null; try {{ localStorage.removeItem('pt_acf'); }} catch (e) {{}} }}
  var on = ACF.strat;
  document.querySelectorAll('.accf').forEach(function (c) {{
    c.classList.toggle('on', !!on && c.dataset.strat === on);
  }});
  var fbar = document.getElementById('fbar');
  var fclr = document.getElementById('fclear');
  var fmsg = fbar ? fbar.querySelector('.fmsg') : null;
  if (fbar) fbar.classList.toggle('on', !!on);
  if (fclr) fclr.hidden = !on;

  // 三张表：隐藏不匹配的行
  ['boxSwings', 'boxPos', 'boxTrades'].forEach(function (id) {{
    var box = document.getElementById(id);
    if (!box) return;
    var rows = box.querySelectorAll('tbody tr[data-strat]');

    // ① 先处理「账户」列（必须早于空态 colspan 计算，否则列数会算错）
    //    单选时这一列全是同一个仓，没有信息量，留着白占宽度
    var idx = -1;
    box.querySelectorAll('thead th').forEach(function (th, i) {{
      if (th.textContent.trim() === '账户') idx = i;
    }});
    if (idx >= 0) {{
      var hideCol = !!on;
      var ths = box.querySelectorAll('thead th');
      if (ths[idx]) ths[idx].style.display = hideCol ? 'none' : '';
      rows.forEach(function (r) {{
        var tds = r.querySelectorAll('td');
        if (tds[idx]) tds[idx].style.display = hideCol ? 'none' : '';
      }});
    }}

    // ② 再切行
    var shown = 0;
    rows.forEach(function (r) {{
      var hit = !on || r.dataset.strat === on;
      r.style.display = hit ? '' : 'none';
      if (hit) shown++;
    }});
    // 计数徽标：筛选时显示「N / 全部 M 条」，不筛选时留空（避免数字噪音）
    var fcnt = box.querySelector('[data-fcnt]');
    if (fcnt) {{
      var total = rows.length;
      if (on) {{ fcnt.textContent = shown + ' / ' + total + ' 条'; fcnt.className = 'fcnt on'; }}
      else {{ fcnt.textContent = ''; fcnt.className = 'fcnt'; }}
    }}
    // 空态：全部被隐藏时插一条提示（不破坏原有 tbody 结构）
    var tip = box.querySelector('tr.acfempty');
    if (!shown) {{
      var visCols = 0;
      box.querySelectorAll('thead th').forEach(function (th) {{
        if (th.style.display !== 'none') visCols++;
      }});
      if (!tip) {{
        var tb = box.querySelector('tbody');
        tip = document.createElement('tr');
        tip.className = 'acfempty';
        tip.innerHTML = '<td class="empty">该策略暂无记录</td>';
        if (tb) tb.appendChild(tip);
      }}
      // colspan 每次重算：列隐藏状态会变，写死会错位
      var td0 = tip.querySelector('td');
      if (td0) td0.setAttribute('colspan', Math.max(1, visCols));
      tip.style.display = '';
    }} else if (tip) {{
      tip.style.display = 'none';
    }}
  }});

  if (fmsg) {{
    if (on) {{
      var c = document.querySelector('.accf[data-strat="' + on + '"]');
      var nm = c ? (c.querySelector('.an') || {{}}).textContent.replace('只看', '').trim() : on;
      fmsg.innerHTML = '正在只看 <b>' + nm + '</b> 的持仓／成交／波段';
    }} else {{
      fmsg.textContent = '点上方任意卡片 → 只看该策略的持仓／成交／波段';
    }}
  }}
  try {{ localStorage.setItem('pt_acf', on || ''); }} catch (e) {{}}
}}

document.querySelectorAll('.accf').forEach(function (c) {{
  c.addEventListener('click', function () {{
    ACF.strat = (ACF.strat === c.dataset.strat) ? null : c.dataset.strat;
    acApply();
  }});
  // 键盘可达（role=button）
  c.addEventListener('keydown', function (e) {{
    if (e.key === 'Enter' || e.key === ' ') {{ e.preventDefault(); c.click(); }}
  }});
}});
var _fc = document.getElementById('fclear');
if (_fc) _fc.addEventListener('click', function () {{
  ACF.strat = null; acApply();
}});
try {{
  var _keepF = localStorage.getItem('pt_acf');
  if (_keepF) ACF.strat = _keepF;
}} catch (e) {{}}
if (document.querySelector('.accf')) acApply();

// ---------------- 回测收益页：逐标的表排序（2026-12-19；12-20 支持多区间面板） ----------------
// 每个 .btdetail 面板各自绑定（默认全区间 + 11-01 至今各一份）。
// 行带 data-u-ret / data-m-ex / data-bh ...；默认已由服务端按策略1 绝对收益降序排好，
// 这里做同一套排序（保证切换指标/方向/只看底池后一致），不改表格结构，只重排该面板 tbody 行。
document.querySelectorAll('.btdetail').forEach(function (box) {{
  var tb = box.querySelector('tbody');
  if (!tb) return;
  var rows = Array.prototype.slice.call(tb.querySelectorAll('tr[data-u-ret]'));
  var sel = box.querySelector('.bt-sortkey');
  var dirBtn = box.querySelector('.bt-sortdir');
  var onlyPool = box.querySelector('.bt-onlypool');
  var recFlt = box.querySelector('.bt-recflt');
  var hint = box.querySelector('.bt-sorthint');
  var dir = -1;                        // -1 = 降序（数值越大越靠前，默认）
  function attrName(key) {{ return 'data-' + key.replace(/_/g, '-'); }}
  function apply() {{
    var key = sel ? sel.value : 'u_ret';
    var label = (sel && sel.options[sel.selectedIndex])
      ? sel.options[sel.selectedIndex].text : key;
    rows.sort(function (a, b) {{
      var x = parseFloat(a.getAttribute(attrName(key))) || 0;
      var y = parseFloat(b.getAttribute(attrName(key))) || 0;
      if (x === y) return 0;
      return dir < 0 ? (y - x) : (x - y);
    }});
    var poolOnly = !!(onlyPool && onlyPool.checked);
    var rf = recFlt ? recFlt.value : 'all';
    var vis = 0;
    rows.forEach(function (r) {{
      tb.appendChild(r);
      var poolHit = !poolOnly || r.getAttribute('data-pool') === '1';
      var s1h = r.getAttribute('data-rec-s1') === '1';
      var s2h = r.getAttribute('data-rec-s2') === '1';
      var recHit = rf === 'all'
        || (rf === 's1' && s1h)
        || (rf === 's2' && s2h)
        || (rf === 'either' && (s1h || s2h))
        || (rf === 'inter' && s1h && s2h);
      var hit = poolHit && recHit;
      r.style.display = hit ? '' : 'none';
      if (hit) vis++;
    }});
    if (dirBtn) dirBtn.textContent = dir < 0 ? '↓ 降序' : '↑ 升序';
    if (hint) {{
      hint.textContent = '当前：' + label + (dir < 0 ? ' 从高到低' : ' 从低到高')
        + '（显示 ' + vis + ' / ' + rows.length + ' 只）';
    }}
  }}
  if (sel) sel.addEventListener('change', function () {{ dir = -1; apply(); }});
  if (dirBtn) dirBtn.addEventListener('click', function () {{ dir = -dir; apply(); }});
  if (onlyPool) onlyPool.addEventListener('change', apply);
  if (recFlt) recFlt.addEventListener('change', apply);
  box.querySelectorAll('th[data-skey]').forEach(function (th) {{
    th.addEventListener('click', function () {{
      var k = th.getAttribute('data-skey');
      if (sel) sel.value = k;
      dir = -1; apply();
    }});
  }});
  apply();
}});

// ---------------- 回测收益页：区间切换（2026-12-20） ----------------
// 默认区间（全区间）与「11-01 至今」两套结果都已服务端渲染好；只切 display，
// 不重算、不打乱各自排序；选择写 localStorage（复盘时刷新后保持）。
(function () {{
  var tabs = document.querySelectorAll('#btRangeTabs .btrtab');
  var panels = document.querySelectorAll('.btpanel');
  if (!tabs.length || !panels.length) return;
  function show(tag) {{
    tabs.forEach(function (b) {{
      var on = b.getAttribute('data-bt') === tag;
      b.classList.toggle('on', on);
      b.setAttribute('aria-selected', on ? 'true' : 'false');
    }});
    panels.forEach(function (p) {{
      p.classList.toggle('on', p.getAttribute('data-bt') === tag);
    }});
    try {{ localStorage.setItem('pt_bt_range', tag); }} catch (e) {{}}
  }}
  tabs.forEach(function (b) {{
    b.addEventListener('click', function () {{ show(b.getAttribute('data-bt')); }});
  }});
  try {{
    var keep = localStorage.getItem('pt_bt_range');
    if (keep && document.querySelector('.btpanel[data-bt="' + keep + '"]')) show(keep);
  }} catch (e) {{}}
}})();

// ---------------- 汇总对比：全量 / 只看底池 切换（2026-12-26） ----------------
// 每个 .btpanel 各自有「全量 / 只看底池」两个 .btsum 块（服务端都已渲染好），
// 只切 display，不重算；选择写 localStorage 供刷新/两个区间面板共享。
(function () {{
  var tabs = document.querySelectorAll('.btsumtab');
  var wraps = document.querySelectorAll('.btsum');
  if (!tabs.length || !wraps.length) return;
  function showScope(sc) {{
    tabs.forEach(function (b) {{
      var on = b.getAttribute('data-scope') === sc;
      b.classList.toggle('on', on);
      b.setAttribute('aria-selected', on ? 'true' : 'false');
    }});
    wraps.forEach(function (w) {{
      w.classList.toggle('on', w.getAttribute('data-scope') === sc);
    }});
    try {{ localStorage.setItem('pt_bt_scope', sc); }} catch (e) {{}}
  }}
  tabs.forEach(function (b) {{
    b.addEventListener('click', function () {{ showScope(b.getAttribute('data-scope')); }});
  }});
  try {{
    var keep = localStorage.getItem('pt_bt_scope');
    if (keep === 'pool' || keep === 'all') showScope(keep);
  }} catch (e) {{}}
}})();

</script>
</body>
</html>
"""


def main() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    OUT.write_text(render(), encoding="utf-8")
    print(f"OK  point-track/index.html")


if __name__ == "__main__":
    main()

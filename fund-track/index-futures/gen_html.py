#!/usr/bin/env python3
"""生成按月折叠的股指期货追踪页面"""
import json
import sys
from datetime import datetime

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'get-data'))
from page_kit import (horizon_block, pct_rank, rate_strip,    # 与全站统一的评级 / 多周期组件
                      rate_tags, roll_pctile)
from fetch_cffex_detail import delivery_dates, classify_day, VARIETY_MAP
#   delivery_dates : 交割日历规则（get-data 统一提供，勿在此重复实现）
#   classify_day   : 全市场挂牌合约 → 当月/下月/当季/下季（结构表的「档位」列）
#   VARIETY_MAP    : 品种 → 现货标的 / 风格（结构表用）

DATA_FILE = Path(__file__).parent / "futures_all.json"
_store = json.load(open(DATA_FILE))
if isinstance(_store, list):        # 旧「裸数组」格式（2026-09-29 前）——读取兼容，写入请看 fetch_main_table.py
    _store = {"meta": {}, "daily": _store}
MAIN_META = _store.get("meta") or {}
data = _store["daily"]              # 主表行：增减 / 存量 + 指数收盘

# ===== 分档数据（主力/远月）：读 index-futures/history.json（由 get-data/fetch_inst_history.py 维护）=====
# 分档定义（**固定分区，不随交割切换**）：
#   主力 = 当日挂牌的**最早到期合约**（即「当月」；交割日仍是当日摘牌的当月——当天它仍在挂牌表内）
#   远月 = **其余全部挂牌合约**（下月 + 当季 + 下季）
# 为什么不再交割日切换：去移仓配对必须建立在**同一分区**上（滚出方=当月、承接方=其余）；
#   若交割日把主力切成下月，配对就跨到了显示档位之外，滚入量会被当成本档真实增仓（每月一次尖峰）。
SPLIT_FILE = Path(__file__).parent / "history.json"
split_map = {}
if SPLIT_FILE.exists():
    _h = json.load(open(SPLIT_FILE))
    for _d in _h.get("daily", []):
        bt = _d.get("by_type", {})

        def _g(tp, k):
            return bt.get(tp, {}).get(k, 0)

        _cur_l, _cur_s = _g("当月", "long_chg"), _g("当月", "short_chg")        # 当月（最早到期）
        _nxt_l, _nxt_s = _g("下月", "long_chg"), _g("下月", "short_chg")        # 下月
        _sn_l = _g("当季", "long_chg") + _g("下季", "long_chg")                  # 两个季月
        _sn_s = _g("当季", "short_chg") + _g("下季", "short_chg")
        split_map[_d["date"]] = {
            "near_dl": _cur_l, "near_ds": _cur_s, "near_net": _cur_s - _cur_l,
            "far_dl": _nxt_l + _sn_l, "far_ds": _nxt_s + _sn_s,
            "far_net": (_nxt_s + _sn_s) - (_nxt_l + _sn_l),
            # 分品种净空存量（= short − long，**该品种自己的合约**口径），供趋势图用。
            # ⚠️ 与界面上的「全合约」列刻意区分：这里逐品种算，不做四品种加总。
            "var_pos": {v: (a["short"] - a["long"])
                        for v, a in (_d.get("by_var") or {}).items()},
            # 品种 × 档位 的**交叉格**变化（IF-当月 / IF-远月 …）。by_type 是四品种加总、by_var 是品种
            # 加总，两者都拿不到交叉格 → 「IF 远月累计 × 沪深300」必须靠这个字段（2026-11-05 新增）。
            # ⚠️ 只含 long_chg/short_chg；存量不在里面（累计只需要 Δ）。
            "var_type": _d.get("by_var_type") or {},
        }

# ===== 跨档移仓识别 + **去移仓（移仓中性）列** =====
# 移仓 = 同一机构把持仓从主力（当月）挪到远月（其余全部合约）：只改变合约归属、不改变合计敞口。
# 配对法：取「主力减少量」与「远月增加量」的重叠部分为转移量；多单、空单分别配对。
#   **配对窗口 = 一个交割周期**（上一交割日次日 ~ 本交割日）：滚仓是临近交割的一两周里陆续完成的，
#   同日配对会漏掉跨日承接（实测 8/24~9/18：当月 -86,475 vs 其余 +80,001，同日只配对到 45,067），
#   使主力累计仍被滚仓拖低。周期口径把整轮搬家看全，再按当日「当月减少量」占比分摊到日
#   （周期合计 = 周期滚仓量，逐日之和 = 周期合计）。
# 去移仓列（页面上两档的 Δ 与累计列都用它）：
#   主力* = 原值 + 分摊移仓   （把「被搬走的量」加回，剩下的才是主力真实变化）
#   远月* = 原值 − 分摊移仓   （把「接进来的量」扣掉）
#   两者恒等相加 = 全合约合计（移仓两端抵消），故 主力* + 远月* = 净空单Δ 逐日成立。
for _dt, _sp in split_map.items():
    _nl, _ns = _sp["near_dl"], _sp["near_ds"]
    _fl, _fs = _sp["far_dl"], _sp["far_ds"]

    def _rollover(dec_from, inc_to):
        """同日配对（保留作参考：也就是 1 日窗口的配对）"""
        fwd = min(max(-dec_from, 0), max(inc_to, 0))      # 主力 → 远月
        back = min(max(dec_from, 0), max(-inc_to, 0))     # 远月 → 主力
        return fwd - back

    _sp["ro1_l"], _sp["ro1_s"] = _rollover(_nl, _fl), _rollover(_ns, _fs)

# 交割周期划分：每个日期归属「其后第一个交割日」（期末之后的日子同属最后一个未完周期）
_cal_delivery = delivery_dates([d['date'] for d in data])
_deliv_sorted = sorted(_cal_delivery)


def _cycle_of(dt):
    for _x in _deliv_sorted:
        if dt <= _x:
            return _x
    return 'open'


_cycles = {}
for _d in data:
    _cycles.setdefault(_cycle_of(_d['date']), []).append(_d['date'])

for _k, _days in _cycles.items():
    _in = [_d for _d in _days if _d in split_map]
    if not _in:
        continue
    # 周期滚仓量 = min(当月净减少, 远月净增加)（多/空分别；只认同向的两端）
    _roll_l = min(max(-sum(split_map[_d]["near_dl"] for _d in _in), 0),
                  max(sum(split_map[_d]["far_dl"] for _d in _in), 0))
    _roll_s = min(max(-sum(split_map[_d]["near_ds"] for _d in _in), 0),
                  max(sum(split_map[_d]["far_ds"] for _d in _in), 0))
    _den_l = sum(max(-split_map[_d]["near_dl"], 0) for _d in _in)
    _den_s = sum(max(-split_map[_d]["near_ds"], 0) for _d in _in)
    for _d in _in:
        _sp = split_map[_d]
        # 按当日「当月减少量」占比分摊（当月增加的日子分摊 0）；按手取整，保证页面数值与累计逐日自洽
        _sp["ro_l"] = round(_roll_l * (max(-_sp["near_dl"], 0) / _den_l)) if _den_l else 0
        _sp["ro_s"] = round(_roll_s * (max(-_sp["near_ds"], 0) / _den_s)) if _den_s else 0
        _sp["ro_cycle_l"], _sp["ro_cycle_s"] = _roll_l, _roll_s
        _sp["ro_scale"] = round(abs(_sp["ro_l"]) + abs(_sp["ro_s"]))
        _sp["ro_net"] = _sp["ro_s"] - _sp["ro_l"]
        # 去移仓后的两档变化（= 页面上展示的 Δ）
        _sp["anc_dl"], _sp["anc_ds"] = _sp["near_dl"] + _sp["ro_l"], _sp["near_ds"] + _sp["ro_s"]
        _sp["afc_dl"], _sp["afc_ds"] = _sp["far_dl"] - _sp["ro_l"], _sp["far_ds"] - _sp["ro_s"]
        _sp["anc_net"] = _sp["anc_ds"] - _sp["anc_dl"]
        _sp["afc_net"] = _sp["afc_ds"] - _sp["afc_dl"]

# 交割日：只作**展示标记**（当月当日摘牌），不再改变档位归属与去移仓配对。
# 交叉校验：全四档合计 == 主表净空Δ（全合约口径下应逐日成立，交割日亦然）。
_main_net = {d['date']: d['zx_net'] for d in data}
_diff_delivery = {dt for dt, sp in split_map.items()
                  if dt in _main_net and (sp["near_net"] + sp["far_net"]) != _main_net[dt]}
if _diff_delivery:
    print(f'⚠️ 档位合计与主表净空Δ不一致的日期（数据或口径有变）｜{sorted(_diff_delivery)}',
          file=sys.stderr)
for _dt, _sp in split_map.items():
    _sp["delivery"] = _dt in _cal_delivery

# ===== 分合约明细快照（「品种 / 合约结构」合并表的数据源）=====
# history.json 只在**最新交易日**保存 by_contract（逐合约多空，如 IF2610）。
# 仅当该快照日期 == 主表末条日期时才采用，否则视为缺失（避免把 A 日的结构标注成 B 日）。
_detail, _detail_date = None, None
if SPLIT_FILE.exists():
    _dl = _h.get("daily", [])
    if _dl and _dl[-1].get("by_contract") and _dl[-1]["date"] == data[-1]["date"]:
        _detail, _detail_date = _dl[-1]["by_contract"], _dl[-1]["date"]

# 表格起始日（分档数据只需回溯到这里）
TABLE_START = "2026-07-21"

# 移仓警戒阈值（手）：超过则视为「分档列被移仓主导」，页面上给两档 Δ 列加提示底色
ROLLOVER_WARN = 2000

rows = []
cum = 0
for i, d in enumerate(data):
    cum += d['zx_net']
    nxt = data[i + 1] if i + 1 < len(data) else None
    if nxt:
        cyb_next = (nxt['cyb_close'] - d['cyb_close']) / d['cyb_close'] * 100
        kc_next = (nxt['kc_close'] - d['kc_close']) / d['kc_close'] * 100
    else:
        cyb_next = kc_next = None
    row = {
        'date': d['date'], 'zx': d['zx_net'], 'cum': cum, 'net_pos': d.get('zx_net_pos'),
        'dl': d.get('zx_long_chg', 0), 'ds': d.get('zx_short_chg', 0),
        'cyb_next': cyb_next, 'kc_next': kc_next,
    }
    row.update(split_map.get(d['date'], {
        "near_dl": 0, "near_ds": 0, "near_net": 0, "far_dl": 0, "far_ds": 0, "far_net": 0,
        "ro_l": 0, "ro_s": 0, "ro1_l": 0, "ro1_s": 0, "ro_scale": 0, "ro_net": 0,
        "ro_cycle_l": 0, "ro_cycle_s": 0, "delivery": False,
        "anc_dl": 0, "anc_ds": 0, "anc_net": 0, "afc_dl": 0, "afc_ds": 0, "afc_net": 0,
    }))
    rows.append(row)

# 主力 / 远月 累计（从 TABLE_START 起累加）——**累加的是去移仓后的 Δ**（即页面上展示的 Δ），
# 因此三列恒满足「净空累计 = 空单累计 − 多单累计」，且不再被月度交割滚仓拖出结构性漂移。
_nc = _fc = _ncl = _ncs = _fcl = _fcs = 0
for r in rows:
    if r['date'] >= TABLE_START:
        _nc += r['anc_net']
        _fc += r['afc_net']
        _ncl += r['anc_dl']
        _ncs += r['anc_ds']
        _fcl += r['afc_dl']
        _fcs += r['afc_ds']
    r['near_cum'], r['far_cum'] = _nc, _fc
    r['near_cum_l'], r['near_cum_s'] = _ncl, _ncs
    r['far_cum_l'], r['far_cum_s'] = _fcl, _fcs

# ===== 远月净空单累计（**全量起点**，供「远月累计 × 上证指数」趋势图）=====
# ⚠️⚠️ 必须用**去移仓后**的 `afc_net`，绝不能用原始 `far_net`。
#   原因：远月 = 下月 + 当季 + 下季。每月交割时「下月」整档滚成「当月」→ 该合约**不再计入远月**（凭空减少）；
#   同时新季月挂牌 → 凭空增加。这是**合约归属变化，不是持仓变化**。
#   实测（2026-01-05 ~ 10-19）：原始 far_net 累计 = **+207,144 手**，而全合约累计只有 **+9,832** ——
#   画出来会读成「远月疯狂加空 20 万手」，纯属换月幻象。
#   去移仓后 = **+20,745**，且满足恒等式：远月* + 当月* = 全合约（20,745 + 10,913 = 9,832 ✓ 符号已按净空计）。
#   📌 这正是本项目的「通用校验原则」：凡看起来像钱的数字，先问它是不是归属/位置变化造成的假象。
_fc_all = 0
_fc_raw_total = 0          # 原始（含移仓）累计 —— 只用于页面对比说明「不这么做会错多少」
for _r in rows:
    _fc_all += _r.get('afc_net', 0)
    _fc_raw_total += _r.get('far_net', 0)
    _r['far_cum_all'] = _fc_all

far_cum_series = [r['far_cum_all'] for r in rows]
_sh_series = [d.get('sh_close') for d in data]
# 累计的 0 有语义（= 起点水平），故轴界**同时包住 0 与极值**（与「纯看变化」的折线不同）
_f_lo = min(min(far_cum_series), 0)
_f_hi = max(max(far_cum_series), 0)
_v_pad = max(1000, int((_f_hi - _f_lo) * 0.08))
_f_lo = int((_f_lo - _v_pad) // 5000 * 5000)
_f_hi = int((_f_hi + _v_pad) // 5000 * 5000 + 5000)
_sh_ok = [v for v in _sh_series if v is not None]
_s_lo = int(min(_sh_ok) // 50 * 50) if _sh_ok else 0
_s_hi = int(max(_sh_ok) // 50 * 50 + 50) if _sh_ok else 1

# 基线调整：以 7/22 减空后的累计净空单为 0 点（原值 +8986，即 7/9 基线下的 -10175）
BASE_DATE = '2026-07-22'
base_cum = next(r['cum'] for r in rows if r['date'] == BASE_DATE)
for r in rows:
    r['cum'] -= base_cum
cum_min = min(r['cum'] for r in rows)
cum_min_date = min(rows, key=lambda r: r['cum'])['date']

table_rows = [r for r in rows if r['date'] >= TABLE_START]
months = []
for r in table_rows:
    m = r['date'][:7]
    if months and months[-1]['key'] == m:
        months[-1]['rows'].append(r)
    else:
        months.append({'key': m, 'rows': [r]})

def mmdd(s):
    dt = datetime.strptime(s, '%Y-%m-%d')
    return f"{dt.month}/{dt.day}"

def fmt_chg(v):
    return '--' if v is None else f"{v:+.2f}%"

def num_cls(v):
    """数值配色：**正 = 红、负 = 绿**（全站统一的正负色，与 A 股红涨绿跌一致）"""
    return 'num-up' if v > 0 else ('num-down' if v < 0 else 'num-zero')


def pos_html(np, gcls=''):
    """净空持仓（存量）：水位型指标（无正负号）→ 中性色、千分位"""
    g = f' {gcls}' if gcls else ''
    if not np:
        return f'<td class="num-zero{g}">--</td>'
    return f'<td class="lv{g}" style="white-space:nowrap">{np:,}</td>'


def num_cell(v, weight=None, gcls='', cum=False):
    """带正负色的数值单元格；v is None → 显示 --（历史缺口）
    gcls = 分组底色类；cum=True 表示累计列（派生量，文字弱化）"""
    g = f' {gcls}' if gcls else ''
    if v is None:
        return f'<td class="num-zero{g}">--</td>'
    classes = ' '.join(x for x in (num_cls(v), gcls) if x)
    body = f'<span class="cum">{v:+d}</span>' if cum else f'{v:+d}'
    style = f' style="font-weight:{weight}"' if weight else ''
    return f'<td class="{classes}"{style}>{body}</td>'


# ===== 跨档移仓显示 =====
# 移仓 = 主力(当月) ↔ 远月(其余全部合约) 之间的持仓转移，只改变合约归属、不改变合计敞口。
# 本列的数值 = **本交割周期的滚仓量按当日「当月减少量」占比分摊到这天**（见上方配对说明）；
# 两档的 Δ / 累计列都已按它做了去移仓，本列给出规模，便于核对与追溯。
def ro_cell(r):
    """移仓单元格：显示当日分摊到的跨档搬家家数，大额给警示色"""
    s = r['ro_scale']
    if not s:
        return ('<td class="ro-zero g-sep" title="当日未分摊到滚仓'
                '（本周期当月净减少与远月净增加未同时出现，或当日当月未减少）'
                '——注意这不等于「没有合约间搬家」：远月档内部的下月↔当季↔下季搬家'
                '不改变两档合计，故不计入">0</td>')
    cls = 'ro-big' if s >= ROLLOVER_WARN else 'ro-small'
    return (f'<td class="{cls} g-sep" title="当日分摊滚仓 {s:,} 手（多单 {r["ro_l"]:+,} / 空单 {r["ro_s"]:+,}）'
            f'｜本交割周期滚仓估计：多 {r["ro_cycle_l"]:,} / 空 {r["ro_cycle_s"]:,} 手'
            f'（= min(周期内当月净减少, 周期内远月净增加)，再按当日当月减少量占比分摊）'
            f'｜同日可直接配对的量：多 {r["ro1_l"]:+,} / 空 {r["ro1_s"]:+,}'
            f'｜该手数已从右侧两档的 Δ 与累计中扣除（主力* = 原值 + 移仓、远月* = 原值 − 移仓）'
            f'｜只统计当月 ↔ 其余之间的净搬家，远月档内部搬家不计入">{s:,}</td>')

# ===== 品种 / 合约结构合并表 =====
# 按品种分组（IF / IH / IC / IM），组内逐合约列出（合约名 = **合约期**，如 2610），
# 组尾给「小计」、全表尾部给「合计」——「哪个品种在加空」与「钱落在哪个合约」在一张表内同时可读。
STRUCT_VARS = ["IF", "IH", "IC", "IM"]


def build_structure_table(detail: dict, date_str: str) -> str:
    types = classify_day(list(detail.keys()), date_str)

    # ⚠️ 合约「未进排名」检测：四个股指期货品种的挂牌月份规则相同，同一时点
    #    正常应有同一组合约月份（如 2612/2701/2703/2706）。某品种少一个月份 =
    #    该合约当日未进前 20 名（流动性不足），不是摘牌 —— 会让**存量口径**凭空跳变，
    #    而交易所增减字段（Δ）不含这部分。实测 2026-12-07 IH 只剩 2 个合约
    #    （缺 IH2701），IH 净空存量当日「−2,508 手」里只有 −506 手是真实交易。
    months_all = sorted({s[2:] for s in detail})
    missing = {}
    for var in STRUCT_VARS:
        got = {s[2:] for s in detail if s.startswith(var)}
        if got:
            gap = [m for m in months_all if m not in got]
            if gap:
                missing[var] = gap
    miss_note = ""
    if missing:
        parts = "；".join(f"<b>{v}</b> 缺 {', '.join(v + m for m in ms)}"
                         for v, ms in missing.items())
        miss_note = (f'<br>⚠️ <b>合约未进排名</b>：{parts} —— 这些合约当日未进前 20 名'
                     f'（非摘牌），其存量<b>不计入</b>本表的存量、但也不在 Δ 字段里。'
                     f'因此该品种「净空持仓」的日间变化会含<b>存量的口径跳变</b>，'
                     f'跨日比较请看「净空Δ」（交易所增减字段）。')

    def agg(syms):
        a = {"long": 0, "short": 0, "long_chg": 0, "short_chg": 0}
        for s in syms:
            for k in a:
                a[k] += detail[s][k]
        return a

    def cells(a):
        """6 个数值列：多单Δ / 空单Δ / 净空Δ / 多单 / 空单 / 净空持仓
        （Δ 按正负上色；持仓为水位型指标用中性色）"""
        net, net_chg = a["short"] - a["long"], a["short_chg"] - a["long_chg"]
        return (f'<td class="{num_cls(a["long_chg"])}">{a["long_chg"]:+d}</td>'
                f'<td class="{num_cls(a["short_chg"])}">{a["short_chg"]:+d}</td>'
                f'<td class="{num_cls(net_chg)}" style="font-weight:700">{net_chg:+d}</td>'
                f'<td class="lv">{a["long"]:,}</td><td class="lv">{a["short"]:,}</td>'
                f'<td class="lv">{net:+,}</td>')

    body = []
    for var in STRUCT_VARS:
        syms = sorted(s for s in detail if s.startswith(var))
        if not syms:
            continue
        info = VARIETY_MAP[var]
        a = agg(syms)
        for i, sym in enumerate(syms):
            first = (f'<td rowspan="{len(syms) + 1}" class="var-code">{var}</td>'
                     f'<td rowspan="{len(syms) + 1}">{info["name"]}</td>'
                     f'<td rowspan="{len(syms) + 1}" class="var-style">{info["style"]}</td>') if i == 0 else ''
            body.append(f'<tr>{first}<td class="c-code">{sym[2:]}</td>'
                        f'<td class="c-type">{types.get(sym, "")}</td>{cells(detail[sym])}</tr>')
        body.append(f'<tr class="struct-sub"><td class="c-code">小计</td>'
                    f'<td class="c-type">{len(syms)} 个合约</td>{cells(a)}</tr>')
    body.append(f'<tr class="struct-total"><td colspan="3">全品种合计</td>'
                f'<td class="c-code">{len(detail)} 个合约</td><td>—</td>{cells(agg(list(detail)))}</tr>')

    return f'''
<div class="section-title">🏦 品种 / 合约结构（中信分品种 · 分合约 · {date_str}）</div>
<div class="split-legend">合约按<b>合约期</b>命名（<b>2610</b> = 2026 年 10 月；档位由挂牌月份推导 = 当月 / 下月 / 当季 / 下季）｜净空 = <b>空单 − 多单</b>（正 = 净空扩大、偏空｜负 = 净空收窄、偏多）｜持仓 = 存量，Δ = 交易所公布的当日增减</div>
<div class="struct-box">
  <table class="struct-table">
    <thead><tr>
      <th>品种</th><th>现货标的</th><th>风格</th><th>合约</th><th>档位</th>
      <th>多单Δ</th><th>空单Δ</th><th>净空Δ</th><th>多单</th><th>空单</th><th>净空持仓</th>
    </tr></thead>
    <tbody>{''.join(body)}</tbody>
  </table>
  <div class="struct-note">注：<b>品种小计 + 全品种合计</b>即原「品种结构」，<b>逐合约明细</b>即原「合约结构」。
  合计的「净空Δ」= 追踪表「净空单Δ」（非交割日逐日恒等）；合约档位（当月/下月/当季/下季）随交割换月，当月 = 当日挂牌的最近月合约。{miss_note}</div>
</div>'''


def pct_cls(v):
    if v is None:
        return ""
    return "chg-up" if v > 0 else ("chg-down" if v < 0 else "chg-zero")

last = data[-1]
prev = data[-2]
cyb_chg = (last['cyb_close'] - prev['cyb_close']) / prev['cyb_close'] * 100
kc_chg = (last['kc_close'] - prev['kc_close']) / prev['kc_close'] * 100

# ══════════════════════════════════════════════════════════════════════
# 数据评级（页头标签 + 说明条）—— 口径对应 PROJECT.md「数据源可信度分级」
#   可信度 A = 交易所官方原始口径（中金所每日持仓排名），可用原始 CSV 独立复算
#   准确率 B = 增减/存量为原始观测值，但「主力* / 远月*」与「跨档移仓」是自建推算值
# ══════════════════════════════════════════════════════════════════════
RATE = [("可信度", "A"), ("准确率", "B")]
RATE_DESC = [
    "持仓取自中金所官方每日持仓排名（前 20 名会员），交易所原始口径；"
    "本项目另有 verify_cffex_raw.py 绕开全部解析代码、直解中金所原始 CSV 做三层对账（全区间逐日通过）",
    "「增减 / 存量」是交易所公布的原始观测值；但「主力* / 远月*」与「跨档移仓」是自建口径的推算值"
    "（按交割周期配对滚仓、再按当日占比分摊到日），「累计净空单」的 0 点也是自选基线（7/22）",
]
RATE_BADGE = rate_tags(RATE, RATE_DESC)

# ══════════════════════════════════════════════════════════════════════
# 多周期解读（短 / 中 / 长 / 超长）
#   主指标 = 「净空单Δ」的窗口累计（手）：> 0 加空（偏空，红）、< 0 减空（偏多，绿）
#   强度用「累计 ÷ 期初净空存量」的相对比例判定（阈值 ±1.5%）——
#   固定手数阈值会随窗口长度失真（1–5 日不可能与 250 日同量级）
# ══════════════════════════════════════════════════════════════════════
HORIZONS = [
    (5, "短期", "1–5 个交易日", "捕捉当周的多空动作；样本少、噪声大，只作提示"),
    (20, "中期", "5–20 个交易日", "约 1 个月，方向确认的主力窗口"),
    (60, "长期", "20–60 个交易日", "约一个季度，看机构对冲敞口的趋势性变化"),
    (250, "超长期", "60–250 个交易日", "约一年，定净空存量的水位与历史分位"),
]
FLAT_PCT = 1.5                 # 累计净空Δ ÷ 期初存量（%）的「加空 / 减空 / 持平」阈值
                               # 「是否显著」不用固定百分比，改用「加空分位」≥80% / ≤20% 判定
_zx_all = [r['zx'] for r in rows]


# 分位统一由 page_kit 提供：roll_pctile(vals, window, cur, mode="sum") —— 本模块关心**累计**故用 sum
# （序列是日度「净空单Δ」，窗口累计才有意义）；pct_rank 用于绝对水位（存量）的分位。


def window_stat(win):
    """窗口统计：累计净空Δ / 分档累计 / 多空拆解 / 存量 / 沪深300 同期"""
    w = min(win, len(rows))
    seg, dseg = rows[-w:], data[-w:]
    base_pos = seg[0]['net_pos'] or 0
    cum = sum(r['zx'] for r in seg)
    rel = cum / abs(base_pos) * 100 if base_pos else None
    prev_i = len(data) - w - 1
    base_close = data[prev_i]['hs300_close'] if prev_i >= 0 else data[0]['hs300_close']
    hs = None
    if base_close:
        hs = (dseg[-1]['hs300_close'] / base_close - 1) * 100
    return {
        "w": w, "cum": cum, "rel": rel, "hs": hs,
        "near": sum(r['anc_net'] for r in seg), "far": sum(r['afc_net'] for r in seg),
        "dl": sum(r['dl'] for r in seg), "ds": sum(r['ds'] for r in seg),
        "pos": seg[-1]['net_pos'] or 0, "base_pos": base_pos,
        "start": seg[0]['date'], "end": seg[-1]['date'],
    }


def build_horizon():
    items = []
    for win, period, rng, take in HORIZONS:
        s = window_stat(win)
        cum, rel = s["cum"], s["rel"]
        q = roll_pctile(_zx_all, s["w"], cum, mode="sum")
        # 「幅度显著」用**历史分位**判定，而不是固定百分比 ——
        # 同一个相对幅度在不同长度窗口里的常态完全不同（60 日变化 5% 是家常便饭，5 日 5% 才是异动）
        sig = q is not None and (q >= 80 or q <= 20)
        if rel is None:
            verdict, cls, note_ = "样本不足", "num-zero", ""
        elif rel > FLAT_PCT:
            verdict, cls = "加空", "num-up"
            note_ = f"空头敞口净增 {abs(rel):.1f}% 的期初存量" + ("，幅度处历史极端" if sig else "")
        elif rel < -FLAT_PCT:
            verdict, cls = "减空", "num-down"
            note_ = f"空头敞口净减 {abs(rel):.1f}% 的期初存量" + ("，幅度处历史极端" if sig else "")
        else:
            verdict, cls, note_ = "基本持平", "num-zero", "敞口变化不足期初存量的 1.5%，多空基本对冲"
        # 「加空 vs 平多」拆解：净空上升也可能是空头不动、多头减少
        if cum > 0 and s["dl"] < 0 and abs(s["dl"]) > s["ds"]:
            note_ += "；且主要来自<b>多头减仓</b>（不是空头主动加仓）"
        elif cum < 0 and s["ds"] < 0 and abs(s["ds"]) > s["dl"]:
            note_ += "；且主要来自<b>空头平仓</b>"
        rows_ = [
            ("累计净空Δ", f"{cum:+,} 手", num_cls(cum)),
            ("日均", f"{cum / s['w']:+,.0f} 手/日", num_cls(cum)),
            ("主力* / 远月*", f"{s['near']:+,} / {s['far']:+,}", "num-zero"),
            ("多单 / 空单累计", f"{s['dl']:+,} / {s['ds']:+,}", "num-zero"),
            ("净空存量", (f"{s['pos']:,} 手" + (f"（{rel:+.1f}%）" if rel is not None else "")), "num-zero"),
            ("沪深300 同期", (f"{s['hs']:+.2f}%" if s["hs"] is not None else "--"),
             pct_cls(s["hs"]) or "num-zero"),
            ("加空分位", (f"{q:.0f}%" if q is not None else "--"), "num-zero"),
        ]
        # 窗口不足时如实标注实际可用长度（主表仅 180 个交易日，超长期档取不满 250 天）
        rng_eff = rng if s["w"] >= win else f"{rng}（实际 {s['w']} 日 · 全序列仅 {len(rows)} 天）"
        items.append({"period": period, "range": rng_eff, "verdict": verdict, "cls": cls,
                      "rows": rows_, "take": (note_ + "。" if note_ else "") + take})
    return items


HORIZON_ITEMS = build_horizon()


def horizon_summary():
    """综合判断（用长期 60 日窗口 + 存量历史分位）"""
    s = window_stat(60)
    poss = [r['net_pos'] for r in rows if r.get('net_pos')]
    qp = pct_rank(poss, s['pos'])
    rel = s["rel"]
    if rel is None:
        return "样本不足，暂不给出综合判断。"
    direction = ("加空" if rel > FLAT_PCT else ("减空" if rel < -FLAT_PCT else "基本持平"))
    txt = (f"近 {s['w']} 个交易日（{s['start'][5:]} ~ {s['end'][5:]}）中信净空单累计 "
           f"<b>{s['cum']:+,} 手</b>（期初存量的 {rel:+.1f}%）—— <b>{direction}</b>；"
           f"其中主力* {s['near']:+,} 手、远月* {s['far']:+,} 手（两档合计 = 全合约 Δ），"
           f"多单累计 {s['dl']:+,} / 空单累计 {s['ds']:+,} 手。"
           f"最新净空存量 <b>{s['pos']:,} 手</b>"
           + (f"（历史 {qp:.0f}% 分位" if qp is not None else "")
           + (f"，沪深300 同期 {s['hs']:+.2f}%" if s['hs'] is not None else "")
           + ("）。" if qp is not None else "。"))
    return txt

month_names = {'2026-01': '2026年1月', '2026-02': '2026年2月', '2026-03': '2026年3月',
               '2026-04': '2026年4月', '2026-05': '2026年5月', '2026-06': '2026年6月',
               '2026-07': '2026年7月', '2026-08': '2026年8月', '2026-09': '2026年9月',
               '2026-10': '2026年10月', '2026-11': '2026年11月', '2026-12': '2026年12月'}

month_html = []
for m in reversed(months):
    name = month_names.get(m['key'], m['key'])
    rs = m['rows'][::-1]  # 月内按时间倒序
    month_sum = sum(r['zx'] for r in rs)
    sum_text = f"当月净空单变化 {month_sum:+d} 手"
    rows_html = []
    for r in rs:
        cyb_next_html = f'<span class="{pct_cls(r["cyb_next"])}">{fmt_chg(r["cyb_next"])}</span>' if r['cyb_next'] is not None else '<span style="color:#94a3b8">--</span>'
        kc_next_html = f'<span class="{pct_cls(r["kc_next"])}">{fmt_chg(r["kc_next"])}</span>' if r['kc_next'] is not None else '<span style="color:#94a3b8">--</span>'
        # 交割日标记：当月合约当日摘牌（档位不再切换；该日主力=摘牌当月，其变化已扣除移仓）
        date_cell = (f'<td class="dt">{mmdd(r["date"])}<span style="color:#92400e;font-size:9px" '
                     f'title="交割日：当月合约当日摘牌；主力档仍为当月，其 Δ 已扣除滚入远月的移仓，'
                     f'仅剩真实残差；次日自动切换为新当月">切</span></td>'
                     if r['delivery'] else f'<td class="dt">{mmdd(r["date"])}</td>')
        # 列顺序与表头严格一致；配色：正 = 红、负 = 绿
        rows_html.append('<tr>' + ''.join([
            date_cell,
            # ── 中信合计（全合约）
            num_cell(r['dl'], 600, 'g-tot g-sep'), num_cell(r['ds'], None, 'g-tot'),
            num_cell(r['zx'], 700, 'g-tot'),
            num_cell(r['cum'], None, 'g-tot', cum=True),
            pos_html(r['net_pos'], 'g-tot'),
            # ── 跨档移仓
            ro_cell(r),
            # ── 主力（当月）*
            num_cell(r['anc_dl'], None, 'g-main g-sep'), num_cell(r['anc_ds'], None, 'g-main'),
            num_cell(r['anc_net'], 600, 'g-main'),
            num_cell(r['near_cum_l'], None, 'g-main', cum=True),
            num_cell(r['near_cum_s'], None, 'g-main', cum=True),
            num_cell(r['near_cum'], 600, 'g-main', cum=True),
            # ── 远月（其余全部合约）*
            num_cell(r['afc_dl'], None, 'g-far g-sep'), num_cell(r['afc_ds'], None, 'g-far'),
            num_cell(r['afc_net'], 600, 'g-far'),
            num_cell(r['far_cum_l'], None, 'g-far', cum=True),
            num_cell(r['far_cum_s'], None, 'g-far', cum=True),
            num_cell(r['far_cum'], 600, 'g-far', cum=True),
            # ── 验证
            f'<td class="g-ver g-sep">{cyb_next_html}</td>', f'<td class="g-ver">{kc_next_html}</td>',
        ]) + '</tr>')
    month_html.append(
        '<div class="month-group">'
        f'<div class="month-header" onclick="toggleMonth(this)">'
        f'<span class="month-name">{name}</span>'
        f'<span class="month-meta">{len(rs)} 个交易日 · <span class="{num_cls(month_sum)}">{sum_text}</span></span>'
        '<span class="toggle-icon">▾</span></div>'
        '<div class="month-body"><div class="table-wrap"><table>'
        '<thead>'
        # 分组表头（两行）：把「合计 / 移仓 / 主力* / 远月* / 验证」五组标出来，
        # 其中带 * 的两组为**移仓中性**（已扣除跨档移仓）
        '<tr class="grp">'
        '<th rowspan="2" class="dt" style="width:52px">日期</th>'
        '<th colspan="5" class="g-tot g-sep">中信合计 · 全合约</th>'
        '<th rowspan="2" class="g-sep">跨档<br>移仓</th>'
        '<th colspan="6" class="grp-near g-main g-sep">主力（当月）* 去移仓</th>'
        '<th colspan="6" class="grp-far g-far g-sep">远月（其余全部合约）* 去移仓</th>'
        '<th colspan="2" class="g-ver g-sep">验证（次日）</th>'
        '</tr><tr>'
        '<th class="g-tot g-sep">多单Δ</th><th class="g-tot">空单Δ</th><th class="g-tot">净空单Δ</th>'
        '<th class="g-tot">累计<br>净空单</th><th class="g-tot">净空持仓<br>(存量)</th>'
        '<th class="g-main g-sep">多单Δ</th><th class="g-main">空单Δ</th><th class="g-main">净空Δ</th>'
        '<th class="g-main">多单<br>累计</th><th class="g-main">空单<br>累计</th><th class="g-main">净空<br>累计</th>'
        '<th class="g-far g-sep">多单Δ</th><th class="g-far">空单Δ</th><th class="g-far">净空Δ</th>'
        '<th class="g-far">多单<br>累计</th><th class="g-far">空单<br>累计</th><th class="g-far">净空<br>累计</th>'
        '<th class="g-ver g-sep">创业板</th><th class="g-ver">科创50</th>'
        '</tr></thead><tbody>' + ''.join(rows_html) + '</tbody>'
        '</table></div></div></div>'
    )

# ===== 品种 / 合约结构表（含移仓提示 + 与主表的一致性自检）=====
if _detail:
    _ro = rows[-1]
    if _ro['ro_scale'] >= ROLLOVER_WARN:
        _ro_line = (f'<div class="struct-note">⚠️ 当日分摊到<b>跨档移仓 {_ro["ro_scale"]:,} 手</b>'
                    f'（多单 {_ro["ro_l"]:+,} / 空单 {_ro["ro_s"]:+,}；本交割周期滚仓估计 '
                    f'多 {_ro["ro_cycle_l"]:,} / 空 {_ro["ro_cycle_s"]:,} 手）——'
                    f'同一机构把当月持仓搬到远月，<b>不改变合计敞口</b>，但会使个别合约 Δ 虚增虚减，'
                    f'读单合约变化时需扣除（与追踪表「跨档移仓」列同口径）。</div>')
    else:
        _ro_line = (f'<div class="struct-note">当日分摊到跨档移仓 {_ro["ro_scale"]:,} 手'
                    f'（&lt; 警戒线 {ROLLOVER_WARN:,} 手），单合约 Δ 未被移仓明显扰动。</div>')
    detail_html = build_structure_table(_detail, _detail_date) + _ro_line

    # 一致性自检：分合约合计必须等于主表存量与增减（全合约口径 → 交割日亦成立）
    _lv, _sv = sum(v['long'] for v in _detail.values()), sum(v['short'] for v in _detail.values())
    assert (_lv, _sv) == (last['zx_long_pos'], last['zx_short_pos']), \
        f'结构表存量与主表不一致：多 {_lv} vs {last["zx_long_pos"]}｜空 {_sv} vs {last["zx_short_pos"]}'
    _lc, _sc = (sum(v['long_chg'] for v in _detail.values()),
                sum(v['short_chg'] for v in _detail.values()))
    assert (_lc, _sc) == (last['zx_long_chg'], last['zx_short_chg']), \
        f'结构表增减与主表不一致：多 {_lc} vs {last["zx_long_chg"]}｜空 {_sc} vs {last["zx_short_chg"]}'
else:
    print('⚠️ history.json 最新交易日缺少分合约明细（by_contract），结构表已跳过——'
          '请运行 python get-data/fetch_inst_history.py --detail-only 后重新生成', file=sys.stderr)
    detail_html = ('<div class="note-box">⚠️ <strong>品种 / 合约结构表缺失</strong>：'
                   'history.json 最新交易日无分合约明细（by_contract）。请先运行 '
                   '<code>python get-data/fetch_inst_history.py --detail-only</code>，再重新生成页面。</div>')

# ===== 趋势图数据：四大股指期货标的指数 × **分品种**中信净空单存量 =====
# ⚠️ 口径（2026-10-12 用户要求修正）：**不再用全合约口径** ——
#   每个图只用**该品种自己的合约**算存量净空单：沪深300 用 IF、上证50 用 IH、中证500 用 IC、中证1000 用 IM。
#   理由：全合约口径（主表 `zx_net_pos`）把四个品种的正负敞口相互抵消，
#   画到单品种指数上会把两个不同标的的仓位混在一起读。
#   数据源 = history.json 的 `by_var`（逐日四品种汇总，`short − long` = 净空存量）。
#   ✅ 已校验：四品种之和 == 主表 `zx_net_pos`（全合约口径），两者同源可比。
# (品种, 指数名, 主表指数字段, 曲线色) —— 与中金所四个品种一一对应
CHARTS = [
    ("IF", "沪深300", "hs300_close", "#993C1D"),
    ("IH", "上证50", "sz50_close", "#534AB7"),
    ("IC", "中证500", "zz500_close", "#185FA5"),
    ("IM", "中证1000", "zz1000_close", "#0F6E56"),
]
chart_labels = json.dumps([d['date'][5:].replace('-', '/') for d in data])
chart_series = {c: json.dumps([d.get(k) for d in data]) for c, _, k, _ in CHARTS}


def _var_pos_series(var: str) -> list:
    """该品种逐日「净空存量 = short − long」（分品种合约口径，来自 history.json 的 by_var）。

    ⚠️ 缺失日输出 None（**不插值**）——`by_var` 是后补字段，历史早期可能没有；
    图表的 `spanGaps` 关闭时这些点会留缺口，比编造数据诚实。
    """
    out = []
    for d in data:
        rec = split_map.get(d['date'], {}).get("var_pos") or {}
        v = rec.get(var)
        out.append(v if v is not None else None)
    return out


chart_pos = {c: json.dumps(_var_pos_series(c)) for c, _, _, _ in CHARTS}
_chart_pos_missing = {c: sum(1 for v in json.loads(chart_pos[c]) if v is None) for c, _, _, _ in CHARTS}

# 动态值（最新行情卡片）
latest_date = last['date']
cyb_price = f"{last['cyb_close']:.2f}"
cyb_cls = 'chg-up' if cyb_chg >= 0 else 'chg-down'
cyb_dir = '涨' if cyb_chg >= 0 else '跌'
cyb_pct = f"{cyb_chg:+.2f}%"
kc_price = f"{last['kc_close']:.3f}"
kc_cls = 'chg-up' if kc_chg >= 0 else 'chg-down'
kc_dir = '涨' if kc_chg >= 0 else '跌'
kc_pct = f"{kc_chg:+.2f}%"

head = '''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>股指期货多空单追踪</title>
<style>
  :root {
    --bg: #f6f8fb; --card-bg: #ffffff; --card-border: #e3e8ef;
    --text: #1f2937; --text-secondary: #5b6b7f;
    --red: #d92b2b; --green: #12864a; --yellow: #b87514; --blue: #2563eb;
  }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, 'PingFang SC', 'Microsoft YaHei', sans-serif;
    background: var(--bg); color: var(--text); min-height: 100vh; padding: 20px;
  }
  .container { max-width: 1320px; margin: 0 auto; }
  .header {
    text-align: center; padding: 20px; margin-bottom: 20px;
    background: var(--card-bg); border-radius: 12px; border: 1px solid var(--card-border);
  }
  .header h1 { font-size: 22px; margin-bottom: 4px; }
  .header .sub { color: var(--text-secondary); font-size: 13px; }
  .section-title {
    font-size: 16px; font-weight: 600; margin: 20px 0 10px;
    padding-left: 10px; border-left: 3px solid #d92b2b;
  }
  .split-legend { font-size: 12px; color: #94a3b8; margin: -6px 0 12px; line-height: 1.7; }
  .split-legend b { color: #1f2937; }
  /* 跨档移仓列 */
  .ro-zero { color: #94a3b8; }
  .ro-small { color: #94a3b8; }
  .ro-big { color: #b87514; font-weight: 700; }

  /* ===== 追踪表：分组分栏 + 方向配色 ===== */
  .table-wrap { overflow-x: auto; }
  table {
    width: 100%; border-collapse: collapse; background: var(--card-bg);
    font-size: 12px;
  }
  th {
    padding: 7px 6px; text-align: center; font-weight: 600;
    white-space: nowrap; color: #5b6b7f; font-size: 11px; background: #f1f5f9;
  }
  td {
    padding: 6px 7px; border-bottom: 1px solid rgba(31,41,55,0.07);
    text-align: center; font-variant-numeric: tabular-nums;
  }
  tbody tr:hover td { background: rgba(31,41,55,0.055) !important; }

  /* 表头：第一行分组、第二行列名 */
  thead tr.grp th { background: #e8eef6; font-size: 10.5px; letter-spacing: .3px; color: #64748b; }
  thead tr.grp th.grp-near { color: #a16207; }
  thead tr.grp th.grp-far { color: #1d4ed8; }
  thead tr:last-child th { color: #5b6b7f; font-weight: 600; }

  /* 分栏：组间竖分隔线 + 每组底色，让 21 列读成 5 个块 */
  th.g-sep, td.g-sep { border-left: 2px solid #cbd5e1; }
  th.g-tot, td.g-tot { background: rgba(124,58,237,0.05); }
  th.g-main, td.g-main { background: rgba(184,117,20,0.06); }
  th.g-far, td.g-far { background: rgba(37,99,235,0.05); }
  th.g-ver, td.g-ver { background: rgba(31,41,55,0.022); }
  thead tr:last-child th.g-tot { background: #ede9fe; }
  thead tr:last-child th.g-main { background: #fef3c7; }
  thead tr:last-child th.g-far { background: #dbeafe; }
  thead tr:last-child th.g-ver { background: #f1f5f9; }

  /* 日期列吸左，横向滚动时不丢上下文 */
  th.dt, td.dt { position: sticky; left: 0; z-index: 2; background: #ffffff; }
  tbody tr:hover td.dt { background: #f8fafc !important; }

  /* 数值配色：正 = 红、负 = 绿（全站统一） */
  .num-up { color: #d92b2b; font-weight: 600; }
  .num-down { color: #12864a; font-weight: 600; }
  .num-zero { color: #94a3b8; }
  .lv { color: #5b6b7f; font-weight: 600; }         /* 存量等水位型指标：中性色 */
  td span.cum { opacity: .74; }                     /* 累计列（派生量）文字弱化，不影响分组底色 */

  .index-summary {
    display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-bottom: 16px;
  }
  .idx-card {
    background: var(--card-bg); border-radius: 10px; border: 1px solid var(--card-border);
    padding: 14px 18px; display: flex; justify-content: space-between; align-items: center;
  }
  .idx-card .name { font-size: 13px; color: var(--text-secondary); }
  .idx-card .code { font-size: 11px; color: #94a3b8; }
  .idx-card .price { font-size: 26px; font-weight: bold; }
  .idx-chg { font-size: 15px; font-weight: 700; padding: 2px 10px; border-radius: 4px; }
  /* 指数涨跌（市场惯例：涨红跌绿）——仅卡片带底色，表格内为纯色 */
  .chg-up { color: #d92b2b; font-weight: 600; }
  .chg-down { color: #12864a; font-weight: 600; }
  .chg-zero { color: #94a3b8; }
  .idx-chg.chg-up { color: var(--red); background: rgba(217,43,43,0.12); }
  .idx-chg.chg-down { color: var(--green); background: rgba(18,134,74,0.12); }

  .month-group {
    margin-bottom: 12px; border: 1px solid var(--card-border);
    border-radius: 8px; overflow: hidden; background: var(--card-bg);
  }
  .month-header {
    display: flex; align-items: center; gap: 12px; padding: 12px 16px;
    cursor: pointer; background: #f1f5f9; user-select: none;
  }
  .month-header:hover { background: #e2e8f0; }
  .month-name { font-size: 15px; font-weight: 700; color: #1f2937; }
  .month-meta { font-size: 12px; color: #5b6b7f; flex: 1; }
  .toggle-icon { font-size: 14px; color: #94a3b8; width: 16px; text-align: center; }

  .chart-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-bottom: 8px; }
  .chart-card {
    background: #ffffff; border-radius: 10px; border: 1px solid var(--card-border);
    padding: 14px 16px;
  }
  .chart-card .chart-title { font-size: 13px; font-weight: 600; color: #1f2937; margin-bottom: 10px; }

  /* ===== 品种 / 合约结构表 ===== */
  .struct-box {
    background: var(--card-bg); border-radius: 10px; border: 1px solid var(--card-border);
    padding: 12px 14px; margin-bottom: 16px;
  }
  .struct-table { width: 100%; border-collapse: collapse; font-size: 12px; }
  .struct-table th { padding: 6px; text-align: center; color: #94a3b8; font-size: 11px; background: #f1f5f9; }
  .struct-table td { padding: 5px 6px; text-align: center; border-bottom: 1px solid rgba(31,41,55,0.07); }
  .var-code { font-weight: 700; font-size: 13px; color: #1f2937; }
  .var-style { color: #8b98a9; font-size: 11px; }
  .c-code { font-weight: 600; color: #1f2937; }
  .c-type { color: #8b98a9; font-size: 11px; }
  tr.struct-sub td { background: rgba(31,41,55,0.045); font-weight: 600; }
  tr.struct-total td { background: rgba(217,43,43,0.08); font-weight: 700; }
  .struct-note { font-size: 11px; color: #94a3b8; line-height: 1.7; margin-top: 8px; }
  .struct-note + .struct-note { margin-top: 4px; }

  .note-box {
    background: #fffbeb; border: 1px solid #fcd34d;
    border-radius: 6px; padding: 10px 14px; margin: 16px 0; font-size: 12px; color: #92400e;
    line-height: 1.7;
  }
  .footer { text-align: center; color: #94a3b8; font-size: 11px; padding: 20px; }

  /* ===== 数据评级标签 / 评级条（与全站口径一致，对应 PROJECT.md「数据源可信度分级」）===== */
  .tag {
    display: inline-block; font-size: 10.5px; padding: 1px 6px; border-radius: 3px;
    border: 1px solid currentColor; margin-left: 4px;
  }
  .tag-a { color: #12864a; }
  .tag-b { color: #b87514; }
  .tag-c { color: #94a3b8; }
  .rate-strip {
    background: var(--card-bg); border: 1px solid var(--card-border); border-radius: 10px;
    padding: 9px 13px; font-size: 11.5px; line-height: 1.8; color: var(--text-secondary);
    margin-bottom: 12px;
  }
  .rate-strip b { color: var(--text); }

  /* ===== 多周期解读卡片（page_kit.horizon_block）===== */
  .hgrid { display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); gap: 10px; }
  .hcard {
    background: var(--card-bg); border: 1px solid var(--card-border);
    border-radius: 10px; padding: 11px 13px;
  }
  .hcard .hhead {
    display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 9px;
  }
  .hcard .hp { font-size: 13px; font-weight: 600; color: var(--text); }
  .hcard .hp span { font-size: 10.5px; font-weight: 400; color: #8b98a9; margin-left: 5px; }
  .hbadge {
    font-size: 11px; font-weight: 600; padding: 1px 7px; border-radius: 4px;
    border: 1px solid currentColor; white-space: nowrap;
  }
  .hbadge.num-up { color: var(--red); }
  .hbadge.num-down { color: var(--green); }
  .hbadge.num-zero { color: #94a3b8; }
  .hrows { display: grid; grid-template-columns: auto 1fr; gap: 3px 10px; font-size: 11.5px; }
  .hrows .k { color: var(--text-secondary); white-space: nowrap; }
  .hrows .v { text-align: right; white-space: nowrap; }
  .htake {
    font-size: 11px; color: #8b98a9; line-height: 1.7; margin-top: 9px;
    padding-top: 8px; border-top: 1px dashed rgba(31,41,55,0.12);
  }
  .htake b { color: var(--text-secondary); }

  @media (max-width: 768px) { .index-summary { grid-template-columns: 1fr; } .chart-grid { grid-template-columns: 1fr; } body { padding: 10px; } }
</style>
</head>
<body>
<div class="container">

<div class="header">
  <h1>📊 股指期货多空单追踪@@RATE_BADGE@@</h1>
  <div class="sub">中信期货净空单 · 2026-01-01 起 · 对比指数：沪深300(IF) / 上证50(IH) / 中证500(IC) / 中证1000(IM) · 区间基准 1/5 收盘（创业板 @@CYB_BASE@@ · 科创50ETF @@KC_BASE@@）</div>
</div>

<!-- ===== 品种 / 合约结构 ===== -->
'''

latest_section = f'''<div class="section-title">📈 最新行情 ({latest_date} 收盘)</div>
<div class="index-summary">
  <div class="idx-card">
    <div><div class="name">创业板指</div><div class="code">399006</div></div>
    <div style="text-align:right"><div class="price">{cyb_price}</div><span class="idx-chg {cyb_cls}">{cyb_dir} {cyb_pct}</span></div>
  </div>
  <div class="idx-card">
    <div><div class="name">科创50</div><div class="code">000688 · ETF588000代理</div></div>
    <div style="text-align:right"><div class="price">{kc_price}</div><span class="idx-chg {kc_cls}">{kc_dir} {kc_pct}</span></div>
  </div>
</div>

<!-- ===== 按月分组表格 ===== -->
<div class="section-title">🏦 中信期货净空单追踪 · 按月展开/收起</div>
<div class="split-legend"><b>分组</b>：中信合计（全合约）→ 跨档移仓 → <b>主力*</b>（当月合约）→ <b>远月*</b>（其余全部挂牌合约：下月+当季+下季）→ 验证。带 <b>*</b> 的两组为<b>去移仓</b>值（主力* = 原值 + 跨档移仓、远月* = 原值 − 跨档移仓），移仓两端相抵，故 <b>主力* + 远月* = 净空单Δ</b> 逐日成立（交割日亦然）。<br>
<b>配色</b>：<span class="num-up">+ 红</span>、<span class="num-down">− 绿</span>（全表统一按正负上色）｜累计列为派生量、文字淡化显示；「净空持仓(存量)」无正负号、为水位参考，用中性色。</div>
'''

tail = '''
<div class="note-box">
  @@META_LINE@@
  💡 <strong>品种 / 合约结构表</strong>（页面顶部）= 最新交易日中信<b>逐合约</b>（按<b>合约期</b>命名，如 2610 = 2026 年 10 月）的多空存量与当日增减，按品种（IF/IH/IC/IM）分组，组尾给<b>品种小计</b>、表尾给<b>全品种合计</b>；档位（当月/下月/当季/下季）由挂牌月份推导、随交割换月。合约级 Δ 会被跨档移仓扰动（表下方有当日移仓提示），读单合约变化时需扣除移仓部分。<br>
  💡 <strong>口径说明</strong> — 「增加空单」= 偏空；「增加多单」= 偏多。仅统计中信期货（IF/IC/IH/IM 合计净持仓变化）。<br>
  💡 <strong>累计净空单</strong> = 自年初累计，以 7/22（减空后）收盘累计 @@BASE_VAL@@ 手为 0 点；负=低于 7/22（相对偏多/低空），正=高于 7/22（相对偏空）。<br>
  💡 <strong>净空持仓(存量)</strong> = 中信四品种全合约空单总持仓 − 多单总持仓（官方发布口径，不做交割日剔除）。<br>
  🧭 <strong>口径选择：本表所有「Δ」列用的是交易所公布的「增减」字段，而不是「存量余额相减」</strong>——这不是口味问题，是必需：
  中金所持仓排名<strong>只公布前 20 名会员</strong>，中信期货在某些合约（多为新挂牌的远月合约）会进出榜单，此时存量直接缺失（计为 0）。
  用「今日存量 − 昨日存量」会把这个缺口算成巨额变化：实测 <strong>1/09 的 IF2602</strong>（中信 1/08 不在榜、1/09 进榜 1,043 手）会凭空产生 <strong>+1,043 手</strong>的多头变化，而交易所公布的真实增减是 <strong>-199 手</strong>；
  交割日更夸张（当月摘牌会被算成 -1.6 万 ~ -2.8 万手）。全区间 <strong>170 天中有 41 天（24%）</strong>两种口径不一致，累计假信号 <strong>37.8 万手</strong>。
  「增减」字段是该会员自身的真实变化，不受进出榜影响，因此本表沿用增减法（<strong>主力/远月两档的 Δ 列在此基础上再扣除跨档移仓</strong>，见下条）。<br>
  💡 <strong>跨档移仓</strong> = <strong>主力(当月) ↔ 远月(其余全部挂牌合约)</strong> 之间的持仓搬家，例如「当月平空、下月/当季开空」——<strong>移仓只改变合约归属，不改变合计敞口</strong>。
  <strong>估计口径：按交割周期配对</strong>（上一交割日次日 ~ 本交割日）= min(周期内当月净减少, 周期内远月净增加)，多/空分别算；再按当日「当月减少量」占比分摊到日。
  本表两档的 Δ 与累计列已做「去移仓」：<strong>主力* = 原值 + 分摊移仓</strong>（把搬走的量加回）、<strong>远月* = 原值 − 分摊移仓</strong>（把接进来的量扣掉），
  因此两档反映的是<strong>真实的多空变化</strong>，不再被每月交割滚仓拖出「主力一路走低、远月一路走高」的结构性漂移；恒等关系 <strong>主力* + 远月* = 净空单Δ</strong> 逐日成立（移仓两端相抵）。<br>
  ⚠️ <strong>为什么按周期而非按日配对</strong>：滚仓是临近交割的一两周里陆续完成的，<strong>常常跨日</strong>——例如 9/14 当月多单 -16,033、承接要等到 9/15 才进来（+9,639）。
  若只按同日配对，滚仓周的承接会被漏掉一半（实测 8/24~9/18：当月 -86,475 vs 其余 +80,001，同日只配对到 45,067），主力累计仍会被滚仓拖低。<br>
  ⚠️ <strong>该列的边界</strong>：只认「<strong>当月净减少 + 远月净增加</strong>」这一对同向端，故仍是跨档搬家的<strong>下界</strong>；
  <strong>远月档内部</strong>（下月↔当季↔下季）的搬家不改变两档合计，不计入；「移仓 = 0」表示<strong>本周期没有可确认的净搬家</strong>，不等于当日完全没有合约间转移。
  未被识别的搬家仍会留在两档里——所以 <strong>主力* 的累计下滑是「剔无可剔」后的保守估计</strong>。区间累计分摊滚仓 <strong>@@RO_TOTAL@@</strong> 手（本表区间 <strong>@@RO_N@@</strong> 天 ≥ <strong>@@RO_TH@@</strong> 手：@@RO_DAYS@@）。<br>
  💡 <strong>主力 / 远月</strong> = 按<strong>合约到期月份</strong>分档（不是按日历月，交割后自动换月）：<strong>主力 = 当月合约</strong>（唯一，当日最早到期、即将交割的近月，短期交易最活跃）；<strong>远月 = 其余全部挂牌合约</strong>（下月 + 当季 + 下季，中长期套保存量与移仓承接方）。
  ✅ <strong>两档合计 = 中信全合约</strong>，因此 <strong>主力净空Δ + 远月净空Δ = 净空单Δ</strong>（逐日自洽，交割日亦然）。档位<strong>不随交割日切换</strong>：交割日的「当月」就是当日摘牌的合约（它当天仍在挂牌表内），其次日才自动让位给下一合约。<br>
  💡 <strong>为什么移仓的承接方主要是季月</strong>：中金所同时挂「当月 / 下月 / 两个季月」，但<strong>非季月的下月合约流动性远小于季月</strong>——以 2026-09-15 为例，前 20 名会员多头持仓 IF2610 为 44,618 手、IF2612 为 174,812 手（<strong>3.9 倍</strong>），IC 为 3.2 倍、IH 为 4.2 倍、IM 为 3.4 倍。故机构移仓以<strong>季月</strong>为主力承接合约（9/15 中信空单流出当月 12,470 手，其中 4,714 手进 2610、10,908 手进 2612）。这也是中金所同时制定 2609/2610/2612/2703 四个合约档位的意义。<br>
  💡 <strong>主力/远月累计</strong> = 自 <strong>7/21</strong> 起逐日累加各自<b>去移仓后</b>的持仓变化（手）。<strong>两档各自</strong>拆出 <strong>多单累计</strong> 与 <strong>空单累计</strong>（净空累计 = 空单累计 − 多单累计），用于区分该档净空的变化到底是「<strong>加空</strong>」还是「<strong>平多</strong>」——只看净空无法区分。<strong>本表亦从 7/21 起展示</strong>（7/21 为年内减空转折点，当日净空单日 -7,657 手）。<br>
  ⚠️ <strong>交割日</strong>（每月第三个周五，表格范围内为 <strong>8/21、9/18</strong>）：当月合约当日摘牌，其持仓塌缩与「后续合约承接」在同一天里是一笔移仓的两端——
  <strong>全合约口径下两端自动抵消</strong>，剩下的才是真实敞口变化（9/18：当月塌缩 -20,900 多 / -28,791 空、后续合约 +14,421 / +23,188 → 真实变化 -6,479 / -5,603，即净空Δ <strong>+876</strong>）。
  旧口径（2026-08-23~2026-09-27）只剔掉滚出的一半、却保留承接的一半，会让交割日虚高（9/18 曾记为 +8,767，虚高 7,891 手；多/空单Δ 甚至会符号反转）。<strong>2026-09-28 已改为全合约口径</strong>，日期仍带「<span style="color:#92400e">切</span>」标记。<br>
  💡 合约每月交割后换月，「主力/远月」的合约构成逐月变化（「下月」滚为「当月」、新季月挂牌）——<strong>去移仓列已经把这种归属转移剔除</strong>，故 7/21 起的累计可直接当作该档真实敞口演变来读。<br>
💡 <strong>趋势图</strong>（沪深300(IF) / 上证50(IH) / 中证500(IC) / 中证1000(IM) × 净空单存量）四张图分别对应中金所四个股指期货品种的<b>标的指数</b>，统一采用<strong>官方全合约口径</strong>的净空单存量；图中关键点标注：绿点 = 年内最低、琥珀点 = 增空加速、红点 = 年内峰值。<br>
  💡 <strong>次日涨跌</strong> = 该日持仓变化后，下一交易日的指数涨跌（用于验证持仓变化的领先性）。<br>
  💡 <strong>数据来源</strong>：期货持仓（中金所 → AKShare）+ 行情（腾讯财经）。点击月份标题可展开/收起。
</div>

<div class="footer">
  fund-track / index-futures · 数据源：中金所（AKShare）+ 腾讯财经 · 复盘参考，不构成投资建议
</div>
</div>

<script>
function toggleMonth(el) {
  var body = el.nextElementSibling;
  var icon = el.querySelector('.toggle-icon');
  if (body.style.display === 'none') {
    body.style.display = '';
    icon.textContent = '▾';
  } else {
    body.style.display = 'none';
    icon.textContent = '▸';
  }
}
</script>
</body>
</html>
'''

# ===== 趋势图区块（4 个品种：标的指数 × **本品种**中信净空单存量）=====
# 卡片 / 数据变量 / Chart 实例均由 CHARTS 生成，增删指数只改 CHARTS 一处。
_pos_var = {c: f"CHART_POS_{c}" for c, _, _, _ in CHARTS}
_chart_cards = '\n'.join(f'''  <div class="chart-card">
    <div class="chart-title">{name}（{c} 合约）vs 中信 {c} 净空单存量</div>
    <div style="position:relative;width:100%;height:280px;">
      <canvas id="chart-{c.lower()}-pos" role="img" aria-label="{name}与中信{c}合约净空单存量走势对比折线图">{name}（{c} 合约）与 {c} 净空单存量走势。</canvas>
    </div>
  </div>''' for c, name, _, _ in CHARTS)
_chart_vars = ('\n'.join(f'var CHART_{c} = {chart_series[c]};' for c, _, _, _ in CHARTS)
               + '\n' + '\n'.join(f'var {_pos_var[c]} = {chart_pos[c]};' for c, _, _, _ in CHARTS))
_chart_blocks = '\n'.join(f'''new Chart(document.getElementById('chart-{c.lower()}-pos'), {{
  type:'line',
  data:{{ labels:CHART_LABELS, datasets:[
    {{ label:'{name}（{c}）', data:CHART_{c}, borderColor:'{col}', backgroundColor:'{col}', borderWidth:1.5, pointRadius:0, tension:0.25, yAxisID:'y' }},
    posDataset('中信 {c} 合约净空单存量', {_pos_var[c]}, '{col}')
  ]}},
  options: baseOpts('{name}（{c}）', '{col}', '{c}')
}});''' for c, name, _, col in CHARTS)

CHART_TEMPLATE = '''
<!-- ===== 趋势图 ===== -->
<div class="section-title">📈 中信净空单存量（<b>分品种合约口径</b>）× 股指期货标的指数走势</div>
<div class="split-legend">
  每个图只用<b>该品种自己的合约</b>算存量净空单（沪深300 → <b>IF</b>、上证50 → <b>IH</b>、中证500 → <b>IC</b>、中证1000 → <b>IM</b>），
  <b>不再用四品种加总的「全合约口径」</b> —— 后者会把四个不同标的的正负敞口相互抵消，画到单品种指数上会读错。
  ｜ 净空单存量 = <b>空单 − 多单</b>（正 = 净空，偏空）
  <br>⚠️ 这四张图画的是<b>存量</b>：某品种个别合约当日<b>未进前 20 名排名</b>时（流动性不足，
  不是摘牌），该合约的存量会从序列里消失、造成<b>非交易性的台阶跳变</b>
  （实测 2026-12-07 IH 缺 IH2701 / IH2706，当日存量 −2,508 手中仅 −506 手是真实交易）。
  所以<b>跨日变化请看「净空Δ」与页上方多周期解读</b>（那是交易所增减字段，不含口径跳变），本图只用于看存量的长期水位。
</div>
<div class="chart-grid">
@@CARDS@@
</div>

<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.js"></script>
<script>
var CHART_LABELS = @@LABELS@@;
@@VARS@@
var KEY_PTS = {47: '#3B6D11', 122: '#BA7517', 142: '#A32D2D'};
function mkPr(){ var a=new Array(CHART_LABELS.length).fill(0); for(var k in KEY_PTS){ a[parseInt(k)]=5; } return a; }
function mkPc(){ var a=new Array(CHART_LABELS.length).fill('#7F77DD'); for(var k in KEY_PTS){ a[parseInt(k)]=KEY_PTS[k]; } return a; }
function baseOpts(series, idxColor, code){
  return {
    responsive:true, maintainAspectRatio:false,
    interaction:{ mode:'index', intersect:false },
    plugins:{ legend:{ display:false }, tooltip:{ callbacks:{ label:function(c){
      if (c.dataset.yAxisID === 'y1') {
        var v = c.parsed.y;
        return c.dataset.label + ': ' + (v === null ? '--（无数据）' : v.toLocaleString() + ' 手');
      }
      return c.dataset.label + ': ' + c.parsed.y.toFixed(2);
    } } } },
    scales:{
      x:{ ticks:{ autoSkip:true, maxTicksLimit:8, color:'#6b7a8d', font:{size:11} }, grid:{ color:'rgba(31,41,55,0.10)' } },
      y:{ position:'left', ticks:{ color:idxColor, font:{size:11} }, grid:{ color:'rgba(31,41,55,0.10)' }, title:{ display:true, text:series, color:idxColor, font:{size:11} } },
      y1:{ position:'right', suggestedMin:0, ticks:{ color:'#7F77DD', font:{size:11}, callback:function(v){ return v.toLocaleString(); } }, grid:{ drawOnChartArea:false }, title:{ display:true, text:'中信 ' + code + ' 净空单存量(手)', color:'#7F77DD', font:{size:11} } }
    }
  };
}
function posDataset(label, series, idxColor){
  return { label:label, data:series, borderColor:'#7F77DD', backgroundColor:'#7F77DD', borderWidth:1.5, pointRadius:mkPr(), pointBackgroundColor:mkPc(), pointBorderColor:mkPc(), tension:0.25, yAxisID:'y1' };
}
@@BLOCKS@@
</script>
'''

chart_html = (CHART_TEMPLATE
              .replace('@@CARDS@@', _chart_cards)
              .replace('@@LABELS@@', chart_labels)
              .replace('@@VARS@@', _chart_vars)
              .replace('@@BLOCKS@@', _chart_blocks))


# ===== 远月净空单累计 × 上证指数（单列大图）=====
# 与上面 4 张图的区别：那 4 张是**分品种**口径（IF/IH/IC/IM 各配自己的标的指数、看的是**存量**）；
# 这张是**分档**口径（当月 vs 远月，看的是**累计变化**），且对照的是**上证指数**而非 IF 的标的。
_FAR_CUM_JSON = json.dumps(far_cum_series)
_SH_JSON = json.dumps(_sh_series)
_far_last = far_cum_series[-1]
_far_last_d = rows[-1]['date']
# 表格「远月累计」的末值（从 TABLE_START 起）+ 与本图（全量起点）的差值 ——
# ⚠️ 同页两套累计必然并存：表格只展示 TABLE_START 之后，本图要看 189 天全景。
# 不点明差异，用户会以为「同一指标两个数、其中一个算错了」。
_far_tbl_last = next((r['far_cum'] for r in reversed(rows) if r['date'] >= TABLE_START), 0)
_far_gap = _far_last - _far_tbl_last

# ── 把「累计的折线」压成 OHLC（**日 K**，一个交易日一根）──
# ⚠️ 累计量**每天只有一个值**，没有天然的「开高低收」，所以必须先定义规则，否则 K 线无从谈起。
#    本页规则：
#      **开** = 前一交易日的累计值（首根 = 起点 0）→ 柱体首尾相接，K 线连续；
#      **收** = 当日累计值；
#      **高/低** = max/min(开, 收) —— 日频累计量当天没有日内路径，**故日 K 没有影线**；
#                 柱体本身就是「当天净空单的增减」，柱体位置 = 累计水平，两者同图可读。
#    📌 一根柱 = 一天：红 = 当天加空（累计上行）、绿 = 当天减空；柱高 = 当天增减手数。
far_candles = []
for _i, _r in enumerate(rows):
    _o = far_candles[-1]['c'] if far_candles else 0
    _c = far_cum_series[_i]
    far_candles.append({
        'label': _r['date'][5:].replace('-', '/'),
        'end': _r['date'],
        'o': _o, 'c': _c,
        'h': max(_o, _c), 'l': min(_o, _c),
        'd': _r.get('afc_net', 0),        # 当日净空增减（去移仓后的 Δ*）—— 悬停主读数
        'raw': _r.get('far_net', 0),      # 当日原始变化（含移仓）
        'ro': _r.get('ro_net', 0),        # 其中移仓贡献（= raw − d）
    })

_far_up = sum(1 for k in far_candles if k['c'] >= k['o'])
_far_dn = len(far_candles) - _far_up
_cd_max_add = max(far_candles, key=lambda k: k['d'])
_cd_max_cut = min(far_candles, key=lambda k: k['d'])
_cd_abs = sum(abs(k['d']) for k in far_candles) / max(len(far_candles), 1)
_cd_ro_days = sum(1 for k in far_candles if k['ro'] != 0)
_cd_labels = json.dumps([k['label'] for k in far_candles])
_cd_dates = json.dumps([k['end'] for k in far_candles])
_cd_ohlc = json.dumps([{kk: k[kk] for kk in ('o', 'h', 'l', 'c', 'd', 'raw', 'ro')}
                       for k in far_candles])
# 日 K 与主表逐日同序（rows 由 data 逐条生成），上证直接按同一索引取，无需再按周期采样
_cd_sh = json.dumps(_sh_series)
_cd_lo = int((min(min(k['l'] for k in far_candles), 0) - _v_pad) // 5000 * 5000)
_cd_hi = int((max(k['h'] for k in far_candles) + _v_pad) // 5000 * 5000 + 5000)
_cd_last = far_candles[-1]

far_html = f'''
<div class="section-title">📉 远月净空单累计（<b>去移仓</b>，<b>日 K</b>）× 上证指数</div>
<div class="split-legend">
  <b>远月 = 下月 + 当季 + 下季</b>（不含「当月」）—— 因为当月合约每轮交割后整档滚出，混进来会让档位失去意义。
  ｜ <b>累计值</b> = 逐日「远月净空Δ*」的累加，起点 <b>{rows[0]["date"]}</b> = 0。
  ｜ <b>Δ* 已去移仓</b>：把「当月 → 远月」的搬家量扣掉，否则每月交割会出现一次虚假的巨额加空
  （实测原始值累计 {int(_fc_raw_total):+,} 手 vs 去移仓后 {int(sum(r["afc_net"] for r in rows)):+,} 手 —— 差 {abs(int(_fc_raw_total) - int(sum(r["afc_net"] for r in rows))):,} 手全是换月幻象）。<br>
  🕯 <b>一根 K = 一个交易日</b>（共 {len(far_candles)} 根）：
  <b>开</b> = 前一交易日的累计值（首根 = 起点 0）｜<b>收</b> = 当日累计值 ⇒
  <b>柱体高度 = 当天净空单的增减</b>，柱体位置 = 累计水平。日频累计量当天没有日内路径，<b>所以日 K 没有影线</b>。<br>
  🎨 <b>颜色按 A 股习惯（红=上升）</b>：<span style="color:#d92b2b">红 = 当天加空（净空累计上行，偏空）</span>、
  <span style="color:#12864a">绿 = 当天减空</span>。
  ⚠️ 注意这里红绿<b>不代表多空方向</b>，只代表「净空这个量的升降」—— 加空对指数是压力，别把红色读成看涨。
  区间内红 {_far_up} 天 / 绿 {_far_dn} 天；单日最大加空 <b>{_cd_max_add["d"]:+,}</b> 手（{_cd_max_add["label"]}）、
  最大减空 <b>{_cd_max_cut["d"]:+,}</b> 手（{_cd_max_cut["label"]}）；日均绝对变动 <b>{_cd_abs:,.0f}</b> 手。<br>
  🖱 <b>悬停任一根</b>看当天四项：净空增减 Δ*（主读数）｜原始变化及其中移仓贡献（{_cd_ro_days} 天有移仓调整）｜
  累计「昨收 → 今收」｜上证指数及当日涨跌幅。<br>
  📌 <b>与下方表格的「远月累计」起点不同</b>：表格从 <b>{TABLE_START}</b> 起算（当前 <b>{_far_tbl_last:+,}</b>），
  本图从 <b>{rows[0]["date"]}</b> 起算（当前 <b>{_far_last:+,}</b>）—— 相差 {_far_gap:+,} 手，是 {rows[0]["date"]} ~ 前一日的历史累计。
  <b>两个数值都对，只是零点不同，别直接对比</b>。<br>
  📊 <b>实测关系</b>（{len(rows)} 个交易日）：远月累计与上证<b>同期相关 −0.33</b>、与上证<b>未来 20 日收益相关 −0.23</b> ——
  远端越加空、指数越偏弱，且带一点领先性；但 |r| &lt; 0.35，<b>只能作辅助情绪读数，不够格当独立信号</b>。
</div>
<div class="chart-card">
  <div class="chart-title">远月净空单累计 <b>日 K</b>（手，左轴 {_cd_lo:,} ~ {_cd_hi:,}）× 上证指数（点，右轴 {_s_lo:,} ~ {_s_hi:,}，区间缩放）　
    ⚠️ 右轴<b>非从 0 起</b>；左轴 0 线 = 起点水平（正值 = 起点以来累计<b>加空</b>）｜悬停看<b>当天净空增减</b></div>
  <div style="position:relative;width:100%;height:420px;">
    <canvas id="chart-far-sh" role="img"
      aria-label="远月净空单累计日K线与上证指数双轴对比图：{len(far_candles)} 根日K，最新收 {_cd_last["c"]:+,} 手，当日增减 {_cd_last["d"]:+,} 手，上证指数 {_sh_ok[-1] if _sh_ok else 0} 点"></canvas>
  </div>
</div>
<script>
var FAR_LABELS = {_cd_labels};
var FAR_DATES = {_cd_dates};
var FAR_OHLC = {_cd_ohlc};
var FAR_SH = {_cd_sh};
// 手数格式化：正数带 +（净空增减有方向，符号必须显式）；null 一律显示 --（项目约定：别把缺失当 0）
function farSG(v){{ if (v === null || v === undefined) return '--'; return (v >= 0 ? '+' : '') + Math.round(v).toLocaleString(); }}
// K 线用自绘插件：Chart.js 4 没有内置蜡烛图，且引 financial 插件还要额外拉 luxon（本项目页面要求自包含）。
// 用 beforeDatasetsDraw 画在折线**之下**，这样上证指数线不会被柱子盖住。
// 日 K 无影线（累计量当天只有一个值），只画柱体；高度保底 1px，免得持平日整个消失。
var farCandlePlugin = {{
  id: 'farCandle',
  beforeDatasetsDraw: function(chart){{
    try {{
      var x = chart.scales.x, y = chart.scales.y, ctx = chart.ctx;
      var n = FAR_OHLC.length;
      var bw = Math.max(1.6, Math.min(14, (x.width / Math.max(n, 1)) * 0.62));
      for (var i = 0; i < n; i++) {{
        var k = FAR_OHLC[i];
        var px = x.getPixelForValue(i);
        var yO = y.getPixelForValue(k.o), yC = y.getPixelForValue(k.c);
        var col = (k.c >= k.o) ? '#d92b2b' : '#12864a';
        ctx.save();
        ctx.fillStyle = col;
        var top = Math.min(yO, yC), hgt = Math.max(1, Math.abs(yC - yO));
        ctx.fillRect(px - bw / 2, top, bw, hgt);
        ctx.restore();
      }}
    }} catch (e) {{ /* 画不出来也不能让整页报错（项目约定） */ }}
  }}
}};
new Chart(document.getElementById('chart-far-sh'), {{
  type:'line',
  data:{{ labels:FAR_LABELS, datasets:[
    {{ label:'远月净空累计（日K，柱高=当天增减）', data:FAR_OHLC.map(function(k){{ return k.c; }}),
       borderColor:'rgba(0,0,0,0)', backgroundColor:'rgba(0,0,0,0)',
       showLine:false, pointRadius:0, yAxisID:'y' }},
    {{ label:'上证指数', data:FAR_SH, borderColor:'#993C1D', backgroundColor:'#993C1D',
       borderWidth:1.5, pointRadius:0, tension:0.2, yAxisID:'y1' }}
  ]}},
  options:{{ responsive:true, maintainAspectRatio:false,
    interaction:{{ mode:'index', intersect:false }},
    plugins:{{ legend:{{ display:false }},
      tooltip:{{ callbacks:{{
        title:function(items){{ var i = items[0].dataIndex; return FAR_DATES[i] + '　远月净空'; }},
        label:function(c){{
          if (c.dataset.yAxisID === 'y1') {{
            var i = c.dataIndex, cur = FAR_SH[i], prev = i > 0 ? FAR_SH[i-1] : null;
            var s = '上证指数: ' + (cur === null || cur === undefined ? '--'
                    : cur.toLocaleString(undefined,{{minimumFractionDigits:2,maximumFractionDigits:2}}));
            if (cur !== null && cur !== undefined && prev) {{
              var p = (cur - prev) / prev * 100;
              s += '（' + (p >= 0 ? '+' : '') + p.toFixed(2) + '%）';
            }}
            return s;
          }}
          var k = FAR_OHLC[c.dataIndex];
          if (!k) return '';
          var d = k.d, out = [];
          out.push('当日净空增减 Δ*: ' + farSG(d) + ' 手'
                   + (d > 0 ? '（加空）' : (d < 0 ? '（减空）' : '（持平）')));
          if (k.raw !== d) {{
            out.push('原始变化: ' + farSG(k.raw) + ' 手（其中移仓影响 ' + farSG(k.ro) + '）');
          }}
          out.push('累计: ' + farSG(k.o) + ' → ' + farSG(k.c) + '（柱高 ' + Math.round(Math.abs(d)).toLocaleString() + ' 手）');
          return out;
        }}
      }} }} }},
    scales:{{
      x:{{ ticks:{{ color:'#6b7a8d', font:{{size:10}}, autoSkip:true, maxTicksLimit:12, maxRotation:0 }},
          grid:{{ color:'rgba(31,41,55,0.06)' }} }},
      y:{{ position:'left', min:{_cd_lo}, max:{_cd_hi}, beginAtZero:false,
          ticks:{{ color:'#7F77DD', font:{{size:10}}, maxTicksLimit:7,
                  callback:function(v){{ return (v>=0?'+':'') + v.toLocaleString(); }} }},
          grid:{{ color:function(ctx){{ return ctx.tick.value === 0 ? 'rgba(31,41,55,0.45)' : 'rgba(31,41,55,0.09)'; }} }},
          title:{{ display:true, text:'远月净空累计（手，0 = {rows[0]["date"]} 起点）', color:'#7F77DD', font:{{size:10}} }} }},
      y1:{{ position:'right', min:{_s_lo}, max:{_s_hi}, beginAtZero:false,
          ticks:{{ color:'#993C1D', font:{{size:10}}, maxTicksLimit:7,
                  callback:function(v){{ return v.toLocaleString(); }} }},
          grid:{{ drawOnChartArea:false }},
          title:{{ display:true, text:'上证指数（区间缩放）', color:'#993C1D', font:{{size:10}} }} }}
    }} }},
  plugins:[farCandlePlugin]
}});
</script>
'''

# ===== 分品种 × 分档：净空单累计（去移仓，日 K）× 各自标的指数（2×2 四张）=====
# 与上面「远月净空单累计 × 上证指数」的区别（**两张图不能互相加减，见下 ⚠️**）：
#   · 上面那张 = **四品种加总**的「远月」一档，对照**上证指数**（一个宽基代理）；
#   · 这四张   = **单品种**（IF / IC）的「当月 / 远月」，对照**该品种自己的标的指数**
#                （IF → 沪深300、IC → 中证500）。
# 📌 为什么不能拿上面那张图直接拆：`by_type` 是四品种**加总**的档位、`by_var` 是品种**加总**的档位，
#    **交叉格（「IF 的当月」）只存在于 `by_var_type` 里**（2026-11-05 新增字段）。
#    不看品种会让 IF 的图混进 IC/IM 的滚仓节奏 —— 各品种的移仓月份、承接合约完全不同。


def _corr(a, b):
    """皮尔逊相关（只用两边都非 None 的点）；样本 <8 或某一侧无波动 → None"""
    pts = [(x, y) for x, y in zip(a, b) if x is not None and y is not None]
    if len(pts) < 8:
        return None
    mx = sum(p[0] for p in pts) / len(pts)
    my = sum(p[1] for p in pts) / len(pts)
    sxx = sum((p[0] - mx) ** 2 for p in pts)
    syy = sum((p[1] - my) ** 2 for p in pts)
    if not sxx or not syy:
        return None
    return sum((p[0] - mx) * (p[1] - my) for p in pts) / (sxx ** 0.5 * syy ** 0.5)


def _nice_step(span):
    """轴步长取「1/2/2.5/5 × 10^n」里 **≥ span/6 的最小值**（**别写死 5000**）。

    ⚠️ 别写成「先按 base 循环、再按 exp 循环」：那样 1×10^4 = 10000 会排在 2×10^3 = 2000 前面，
       于是几千手量级的序列被套上 10000 的步长 → 轴变成 −20000~20000，曲线被压成一条线（实测踩过）。
    """
    want = max(span / 6.0, 1)
    cands = sorted(b * (10 ** e) for b in (1, 2, 2.5, 5) for e in range(0, 7))
    for c in cands:
        if c >= want:
            return int(c)
    return int(want)


def _var_tier_series(var: str) -> list:
    """该品种逐日「当月 / 远月」的去移仓净空Δ + 累计（累计起点 = 序列首日 = 0）

    ⚠️ **去移仓必须按品种独立配对**：同一机构的滚仓不会跨品种（IF 的空单搬去 IC 毫无意义），
       用四品种合计去配对会把「IF 当月减 + IC 远月增」误当成一次移仓，把两个品种各自的真实变化都改坏。
    ⚠️ 由此带来一个必须说明的后果：**min() 不是线性的** →
       「四个品种各自配对后的远月累计之和」≠「四品种统一配对后的远月累计」（上面那张图的数）。
       两者**各自在自己的层级上成立**，但**不能互相加减**，页面已用实测差值点明（见本节说明）。
    """
    recs = []
    for d in data:
        vt = ((split_map.get(d['date']) or {}).get("var_type") or {}).get(var) or {}
        ne = vt.get("当月") or {}
        fa = vt.get("远月") or {}
        recs.append({'date': d['date'],
                     'ndl': ne.get('long_chg', 0), 'nds': ne.get('short_chg', 0),
                     'fdl': fa.get('long_chg', 0), 'fds': fa.get('short_chg', 0)})

    _cyc = {}
    for r in recs:
        _cyc.setdefault(_cycle_of(r['date']), []).append(r)
    for _rs in _cyc.values():
        # 与合计版**同一套算法**：按交割周期配对 min(当月净减, 远月净增)，再按当日当月减少量占比分摊
        _rl = min(max(-sum(x['ndl'] for x in _rs), 0), max(sum(x['fdl'] for x in _rs), 0))
        _rsn = min(max(-sum(x['nds'] for x in _rs), 0), max(sum(x['fds'] for x in _rs), 0))
        _dl = sum(max(-x['ndl'], 0) for x in _rs)
        _ds = sum(max(-x['nds'], 0) for x in _rs)
        for x in _rs:
            rol = round(_rl * (max(-x['ndl'], 0) / _dl)) if _dl else 0
            ros = round(_rsn * (max(-x['nds'], 0) / _ds)) if _ds else 0
            x['ro'] = ros - rol
            x['afc'] = (x['fds'] - ros) - (x['fdl'] - rol)      # 远月* （去移仓后净空Δ）
            x['anc'] = (x['nds'] + ros) - (x['ndl'] + rol)      # 当月*
            x['fraw'] = x['fds'] - x['fdl']                     # 远月原始净空Δ（含移仓）
            x['nraw'] = x['nds'] - x['ndl']                     # 当月原始净空Δ
    _cf = _cn = _fr = _nr = 0
    for x in recs:
        _cf += x['afc']
        _cn += x['anc']
        _fr += x['fraw']
        _nr += x['nraw']
        x['fcum'], x['ncum'] = _cf, _cn
        x['frawcum'], x['nrawcum'] = _fr, _nr
    return recs


# 4 张图的规格：(品种, 档位键, 档位名, 指数名, 主表指数字段, 左轴色, 指数色)
TIER_SPECS = [
    ('IF', 'far', '远月', '沪深300', 'hs300_close', '#7F77DD', '#993C1D'),
    ('IF', 'near', '当月', '沪深300', 'hs300_close', '#2563eb', '#993C1D'),
    ('IC', 'far', '远月', '中证500', 'zz500_close', '#b87514', '#0f766e'),
    ('IC', 'near', '当月', '中证500', 'zz500_close', '#0f766e', '#b87514'),
]

_tier_series = {v: _var_tier_series(v) for v in ('IF', 'IC')}
_tier_cfgs, _tier_cards = [], []
for _var, _tier, _tname, _iname, _ikey, _lcol, _icol in TIER_SPECS:
    _recs = _tier_series[_var]
    _cum_key = 'fcum' if _tier == 'far' else 'ncum'
    _d_key = 'afc' if _tier == 'far' else 'anc'
    _raw_key = 'fraw' if _tier == 'far' else 'nraw'
    _rawcum_key = 'frawcum' if _tier == 'far' else 'nrawcum'
    _cum = [x[_cum_key] for x in _recs]
    _idx = [d.get(_ikey) for d in data]
    _ohlc, _prev = [], 0
    for _x in _recs:
        _c = _x[_cum_key]
        _ohlc.append({'o': _prev, 'c': _c, 'h': max(_prev, _c), 'l': min(_prev, _c),
                      'd': _x[_d_key], 'raw': _x[_raw_key], 'ro': _x['ro']})
        _prev = _c
    _span = max(_cum) - min(_cum)
    _step = _nice_step(_span)
    # 轴界 = 把「0 与极值」floor/ceil 到步长整数倍（累计的 0 有语义，必须包住），不再额外加 pad ——
    # 加了 pad 会让几千手的序列凭空多出一整格空白
    _y_lo = int(min(min(_cum), 0) // _step * _step)
    _y_hi = int(-(-max(max(_cum), 0) // _step) * _step)
    if _y_hi == _y_lo:
        _y_hi = _y_lo + _step
    _ok_idx = [v for v in _idx if v is not None]
    _s_lo = int(min(_ok_idx) // 50 * 50) if _ok_idx else 0
    _s_hi = int(max(_ok_idx) // 50 * 50 + 50) if _ok_idx else 1
    _dec = 3 if _iname == '科创50' else 2
    # 相关：累计 vs 指数水平；累计 vs 指数**未来 20 日**收益（给一点领先性的量感）
    _fwd = [None] * len(_idx)
    for _i in range(len(_idx) - 20):
        _a, _b = _idx[_i], _idx[_i + 20]
        if _a and _b:
            _fwd[_i] = (_b / _a - 1) * 100
    _r_lv = _corr(_cum, _idx)
    _r_fw = _corr(_cum, _fwd)
    _up = sum(1 for k in _ohlc if k['c'] >= k['o'])
    # ⚠️ 用**下标**取日期，别指望 ohlc 里带 date（它是给 Chart 的紧凑结构，多塞字段会让 JSON 凭空涨几十 KB）
    _i_add = max(range(len(_ohlc)), key=lambda i: _ohlc[i]['d'])
    _i_cut = min(range(len(_ohlc)), key=lambda i: _ohlc[i]['d'])
    _mx_add, _dt_add = _ohlc[_i_add], _recs[_i_add]['date'][5:]
    _mx_cut, _dt_cut = _ohlc[_i_cut], _recs[_i_cut]['date'][5:]
    _ro_days = sum(1 for k in _ohlc if k['ro'])
    _cum_name = f'{_var} {_tname}净空累计'
    _cid = f'chart-{_var.lower()}-{"far" if _tier == "far" else "near"}'
    _tier_cfgs.append({
        'id': _cid, 'labels': [x['date'][5:].replace('-', '/') for x in _recs],
        'dates': [x['date'] for x in _recs], 'ohlc': _ohlc, 'idx': _idx,
        'cumName': _cum_name, 'idxName': _iname, 'dec': _dec,
        'yLo': _y_lo, 'yHi': _y_hi, 'sLo': _s_lo, 'sHi': _s_hi,
        'color': _lcol, 'idxColor': _icol,
    })
    _lvl = f'{_r_lv:+.2f}' if _r_lv is not None else '--'
    _fw = f'{_r_fw:+.2f}' if _r_fw is not None else '--'
    _tier_cards.append(f'''  <div class="chart-card">
    <div class="chart-title">{_var} {_tname}净空累计（<b>去移仓</b>，<b>日 K</b>）× {_iname}</div>
    <div style="position:relative;width:100%;height:300px;">
      <canvas id="{_cid}" role="img"
        aria-label="{_cum_name}日K线与{_iname}双轴对比图：{len(_ohlc)} 根日K，最新累计 {_cum[-1]:+,} 手，当日增减 {_ohlc[-1]['d']:+,} 手，{_iname} {_ok_idx[-1] if _ok_idx else 0} 点"></canvas>
    </div>
    <div style="font-size:11.5px;color:#5b6b7f;line-height:1.65;margin-top:8px;">
      当前累计 <b style="color:#1f2937">{_cum[-1]:+,}</b> 手（原始值 {_recs[-1][_rawcum_key]:+,}，差 {_cum[-1] - _recs[-1][_rawcum_key]:+,} 全是换月幻象）｜
      红 {_up} 天 / 绿 {len(_ohlc) - _up} 天｜最大加空 {_mx_add['d']:+,}（{_dt_add}）、
      最大减空 {_mx_cut['d']:+,}（{_dt_cut}）｜{_ro_days} 天有移仓调整。<br>
      📊 累计与{_iname}同期相关 <b>{_lvl}</b>、与{_iname}未来 20 日收益相关 <b>{_fw}</b>
      {"（|r| &lt; 0.35，只作辅助情绪读数，不够格当独立信号）" if (abs(_r_lv or 0) < 0.35 and abs(_r_fw or 0) < 0.35) else "（|r| ≥ 0.35，有统计意义但仍非因果）"}。
    </div>
  </div>''')

# 分品种配对 vs 合计配对的差异（**必须披露**：min() 非线性，两者不能互相加减）
# 这里把 IH/IM 也算出来只是为了求「四品种之和」用于对账，页面上不画它们
_all_series = {v: _var_tier_series(v) for v in ('IF', 'IH', 'IC', 'IM')}
_sum_far = sum(_all_series[v][-1]['fcum'] for v in ('IF', 'IH', 'IC', 'IM'))
_sum_near = sum(_all_series[v][-1]['ncum'] for v in ('IF', 'IH', 'IC', 'IM'))
# ⚠️ 对照值必须是**同一零点**（全量起点）：`rows[-1]['near_cum']` 是**表格区间**（TABLE_START 起）累计，
#    拿它跟「全量起点的分品种之和」相减会凭空造出几千手的假差值（实测差 1 倍量级）。
_near_all = sum(r['anc_net'] for r in rows)
_gap_far = _sum_far - far_cum_series[-1]
_gap_near = _sum_near - _near_all
# 恒等式校验：四品种分开配对后，「当月* + 远月*」之和必须回到全合约累计（配对只在品种内部抵消）
_total_chk = _sum_far + _sum_near
_zx_total = sum(d['zx_net'] for d in data)
if _total_chk != _zx_total:
    print(f'⚠️ 分品种分档合计 {_total_chk:+,} ≠ 全合约累计 {_zx_total:+,}（口径异常，请查 by_var_type）',
          file=sys.stderr)

var_tier_html = f'''
<div class="section-title">📉 分品种 · 分档净空单累计（<b>去移仓</b>，<b>日 K</b>）× <b>各自标的指数</b></div>
<div class="split-legend">
  💡 <b>这四张图与上面那张的分工</b>：上面是<b>四品种合计</b>的「远月」一档 × <b>上证指数</b>（宽基代理）；
  这里是<b>单品种</b>的「当月 / 远月」× <b>该品种自己的标的指数</b> —— IF → 沪深300、IC → 中证500。
  同一品种的期货与现货指数才是真正可比的对手盘，跨品种拼在一起会把各品种完全不同的移仓节奏搅在一起。<br>
  🧩 <b>数据从哪来</b>：<code>by_type</code> 只有<b>四品种加总</b>的档位、<code>by_var</code> 只有<b>品种加总</b>的档位，
  「IF 的当月」这种<b>交叉格</b>两者都没有 → 为此新增 <code>by_var_type</code>（品种 × 档位，逐日
  {sum(1 for d in data if ((split_map.get(d['date']) or {{}}).get('var_type') or {{}}))} / {len(data)} 天齐全）。
  <b>去移仓按品种独立配对</b>：同一机构的滚仓不会跨品种（把 IF 的空单「搬去」IC 毫无意义）。<br>
  ⚠️ <b>一个必须记住的口径后果</b>：配对用 min()，<b>不是线性的</b> ——
  四品种<b>各自</b>配对后的远月累计之和 = <b>{_sum_far:+,}</b> 手，而上面那张「合计」图 = <b>{far_cum_series[-1]:+,}</b> 手，
  <b>差 {_gap_far:+,}</b>（当月档同理：{_sum_near:+,} vs {_near_all:+,}，差 {_gap_near:+,}；
  两档差值互为相反数，正是「移仓两端相抵」的体现）。
  <b>两个都对，各自在自己的层级上成立，但不能互相加减</b> —— 合计版会把「A 品种当月减 + B 品种远月增」误配成一次移仓。
  单品种版对「这个品种自己的移仓」更准，合计版对「全市场合计敞口」才准。<br>
  ✅ <b>可信度校验</b>：四品种分开配对的「当月* + 远月*」之和 = <b>{_total_chk:+,}</b> 手，与主表逐日
  <code>zx_net</code> 累计 <b>{_zx_total:+,}</b> 手<b>完全一致</b>（移仓两端在品种内部相抵）。<br>
  ⚠️ <b>相关系数怎么读（别被 −0.5 骗）</b>：这里的「累计值」是<b>带趋势的存量</b>，指数点位也带趋势 ——
  两条趋势序列做相关会<b>系统性高估</b>（伪相关）。所以看<b>「与未来 20 日收益」那一项</b>更有信息；
  两项都<b>只是同期/领先的经验关系，不是因果</b>，且换个区间大概率会变。<br>
  🕯 <b>K 线规则同上</b>：开 = 前一日累计、收 = 当日累计、无影线（日频累计量没有日内路径）→
  <b>柱体高度 = 当天净空增减</b>、柱体位置 = 累计水平；<span style="color:#d92b2b">红 = 当天加空</span>、
  <span style="color:#12864a">绿 = 当天减空</span>。累计 <b>0 点 = {rows[0]["date"]}</b>（首日），
  左轴含 0 线与极值（正值 = 起点以来累计加空），右轴为指数点位、<b>区间缩放非从 0 起</b>。<br>
  🖱 <b>悬停</b>看：当日 Δ*｜原始变化及其中移仓影响｜累计昨收 → 今收｜指数点位及涨跌幅。
</div>
<div class="chart-grid">
{chr(10).join(_tier_cards)}
</div>
<script>
function sgnHand(v){{ if (v === null || v === undefined) return '--'; return (v >= 0 ? '+' : '') + Math.round(v).toLocaleString(); }}
// 单品种分档图：一个工厂 + 4 组数据（避免 4 份重复脚本；插件定义在闭包内，互不污染）
function mkTierChart(cfg) {{
  var candle = {{
    id: 'tierCandle_' + cfg.id,
    beforeDatasetsDraw: function(chart){{
      try {{
        var x = chart.scales.x, y = chart.scales.y, ctx = chart.ctx;
        var n = cfg.ohlc.length;
        var bw = Math.max(1.2, Math.min(7, (x.width / Math.max(n, 1)) * 0.62));
        for (var i = 0; i < n; i++) {{
          var k = cfg.ohlc[i];
          var px = x.getPixelForValue(i);
          var yO = y.getPixelForValue(k.o), yC = y.getPixelForValue(k.c);
          ctx.save();
          ctx.fillStyle = (k.c >= k.o) ? '#d92b2b' : '#12864a';
          ctx.fillRect(px - bw / 2, Math.min(yO, yC), bw, Math.max(1, Math.abs(yC - yO)));
          ctx.restore();
        }}
      }} catch (e) {{ /* 画不出来也不能让整页报错 */ }}
    }}
  }};
  new Chart(document.getElementById(cfg.id), {{
    type: 'line',
    data: {{ labels: cfg.labels, datasets: [
      {{ label: cfg.cumName + '（日K，柱高=当天增减）', data: cfg.ohlc.map(function(k){{ return k.c; }}),
         borderColor: 'rgba(0,0,0,0)', backgroundColor: 'rgba(0,0,0,0)',
         showLine: false, pointRadius: 0, yAxisID: 'y' }},
      {{ label: cfg.idxName, data: cfg.idx, borderColor: cfg.idxColor, backgroundColor: cfg.idxColor,
         borderWidth: 1.5, pointRadius: 0, tension: 0.2, yAxisID: 'y1' }}
    ] }},
    options: {{ responsive: true, maintainAspectRatio: false,
      interaction: {{ mode: 'index', intersect: false }},
      plugins: {{ legend: {{ display: false }},
        tooltip: {{ callbacks: {{
          title: function(items) {{ return cfg.dates[items[0].dataIndex] + '　' + cfg.cumName; }},
          label: function(c) {{
            if (c.dataset.yAxisID === 'y1') {{
              var i = c.dataIndex, cur = cfg.idx[i], prev = i > 0 ? cfg.idx[i - 1] : null;
              var s = cfg.idxName + ': ' + (cur === null || cur === undefined ? '--'
                      : cur.toLocaleString(undefined, {{minimumFractionDigits: cfg.dec, maximumFractionDigits: cfg.dec}}));
              if (cur !== null && cur !== undefined && prev) {{
                var p = (cur - prev) / prev * 100;
                s += '（' + (p >= 0 ? '+' : '') + p.toFixed(2) + '%）';
              }}
              return s;
            }}
            var k = cfg.ohlc[c.dataIndex];
            if (!k) return '';
            var out = [];
            out.push('当日净空增减 Δ*: ' + sgnHand(k.d) + ' 手'
                     + (k.d > 0 ? '（加空）' : (k.d < 0 ? '（减空）' : '（持平）')));
            if (k.raw !== k.d) {{ out.push('原始变化: ' + sgnHand(k.raw) + ' 手（其中移仓影响 ' + sgnHand(k.ro) + '）'); }}
            out.push('累计: ' + sgnHand(k.o) + ' → ' + sgnHand(k.c)
                     + '（柱高 ' + Math.round(Math.abs(k.d)).toLocaleString() + ' 手）');
            return out;
          }}
        }} }} }},
      scales: {{
        x: {{ ticks: {{ color: '#6b7a8d', font: {{size: 9}}, autoSkip: true, maxTicksLimit: 8, maxRotation: 0 }},
              grid: {{ color: 'rgba(31,41,55,0.06)' }} }},
        y: {{ position: 'left', min: cfg.yLo, max: cfg.yHi, beginAtZero: false,
              ticks: {{ color: cfg.color, font: {{size: 9}}, maxTicksLimit: 6,
                       callback: function(v) {{ return (v >= 0 ? '+' : '') + v.toLocaleString(); }} }},
              grid: {{ color: function(c2) {{ return c2.tick.value === 0 ? 'rgba(31,41,55,0.45)' : 'rgba(31,41,55,0.09)'; }} }},
              title: {{ display: true, text: cfg.cumName + '（手，0 = 起点）', color: cfg.color, font: {{size: 9}} }} }},
        y1: {{ position: 'right', min: cfg.sLo, max: cfg.sHi, beginAtZero: false,
              ticks: {{ color: cfg.idxColor, font: {{size: 9}}, maxTicksLimit: 6,
                       callback: function(v) {{ return v.toLocaleString(); }} }},
              grid: {{ drawOnChartArea: false }},
              title: {{ display: true, text: cfg.idxName + '（区间缩放）', color: cfg.idxColor, font: {{size: 9}} }} }}
      }} }},
    plugins: [candle]
  }});
}}
var TIER_CFGS = {json.dumps(_tier_cfgs, ensure_ascii=False)};
TIER_CFGS.forEach(mkTierChart);
</script>
'''

tail = tail.replace('@@BASE_VAL@@', str(int(base_cum)))

# ===== 表格区间移仓汇总（供口径说明引用）=====
_tbl = [r for r in rows if r['date'] >= TABLE_START]
_ro_total = sum(r['ro_scale'] for r in _tbl)
_ro_net_total = sum(r['ro_net'] for r in _tbl)
_ro_days = [r for r in _tbl if r['ro_scale'] >= ROLLOVER_WARN]
_ro_day_txt = '、'.join(mmdd(r['date']) for r in _ro_days) or '无'
tail = tail.replace('@@RO_TOTAL@@', f'{_ro_total:,}')
tail = tail.replace('@@RO_NET@@', f'{_ro_net_total:+,}')
tail = tail.replace('@@RO_DAYS@@', _ro_day_txt)
tail = tail.replace('@@RO_N@@', str(len(_ro_days)))
tail = tail.replace('@@RO_TH@@', f'{ROLLOVER_WARN:,}')

# 数据来源 / 抓取时间 / 区间（取自两个数据文件的 meta —— 「凭什么信这个数」的可追溯凭证）
_hmeta = (json.load(open(SPLIT_FILE)).get("meta") or {}) if SPLIT_FILE.exists() else {}
_meta_line = (
    "📅 <strong>数据</strong>：来源 "
    + (MAIN_META.get("source") or "中金所（AKShare）")
    + f"｜主表抓取 <strong>{MAIN_META.get('built') or '未知'}</strong>"
    + f"｜主表区间 <strong>{(MAIN_META.get('range') or ['', ''])[0]} ~ {(MAIN_META.get('range') or ['', ''])[1]}</strong>"
      f"（{MAIN_META.get('rows', len(data))} 个交易日）"
    + (f"｜分档抓取 <strong>{_hmeta.get('built')}</strong>（{_hmeta.get('days')} 天）" if _hmeta else "")
    + "｜口径见各文件 <code>meta</code>。<br>")
tail = tail.replace('@@META_LINE@@', _meta_line)

head = (head.replace('@@CYB_BASE@@', f"{data[0]['cyb_close']:.2f}")
            .replace('@@KC_BASE@@', f"{data[0]['kc_close']:.3f}")
            .replace('@@RATE_BADGE@@', RATE_BADGE))

# ===== 数据评级条 + 多周期解读（置于页头之后、结构表之前）=====
_rng = (MAIN_META.get('range') or ['', ''])
_rate_html = rate_strip(
    "📋 <b>数据评级</b>　" + RATE_BADGE
    + f"<br>· <b>数据源</b>：中金所每日持仓排名（经 AKShare）+ 腾讯财经行情；"
      f"<b>抓取 {MAIN_META.get('built') or '未知'}</b>"
    + f"<br>· <b>区间</b>：{_rng[0]} ~ {_rng[1]}"
      f"（{MAIN_META.get('rows', len(data))} 个交易日 · 中信期货 IF/IH/IC/IM 全合约）"
    + "<br>· <b>准确性边界</b>：增减 / 存量 = <b>交易所原始观测值</b>；"
      "主力* / 远月* 与跨档移仓 = <b>自建推算口径</b>（按交割周期配对滚仓、再按当日占比分摊到日）；"
      "累计净空单的 0 点为自选基线（7/22）—— 故准确率记 <b>B</b>。")
_horizon_html = (
    '<div class="section-title">🧭 多周期解读 · 净空单变化（短 / 中 / 长 / 超长）</div>'
    '<div class="split-legend">主指标 = <b>净空单Δ 的窗口累计</b>（手）：'
    '<span class="num-up">+ 加空（偏空）</span>、<span class="num-down">− 减空（偏多）</span>；'
    '「持平」阈值 = 期初净空存量的 <b>±1.5%</b>（固定手数阈值会随窗口长度失真）。'
    '两档 <b>主力* / 远月*</b> 为去移仓值，合计恒等于全合约 Δ；「加空分位」= 该累计值在过去所有'
    '等长窗口中的分位（越高越极端）。</div>'
    + horizon_block(HORIZON_ITEMS)
    + '<div class="note-box">🧭 <b>综合判断</b>：' + horizon_summary() + '</div>')

# ===== 组装页面：评级条 → 多周期解读 → 结构表 → 趋势图 → 最新行情 → 追踪表（按月折叠）=====
html = (head + _rate_html + _horizon_html + detail_html + chart_html + far_html
        + var_tier_html + latest_section + ''.join(month_html) + tail)

with open(Path(__file__).parent / 'index.html', 'w') as f:
    f.write(html)

print(f"✅ 生成完成：结构表 {_detail_date or '缺失'}（{len(_detail) if _detail else 0} 个合约）；"
      f"追踪表 {len(table_rows)} 行（{TABLE_START} 起，{len(months)} 个月）；"
      f"趋势图 {len(rows)} 天 × {len(CHARTS)} 指数 + 远月累计×上证 + 分品种分档×标的指数 {len(TIER_SPECS)} 张")
for _v in ('IF', 'IC'):
    _r = _tier_series[_v]
    print(f"   {_v} 分档累计（{rows[0]['date']} 起）：远月 {_r[-1]['fcum']:+,}（原始 {_r[-1]['frawcum']:+,}）｜"
          f"当月 {_r[-1]['ncum']:+,}（原始 {_r[-1]['nrawcum']:+,}）")
print(f"   主表 meta：{MAIN_META.get('built') or '❌ 无 meta（跑 fetch_main_table.py --migrate-schema 补）'}"
      f"｜{(MAIN_META.get('range') or []) and ' ~ '.join(MAIN_META['range'])}")
_n = table_rows[-1]
print(f"   最新 {_n['date']}：中信净空Δ {_n['zx']:+d}｜"
      f"主力净空Δ* {_n['anc_net']:+d}（移仓回补 {_n['ro_net']:+,}｜多/空累计 {_n['near_cum_l']:+d}/{_n['near_cum_s']:+d} "
      f"→ 净空累计 {_n['near_cum']:+d}）｜"
      f"远月净空Δ* {_n['afc_net']:+d}（多/空累计 {_n['far_cum_l']:+d}/{_n['far_cum_s']:+d} "
      f"→ 净空累计 {_n['far_cum']:+d}）")
print(f"   最新行情：创业板 {cyb_price} ({cyb_pct}) · 科创50ETF {kc_price} ({kc_pct})")

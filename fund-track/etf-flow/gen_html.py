#!/usr/bin/env python3
"""
etf-flow 页面生成 —— 宽基 ETF 份额申赎（被动资金 / 国家队足迹）。

单独更新本模块（不依赖其他模块）：
    python get-data/fetch_etf_flow.py   # ① 取数 → etf-flow/snapshot.json（交易所官方份额）
    python etf-flow/gen_html.py         # ② 重建 → etf-flow/index.html
  对话命令词：**更新ETF资金**（等价于上面两步；也可用 `python update.py etf-flow`）

核心口径（务必理解，否则会把「规模变化」当成资金流）：
    规模 = 份额 × 净值
    规模变化 = 份额贡献（Δ份额 × 价格）+ 价格贡献（期初份额 × Δ价格）+ 交叉项
    → 只有「份额贡献」才是真正的申赎净额（= 净申购）；价格贡献是市值涨跌，不是钱进出。
    故本页同时给出 规模变化 与 其拆解，并把这个拆解**按四个时间窗口各算一遍**。

页面结构：
    ① 页头数据评级条（可信度 A / 准确率 B —— 份额原始、净申购为推算）
    ② 指标卡片（宽基核心规模 / 样本合计规模 / 宽基净申购 / 样本净申购）
    ③ 多周期解读（短 1–5 / 中 5–20 / 长 20–60 / 超长 60–250 交易日 + 综合判断）
    ④ 组合趋势图 **两张**（柱 = 宽基核心净申购，线 = 宽基核心**存量份额** / **存量金额** + 沪深300；
       三轴各区间缩放；两张同 x 轴、同柱，只换折线口径 → 可并排对照「申赎主导」还是「价格作怪」）
    ⑤ 沪深300 头部 ETF：规模 / 成交额 占指数总市值的比重（双轴趋势图）
    ⑥ 逐只明细表（含「其中份额贡献 / 其中价格贡献」两列，暴露「规模变化 ≠ 资金流入」）
    ⑦ 口径与边界
"""
import json
from datetime import datetime
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "get-data"))

from page_kit import (cards, chart_block, horizon_block, js_var, note,  # noqa: E402
                      num_cell, page, plain, rate_strip, rate_tags,
                      save, section, table, tight_bounds)

DATA = Path(__file__).resolve().parent / "snapshot.json"
OUT = Path(__file__).resolve().parent / "index.html"
E8 = 1e8

# 数据评级（对应 PROJECT.md「数据源可信度分级」，写进页头标题）
RATE = [("可信度", "A"), ("准确率", "B")]
RATE_DESC = [
    "份额来自沪深交易所官方日频披露（上交所「ETF产品列表-基金规模」/ 深交所「基金规模日频」），"
    "与 push2 f38 曾逐只对齐到 0.0% 偏差（同一观测日），可用原始数据独立复算",
    "份额是原始观测值，但「净申购」= Δ份额 × 当日收盘价属「推算」（真实申赎按当日基金份额净值/IOPV 结算）；"
    "且历史价格用前复权收盘：3 年跨度下分红/成分漂移累计约 7%（见「常数漂移」实测）；"
    "份额折算日已按不复权价核对后还原，避免被算成假申赎",
]

# 多周期解读：窗口长度 = 该档上限交易日数（实际取可用长度，不足时如实标注）
HORIZONS = [
    (5, "短期", "1–5 个交易日", "方向转折与脉冲；逐日申赎噪声大，需连续几天同向才成信号"),
    (20, "中期", "5–20 个交易日", "约 1 个月，<b>被动资金趋势确认的主力窗口</b>"),
    (60, "长期", "20–60 个交易日", "约一个季度，看资金流向与价格是否背离"),
    (250, "超长期", "60–250 个交易日", "约一年，判断被动资金的大周期位置（国家队增持多发生在此尺度）"),
]


# ══════════════════════════════════════════════════════════════════════
# 数据加载与派生
# ══════════════════════════════════════════════════════════════════════
def load_snapshot() -> dict:
    if not DATA.exists():
        sys.exit(f"❌ 缺少 {DATA}\n   请先取数：python get-data/fetch_etf_flow.py")
    try:
        d = json.load(open(DATA))
    except json.JSONDecodeError as e:
        sys.exit(f"❌ {DATA} 不是合法 JSON（{e}）\n   请重跑：python get-data/fetch_etf_flow.py")
    if not d.get("daily"):
        sys.exit(f"❌ {DATA} 的 daily 为空\n   请先取数：python get-data/fetch_etf_flow.py")
    return d


def build_series(daily: list, watch: dict):
    """逐日聚合 + 日度净申购（净申购 = Σ Δ份额 × 当日价格，按标的逐个算再相加）。

    宽基核心 = `group` 以「宽基」开头的那些（当前 16 只 / 7 个指数：沪深300 / 上证50 / 中证500 /
               中证1000 / 创业板 / 创业板50 / 科创50）—— **只数一律由 `core_scope()` 现算，别写死**；
    样本 = 观察清单全部标的（核心 + 风格 / 行业 / 跨境对照）。

    ⚠️⚠️ **净申购必须按「同一组成分」算**（2026-10-24 修）：
      原实现只算了一份 `net`（遍历当日全部 16 只），却被所有标着「宽基核心」的地方消费 ——
      而份额/规模变化只算 **core** → **柱与线不同口径**，
      「规模变化 = 份额 + 价格 + 交叉」那行的交叉项更是把 8 只的规模差减去 16 只的资金流，纯属错乱。
      实测 2026-10-23（当时核心尚为 8 只、全样本 16 只）：核心 **277.6 亿** vs 全样本 **390.5 亿**，差 112.9 亿。
      —— 差这么多却只标一个「宽基核心」，会把成长类的申购额算到国家队通道头上。
      → 现改为**两份并存**：`net` / `price_eff` / `cross` = **core**（与 core_shares / core_scale 同口径、可自洽对账），
        `net_all` / `price_eff_all` = **全样本**（仅供「核心 vs 对照」参照，不参与核心结论）。
      📌 **通用：一个聚合值被多个标签消费时，先确认每个标签的「成分范围」是不是同一个** ——
        成分不同却共用一份数，是被标签掩盖的口径错误，看数字永远发现不了。
    """
    core = [c for c, m in watch.items() if m["group"].startswith("宽基")]
    ids = list(watch)

    def agg(day, codes, key):
        return sum(day["rows"][c][key] for c in codes if c in day["rows"])

    # 沪深300 头部（跟踪沪深300 的那几只，当前 4 只）—— 「占指数总市值」那张图专供
    head300 = [c for c, m in watch.items() if m["group"] == "宽基·沪深300"]

    def agg_amt(day, codes):
        """成交额合计；**一只都没有则 None**（不能返回 0，否则图上会画出假的「零成交」）"""
        vals = [day["rows"][c]["amt"] for c in codes
                if c in day["rows"] and day["rows"][c].get("amt")]
        return sum(vals) if vals else None

    series = [{
        "date": x["date"],
        "core_shares": agg(x, core, "shares"), "core_scale": agg(x, core, "scale"),
        "all_shares": agg(x, ids, "shares"), "all_scale": agg(x, ids, "scale"),
        "n": len(x["rows"]),
        "hs300": x.get("hs300"),                         # 对照基准（缺则图上不画，见 block_chart）
        "h300_scale": agg(x, head300, "scale"),           # 沪深300 头部 ETF 合计规模（元）
        "h300_shares": agg(x, head300, "shares"),         # 合计份额（份）—— 供「占比≈份额×常数」自检用
        "h300_amt": agg_amt(x, head300),                  # 合计成交额（元）
        "mktcap": x.get("hs300_mktcap"),                  # 沪深300 总市值（元，见 README 边界）
    } for x in daily]

    # 日度净申购 / 价格贡献（**core 与 all 各算一份**，见 docstring 的 ⚠️）
    for i in range(1, len(series)):
        cur, prev = daily[i]["rows"], daily[i - 1]["rows"]
        common = set(cur) & set(prev)
        for tag, codes in (("", core), ("_all", [c for c in ids])):
            net = price_eff = 0.0
            for c in (common & set(codes)):
                ds = cur[c]["shares"] - prev[c]["shares"]
                net += ds * cur[c]["price"]                    # 份额贡献 = 真资金
                price_eff += prev[c]["shares"] * (cur[c]["price"] - prev[c]["price"])
            series[i]["net" + tag] = net
            series[i]["price_eff" + tag] = price_eff
        # 交叉项只在 core 上定义（与 core_scale 同口径，三项才能加得上）
        series[i]["scale_chg"] = series[i]["core_scale"] - series[i - 1]["core_scale"]
        series[i]["cross"] = (series[i]["scale_chg"] - series[i]["net"]
                              - series[i]["price_eff"])        # 交叉项（Δ份额 × Δ价格）
    return core, series


def net_rank(series: list, w: int, v: float):
    """当前 w 日累计净申购 在「全部等长滚动窗口」中的分位（自建口径）。

    样本 < 3 时返回 None（窗口长到与全序列同量级时分位没有意义）。
    """
    nets = [x["net"] for x in series if "net" in x]
    if len(nets) < w + 2:
        return None
    rolls = [sum(nets[i - w:i]) for i in range(w, len(nets) + 1)]
    if len(rolls) < 3:
        return None
    return round(sum(1 for r in rolls if r <= v) / len(rolls) * 100)


def horizon_items(series: list):
    """短 / 中 / 长 / 超长期四档解读（全部由数据算出）。

    窗口长度取该档上限与**可用长度**的较小值：数据只有 250 天时，超长期窗口实际是 249 日
    （日度净申购需前一日，故比交易日数少 1）；不足则如实标注「数据不足」而不是硬算。
    """
    dates = [x["date"] for x in series]
    edges = [x for x in series if "net" in x]                 # 从第 2 天起才有日度净申购
    items = []
    for w, period, rng, hint in HORIZONS:
        need = min(w, 20)                                     # 至少要有 20 个交易日才给结论
        if len(edges) < need:
            items.append(dict(period=period, range=rng, verdict="数据不足", cls="num-zero",
                              rank=None, rows=[("需要", f"≥{need} 个交易日", ""),
                                               ("已有", f"{len(edges)} 个交易日", "")],
                              take=f"⏳ <b>样本不足</b>：本档需 ≥{need} 个交易日，当前仅 {len(edges)} 天。"
                                   f"继续每日更新即可自动填充。"))
            continue
        use = min(w, len(edges))
        seg = edges[-use:]
        start = series[dates.index(seg[0]["date"]) - 1]        # 窗口起点（前一日，用于算变化）
        net = sum(x["net"] for x in seg)
        price_eff = sum(x["price_eff"] for x in seg)
        cross = sum(x["cross"] for x in seg)
        scale_chg = series[-1]["core_scale"] - start["core_scale"]
        share_chg = series[-1]["core_shares"] - start["core_shares"]
        share_pct = share_chg / start["core_shares"] * 100 if start["core_shares"] else 0
        rank = net_rank(series, use, net)
        strength = ("—" if rank is None else
                    "历史极强" if rank >= 90 else "历史偏强" if rank >= 70 else
                    "历史极弱" if rank <= 10 else "历史偏弱" if rank <= 30 else "历史中位")

        state = "净申购" if net > 0 else ("净赎回" if net < 0 else "持平")
        cls = "num-up" if net > 0 else ("num-down" if net < 0 else "num-zero")
        rows = [
            ("宽基核心净申购", f"{net / E8:+,.1f} 亿", cls),
            ("宽基核心份额变化", f"{share_chg / E8:+,.1f} 亿份（{share_pct:+.2f}%）", cls),
            ("规模变化", f"{scale_chg / E8:+,.1f} 亿", ""),
            ("＝份额+价格+交叉", f"{net / E8:+,.0f} / {price_eff / E8:+,.0f} / {cross / E8:+,.0f}", ""),
            ("净申购历史分位", f"{rank}%（{strength}）" if rank is not None else "--（样本不足）", ""),
            ("区间", f"{start['date']} ~ {series[-1]['date']}（{use} 日"
                     + ("，数据起点限制" if use < w else "") + "）", ""),
        ]
        items.append(dict(period=period, range=rng, verdict=state, cls=cls, rank=rank, rows=rows,
                          take=f"{take_text(net, price_eff, rank)}<br>"
                               f"💡 <b>本档用于</b>：{hint}"))
    return items


def take_text(net, price_eff, rank):
    """一句话解读：先看「真资金 vs 市值涨跌」的方向，再看强度"""
    if net and price_eff:
        if net > 0 > price_eff:
            head = "份额在增、价格在跌 —— <b>这是净申购最干净的形态</b>：钱是主动进来的，不是市值涨出来的"
        elif net < 0 < price_eff:
            head = "份额在减、价格在涨 —— <b>典型的「规模看着涨、其实在赎回」</b>，只看规模会读反方向"
        elif net > 0:
            head = "份额与价格同增，规模增长里既有真资金也有市值贡献，需按拆解分别读"
        else:
            head = "份额与价格同减，规模缩水被双重放大"
    else:
        head = "方向信号明确"
    if rank is None:
        return head + "。"
    return head + f"。当前累计净申购处于历史 <b>{rank}%</b> 分位。"


def summary_line(items):
    """综合判断：四档是否同向 / 长短是否背离"""
    ok = [x for x in items if x["verdict"] in ("净申购", "净赎回", "持平")]
    if len(ok) < 2:
        return "⏳ 可用窗口不足，暂不出综合判断 —— 持续每日更新后再看。"
    vs = [x["verdict"] for x in ok]
    if len(set(vs)) == 1:
        return (f"四个周期<b>完全同向</b>（{vs[0]}）：被动资金的申赎方向从短期贯穿到一年维度，"
                f"信号置信度最高，通常对应趋势的延续段。")
    if ok[0]["verdict"] != ok[-1]["verdict"]:
        return (f"<b>长短背离</b>：短期 {ok[0]['verdict']}、超长期 {ok[-1]['verdict']}。"
                f"被动资金常在指数下跌中被「逆势申购」——若短期为净申购、超长期为净赎回，"
                f"多属下跌趋势中的托底/承接；反之则要警惕是长期撤离途中的短线回补。"
                f"⚠️ 份额本身<b>不区分申赎主体</b>（国家队只是其中最受关注的一类），"
                f"结论需与公告、其他模块交叉验证。")
    return (f"周期之间分化（" + "｜".join(f"{x['period']}{x['verdict']}" for x in ok)
            + "）：以中期（20 日）为主、超长期定基调，不要用单周数据推翻季度趋势。")


# ══════════════════════════════════════════════════════════════════════
# 页面区块
# ══════════════════════════════════════════════════════════════════════
def _xcheck_line(m, sep="｜"):
    """push2 `f38` 对账那一行 —— **必须区分「同日」与「有日期差」**。

    ⚠️ 为什么不能只写「最大偏差 X%」：`f38` 是**当前快照**，而交易所份额必然落后
    （沪盘后较晚、深 T+1）→ 两者常不在同一观测日，此时偏差里混着「份额本来就在变」，
    **不是口径结论**。实测 2026-10-21 就出现「最大偏差 13.8%」挂在页头，看着像口径崩了。
    📌 只有 `xcheck_gap == 0`（份额末日 == 快照观测日，即当晚 22:00 后跑）才是真正的口径校验；
    有日期差时降级为「参考偏差」并写明差几天；基准日未记录（老数据）也如实说明。
    ⚠️ **方向不一定是「交易所落后」**（2026-12-12 踩到）：周末/盘前跑时 push2 的 `f38` 会停在 T-1，
    是**快照落后于交易所**。故取数层改为**实测**快照观测日并写入 `xcheck_snap`，这里照实写、不猜方向。
    """
    x = m.get("xcheck")
    if x is None:
        # ⚠️ **「没有偏差」和「没做对账」必须区分**（2026-12-12 加）：取数层会因源不可用而**主动清空**
        #    `xcheck`（宁可显示未对账，也不留无出处数字）。若这里直接返回空串，读者只会看到
        #    评级条上「曾逐只对齐到 0.0%」那句，误以为本期也校验过 —— 与「删掉字段等于没问题」同病。
        #    故有 `xcheck_note` 就如实写出来（含原因与日期），没有才留空。
        note = m.get("xcheck_note")
        return f"{sep}本期<b>未做份额对账</b>（{note}）" if note else ""
    gap, dt, sn = m.get("xcheck_gap"), m.get("xcheck_date"), m.get("xcheck_snap")
    if gap == 0:
        return (f"{sep}与 push2 f38 <b>交叉校验最大偏差 {x}%</b>"
                f"（同一观测日 {dt} → 口径一致）")
    if gap:
        # ⚠️ 快照可能是**落后**交易所（周末/盘前跑时 push2 停在 T-1），不是「交易所落后快照」。
        #    `xcheck_snap` 是**实测**出来的快照观测日，有它就照实写，别再猜方向。
        who = (f"push2 快照实测停在 <b>{sn}</b>，交易所已到 <b>{dt}</b>" if sn
               else f"基准 {dt}，与快照相差 <b>{gap}</b> 个交易日")
        return (f"{sep}与 push2 f38 <b>参考偏差 {x}%</b>（{who} "
                f"→ 含日期错配，<b>不作口径结论</b>）")
    return f"{sep}与 push2 f38 <b>参考偏差 {x}%</b>（基准日未记录，可能含日期错配）"


def block_rating(d):
    m = d.get("meta", {})
    return rate_strip(
        "📋 <b>数据评级</b>　" + rate_tags(RATE, RATE_DESC)
        + f"<br>· <b>数据源</b>：沪深交易所官方日频份额披露；<b>抓取 <b>{m.get('built', '未知')}</b></b>"
          f"｜区间 <b>{(m.get('range') or ['', ''])[0]} ~ {(m.get('range') or ['', ''])[1]}</b>"
          f"（{m.get('days', len(d['daily']))} 个交易日）"
        + _xcheck_line(m)
        + "<br>· <b>准确性边界</b>：份额是交易所原始观测值，但<b>净申购为推算值</b>；"
          "份额<b>不区分申赎主体</b>（国家队 / 其他机构 / 个人都可能申赎同一只 ETF）。")


def core_scope(watch):
    """→ (指数名列表, 核心只数, 对照只数)。**别硬编码「共 8 只 / 4 个指数」** —— 清单一改就会错。"""
    idx, n_core, n_other = [], 0, 0
    for _, m in (watch or {}).items():
        g = m.get("group", "")
        if g.startswith("宽基"):
            n_core += 1
            name = g.split("·")[-1]
            if name not in idx:
                idx.append(name)
        else:
            n_other += 1
    return idx, n_core, n_other


def block_cards(series, watch=None):
    last = series[-1]
    net_core = last.get("net")
    net_all = last.get("net_all")
    diff = (net_all - net_core) if (net_core is not None and net_all is not None) else None
    idx, n_core, n_other = core_scope(watch)
    scope = (" / ".join(idx) + f" 共 {n_core} 只") if idx else f"核心 {n_core} 只"
    return cards([
        ("宽基核心规模", f"{last['core_scale'] / E8:,.0f} 亿", scope),
        ("样本合计规模", f"{last['all_scale'] / E8:,.0f} 亿",
         f"{last['n']} 只 ETF 合计（核心 {n_core} 只 + 对照 {n_other} 只：风格/行业/跨境）"),
        ("宽基核心净申购", f"{net_core / E8:+,.1f} 亿" if net_core is not None else "--",
         f"核心 {n_core} 只，Δ份额 × 当日价格 —— 真正的资金进出"
         + (f"；全部 {last['n']} 只为 {net_all / E8:+,.1f} 亿（差 {diff / E8:+,.1f} 亿来自对照那 {n_other} 只）"
            if diff is not None else ""),
         "" if net_core is None else ("num-up" if net_core > 0 else "num-down")),
        ("宽基核心份额", f"{last['core_shares'] / E8:,.1f} 亿份",
         f"较样本起点（{series[0]['date']}）{(last['core_shares'] / series[0]['core_shares'] - 1) * 100:+.1f}%"),
    ])


def block_horizon(items):
    out = section("🧭 多周期解读（短 / 中 / 长 / 超长期）")
    out += horizon_block(items)
    out += note(
        "🧭 <strong>怎么用这四档</strong>：同一份申赎数据，<strong>换窗口读出的结论可能完全不同</strong>——"
        "所以先分档、再下结论。<strong>短期（1–5 日）噪声最大</strong>，逐日申赎受套利与调仓影响；"
        "<strong>中期（5–20 日）是被动资金趋势确认的主力窗口</strong>；长期（20–60 日）看资金与价格是否背离；"
        "超长期（60–250 日）定大周期位置 —— <strong>国家队级别的增持多发生在这个尺度上</strong>。<br>"
        "💰 <strong>本模块的核心纪律</strong>：<strong>规模变化 = 份额贡献（真资金）+ 价格贡献（市值涨跌）+ 交叉项</strong>。"
        "每档都把这三个数并排给出 —— 只看规模变化，会把市值涨跌当成资金流入，<strong>方向都可能读反</strong>。<br>"
        "📍 <strong>分位</strong>：把「历史全部等长窗口的累计净申购」排序，看当前值排第几百分位；"
        "窗口长到与全序列同量级时样本不足，显示 <code>--</code>（<strong>绝对值无意义，分位才有</strong>）。<br>"
        f"⚠️ <strong>本页综合判断</strong>：{summary_line(items)}")
    return out


def _combo_script(pfx, canvas_id, labels, nets, line, line_label, line_color,
                  line_axis, bound, lo, hi, idx, has_idx, i_lo, i_hi):
    """一张「柱 = 净申购 + 线 = 存量指标（+ 线 = 沪深300）」组合图的 `<script>` 块。

    ⚠️ **每张图各自独立的 `<script>`**（项目约定）：同一个 `<script>` 里 `new Chart` 两次，
       第二个会**静默失败**（canvas 停在默认 300×150），且不报错 —— 极难发现。
    ⚠️ `pfx` 必须全局唯一：两张图结构相同但**不能共用 var**，否则后建的图会把前一张的数据
       覆盖成同一份（看起来「两张图一模一样」，实则是同一个数组）。
    """
    sets = [
        "    { label:'核心净申购(亿)', data:%s_NET, yAxisID:'y2', order:3,"
        " backgroundColor:'rgba(184,117,20,0.8)' }" % pfx,
        "    { type:'line', label:'%s', data:%s_LINE, borderColor:'%s',"
        " backgroundColor:'%s', borderWidth:1.6, pointRadius:0, tension:0.2,"
        " yAxisID:'y1', order:2 }" % (line_label, pfx, line_color, line_color),
    ]
    scales = [
        "      y1:{ position:'right', min:%s_LO, max:%s_HI, beginAtZero:false," % (pfx, pfx),
        "           ticks:{ color:'%s', font:{size:10}, maxTicksLimit:7 }," % line_color,
        "           grid:{ drawOnChartArea:false },",
        "           title:{ display:true, text:'%s', color:'%s', font:{size:10} } }," % (line_axis, line_color),
        "      y2:{ display:false, suggestedMin:-%s_BOUND, suggestedMax:%s_BOUND }" % (pfx, pfx),
    ]
    tip = "c.dataset.label+': '+c.parsed.y"
    if has_idx:
        sets.append(
            "    { type:'line', label:'沪深300', data:%s_IDX, borderColor:'#993C1D',"
            " backgroundColor:'#993C1D', borderWidth:1.6, pointRadius:0, tension:0.2,"
            " yAxisID:'y', order:1 }" % pfx)
        scales[-1] += ","
        scales += [
            "      y:{ position:'left', min:%s_I_LO, max:%s_I_HI, beginAtZero:false," % (pfx, pfx),
            "          ticks:{ color:'#993C1D', font:{size:10}, maxTicksLimit:7,",
            "                  callback:function(v){ return v.toLocaleString(); } },",
            "          grid:{ color:'rgba(31,41,55,0.09)' },",
            "          title:{ display:true, text:'沪深300（区间缩放）', color:'#993C1D',"
            " font:{size:10} } }",
        ]
        tip = ("c.dataset.yAxisID==='y'"
               " ? c.parsed.y.toLocaleString(undefined,{minimumFractionDigits:2,"
               "maximumFractionDigits:2}) : c.parsed.y")
    return ("<script>\n"
            + js_var(f"{pfx}_LABELS", labels) + "\n"
            + js_var(f"{pfx}_NET", nets) + "\n"
            + js_var(f"{pfx}_LINE", line) + "\n"
            + (js_var(f"{pfx}_IDX", idx) + "\n" if has_idx else "")
            + f"var {pfx}_BOUND = {bound}, {pfx}_LO = {lo}, {pfx}_HI = {hi}"
            + (f", {pfx}_I_LO = {i_lo}, {pfx}_I_HI = {i_hi};\n" if has_idx else ";\n")
            + f"new Chart(document.getElementById('{canvas_id}'), {{ type:'bar',\n"
            + f"  data:{{ labels:{pfx}_LABELS, datasets:[\n"
            + ",\n".join(sets) + "\n  ]},\n"
            + "  options:{ responsive:true, maintainAspectRatio:false,\n"
            + "    interaction:{mode:'index',intersect:false},\n"
            + "    plugins:{ legend:{ labels:{ color:'#3f5165', font:{size:11}, boxWidth:12 } },\n"
            + "      tooltip:{ callbacks:{ label:function(c){ return"
            + " c.dataset.label+': '+(" + tip + "); } } } },\n"
            + "    scales:{\n"
            + "      x:{ ticks:{ color:'#6b7a8d', font:{size:10}, autoSkip:true,"
              " maxTicksLimit:14, maxRotation:0 },\n"
            + "          grid:{ color:'rgba(31,41,55,0.09)' } },\n"
            + "\n".join(scales) + "\n"
            + "    } } });\n</script>")


def block_chart(series, watch=None):
    """④ 组合图 **两张，结构完全一致、只换折线口径**：
       上 = 柱 净申购 + 线 **存量份额**（亿份） + 线 沪深300
       下 = 柱 净申购 + 线 **存量金额**（亿元 = 份额 × 收盘价） + 线 沪深300

    图上三件东西回答三个不同问题：
      柱（净申购）= 真资金进出｜线（存量）= 被动资金体量｜线（沪深300）= 价格环境。
    柱在两张图里是**同一份数**；换的只是「存量」用什么量。

    ⚠️ **为什么主看「份额」而不是「金额」**（2026-10-15 应要求改）：
      金额 = 份额 × 净值，**会被价格涨跌污染** —— 份额没动、价格跌了，金额也变小，
      读起来像「资金在撤」；份额则**只随申赎变化**，正是本模块「规模变化 ≠ 资金流入」
      这条纪律的直接体现。若遇到「价格大幅波动而份额平稳」的区间，两者会明显背离，
      那时份额才是真信号。

    ⚠️ **2026-11-20 应要求加挂第二张（存量金额）**：不是要改口径，而是让两条存量线**并排看**——
      **同涨同跌 = 申赎主导；一涨一跌 = 价格在作怪**。单看金额会把「价格下跌」读成赎回，
      单看份额又看不出「体量到底缩了多少」，两张并排才两头都占。
      📌 两张图必须**同 x 轴、同柱、同沪深300 轴**，否则「并排对照」不成立。

    对照读法：指数跌而柱为正 = <b>逆势申购</b>（托底/承接特征）；指数涨而柱为负 = 上涨中撤离。
    两条折线的轴都按区间缩放（项目约定：看变化的图不从 0 起），绝对水位看上方卡片。
    沪深300 缺数据时（旧快照未重取）自动降级为「只画存量线」，不留空轴。
    """
    labels = [x["date"] for x in series]
    nets = [round(x["net"] / E8, 1) if "net" in x else None for x in series]
    share = [round(x["core_shares"] / E8, 1) for x in series]      # 份额（亿份）
    amount = [round(x["core_scale"] / E8, 1) for x in series]      # 金额（亿元）
    idx = [x.get("hs300") for x in series]
    has_idx = any(v is not None for v in idx)
    span = max([abs(v) for v in nets if v is not None] or [100])
    bound = round(span * 1.15 / 50) * 50
    lo, hi = tight_bounds(share, step=200)
    a_lo, a_hi = tight_bounds(amount, step=1000)                   # 金额量级比份额大两个数量级
    i_lo, i_hi = tight_bounds(idx, step=20) if has_idx else (0, 1)

    extra = f"｜线：沪深300（区间 {i_lo:,} ~ {i_hi:,}）" if has_idx else ""
    core_idx, core_n, _ = core_scope(watch)
    out = section(f"宽基核心 ETF（{core_n} 只 / {len(core_idx)} 个指数）：存量份额 / 存量金额 vs 净申购"
                  + ("（对照沪深300）" if has_idx else "")
                  + f"（{series[0]['date']} ~ {series[-1]['date']}，{len(series)} 个交易日）")
    out += '<div class="chart-grid">' + chart_block(
        "chart-etf",
        f"柱：当日净申购（亿元，Δ份额 × 价格，<b>核心 {core_n} 只</b>）｜线：存量份额（亿份，<b>同样 {core_n} 只</b>，区间 {lo:,} ~ {hi:,}）{extra}　"
        "⚠️ 折线轴按区间缩放、<b>非从 0 起</b>，读绝对值请看上方卡片",
        400, "宽基 ETF 存量份额、净申购与沪深300走势组合图") + "</div>"
    out += _combo_script("E", "chart-etf", labels, nets, share, "核心存量份额(亿份)",
                         "#7c3aed", "存量份额(亿份，区间缩放)",
                         bound, lo, hi, idx, has_idx, i_lo, i_hi)
    out += '<div class="chart-grid">' + chart_block(
        "chart-etf-amt",
        f"柱：当日净申购（亿元，<b>与上图同一份数</b>）｜线：存量金额（亿元 = 份额 × 收盘价，<b>同样 {core_n} 只</b>，区间 {a_lo:,} ~ {a_hi:,}）{extra}　"
        "⚠️ 折线轴按区间缩放、<b>非从 0 起</b>；金额含价格涨跌、<b>不是纯资金流</b>",
        400, "宽基 ETF 存量金额、净申购与沪深300走势组合图") + "</div>"
    out += _combo_script("EA", "chart-etf-amt", labels, nets, amount, "核心存量金额(亿元)",
                         "#0f766e", "存量金额(亿元，区间缩放)",
                         bound, a_lo, a_hi, idx, has_idx, i_lo, i_hi)
    s_pct = (series[-1]["core_shares"] / series[0]["core_shares"] - 1) * 100
    a_pct = (series[-1]["core_scale"] / series[0]["core_scale"] - 1) * 100
    out += note(
        "📐 <b>两张图的关系</b>：柱（净申购）两张完全相同，换的只是折线 —— "
        "<b>份额只随申赎变化</b>，<b>金额 = 份额 × 收盘价</b>，还额外含着价格涨跌。"
        f"本区间内 份额 <b>{s_pct:+.1f}%</b>、金额 <b>{a_pct:+.1f}%</b>"
        f"（相差 <b>{a_pct - s_pct:+.1f}</b> 个百分点 ≈ 价格贡献）："
        "方向一致时两张图讲同一个故事；<b>一涨一跌时，只有份额那条能当资金信号</b>，"
        "金额那条反映的是「账户里市值多少」，跌了不等于钱撤了。<br>"
        "📌 <b>看哪张</b>：判断<b>资金进出</b>看上面那张（份额 + 柱）；判断<b>体量/占比</b>"
        "（如「国家队手里那 1 万亿涨到多少了」）看下面那张（金额）。"
        "两者差距被拉开，本身就是「这段时间是价格在动、不是钱在动」的证据。")
    return out


def block_300_penetration(series, watch=None, meta=None):
    """⑤ 沪深300 头部 ETF：规模 / 成交额 占指数总市值的比重（双轴，均为 %）

    **回答的问题**：被动资金在沪深300 这块「盘子里」占多大、交易活跃度相对市值多高。
      · 线1 **规模占比** = 头部 ETF 合计规模 ÷ 沪深300 总市值     → 存量渗透率（被动化程度）
      · 线2 **成交额占比** = 头部 ETF 当日成交额 ÷ 沪深300 总市值 → 流量活跃度

    ⚠️ **为什么这两条线值得同图看**（量级差约 80 倍，故各自成轴）：
      规模占比讲「已经搬进来多少钱」，成交额占比讲「今天在 ETF 上换手了多少」。
      规模占比平、成交额占比飙 → 老钱没动、只是交易变热（多为短线/套利）；
      规模占比升、成交额占比平 → 有配置型资金在持续搬入。

    ✅ **一个反直觉但重要的性质**：规模占比 ≈ 份额 × 常数。
       因为 规模 = 份额 × ETF价格、分母 = 点位 × k，而 ETF价格 ∝ 点位 → **价格涨跌几乎被分母抵消**。
       所以这条线**不是被行情带上来的**，它反映的是**份额（真实申赎）** —— 正是本模块要的「资金」而非「市值」。

    ⚠️ **分母是「点位 × 换算系数」**（`meta.mktcap`）：沪深300 总市值只有快照（东财 f116），
       历史拿不到；系数 k 每次运行按当日真实总市值校准。**趋势可靠，水平有百分之几系统误差**（成分调整漂移）。
       取不到总市值时整块隐藏，不留空图。
    """
    rows = [x for x in series if x.get("mktcap")]
    if len(rows) < 5:
        return ""
    labels = [x["date"] for x in rows]
    pen = [round(x["h300_scale"] / x["mktcap"] * 100, 3) if x.get("h300_scale") else None
           for x in rows]
    raw = [x["h300_amt"] / x["mktcap"] * 100 if x.get("h300_amt") else None for x in rows]
    # ⚠️ **成交额占比做 20 日均值**（2026-10-27 定）：单日区间 0.0045%~0.197%，相差 40 倍，
    #   原值画出来是一堆尖峰 + 其余贴底，**趋势完全看不见**（实测 1 月赎回潮期间连续放量 0.12~0.20%，
    #   近月回落到 0.01~0.06%）。做 20 日均值后既能看出「活跃度中枢在下移」，又不改写单日事实。
    trd = []
    for i in range(len(raw)):
        seg = [v for v in raw[max(0, i - 19):i + 1] if v is not None]
        trd.append(round(sum(seg) / len(seg), 4) if len(seg) >= 5 else None)
    if not any(pen) or not any(trd):
        return ""
    p_lo, p_hi = tight_bounds(pen, step=0.05)
    t_lo, t_hi = tight_bounds(trd, step=0.005)
    # 比率不可能为负：轴下界触到 0 就别再外扩成负值（否则刻度出现 -0.015% 这种无意义数字）
    t_lo, p_lo = max(0, t_lo), max(0, p_lo)
    head300 = [c for c, m in (watch or {}).items() if m.get("group") == "宽基·沪深300"]
    m = meta or {}
    mkt = m.get("mktcap") or {}
    src = {"eastmoney": "东财日K（真实成交额）",
           "mixed": "东财日K + 少量近似",
           "tencent_approx": "腾讯成交量 × 100 × 收盘价（近似，误差 &lt;1%）"}.get(
        m.get("amt_source"), "—")
    last = rows[-1]
    pen_last = last["h300_scale"] / last["mktcap"] * 100 if last.get("h300_scale") else None
    trd_last = last["h300_amt"] / last["mktcap"] * 100 if last.get("h300_amt") else None
    first = next((x for x in rows if x.get("h300_scale")), None)
    pen_first = first["h300_scale"] / first["mktcap"] * 100 if first else None

    out = section(f"沪深300 头部 ETF：规模 / 成交额 占指数总市值的比重"
                  f"（{rows[0]['date']} ~ {rows[-1]['date']}，{len(rows)} 个交易日）")
    out += ('<div class="chart-grid">' + chart_block(
        "chart-300etf",
        f"分子 = 跟踪沪深300 的 <b>{len(head300)} 只头部 ETF</b>（{'/'.join(head300)}）合计；"
        f"分母 = 沪深300 <b>总市值</b>（现约 {mkt.get('anchor_mv', 0) / 1e12:,.2f} 万亿）　"
        f"｜左轴：规模占比（%，区间 {p_lo} ~ {p_hi}）｜右轴：成交额占比（<b>20 日均值</b>，%，区间 {t_lo} ~ {t_hi}）　"
        "⚠️ 两轴各自区间缩放"
        + ("（均<b>非从 0 起</b>）" if p_lo > 0 and t_lo > 0 else
           "（左轴非从 0 起，<b>右轴下界已到 0</b>）"),
        380, "沪深300 头部 ETF 规模与成交额占指数总市值的比重趋势图") + "</div>")

    out += ("<script>\n"
            + js_var("P_LABELS", labels) + "\n"
            + js_var("P_PEN", pen) + "\n"
            + js_var("P_TRD", trd) + "\n"
            + f"var P_LO = {p_lo}, P_HI = {p_hi}, T_LO = {t_lo}, T_HI = {t_hi};\n"
            + "new Chart(document.getElementById('chart-300etf'), { type:'line',\n"
            + "  data:{ labels:P_LABELS, datasets:[\n"
            + "    { label:'规模占指数总市值(%)', data:P_PEN, borderColor:'#7c3aed',\n"
            + "      backgroundColor:'rgba(124,58,237,0.10)', fill:true, borderWidth:1.8,\n"
            + "      pointRadius:0, tension:0.2, yAxisID:'y' },\n"
            + "    { label:'成交额占比 20日均值(%)', data:P_TRD, borderColor:'#b87514',\n"
            + "      backgroundColor:'#b87514', borderWidth:1.5, borderDash:[5,3],\n"
            + "      pointRadius:0, tension:0.2, yAxisID:'y2' }\n"
            + "  ]},\n"
            + "  options:{ responsive:true, maintainAspectRatio:false,\n"
            + "    interaction:{mode:'index',intersect:false},\n"
            + "    plugins:{ legend:{ labels:{ color:'#3f5165', font:{size:11}, boxWidth:12 } },\n"
            + "      tooltip:{ callbacks:{ label:function(c){ return c.dataset.label+': '+\n"
            + "        c.parsed.y.toFixed(c.dataset.yAxisID==='y'?3:4)+'%'; } } } },\n"
            + "    scales:{\n"
            + "      x:{ ticks:{ color:'#6b7a8d', font:{size:10}, autoSkip:true,\n"
            + "          maxTicksLimit:14, maxRotation:0 },\n"
            + "          grid:{ color:'rgba(31,41,55,0.09)' } },\n"
            + "      y:{ position:'left', min:P_LO, max:P_HI, beginAtZero:false,\n"
            + "          grid:{ color:'rgba(31,41,55,0.09)' },\n"
            + "          ticks:{ color:'#7c3aed', font:{size:10}, maxTicksLimit:7,\n"
            + "                   callback:function(v){ return v.toFixed(2)+'%'; } },\n"
            + "          title:{ display:true, text:'规模占比(%，区间缩放)', color:'#7c3aed',\n"
            + "                  font:{size:10} } },\n"
            + "      y2:{ position:'right', min:T_LO, max:T_HI, beginAtZero:false,\n"
            + "          grid:{ drawOnChartArea:false },\n"
            + "          ticks:{ color:'#b87514', font:{size:10}, maxTicksLimit:7,\n"
            + "                   callback:function(v){ return v.toFixed(3)+'%'; } },\n"
            + "          title:{ display:true, text:'成交额占比 20日均值(%，区间缩放)', color:'#b87514',\n"
            + "                  font:{size:10} } }\n"
            + "    } } });\n</script>")

    # 一句话读数（用数据说话，不硬编码结论）
    # ⚠️ 两个口径必须分开写：图上那条是 **20 日均值**，而「当日」是单日值 —— 混在一起会让人
    #    拿两个不同的数对比（实测差 3~5 倍）。
    trd_avg_last = trd[-1]
    txt = (f"<br>📌 <b>当前值</b>：规模占指数总市值 <b>{pen_last:.3f}%</b>"
           + (f"（区间起点 {pen_first:.3f}%，{(pen_last / pen_first - 1) * 100:+.1f}%）"
              if pen_first else "")
           + f"｜成交额占比：当日 <b>{trd_last:.4f}%</b>（≈ 市值万分之 {trd_last * 100:.2f}）、"
             f"20 日均值 <b>{trd_avg_last:.4f}%</b>（图中那条线）。")
    # ✅ 「占比 ≈ 份额 × 常数」的自检：常数 c = 占比 ÷ 份额（亿份）。
    #    1 年窗口内 c 几乎恒定；拉到 3 年后 c 有可见漂移（ETF 分红 + k 随成分调整）——
    #    **必须把漂移量算出来写明白**，否则「用首末占比比值当份额变化」会悄悄差几个点。
    c_pts = [(x["date"], (x["h300_scale"] / x["mktcap"] * 100) / (x["h300_shares"] / E8) * 100)
             for x in rows if x.get("h300_shares") and x.get("h300_scale")]
    c_drift = (c_pts[-1][1] / c_pts[0][1] - 1) * 100 if len(c_pts) > 1 else None
    yrs = (datetime.strptime(labels[-1], "%Y-%m-%d") - datetime.strptime(labels[0], "%Y-%m-%d")).days / 365.25
    txt += ("<br>🔍 <b>怎么读</b>：<b>规模占比</b>看被动资金的「存量渗透率」——"
            "它约等于「份额 × 常数」（价格涨跌被分母抵消），所以<b>上升=真有钱在往 ETF 里搬</b>，"
            "不是被行情带上来的；<b>成交额占比</b>看「流量活跃度」，飙高多为短线/套利，"
            "两条线同向上升才是「配置型资金持续进场」。")
    if c_drift is not None:
        txt += (f"<br>🧪 <b>这个「常数」到底有多稳（本图覆盖 {yrs:.1f} 年，已实测）</b>："
                f"c = 占比 ÷ 份额从 <b>{c_pts[0][1]:.4f}</b>（{c_pts[0][0]}）漂到 "
                f"<b>{c_pts[-1][1]:.4f}</b>（{c_pts[-1][0]}），累计 <b>{c_drift:+.1f}%</b>"
                f"（≈{c_drift / yrs:+.1f}%/年）。来源是 <b>ETF 分红</b>与 <b>k 随成分调整漂移</b>，"
                "不是数据错。<b>因此长周期只能用这条线看形状与方向</b>；"
                "要精确的份额变化请看上面「核心存量份额」那条线或四档卡片，"
                "<b>别拿占比的首末比值去当份额变化</b>（会差几个点）。")
    txt += ("<br>📐 <b>成交额那条线做了 20 日均值</b>：单日值区间 0.0045%~0.197%（相差 40 倍，"
            "1 月赎回潮期间连续放量），原值画出来只剩尖峰、趋势看不清 —— 均值不改变单日事实，"
            "但能看中枢；上面「当日」那个数就是未经平滑的单日值。")
    txt += (f"<br>⚠️ <b>口径与精度</b>：成交额来源 = {src}"
            f"（{len(m.get('amt_codes') or head300)} 只）；"
            f"分母为「沪深300 点位 × 换算系数」"
            f"（k = {mkt.get('k', 0):,.0f} 元/点，按 {mkt.get('anchor_date', '—')} 真实总市值校准）——"
            "总市值的历史序列拿不到（只有快照），故<b>趋势可靠、水平含百分之几系统误差</b>。")
    out += note(txt.lstrip("<br>"))
    return out


def block_table(daily, watch):

    cur = daily[-1]["rows"]
    prev = daily[-2]["rows"] if len(daily) > 1 else {}
    heads = ["分组", "代码", "名称", "收盘", "份额<br>(亿份)", "份额变化<br>(亿份)",
             "净申购<br>(亿元)", "规模<br>(亿元)", "规模变化<br>(亿元)",
             "其中<br>份额贡献", "其中<br>价格贡献"]
    trs = []
    def row_of(code, v):
        p = prev.get(code)
        ds = (v["shares"] - p["shares"]) if p else None
        net = ds * v["price"] if ds is not None else None
        sc = (v["scale"] - p["scale"]) if p else None
        pe = (p["shares"] * (v["price"] - p["price"])) if p else None
        return [v["group"], code, v["name"], plain(v["price"]),
                plain(v["shares"] / E8, "{:,.1f}"),
                plain(ds / E8, "{:+,.2f}") if ds is not None else "--",
                num_cell(net / E8, "{:+,.1f}") if net is not None else "--",
                plain(v["scale"] / E8, "{:,.0f}"),
                num_cell(sc / E8, "{:+,.1f}") if sc is not None else "--",
                num_cell(net / E8, "{:+,.1f}") if net is not None else "--",
                num_cell(pe / E8, "{:+,.1f}") if pe is not None else "--"]

    # 分组顺序 = `WATCH` 里的**首次出现顺序**（沪深300 → 上证50 → 中证500 → 中证1000 → 创业板 →
    # 创业板50 → 科创50 → 对照）。
    # ⚠️ 别用 `sorted(...)`：按字符码排会把「沪深300」甩到第 4 位、创业板插在中间，读起来毫无逻辑。
    order = []
    for m in watch.values():
        if m["group"] not in order:
            order.append(m["group"])
    for group in order:
        codes = [c for c, m in watch.items() if m["group"] == group and c in cur]
        for code in sorted(codes, key=lambda c: -cur[c]["scale"]):
            trs.append(row_of(code, cur[code]))
    out = section(f"逐只明细（{daily[-1]['date']}）")
    if len(daily) > 1:
        out += f'<div class="chart-title">上一交易日：{daily[-2]["date"]}（用于计算变化）</div>'
    return out + table(heads, trs, left_cols={1, 2})


def _coverage_note(d, series):
    """🔥 覆盖范围与遗漏自查 —— 回答「核心这些够不够、国家队买的如果不是这些怎么办」。

    ⚠️ 为什么必须摆在页面上：核心是<b>手工挑的主力通道</b>，不是全市场。
      光说「汇金基本都走宽基」不足以让人放心 —— 得<b>每天现算</b>覆盖了同标的多少份额，
      并把「最大的一只没纳入的是谁」直接点名。数字来自 `meta.coverage`（取数时实测，不是硬编码）。
    ⚠️ **表里的指数行、只数、总覆盖率全部由数据驱动**，别写死「4 个指数 / 8 只」——
      2026-10-24 把创业板 / 创业板50 / 科创50 纳入核心后，写死的文案会立刻变成假话。
    """
    m = d.get("meta", {})
    cov = m.get("coverage") or {}
    watch = d.get("watch") or {}
    rows = (d.get("daily") or [{}])[-1].get("rows", {})
    core = [(c, v.get("group", "")) for c, v in watch.items()
            if v.get("group", "").startswith("宽基")]
    if not core:
        return ""
    idx, n_core, n_other = core_scope(watch)
    names = [(c, rows.get(c, {}).get("name") or c, g.split("·")[-1]) for c, g in core]
    # 按指数分组列（比一串 16 个代码好读）
    by_idx = {}
    for c, n, g in names:
        by_idx.setdefault(g, []).append(f"{c}（{n}）")
    list_core = "；".join(f"<b>{g}</b>：" + "、".join(v) for g, v in by_idx.items())

    out = (f"🧮 <b>核心 {n_core} 只（{len(idx)} 个指数）到底是哪些、会不会漏</b>：{list_core}。<br>")
    out += (f"⚠️ 这 {n_core} 只是<b>按「同标的规模 + 近期是否有大额申购」挑的主力通道</b>（入选标准写在 "
            "<code>get-data/fetch_etf_flow.py</code> 的 <code>WATCH</code> 注释里），<b>不是全市场</b> —— "
            "同一指数还有别的管理人产品在跑，国家队也完全可能买它们。"
            "所以本页把覆盖面<b>每天现算</b>并摊开（下表），<b>而不是让你相信「这些就是全部」</b>：<br>")
    if cov.get("cover_pct") is not None:
        fams = cov.get("families") or {}
        order = {k: i for i, k in enumerate(idx)}
        trs = []
        for fam in sorted(fams, key=lambda k: order.get(k, 99)):
            f = fams[fam]
            miss = "、".join(f"{c}（{s:,.0f} 亿份）" for s, c, _ in f["top_miss"]) or "—"
            trs.append([fam, f"{f['n_core']} / {f['n']} 只",
                        f"{f['sh_core']:,.1f} / {f['sh']:,.1f} 亿份",
                        f"<b>{f['cover_pct']}%</b>" if f["cover_pct"] is not None else "--",
                        miss])
        out += table(["跟踪指数", "已纳入 / 同标的总数", "已纳入 / 同标的总份额", "份额覆盖率", "未纳入里最大的几只"],
                     trs, left_cols={0, 4})
        out += (f"<br>📊 <b>合计</b>：核心 {n_core} 只 = 这 {len(fams)} 个指数全部同标的 ETF 份额的 "
                f"<b>{cov['sh_core']:,.1f} / {cov['sh_total']:,.1f} 亿份 = {cov['cover_pct']}%</b>"
                f"（实测日 {cov['date']}）。<b>剩下那 {100 - cov['cover_pct']:.1f}% 是本页没盯的</b> —— "
                "它们同日若被大额申购，本页<strong>看不到</strong>。<br>")
        weak = sorted(((f["cover_pct"] or 0, fam) for fam, f in fams.items()))[0]
        flat = []
        for fam, f in fams.items():
            for sh_, c, n in f["top_miss"][:1]:
                flat.append((sh_, c, n, fam))
        if flat:
            flat.sort(reverse=True)
            sh_, c, n, fam = flat[0]
            out += (f"🎯 <b>最值得补的一只</b>：<b>{c}</b>（{n}，{fam}）份额 <b>{sh_:,.0f} 亿份</b>，"
                    f"是同标的里除已纳入者外最大的（覆盖最弱的指数是 <b>{weak[1]}（{weak[0]}%）</b>）。"
                    f"要提高覆盖率就把它加进 <code>WATCH</code> 再 <code>--days 250</code> 回补。<br>")
        out += (f"📌 <b>口径说明</b>：{cov.get('note', '')}。"
                f"未纳入核心的对照 {n_other} 只（红利 / 证券 / 半导体 / 纳指 / 中概互联）"
                "只作「核心 vs 全样本」参照，<b>不计入</b>上表分母。<br>")
    else:
        out += "（本次未取到全市场清单，覆盖率暂缺；接口恢复后自动补齐。）<br>"
    out += ("🀄 <b>但更要紧的一条</b>：<b>份额不区分申赎主体</b> —— 同一笔净申购可能是国家队，"
            "也可能是保险 / 理财 / 量化 / 个人。<b>没覆盖到是「看不见某些申购」，"
            "「看见了」也不等于「就是国家队」</b>。真正的主体信息只能靠<b>季频十大持有人</b>与公司公告，"
            "本页给的是「被动资金合计方向」这个更粗但更及时的量。<br>")
    return out


def _split_note(m):
    """份额折算/拆分还原的披露（数据来自 `meta.split_adj`，由取数时自动识别 + 不复权价核对）。"""
    ev = m.get("split_adj") or []
    if not ev:
        return ("，全序列<b>未检出</b>折算/拆分特征（有几笔份额单日翻倍的，但规模同步变动、不复权价无对应跳变 "
                "= <b>真实大额申购</b>）。")
    parts = "、".join(f"<b>{e['code']}</b> {e['date']} 份额 ×{e['factor']:g}"
                      f"（不复权价 {e['raw_jump_date']} ×{e['raw_ratio']:g}）" for e in ev)
    return ("。<br>🔧 <b>份额折算/拆分已自动还原</b>：" + parts +
            " —— 交易所披露的份额在这一天<b>机械跳变</b>，而前复权价是连续的（复权因子已抹平），"
            "两者相乘会把规模算错、并在当天造出一笔巨额<b>假申赎</b>"
            "（实测 510310 那天原本算出 <b>−1,655 亿</b>）。现已把跳变日前的份额<b>按 k 重述到今日口径</b>"
            "（相当于份额的「前复权」），规模、净申购、占比三处随之修正。"
            "📌 判别要过三关：份额大跳 + 前复权价不动 + <b>不复权价出现 ≈1/k 的反向跳</b> —— "
            "只有结构性的才调，真·大额申赎（如 2024-02 国家队买 512100 份额×2.33）不会被动。")


def block_notes(d, series):
    m = d.get("meta", {})
    shadow = ""
    if len(series) > 1:
        net = series[-1].get("net") or 0
        shadow = (f"<br>📌 <strong>最新一日实测拆解（{series[-2]['date']} → {series[-1]['date']}）</strong>："
                  f"宽基核心规模变化 <strong>{series[-1]['scale_chg'] / E8:+,.1f} 亿</strong>，"
                  f"其中份额贡献 <strong>{net / E8:+,.1f} 亿</strong>、"
                  f"价格贡献 <strong>{series[-1]['price_eff'] / E8:+,.1f} 亿</strong> —— "
                  f"若直接读「规模变化」，会把市值涨跌当成资金流入。")
    idx, n_core, n_other = core_scope(d.get("watch"))
    return note(
        "🧱 <strong>核心口径（2026-10-24 扩容，务必看）</strong>：原来是「沪深300 / 上证50 / 中证500 / 中证1000 共 8 只」，"
        f"现扩到 <strong>{n_core} 只 / {len(idx)} 个指数</strong>，新增了 <strong>创业板、创业板50、科创50</strong> "
        "以及之前漏掉的几只同标的主力（510310 / 159922 / 159633 / 159952 / 159949）。"
        "<br>⚠️ <strong>因此本页的绝对金额与旧版不可直接比</strong> —— 覆盖的同标的份额从 933.9 亿份扩到 2,921.4 亿份（约 3.1 倍），"
        "「净申购 X 亿」「历史分位 Y%」都会随口径一起变，<strong>不是市场突然多了 3 倍资金</strong>。"
        "看趋势形状与方向没问题，跨版本比数字要先对齐口径。<br>"
        "💡 <strong>口径</strong>：<strong>净申购 = Δ份额 × 当日价格</strong>（价格近似净值；"
        "真实申赎按当日基金份额净值 / IOPV 结算）。<strong>规模 = 份额 × 价格</strong>，"
        "所以<strong>规模变化 ≠ 资金流入</strong>——它 = 份额贡献 + 价格贡献 + 交叉项。"
        "多周期解读的每一档都把这三项拆开列出，逐只明细表也给出每只的"
        "「其中份额贡献 / 其中价格贡献」两列。" + shadow + "<br>"
        "📈 <strong>图上沪深300</strong>：把申赎方向放进价格环境里读——"
        "<strong>指数跌而柱为正 = 逆势申购</strong>（托底 / 承接特征）；"
        "<strong>指数涨而柱为负 = 上涨中撤离</strong>；同向则说明是顺势行为。"
        "指数序列与份额同源（腾讯前复权收盘），存于快照每日 <code>hs300</code> 字段，"
        "三条曲线的纵轴各自区间缩放、均<strong>非从 0 起</strong>。<br>"
        "🏛️ <strong>份额来源已升级为交易所官方</strong>：上交所「ETF产品列表-基金规模」（逐日）+ "
        "深交所「基金规模日频」（区间），<strong>单位都是份</strong>" + _xcheck_line(m, "，") + "。"
        "此前「份额无日频历史接口」的判断<b>已被实测推翻</b>，本页现可回溯到 "
        f"{(m.get('range') or ['—'])[0]}（{m.get('days')} 个交易日）。<br>"
        "🇨🇳 <strong>为什么盯宽基 ETF</strong>：汇金 / 证金增持基本都走宽基 ETF，"
        "而份额是<strong>交易所口径、日频、真实发生</strong>的数据；"
        "但⚠️ <strong>份额不区分申赎主体</strong>——「净申购」是<b>被动资金的合计方向</b>，"
        "不能直接等同于「国家队买入」，需与公告及其他模块交叉验证。<br>"
        + _coverage_note(d, series) + "<br>"
        "⚠️ <strong>已知误差</strong>：① 净值用当日收盘价近似；② 历史价格用<b>前复权</b>收盘，"
        "长序列含约 1–2% 的分红复权偏差；③ <strong>份额折算会制造假申赎</strong>："
        "取数脚本每次运行扫描单日份额异动（>30%）并按「规模是否连续 + 不复权价是否反向跳」双重判别折算特征"
        + _split_note(m) + "<br>"
        "🔗 <strong>单独更新本模块</strong>（对话命令词「更新ETF资金」）："
        "<code>python get-data/fetch_etf_flow.py</code> → <code>python etf-flow/gen_html.py</code>")


# ══════════════════════════════════════════════════════════════════════
# 装配
# ══════════════════════════════════════════════════════════════════════
def main():
    d = load_snapshot()
    daily, watch, meta = d["daily"], d["watch"], d.get("meta", {})
    core, series = build_series(daily, watch)
    items = horizon_items(series)

    body = (block_horizon(items)
            + block_chart(series, d.get("watch"))
            + block_300_penetration(series, watch, meta)
            + block_table(daily, watch)
            + block_notes(d, series))

    html = page(
        "📡 ETF 份额申赎 · 被动资金 / 国家队踪影",
        f"宽基核心 ETF 存量份额 / 存量金额 / 净申购 / 沪深300 对照 · <b>截至 {series[-1]['date']}</b> · "
        f"份额来源：沪深交易所官方日频 · 回溯 {len(series)} 个交易日",
        block_rating(d) + block_cards(series, d.get("watch")) + body, chart_js=True,
        badge=rate_tags(RATE, RATE_DESC))
    save(OUT, html)

    hs = [x["hs300"] for x in series if x.get("hs300") is not None]
    print(f"✅ 生成 {OUT}｜{len(series)} 个交易日 × {series[-1]['n']} 只"
          f"｜宽基核心 {len(core)} 只｜多周期解读 {len(items)} 档")
    if hs:
        print(f"   对照线 沪深300：{hs[0]:,.2f} → {hs[-1]:,.2f}（{(hs[-1] / hs[0] - 1) * 100:+.2f}%）")
    for x in items:
        print(f"   · {x['period']}（{x['range']}）{x['verdict']}："
              + "｜".join(f"{k}={v}" for k, v, _ in x["rows"][:3]))


if __name__ == "__main__":
    main()

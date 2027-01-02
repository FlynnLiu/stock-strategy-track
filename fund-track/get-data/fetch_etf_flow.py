#!/usr/bin/env python3
"""
宽基 ETF 份额申赎抓取（被动资金 / 国家队足迹）—— 供 etf-flow 模块使用。

为什么这是「国家队」最硬的抓手：
  汇金/证金增持基本都走宽基 ETF，而 **ETF 份额是交易所口径、日频、真实发生** 的数据。
  真口径 = 份额变化 × 当日净值（申赎净额）；**不能用「规模变化」**——规模变化含净值涨跌。

数据源（2026-09-29 实测修正，**此前「份额无日频历史接口」的判断是错的**）：
  ① **份额（主源，交易所官方，A 级）**
     - 上交所：AKShare `fund_etf_scale_sse(date=YYYYMMDD)`（上交所「ETF 产品列表-基金规模」）
       → **逐日可取**，实测可回溯到 2023-10（本项目回溯 745 个交易日 = 3 年）
     - 深交所：AKShare `fund_scale_daily_szse(start, end, symbol="ETF")`
       → **日频区间批量**（单次区间 ≤ 6 个月），一次拿回整段历史
     - 两所单位都是**份**（与 push2 `f38` 交叉校验一致，误差仅四舍五入到百位）
  ② **价格（辅助）**：腾讯 K 线前复权收盘价 → 净申购 = Δ份额 × 当日价格；规模 = 份额 × 当日价格
  ③ **当日校验（冗余源）**：push2 `f38`（份额）/ `f20`（规模）作为独立对账基准，
     每次运行都会与交易所份额比对并把最大偏差写进 meta（`xcheck` / `xcheck_date` / `xcheck_gap`）。
     ⚠️ **只有「同一个观测日」的比对才有意义** —— `f38` 是当前快照，交易所份额必然落后
     （沪盘后较晚、深 T+1）→ 有日期差时偏差里混着「份额本来就在变」，**不能据此判口径**
     （实测 2026-10-21：拿 10-19 的份额对 10-21 的快照得 13.8%，纯属错配）。
  ④ **对照基准**：沪深300（sh000300）前复权收盘 → 写进每日 `hs300`，供页面上把「申赎方向」
     与「指数走势」并排看（净申购是否与指数反向，是判断托底/撤离的关键）。

坑与口径：
- 上交所接口在**非交易日返回空表并抛 KeyError** → 必须按交易日历循环 + 容错。
- 交易所份额在**收盘后发布**，故当日盘中取不到当日值 → 本脚本以「最近一个已发布日」为数据日。
- ⚠️ **份额折算会制造假申赎**：若某日 |Δ份额/份额| 极大却「规模连续、价格反向跳变」，那是折算不是申赎。
  本脚本每次运行都会扫描单日最大份额变动并给出折算特征提示（见 `scan_jumps`），避免把折算当资金进出。

用法：
    python get-data/fetch_etf_flow.py                # 增量补齐（默认回溯 745 个交易日 ≈ 3 年）
    python get-data/fetch_etf_flow.py --days 60      # 只回溯 60 个交易日
    python get-data/fetch_etf_flow.py --rebuild      # 忽略已有数据，整段重取
    python get-data/fetch_etf_flow.py --check        # 只打印当前状态，不落盘
"""
import argparse
import json
import math
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from em_api import index_mktcap, kline_amounts, ulist   # noqa: E402
from fetch_data import kline                            # noqa: E402

OUT = ROOT / "etf-flow" / "snapshot.json"
DAYS_DEFAULT = 745           # 默认回溯交易日数（3 年 ≈ 740 个交易日，2026-10-27 由 250 上调）

# 观察清单：**宽基核心**（国家队通道，16 只 / 7 个指数）+ 对照（风格/行业/跨境，5 只）
#
# ⚠️ **入选标准**（2026-10-24 扩过一轮，别随意加）：
#   ① **属国家队常走的宽基通道**（沪深300 / 上证50 / 中证500 / 中证1000 / 创业板 / 创业板50 / 科创50）；
#   ② 且满足其一：**同标的里份额最大**，或**近期（如 10-16→10-23 那周）出现过大额申购**。
#   实测那一周全市场 Δ份额 前列：科创50 +121.0 亿份、创业板ETF易方达 +78.2、300ETF +66.9、50ETF +40.8、
#   华夏300 +32.2、**创业板50ETF华安 +31.8**、沪深300ETF嘉实 +30.6、1000ETF +28.0、
#   **HS300ETF +14.8**、**创业板ETF广发 +9.7** —— 加粗的三个当时不在清单，本次补入。
#   📌 **不追求「全市场大全」**：全市场 1,690 只 ETF 里绝大多数是行业/主题，与「国家队通道」无关；
#      本清单只求**把那几条通道的主要管理人产品覆盖到**（当前 7 个指数合计份额覆盖 86.9%）。
#   ⚠️ 新增标的须 `--days 250` 回补（份额逐日 + 前复权价格），否则序列起点不齐。
WATCH = [
    # ── 宽基核心（group 以「宽基」开头 = 进 core 聚合）──
    # ⚠️ **第三个字段是名称兜底**：push2 不可用时 `f14` 拿不到，曾经整页显示成光秃秃的代码
    #    （`510300（510300）`）。名称是**低频变化**的静态信息，写死一份比每次依赖网络稳。
    ("1.510300", "宽基·沪深300", "沪深300ETF华泰柏瑞"),
    ("1.510310", "宽基·沪深300", "沪深300ETF易方达"),
    ("1.510330", "宽基·沪深300", "沪深300ETF华夏"),
    ("0.159919", "宽基·沪深300", "沪深300ETF嘉实"),
    ("1.510050", "宽基·上证50", "上证50ETF华夏"),
    ("1.510500", "宽基·中证500", "中证500ETF南方"),
    ("1.512500", "宽基·中证500", "中证500ETF华夏"),
    ("0.159922", "宽基·中证500", "中证500ETF嘉实"),
    ("1.512100", "宽基·中证1000", "中证1000ETF南方"),
    ("0.159845", "宽基·中证1000", "中证1000ETF华夏"),
    ("0.159633", "宽基·中证1000", "中证1000ETF易方达"),
    ("0.159915", "宽基·创业板", "创业板ETF易方达"),
    ("0.159952", "宽基·创业板", "创业板ETF广发"),
    ("0.159949", "宽基·创业板50", "创业板50ETF华安"),
    ("1.588000", "宽基·科创50", "科创50ETF华夏"),
    ("1.588080", "宽基·科创50", "科创50ETF易方达"),
    # ── 对照（不进 core，只作「核心 vs 全样本」的参照）──
    ("1.510880", "对照·红利", "红利ETF华泰柏瑞"),
    ("1.512880", "对照·证券", "证券ETF国泰"),
    ("1.512480", "对照·半导体", "半导体ETF国联安"),
    ("1.513100", "对照·纳指", "纳指ETF国泰"),
    ("1.513050", "对照·中概互联", "中概互联网ETF易方达"),
]
META_WATCH = {s.split(".")[-1]: {"group": g, "market": "SH" if s.startswith("1.") else "SZ",
                                 "name": n}
              for s, g, n in WATCH}

# 需要「成交额」的标的 —— 只取**沪深300 头部**这 4 只，为「占沪深300 总市值」那张图做分子。
# ⚠️ 每只 = 1 次东财日K请求（约 1.1s 节流）→ 不要为了「以后可能用」把 21 只都拉一遍，
#    会把模块耗时从 ~20s 拉到 ~50s。要扩就改这一行。
AMT_CODES = [c for c, m in META_WATCH.items() if m["group"] == "宽基·沪深300"]

# ── 覆盖率自查：核心 16 只 vs「同标的全部 ETF」（供页面回答「会不会漏了国家队买的其它 ETF」）──
# ⚠️ 为什么要有它：核心只是**手工挑的代表**，不是全市场。用户会问「国家队买的不是这些怎么办」，
#    光嘴上说「这些是主力」不够，得**每天现算**覆盖率，把边界摊开。
# ⚠️ 为什么不能只用名称匹配：交易所简称是**缩写**（510300=「300ETF」、510330=「华夏300」、
#    510500=「500ETF」、512100=「1000ETF」、588000=「科创50」），单靠「中证500」这类关键词会漏掉最大的几只；
#    反过来「50ETF」会误伤创业板50 / 科创创业50 / A50，「500ETF」误伤中证A500，
#    更坑的是 **「科创50」里含「创50」子串**（曾把 588000 误判成创业板50）。
#    故用「**关键词 + 缩写白名单（精确等值） + 排除词**」三重规则，且**增强/价值/成长等策略指数一律排除**
#    （它们是另一个指数，不是同标的不同管理人产品）。
#    📌 **顺序有意义**：科创50 必须排在创业板50 之前（「科创50」含「创50」）；创业板50 必须排在创业板之前。
FAMILY_RULES = [
    ("科创50", dict(keys=("科创50", "科创板50"), short=(),
                   excl=("科创创业50", "增强", "成长", "价值", "低波"))),
    ("创业板50", dict(keys=("创业板50",), short=("创50", "创50ETF"),
                    excl=("科创创业50", "A50", "增强", "价值", "成长"))),
    ("创业板", dict(keys=("创业板ETF",), short=(),
                  excl=("50", "成长", "人工智能", "2年", "低波", "增强", "价值",
                        "2000", "中盘", "大盘", "医药", "新能源", "100", "ESG"))),
    ("沪深300", dict(keys=("沪深300",), short=("300ETF", "HS300ETF", "HS300", "华夏300"),
                    excl=("成长", "价值", "增强", "低波", "红利", "A300", "AH300"))),
    ("上证50", dict(keys=("上证50",), short=("50ETF",),
                   excl=("创业板50", "创50", "科创创业50", "A50", "基本面50", "50A"))),
    ("中证500", dict(keys=("中证500",), short=("500ETF",),
                    excl=("A500", "增强", "成长", "价值", "低波"))),
    ("中证1000", dict(keys=("中证1000",), short=("1000ETF",),
                     excl=("增强", "成长", "价值", "低波", "2000"))),
]


def _family_of(name: str) -> str | None:
    """基金简称 → 所属核心指数的 family（不认识则 None）。

    ⚠️ `short` 用**精确等值**而非包含：交易所简称就是 `300ETF` / `50ETF` / `1000ETF` 这种整串，
    用包含匹配会让「创业板50ETF」撞上「50ETF」。
    """
    n = (name or "").replace(" ", "")
    for fam, r in FAMILY_RULES:
        if any(x in n for x in r["excl"]):
            continue
        if any(k in n for k in r["keys"]) or n in r["short"]:
            return fam
    return None


def all_market_shares(date: str) -> dict[str, tuple[str, float]]:
    """某日**全市场** ETF 份额 → {code: (简称, 份额)}（只为覆盖率自查，失败返回 {}）

    ⚠️ 两次请求（沪 1 次 + 深 1 次区间）；**辅助环节，任何异常都降级为空**，绝不影响主取数。
    """
    import akshare as ak
    ds = date.replace("-", "")
    out = {}
    try:
        df = ak.fund_etf_scale_sse(date=ds)
        for c, n, v in zip(df["基金代码"].astype(str).str.zfill(6), df["基金简称"], df["基金份额"]):
            out[c] = (str(n), float(v))
    except Exception as e:                                # noqa: BLE001 —— 见 docstring 降级约定
        print(f"   ⚠️ 覆盖率自查：沪市全量取数失败（{type(e).__name__}）→ 覆盖率按沪市缺省处理")
    try:
        df = ak.fund_scale_daily_szse(start_date=ds, end_date=ds, symbol="ETF")
        for c, n, v in zip(df["基金代码"].astype(str).str.zfill(6), df["基金简称"], df["基金份额"]):
            out[c] = (str(n), float(v))
    except Exception as e:                                # noqa: BLE001
        print(f"   ⚠️ 覆盖率自查：深市全量取数失败（{type(e).__name__}）→ 覆盖率按深市缺省处理")
    return out


def coverage_stats(date: str, rows: dict | None = None) -> dict:
    """核心（`group` 以「宽基」开头者）vs 同标的全部 ETF 的份额覆盖率 → 写进 meta.coverage

    ⚠️⚠️ **`rows` 非空时要做「市场列表缺核心标的」的回填**（2026-12-03 修）：
      `all_market_shares()` 取的是**全市场列表**，实测会**偶发缺少某只核心标的**
      （2026-12-02：510050 不在列表里 → 上证50 那个 family 变成 `n_core=0`、
      `cover_pct=0.0%`，看起来像「国家队基金跑光了」，其实**当日份额 250.36 亿份正常**）。
      这是**自查指标自己算错**、而当日数据并无问题的典型 —— 比缺数据更危险，
      因为它只出现在覆盖率那一行，不会触发任何报错。
      → 用当日 `rows`（交易所逐日官方份额）把缺的核心标的补回 family，并在 `backfilled` 里点名。
      📌 **凡「比率型自查指标」，分子分母都必须来自可交叉验证的来源**；
        当两路数据不一致时，先问「哪一路更可信」，别直接输出一个吓人的 0%。
    """
    mk = all_market_shares(date)
    if not mk:
        return {}
    core8 = {c for c, m in META_WATCH.items() if m["group"].startswith("宽基")}
    fams, counted = {}, set()
    for code, (name, sh) in mk.items():
        fam = _family_of(name)
        if not fam:
            continue
        counted.add(code)
        f = fams.setdefault(fam, {"n": 0, "n_core": 0, "sh": 0.0, "sh_core": 0.0, "top_miss": []})
        f["n"] += 1
        f["sh"] += sh
        if code in core8:
            f["n_core"] += 1
            f["sh_core"] += sh
        else:
            f["top_miss"].append((round(sh / 1e8, 1), code, name))
    # 回填：核心标的**没被计入任何 family**（在列表里但简称没被 `_family_of` 认出，或干脆不在列表）
    # → 用当日官方份额补进它自己的 family。
    # ⚠️ 判据必须是「**是否被计入**」而不是「是否出现在列表里」（2026-12-03 踩到）：
    #    510050（上证50ETF华夏）当日**在**全市场列表里，但简称未被 `_family_of` 归到「上证50」
    #    → 整个 family 只剩 510800/510190 两只小产品，`n_core=0`、`cover_pct=0.0%`。
    #    我第一版用 `code in mk` 判，正好跳过它，覆盖率依旧显示 0%。
    backfilled = []
    for code in sorted(core8):
        if code in counted or not (rows or {}).get(code):
            continue
        grp = META_WATCH[code]["group"].split("·")[-1]      # "宽基·上证50" → "上证50"
        sh = float(rows[code]["shares"])
        f = fams.setdefault(grp, {"n": 0, "n_core": 0, "sh": 0.0, "sh_core": 0.0, "top_miss": []})
        f["n"] += 1
        f["n_core"] += 1
        f["sh"] += sh
        f["sh_core"] += sh
        backfilled.append(code)
    # 合计（只统计 4 个核心指数的同标的，不含成长/风格/行业/跨境）
    tot = sum(f["sh"] for f in fams.values())
    cov = sum(f["sh_core"] for f in fams.values())
    for f in fams.values():
        f["top_miss"] = sorted(f["top_miss"], reverse=True)[:3]
        f["cover_pct"] = round(f["sh_core"] / f["sh"] * 100, 1) if f["sh"] else None
        f["sh"] = round(f["sh"] / 1e8, 1)
        f["sh_core"] = round(f["sh_core"] / 1e8, 1)
    return {
        "date": date, "families": fams,
        "sh_total": round(tot / 1e8, 1), "sh_core": round(cov / 1e8, 1),
        "cover_pct": round(cov / tot * 100, 1) if tot else None,
        "backfilled": backfilled,
        "note": "同标的 = 同一指数的不同管理人产品；已排除增强/价值/成长等策略指数、"
                "以及 A500 / 科创创业50 等不同标的指数"
                + ("；backfilled = 全市场列表当日缺失、已用交易所逐日份额补回的核心标的"
                   if backfilled else ""),
    }
FIELDS = "f12,f14,f2,f3,f20,f38"
CAL_CODE = "sh000300"                     # 交易日历基准（沪深300）
SLEEP = 0.35                              # 交易所接口节流（别把官方站打急）


# ══════════════════════════════════════════════════════════════════════
# 取数
# ══════════════════════════════════════════════════════════════════════
def calendar(n: int, start_hint: str | None = None) -> tuple[list[str], dict[str, float]]:
    """→（最近 n 个交易日，沪深300 收盘 {date: close}）

    同一次日K请求兼作两用：既当交易日历，也把沪深300 收盘留给每日记录做对照基准
    （避免为对照线再发一次请求）。`fresh=True` 规避腾讯 CDN 的「param 整串缓存」。

    `start_hint` = 已有数据的首日：`days` 窗口只取最近 n 天，但 `daily` 里的**历史行不会删**，
    故沪深300 必须覆盖到 `daily` 的首日，否则对照线比主图短一截。
    """
    # ⚠️ 起点**必须按 n 动态算**：原来写死 `2024-01-01`，回溯到 3 年（745 天）时
    #    会被起点截断 → `days` 只有 430 多个，且**静默**少给（看起来「补完了」）。
    #    1.5 = 交易日 → 自然日的保守换算（含长假）；再留 40 天余量。
    _start = (datetime.now() - timedelta(days=int(n * 1.5) + 40)).strftime("%Y-%m-%d")
    # ⚠️ 还要**不晚于已有数据的首日**（2026-12-08 踩到）：745 天反推的起点（≈2023-10-09）
    #    比快照实际首行（2023-09-22）晚 5 个交易日，而这 5 天仍留在 `daily` 里（历史行不删）
    #    → `hs300` 只覆盖 769/774，「沪深300 对照线」比主图少了最前面 5 个点。
    #    📌 同类坑：**凡「按 n 反推窗口」的取数，都要再和「已有数据的实际范围」取并集**。
    if start_hint and start_hint < _start:
        _start = start_hint
    rows = kline(CAL_CODE, _start, "2030-01-01", 1600, fresh=True)
    days = [r["date"] for r in rows][-n:]
    idx = {r["date"]: r["close"] for r in rows}
    return days, idx


def sse_shares(dates: list[str]) -> tuple[dict[str, dict[str, float]], dict[str, str]]:
    """上交所 ETF 份额（逐日请求）→ ({date: {code: shares}}, {失败日期: 错误})

    ⚠️⚠️ **必须把「失败」单独回传**（2026-11-24 踩到）：原来是 `except: continue` 静默跳过，
       于是**接口偶发失败**与**上游还没发布**在页面上长得一模一样 —— 都只显示
       「沪市缺 14/14 只（份额未发布？）」。实测 14:31 那次跑就把 2026-11-23 整天丢了
       （该日 14:33 手工单测 **936 行、正常可取**，纯属瞬时故障；重跑一次就补上了）。
       这种缺失**等一天不会好**（数据其实早就有），必须当场重试 → 每日 3 次重试 + 回报失败日期。
       📌 与 `szse_shares()` 同一纪律：**「我方拿不到」≠「上游没出」**，分开报，否则排障方向会反。
    """
    import akshare as ak
    out, fails = {}, {}
    for i, d in enumerate(dates, 1):
        df, err = None, None
        for attempt in range(3):
            try:
                df = ak.fund_etf_scale_sse(date=d.replace("-", ""))
                err = None
                break
            except Exception as e:                      # noqa: BLE001
                err = f"{type(e).__name__}: {str(e)[:60]}"
                # ⚠️ **`KeyError` 是「上游还没出这一天的表」的既有表现**（docstring 已记），
                #    不是网络故障 → 别重试 3 次、也别记进 fails，否则「未发布」会被误报成「取数失败」。
                if type(e).__name__ == "KeyError":
                    break
                time.sleep(1 + attempt * 2)             # 1s / 3s 退避
        if err and not err.startswith("KeyError"):
            fails[d] = err                              # 真·取不到（网络/HTTP/解析）→ 值得重试
            time.sleep(SLEEP)
            continue
        if df is None or not len(df):
            time.sleep(SLEEP)
            continue
        col_code = df["基金代码"].astype(str).str.zfill(6)
        day = str(df["统计日期"].iloc[0])[:10]
        out[day] = {c: float(v) for c, v in zip(col_code, df["基金份额"]) if c in META_WATCH}
        if i % 40 == 0:
            print(f"   上交所进度 {i}/{len(dates)}")
        time.sleep(SLEEP)
    return out, fails


def szse_shares(start: str, end: str) -> tuple[dict[str, dict[str, float]], list[str]]:
    """深交所 ETF 份额（区间批量）→ ({date: {code: shares}}, 失败段说明列表)

    ⚠️ **为什么要把「失败」单独返回**（2026-10-21 踩到）：深市缺数有**两种完全不同的原因** ——
       · **T+1 正常未发布**：等到次日自然就有了，什么都不用做；
       · **接口不可达**：实测当天 `www.szse.cn` TLS 握手成功但 HTTP 层被对端直接断开
         （`RemoteDisconnected`，走代理/直连都一样），此时**等一天也未必好**，值得马上重试。
       若两者都只报「深市缺 N/3 只」，就没法判断该「等」还是该「重试」→ 故把错误单独回传，
       由调用方在跳过原因里写明「接口失败（可重试）」而不是「T+1 未发布」。
    📌 **通用**：同一处缺失要区分「上游还没出」与「我方拿不到」，否则排障方向会反。

    ⚠️⚠️ **单次返回上限 65,535 行，超了会静默截掉「早期日期」**（2026-10-24 实测发现）：
      深市约 670 只/天 → 5 个月 ≈ 6.5 万行就顶到上限。实测查 `2026-03-15 ~ 2026-08-15`（5 个月）
      返回 **rows=65535、天数=98、首日=2026-03-25**（请求起点是 03-15！）—— 接口**从最新往前取**，
      03-15~03-24 被直接丢弃，而调用方只会看到「这几天深市缺 7/7 只（T+1 未发布）」这种**误导性**提示
      （实测导致 2026-03-16~03-20 共 8 个交易日在序列里凭空消失）。
      📌 **教训：分页/条数上限造成的缺失，症状看起来和「源没发布」一模一样** ——
        凡「区间查询」，都要**校验返回的最早日期 ≤ 请求起点**，否则就是被截断。
      → 修法两条并用：① 分段缩到 **1 个月**（≈1.5 万行，远离上限）；
        ② 仍做**截断校验 + 自动对半缩小重试**（防未来 ETF 数量增长后再次触顶）。
    """
    import akshare as ak
    out, errs = {}, []
    MAX_ROWS = 60000                                     # 官方硬上限 65,535，留余量
    cur = datetime.strptime(start[:10], "%Y-%m-%d").date()
    last = datetime.strptime(end[:10], "%Y-%m-%d").date()

    def _fetch(a, b):
        """返回 (df, err)；失败按网络错就地重试 3 次"""
        err = None
        for attempt in range(3):
            try:
                return ak.fund_scale_daily_szse(start_date=a.strftime("%Y%m%d"),
                                                end_date=b.strftime("%Y%m%d"),
                                                symbol="ETF"), None
            except Exception as e:                        # noqa: BLE001 —— 见 docstring 降级约定
                err = f"{type(e).__name__}: {str(e)[:60]}"
                time.sleep(2 + attempt * 2)
        return None, err

    def _take(df):
        for dt, code, sh in zip(df["日期"].astype(str), df["基金代码"].astype(str),
                                df["基金份额"]):
            c = code.zfill(6)
            if c in META_WATCH:
                out.setdefault(dt[:10], {})[c] = float(sh)

    while cur <= last:
        seg_end = min(add_months(cur, 1), last)          # ① 1 个月/段（原 5 个月会触 65535 上限）
        df, err = _fetch(cur, seg_end)
        if err:
            print(f"   ⚠️ 深交所 {cur} ~ {seg_end} 取数失败（已重试 3 次）：{err}")
            errs.append(err)
            cur = date.fromordinal(seg_end.toordinal() + 1)
            time.sleep(SLEEP)
            continue
        # ② 截断守卫：返回的最早日期晚于请求起点 → 说明被条数上限截掉了早期数据
        for _ in range(4):
            if df is None or not len(df):
                break
            first = str(df["日期"].min())[:10]
            if len(df) < MAX_ROWS or first <= cur.isoformat():
                break
            half = max(3, (seg_end - cur).days // 2)
            seg_end = min(date.fromordinal(cur.toordinal() + half), seg_end)
            print(f"   ⚠️ 深交所返回 {len(df)} 行（触上限）、首日 {first} > 请求起点 {cur} "
                  f"→ 判为截断，缩到 {cur} ~ {seg_end} 重取")
            df, err = _fetch(cur, seg_end)
            if err:
                break
        if df is not None and len(df):
            _take(df)
        time.sleep(SLEEP)
        cur = date.fromordinal(seg_end.toordinal() + 1)
    return out, errs


def add_months(d: date, months: int) -> date:
    """加 N 个月（月末溢出时退到该月最后一天）"""
    y, m = divmod(d.month - 1 + months, 12)
    y, m = d.year + y, m + 1
    for day in (d.day, 28, 29, 30, 31):
        try:
            return date(y, m, day)
        except ValueError:
            continue
    return date(y, m, 28)


# ══════════════════════════════════════════════════════════════════════
# 东财日K（带缓存）：价格补头 + 成交额共用一次请求
# ══════════════════════════════════════════════════════════════════════
_EM_CACHE: dict[str, list] = {}
EM_BARS = 830          # ≈ 3.3 年的日K条数（3 年 ≈ 740 根，留富余）


def em_kline_cached(code: str, bars: int = EM_BARS, tries: int = 5, fqt: int = 1) -> list:
    """东财日K（**前复权**，含成交额）→ [{date, close, volume, amount}]；含进程内缓存 + 退避重试。

    ⚠️ **为什么需要它**：腾讯 `qfq` 日K**只给最近 640 根**（实测 `lmt=1600` 仍只返 640，
       起点固定在约 2.6 年前；非复权 `day` 能给 740 根但没有复权因子）→ 回溯 3 年时
       **最早那 ~100 个交易日拿不到价格**，`build_day` 会因缺价格把整只剔除、进而整天被判「半个市场」。
       东财 `fqt=1` 实测能给 820 根（到 2023-07），且与腾讯前复权值**完全一致**（510300/159919 实测偏差 0.000%）
       → 用它补腾讯的「头部缺口」是无缝的。
    ⚠️ 该站限流严重（`RemoteDisconnected`，成功率 30~50%）→ 退避重试，失败返 `[]` 由调用方降级。
    ⚠️⚠️ **内层 `retries=1` 是关键**（2026-12-03 修）：`em_get()` 自带 3 次重试 × 20s 超时，
       外层若再 6 次，最坏 **18 次 × 20s ≈ 6 分钟/只** —— 实测日常更新卡在「④ 成交额」
       8 分钟以上不动（4 只沪深300 头部就能拖到 20 分钟）。
       现为 **外层 5 次 × 内层 1 次 = 5 次真实请求**，最坏 ≈100s/只，且退避仍是「慢下来才好使」。
       📌 **通用：嵌套重试会把次数相乘，不是相加** —— 写外层重试前先看被调方有没有自己的重试。
    📌 缓存键含 `bars`：价格补头与成交额都用 `EM_BARS`，故**同一只只打一次东财**。
    """
    secid = ("1." if code.startswith(("5", "6")) else "0.") + code
    key = f"{secid}:{bars}:{fqt}"
    if key in _EM_CACHE:
        return _EM_CACHE[key]
    for attempt in range(tries):
        try:
            rows = kline_amounts(secid, limit=bars, fqt=fqt, retries=1)   # ⚠️ 内层不重试，防次数相乘
            if rows:
                _EM_CACHE[key] = rows
                return rows
        except Exception:                              # noqa: BLE001 —— 见 docstring 降级约定
            pass
        time.sleep(1.5 * (attempt + 1))                # 1.5/3/4.5… 秒：这站是限流，慢才管用
    return []


def price_history(codes: list[str], start: str, end: str, need_dates: list[str] | None = None):
    """→ ({code: {date: 前复权收盘价}}, {code: {date: 成交量(手)}})

    ⚠️ **同时回传成交量**（2026-10-27 加）：成交额有两条来源，东财真实成交额失败时要靠
    「腾讯成交量 × 100 × 收盘价」兜底，而这两个数本来就来自这一次请求 —— **不二次抓取**。
    ⚠️ **`need_dates`（要补的日期）非空时，会检查腾讯序列是否覆盖不到**（3 年窗口必然缺头部，
       见 `em_kline_cached` 的说明），缺的用东财前复权补齐。**只看 `need_dates`，不看整个窗口** ——
       否则每天增量更新也会去补 100 天历史、白打 21 次东财。
    """
    out, vols, head_filled = {}, {}, 0
    for i, c in enumerate(codes, 1):
        sym = ("sh" if c.startswith(("5", "6")) else "sz") + c
        rows = kline(sym, start, end, 1600, fresh=True)
        px = {r["date"]: r["close"] for r in rows}
        vols[c] = {r["date"]: r.get("volume") for r in rows}

        # ⚠️ **只补「腾讯起点之前」的日子**，不能写成 `d not in px`（2026-10-27 踩到）：
        #    `todo` 里常含**当天**（份额盘后才发布、腾讯日K要收盘才有），这类「近端缺」若是也判成缺口，
        #    就会**每天**为 21 只各打一次东财（实测 5 只就 61s、整轮多花 3 分钟），且大概率白打（东财当天也没完整K线）。
        #    需要东财的只有一种情况：要的日期**早于腾讯能给的 640 根起点**。
        first_px = min(px) if px else None
        gap = ([d for d in (need_dates or []) if d < first_px] if first_px
               else list(need_dates or []))
        if gap:                                        # 腾讯 qfq 只有最近 640 根 → 东财补头
            em = em_kline_cached(c)
            fill = {r["date"]: r["close"] for r in em}
            for d in gap:
                if d in fill:
                    px[d] = fill[d]
            head_filled += sum(1 for d in gap if d in fill)
            if not em:
                print(f"   ⚠️ {c} 腾讯缺口 {len(gap)} 天且东财补数失败 → 这些日子该只不入表")
        out[c] = px
        if i % 8 == 0:
            print(f"   行情进度 {i}/{len(codes)}")
        time.sleep(SLEEP)
    if head_filled:
        print(f"   ℹ️ 腾讯前复权只保留最近 640 根 → 用东财前复权补了 {head_filled} 条历史价格"
              f"（两源实测一致，非近似）")
    return out, vols


def amount_history(codes: list[str], start: str, end: str,
                   vols: dict, prices: dict, bars: int = EM_BARS) -> tuple[dict, str, set[str]]:
    """成交额 {code: {date: 元}} → (数据, 来源标记, 用了近似的代码集合)

    ⚠️ **不能用「成交量 × 价格」当主口径**：成交量是**手**，乘以收盘价只是近似（盘中均价≠收盘价）。
       主源用东财日K的真实成交额（f57）。
    ⚠️ **东财 `push2his` 实测很不稳定**（2026-10-27：同为 `RemoteDisconnected`，成功率约 30~50%，
       与 SSZE 那次同类，**慢下来 + 多试几次**才有用；`Connection: close` 略好但不足）→
       这里做退避重试，仍失败降级到「腾讯成交量 × 100 × 收盘价」并**逐个代码记下来**。
    ✅ **近似有多差？实测 510300（2026-10-27）：真实 25.47 亿 vs 近似 25.42 亿 → 差 0.17%**。
       因为 ETF 日内价格波动小、且 volume 单位是手（×100 恰好是份）→ 近似**误差 <1%**，
       对「占指数市值」这种万分之一量级的比值完全够用。**但口径不同必须标出来**（`meta.amt_source`）。

    ⚠️⚠️ **`bars` 必须按「实际缺几天」给，别固定 830**（2026-12-03 修）：
       日常更新只是最新 1 天没成交额，却每次拉 3.3 年的日K —— 响应体越大越容易被掐断
       （该站本来就是限流型失败），失败率与耗时都被无谓放大。调用方按缺口跨度算 `bars`。
       📌 **「幂等性」不等于「可以每次重拉」** —— `setdefault` 不覆盖是对的，但把 830 根
       换成「缺几天拉几天」才是真正省下时间的地方。
    """
    out, approx_codes = {}, set()
    for i, c in enumerate(codes, 1):
        rows = em_kline_cached(c, bars=bars)           # 与价格补头共用缓存，不重复请求
        ok = bool(rows)
        if ok:
            out[c] = {r["date"]: r["amount"] for r in rows if r.get("amount")}
        else:
            approx_codes.add(c)
            out[c] = {d: (v or 0) * 100 * (prices.get(c, {}).get(d) or 0)
                      for d, v in (vols.get(c) or {}).items()}
            print(f"   ⚠️ {c} 真实成交额取数失败 → 用「成交量×100×收盘价」近似（误差 <1%）")
        if i % 5 == 0:
            print(f"   成交额进度 {i}/{len(codes)}")
    src = "eastmoney" if not approx_codes else ("tencent_approx" if len(approx_codes) == len(codes)
                                                else "mixed")
    return out, src, approx_codes


def push2_now() -> dict[str, dict]:
    """当日 push2 快照（份额 f38 / 规模 f20）—— **可选**的对账基准。

    ⚠️ 必须容错：push2 偶发被风控（`RemoteDisconnected` / 连接重置），而它只用于
    「当日份额对账」与「基金名称兜底」——真正的数据源是交易所官方份额，
    **不依赖 push2**。故失败时降级为空 dict 并告警，不能中断整个取数。
    """
    try:
        rows = ulist([s for s, *_ in WATCH], FIELDS)
        return {str(r.get("f12")): r for r in rows}
    except Exception as e:
        print(f"   ⚠️ push2 当日快照不可用（{type(e).__name__}）→ 跳过当日对账；"
              f"交易所份额不受影响")
        return {}


# ══════════════════════════════════════════════════════════════════════
# 组装 / 校验
# ══════════════════════════════════════════════════════════════════════
def build_day(date: str, shares: dict, prices: dict, names: dict) -> dict:
    """把「份额（官方）+ 价格（腾讯）」合成一天的行；缺份额或价格的标的不入表

    ⚠️ 本函数**不判断市场完整性** —— 沪深两所份额发布节奏不同（见 `incomplete_reason`），
    调用方必须再校验一次，否则「只拿到沪市」的那天会被当成完整日写进序列。
    """
    rows = {}
    for code, meta in META_WATCH.items():
        sh, px = shares.get(code), prices.get(code, {}).get(date)
        if not sh or not px:
            continue
        rows[code] = {
            "name": names.get(code) or meta.get("name") or code,
            "group": meta["group"], "market": meta["market"],
            "price": round(px, 4), "shares": sh,
            "scale": round(sh * px, 2),                  # 规模 = 份额 × 价格（当日口径一致）
            "src": "sse" if meta["market"] == "SH" else "szse",
        }
    return rows


SH_ALL = {c for c, m in META_WATCH.items() if m["market"] == "SH"}
SZ_ALL = {c for c, m in META_WATCH.items() if m["market"] == "SZ"}


def incomplete_reason(rows: dict) -> str | None:
    """该日是否为「半个市场」→ 返回原因；完整则 None。

    ⚠️⚠️ **本函数存在的唯一理由**（2026-10-19 实测踩到）：
      沪深两所 ETF 份额的**发布节奏不同**，而且**都不是收盘就有**：
        · 上交所 = **当日盘后较晚**（2026-10-20 实测：16:32 与 18:50 直连 `query.sse.com.cn`
          的 `STAT_DATE=2026-10-20` 均返回 **0 条**、官方「最新」仍是 10-19；而 10-19 的份额在当晚 22:24 已可取）
          → **不是 T+0 意义上「收盘就有」**，早跑必然拿不到；
        · 深交所 = **T+1**（实测 10-19 22:24 查深市区间接口，覆盖到 10-16 为止）。
      于是傍晚跑更新可能落到两种残缺态：**两市都没有**（`rows` 为空 → 返回「无数据」）
      或 **沪有深无**（沪已发、深还没发）。两种都必须拦截。
      若不拦截，合计份额会凭空少掉深市那几只（含核心的 159919 沪深300ETF），
      **被算成一笔巨额的假申赎**（实测该日宽基核心份额「凭空」少 69.7 亿份）。
    判据用「缺超过一半」而不是「必须全齐」：容忍单只 ETF 临时停牌/退市，
    但整市场未发布（深市 3 只全缺）一定会被抓到。
    📌 **推论**：本模块的「当天数据」事实上要**当晚较晚或次日**才齐 → 「更新数据」白天/傍晚跑时
      它常显示上一交易日，这是**正确行为**，别当成漏取（次日跑第二遍会自动补上）。
    """
    if not rows:
        return "无数据"
    miss_sh = SH_ALL - set(rows)
    miss_sz = SZ_ALL - set(rows)
    if len(miss_sh) * 2 > len(SH_ALL):
        return f"沪市缺 {len(miss_sh)}/{len(SH_ALL)} 只（份额未发布？）"
    if len(miss_sz) * 2 > len(SZ_ALL):
        return f"深市缺 {len(miss_sz)}/{len(SZ_ALL)} 只（份额 T+1，次日才发布）"
    return None


def scan_jumps(daily: list) -> list:
    """扫描单日份额异动，识别「份额折算」特征（规模连续 + 价格反向跳 → 是折算不是申赎）"""
    alerts = []
    for i in range(1, len(daily)):
        prev, cur = daily[i - 1]["rows"], daily[i]["rows"]
        for code in set(prev) & set(cur):
            p, c = prev[code], cur[code]
            if not p.get("shares"):
                continue
            r_share = c["shares"] / p["shares"] if p["shares"] else 1
            r_scale = (c["scale"] / p["scale"]) if p.get("scale") else 1
            r_price = (c["price"] / p["price"]) if p.get("price") else 1
            if abs(r_share - 1) > 0.3:                   # 单日份额变动 > 30%
                converted = abs(r_scale - 1) < 0.05 and abs(r_price - 1) > 0.2
                alerts.append((daily[i]["date"], code, r_share, r_scale, r_price, converted))
    return sorted(alerts, key=lambda x: -abs(x[2] - 1))[:5]


def adjust_split_shares(daily: list, watch: dict) -> list:
    """识别「份额折算 / 拆分 / 合并」→ 把历史份额**重述到今日口径**（份额的「前复权」）

    ⚠️ **为什么必须做**（2026-10-27 扩到 3 年时发现）：`scale = 份额 × 前复权价`。一旦基金做过
       **份额合并/拆分**，交易所披露的份额会**机械跳变**，而腾讯/东财的**前复权价是连续的**
       （复权因子已把折算抹平）→ 两头口径不一致，后果是：
         · **规模被系统性放大**（合并前翻倍），占比图早期整体虚高；
         · **折算当日出现假申赎**：实测 510310（易方达沪深300ETF）**2024-09-20 份额 ÷1.95**
           （1,218.6 → 623.5 亿份，不复权价 09-23 由 1.599 → 3.213、正好 ×2.01），
           同日前复权价却平坦 → 被算成「净赎回 **−1,655 亿**」，纯属折算。
    ✅ **判别**：份额单日比值落在 [0.75, 1.33] 之外、**且**前复权价几乎不动（±3%）、
       **且**「不复权价」在 ±4 个交易日内出现 ≈1/k 的跳变（`份额×价 ≈ 常数` = 结构性变动）。
       三者同时满足才算，**避免把「真·大额申赎」误判成折算**（如 2024-02-05 512100 份额×2.33，
       不复权价没对应跳变 → 判定为真申购，正确保留）。
    做法：把**跳变日之前**的份额统一乘以 k（= 跳变比值），使其与今日口径可比。
    幂等：重述后序列在跳变处已连续，下次运行检测不到跳变 → 不会二次调整。
    """
    events = []
    for c in watch:
        seq = [(x["date"], x["rows"][c]["shares"], x["rows"][c]["price"])
               for x in daily if c in x["rows"]]
        if len(seq) < 3:
            continue
        raw = None
        for (d0, s0, p0), (d1, s1, p1) in zip(seq, seq[1:]):
            k = s1 / s0 if s0 else 1
            if 0.75 <= k <= 1.33 or abs(p1 / p0 - 1) > 0.03:
                continue                             # 份额没大跳 / 价格跳了（真行情）→ 不是折算
            if raw is None:                          # 只在出现候选时才取不复权价（限流，能省则省）
                raw = {r["date"]: r["close"] for r in em_kline_cached(c, fqt=0) or []
                       if r.get("close")}
            # 在不复权序列里找 ≈1/k 的跳变（±4 个交易日，容忍 T/T+1 的统计口径错位）
            rd = sorted(raw)
            idx = [i for i, d in enumerate(rd) if d >= d1][:1]
            hit = None
            if idx:
                i0 = idx[0]
                for j in range(i0 - 1, min(i0 + 5, len(rd))):
                    if j >= 0 and rd[j - 1] in raw and raw[rd[j - 1]]:
                        rr = raw[rd[j]] / raw[rd[j - 1]]
                        if abs(math.log(k) + math.log(rr)) < 0.10:
                            hit = (rd[j], rr)
                            break
            if not hit:
                print(f"   ⚠️ {c} {d1} 份额 ×{k:.3f} 但找不到对应的不复权价跳变 → 判为**真实申赎**，不调整")
                continue
            for x in daily:                           # 跳变日之前 → 重述到今日口径
                if x["date"] < d1 and c in x["rows"]:
                    x["rows"][c]["shares"] *= k
                    x["rows"][c]["scale"] = round(x["rows"][c]["shares"] * x["rows"][c]["price"], 2)
            events.append({"code": c, "date": d1, "factor": round(k, 4),
                           "raw_jump_date": hit[0], "raw_ratio": round(hit[1], 4)})
            print(f"   🔧 份额折算已还原：{c} {d1} 份额 ×{k:.3f}（不复权价 {hit[0]} ×{hit[1]:.3f}）"
                  f"→ 该日之前的份额已重述到今日口径")
    return events


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=DAYS_DEFAULT, help="回溯交易日数（默认 250）")
    ap.add_argument("--rebuild", action="store_true", help="忽略已有数据，整段重取")
    ap.add_argument("--check", action="store_true", help="只打印状态，不落盘")
    args = ap.parse_args()

    store = load()
    # 只认「交易所口径」的历史行（带 src）；旧版 push2 快照行会被自动重取，保证全序列同源
    have = {} if args.rebuild else {
        d["date"]: d for d in store.get("daily", [])
        if d.get("rows") and all("src" in r for r in d["rows"].values())
    }
    dropped = len(store.get("daily", [])) - len(have)
    if dropped and not args.rebuild:
        print(f"ℹ️ {dropped} 天为旧版 push2 快照（无 src），将按交易所口径重取以统一数据源")

    # ⚠️ 剔除历史上「半个市场」的行（沪深份额发布节奏不同所致，见 incomplete_reason）。
    #    剔除后该日自动进入 todo → 本次重取；若源仍未发布则继续留空，下次再来。
    _bad = {d: incomplete_reason(x["rows"]) for d, x in have.items()}
    _bad = {d: r for d, r in _bad.items() if r}
    if _bad:
        for d in sorted(_bad)[-5:]:
            print(f"   ⚠️ 剔除不完整日 {d}（{_bad[d]}）→ 本次重取")
        if len(_bad) > 5:
            print(f"   ⚠️ …共 {len(_bad)} 天不完整")
        have = {d: x for d, x in have.items() if d not in _bad}

    days, idx_px = calendar(args.days, min(have) if have else None)
    todo = [d for d in days if d not in have]
    print(f"目标 {len(days)} 个交易日（{days[0]} ~ {days[-1]}）｜已有 {len(have)} 天｜待补 {len(todo)} 天")

    # 当日 push2 快照：既用于补「当日尚未发布份额」的情形，也用于对账（不可用则降级，见函数说明）
    snap = push2_now()
    # ⚠️ 只用**真名称**：`or c` 会把代码写进名字（push2 返回空 f14 时），
    #    进而覆盖下面 WATCH 里的静态名，页面就变成「510300（510300）」。
    names = {c: r.get("f14") for c, r in snap.items() if r.get("f14")}
    if not names:                                        # push2 不可用时用历史数据里的名称兜底
        for d in sorted(have.values(), key=lambda z: z["date"], reverse=True):
            for c, v in d["rows"].items():
                if v.get("name") and v["name"] != c:      # 历史里也可能是代码，跳过
                    names.setdefault(c, v["name"])
    sh_codes = [c for c, m in META_WATCH.items() if m["market"] == "SH"]
    sz_codes = [c for c, m in META_WATCH.items() if m["market"] == "SZ"]
    shares_by_date = {}
    prices, vols = {}, {}                                # 仅在 todo 非空时填充（见下）

    if todo:
        print(f"① 上交所份额：逐日拉取 {len(todo)} 天…")
        _sh, _sh_fail = sse_shares(todo)
        shares_by_date.update(_sh)
        if _sh_fail:
            # ⚠️ 与深市同理：整市场取不到时会被判成「沪市缺 N 只（份额未发布？）」——
            #    必须点明是**接口问题（可重试）**。实测 2026-11-24 就因此静默丢掉过一整天。
            print(f"   ‼️ 上交所份额本次**{len(_sh_fail)} 天取数失败**（{list(_sh_fail)[:3]}）"
                  f"→ 属「接口不可达，可稍后重试」，**不是**份额未发布")
            for _d, _e in list(_sh_fail.items())[:3]:
                print(f"      {_d}：{_e}")
        print(f"② 深交所份额：区间批量 {todo[0]} ~ {todo[-1]}…")
        _sz, _sz_err = szse_shares(todo[0], todo[-1])
        for dt, m in _sz.items():
            shares_by_date.setdefault(dt, {}).update(m)
        if _sz_err:
            # ⚠️ 深市整段取数失败时，下面每一天都会被 incomplete_reason 判成「深市缺」——
            #    必须点明这是**接口问题（可重试）**，别让人以为只是 T+1 还没发布。
            print(f"   ‼️ 深市份额本次**取数失败**（{len(_sz_err)} 段）→ 缺深市的日子属"
                  f"「接口不可达，可稍后重试」，**不是** T+1 未发布")
        print(f"③ 行情（腾讯前复权收盘）：{len(META_WATCH)} 只…")
        prices, vols = price_history(list(META_WATCH), days[0], days[-1], need_dates=todo)
        miss = []
        skip = []
        for d in todo:
            rows = build_day(d, shares_by_date.get(d, {}), prices, names)
            why = incomplete_reason(rows)
            if _sz_err and why and "深市" in why:
                why = f"深市份额取数失败（接口不可达，可重试）｜{why}"
            if d in _sh_fail and why and "沪市" in why:
                why = f"沪市份额取数失败（接口不可达，可重试）｜{why}"
            if rows and not why:
                have[d] = {"date": d, "rows": rows, "n": len(rows)}
            elif why:
                skip.append((d, why))
            else:
                miss.append(d)
        if skip:
            print(f"   ⚠️ {len(skip)} 天因「半个市场」不写入（等次日补）：")
            for d, why in skip[:5]:
                print(f"      {d}：{why}")
            if len(skip) > 5:
                print(f"      …共 {len(skip)} 天")
        if miss:
            print(f"   ℹ️ {len(miss)} 天无有效数据（多为份额/行情未发布）：{miss[:5]}"
                  f"{' …' if len(miss) > 5 else ''}")

    daily = [have[d] for d in sorted(have)]
    if not daily:
        print("❌ 未取到任何数据（接口异常？）")
        return 1

    # ── 份额折算/拆分还原（必须在任何聚合之前）：把历史份额重述到今日口径 ──
    split_adj = adjust_split_shares(daily, META_WATCH)

    # ── 交叉校验：交易所份额 vs push2 f38（**单位 sanity check**）
    last = daily[-1]
    # ⚠️⚠️ **只有在「同一天」比对才有意义**（2026-10-21 踩到）：
    #   push2 的 `f38` 是**当前快照**，而交易所份额必然落后 —— 沪深都非「收盘就有」
    #   （沪盘后较晚、深 T+1；且「半个市场」守卫会让完整日再退一天）。
    #   实测那天拿 **10-19** 的交易所份额去对 **10-21 盘中**的快照 → 「最大偏差 13.8%」，
    #   乍看像口径崩了，其实纯属**日期错配**（两三天里份额变动十几个点很正常）。
    #   📌 教训：**任何跨源对账，先确认两边是同一个观测日，否则偏差数字毫无意义。**
    #   故：有日期差就明说「不作口径结论」；只有同日才用 1% 阈值判口径，
    #   有日期差时仅作**数量级兜底**（>100% 才是单位真错，如把「份」当成「亿元」）。
    xcheck, xdate, xgap, xsnap = None, None, None, None
    if snap:
        def _maxdev(row):
            ds = [abs(v["shares"] - snap[c]["f38"]) / snap[c]["f38"] * 100
                  for c, v in row["rows"].items() if c in snap and (snap[c] or {}).get("f38")]
            return (round(max(ds), 4), len(ds)) if ds else (None, 0)

        # ⚠️⚠️ **不要假设 push2 的观测日 = 行情最新日**（2026-12-12 踩到）：
        #   原来写 `snap_day = days[-1]`，等于假定「快照就是最后一个交易日」。这只在**盘中**成立。
        #   周末 / 盘前跑时，push2 的 `f38` 会**停在 T-1**（它不分交易日），而 `days[-1]` 已是最后交易日
        #   → gap 恒算成 0 → 偏差被当成「同日口径问题」，页头报「单位/口径可能变了」。
        #   实测 2026-12-12 11:27（周六）跑：`xcheck 3.9326%`，而 159915 当日份额变化率是
        #   **3.9326%** —— 逐位相同，纯粹是 push2 停在 12-10 造成的。
        #   📌 通用：**跨源对账的「观测日」必须实测，不能由「最新可见日」推断**。
        #   做法：拿最近 3 个交易日的交易所份额分别比对，**偏差最小的那天**就是快照的真实观测日。
        best = None
        for _row in daily[-3:]:
            _dev, _n = _maxdev(_row)
            if _dev is not None and (best is None or _dev < best[1]):
                best = (_row["date"], _dev, _n)
        if best:
            xsnap, xcheck, nchk = best
            xdate = last["date"]                       # 交易所侧基准日（永远是最新日）
            xgap = sum(1 for d in days if xsnap < d <= xdate)
            head = (f"🔎 交叉校验（交易所 {xdate} vs push2 f38，{nchk} 只）："
                    f"最大偏差 {xcheck}%")
            if xgap:
                print(head + f"　ℹ️ push2 快照实测停在 {xsnap}（交易所已到 {xdate}，差 {xgap} 个交易日）"
                             f" → 「偏差」主要来自日期错配，**不据此判口径**")
                if xcheck > 100:
                    print("   ⚠️ 但偏差 >100%：像是单位错了（f38 应为「份额」）→ 需人工核对")
            else:
                print(head + "（同一观测日 → 可作口径结论）")
                if xcheck > 1:
                    print("   ⚠️ 偏差 >1%：单位/口径可能变了（f38 应为「份额」）→ 需人工核对")
    else:
        # push2 不可用时，尝试沿用上次结果 —— 但**必须三个字段齐全**才敢用。
        # ⚠️ 2026-10-22 踩到：只沿用 `xcheck` 而日期变 None → 页面出现「最大偏差 13.8%」却无任何依据说明。
        # ⚠️ 2026-10-24 再踩：历史 meta 里的日期本就是 None（修复前写入的），沿用下来仍是「无基准日的 13.8%」。
        #   → **没有基准日的偏差数字一律丢弃**（宁可显示"未对账"，也不给一个查不到出处的数字）。
        #   📌 通用：**沿用的旧指标必须连同「它的观测条件」一起沿用；条件缺失就当没有** ——
        #     否则页面会长期挂着一个既无出处、又看着很吓人的数。
        _pm = store.get("meta") or {}
        _x, _dt, _gap = _pm.get("xcheck"), _pm.get("xcheck_date"), _pm.get("xcheck_gap")
        if _x is not None and _dt and _gap is not None:
            xcheck, xdate, xgap, xsnap = _x, _dt, _gap, _pm.get("xcheck_snap")
            print(f"🔎 当日对账：本次未执行（push2 不可用）→ 沿用上次结果 {xcheck}%"
                  f"（基准 {xdate}，差 {xgap} 个交易日）")
        else:
            print("🔎 当日对账：本次未执行（push2 不可用），且无带基准日的历史结果 → 本次不写 xcheck"
                  + (f"（丢弃旧值 {_x}%：缺基准日，不可追溯）" if _x is not None else ""))

    # ⚠️ `xcheck_note` 必须由**本次运行**维护（2026-12-15 补）：
    #   12-12 手动清空 xcheck 时在 meta 里写了一句说明，但代码不碰这个字段 → 之后每次跑
    #   push2 仍不可用、`xcheck` 仍为 None，页面就一直显示那句「2026-12-12 清空…」——
    #   读者看到的「本期未做对账」后面跟着**上周的日期**，会误以为今天也校验过、或者以为说的是上周的事。
    #   📌 凡「一次性手工写入、又会被长期读出来」的说明字段，必须有代码按当前运行刷新它。
    xnote = None
    if xcheck is None and not snap:
        # ⚠️ 文案别重复「本期未做对账」—— 页面 `_xcheck_line()` 已经写了那句话（"本期<b>未做对账</b>（{note}）"）
        xnote = (f"{datetime.now().strftime('%Y-%m-%d')}：push2 快照不可用"
                 f"（ConnectionError），交易所份额本身不受影响")

    print(f"\n数据覆盖 {daily[0]['date']} ~ {last['date']}（{len(daily)} 个交易日）")
    tot_sh = sum(v["shares"] for v in last["rows"].values())
    tot_sc = sum(v["scale"] for v in last["rows"].values())
    print(f"最新日 {len(last['rows'])}/{len(WATCH)} 只｜份额合计 {tot_sh / 1e8:,.1f} 亿份"
          f"｜规模合计 {tot_sc / 1e8:,.1f} 亿元")

    # ── 成交额（沪深300 头部 4 只）：为「头部 ETF 成交额/规模 占沪深300 总市值」那张图做分子 ──
    # ⚠️ 必须覆盖**全部历史日**（不只是 todo）：新加的字段对老数据也要补齐，否则图上只有最后几天。
    #    已有值不重取（`setdefault`），避免每天重复打东财。
    amt, amt_src = {}, ""
    # ⚠️ 触发条件必须是「**任何一天**缺」而不是「最近 5 天缺」（2026-10-27 改）：
    #    向后回补 3 年时，缺的全是老日子；只看最近 5 天会得出「已齐全」→ 历史段永远没成交额，
    #    图上第二张线只能从 2025 年才开始。现在按缺口判断，一次补齐、之后幂等跳过。
    miss_amt = [d["date"] for d in daily
                if any(c in d["rows"] and not d["rows"][c].get("amt") for c in AMT_CODES)]
    if miss_amt:
        print(f"④ 成交额（东财日K，{len(AMT_CODES)} 只沪深300 头部）…")
        _prices = prices or {c: {d["date"]: d["rows"][c]["price"]
                                 for d in daily if c in d["rows"]} for c in AMT_CODES}
        _vols = vols
        if not _vols:                                   # 增量更新时没拉行情 → 只有近似无意义，跳过降级
            _vols = {}
        # ⚠️ `bars` 按**实际缺口跨度**算（不是固定 830）：日常更新只缺最新 1 天，
        #    却拉 3.3 年日K → 响应体越大越容易被掐断（该站是限流型失败），耗时与失败率双升。
        #    留 20 根余量给节假日/停牌，下限 30 根（太小的 limit 对端有时不稳）。
        _miss_sorted = sorted(miss_amt)
        _span = sum(1 for d in daily if d["date"] >= _miss_sorted[0]) if _miss_sorted else EM_BARS
        _bars = max(30, min(EM_BARS, _span + 20))
        print(f"   缺口 {len(miss_amt)} 天（{_miss_sorted[0]} 起）→ 只拉最近 {_bars} 根日K")
        amt, amt_src, approx = amount_history(AMT_CODES, daily[0]["date"], daily[-1]["date"],
                                              _vols, _prices, bars=_bars)
        n_amt = 0
        for d in daily:
            for c in AMT_CODES:
                v = (amt.get(c) or {}).get(d["date"])
                if not v or c not in d["rows"]:
                    continue
                # 真实成交额可**覆盖**旧的近似值；近似值只补空缺（别把真数降级成估算）
                if c not in approx or not d["rows"][c].get("amt"):
                    d["rows"][c]["amt"] = round(v, 2)
                    n_amt += 1
        print(f"   成交额写入 {n_amt} 条（来源 {amt_src}"
              + (f"｜近似 {len(approx)} 只：{'/'.join(sorted(approx))}" if approx else "") + "）")
    else:
        amt_src = (store.get("meta") or {}).get("amt_source") or "eastmoney"

    # 沪深300 对照收盘（供页面把申赎方向与指数走势并排看）
    # ⚠️ **必须在「总市值」之前**（2026-10-27 踩到）：总市值 = 收盘 × k，若先算总市值，
    #    本次新补进来的日子还没有 `hs300` → `hs300_mktcap` 全写成 None，
    #    而旧日子带着上次的 `hs300` 照样能算 → 症状是「只有老的那 301 天有市值，新补的 443 天没有」，
    #    日志却照样打印「已写入 {len(daily)} 天」（打印的是循环次数、不是成功条数，**假报成功**）。
    #    在**已有行上也覆盖写**，故旧数据缺 hs300 时由本次运行自动补齐。
    for d in daily:
        px = idx_px.get(d["date"])
        d["hs300"] = round(px, 2) if px is not None else None
    n_hs = sum(1 for d in daily if d.get("hs300") is not None)
    print(f"   对照基准 沪深300：{n_hs}/{len(daily)} 天有收盘"
          + ("" if n_hs == len(daily) else "  ⚠️ 部分日期缺沪深300（行情接口未覆盖？）"))

    # ── 沪深300 总市值（分母）──
    # ⚠️ **历史总市值拿不到**（东财只有快照的 f116；K 线不含市值；中证官网日频文件只有 PE/股息率）。
    #    故用「指数点位 × 换算系数」外推：系数 k = 当日真实总市值 ÷ 当日收盘。
    #    📌 含义与边界：k 只随**成分调整/股本变动**漂移（一年通常几个点），所以
    #       「占比」的**水平**有百分之几的系统误差，但**趋势形状**是可靠的。
    #       页面与 README 都如实写明这一点，不要把它当成精确的市值序列。
    mkt_meta = None
    mk = index_mktcap("1.000300")
    # ⚠️ 系数必须用**同一个时刻**的两个数：`f116` 总市值与 `f43` 点位都来自这次快照。
    #    不能用「快照总市值 ÷ 上一交易日收盘」——盘中跑时两者差半天行情，k 会偏 0.1~1%
    #    （实测 10-27 14:30：用上一日收盘得 k=12,550,550,297；用快照自身点位得 12,531,471,456）。
    snap_close = (mk or {}).get("close") or last.get("hs300")
    if mk and mk.get("total_mv") and snap_close:
        k = mk["total_mv"] / snap_close
        n_mk = 0
        for d in daily:
            px = d.get("hs300")
            d["hs300_mktcap"] = round(px * k) if px else None
            n_mk += 1 if px else 0
        mkt_meta = {"k": k, "anchor_date": last["date"],
                    "anchor_mv": mk["total_mv"], "anchor_close": snap_close,
                    "note": "历史 = 指数收盘 × 系数 k；k = 快照时刻总市值 ÷ 同刻点位（同一时刻、不含错配）；"
                            "k 随成分调整/股本变动漂移，占比水平有百分之几系统误差、趋势可靠"}
        print(f"   沪深300 总市值：{mk['total_mv'] / 1e12:,.2f} 万亿（快照点位 {snap_close:,.2f}）"
              f"｜系数 k = {k:,.0f} 元/点 → 已写入 {n_mk}/{len(daily)} 天")
    else:
        mkt_meta = (store.get("meta") or {}).get("mktcap")
        print("   ⚠️ 沪深300 总市值不可用 → 本次不写；页面该图会自动隐藏")

    if len(daily) > 1:
        p = daily[-2]
        d_sh = sum(v["shares"] for v in last["rows"].values()) - sum(
            v["shares"] for v in p["rows"].values())
        net = sum((last["rows"][c]["shares"] - p["rows"][c]["shares"]) * last["rows"][c]["price"]
                  for c in set(last["rows"]) & set(p["rows"]))
        print(f"   较 {p['date']}：份额 {d_sh / 1e8:+,.2f} 亿份｜净申购 {net / 1e8:+,.1f} 亿元")

    jumps = scan_jumps(daily)
    if jumps:
        print("   ⚠️ 单日份额变动 > 30% 的样本（折算特征 = 规模连续但价格反向跳）：")
        for dt, code, rs, rsc, rp, conv in jumps:
            print(f"      {dt} {code}: 份额 ×{rs:.2f}｜规模 ×{rsc:.2f}｜价格 ×{rp:.2f}"
                  f"{'  ← 疑似份额折算！不是申赎' if conv else ''}")

    # ── 覆盖率自查：核心到底覆盖了多少（回答「万一国家队买的不是这些」）──
    coverage = coverage_stats(last["date"], last["rows"])
    if coverage:
        n_core = sum(1 for m in META_WATCH.values() if m["group"].startswith("宽基"))
        n_idx = len(coverage["families"])
        print(f"   🔍 覆盖率自查（{coverage['date']}）：核心 {n_core} 只 = {n_idx} 个指数同标的 ETF 份额的 "
              f"{coverage['sh_core']:,.1f} / {coverage['sh_total']:,.1f} 亿份 = "
              f"**{coverage['cover_pct']}%**")
        if coverage.get("backfilled"):
            print(f"      ℹ️ 全市场列表当日缺 {'/'.join(coverage['backfilled'])}"
                  f" → 已用交易所逐日份额补回（不影响当日数据，只是自查口径）")
        for fam, f in sorted(coverage["families"].items(), key=lambda kv: kv[1]["cover_pct"] or 0):
            miss = "、".join(f"{c}({s:,.0f})" for s, c, _ in f["top_miss"]) or "—"
            print(f"      {fam}：{f['n_core']}/{f['n']} 只覆盖 {f['cover_pct']}%｜未纳入最大：{miss}")

    if args.check:
        return 0

    meta = store.get("meta", {})
    meta.update({
        "source": "上交所「ETF产品列表-基金规模」fund_etf_scale_sse（逐日）"
                  " + 深交所「基金规模日频」fund_scale_daily_szse（区间）"
                  "；价格为腾讯 K 线前复权收盘；当日以 push2 f38/f20 对账",
        "built": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "range": [daily[0]["date"], last["date"]],
        "days": len(daily),
        "unit": "shares=份, scale=元（= 份额 × 当日价格）",
        "index": f"{CAL_CODE}（沪深300）前复权收盘 → 每日 hs300 字段，供页面把申赎方向与指数走势并排看",
        "xcheck": xcheck,                                # 交易所份额 vs push2 最大偏差 %
        "xcheck_date": xdate,                            # 对账用的交易所日期
        "xcheck_gap": xgap,                              # 该日距快照几个交易日（>0 时偏差不代表口径）
        "xcheck_snap": xsnap,                            # push2 快照**实测**停在哪个交易日（非推断）
        "xcheck_note": xnote,                            # 本期未对账时的原因说明（有 xcheck 就置空）
        "coverage": coverage,                            # 核心对「同标的全部 ETF」的份额覆盖率
        # ⚠️ **必须与历史合并**：还原是**一次性**的 —— 重述完序列就连续了，下次运行检测不到跳变，
        #    若直接写本次结果（空列表）就会把「曾经还原过什么」抹掉，页面失去可追溯性。
        "split_adj": sorted({(e["code"], e["date"]): e
                             for e in (store.get("meta", {}).get("split_adj") or []) + split_adj}.values(),
                            key=lambda e: e["date"]),
        "amt_codes": AMT_CODES,                          # 有成交额的标的（沪深300 头部 4 只）
        "amt_source": amt_src,                           # eastmoney（真实）｜tencent_approx（近似）
        "mktcap": mkt_meta,                              # 沪深300 总市值换算系数（分母的构造方式）
        "note": "份额为交易所官方日频披露；净申购 = Δ份额 × 当日价格（价格近似净值）；"
                "⚠️ 份额折算日会产生假申赎，见 scan_jumps 提示",
    })
    OUT.parent.mkdir(parents=True, exist_ok=True)
    json.dump({"meta": meta, "watch": META_WATCH, "daily": daily},
              open(OUT, "w"), ensure_ascii=False, indent=1)
    print(f"✅ 已写入 {OUT}：{len(daily)} 个交易日")
    return 0


def load() -> dict:
    if OUT.exists():
        return json.load(open(OUT))
    return {"meta": {}, "watch": META_WATCH, "daily": []}


if __name__ == "__main__":
    sys.exit(main())
